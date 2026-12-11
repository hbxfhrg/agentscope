# -*- coding: utf-8 -*-
"""入口面白名单：这台服务对外只发我们自己的那几张口。

为什么要有这一层
----------------
``main.py`` 用上游 ``agentscope.app.create_app`` 起应用，那套框架会连带挂上
``/agent/``、``/credential/``、``/sessions/``、``/chat/``、``/schedule/``、``/skill``、
``/mcp``、``/model/``、``/hub/*``、``/health``、``/docs``、``/redoc``、``/openapi.json``
二十多个端点。它们属于上游的**开发期控制台**，身份方案是客户端自声明的
``x-user-id``（上游 openapi 自己写着「临时方案，将替换为 JWT」），``/credential/``
还会明文回显保存的大模型 Key。11-19 那份渗透测试的 1/2/3/6/7/8 五条全部落在这一片。

而我们真正要发的东西只有：对客两个接口（``/api/ai/*``）、租户门户（``/api/tenant/*``）、
后台（``/api/admin/*``、``/api/flow/*``）、上传件（``/api/upload*``）和前端
（``/web``、``/h5``、``/h5flow``、``/hstest``）。前端全部请求路径扫过一遍，**没有一处引用上面那些上游路径**。

为什么是中间件而不是一根根摘路由
--------------------------------
这版 fastapi（0.150）把 ``include_router`` 收成了 ``_IncludedRouter`` 对象，顶层
``app.routes`` 里看不见上游那些路径 —— 想按路径过滤就得先递归拆框架内部结构，
拆出来的结果还会随版本漂。白名单是反过来的写法：**只放行认得的前缀，其余一律 404**，
以后上游多加一个端点也不会悄悄出现在公网上，这正是这次要的效果。

404 而不是 401
--------------
对不在发布面上的路径回 401，等于告诉扫描器「这儿有东西，只是你没权限」；
回 404 与「这个服务压根没有这个口」不可区分，不给攻击面地图。
"""
from __future__ import annotations

#: 这台机器对外发布的路径前缀。加新业务口时改这里，并在测线里补一条。
ALLOW_PREFIXES = (
    "/api/",      # 对客接口 + 租户门户 + 后台 + 编排台 + 上传件
    "/web",       # 管理台前端（同源托管）
    "/h5",        # H5 设置界面模拟
    "/h5flow",    # 对话式规则配置（逐格确认那一档的新页，12-11）
    "/hstest",    # 宏视测试语料页（只有配置那一段，没有识别候选区域）
    "/healthz",   # 给部署侧探活留的一格：只回 ok，不带组件清单和版本
)
#: 根路径单独放行：浏览器敲裸地址时由前端路由兜到 /web。
ALLOW_EXACT = {"/", ""}


class SurfaceAllowlist:
    """纯 ASGI 中间件：不在发布面上的路径直接 404，不进任何业务路由。"""

    def __init__(self, app) -> None:
        self.app = app

    @staticmethod
    def allowed(path: str) -> bool:
        if path in ALLOW_EXACT:
            return True
        return any(path == p or path.startswith(p if p.endswith("/") else p + "/")
                   for p in ALLOW_PREFIXES)

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or self.allowed(scope.get("path", "")):
            await self.app(scope, receive, send)
            return
        body = b'{"detail":"Not Found"}'
        await send({
            "type": "http.response.start",
            "status": 404,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
            ],
        })
        await send({"type": "http.response.body", "body": body})
