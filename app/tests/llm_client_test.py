# -*- coding: utf-8 -*-
"""模型调用层（common/llm_client.py）的测试：超时、思考开关、重试形状。

跑法::

    python app/tests/llm_client_test.py
    python -m unittest tests.llm_client_test   （在 app/ 目录下）

三块都对着「线上真出过的事故」写，第四块对着「以前算不清的账」写：

1. **超时从哪来**：以前写死 60 秒，长 prompt 的正常返回被掐成「调用失败」，
   现在取值是 显式传参 > 设置中心 LLM_TIMEOUT_SECS > 120 秒；
2. **enable_thinking 按模型族下发**：qwen3.x 默认开思考必须显式关；把这个参数硬塞给
   上一代 qwen-max 实测会 210 秒 / 8,192 token / 非法 JSON，所以不能全局发；
3. **两类重试的差别**：传输层失败原样重发（prompt 一个字都不变），模型答坏了才回灌
   错误。回灌错误给超时只会让 prompt 一轮比一轮长；
4. **真实 token 账**：成本以前靠「字数 × 系数」倒推，缓存命中没有只能信文档。现在
   从 ``usage`` / ``prompt_tokens_details.cached_tokens`` 取，重试的每一遍都算进同一个
   桶 —— 网关没回这个字段时记「没统计到」，不记成「命中率 0」；
5. **默认档从哪来**：不带模型名的调用吃 ``default_model()``，取值是
   设置中心 DASHSCOPE_MODEL > ``.env`` > qwen-max，换档不用重启进程；
6. **``model_json`` 的失败形态**：文本质检 / 工牌质检共用的那一条腿，四种「没拿到」
   （没有 key、接口报错、JSON 不合法、缺必需的 key）都只报 ``ok=False`` 加一句原因。

不起网络：httpx.AsyncClient 整个换掉，只验发出去的 payload 和超时值。
"""
import asyncio
import os
import sys
import unittest
from unittest.async_case import IsolatedAsyncioTestCase
from unittest import mock

import httpx

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from common import llm_client as ll  # noqa: E402
from common import settings  # noqa: E402


class _Resp:
    def __init__(self, body):
        self._body = body

    def raise_for_status(self):
        pass

    def json(self):
        return self._body


class _FakeClient:
    """替掉 httpx.AsyncClient：记下这次的超时值和真正发出去的 payload。"""

    def __init__(self, sink, timeout=None, body=None, **kw):
        self.sink = sink
        self.body = body
        sink["timeout"] = timeout

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, json=None, headers=None):
        self.sink["payload"] = json
        return _Resp(self.body or {"choices": [{"message":
                                                {"content": '{"items": []}'}}]})


def _patch_client(sink):
    return mock.patch.object(ll.httpx, "AsyncClient",
                             lambda **kw: _FakeClient(sink, **kw))


class GzipBodyWithoutHeaderTest(IsolatedAsyncioTestCase):
    """上游偶发：体是 gzip，但没写 Content-Encoding —— 这句不能变成「不支持」。"""

    async def test_gzipped_body_is_read_back_when_the_header_is_missing(self):
        import gzip
        body = gzip.compress(b'{"choices": [{"message": {"content": "ok"}}]}')

        class _R:
            content = body

            def raise_for_status(self):
                pass

            def json(self):
                raise UnicodeDecodeError("utf-8", body, 1, 2, "invalid start byte")

        async def fake_post(*a, **kw):
            return _R()

        class _C:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return type("X", (), {"post": staticmethod(fake_post)})()

            async def __aexit__(self, *exc):
                return False

        with mock.patch.object(ll.httpx, "AsyncClient", _C),              mock.patch.object(ll, "get_api_key", lambda: "k"):
            got = await ll.chat_completion("sys", "user", model="qwen-max")
        self.assertEqual(got, "ok")


class ThinkingSwitchTest(unittest.TestCase):
    """``enable_thinking`` 只对认这个参数的模型族下发。"""

    def test_new_generation_models_accept_the_switch(self):
        for name in ("qwen3.8-flash", "qwen3.7-plus", "qwen3-max", "QWEN3.6-TURBO",
                     "qwen4-max"):
            self.assertTrue(ll.accepts_thinking_switch(name), name)

    def test_legacy_models_do_not_accept_the_switch(self):
        for name in ("qwen-max", "qwen-plus", "qwen-turbo", "qwen-audio-turbo", "", None):
            self.assertFalse(ll.accepts_thinking_switch(name), name)

    def test_two_digit_numbers_are_left_to_the_registry(self):
        """族判只到个位数：qwen10 那一代认不认，得由清单那一行说话。"""
        for name in ("qwen10-max", "qwen2.5-plus", "deepseek-v3"):
            self.assertFalse(ll.accepts_thinking_switch(name), name)

    def test_qwen4_gets_the_switch_with_an_empty_registry(self):
        """交付环境第一天清单里一行都没有，点高档也必须把「关思考」发出去。

        族判只认 ``qwen3`` 开头的时候，``qwen4-max`` 这一路实跑出去的是
        ``enable_thinking=null``（原文 ``logs/e2e_tier_capture.out`` 第 250 行），而它默认
        开思考 —— 回执上看不出区别，账上多花 3.5 倍。所以这条钉的是**没有清单参与**时
        的 payload，用 vl 那一路打：报警链路的档位就落在这里。
        """
        sink = {}
        with mock.patch.object(ll.models, "thinking_of", return_value=None), \
                _patch_client(sink), mock.patch.dict(os.environ,
                                                     {"DASHSCOPE_API_KEY": "k"}):
            asyncio.run(ll.vl_completion("s", "u", "https://oss.example.com/a.jpg",
                                         model="qwen4-max", enable_thinking=False))
        self.assertIs(sink["payload"]["enable_thinking"], False)

    def test_switch_not_sent_to_legacy_model_even_when_asked(self):
        sink = {}
        with _patch_client(sink), mock.patch.dict(os.environ,
                                                  {"DASHSCOPE_API_KEY": "k"}):
            asyncio.run(ll.chat_completion("s", "u", model="qwen-max",
                                           enable_thinking=False))
        self.assertNotIn("enable_thinking", sink["payload"])

    def test_switch_sent_to_new_model_with_the_asked_value(self):
        sink = {}
        with _patch_client(sink), mock.patch.dict(os.environ,
                                                  {"DASHSCOPE_API_KEY": "k"}):
            asyncio.run(ll.chat_completion("s", "u", model="qwen3.8-flash",
                                           enable_thinking=False))
        self.assertIs(sink["payload"]["enable_thinking"], False)


class DefaultModelTest(unittest.TestCase):
    """默认大模型这一档：**设置中心 > .env 的 DASHSCOPE_MODEL > 代码兜底 qwen-max**。

    2026-10-28 以前它只读环境变量，换一档要重启进程，而吃这一档的是六个不带模型名的
    文本调用（文本质检两步、工牌质检一步、打标两步、摘要一步）——它们自己没有模型开关，
    改一次 .env 等于「等下一次启动才知道成了没」。现在收进设置中心，热读。
    """

    def setUp(self):
        self._saved = settings._vals.get("DASHSCOPE_MODEL")
        settings._vals.pop("DASHSCOPE_MODEL", None)
        self.addCleanup(self._restore)

    def _restore(self):
        settings._vals.pop("DASHSCOPE_MODEL", None)
        if self._saved is not None:
            settings._vals["DASHSCOPE_MODEL"] = self._saved

    def test_env_value_is_used_when_the_settings_center_is_silent(self):
        """页面没设过 = 照旧跟 .env，这一层不能把老部署方式弄坏。"""
        with mock.patch.dict(os.environ, {"DASHSCOPE_MODEL": "qwen3.8-flash"}):
            self.assertEqual(ll.default_model(), "qwen3.8-flash")

    def test_the_settings_center_wins_over_env(self):
        settings._vals["DASHSCOPE_MODEL"] = "qwen3.7-plus"
        with mock.patch.dict(os.environ, {"DASHSCOPE_MODEL": "qwen3.8-flash"}):
            self.assertEqual(ll.default_model(), "qwen3.7-plus")

    def test_the_code_fallback_when_neither_layer_says_anything(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(ll.default_model(), "qwen-max")

    def test_a_change_is_seen_without_a_restart(self):
        """同进程改一次就读到新值；「热」是秒级~一个刷新周期，不是下一行代码就变。"""
        with mock.patch.dict(os.environ, {"DASHSCOPE_MODEL": "qwen-max"}):
            self.assertEqual(ll.default_model(), "qwen-max")
            settings._vals["DASHSCOPE_MODEL"] = "qwen3.8-flash"
            self.assertEqual(ll.default_model(), "qwen3.8-flash")

    def test_a_call_without_a_model_takes_this_tier(self):
        sink = {}
        settings._vals["DASHSCOPE_MODEL"] = "qwen3.7-plus"
        with _patch_client(sink), mock.patch.dict(os.environ,
                                                  {"DASHSCOPE_API_KEY": "k"}):
            asyncio.run(ll.chat_completion("s", "u"))
        self.assertEqual(sink["payload"]["model"], "qwen3.7-plus")

    def test_the_value_is_shape_checked_when_it_is_written(self):
        """填错一个词同时波及六个调用点，报错却出在网关那一侧——所以写入时就拒。

        留空永远是合法的：那是「恢复默认、回落 .env」的写法，不是一个坏值。
        """
        self.assertEqual(settings.validate("DASHSCOPE_MODEL", " qwen3.8-flash "),
                         "qwen3.8-flash")
        self.assertEqual(settings.validate("DASHSCOPE_MODEL", ""), "")
        for bad in ("通义千问", "qwen max", "qwen-plus, qwen-max"):
            with self.assertRaises(settings.SpecError):
                settings.validate("DASHSCOPE_MODEL", bad)


class TimeoutTest(unittest.TestCase):
    def _clear_override(self):
        settings._vals.pop("LLM_TIMEOUT_SECS", None)

    def test_explicit_argument_wins(self):
        self.assertEqual(ll._request_timeout(15), 15.0)

    def test_settings_center_value_is_used_when_not_passed(self):
        self._clear_override()
        settings._vals["LLM_TIMEOUT_SECS"] = "45"
        try:
            self.assertEqual(ll._request_timeout(), 45.0)
        finally:
            self._clear_override()

    def test_missing_spec_falls_back_to_120_not_crash(self):
        """配置读不到也必须给出一个能用的超时：这条路径在热路径上，不能抛。"""
        self._clear_override()
        with mock.patch.object(settings, "get_int",
                               side_effect=KeyError("LLM_TIMEOUT_SECS")):
            self.assertEqual(ll._request_timeout(), 120.0)

    def test_spec_default_is_120_secs_and_hot(self):
        spec = settings.SPEC["LLM_TIMEOUT_SECS"]
        self.assertEqual(spec["default"], 120)
        self.assertTrue(spec["hot"])
        # 60 秒这个坑不能再回来
        self.assertGreaterEqual(spec["default"], 90)

    def test_client_is_built_with_the_resolved_timeout(self):
        sink = {}
        self._clear_override()
        settings._vals["LLM_TIMEOUT_SECS"] = "33"
        try:
            with _patch_client(sink), mock.patch.dict(os.environ,
                                                      {"DASHSCOPE_API_KEY": "k"}):
                asyncio.run(ll.chat_completion("s", "u", model="qwen-max"))
            self.assertEqual(sink["timeout"], 33.0)
        finally:
            self._clear_override()

    def test_thinking_gets_at_least_the_floor_even_on_the_default_timeout(self):
        """开思考实测 92~137 秒：默认 120 秒兜不住，代码必须自己抬下限。"""
        self._clear_override()
        self.assertLess(settings.get_int("LLM_TIMEOUT_SECS"),
                        ll.THINKING_TIMEOUT_FLOOR)
        self.assertEqual(ll._request_timeout(thinking=True),
                         ll.THINKING_TIMEOUT_FLOOR)

    def test_an_explicitly_larger_timeout_survives_the_floor(self):
        self.assertEqual(ll._request_timeout(600, thinking=True), 600.0)

    def test_legacy_model_asking_for_thinking_does_not_get_the_floor(self):
        """上一代模型压根不吃这个参数，也不该因为「上层要思考」就把超时改掉。"""
        self.assertEqual(ll._request_timeout(None, thinking=False),
                         ll._request_timeout(None))

    def test_chat_completion_applies_the_floor_when_thinking_is_really_sent(self):
        sink = {}
        self._clear_override()
        with _patch_client(sink), mock.patch.dict(os.environ,
                                                  {"DASHSCOPE_API_KEY": "k"}):
            asyncio.run(ll.chat_completion("s", "u", model="qwen3.8-flash",
                                           enable_thinking=True))
        self.assertIs(sink["payload"]["enable_thinking"], True)
        self.assertEqual(sink["timeout"], ll.THINKING_TIMEOUT_FLOOR)


class RetryShapeTest(IsolatedAsyncioTestCase):
    """传输层重试和格式重试走两条路，形状必须不一样。"""

    async def asyncSetUp(self):
        self._backoff = ll._RETRY_BACKOFF
        ll._RETRY_BACKOFF = 0.0          # 单测不等退避

    async def asyncTearDown(self):
        ll._RETRY_BACKOFF = self._backoff

    async def test_transport_failure_resends_the_identical_prompt(self):
        seen = []

        async def boom(system, user, **kw):
            seen.append(user)
            raise RuntimeError("ReadTimeout")

        with mock.patch.object(ll, "chat_completion", boom):
            res = await ll.chat_with_retry("s", "原始对话一万字", max_retries=3,
                                           parse=ll._safe_json)
        self.assertFalse(res["ok"])
        self.assertEqual(res["attempts"], 3)
        self.assertIn("调用失败", res["error"])
        self.assertEqual(len(seen), 3)
        self.assertEqual(seen[0], seen[1])                # 一个字都没长
        self.assertEqual(seen[1], seen[2])
        self.assertNotIn("ReadTimeout", seen[-1])         # 错误文本没混进 prompt

    async def test_empty_message_exception_still_reads_as_a_reason(self):
        """httpx 的超时异常 str() 是空的：错误文本必须自己补出「什么异常、等了多久」。

        界面那句「调用失败: 」（后面什么都没有）就是这么来的，看着像代码坏了，
        实际是等到超时 —— 分不清这两件事就没法修。
        """
        async def boom(system, user, **kw):
            raise httpx.ReadTimeout("")                   # DashScope 长回答被掐就是这个形态

        with mock.patch.object(ll, "chat_completion", boom):
            res = await ll.chat_with_retry("s", "u", max_retries=1)
        self.assertFalse(res["ok"])
        self.assertIn("ReadTimeout", res["error"])
        self.assertIn("等了", res["error"])

    async def test_parse_step_gets_its_own_timeout(self):
        """解析这一笔吃 PROMPT_PARSE_TIMEOUT_SECS，不吃流程共用的那 120 秒。"""
        seen = {}

        async def spy(system, user, **kw):
            seen.update(kw)
            return '{"edits": []}'

        with mock.patch.object(ll, "chat_completion", spy):
            await ll.chat_with_retry("s", "u", timeout=300.0, parse=ll._safe_json)
        self.assertEqual(seen.get("timeout"), 300.0)

    async def test_bad_json_still_feeds_the_error_back(self):
        """模型真答坏了才回灌：这一类重试的 prompt 必须变长、带上次的错误。"""
        seen = []
        calls = {"n": 0}

        async def flaky(system, user, **kw):
            seen.append(user)
            calls["n"] += 1
            return "这不是 JSON" if calls["n"] == 1 else '{"items": []}'

        with mock.patch.object(ll, "chat_completion", flaky):
            res = await ll.chat_with_retry("s", "u", max_retries=3,
                                           parse=ll._safe_json)
        self.assertTrue(res["ok"])
        self.assertEqual(res["attempts"], 2)
        self.assertGreater(len(seen[1]), len(seen[0]))
        self.assertIn("格式错误", seen[1])

    async def test_fails_and_gives_up_after_the_budget(self):
        """用完次数就返回 ok=False，由流程兜底补「未提及」，不在这里死循环。"""
        async def always_bad(system, user, **kw):
            return "还是不是 JSON"

        with mock.patch.object(ll, "chat_completion", always_bad):
            res = await ll.chat_with_retry("s", "u", max_retries=2,
                                           parse=ll._safe_json)
        self.assertFalse(res["ok"])
        self.assertEqual(res["attempts"], 2)


class PassthroughTest(IsolatedAsyncioTestCase):
    async def test_retry_passes_timeout_and_thinking_to_the_call(self):
        got = {}

        async def spy(system, user, **kw):
            got.update(kw)
            return '{"items": []}'

        with mock.patch.object(ll, "chat_completion", spy):
            res = await ll.chat_with_retry("s", "u", model="qwen3.8-flash",
                                           timeout=90, enable_thinking=False,
                                           parse=ll._safe_json)
        self.assertTrue(res["ok"])
        self.assertEqual(got["timeout"], 90)
        self.assertIs(got["enable_thinking"], False)
        self.assertEqual(got["model"], "qwen3.8-flash")


class UsageAccountingTest(unittest.TestCase):
    """真实 token 账：从 ``usage`` 里取，不再拿字数倒推。"""

    def test_reads_the_real_numbers_and_the_cache_hit(self):
        bucket: dict = {}
        ll.add_usage(bucket, {
            "model": "qwen3.8-flash-2026-04",
            "usage": {"prompt_tokens": 12136, "completion_tokens": 480,
                      "total_tokens": 12616,
                      "prompt_tokens_details": {"cached_tokens": 11904},
                      "completion_tokens_details": {"reasoning_tokens": 300}},
        })
        self.assertEqual(bucket["prompt"], 12136)
        self.assertEqual(bucket["completion"], 480)
        self.assertEqual(bucket["cached"], 11904)
        self.assertEqual(bucket["reasoning"], 300)
        self.assertEqual(bucket["calls"], 1)
        # 服务端回的名字为准：别名会展开成具体某一代
        self.assertEqual(bucket["model"], "qwen3.8-flash-2026-04")

    def test_response_without_usage_still_counts_the_call(self):
        """没有 usage 也得记上一次调用：「一次没花钱」和「没统计到」不能混为一谈。"""
        bucket: dict = {}
        ll.add_usage(bucket, {"choices": [{"message": {"content": "{}"}}]})
        self.assertEqual(bucket, {"calls": 1})

    def test_bucket_none_is_a_no_op(self):
        """调用方不关心成本时传 None，这条路径不能炸（大部分调用方只吃正文）。"""
        ll.add_usage(None, {"usage": {"prompt_tokens": 1}})

    def test_merge_adds_up_and_keeps_the_last_model(self):
        merged = ll.merge_usage({"prompt": 10, "calls": 1},
                                {"prompt": 5, "cached": 5, "calls": 1,
                                 "model": "qwen3.8-flash"})
        self.assertEqual(merged["prompt"], 15)
        self.assertEqual(merged["cached"], 5)
        self.assertEqual(merged["calls"], 2)
        self.assertEqual(merged["model"], "qwen3.8-flash")
        self.assertEqual(ll.merge_usage(None, {"prompt": 3}), {"prompt": 3})
        self.assertEqual(ll.merge_usage({}, None), {})

    def test_chat_completion_fills_the_out_param(self):
        """整条链路只靠这一个出参拿到账，返回类型没变、老调用方一个字都不用改。"""
        sink = {}
        body = {"choices": [{"message": {"content": '{"items": []}'}}],
                "model": "qwen3.8-flash",
                "usage": {"prompt_tokens": 100, "completion_tokens": 7,
                          "total_tokens": 107,
                          "prompt_tokens_details": {"cached_tokens": 96}}}
        with mock.patch.object(ll.httpx, "AsyncClient",
                               lambda **kw: _FakeClient(sink, body=body, **kw)), \
                mock.patch.dict(os.environ, {"DASHSCOPE_API_KEY": "k"}):
            bucket: dict = {}
            asyncio.run(ll.chat_completion("s", "u", model="qwen3.8-flash",
                                           usage_out=bucket))
        self.assertEqual(bucket["prompt"], 100)
        self.assertEqual(bucket["cached"], 96)


class UsageThroughRetryTest(IsolatedAsyncioTestCase):
    """重试的每一遍都要算钱 —— 否则「重试很便宜」这个错觉会一直留在报表里。"""

    async def asyncSetUp(self):
        self._backoff = ll._RETRY_BACKOFF
        ll._RETRY_BACKOFF = 0.0

    async def asyncTearDown(self):
        ll._RETRY_BACKOFF = self._backoff

    async def test_every_attempt_is_billed_into_one_bucket(self):
        n = {"i": 0}

        async def flaky(system, user, **kw):
            n["i"] += 1
            ll.add_usage(kw["usage_out"], {
                "usage": {"prompt_tokens": 100, "completion_tokens": 1}})
            return "不是 JSON" if n["i"] == 1 else '{"items": []}'

        bucket: dict = {}
        with mock.patch.object(ll, "chat_completion", flaky):
            res = await ll.chat_with_retry("s", "u", max_retries=3,
                                           parse=ll._safe_json, usage_out=bucket)
        self.assertTrue(res["ok"])
        self.assertIs(res["usage"], bucket)          # 返回的就是同一个桶
        self.assertEqual(bucket["prompt"], 200)      # 两遍的钱，不是一遍
        self.assertEqual(bucket["calls"], 2)

    async def test_failed_run_still_reports_what_it_cost(self):
        """整批失败也要留下账单：知道花了多少钱才谈得上要不要继续重试。"""
        async def boom(system, user, **kw):
            ll.add_usage(kw["usage_out"], {"usage": {"prompt_tokens": 100}})
            raise RuntimeError("ReadTimeout")

        with mock.patch.object(ll, "chat_completion", boom):
            res = await ll.chat_with_retry("s", "u", max_retries=2,
                                           parse=ll._safe_json)
        self.assertFalse(res["ok"])
        self.assertEqual(res["usage"]["prompt"], 200)
        self.assertEqual(res["usage"]["calls"], 2)

    async def test_usage_out_is_optional_for_the_caller(self):
        async def ok(system, user, **kw):
            ll.add_usage(kw.get("usage_out"), {"usage": {"prompt_tokens": 1}})
            return '{"items": []}'

        with mock.patch.object(ll, "chat_completion", ok):
            res = await ll.chat_with_retry("s", "u", parse=ll._safe_json)
        self.assertEqual(res["usage"], {"prompt": 1, "calls": 1})


class ModelJsonTest(IsolatedAsyncioTestCase):
    """``model_json``：非标签形状的流程（文本质检 / 工牌质检）共用的那一条腿。

    钉的是四件以前各抄一份、漂过一件事：没 key / 接口报错 / JSON 不合法 / 少了必需的
    key 全都只报 ``ok=False`` 不抛异常（流程的降级是业务口径，不是故障），以及档位关键字
    原样传到 ``chat_completion``。
    """

    async def asyncSetUp(self):
        self.seen: dict = {}

    async def _with(self, reply, **kw):
        async def fake(system, user, **call_kw):
            self.seen.update(call_kw)
            if isinstance(reply, Exception):
                raise reply
            if call_kw.get("usage_out") is not None:
                ll.add_usage(call_kw["usage_out"],
                             {"usage": {"prompt_tokens": 10, "completion_tokens": 2}})
            return reply
        with mock.patch.object(ll, "chat_completion", fake):
            return await ll.model_json("sys", "user", **kw)

    async def test_a_plain_object_passes_through(self):
        out = await self._with('{"sensitive": false, "hits": []}')
        self.assertTrue(out["ok"])
        self.assertEqual(out["data"], {"sensitive": False, "hits": []})
        self.assertEqual(out["usage"], {"prompt": 10, "completion": 2, "calls": 1})

    async def test_code_block_wrapped_json_is_still_parsed(self):
        out = await self._with('```json\n{"summary": "一句话"}\n```')
        self.assertTrue(out["ok"], out["error"])
        self.assertEqual(out["data"], {"summary": "一句话"})

    async def test_runtime_args_reach_the_call_untouched(self):
        await self._with('{"a": 1}', runtime={"model": "qwen3.8-flash",
                                             "enable_thinking": False},
                         temperature=0.1)
        self.assertEqual(self.seen["model"], "qwen3.8-flash")
        self.assertIs(self.seen["enable_thinking"], False)
        self.assertEqual(self.seen["temperature"], 0.1)

    async def test_missing_required_key_is_reported_but_data_survives(self):
        """缺 key 不等于什么都没拿到：流程还要用已经抽到的那部分补默认值。"""
        out = await self._with('{"participants": ["客服"]}', require=("sensitive",))
        self.assertFalse(out["ok"])
        self.assertEqual(out["data"], {"participants": ["客服"]})
        self.assertIn("sensitive", out["error"])

    async def test_invalid_json_is_not_an_exception(self):
        out = await self._with("模型返回了一段散文")
        self.assertFalse(out["ok"])
        self.assertIsNone(out["data"])
        self.assertIn("不是合法 JSON", out["error"])

    async def test_an_array_is_not_an_object(self):
        out = await self._with('[{"summary": "x"}]')
        self.assertFalse(out["ok"])
        self.assertIn("不是 JSON 对象", out["error"])

    async def test_a_failed_call_degrades_with_a_readable_reason(self):
        """没有 DASHSCOPE_API_KEY 时 chat_completion 抛的就是这个：流程不必再探测环境变量。"""
        out = await self._with(RuntimeError("DASHSCOPE_API_KEY 未设置（启动服务前请 set/export 该环境变量）"))
        self.assertFalse(out["ok"])
        self.assertIn("DASHSCOPE_API_KEY", out["error"])


class CooldownTest(IsolatedAsyncioTestCase):
    """主档在故障里时不再每条都去撞一次（``LLM_COOLDOWN_SECS``，11-28 加）。

    判据四条：撞一次就记冷却、冷却期内直接走备用、到期回到先试主档、没配备用档时**照旧**
    每次试主档（没有别处可去，绕开等于把调用打死）。
    """

    async def asyncSetUp(self) -> None:
        ll.reset_cooldowns()
        self.addCleanup(ll.reset_cooldowns)

    @staticmethod
    def _down_on_main():
        seen: list[str] = []

        async def call(*, model):
            seen.append(model)
            if model == "main":
                raise httpx.ConnectError("connection refused")
            return "ok"

        return call, seen

    async def test_one_failure_starts_a_cooldown(self) -> None:
        call, seen = self._down_on_main()
        with mock.patch.object(ll, "cooldown_secs", return_value=60):
            out, used = await ll.with_fallback(call, model="main", backup="bak")
        self.assertEqual((out, used), ("ok", "bak"))
        self.assertEqual(seen, ["main", "bak"], "第一次仍然是先撞主档再换")
        self.assertTrue(ll.cooling("main"))

    async def test_while_cooling_the_primary_is_not_tried(self) -> None:
        call, seen = self._down_on_main()
        with mock.patch.object(ll, "cooldown_secs", return_value=60):
            await ll.with_fallback(call, model="main", backup="bak")
            seen.clear()
            _out, used = await ll.with_fallback(call, model="main", backup="bak")
        self.assertEqual(used, "bak")
        self.assertEqual(seen, ["bak"], "冷却期内不该再撞已知不通的主档")

    async def test_the_window_expires_and_primary_gets_another_try(self) -> None:
        """恢复机制就是「到期先试主档」：主档好了自然切回，坏了再冷却一轮，不需要探活。"""
        call, seen = self._down_on_main()
        with mock.patch.object(ll, "cooldown_secs", return_value=60):
            await ll.with_fallback(call, model="main", backup="bak")
            # 把冷却推到已经过期
            ll._cooling_until["main"] = 0.0
            seen.clear()
            await ll.with_fallback(call, model="main", backup="bak")
        self.assertEqual(seen, ["main", "bak"], "到期后又要先试一次主档")

    async def test_zero_window_keeps_today_behaviour(self) -> None:
        """这格设 0 = 不冷却（每条都先试主档），留给业务当退路。"""
        call, seen = self._down_on_main()
        with mock.patch.object(ll, "cooldown_secs", return_value=0):
            for _ in range(3):
                await ll.with_fallback(call, model="main", backup="bak")
        self.assertEqual(seen, ["main", "bak"] * 3)
        self.assertFalse(ll.cooling("main"))

    async def test_without_a_backup_the_primary_is_always_tried(self) -> None:
        """没备用档可去时绕开主档等于把这条调用打死 —— 冷却只在看别处有用。"""
        call, seen = self._down_on_main()
        with mock.patch.object(ll, "cooldown_secs", return_value=60):
            for _ in range(2):
                with self.assertRaises(httpx.ConnectError):
                    await ll.with_fallback(call, model="main", backup=None)
        self.assertEqual(seen, ["main", "main"])

    async def test_only_fallback_worth_failures_cool_the_model(self) -> None:
        """入参写错(400)不换档也不冷却：那件事换模型、等一会儿都不会自己变好。"""
        async def bad_request(*, model):
            raise ValueError("入参不符合约定")

        with mock.patch.object(ll, "cooldown_secs", return_value=60):
            with self.assertRaises(ValueError):
                await ll.with_fallback(bad_request, model="main", backup="bak")
        self.assertFalse(ll.cooling("main"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
