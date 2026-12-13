# -*- coding: utf-8 -*-
"""安全响应头：给发布面上的每一条响应统一盖一层。

为什么要有这一层（11-26 渗透报告第 7 条）
----------------------------------------
``/web`` 与 ``/h5`` 都是**同源**页面，而后台会话 cookie 就挂在这个源上。上传目录里落着
客户材料，取件口只放图片后缀 —— 那是另一道闸（见 ``api/upload.py``），但两道闸都可能有
漏的时候：只要有任何一处把用户给的文本原样塞进页面（H5 会把 ``image_url``、区域名、
客户自己写的规则名显示出来），一条内联脚本就等于以登录身份调 ``/api/admin/*``。
响应头这一层是第三道闸，且是**最便宜的那道**：它不需要每个页面自己记得写。

三条口径
--------
1. **CSP 只给同源，内联脚本单独放行两处**：``/h5`` 那份交付模拟页和 ``/api/qc/`` 那页
   是手写单文件页面，脚本写在 ``<script>`` 标签里；管理台 ``/web`` 是 Vite 打出来的
   外链包，不需要也不该给它这个例外。扫过一遍：两个页面都没有引用任何 CDN 资源，
   所以 ``default-src 'self'`` 不会把页面打空。
2. **HSTS 只在这次请求确实是 HTTPS 时才发**：这台 ECS 现在是纯 HTTP，先发 HSTS 等于
   让浏览器把明文那一次记进「以后只能走 https」的名单，反而把人锁在门外。协议判定
   复用 ``admin._is_https``（直连 scheme 或反代的第一跳 ``X-Forwarded-Proto``）。
3. **默认谁都不许被嵌（``frame-ancestors 'none'`` + ``X-Frame-Options: DENY``）**：挡的是
   「把后台页面嵌进别人页面再骗点击」这一类。
   **唯一的例外是 ``/h5``**：管理台的 AI 值守模拟页 ① 那一栏就是 ``<iframe src="/h5/index.html">``
   —— 同源嵌交付物那一份，客户在真机上看到什么这一栏就是什么。被拦的判据在**被嵌那一页**的头上，
   所以「none」会把自家这一嵌一起拦掉（11-29 实测：① 整栏空白，控制台报
   ``Framing 'http://…:8000/' violates frame-ancestors 'none'``）。改成 ``'self'`` /
   ``SAMEORIGIN``：自家嵌得动，别人家仍然嵌不了，防点击劫持的目的一点没让。
"""
from __future__ import annotations

#: 需要放行内联脚本的路径前缀（手写单文件页面）。加进来之前先确认它真的在页面里写了
#: ``<script>`` 而不是外链 —— 每多一处例外，CSP 就少守一片地方。
# ``/hstest`` 与 ``/h5`` 同一条理由：那是一份**单文件交付页**（内联样式与脚本），
# 发给更多人测语料用的，不在页面里再拆一份外链 js/css（拆了就得管缓存与版本对齐，
# 而这一屏只有 HTML 一个文件才好发）。范围只放到这两个前缀，别的面照旧不吃内联。
INLINE_SCRIPT_PREFIXES = ("/h5", "/hstest")
# 12-13 R4-9：原来还放行 `/api/qc/` —— 那个页面已经不在代码里（全库 grep 无引用），
# 安全例外留给一个不存在的页面，等于给 `/api/qc/` 下面将来挂的任何东西预先开了内联脚本。

#: 允许被**同源**页面嵌入的路径前缀。只有自家管理台嵌交付 H5 这一处真实用法；
#: 加进来之前要先确认这个页面确实是被同源 iframe 用的，否则保持默认「谁都不许」。
FRAME_SELF_PREFIXES = ("/h5",)

#: 允许回连的本机服务地址：那份 H5 支持从桌面双击打开（``file://``），此时接口地址是
#: 页面里写死的 ``http://127.0.0.1:8000``；管理台本地联调也常出现「页面开在一个端口、
#: 接口指向 8000」。不给这两条，CSP 会把它们一起打空 —— 只放开本机端口，不放开通配。
_LOCAL_SERVICE = "http://127.0.0.1:8000 http://localhost:8000"

def _policy(*, inline: bool, ancestors: str) -> str:
    """拼一条 CSP。只有两处按页面性质变：脚本要不要放行内联、允许被谁嵌。"""
    parts = ["default-src 'self'",
             # 上传件在页面上是靠 `URL.createObjectURL(响应 blob)` 显示的，那串地址是
             # ``blob:`` 开头、不是同源 URL —— 只写 ``default-src 'self'`` 时浏览器会
             # 拦掉这张图（12-07 宏视在台上撞的就是这个：接口 200、字节也拿到了，画面却是黑的，
             # 页面那句提示还把它说成「本机服务没起」）。blob 只能由同源 fetch 造出来，
             # 放开它不引入外部来源。
             "img-src 'self' blob:"]
    if inline:
        parts += ["script-src 'self' 'unsafe-inline'", "style-src 'self' 'unsafe-inline'"]
    parts += [f"connect-src 'self' {_LOCAL_SERVICE}",
              f"frame-ancestors '{ancestors}'",
              "object-src 'none'", "base-uri 'self'", "form-action 'self'"]
    return "; ".join(parts)


BASE_HEADERS = {
    # 上传件按图片后缀白名单发，万一某天后缀判定被绕过，这一条让它不被当脚本执行。
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    # 默认什么都只从同源取；脚本与可嵌范围在下面按路径分支。
    "Content-Security-Policy": _policy(inline=False, ancestors="none"),
}

#: 一年 + includeSubDomains。只有 HTTPS 响应才带（见模块文档第 2 条）。
HSTS_HEADER = ("Strict-Transport-Security", "max-age=31536000; includeSubDomains")


def _starts(path: str, prefixes) -> bool:
    """按**路径边界**匹配：``/h5`` 命中 ``/h5``、``/h5/index.html``，但不命中 ``/h5x``。

    12-10 加 ``/hstest`` 时补的：原来是裸 ``startswith``，于是 ``/hstestx/…`` 这种
    没人打算放行的路径也拿到了内联脚本例外 —— 这两份例外是给手写单文件页的，
    多给一个前缀就等于多开一处 CSP 缺口。
    """
    for prefix in prefixes:
        if path == prefix or path.startswith(prefix.rstrip("/") + "/"):
            return True
    return False


def _framed_by_us(path: str) -> bool:
    """这一页是不是自家管理台要嵌的那一份（判据见模块文档第 3 条的例外）。"""
    return _starts(path, FRAME_SELF_PREFIXES)


def policy_for(path: str) -> str:
    """这一条响应该带哪条 CSP：内联脚本与可嵌范围各按路径分支。"""
    return _policy(inline=_starts(path, INLINE_SCRIPT_PREFIXES),
                   ancestors="self" if _framed_by_us(path) else "none")


def frame_options_for(path: str) -> str:
    """老浏览器的回退头，必须与 CSP 里的 ``frame-ancestors`` 同一支笔，不能一边 self 一边 DENY。"""
    return "SAMEORIGIN" if _framed_by_us(path) else "DENY"


def _is_https(scope: dict) -> bool:
    """直连是 https，或反代明确说它前面那一跳是 https（只认第一跳，理由同 admin._is_https）。"""
    if scope.get("scheme") == "https":
        return True
    for raw_name, raw_value in scope.get("headers") or ():
        if raw_name.decode("latin-1").lower() != "x-forwarded-proto":
            continue
        first = raw_value.decode("latin-1").split(",")[0].strip().lower()
        return first == "https"
    return False


class SecurityHeaders:
    """纯 ASGI 中间件：给每条响应补上那几个头，业务代码一处都不用记。"""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        https = _is_https(scope)

        async def _send(message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers") or ())
                have = {name.decode("latin-1").lower() for name, _ in headers}
                wanted = dict(BASE_HEADERS)
                wanted["Content-Security-Policy"] = policy_for(path)
                wanted["X-Frame-Options"] = frame_options_for(path)
                if https and "strict-transport-security" not in have:
                    wanted[HSTS_HEADER[0]] = HSTS_HEADER[1]
                headers += [(name.lower().encode("latin-1"), value.encode("latin-1"))
                            for name, value in wanted.items()
                            if name.lower() not in have]
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, _send)
