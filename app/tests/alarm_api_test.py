# -*- coding: utf-8 -*-
# pylint: disable=protected-access
"""AI 值守对外接口的契约测试：五态落位、异步回执与幂等、错误码、推荐查表、感知替身。

跑法::

    python app/tests/alarm_api_test.py

为什么要有这一份：``/api/ai/intent``、``/api/ai/recognize``、``/api/ai/recommend``
是交付给宏视的三条出口（文档 3.3.2 / 5.4 / 5.3），此前的三层判定一条都没走过它们。
打模型的两条要先把模型替掉才测得动，所以一直没动 —— 这里替的正是最下面那一层
``alarm_core.chat_completion`` / ``vl_completion``：能力边界判断、草稿合并、挂起续跑、
规则匹配、信封形状、坐标清洗全部照真跑，只有那句「模型回了什么」是脚本给的。
「模拟实际操作」页用的感知替身（``input.perception_stand_in``）也在这一份里断言，
因为它改的就是识别流程的跑法。

盯的是七件事：

1. **五态**（文档 3.3.2.2 + 保存）：``clarify`` / ``pending_confirm`` / ``saved`` /
   ``unsupported`` / ``running`` 每一态都要在 HTTP 出口上落位，且各态带的字段形状一致；
2. **会话状态在库里不在内存里**：同一 ``session_id`` 挂起后续跑，吃的还是同一条任务；
   换个 ``session_id`` 不会串到别人的草稿上；
3. **告警侧两条调用路**：同步等结果 / 立即回执 + 回调，以及 ``event_id`` 幂等 ——
   宏视 HTTP 超时重推不许起第二次模型调用（那是真花钱的）；
4. **错误码**（文档 5.4.4.5 那七类）：``code`` 是机器可读的那一格、``error`` 只留可读原因，
   七类逐条从识别接口产得出（同步出口、异步查询出口、回调体三处同一个码），
   以及回灌重试真的跑满三遍才认输；
5. **只测得动的才算测过**：非法 JSON、bbox 不合法、坐标给成 0~1000 这些脏输出，
   都从接口的返回值上断言，不靠读代码确认；
6. **成功信封只有四个键**：``ok`` / ``valuetype`` / ``data`` / ``error``；失败时多一个
   ``code``（归类到七类才填，业务性失败为 ``null``），多别的键就算对外契约的回归；
7. **两处清单不许各说各话**：推荐表的场景集合必须与能力边界的场景集合同源。
"""
import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from unittest.async_case import IsolatedAsyncioTestCase

import httpx

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from common import alarm_core as core  # noqa: E402
from common import alarm_sim as sim  # noqa: E402
from common import error_codes as ec  # noqa: E402
from common import callback, llm_client, runtime, task_db, task_repo  # noqa: E402

API_KEY = "***"


class _Scripted:
    """脚本化模型输出，并记下每一次调用的入参。

    脚本用尽后**重复最后一条**而不是报错：worker 侧的调用时机不完全由测试控制，
    抛异常会让任务失败原因变成测试夹具自己的噪声。需要「有没有多打一次」时，
    用例直接读 :attr:`n`，比抛异常更准。
    """

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    async def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        item = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(item, Exception):
            raise item
        if isinstance(item, tuple) and item and item[0] == "sleep":
            await asyncio.sleep(item[1])
            return item[2]
        return item

    @property
    def n(self) -> int:
        return len(self.calls)

    def last_user(self) -> str:
        args, kwargs = self.calls[-1]
        return " ".join([str(a) for a in args] + [str(v) for v in kwargs.values()])


def _intent_json(**over) -> str:
    base = {"understood": True, "supported": True, "unsupported_reason": "",
            "scene": "店铺", "focus_events": ["人员进入"], "mute_events": ["宠物出现"],
            "mute_abstract": False, "time_range": {"start": "22:00", "end": "08:00"},
            "region": None, "summary": "晚上10点到早上8点，有人进店提醒，宠物不提醒"}
    base.update(over)
    return json.dumps(base, ensure_ascii=False)


def _time_json(start="22:00", end="08:00") -> str:
    return json.dumps({"start": start, "end": end})


class _VlPlan:
    """一个替身位、按场景换输出的视觉模型：码表用例要在同一条打桩链上依次演七类异常。

    每类都 ``mock.patch`` 一次再 stop 会把前一次的替身漏在全局上（拆卸顺序是先进后出），
    所以这里只装一次、换的是 :attr:`reply`。
    """

    def __init__(self) -> None:
        self.reply = _perception_json()
        self.n = 0

    async def __call__(self, *args, **kwargs):  # noqa: ARG002 - 只关心回了什么
        self.n += 1
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def _http_status(code: int, text: str) -> httpx.HTTPStatusError:
    """模型网关返回的异常状态：判定看响应体，所以这一份要把正文带够。"""
    return httpx.HTTPStatusError(
        f"HTTP {code}", request=httpx.Request("POST", "http://m/chat"),
        response=httpx.Response(code, text=text))


def _perception_json(**over) -> str:
    base = {
        "scene": "店铺",
        "has_valuable_target": True,
        "detected_events": ["人员进入"],
        "targets": [{"label": "人", "bbox": [0.1, 0.2, 0.3, 0.6], "confidence": 0.9}],
        "summary": "一名人员进入店内",
        "rationale": "画面左下有行人跨入门槛",
    }
    base.update(over)
    return json.dumps(base, ensure_ascii=False)


def _status_json(decision="approve") -> str:  # noqa: ARG001 - 保留给可读性
    return json.dumps({"approved": True, "by": "员工"})


def _build_app():
    from fastapi import FastAPI

    from api import routers

    app = FastAPI()
    for r in routers:
        app.include_router(r)
    return app


class _AlarmBase(IsolatedAsyncioTestCase):
    """三条接口共用的壳：临时 sqlite + 起 worker + ASGI 直连，不打网络不打模型。"""

    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="alarm_api_test_")
        db_path = os.path.join(self.tmpdir, "alarm.db").replace("\\", "/")
        os.environ["FLOW_DB_URL"] = f"sqlite+aiosqlite:///{db_path}"
        os.environ["API_KEY"] = API_KEY
        os.environ["FLOW_WORKER_CONCURRENCY"] = "2"
        os.environ["FLOW_POLL_INTERVAL"] = "0.05"
        os.environ["FLOW_PROGRESS_FLUSH"] = "0.05"
        os.environ.pop("FLOW_RUNTIME", None)

        await runtime.start_runtime()
        self.app = _build_app()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="http://svc",
            headers={"X-API-Key": API_KEY},
            timeout=30,
        )
        self._patches = []

    async def asyncTearDown(self) -> None:
        for p in self._patches:
            p.stop()
        await self.client.aclose()
        await runtime.stop_runtime(drain_secs=2)

    # ------------------------------------------------------------------ 替模型
    def script_chat(self, *replies) -> _Scripted:
        fake = _Scripted(*replies) if replies else _Scripted(_intent_json())
        self._patches.append(mock.patch("common.alarm_core.chat_completion", new=fake))
        return self._patches[-1].start()

    def script_vl(self, *replies) -> _Scripted:
        fake = _Scripted(*replies) if replies else _Scripted(_perception_json())
        self._patches.append(mock.patch("common.alarm_core.vl_completion", new=fake))
        return self._patches[-1].start()

    def script_vl_plan(self) -> _VlPlan:
        """可按场景换输出的视觉替身：只装一次桩，换的是返回内容。"""
        plan = _VlPlan()
        self._patches.append(mock.patch("common.alarm_core.vl_completion", new=plan))
        self._patches[-1].start()
        return plan

    # ------------------------------------------------------------------ 工具
    async def wait_status(self, task_id: str, *want: str, timeout: float = 15.0):
        """等任务进入指定状态之一（AWAITING 这种中间态用）。"""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        row = None
        targets = set(want)
        while True:
            row = await task_repo.get(task_id)
            if row is not None and (row.status in targets
                                    or row.status in task_db.TERMINAL):
                return row
            if loop.time() >= deadline:
                raise AssertionError(
                    f"任务 {task_id} 停在 {row and row.status}，没等到 {targets}")
            await asyncio.sleep(0.05)

    @staticmethod
    def body_of(resp) -> dict:
        assert resp.status_code == 200, resp.text
        return resp.json()

    @staticmethod
    def data(resp) -> dict:
        body = _AlarmBase.body_of(resp)
        assert body["ok"] is True, body
        return body["data"]


# ===========================================================================
# /api/ai/intent —— 用户配置链路（文档 3.3.2）
# ===========================================================================
class IntentContractTest(_AlarmBase):

    async def test_envelope_is_four_keys_only(self) -> None:
        """信封固定四个键；接口多吐一个字段就是对外契约的回归。"""
        self.script_chat(_intent_json())
        body = self.body_of(await self.client.post(
            "/api/ai/intent", json={"message": "晚上10点以后有人进店提醒我，宠物不要提醒"}))
        self.assertEqual(set(body), {"ok", "valuetype", "data", "error"})
        self.assertEqual(body["valuetype"], "json")
        self.assertIsNone(body["error"])

    async def test_complete_request_returns_pending_confirm(self) -> None:
        """A 类：支持且明确 —— 一次模型调用后直接进「等确认」，带复述文案。"""
        chat = self.script_chat(_intent_json())
        data = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "晚上10点以后有人进店提醒我，宠物不要提醒"}))
        self.assertEqual(chat.n, 1)
        self.assertEqual(data["status"], "pending_confirm")
        self.assertEqual(data["clarify"], None)
        self.assertIn("22:00~08:00", data["confirm_text"])
        self.assertIn("重点关注：人员进入", data["confirm_text"])
        self.assertIn("勿扰事件：宠物出现", data["confirm_text"])
        self.assertEqual(data["config"]["focus_events"], ["人员进入"])
        self.assertEqual(data["config"]["mute_events"], ["宠物出现"])
        self.assertEqual(data["config"]["time_range"], {"start": "22:00", "end": "08:00"})
        self.assertTrue(data["task_id"])
        self.assertIsInstance(data["elapsed_ms"], int)

    async def test_missing_time_suspends_then_resume_answers(self) -> None:
        """C 类：信息不完整先挂起追问，用户回答后同一条任务续跑，草稿不丢。"""
        self.script_chat(_intent_json(time_range=None))
        first = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "有人进店的时候提醒我",
                                    "session_id": "sess-clarify"}))
        self.assertEqual(first["status"], "clarify")
        self.assertTrue(first["clarify"]["question"])
        self.assertEqual(len(first["clarify"]["options"]), 2)
        self.assertEqual(first["config"]["focus_events"], ["人员进入"])

        time_called = self.script_chat(_time_json("20:00", "06:00"))
        second = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "晚上8点到早上6点",
                                    "session_id": "sess-clarify"}))
        self.assertEqual(second["status"], "pending_confirm")
        self.assertEqual(second["task_id"], first["task_id"])
        self.assertEqual(second["config"]["time_range"], {"start": "20:00", "end": "06:00"})
        # 挂起前那句 understand 已经被步骤表缓存，续跑只该多打澄清这一次模型
        self.assertEqual(time_called.n, 1)
        self.assertEqual(time_called.last_user().count("晚上8点到早上6点"), 1)

    async def test_clarify_answer_unparsable_falls_back_to_allday(self) -> None:
        """回答抽不出时间段：全天兜底落进配置，任务照常进「等确认」。

        步骤把「没听懂」写进了 ``note``，但 ``/api/ai/intent`` 的 pending_confirm 载荷
        里没有这一格（见 api/intent.py 的 payload），所以调用方只看到时间变成了
        00:00~23:59，看不到那是兜底 —— 这里先按现状断言，要不要把兜底说出来待定。
        """
        self.script_chat(_intent_json(time_range=None))
        await self.client.post("/api/ai/intent", json={
            "message": "有人进店提醒我", "session_id": "sess-fallback"})
        self.script_chat("not json at all", "still not json", "nope")
        data = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "随便什么时候",
                                    "session_id": "sess-fallback"}))
        self.assertEqual(data["status"], "pending_confirm")
        self.assertEqual(data["config"]["time_range"], {"start": "00:00", "end": "23:59"})
        self.assertIn("00:00~23:59", data["confirm_text"])

    async def test_confirm_action_saves(self) -> None:
        """确认后落 saved，config 与确认前一致（保存不该改内容）。"""
        self.script_chat(_intent_json())
        before = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "晚上10点以后有人进店提醒我",
                                    "session_id": "sess-save"}))
        self.assertEqual(before["status"], "pending_confirm")
        after = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "确认", "session_id": "sess-save",
                                    "action": "confirm"}))
        self.assertEqual(after["status"], "saved")
        self.assertEqual(after["config"], before["config"])
        self.assertIn("已保存", after["reply"])

    async def test_reject_cancels_save(self) -> None:
        """驳回：任务以失败收尾，回复里把没保存的那份配置复述一遍，方便用户改。"""
        self.script_chat(_intent_json())
        await self.client.post("/api/ai/intent", json={
            "message": "晚上10点以后有人进店提醒我", "session_id": "sess-reject"})
        after = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "取消", "session_id": "sess-reject"}))
        self.assertEqual(after["status"], "unsupported")
        self.assertIn("已取消保存", after["reply"])

    async def test_out_of_boundary_returns_reason(self) -> None:
        """B 类：超出能力边界不生成配置，原文带出模型的修改建议。"""
        self.script_chat(_intent_json(
            supported=False, understood=True,
            unsupported_reason="当前暂不支持「徘徊」等连续行为识别，"
                               "可改为有人进入店铺时提醒。"))
        data = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "有人在店门口徘徊超过5分钟提醒我"}))
        self.assertEqual(data["status"], "unsupported")
        self.assertIn("暂不支持", data["reply"])
        self.assertEqual(data["config"], core.draft_default())
        self.assertIsNone(data["confirm_text"])
        # 业务性失败（需求本身超出能力边界）不属于 §5.4.4.5 的七类异常，码留空。
        self.assertIsNone(data["code"])

    async def test_no_event_recognised_is_unsupported(self) -> None:
        """听得懂但一个事件都没抽出来 —— 不能返回一份空配置让人以为设好了。"""
        self.script_chat(_intent_json(focus_events=[], mute_events=[]))
        data = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "帮我看着点店里"}))
        self.assertEqual(data["status"], "unsupported")
        self.assertIn("未识别到", data["reply"])

    async def test_bad_json_retries_three_times_then_parse_failed(self) -> None:
        """输出三次不合 Schema：码进 ``code``、``reply`` 只剩可读原因，且真跑满三遍。"""
        chat = self.script_chat("乱七八糟", "还是乱七八糟", "仍然乱七八糟", "再多一句")
        data = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "晚上有人进店提醒我"}))
        self.assertEqual(chat.n, 3)
        self.assertEqual(data["status"], "unsupported")
        self.assertEqual(data["code"], ec.AI_PARSE_FAILED)
        self.assertNotIn(ec.AI_PARSE_FAILED, data["reply"])

    async def test_unsupported_exception_prefix_stripped(self) -> None:
        """引擎前缀「步骤[x]重试 n 次仍失败: 」不该漏到对外文案里。"""
        self.script_chat(_intent_json(supported=False, unsupported_reason="不支持这种说法"))
        data = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "有人摸鱼就提醒我"}))
        self.assertNotIn("仍失败", data["reply"])
        self.assertNotIn("步骤[", data["reply"])

    async def test_wait_timeout_turns_into_running_with_task_id(self) -> None:
        """同步等待超时不等于失败：回 running + task_id，任务继续跑到挂起。"""
        self.script_chat(("sleep", 2.0, _intent_json()))
        data = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "晚上10点以后有人进店提醒我",
                                    "session_id": "sess-slow", "wait_secs": 1}))
        self.assertEqual(data["status"], "running")
        self.assertIn("稍后可用 task_id 查询", data["reply"])
        row = await self.wait_status(data["task_id"], task_db.AWAITING)
        self.assertEqual(row.status, task_db.AWAITING)

    async def test_session_isolation(self) -> None:
        """换一个 session 就是另一条任务：挂起中的草稿不会串到别人身上。"""
        self.script_chat(_intent_json(time_range=None))
        a = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "有人进店提醒我", "session_id": "sess-a"}))
        b = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "有包裹送达提醒我", "session_id": "sess-b"}))
        self.assertNotEqual(a["task_id"], b["task_id"])
        self.assertEqual(b["session_id"], "sess-b")
        row_b = await task_repo.get(b["task_id"])
        self.assertEqual(row_b.session_id, "sess-b")

    async def test_empty_message_never_reaches_model(self) -> None:
        """空输入在步骤里就拒了，不该花一次模型钱。"""
        chat = self.script_chat(_intent_json())
        data = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "   "}))
        self.assertEqual(chat.n, 0)
        self.assertEqual(data["status"], "unsupported")
        self.assertIn("text", data["reply"])
        self.assertEqual(data["code"], ec.FIELD_MISSING)

    async def test_session_resolves_to_db_task_not_process_memory(self) -> None:
        """会话状态查的是任务表：重启进程、多实例都不该丢挂起的配置。"""
        self.script_chat(_intent_json(time_range=None))
        data = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "有人进店提醒我", "session_id": "sess-db"}))
        row = await task_repo.latest_by_session("sess-db", "alarm_config")
        self.assertIsNotNone(row)
        self.assertEqual(row.task_id, data["task_id"])
        self.assertEqual(row.status, task_db.AWAITING)
        self.assertEqual(row.biz_key, "intent:sess-db")


# ===========================================================================
# /api/ai/recognize —— 设备报警处理链路（文档 5.4）
# ===========================================================================
class RecognizeContractTest(_AlarmBase):

    async def test_sync_focus_hit(self) -> None:
        """同步一条路：命中关注事件 → 建议告警，坐标与原因都在返回里。"""
        vl = self.script_vl(_perception_json(detected_events=["人员进入"]))
        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/1.jpg", "event_id": "ev-focus",
            "config": {"focus_events": ["人员进入"], "mute_events": ["宠物出现"]}}))
        self.assertEqual(vl.n, 1)
        self.assertTrue(data["suggest_alarm"])
        self.assertIn("命中重点关注事件", data["business_reason"])
        self.assertEqual(data["focus_hit"], ["人员进入"])
        self.assertEqual(data["mute_hit"], [])
        self.assertEqual(data["targets"][0]["bbox"], [0.1, 0.2, 0.3, 0.6])
        self.assertEqual(data["model"], llm_client.default_vl_model())
        self.assertTrue(data["task_id"])
        self.assertIsInstance(data["trace"], list)

    async def test_node_tier_from_orchestrator_reaches_the_vl_call(self) -> None:
        """编排台上给 ``perceive_image`` 换档，识别那一次调用真发这个模型名。

        这条用例是收口项③（缺口 A3：视觉模型只能改 ``.env`` 再重启）的契约：清单、
        档位解析、调用点接线三段任意一段没接上，这里读到的就还是默认档。同时钉住
        ``match_rules`` 记账的那一格 ``model`` —— 业务对账时它必须是实际跑的那一档，
        不是「设置中心此刻写着什么」。
        """
        put = await self.client.put("/api/flow/config/prompt", json={
            "type": "alarm_recognize", "node": "perceive_image", "part": "model",
            "content": "qwen3-vl-plus", "updated_by": "alarm_api_test"})
        self.assertTrue(put.json().get("ok"), put.text)
        try:
            vl = self.script_vl(_perception_json())
            data = self.data(await self.client.post("/api/ai/recognize", json={
                "image_url": "http://img/2.jpg", "event_id": "ev-tier"}))
            self.assertEqual(vl.calls[0][1]["model"], "qwen3-vl-plus")
            # 没在页面上表态思考 → 这个键交出去但值为 None，由 vl_completion 决定不发
            self.assertIsNone(vl.calls[0][1]["enable_thinking"])
            self.assertEqual(data["model"], "qwen3-vl-plus")
        finally:
            await self.client.delete("/api/flow/config/prompt", params={
                "type": "alarm_recognize", "node": "perceive_image",
                "part": "model"})
        vl2 = self.script_vl(_perception_json())
        self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/3.jpg", "event_id": "ev-tier-back"}))
        self.assertEqual(vl2.calls[0][1]["model"], llm_client.default_vl_model())

    async def test_mute_hit_blocks_alarm(self) -> None:
        """命中勿扰优先于关注：这一条要压住，否则用户设了「宠物不提醒」还在推。"""
        self.script_vl(_perception_json(detected_events=["宠物出现", "人员进入"]))
        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/2.jpg", "event_id": "ev-mute",
            "config": {"focus_events": ["人员进入"], "mute_events": ["宠物出现"]}}))
        self.assertFalse(data["suggest_alarm"])
        self.assertIn("命中勿扰事件", data["business_reason"])

    async def test_no_valuable_target_falls_back(self) -> None:
        """画面无价值目标（起雾、空场景）→ 统一走勿扰兜底（文档 5.2.4.2 第二类）。"""
        self.script_vl(_perception_json(has_valuable_target=False, detected_events=[]))
        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/3.jpg", "event_id": "ev-empty",
            "config": {"focus_events": ["人员进入"]}}))
        self.assertFalse(data["suggest_alarm"])
        self.assertIn("无有价值目标", data["business_reason"])

    async def test_time_window_blocks_when_out_of_range(self) -> None:
        """拍摄时间在检测时段外：不看画面就该压住，且原因里要说清是哪段。"""
        self.script_vl(_perception_json())
        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/4.jpg", "event_id": "ev-time",
            "captured_at": "2026-11-05T12:00:00+08:00",
            "config": {"focus_events": ["人员进入"],
                       "time_range": {"start": "22:00", "end": "08:00"}}}))
        self.assertFalse(data["suggest_alarm"])
        self.assertIs(False, data["time_in_range"])
        self.assertIn("22:00~08:00", data["business_reason"])

    async def test_time_window_allows_inside_cross_day(self) -> None:
        """跨天窗口的凌晨要放行 —— 这条判反了就是「设了夜间告警结果白天狂推」。"""
        self.script_vl(_perception_json())
        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/5.jpg", "event_id": "ev-night",
            "captured_at": "2026-11-05T03:00:00+08:00",
            "config": {"focus_events": ["人员进入"],
                       "time_range": {"start": "22:00", "end": "08:00"}}}))
        self.assertTrue(data["suggest_alarm"])
        self.assertIs(True, data["time_in_range"])

    async def test_missing_captured_at_reports_unknown_not_false(self) -> None:
        """宏视没带拍摄时间时，时间判定必须是「不知道」，不能当成不在窗口内而误压。"""
        self.script_vl(_perception_json())
        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/6.jpg", "event_id": "ev-nots",
            "config": {"focus_events": ["人员进入"],
                       "time_range": {"start": "22:00", "end": "08:00"}}}))
        self.assertIsNone(data["time_in_range"])
        self.assertTrue(data["suggest_alarm"])

    async def test_callback_mode_returns_receipt_then_result_queryable(self) -> None:
        """给回调地址就立即回执，结果按 event_id 查 —— 宏视侧不会撞 HTTP 超时。"""
        vl = self.script_vl(_perception_json())
        receipt = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/7.jpg", "event_id": "ev-async",
            "callback_url": "http://127.0.0.1:9099/hook",
            "config": {"focus_events": ["人员进入"]}}))
        self.assertTrue(receipt["async"])
        self.assertEqual(receipt["event_id"], "ev-async")
        self.assertEqual(receipt["result_url"], "/api/ai/recognize/ev-async")
        self.assertTrue(receipt["task_id"])

        got = self.body_of(await self.client.get("/api/ai/recognize/ev-async"))
        self.assertTrue(got["ok"], got)
        row = await self.wait_status(receipt["task_id"], *list(task_db.TERMINAL))
        self.assertEqual(row.status, task_db.SUCCEEDED)
        body = self.data(await self.client.get("/api/ai/recognize/ev-async"))
        self.assertTrue(body["match_rules"]["suggest_alarm"])
        self.assertEqual(vl.n, 1)

    async def test_wait_secs_zero_is_also_async(self) -> None:
        """wait_secs=0 是「不等」的另一种写法，回执形状要和回调模式一致。"""
        self.script_vl(_perception_json())
        receipt = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/8.jpg", "event_id": "ev-zero", "wait_secs": 0,
            "config": {"focus_events": ["人员进入"]}}))
        self.assertTrue(receipt["async"])
        self.assertTrue(receipt["task_id"])

    async def test_event_id_is_idempotent_no_second_model_call(self) -> None:
        """同 event_id 重推命中同一条任务：宏视 HTTP 超时重推不许再花一次模型钱。"""
        vl = self.script_vl(_perception_json())
        payload = {"image_url": "http://img/9.jpg", "event_id": "ev-dedupe",
                   "config": {"focus_events": ["人员进入"]}}
        a = self.data(await self.client.post("/api/ai/recognize", json=payload))
        b = self.data(await self.client.post("/api/ai/recognize", json=payload))
        self.assertEqual(a["task_id"], b["task_id"])
        self.assertEqual(vl.n, 1)

    async def test_empty_image_url_never_reaches_model(self) -> None:
        """没有图片地址就在接收步骤拒掉，一次模型都不该打。"""
        vl = self.script_vl(_perception_json())
        body = self.body_of(await self.client.post("/api/ai/recognize", json={
            "image_url": "", "event_id": "ev-noimg"}))
        self.assertFalse(body["ok"])
        self.assertEqual(body["code"], ec.FIELD_MISSING)
        self.assertIn("image_url", body["error"])
        self.assertEqual(vl.n, 0)

    async def test_seven_error_codes_are_machine_readable(self) -> None:
        """文档 §5.4.4.5 的七类异常逐条从识别接口产得出，码在 code 里、句子在 error 里。

        「阿里需明确异常返回格式及错误码，宏视根据异常状态进行后续业务兜底处理」—— 兜底
        按码分支，所以这一屏断的是两件事：一类都不能产不出来（少一条宏视就分支不到），
        以及码不许混进可读句子里（句子会为了让人看懂而改，改了就不能再当条件用）。
        """
        cases = [
            (ec.MODEL_TIMEOUT, httpx.TimeoutException("too slow")),
            (ec.MODEL_CALL_FAILED, httpx.ConnectError("connection refused")),
            (ec.IMAGE_UNAVAILABLE, _http_status(400, "Failed to download the image from url")),
            (ec.PROVIDER_ERROR, _http_status(429, "Requests are throttled")),
            (ec.AI_PARSE_FAILED, "模型回了一段中文说明，不是 JSON"),
            (ec.RESULT_INVALID, _perception_json(detected_events="人员进入")),
            (ec.FIELD_MISSING, _perception_json(summary="")),
        ]
        vl = self.script_vl_plan()
        for i, (want, reply) in enumerate(cases):
            vl.reply = reply
            body = self.body_of(await self.client.post("/api/ai/recognize", json={
                "image_url": "http://img/code.jpg", "event_id": f"ev-code-{i}"}))
            self.assertFalse(body["ok"], want)
            self.assertEqual(body["code"], want, body["error"])
            self.assertNotIn(want, body["error"], "码漏进可读句子了")
            self.assertTrue(body["error"], "error 不能只有码没有原因")
        self.assertEqual({c[0] for c in cases}, set(ec.CODES),
                         "码表里有一类没被这条屏覆盖，交付文档就写不满七类")

    async def test_bad_perception_retries_three_times_then_parse_failed(self) -> None:
        """视觉输出不合 Schema：回灌重跑到第三遍仍不合才认输，码 AI_PARSE_FAILED。"""
        vl = self.script_vl("非 JSON", "还是非 JSON", "仍然非 JSON", "备用")
        body = self.body_of(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/junk.jpg", "event_id": "ev-junk"}))
        self.assertEqual(vl.n, 3)
        self.assertFalse(body["ok"])
        self.assertEqual(body["code"], ec.AI_PARSE_FAILED)

    async def test_relative_1000_bbox_normalized_to_unit(self) -> None:
        """Qwen-VL 原生给 0~1000 相对坐标，出口必须已经换算成 0~1 小数。"""
        self.script_vl(_perception_json(
            targets=[{"label": "人", "bbox": [200, 300, 600, 900], "confidence": 900}]))
        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/10.jpg", "event_id": "ev-box",
            "config": {"focus_events": ["人员进入"]}}))
        self.assertEqual(data["targets"][0]["bbox"], [0.2, 0.3, 0.6, 0.9])
        self.assertLessEqual(data["targets"][0]["confidence"], 1.0)

    async def test_inverted_bbox_dropped_not_fatal(self) -> None:
        """坐标框反了（x1>x2）只丢那一个目标，不能整条识别失败。"""
        self.script_vl(_perception_json(targets=[
            {"label": "人", "bbox": [0.6, 0.2, 0.3, 0.6], "confidence": 0.9},
            {"label": "车", "bbox": [0.1, 0.1, 0.2, 0.2], "confidence": 0.8},
        ]))
        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/11.jpg", "event_id": "ev-badbox",
            "config": {"focus_events": ["人员进入"]}}))
        self.assertEqual([t["label"] for t in data["targets"]], ["车"])

    async def test_unlisted_event_labels_filtered_out(self) -> None:
        """模型回了词表外的事件（「有人跌倒」）要丢掉，不许流进宏视的规则引擎。"""
        self.script_vl(_perception_json(detected_events=["人员进入", "有人跌倒"]))
        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/12.jpg", "event_id": "ev-label",
            "config": {"focus_events": ["人员进入"]}}))
        self.assertEqual(data["detected_events"], ["人员进入"])

    async def test_result_query_reports_error_for_failed_task(self) -> None:
        """异步模式下按 event_id 查询：失败任务要把码和原因分两格带回去，而不是空结果。

        任务表里只有 ``error`` 一个字符串列，存的是「CODE: 原因」还套着引擎那句重试前缀 ——
        查询出口必须自己剥干净，否则宏视拿到的是 ``code=null``，兜底分支就永远走不到。
        """
        resp = httpx.Response(400, text="download failed")
        self.script_vl(httpx.HTTPStatusError("boom", request=httpx.Request("GET", "http://m"),
                                             response=resp))
        receipt = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/13.jpg", "event_id": "ev-asyncbad", "wait_secs": 0}))
        row = await self.wait_status(receipt["task_id"], *list(task_db.TERMINAL))
        self.assertIn("IMAGE_UNAVAILABLE", row.error)  # 库里存的原样：前缀 + 码都在
        got = self.data(await self.client.get("/api/ai/recognize/ev-asyncbad"))
        self.assertEqual(got["status"], task_db.FAILED)
        self.assertEqual(got["code"], ec.IMAGE_UNAVAILABLE)
        self.assertNotIn(ec.IMAGE_UNAVAILABLE, got["error"])
        self.assertIsNone(got["match_rules"])

    async def test_callback_body_carries_the_same_code(self) -> None:
        """回调体的 code 与查询出口同源：两处都从 task.error 现拆，不能一个有一个没有。"""
        def row(err: str):
            return SimpleNamespace(task_id="cb-1", flow_type="alarm_recognize",
                                   biz_key="ev-1", session_id="s-1", status=task_db.FAILED,
                                   attempt=1, created_at=None, finished_at=None,
                                   result=None, error=err)

        payload = callback.build_payload(
            row("步骤[perceive_image]重试 1 次仍失败: MODEL_TIMEOUT: 模型响应超时"))
        self.assertEqual(payload["code"], ec.MODEL_TIMEOUT)
        self.assertEqual(payload["error"], "模型响应超时")
        business = callback.build_payload(row("当前暂不支持该需求"))
        self.assertIsNone(business["code"])
        self.assertEqual(business["error"], "当前暂不支持该需求")

    async def test_unknown_event_id_returns_not_found(self) -> None:
        body = self.body_of(await self.client.get("/api/ai/recognize/no-such-event"))
        self.assertFalse(body["ok"])
        self.assertIn("未找到 event_id", body["error"])

    async def test_abstract_mute_keeps_alarm_on_real_target(self) -> None:
        """文档 5.2.4.2 第二类勿扰不是「有目标也压掉」。

        原话是「当画面中不存在有价值的目标或有效事件时，不要产生告警」。起雾时镜头里
        真有人，那正是店主要的那条提醒 —— 这一格只管画面质量造成的空告警。
        """
        self.script_vl(_perception_json(has_valuable_target=True,
                                        detected_events=["人员进入"]))
        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/14.jpg", "event_id": "ev-abstract-real",
            "config": {"focus_events": ["人员进入"], "mute_abstract": True}}))
        self.assertTrue(data["suggest_alarm"])
        self.assertIn("命中重点关注事件", data["business_reason"])

    async def test_abstract_mute_suppresses_empty_frame(self) -> None:
        """勾了这一项 + 画面无有效目标 → 压掉，且理由要说清是按用户这条配置压的。"""
        self.script_vl(_perception_json(has_valuable_target=False, detected_events=[]))
        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/16.jpg", "event_id": "ev-abstract-empty",
            "config": {"focus_events": ["人员进入"], "mute_abstract": True}}))
        self.assertFalse(data["suggest_alarm"])
        self.assertIn("按你设置的环境类勿扰", data["business_reason"])

    async def test_abstract_mute_guessed_from_raw_mute_events(self) -> None:
        """宏视直传的老配置只有事件名：关键词必须在按支持标签过滤**之前**认。

        「镜头起雾」不是 SUPPORTED_EVENTS 里的标签，先过滤再猜就永远猜不中，
        用户那条勿扰会被静默丢掉。
        """
        self.script_vl(_perception_json(has_valuable_target=False, detected_events=[]))
        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/17.jpg", "event_id": "ev-abstract-raw",
            "config": {"focus_events": ["人员进入"], "mute_events": ["镜头起雾"]}}))
        self.assertFalse(data["suggest_alarm"])
        self.assertIn("按你设置的环境类勿扰", data["business_reason"])

    async def test_abstract_mute_off_keeps_the_alarm(self) -> None:
        """开关没打开时什么都不变：这一格默认 False，不能让老配置突然不提醒。"""
        self.script_vl(_perception_json(has_valuable_target=True,
                                        detected_events=["人员进入"]))
        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/15.jpg", "event_id": "ev-abstract-off",
            "config": {"focus_events": ["人员进入"]}}))
        self.assertTrue(data["suggest_alarm"])


# ===========================================================================
# /api/ai/recommend —— 场景化事件推荐（文档 3.3.1 / 5.3）
# ===========================================================================
class RecommendContractTest(_AlarmBase):

    async def test_scene_list_is_computed_from_table(self) -> None:
        """不带 scene 时的清单由表现算，写死条数就是下一轮加场景时的坑。"""
        data = self.data(await self.client.get("/api/ai/recommend"))
        self.assertEqual(len(data), len(core.RECOMMEND_TABLE))
        self.assertEqual({d["scene"] for d in data}, set(core.RECOMMEND_TABLE))
        for d in data:
            self.assertEqual(set(d), {"scene", "label", "focus_events",
                                      "mute_events", "notes"})
            self.assertTrue(d["focus_events"])

    async def test_single_scene_matches_table(self) -> None:
        item = core.RECOMMEND_TABLE["店铺"]
        data = self.data(await self.client.get("/api/ai/recommend?scene=店铺"))
        self.assertEqual(data["scene"], "店铺")
        self.assertEqual(data["focus_events"], item["focus_events"])
        self.assertEqual(data["mute_events"], item["mute_events"])

    async def test_unknown_scene_lists_options(self) -> None:
        """场景名不对要说清有哪些可选，否则 APP 侧只能靠猜。"""
        body = self.body_of(await self.client.get("/api/ai/recommend?scene=仓库"))
        self.assertFalse(body["ok"])
        self.assertIn("暂不支持场景", body["error"])
        for scene in core.RECOMMEND_TABLE:
            self.assertIn(scene, body["error"])

    async def test_recommend_scenes_share_boundary_list(self) -> None:
        """推荐表与能力边界的场景集合必须同源（两处各写一份迟早会漂）。"""
        self.assertEqual(set(core.RECOMMEND_TABLE), set(core.SUPPORTED_SCENES))

    async def test_recommended_events_are_all_detectable(self) -> None:
        """推荐的每个事件都必须在可检测词表里，否则用户确认后报警永远不命中。"""
        for item in core.RECOMMEND_TABLE.values():
            for event in item["focus_events"] + item["mute_events"]:
                self.assertIn(event, core.SUPPORTED_EVENTS, item["label"])

    async def test_envelope_shape(self) -> None:
        body = self.body_of(await self.client.get("/api/ai/recommend"))
        self.assertEqual(set(body), {"ok", "valuetype", "data", "error"})


# ===========================================================================
# 感知替身 —— 「模拟实际操作」页面推一条报警时走的那条路
# ===========================================================================
class StandInRecognizeTest(_AlarmBase):
    """``input.perception_stand_in`` 只从 /api/ai/tasks 进来，判定链一步不少。

    替身省的不是判定，是视觉模型：清洗尺子、时间窗、关注/勿扰优先级必须和实图路径
    完全一致，否则页面演示出来的结论不代表真环境。所以这一屏既断言「模型一次没打」，
    也断言「脏替身照样被同一把尺子削」。
    """

    async def _submit(self, stand_in, **over) -> dict:
        text = json.dumps({"captured_at": over.get("captured_at"),
                           "event_id": "ev-stand-in",
                           "config": over.get("config") or {}}, ensure_ascii=False)
        return self.data(await self.client.post("/api/ai/tasks", json={
            "type": "alarm_recognize", "wait_secs": 20, "max_attempts": 1,
            "input": {"text": text, "perception_stand_in": stand_in},
        }))

    async def _result(self, task_id: str) -> dict:
        """识别流程没声明 FLOW_META.output，对外给的就是「全部步骤正文」那一份。"""
        result = self.data(await self.client.get(
            f"/api/ai/tasks/{task_id}/result"))["result"]
        return result["steps"]

    async def _run(self, stand_in, **over) -> tuple[dict, dict]:
        task = await self._submit(stand_in, **over)
        self.assertEqual(task["status"], task_db.SUCCEEDED, task.get("error"))
        return task, await self._result(task["task_id"])

    async def test_stand_in_needs_no_image_and_no_model_call(self) -> None:
        """没有公网真图也跑得通：一次模型都不打，关注命中照样算出来。"""
        fake = self.script_vl(_perception_json())
        task, result = await self._run(
            sim.perception_for("event:人员进入", "店铺"),
            captured_at="2026-11-05T23:00:00",
            config={"focus_events": ["人员进入"],
                    "time_range": {"start": "22:00", "end": "08:00"}})
        self.assertEqual(fake.n, 0, "替身不该惊动视觉模型")
        self.assertIs(result["perceive_image"]["stand_in"], True)
        match = result["match_rules"]
        self.assertEqual(match["focus_hit"], ["人员进入"])
        self.assertTrue(match["suggest_alarm"])
        self.assertTrue(match["time_in_range"])

    async def test_stand_in_mute_beats_focus(self) -> None:
        """全事件剧本：关注与勿扰同时命中时，优先级仍由 match() 那套规则决定。"""
        self.script_vl(_perception_json())
        _, result = await self._run(
            sim.perception_for("all_events"),
            captured_at="2026-11-05T23:00:00",
            config={"focus_events": ["人员进入"], "mute_events": ["车辆出现"]})
        match = result["match_rules"]
        self.assertIn("车辆出现", match["mute_hit"])
        self.assertFalse(match["suggest_alarm"])
        self.assertIn("勿扰", match["business_reason"])

    async def test_stand_in_empty_scene_uses_the_same_fallback(self) -> None:
        self.script_vl(_perception_json())
        _, result = await self._run(
            sim.perception_for("empty"), config={"focus_events": ["人员进入"]})
        match = result["match_rules"]
        self.assertFalse(match["suggest_alarm"])
        self.assertIn("无有价值目标", match["business_reason"])

    async def test_stand_in_is_still_cleaned_by_the_same_ruler(self) -> None:
        """脏替身不享受豁免：不认识的标签被丢掉、越界坐标照样归一、场景退回「其他」。"""
        self.script_vl(_perception_json())
        dirty = {"scene": "火星", "has_valuable_target": True,
                 "detected_events": ["人员进入", "UFO"],
                 "targets": [{"label": "人", "bbox": [100, 200, 300, 600]}],
                 "summary": "有人进店", "rationale": ""}
        _, result = await self._run(dirty, config={"focus_events": ["UFO"]})
        perceive = result["perceive_image"]
        self.assertEqual(perceive["scene"], "其他")
        self.assertEqual(perceive["detected_events"], ["人员进入"])
        self.assertEqual(perceive["targets"][0]["bbox"], [0.1, 0.2, 0.3, 0.6])

    async def test_stand_in_without_summary_fails_with_a_code(self) -> None:
        """缺必填字段：任务表那一列存的原样也拆得出码，页面当场能读出不合法在哪。"""
        self.script_vl(_perception_json())
        task = await self._submit(dict(sim.perception_for("event:人员进入"), summary=""))
        self.assertEqual(task["status"], task_db.FAILED)
        self.assertEqual(ec.split(task["error"])[0], ec.FIELD_MISSING)

    async def test_recognize_endpoint_ignores_the_stand_in(self) -> None:
        """对外契约不许被模拟字段污染：宏视那样多塞一个键，走的仍是真模型。"""
        fake = self.script_vl(_perception_json())
        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/1.jpg", "event_id": "ev-no-stand-in",
            "perception_stand_in": sim.perception_for("event:车辆出现"),
            "config": {"focus_events": ["人员进入"]}}))
        self.assertEqual(fake.n, 1, "替身生效就说明对外出口漏了")
        self.assertEqual(data["detected_events"], ["人员进入"])
        self.assertNotIn("stand_in", data)

    def test_sim_page_sends_every_config_field(self) -> None:
        """模拟页带出去的配置，键集必须跟得上 AlarmConfig。

        出过的洞：勾选框写的是 config.mute_abstract，而推送时手写的 config 只列了四个
        键，那条勾从来没离开过页面 —— 后端语义再对也白搭。前端自己的判据在
        web/tabs_smoke.mjs，这一条只管「后端加了一格、前端忘了带」这种跨语言漂移。
        """
        from api.recognize import AlarmConfig
        js = (Path(_APP_ROOT).parent / "web" / "src" / "alarmPush.js").read_text("utf-8")
        body = js.split("export function alarmConfigPayload", 1)[1]
        body = body.split("export function", 1)[0]
        for name in AlarmConfig.model_fields:
            self.assertIn(f"{name}:", body, f"模拟页推送没带 {name}")


# ===========================================================================
# /api/ai/sim/* —— 模拟页的剧本清单与时间戳（全部现算，不打模型）
# ===========================================================================
class AlarmSimCatalogTest(_AlarmBase):
    """剧本条数、场景集合、时间戳都由 alarm_core 的清单推导，前端不抄第二份。"""

    async def test_envelope_and_field_shape(self) -> None:
        body = self.body_of(await self.client.get("/api/ai/sim/scripts"))
        self.assertEqual(set(body), {"ok", "valuetype", "data", "error"})
        self.assertEqual(set(body["data"]), {"scenes", "scene", "events",
                                            "abstract_mute_keywords", "scripts"})

    async def test_one_script_per_supported_event_plus_edges(self) -> None:
        """事件剧本与 SUPPORTED_EVENTS 一一对应；边界/组合剧本按 kind 数，不写死条数。"""
        data = self.data(await self.client.get("/api/ai/sim/scripts"))
        keys = {s["key"] for s in data["scripts"]}
        for ev in core.SUPPORTED_EVENTS:
            self.assertIn(f"event:{ev}", keys)
        self.assertEqual(len([s for s in data["scripts"] if s["kind"] == "事件"]),
                         len(core.SUPPORTED_EVENTS))
        self.assertTrue([s for s in data["scripts"] if s["kind"] != "事件"])
        self.assertEqual(set(data["scenes"]), set(core.SUPPORTED_SCENES))
        self.assertEqual(data["events"], core.SUPPORTED_EVENTS)

    async def test_every_script_body_is_already_valid(self) -> None:
        """页面拿到的剧本必须逐字节过得了清洗尺子，否则展示的和推出来的不是一回事。"""
        for item in sim.scripts("店铺"):
            body = item["perception"]
            self.assertEqual(core.validate_perception(dict(body)), body, item["key"])

    async def test_unsupported_scene_falls_back_to_the_default_one(self) -> None:
        data = self.data(await self.client.get("/api/ai/sim/scripts?scene=仓库"))
        self.assertEqual(data["scene"], core.SUPPORTED_SCENES[0])
        self.assertEqual(data["scripts"][0]["perception"]["scene"], data["scene"])

    async def test_times_for_a_cross_day_range(self) -> None:
        """22:00~08:00 跨天：两个时间戳都得给得出，且判定结果与名字相符（用同一把尺子验）。"""
        data = self.data(await self.client.get(
            "/api/ai/sim/times?start=22:00&end=08:00"))
        tr = {"start": "22:00", "end": "08:00"}
        self.assertTrue(core.in_time_range(data["in_range"]["captured_at"], tr))
        self.assertIs(core.in_time_range(data["out_of_range"]["captured_at"], tr), False)

    async def test_all_day_range_has_no_outside_timestamp(self) -> None:
        """全天时段本来就无所谓内外：给原因，而不是硬凑一个假时间。"""
        data = self.data(await self.client.get(
            "/api/ai/sim/times?start=00:00&end=23:59"))
        self.assertIsNone(data["out_of_range"])
        self.assertIn("全天", data["note"])
        self.assertTrue(data["in_range"]["captured_at"])

    async def test_no_time_range_is_shown_as_the_window_it_was_expanded_to(self) -> None:
        """用户还没配时间段：回参要既说「你没配」，又说「按 00:00~23:59 算的」。"""
        data = self.data(await self.client.get("/api/ai/sim/times"))
        self.assertIsNone(data["time_range"])
        self.assertEqual(data["displayed_as"], {"start": "00:00", "end": "23:59"})
        self.assertIsNone(data["out_of_range"])
        self.assertIn("全天", data["note"])

    async def test_half_a_time_range_says_which_end_is_missing(self) -> None:
        body = self.body_of(await self.client.get("/api/ai/sim/times?start=22:00"))
        self.assertFalse(body["ok"])
        self.assertIn("end", body["error"])

    async def test_unknown_script_lists_options(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            sim.perception_for("event:外星人")
        self.assertIn("外星人", str(ctx.exception))
        for key in sim.script_keys():
            self.assertIn(key, str(ctx.exception))


if __name__ == "__main__":
    unittest.main(verbosity=2)
