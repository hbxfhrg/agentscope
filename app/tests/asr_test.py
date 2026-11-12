# -*- coding: utf-8 -*-
"""ASR 厂商层与语音转写流程测试：不联网，厂商那两面墙用桩顶掉。

跑法::

    python app/tests/asr_test.py

钉住的东西按「错了会怎样」排：

1. 派发与凭证 —— 选了一家没配的厂商必须当场红，绝不能静默换别家：页面上看着是腾讯
   的结果、实际是阿里跑的，比失败更难查。
2. 内联 / URL 两条路的输入闸门 —— 本地上传件喂给任务式厂商，厂商侧只会回下载失败，
   在我们这侧就该先拒。
3. 回参归一与错误码 —— 三家厂商的三种回参形状收成同一份信封；厂商的下载失败收成
   AUDIO_UNAVAILABLE、超时收成 ASR_TIMEOUT（后者是任务层唯一该重投的前缀）。
4. 角色分离「留步骤」的形状 —— 厂商没给说话人标记时，这一格照样有 implemented/reason/
   speakers/segments，回调侧不需要分支。
5. 热词替换的账 —— 最长匹配优先、替换产物不被二次改动、两张表打架当场拒。
6. 四步流程与对外契约 —— 输入缺失是业务结论（落终态），厂商抖动是异常（可重投）。
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

import httpx  # noqa: E402

from common import asr, outward  # noqa: E402
from flows.asr_transcribe import FLOW_META, build_flow  # noqa: E402
from flows.asr_transcribe.steps import UPLOAD_DIR  # noqa: E402
from flows.engine import FlowFailure, MockStore  # noqa: E402


def _resp_error(status: int, body: str) -> httpx.HTTPStatusError:
    req = httpx.Request("POST", "https://dashscope.example/api")
    resp = httpx.Response(status, request=req, text=body)
    return httpx.HTTPStatusError(f"HTTP {status}", request=req, response=resp)


def _norm_env(**over) -> dict:
    """一份归一后的转写信封，测试里要改哪格就改哪格。"""
    env = {"provider": "p", "model": "m", "language": "zh", "duration_ms": 3000,
           "text": "工牌丢失了", "segments": [{"text": "工牌丢失了", "begin_ms": 0,
                                               "end_ms": 1500, "speaker_id": 0}],
           "has_speaker_marks": True, "usage": {}, "stand_in": False}
    env.update(over)
    return env


class ProviderRegistryTest(unittest.TestCase):
    def test_every_provider_has_an_implementation(self) -> None:
        """注册表加一行而忘了写实现，是「选了它却跑了别家」的源头。"""
        self.assertEqual(sorted(asr.provider_keys()), sorted(asr._DISPATCH))

    def test_unknown_provider_lists_choices(self) -> None:
        with self.assertRaises(asr.AsrError) as cm:
            asr.provider_spec("baidu")
        msg = str(cm.exception)
        self.assertTrue(msg.startswith(asr.VENDOR_UNAVAILABLE), msg)
        for key in asr.provider_keys():
            self.assertIn(key, msg)

    def test_availability_follows_environment(self) -> None:
        """「缺凭证」那一列读的是现值：配上了页面就得当场变绿。"""
        with mock.patch.dict(os.environ, {}, clear=True):
            os.environ.pop("DASHSCOPE_API_KEY", None)
            view = {p["key"]: p for p in asr.providers_view()}
            self.assertTrue(view["stand_in"]["available"], "替身不需要凭证")
            self.assertFalse(view["qwen3_asr"]["available"])
            self.assertFalse(view["tencent"]["available"])

        with mock.patch.dict(os.environ, {"DASHSCOPE_API_KEY": "sk-x",
                                          "TENCENT_SECRET_ID": "id",
                                          "TENCENT_SECRET_KEY": "key"}):
            view = {p["key"]: p for p in asr.providers_view()}
            self.assertTrue(view["qwen3_asr"]["available"])
            self.assertTrue(view["tencent"]["available"])

    def test_tencent_needs_both_secrets(self) -> None:
        """只配 ID 不配 KEY 也算没配：签名那一步缺任一把都出不来，页面不能显示「已配」."""
        with mock.patch.dict(os.environ, {"TENCENT_SECRET_ID": "id"}):
            self.assertEqual(asr.credential_of("tencent"), "")
        with mock.patch.dict(os.environ, {"TENCENT_SECRET_ID": "id",
                                          "TENCENT_SECRET_KEY": "key"}):
            self.assertEqual(asr.credential_of("tencent"), "id")

    def test_default_provider_follows_setting(self) -> None:
        with mock.patch.dict(os.environ, {"ASR_PROVIDER": "stand_in"}):
            self.assertEqual(asr.default_provider(), "stand_in")
        with mock.patch.dict(os.environ, {}, clear=True):
            os.environ.pop("ASR_PROVIDER", None)
            self.assertEqual(asr.default_provider(), "qwen3_asr")

    def test_diarization_capability_is_declared_not_inferred(self) -> None:
        """能不能角色分离由注册表说 —— 它是厂商回参有没有 speaker_id 的事实。"""
        self.assertFalse(asr.provider_spec("qwen3_asr")["supports_diarization"])
        self.assertTrue(asr.provider_spec("paraformer")["supports_diarization"])


class DispatchGateTest(unittest.IsolatedAsyncioTestCase):
    async def test_local_upload_rejected_by_url_only_vendor(self) -> None:
        with self.assertRaises(asr.AsrError) as cm:
            await asr.transcribe("paraformer", data_url="data:audio/wav;base64,AAAA")
        self.assertTrue(str(cm.exception).startswith(asr.AUDIO_UNAVAILABLE))
        self.assertIn("只收公网可下载的 URL", str(cm.exception))

    async def test_no_audio_at_all(self) -> None:
        with self.assertRaises(asr.AsrError) as cm:
            await asr.transcribe("stand_in")
        self.assertTrue(str(cm.exception).startswith(asr.AUDIO_UNAVAILABLE))

    async def test_missing_credential_does_not_fall_back(self) -> None:
        """没凭证时不许改用别家糊弄 —— 结果上写着 qwen3_asr、其实环境里没配，是最坏的一种成功。"""
        with mock.patch.dict(os.environ, {}, clear=True):
            os.environ.pop("DASHSCOPE_API_KEY", None)
            with mock.patch.object(asr, "_post") as post:
                with self.assertRaises(asr.AsrError) as cm:
                    await asr.transcribe("qwen3_asr", data_url="data:audio/wav;base64,AAAA")
                post.assert_not_called()
        self.assertTrue(str(cm.exception).startswith(asr.VENDOR_UNAVAILABLE))

    async def test_tencent_slot_fails_loudly(self) -> None:
        with mock.patch.dict(os.environ, {"TENCENT_SECRET_ID": "id",
                                          "TENCENT_SECRET_KEY": "key"}):
            with self.assertRaises(asr.AsrError) as cm:
                await asr.transcribe("tencent", url="https://cdn.example.com/a.wav")
        msg = str(cm.exception)
        self.assertTrue(msg.startswith(asr.VENDOR_UNAVAILABLE), msg)
        self.assertIn("不会偷偷改用别家", msg)

    async def test_stand_in_shape_matches_vendor_contract(self) -> None:
        env = await asr.transcribe("stand_in", data_url="data:audio/wav;base64,AAAA")
        self.assertTrue(env["stand_in"], "替身必须自报家门")
        self.assertEqual({k for k in env},
                         {"provider", "model", "language", "duration_ms", "text",
                          "segments", "has_speaker_marks", "usage", "stand_in"})
        self.assertTrue(env["has_speaker_marks"])
        self.assertEqual(len(env["segments"]), len(asr._STAND_IN_LINES))
        # 替身也要能模拟「厂商不回标记」那一家，好让留步骤那条路当场能跑
        env2 = await asr.transcribe("stand_in", data_url="x", opts={"speaker_marks": False})
        self.assertFalse(env2["has_speaker_marks"])


class QwenInlineTest(unittest.IsolatedAsyncioTestCase):
    """/services/aigc/multimodal-generation/generation 的回参收成归一信封。"""

    async def _run(self, payload_or_exc):
        async def fake_post(url, headers, payload, timeout):
            if isinstance(payload_or_exc, Exception):
                raise payload_or_exc
            return payload_or_exc
        with mock.patch.dict(os.environ, {"DASHSCOPE_API_KEY": "sk-x"}), \
             mock.patch.object(asr, "_post", fake_post):
            return await asr.transcribe("qwen3_asr", data_url="data:audio/wav;base64,AAAA")

    async def test_text_usage_and_no_speaker_marks(self) -> None:
        env = await self._run({
            "output": {"choices": [{"message": {
                "content": [{"text": "客户说工牌丢了"}, {"text": "，已登记"}],
                "annotations": [{"type": "audio_info", "language": "zh"}]}}]},
            "usage": {"audio_tokens": 10, "total_tokens": 33},
        })
        self.assertEqual(env["provider"], "qwen3_asr")
        self.assertEqual(env["text"], "客户说工牌丢了，已登记")
        self.assertEqual(env["language"], "zh")
        self.assertFalse(env["has_speaker_marks"], "这一路只回全文，角色分离该留步骤")
        self.assertEqual(len(env["segments"]), 1)
        self.assertEqual(env["usage"]["audio_tokens"], 10)

    async def test_request_carries_role_and_data_url(self) -> None:
        """厂商实测拒过没有 role 的请求体（400 Field required: input.messages.0.role）。"""
        seen = {}

        async def fake_post(url, headers, payload, timeout):
            seen.update({"url": url, "payload": payload, "auth": headers.get("Authorization")})
            return {"output": {"choices": [{"message": {"content": [{"text": "喂"}]}}]}}
        with mock.patch.dict(os.environ, {"DASHSCOPE_API_KEY": "sk-x"}), \
             mock.patch.object(asr, "_post", fake_post):
            await asr.transcribe("qwen3_asr", data_url="data:audio/wav;base64,AAAA")
        self.assertTrue(seen["url"].endswith("/services/aigc/multimodal-generation/generation"))
        self.assertEqual(seen["auth"], "Bearer sk-x")
        msg = seen["payload"]["input"]["messages"][0]
        self.assertEqual(msg["role"], "user")
        self.assertEqual(msg["content"][0]["audio"], "data:audio/wav;base64,AAAA")
        self.assertEqual(seen["payload"]["model"], "qwen3-asr-flash")

    async def test_model_override(self) -> None:
        seen = {}

        async def fake_post(url, headers, payload, timeout):
            seen["model"] = payload["model"]
            return {"output": {"choices": [{"message": {"content": [{"text": "喂"}]}}]}}
        with mock.patch.dict(os.environ, {"DASHSCOPE_API_KEY": "sk-x", "ASR_MODEL": "qwen3-asr-plus"}), \
             mock.patch.object(asr, "_post", fake_post):
            await asr.transcribe("qwen3_asr", data_url="x")
            self.assertEqual(seen["model"], "qwen3-asr-plus")
            seen.clear()
            await asr.transcribe("qwen3_asr", data_url="x", opts={"model": "指定一档"})
            self.assertEqual(seen["model"], "指定一档", "提交参数该压过设置项")

    async def test_vendor_rejection_code(self) -> None:
        with self.assertRaises(asr.AsrError) as cm:
            await self._run({"code": "InvalidParameter", "message": "格式不支持"})
        self.assertTrue(str(cm.exception).startswith(asr.ASR_ERROR))
        self.assertIn("InvalidParameter", str(cm.exception))

    async def test_missing_choices_is_parse_failure(self) -> None:
        with self.assertRaises(asr.AsrError) as cm:
            await self._run({"output": {"choices": []}})
        self.assertTrue(str(cm.exception).startswith(asr.ASR_PARSE_FAILED))

    async def test_http_error_classification(self) -> None:
        with self.assertRaises(asr.AsrError) as cm:
            await self._run(_resp_error(400, '{"code":"FILE_DOWNLOAD_FAILED"}'))
        self.assertTrue(str(cm.exception).startswith(asr.AUDIO_UNAVAILABLE), str(cm.exception))

        with self.assertRaises(asr.AsrError) as cm:
            await self._run(httpx.ReadTimeout("等了 120 秒"))
        self.assertTrue(str(cm.exception).startswith(asr.ASR_TIMEOUT))

        with self.assertRaises(asr.AsrError) as cm:
            await self._run(_resp_error(500, "internal boom"))
        self.assertTrue(str(cm.exception).startswith(asr.ASR_ERROR))


class ParaformerTaskTest(unittest.IsolatedAsyncioTestCase):
    """建任务 → 轮询 → 取转写 JSON 那条异步口。"""

    DOC = {"transcripts": [{
        "text": "客服：工牌丢了。客户：昨天掉的。",
        "content_duration_in_milliseconds": 5000,
        "sentences": [
            {"text": "客服：工牌丢了。", "begin_time": 0, "end_time": 2000, "speaker_id": 0},
            {"text": "客户：昨天掉的。", "begin_time": 2000, "end_time": 4000, "speaker_id": 1},
        ]}]}

    def _stubs(self, calls, poll_body=None, doc=None):
        async def fake_post(url, headers, payload, timeout):
            calls.append(("post", url, payload, headers))
            return {"output": {"task_id": "t-1"}}

        async def fake_get(url, headers, timeout):
            calls.append(("get", url))
            if "tasks/" in url:
                return poll_body or {
                    "output": {"task_status": "SUCCEEDED",
                               "results": [{"file_url": "https://cdn/a.wav",
                                            "transcription_url": "https://oss/1.json",
                                            "code": "SUCCESS"}]},
                    "usage": {"duration": 5},
                }
            return doc or self.DOC
        return fake_post, fake_get

    async def _run(self, fake_post, fake_get, opts=None):
        with mock.patch.dict(os.environ, {"DASHSCOPE_API_KEY": "sk-x"}), \
             mock.patch.object(asr, "_post", fake_post), \
             mock.patch.object(asr, "_get", fake_get):
            return await asr.transcribe("paraformer", url="https://cdn/a.wav", opts=opts)

    async def test_happy_path_has_speaker_marks(self) -> None:
        calls: list = []
        env = await self._run(*self._stubs(calls))
        self.assertEqual(env["provider"], "paraformer")
        self.assertEqual(env["model"], "paraformer-v2")
        self.assertEqual(len(env["segments"]), 2)
        self.assertTrue(env["has_speaker_marks"])
        self.assertEqual(env["duration_ms"], 5000)
        self.assertEqual(env["usage"], {"duration_seconds": 5})
        self.assertEqual([s["speaker_id"] for s in env["segments"]], [0, 1])
        # 角色分离是厂商参数，建任务那一次就得带上
        payload = calls[0][2]
        self.assertTrue(payload["parameters"]["diarization_enabled"])
        self.assertEqual(payload["input"]["file_urls"], ["https://cdn/a.wav"])
        self.assertEqual(calls[0][3].get("X-DashScope-Async"), "enable")
        # 轮询 + 取 JSON 各一次，都在 await 的 _get 里，没有阻塞调用
        self.assertEqual([c[1] for c in calls[1:]],
                         ["https://dashscope.aliyuncs.com/api/v1/tasks/t-1",
                          "https://oss/1.json"])

    async def test_diarization_can_be_switched_off(self) -> None:
        calls: list = []
        await self._run(*self._stubs(calls), opts={"diarization": False})
        self.assertNotIn("diarization_enabled", calls[0][2]["parameters"])

    async def test_speaker_count_passes_through(self) -> None:
        calls: list = []
        await self._run(*self._stubs(calls), opts={"speaker_count": 3})
        self.assertEqual(calls[0][2]["parameters"]["speaker_count"], 3)

    async def test_download_failure_becomes_audio_unavailable(self) -> None:
        calls: list = []
        post, get = self._stubs(
            calls,
            poll_body={"output": {"task_status": "FAILED", "code": "FILE_DOWNLOAD_FAILED",
                                  "message": "下载不了"}},
        )
        with self.assertRaises(asr.AsrError) as cm:
            await self._run(post, get)
        self.assertTrue(str(cm.exception).startswith(asr.AUDIO_UNAVAILABLE))
        self.assertIn("只收公网可下载的 URL", str(cm.exception))

    async def test_no_task_id(self) -> None:
        calls: list = []
        async def fake_post(url, headers, payload, timeout):
            calls.append("post")
            return {"code": "Throttling", "message": "排队中"}
        async def fake_get(url, headers, timeout):
            raise AssertionError("不该去轮询")
        with self.assertRaises(asr.AsrError) as cm:
            await self._run(fake_post, fake_get)
        self.assertTrue(str(cm.exception).startswith(asr.ASR_ERROR))

    async def test_success_without_transcription_url(self) -> None:
        calls: list = []
        post, get = self._stubs(
            calls,
            poll_body={"output": {"task_status": "SUCCEEDED",
                                  "results": [{"file_url": "https://cdn/a.wav",
                                               "code": "SUCCESS"}]}},
        )
        with self.assertRaises(asr.AsrError) as cm:
            await self._run(post, get)
        self.assertTrue(str(cm.exception).startswith(asr.ASR_ERROR))
        self.assertIn("转写链接", str(cm.exception))

    async def test_per_file_error_code(self) -> None:
        calls: list = []
        post, get = self._stubs(
            calls,
            doc={},
            poll_body={"output": {"task_status": "SUCCEEDED",
                                  "results": [{"transcription_url": "https://oss/1.json",
                                               "code": "AUDIO_DURATION_EXCEEDED",
                                               "message": "超时长"}]}},
        )
        with self.assertRaises(asr.AsrError) as cm:
            await self._run(post, get)
        self.assertIn("AUDIO_DURATION_EXCEEDED", str(cm.exception))


class AudioInputTest(unittest.TestCase):
    def test_data_url_and_size_guard(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            wav = Path(d) / "a.wav"
            wav.write_bytes(b"RIFF" + b"\0" * 40)
            url, size = asr.audio_data_url(wav)
            self.assertTrue(url.startswith("data:audio/wav;base64,"))
            self.assertEqual(size, 44)

            empty = Path(d) / "empty.wav"
            empty.write_bytes(b"")
            with self.assertRaises(asr.AsrError) as cm:
                asr.audio_data_url(empty)
            self.assertIn("空文件", str(cm.exception))

            big = Path(d) / "big.mp3"
            big.write_bytes(b"\1" * (1024 * 1024 + 1))
            with mock.patch.dict(os.environ, {"ASR_INLINE_MAX_MB": "1"}):
                with self.assertRaises(asr.AsrError) as cm:
                    asr.audio_data_url(big)
            self.assertTrue(str(cm.exception).startswith(asr.AUDIO_UNAVAILABLE))
            self.assertIn("ASR_INLINE_MAX_MB", str(cm.exception), "得告诉人去改哪儿")

    def test_mime_follows_suffix(self) -> None:
        """mimetype 写错厂商只会回「格式不支持」，报错点离改动点隔着一整条链。"""
        with tempfile.TemporaryDirectory() as d:
            mp3 = Path(d) / "a.mp3"
            mp3.write_bytes(b"\1" * 64)
            self.assertTrue(asr.audio_data_url(mp3)[0].startswith("data:audio/mpeg;base64,"))
            unknown = Path(d) / "a.weirdext"
            unknown.write_bytes(b"\1" * 64)
            self.assertTrue(asr.audio_data_url(unknown)[0].startswith("data:audio/wav;base64,"),
                            "猜不出来时按 wav 兜底，别让 content-type 变成空")


class DiarizeTest(unittest.TestCase):
    def test_keeps_shape_when_vendor_gave_no_marks(self) -> None:
        """留步骤留下的形状要和真做出来的形状是同一份 —— 回调侧不该有分支。"""
        env = _norm_env(has_speaker_marks=False,
                        segments=[{"text": "工牌丢失了", "begin_ms": None,
                                   "end_ms": None, "speaker_id": None}])
        out = asr.diarize(env)
        real = asr.diarize(_norm_env())
        self.assertEqual(set(out), set(real))
        self.assertFalse(out["implemented"])
        self.assertIn("没回说话人标记", out["reason"])
        self.assertEqual(out["speakers"], [])
        self.assertEqual(len(out["segments"]), 1, "段落照样往下传")

    def test_buckets_by_first_appearance(self) -> None:
        env = _norm_env(segments=[
            {"text": "甲一", "begin_ms": 0, "end_ms": 1000, "speaker_id": 1},
            {"text": "乙一", "begin_ms": 1000, "end_ms": 1500, "speaker_id": 0},
            {"text": "甲二", "begin_ms": 1500, "end_ms": 3000, "speaker_id": 1},
        ])
        out = asr.diarize(env)
        self.assertTrue(out["implemented"])
        self.assertEqual([s["speaker_id"] for s in out["speakers"]], [1, 0],
                         "编号按首次出现排，不按数值排 —— 厂商的 0 号未必先说话")
        self.assertEqual(out["speakers"][0]["text"], "甲一 甲二")
        self.assertEqual(out["speakers"][0]["chars"], 4)
        self.assertEqual(out["speakers"][0]["duration_ms"], 2500)
        self.assertEqual(out["speaker_count"], 2)

    def test_count_mismatch_is_a_fact_not_an_error(self) -> None:
        out = asr.diarize(_norm_env(), speaker_count=4)
        self.assertIn("count_mismatch", out)
        self.assertEqual(out["speaker_count"], 1)

    def test_no_count_claim_no_note(self) -> None:
        self.assertNotIn("count_mismatch", asr.diarize(_norm_env(), speaker_count=1))
        self.assertNotIn("count_mismatch", asr.diarize(_norm_env()))


class HotWordsTest(unittest.TestCase):
    def test_nested_rule_not_reapplied(self) -> None:
        """「工牌丢失→工牌遗失」之后「工牌→工作牌」不能再去动刚修好的那截。"""
        env = _norm_env(text="工牌丢失了", segments=[{"text": "工牌丢失了", "begin_ms": 0,
                                                     "end_ms": 1, "speaker_id": 0}])
        out = asr.replace_hotwords(env, [{"wrong": "工牌", "right": "工作牌"},
                                         {"wrong": "工牌丢失", "right": "工牌遗失"}])
        self.assertEqual(out["text"], "工牌遗失了")
        self.assertEqual(out["hits"], 1)
        self.assertEqual({r["wrong"]: r["hits"] for r in out["rules"]},
                         {"工牌丢失": 1, "工牌": 0}, "短词那次被长词消费掉了，账要记成 0")

    def test_rule_order_does_not_change_result(self) -> None:
        env = _norm_env(text="工牌丢失了")
        a = asr.replace_hotwords(env, [{"wrong": "工牌", "right": "X"},
                                       {"wrong": "工牌丢失", "right": "Y"}])
        b = asr.replace_hotwords(env, [{"wrong": "工牌丢失", "right": "Y"},
                                       {"wrong": "工牌", "right": "X"}])
        self.assertEqual(a["text"], b["text"], "结果不该跟着传入顺序变")

    def test_contradictory_table_fails(self) -> None:
        with self.assertRaises(asr.AsrError) as cm:
            asr.replace_hotwords(_norm_env(), [{"wrong": "工牌", "right": "A"},
                                               {"wrong": "工牌", "right": "B"}])
        self.assertIn("打架", str(cm.exception))

    def test_bad_entries(self) -> None:
        for entry, hint in ([["工牌"], "不是对象"],
                            ([{"wrong": "", "right": "A"}], "缺 wrong"),
                            ([{"wrong": "A"}], "缺 right")):
            with self.assertRaises(asr.AsrError) as cm:
                asr.replace_hotwords(_norm_env(), entry)
            self.assertTrue(str(cm.exception).startswith(asr.ASR_PARSE_FAILED))
            self.assertIn(hint, str(cm.exception))
            self.assertIn("第 1 条", str(cm.exception))

    def test_regex_metacharacters_are_literal(self) -> None:
        """热词是要被当字面量处理的：「A.」不该把「AB」也匹配上。"""
        out = asr.replace_hotwords(_norm_env(text="AB 和 A."), [{"wrong": "A.", "right": "X"}])
        self.assertEqual(out["text"], "AB 和 X")
        self.assertEqual(out["hits"], 1)

    def test_empty_table_is_implemented_and_unchanged(self) -> None:
        env = _norm_env()
        for empty in (None, []):
            out = asr.replace_hotwords(env, empty)
            self.assertTrue(out["implemented"], "没配热词不是「这一步没跑」")
            self.assertFalse(out["changed"])
            self.assertEqual(out["text"], env["text"])
            self.assertEqual(out["rules"], [])

    def test_accounting(self) -> None:
        env = _norm_env(text="小王的科音科技和小李的科音科技",
                        segments=[{"text": "小王的科音科技", "begin_ms": 0, "end_ms": 1,
                                   "speaker_id": 0},
                                  {"text": "小李的科音科技", "begin_ms": 1, "end_ms": 2,
                                   "speaker_id": 1}])
        out = asr.replace_hotwords(env, [{"wrong": "科音科技", "right": "科大讯飞"}])
        self.assertEqual((out["hits"], out["changed_segments"]), (2, 2))
        self.assertEqual([s["text"] for s in out["segments"]],
                         ["小王的科大讯飞", "小李的科大讯飞"])
        self.assertTrue(out["before_snippet"].startswith("小王的科音科技"))
        self.assertTrue(out["after_snippet"].startswith("小王的科大讯飞"))


class FlowRunTest(unittest.IsolatedAsyncioTestCase):
    async def _run(self, ctx: dict) -> dict:
        return await build_flow().run(ctx, MockStore(), "task-1")

    async def _fail_step(self, ctx: dict) -> tuple[str, bool]:
        """跑一条注定失败的链，回 (失败步骤, 队列该不该重投)。"""
        with self.assertRaises(FlowFailure) as cm:
            await self._run(ctx)
        step = cm.exception.args[0].split("步骤[")[1].split("]")[0]
        return step, cm.exception.retryable

    async def test_happy_chain_url_input(self) -> None:
        r = await self._run({"audio_url": "https://cdn/a.wav", "provider": "stand_in",
                             "hot_words": [{"wrong": "工牌", "right": "员工卡"}]})
        self.assertEqual([t["step"] for t in r["_trace"]],
                         ["receive_audio", "transcribe", "diarize", "replace_hotwords"])
        env = r["replace_hotwords"]
        self.assertIn("员工卡", env["text"])
        self.assertTrue(env["diarization"]["implemented"])
        self.assertEqual(env["hot_words"]["hits"], 1)

    async def test_diarization_recomputed_after_replacement(self) -> None:
        """角色分离那格里的句子必须是改过字的文本，不能一格里旧一格新。"""
        r = await self._run({"audio_url": "https://cdn/a.wav", "provider": "stand_in",
                             "hot_words": [{"wrong": "工牌丢失", "right": "工牌遗失"}]})
        env = r["replace_hotwords"]
        joined = " ".join(s["text"] for s in env["diarization"]["speakers"])
        self.assertIn("工牌遗失", joined)
        self.assertNotIn("工牌丢失需要", joined)
        # 没改字时不该白算一遍：transcribe 那格保持原文
        self.assertIn("工牌丢失", r["transcribe"]["text"])

    async def test_hot_words_accepts_json_string(self) -> None:
        """编排台的「入参默认值」那栏存的是字符串，提交侧不该因为形状红一次。"""
        r = await self._run({"audio_url": "https://cdn/a.wav", "provider": "stand_in",
                             "hot_words": json.dumps([{"wrong": "工牌", "right": "员工卡"}],
                                                      ensure_ascii=False)})
        self.assertEqual(r["replace_hotwords"]["hot_words"]["hits"], 1)

    async def test_bad_hot_words_shape_is_business_failure(self) -> None:
        step, retry = await self._fail_step({"audio_url": "https://cdn/a.wav",
                                             "provider": "stand_in",
                                             "hot_words": {"wrong": "工牌"}})
        self.assertEqual(step, "replace_hotwords")
        self.assertFalse(retry, "形状不对重投一百次还是同一个形状")

    async def test_audio_gates_fail_in_receive_audio(self) -> None:
        """录音这一栏的错都在第一步就拒掉：还没打厂商，不必也不该重投。"""
        for ctx in ({},
                    {"file_id": "x" * 32, "audio_url": "https://cdn/a.wav"},
                    {"file_id": "DEADBEEF"},
                    {"file_id": "../../etc/passwd"},
                    {"audio_url": "ftp://cdn/a.wav"}):
            step, retry = await self._fail_step(ctx)
            self.assertEqual(step, "receive_audio", f"这组输入该在收录音那步就拒：{ctx}")
            self.assertFalse(retry, f"重投也是白跑：{ctx}")

    async def test_provider_gates_fail_in_transcribe(self) -> None:
        """厂商选错也在业务层落终态 —— 但它是第二步报的，别把它混进「录音没给」。"""
        for ctx in ({"audio_url": "https://cdn/a.wav", "provider": "nope"},
                    {"audio_url": "https://cdn/a.wav", "provider": "tencent"}):
            step, retry = await self._fail_step(ctx)
            self.assertEqual(step, "transcribe", f"厂商的问题该由转写那步说：{ctx}")
            self.assertFalse(retry, f"配置/形状类错误重投没有意义：{ctx}")

    async def test_local_upload_to_url_only_vendor(self) -> None:
        """本地件喂任务式厂商：文件确实存在，所以拦它的是转写那一步的形状闸门。"""
        fid = "1" * 32
        probe = UPLOAD_DIR / f"{fid}.wav"
        probe.write_bytes(b"RIFF" + b"\0" * 40)
        try:
            step, retry = await self._fail_step({"file_id": fid, "provider": "paraformer"})
        finally:
            probe.unlink()
        self.assertEqual(step, "transcribe")
        self.assertFalse(retry)

    async def test_local_upload_goes_inline_and_reports_it(self) -> None:
        fid = "0" * 32
        probe = UPLOAD_DIR / f"{fid}.wav"
        # 直接往真上传目录写一个假录音：测的就是「上传 → 流程读得到」这条实际路径
        probe.write_bytes(b"RIFF" + b"\0" * 40)
        try:
            r = await self._run({"file_id": fid, "provider": "stand_in"})
        finally:
            probe.unlink()
        audio = r["receive_audio"]
        self.assertEqual(audio["source"], "upload")
        self.assertFalse(audio["downloadable_by_vendor"],
                         "本地件到不了厂商手里 —— 页面按这一列决定给不给选任务式厂商")
        self.assertEqual(len(r["replace_hotwords"]["segments"]), len(asr._STAND_IN_LINES))

    async def test_vendor_timeout_is_retryable(self) -> None:
        async def boom(*a, **k):
            raise httpx.ReadTimeout("120 秒没回")
        with mock.patch.object(asr, "_post", boom), \
             mock.patch.dict(os.environ, {"DASHSCOPE_API_KEY": "sk-x"}):
            with self.assertRaises(FlowFailure) as cm:
                await self._run({"audio_url": "https://cdn/a.wav", "provider": "qwen3_asr"})
        self.assertTrue(cm.exception.retryable, "超时是抖动，任务层该按退避表重投")
        self.assertIn(asr.ASR_TIMEOUT, str(cm.exception))

    async def test_outward_contract_is_whitelisted(self) -> None:
        r = await self._run({"audio_url": "https://cdn/a.wav", "provider": "stand_in"})
        pub = outward.from_ctx("asr_transcribe", r)
        self.assertEqual(set(pub), set(FLOW_META["output"]["fields"]))
        self.assertNotIn("usage", pub, "计费口径留在步骤表里，不跟着回调发")
        self.assertNotIn("has_speaker_marks", pub, "内部判断位不外发")
        self.assertTrue(pub["stand_in"], "替身做的结果必须让收回调的人看得见")
        self.assertEqual(outward.is_declared("asr_transcribe"), True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
