# -*- coding: utf-8 -*-
"""出站地址那道闸（common/outbound.py）：拦谁、放谁，以及两处调用点真的接上了。

放行的判据不是「公网地址」，而是**宏视那条生产取图路必须活着**：OSS 内网端点解析到
100.118.28.x，和云元数据 100.100.100.200 同属 CGNAT 100.64/10，所以「禁私网」这种写法
会把真链路一起打死 —— 下面 ``test_oss_internal_still_allowed`` 就是钉这一条的。
"""
import asyncio
import os
import unittest
from types import SimpleNamespace
from unittest import mock

from common import callback, error_codes as ec, outbound, uploads


class UrlLiteralTest(unittest.TestCase):
    """只看字面那半关（不碰 DNS）：scheme / userinfo / 写死的 IP。"""

    BLOCKED = [
        "http://127.0.0.1:8000/healthz",
        "http://100.100.100.200/latest/meta-data/",
        "http://169.254.169.254/latest/meta-data/",
        "http://172.16.214.178:8000/api/ai/tasks",
        "http://192.168.1.1/admin",
        "http://10.0.0.5/",
        "file:///etc/passwd",
        "gopher://127.0.0.1:6379/_INFO",
        "http://user:pass@example.com/x",
        "http://[::1]/",
        "http://[fd00::1]/",
        "http://[::ffff:127.0.0.1]/",
        "",
    ]

    def test_blocked_literals(self):
        for url in self.BLOCKED:
            with self.subTest(url=url):
                self.assertIsNotNone(outbound.url_problem(url), f"这一条本该被拦：{url}")

    def test_oss_internal_still_allowed(self):
        """生产那条：OSS 内网端点（100.118.28.x，同属 CGNAT 但不该拦）。"""
        for url in ("http://100.118.28.44/hongshiai/x.jpeg",
                    "https://hongshiai.oss-cn-hangzhou-internal.aliyuncs.com/20250606%2F9403.jpeg",
                    "https://example.com/shot.jpeg"):
            with self.subTest(url=url):
                self.assertIsNone(outbound.url_problem(url))

    def test_sentence_says_why(self):
        """拦下来的那句话要说清是哪一类，别只回一个「不允许」。"""
        self.assertIn("回环", outbound.url_problem("http://127.0.0.1/x"))
        self.assertIn("100.100.0.0/16", outbound.url_problem("http://100.100.100.200/x"))
        self.assertIn("http/https", outbound.url_problem("file:///etc/passwd"))


class ResolveTest(unittest.TestCase):
    """域名要解析后再判：指向回环的域名不许因为「字面不是 IP」就放行。"""

    def test_localhost_resolves_to_loopback_and_is_blocked(self):
        problem = asyncio.run(outbound.check("http://localhost:8000/api/ai/tasks"))
        self.assertIsNotNone(problem)
        self.assertIn("解析到", problem)

    def test_literal_ip_skips_dns(self):
        self.assertIsNone(asyncio.run(outbound.check("http://100.118.28.44/x.jpeg")))


class CallSiteTest(unittest.TestCase):
    """两处调用点：取图下载与回调投递。都断在**发出去之前**。"""

    def test_fetch_image_bytes_refuses_metadata(self):
        """元数据端点不许被下载：这条不发任何网络请求，闸在下载之前。"""
        with self.assertRaises(ec.AlarmError) as ctx:
            asyncio.run(uploads.fetch_image_bytes("http://100.100.100.200/latest/meta-data/"))
        self.assertEqual(ctx.exception.code, ec.IMAGE_UNAVAILABLE)
        self.assertIn("不取", str(ctx.exception))

    def test_fetch_image_bytes_refuses_internal_service(self):
        with self.assertRaises(ec.AlarmError):
            asyncio.run(uploads.fetch_image_bytes("http://127.0.0.1:8000/healthz"))

    def test_callback_deliver_refuses_metadata(self):
        """投递器也不发：地址是对方给的，POST 到元数据就等于把签名头和报警正文交过去。"""
        ok, code, err = asyncio.run(callback.deliver(
            SimpleNamespace(callback_url="http://100.100.100.200/cb")))
        self.assertFalse(ok)
        self.assertIsNone(code)
        self.assertIn("回调地址不投", err or "")


class AllowlistTest(unittest.TestCase):
    """白名单那一格：对方接收端与我方同一个 VPC、或本机自测收在回环时，用它放行。"""

    KEY = "OUTBOUND_ALLOW_HOSTS"

    def setUp(self):
        self._old = os.environ.get(self.KEY)

    def tearDown(self):
        if self._old is None:
            os.environ.pop(self.KEY, None)
        else:
            os.environ[self.KEY] = self._old

    def test_listed_host_and_net_pass(self):
        os.environ[self.KEY] = "cb.internal.example, 172.16.0.0/12"
        self.assertIsNone(outbound.url_problem("http://172.16.214.178:8000/cb"))
        # 白名单里的主机名连解析都不做：替身域名在测线里本来就没有 DNS 记录
        self.assertIsNone(asyncio.run(outbound.check("http://cb.internal.example/cb")))

    def test_unlisted_metadata_still_blocked(self):
        os.environ[self.KEY] = "cb.internal.example"
        self.assertIsNotNone(outbound.url_problem("http://100.100.100.200/latest/meta-data/"))
        self.assertIsNotNone(asyncio.run(outbound.check("http://localhost:8000/")))

    def test_a_net_entry_does_not_sweep_the_whole_cgnat(self):
        """放行 OSS 内网那一段，不等于顺带放过同在 100.64/10 里的元数据。"""
        os.environ[self.KEY] = "100.118.0.0/16"
        self.assertIsNone(outbound.url_problem("http://100.118.28.44/x.jpeg"))
        self.assertIsNotNone(outbound.url_problem("http://100.100.100.200/x"))

    def test_empty_is_the_production_default(self):
        os.environ.pop(self.KEY, None)
        self.assertIsNotNone(outbound.url_problem("http://127.0.0.1:9099/hook"))


class DownloadShapeTest(unittest.TestCase):
    """下载侧那两条配套：不跟随重定向、边读边封顶。少任一条，上面那道闸都能被绕过去。"""

    def test_no_redirect_follow_and_cap_while_reading(self):
        seen: dict = {}

        class _Resp:
            status_code = 200

            def raise_for_status(self):
                pass

            async def aiter_bytes(self, chunk_size=None):
                yield b"x" * (uploads.MAX_IMAGE_BYTES + 1)

        class _Ctx:
            async def __aenter__(self):
                return _Resp()

            async def __aexit__(self, *exc):
                return False

        class _Client:
            def __init__(self, *a, **kw):
                seen.update(kw)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            def stream(self, method, url):
                seen["url"] = url
                return _Ctx()

        with mock.patch.object(uploads.httpx, "AsyncClient", _Client):
            with self.assertRaises(ec.AlarmError) as ctx:
                asyncio.run(uploads.fetch_image_bytes("http://100.118.28.44/big.jpg"))
        self.assertIs(seen.get("follow_redirects"), False,
                      "跟随重定向 = 对方一个 302 就能把这道闸绕过去")
        self.assertEqual(seen.get("url"), "http://100.118.28.44/big.jpg")
        self.assertEqual(ctx.exception.code, ec.IMAGE_UNAVAILABLE)
        self.assertIn("就断了", ctx.exception.detail, "超封顶那句要说清是读到一半断的")


if __name__ == "__main__":
    unittest.main()
