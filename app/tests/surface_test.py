# -*- coding: utf-8 -*-
"""入口面白名单测线：这台服务对外只有那几张口，上游控制台那一整片必须 404。

跑法::

    python app/tests/surface_test.py

为什么单独一套：11-19 那份渗透报告的 1/2/3/6/7/8 六条全落在上游 ``create_app``
顺带挂出来的端点上（``/agent/``、``/credential/``、``/health``、``/docs``、
``/openapi.json``、``/hub/mcp``）。这一套钉的是「它们现在从公网上打不通」——
判据用真 HTTP 往返，不去翻路由表：这版 fastapi 把 ``include_router`` 收成了
``_IncludedRouter``，翻表看不见上游那些路径，只有发一个请求才知道它到底通不通。
"""
import os
import shutil
import sys
import tempfile
import unittest
from unittest.async_case import IsolatedAsyncioTestCase

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

os.environ.setdefault("FLOW_RUNTIME", "off")   # 不拉 worker，这套只测入口

import httpx  # noqa: E402

from api._security import (INLINE_SCRIPT_PREFIXES, SecurityHeaders, _starts,  # noqa: E402
                             frame_options_for, policy_for)
from api._surface import SurfaceAllowlist  # noqa: E402

#: 渗透报告里被点名的上游端点，一个都不该从公网打到东西
BLOCKED = (
    "/agent/", "/agent/schema", "/credential/", "/credential/schemas",
    "/sessions/?agent_id=x", "/chat/", "/schedule/", "/skill", "/mcp",
    "/model/?provider=dashscope", "/hub/mcp", "/hub/skill",
    "/health", "/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json",
    "/workspaces/", "/teams/",
)


class AllowlistLogicTest(unittest.TestCase):
    """纯函数那一层：前缀判断不能把 ``/api`` 之外的东西放进来。"""

    def test_allowed_prefixes(self) -> None:
        for p in ("/api/ai/recognize", "/api/admin/tasks", "/api/tenant/usage",
                  "/api/flow/list", "/api/upload", "/web/", "/web", "/h5/", "/h5flow/",
                  "/h5flow/app.js", "/healthz", "/"):
            self.assertTrue(SurfaceAllowlist.allowed(p), p)

    def test_blocked_paths(self) -> None:
        for p in BLOCKED:
            self.assertFalse(SurfaceAllowlist.allowed(p.split("?")[0]), p)

    def test_lookalikes_are_blocked(self) -> None:
        """``/apifoo``、``/webhook`` 这种「前缀撞车」不能混进来。"""
        for p in ("/apifoo", "/webhook", "/h5x", "/h5flowx", "/h5flowx/app.js",
                  "/healthz2", "/apiX/1"):
            self.assertFalse(SurfaceAllowlist.allowed(p), p)


class CorsKnobTest(unittest.TestCase):
    """跨域那一格默认不加中间件；要加必须显式列来源。"""

    def test_default_is_no_cors_middleware(self) -> None:
        saved = os.environ.pop("CORS_ALLOW_ORIGINS", None)
        try:
            import main
            self.assertEqual(main._extra_middlewares(), [])
        finally:
            if saved is not None:
                os.environ["CORS_ALLOW_ORIGINS"] = saved

    def test_listed_origins_come_back_narrow(self) -> None:
        import main

        os.environ["CORS_ALLOW_ORIGINS"] = "https://qc.example.com, https://other.example"
        try:
            mw = main._extra_middlewares()
        finally:
            os.environ.pop("CORS_ALLOW_ORIGINS", None)
        self.assertEqual(len(mw), 1)
        kwargs = mw[0].kwargs
        self.assertEqual(kwargs["allow_origins"], ["https://qc.example.com", "https://other.example"])
        self.assertNotIn("*", kwargs["allow_origins"], "通配来源不许再出现")
        self.assertNotIn("*", kwargs["allow_headers"], "通配请求头不许再出现")
        self.assertFalse(kwargs["allow_credentials"],
                         "通配来源 + 带凭证是浏览器禁止的组合，别留这种配置")


class _HttpBase(IsolatedAsyncioTestCase):  # noqa: PLW1641 - 抽象架子，测试方法在子类里
    """真发请求的公共架子：临时 SQLite + 一把测线自己的密钥，绝不碰开发库那台共享 RDS。

    ``ASGITransport`` 只能配异步客户端（同步 ``httpx.Client`` 在 ``__enter__`` 就抛），
    所以这两套都是异步用例，app 在 ``asyncSetUp`` 里取一次。
    """

    async def asyncSetUp(self) -> None:
        import main
        self.app = main.app
        # ASGITransport 不跑 lifespan，接口要读任务库就会撞「没连库」：
        # 给这套测线自己起一个临时 SQLite，绝不碰开发库那台共享 RDS。
        self.tmpdir = tempfile.mkdtemp(prefix="surface_")
        self._saved = {k: os.environ.get(k) for k in ("FLOW_DB_URL", "API_KEY")}
        os.environ["FLOW_DB_URL"] = "sqlite+aiosqlite:///" + os.path.join(
            self.tmpdir, "surface.db").replace("\\", "/")
        os.environ["API_KEY"] = "sk-surface-test"
        from common import settings, task_db
        await task_db.init_db()
        settings.invalidate()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="http://svc", timeout=10)

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        from common import settings, task_db
        await task_db.dispose_db()
        settings.invalidate()
        for key, val in self._saved.items():
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def _get(self, path: str, **kw) -> httpx.Response:
        return await self.client.get(path, **kw)

    async def test_upstream_surface_is_gone(self) -> None:
        for path in BLOCKED:
            r = await self._get(path)
            self.assertEqual(r.status_code, 404, f"{path} 还能打到（{r.status_code}）")

    async def test_our_surface_still_answers(self) -> None:
        """这些口的状态码本身由各自的鉴权决定，这里钉的是「没被白名单误杀」。"""
        self.assertIn((await self._get("/api/flow/list")).status_code, (200, 401),
                      "业务口被白名单误杀了")
        self.assertEqual((await self._get("/api/admin/session")).status_code, 200)
        self.assertIn((await self._get("/web/")).status_code, (200, 307))
        self.assertIn((await self._get("/h5/")).status_code, (200, 307, 404))

    async def test_healthz_says_only_ok(self) -> None:
        r = await self._get("/healthz")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(set(body), {"status"}, f"探活口多给了字段：{set(body)}")
        text = r.text.lower()
        for leak in ("version", "component", "storage", "message_bus", "2.0."):
            self.assertNotIn(leak, text, f"/healthz 里漏了 {leak!r}")


class SurfaceHttpTest(_HttpBase):
    """真发请求：上游那些口必须 404，我们自己的照旧能通。"""


class SecurityHeadersTest(_HttpBase):
    """11-26 报告第 7 条：那几个安全头得由中间件统一盖，不能指望每个页面自己写。"""

    async def test_every_response_carries_the_basics(self) -> None:
        for path in ("/healthz", "/web/", "/api/admin/session", "/docs"):
            r = await self._get(path)
            self.assertEqual(r.headers.get("x-content-type-options"), "nosniff", path)
            self.assertEqual(r.headers.get("x-frame-options"), "DENY", path)
            self.assertEqual(r.headers.get("referrer-policy"), "same-origin", path)
            csp = r.headers.get("content-security-policy", "")
            self.assertIn("default-src 'self'", csp, path)
            self.assertIn("frame-ancestors 'none'", csp, path)
            self.assertIn("object-src 'none'", csp, path)

    async def test_uploaded_images_can_still_be_painted(self) -> None:
        """``img-src`` 必须放行 ``blob:``：上传件在页面上是靠 blob URL 显示的。

        12-07 宏视在台上撞的：接口 200、字节拿到了，画面却是黑的 —— 只写
        ``default-src 'self'`` 时浏览器拦掉 ``blob:`` 的图，而 H5 那句提示当时还把它
        说成「本机服务没起，或上传目录被清过」，把人往错的方向支。
        """
        for path in ("/h5/index.html", "/web/"):
            r = await self._get(path)
            csp = r.headers.get("content-security-policy", "")
            self.assertIn("img-src 'self' blob:", csp, "%s：%s" % (path, csp))
            # 但不放开外部来源，也不放 data:（这一页没用过 data URL 显示图）
            self.assertNotIn("img-src *", csp, path)
            self.assertNotIn("data:", csp.split("img-src")[1].split(";")[0], path)

    async def test_the_h5_page_stays_framable_by_our_own_console(self) -> None:
        """管理台 ① 那一栏是 ``<iframe src="/h5/index.html">``，同源嵌自家交付页。

        拦人的判据在**被嵌那一页**的头上：11-26 加安全头时给每条响应都发了
        ``frame-ancestors 'none'``，于是 11-29 那一栏整块空白，控制台报
        ``Framing 'http://…:8000/' violates frame-ancestors 'none'``。
        这一条钉住例外：H5 允许被同源嵌，内联脚本例外也还在。
        """
        r = await self._get("/h5/index.html")
        csp = r.headers.get("content-security-policy", "")
        self.assertIn("frame-ancestors 'self'", csp, "自家页面嵌不了自家页面，等于把链的第一屏打死")
        self.assertNotIn("frame-ancestors 'none'", csp)
        self.assertEqual(r.headers.get("x-frame-options"), "SAMEORIGIN")
        self.assertIn("script-src 'self' 'unsafe-inline'", csp)

    async def test_the_exception_is_only_h5(self) -> None:
        """例外只给 H5 那一页：后台、接口、健康检查仍然谁都不许嵌。"""
        for path in ("/web/", "/api/admin/session", "/healthz", "/docs"):
            r = await self._get(path)
            self.assertIn("frame-ancestors 'none'",
                          r.headers.get("content-security-policy", ""), path)
            self.assertEqual(r.headers.get("x-frame-options"), "DENY", path)
        self.assertEqual(frame_options_for("/h5/index.html"), "SAMEORIGIN")
        self.assertFalse(_starts("/api/qc/view", INLINE_SCRIPT_PREFIXES),
                         "qc_view 那页已经不在代码里，内联例外要一起收掉（12-13 R4-9）")

    async def test_inline_scripts_are_allowed_only_on_the_hand_written_pages(self) -> None:
        """管理台是外链包，不给内联例外；只有手写的 H5 与调试台那两页放行内联脚本。"""
        web = (await self._get("/web/")).headers.get("content-security-policy", "")
        self.assertNotIn("script-src 'self' 'unsafe-inline'", web,
                         "/web 不需要内联脚本例外，给了就等于把 CSP 的脚本那一半关掉")
        self.assertIn("script-src 'self' 'unsafe-inline'",
                      policy_for("/h5/index.html"), "H5 那份单文件页面会被自家脚本挡住")
        self.assertNotIn("script-src 'self' 'unsafe-inline'", policy_for("/api/qc/view"),
                         "qc_view 页面已删，内联例外跟着收（12-13 R4-9）")
        # 宏视测试语料页也是单文件交付页，同一条例外（加了它才跑得起来，否则自家脚本被 CSP 挡死）
        self.assertIn("script-src 'self' 'unsafe-inline'", policy_for("/hstest/index.html"))
        # 但例外只到这三个前缀：别的路径拿到内联脚本放行，就等于把 CSP 的脚本那一半关了
        for other in ("/", "/api/ai/intent", "/hstestx/index.html", "/web/index.html"):
            self.assertNotIn("script-src 'self' 'unsafe-inline'", policy_for(other), other)

    async def test_hsts_only_over_https(self) -> None:
        """这台 ECS 现在是纯 HTTP：先发 HSTS 会把明文那次记进「只能走 https」的名单。"""
        self.assertNotIn("strict-transport-security", (await self._get("/healthz")).headers)
        secure = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="https://svc", timeout=10)
        forwarded = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://svc", timeout=10,
            headers={"X-Forwarded-Proto": "https"})
        self.addAsyncCleanup(secure.aclose)
        self.addAsyncCleanup(forwarded.aclose)
        r = await secure.get("/healthz")
        self.assertIn("max-age=31536000", r.headers.get("strict-transport-security", ""),
                      "直连 https 就该带 HSTS")
        r = await forwarded.get("/healthz")
        self.assertIn("max-age=31536000", r.headers.get("strict-transport-security", ""),
                      "反代说前面是 https 也要带")


if __name__ == "__main__":
    unittest.main(verbosity=2)
