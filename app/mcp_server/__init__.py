"""MCP 反向发布层：把三条 PIA 能力和任务查询发给外部 Agent（Streamable HTTP）。

**本部署不挂载这一层**（PIA 三条本项目不接，对客只有接口一、接口二；装配那四行留在
``main.py`` 的注释里，要接外部 Agent 时装回来即可）。包本身与 30 例测线照旧维护：
测线起的是它自己那个小 app，与 ``main.py`` 挂不挂无关，所以这一套必须始终绿。

一句话形状
----------
这一层是**壳**：四个工具的函数体只做三件事 —— 把工具参数拼成受理接口的请求体、
带上调用方自己的钥匙发出去、把回参压成一小段 JSON 文本还给 Agent。判定口径、
分组扇出、出处核验、契约字段裁剪，全部留在 ``flows/`` 和 :mod:`common.outward`
里，一处都不在这里重写。为什么要这么窄：

1. 受理接口（``POST /api/ai/tasks``、``GET /api/ai/tasks/{id}/result``）已经在做鉴权、
   租户归属、幂等、契约裁剪。壳里再写一遍就是第二份事实，改一处漏一处 —— 和
   「同一件事存三处」那条教训同一个病根。
2. 外部 Agent 拿到的结果和 OA 回调拿到的结果必须是同一份算法算出来的，否则
   「MCP 上看着没问题、客户那边少一格」这种账永远对不平。

怎么调受理接口
--------------
不新开端口、不起第二个进程：MCP 应用挂在主服务的 ``/mcp`` 上（见 ``main.py``
那段挂载），工具内部用 ``httpx.ASGITransport`` **在同一个进程里**打自己的接口 ——
走的是真路由、真鉴权、真校验，只是不落网络。``attach()`` 注入的那个 app 就是
``main.app``，测试注入一个只挂业务路由的小 app。

为什么无会话、不开 SSE
----------------------
``stateless_http=True`` + ``json_response=True``：四个工具全是一问一答，没有进度推送
和断线续传的需求；而线上实测同进程的 SSE 订阅者上限只有二三十个，再挂一批常驻
MCP 会话等于自己挤自己。代价是外部客户端不能在这里做服务端主动通知 —— 那本来
是回调（``callback_url``）该干的事。
"""
from .selfcall import attach, call_json
from .tools import TOOL_NAMES, build_server

#: 挂载路径：外部客户端连的是 ``http://<host>:8000/mcp``。
MOUNT_PATH = "/mcp"


def build_mcp_app():
    """给 ``main.py`` 挂载用的 Starlette 应用（Streamable HTTP）。

    ``transport_security`` 关掉 DNS rebinding 保护：那是「只监听本机回环」的桌面
    客户端用来防浏览器跨站打本地的。本服务绑 0.0.0.0、按 Host 白名单放行等于把
    内网 IP 直连的 OA 全判成非法请求，边界本来就在钥匙那一层。
    """
    from mcp.server.mcpserver import MCPServer
    from mcp.server.transport_security import TransportSecuritySettings

    server: MCPServer = build_server()
    return server.streamable_http_app(
        streamable_http_path="/",
        json_response=True,
        stateless_http=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=False),
    )


def mcp_lifespan(mcp_app):
    """MCP 应用的 lifespan（会话管理器的起停）。

    Starlette 不会替被 mount 的子应用跑 lifespan，所以主服务包自己那层时要把它一起
    带进来；漏了这一步，握手会炸成「Session manager is not running」。
    """
    return mcp_app.router.lifespan_context(mcp_app)


class BareMountPath:
    """把不带尾斜杠的 ``/mcp`` 改写成 ``/mcp/`` 再交给路由。

    实测出来的坑：Starlette 的 ``Mount("/mcp")`` 只吃 ``/mcp/...``，光 ``/mcp`` 压根不
    匹配，于是这个请求会顺着路由表往下掉，被前端那几条兜底路由接走 —— 线上量到的是
    ``POST /mcp`` → 405 ``Method Not Allowed``、``GET /mcp`` → 422 缺 ``x-user-id``。
    外部 Agent 配地址恰好就配到 ``http://<host>:8000/mcp`` 这一格（官方文档、各家
    客户端的默认写法都是不带斜杠的），所以「挂载路径 = /mcp」这句话要成立，得在这儿
    把它兜住。

    为什么不用 307 跳转：官方 MCP 客户端的传输层就是 httpx，而 httpx 默认
    ``follow_redirects=False``，跳一次等于给对方一个空响应 —— 比 405 更难查。

    只比一个字符串、只在 http 域内、只在完全相等时改写，别的请求一概不碰。
    """

    def __init__(self, app, path: str) -> None:
        self.app = app
        self.bare = path.rstrip("/")
        self.slashed = self.bare + "/"

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http" and scope["path"] == self.bare:
            scope = {**scope, "path": self.slashed,
                     "raw_path": self.slashed.encode("utf-8")}
        await self.app(scope, receive, send)


__all__ = ["BareMountPath", "MOUNT_PATH", "TOOL_NAMES", "attach", "build_mcp_app",
           "call_json", "mcp_lifespan"]
