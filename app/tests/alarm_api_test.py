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
5. **只测得动的才算测过**：非法 JSON、bbox 不合法、坐标越界写成大数这些脏输出，
   都从接口的返回值上断言，不靠读代码确认；
6. **成功信封只有四个键**：``ok`` / ``valuetype`` / ``data`` / ``error``；失败时多一个
   ``code``（归类到七类才填，业务性失败为 ``null``），多别的键就算对外契约的回归；
7. **两处清单不许各说各话**：推荐表的场景集合必须与能力边界的场景集合同源；
8. **``config`` 在花钱之前过尺子**：判反的一位小时、坏掉的区域框、没法比对的标签写法都拦在
   登记前回 400（一次模型都不打）；事件标签本身**不再比清单**（11-23 起识别出什么就能关注
   什么）；确认屏只收确认与驳回，改规则那一句重跑新一轮。
   见 :class:`ConfigGateTest` 与 :class:`RuleRulerTest`。
"""
import asyncio
import base64
import json
import os
import pathlib
import sys
import tempfile
import unittest
import uuid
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
from common import callback, llm_client, outward, runtime, settings, task_db, task_repo  # noqa: E402
from common import models as md  # noqa: E402

API_KEY = "***"


SEM_MARK = "这一步只做一件事"


def derived_semantic(payload):
    """段1 的替身答案：从测线备好的那份抽取结果里派生一个 intent。

    为什么不各测线自己备：那样 30 多条只关心抽取/计费的用例都要改一遍，而且改完之后
    "段1 答不上来"这条真实路径反而没人测 —— 它由 `SplitIntentCallsTest` 专门钉。
    """
    try:
        d = json.loads(payload) if isinstance(payload, str) else payload
    except Exception:
        d = {}
    if isinstance(d, dict) and isinstance(d.get("intent"), dict):
        return json.dumps({"intent": d["intent"]}, ensure_ascii=False)
    focus = (d or {}).get("focus_events") or []
    first = focus[0] if focus else ""
    label = first.get("label") if isinstance(first, dict) else str(first or "")
    return json.dumps({"intent": {"subject": label, "subject_base": "无",
                                  "direction": "present", "place": "", "place_regions": [],
                                  "subject_scope": "single", "openable": False,
                                  "end_topic": False,
                                  "evidence": {"subject": label, "direction": "", "place": ""}}},
                      ensure_ascii=False)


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
        system = str(args[0]) if args else ""
        if SEM_MARK in system:
            # B-2：段1（语义归一）由夹具从**下一份抽取答案**派生 intent 回给它，且不消耗脚本
            nxt = self.replies[0] if len(self.replies) > 1 else self.replies[0]
            return derived_semantic(nxt)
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


def tr_of(cfg):
    """回包 config 里的第一段时段；没配就是 ``None``。

    12-07 起出参那份时段是 ``time_ranges``（最多三段），老键 ``time_range`` 不再回。
    测线读这一处而不是自己再拆列表，键名再变时只改这里。
    """
    wins = (cfg or {}).get("time_ranges") or []
    return wins[0] if wins else None


def _intent_json(**over) -> str:
    base = {"understood": True, "supported": True, "unsupported_reason": "",
            "scene": "商铺/门店", "focus_events": ["人员进入"], "mute_events": ["宠物出现"],
            "mute_abstract": False, "time_range": {"start": "22:00", "end": "08:00"},
            "region": None, "summary": "晚上10点到早上8点，有人进店提醒，宠物不提醒"}
    base.update(over)
    return json.dumps(base, ensure_ascii=False)


def _events_only_json(focus=None, mute=None) -> str:
    """补抽那一趟的替身：默认「这句没新增任何事件」。"""
    return json.dumps({"focus_events": list(focus or []),
                       "mute_events": list(mute or [])}, ensure_ascii=False)


def _time_json(start="22:00", end="08:00") -> str:
    return json.dumps({"start": start, "end": end})


def _no_new_events_json() -> str:
    """挂在时间那一问时，替身里那句回答「除了时间没新增事件」。

    自由文本回答这一轮程序会打两遍（时间那一遍 + 「这句还说了什么」那一遍），
    第二遍不给这一格的话，替身会把上面那份事件 JSON 当成新增项并进草稿，
    断言里看到的就不是它本来要验的那件事了。
    """
    return json.dumps({"focus_events": [], "mute_events": []})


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


class _BillingVl:
    """会记账的视觉替身：像真 ``vl_completion`` 那样把 token 账写进 ``usage_out``。

    记账口在 ``alarm_core.perceive`` 那侧（它传桶进去），所以替身必须照做「被调用就往
    桶里记」这一件事；入账走真的 :func:`common.llm_client.add_usage`，测的是接线而不是
    我对桶键的抄写。**每回的数都随次数变**（第 N 回记 N×prompt）：回灌重试的几遍该并进
    同一份账，两次都记同样的数就分不出「打了两遍」和「打了一遍记了两遍」。
    """

    def __init__(self, *replies, prompt: int = 1000, completion: int = 200):
        self.replies = list(replies) or [_perception_json()]
        self.prompt, self.completion = prompt, completion
        self.calls: list = []
        # 有些口要断言「这次有没有把开不开思考说清楚」，光记 model 分不出来
        self.thinkings: list = []

    async def __call__(self, system, user, image_url, *, model=None,
                       enable_thinking=None, usage_out=None):  # noqa: ARG001
        self.calls.append(model)
        self.thinkings.append(enable_thinking)
        n = len(self.calls)
        llm_client.add_usage(usage_out, {
            "model": model or "stub-vl",
            "usage": {"prompt_tokens": self.prompt * n,
                      "completion_tokens": self.completion * n,
                      "total_tokens": (self.prompt + self.completion) * n}})
        reply = self.replies[min(n - 1, len(self.replies) - 1)]
        if isinstance(reply, Exception):
            raise reply
        return reply

    @property
    def n(self) -> int:
        return len(self.calls)


def _http_status(code: int, text: str) -> httpx.HTTPStatusError:
    """模型网关返回的异常状态：判定看响应体，所以这一份要把正文带够。"""
    return httpx.HTTPStatusError(
        f"HTTP {code}", request=httpx.Request("POST", "http://m/chat"),
        response=httpx.Response(code, text=text))


def _perception_json(**over) -> str:
    base = {
        "scene": "商铺/门店",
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
    from api._errors import install as install_error_shape

    app = FastAPI()
    for r in routers:
        app.include_router(r)
    # 和服务同款：入参没写对回五个键的信封 + 400，不是框架那份 422
    install_error_shape(app)
    return app


async def _no_fetch(url: str) -> str:
    """取图口的默认桩：用例里的 ``image_url`` 是假地址，真下载会让每条用例去连一个不存在的域名。

    要测「我方到底下没下这张图」的那几条，自己把这层换回真函数（见 ``alarm_tiles_test``）。
    """
    return url


class _AlarmBase(IsolatedAsyncioTestCase):
    """三条接口共用的壳：临时 sqlite + 起 worker + ASGI 直连，不打网络不打模型。"""

    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="alarm_api_test_")
        db_path = os.path.join(self.tmpdir, "alarm.db").replace("\\", "/")
        # 写了几个就还几个：不还的话，同进程后面每一套都带着这把临时钥匙和一个指向已删
        # 库的 FLOW_DB_URL —— 靠「没配钥匙 = 开发模式放行」的用例会整屏 401（各跑各绿、
        # 拼一起红，红的看着像鉴权坏了）。判据见 admin_api_test.asyncTearDown 那段。
        self._env_keys = ("FLOW_DB_URL", "API_KEY", "FLOW_WORKER_CONCURRENCY",
                          "FLOW_POLL_INTERVAL", "FLOW_PROGRESS_FLUSH", "FLOW_RUNTIME")
        self._saved_env = {k: os.environ.get(k) for k in self._env_keys}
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
        p = mock.patch("common.alarm_core.inline_image", new=_no_fetch)
        p.start()
        self._patches.append(p)
        # 换档冷却是按模型名记的进程内状态（llm_client._cooling_until）。不清的话，上一条
        # 测试里「主档 429 → 换备用」会把主档冷却带到下一条：下一条第一次就直接走备用，
        # 于是「三遍都在主档」那种断言会莫名变红 —— 看着像代码坏了，其实是上一笔的余温。
        llm_client.reset_cooldowns()
        self.addCleanup(llm_client.reset_cooldowns)

    async def asyncTearDown(self) -> None:
        for p in self._patches:
            p.stop()
        await self.client.aclose()
        await runtime.stop_runtime(drain_secs=2)
        for key, saved in self._saved_env.items():
            if saved is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = saved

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

    def script_vl_billing(self, *replies, **kw) -> _BillingVl:
        """会往 ``usage_out`` 记账的视觉替身：测 token 账只能用它，``_Scripted`` 不接桶。"""
        fake = _BillingVl(*replies, **kw)
        self._patches.append(mock.patch("common.alarm_core.vl_completion", new=fake))
        self._patches[-1].start()
        return fake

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

    async def test_envelope_is_five_keys_with_a_return_code(self) -> None:
        """信封固定五个键，``code`` 恒在；接口多吐一个字段就是对外契约的回归。"""
        self.script_chat(_intent_json())
        body = self.body_of(await self.client.post(
            "/api/ai/intent", json={"message": "晚上10点以后有人进店提醒我，宠物不要提醒"}))
        self.assertEqual(set(body), {"ok", "valuetype", "data", "error", "code"})
        self.assertEqual(body["valuetype"], "json")
        self.assertIsNone(body["error"])
        # 成功也占一格码：宏视要的判据是「每次返回都读 code」，不是成功判 ok、失败才判 code
        self.assertEqual(body["code"], ec.SUCCESS)

    async def test_complete_request_returns_pending_confirm(self) -> None:
        """A 类：支持且明确 —— 一次模型调用后直接进「等确认」，带复述文案。"""
        chat = self.script_chat(_intent_json())
        data = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "晚上10点以后有人进店提醒我，宠物不要提醒"}))
        self.assertEqual(chat.n, 2)
        self.assertEqual(data["status"], "pending_confirm")
        # 12-10 他定的模型：每一屏都有一排可点的，没有异议时就是「改哪儿」三条。
        # 这一格从「永远 None」变成「带三条」，是对客形状的一处新增（不改语义）。
        # 领起那句必须跟着这一排里**真有什么**走：只剩「换个时间段」时不许写「要更稳一点」。
        asked = data["clarify"] or {}
        self.assertIn("改哪儿", asked.get("question", ""), asked)
        self.assertTrue(set(asked.get("options") or []) <= set(core.EDIT_ASKS), asked)
        self.assertTrue(1 <= len(asked.get("options") or []) <= 3, asked)
        self.assertIn("当天 22:00 到第二天 08:00", data["confirm_text"])
        self.assertIn("重点关注：人员进入", data["confirm_text"])
        self.assertIn("勿扰事件：宠物出现", data["confirm_text"])
        self.assertEqual(data["config"]["focus_events"], ["人员进入"])
        self.assertEqual(data["config"]["mute_events"], ["宠物出现"])
        self.assertEqual(tr_of(data["config"]),
                         {"start": "22:00", "end": "08:00", "cross_day": True})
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
        # 12-09 文案那一族把那颗跟这句无关的夜间选项撤了（UAT N-010「按钮表意不明」）：
        # 这一问只留「全天」，别的钟点由客户说。钉的是「有现成可点的那一颗，且不塞无关选项」。
        self.assertEqual(first["clarify"]["options"], [core.TIME_ASK_ALL_DAY])
        self.assertEqual(first["config"]["focus_events"], ["人员进入"])

        # 第二趟吃的是「这句除了时间还说了什么」那份补抽：回的是「这句没新增事件」，
        # 否则并集会把替身里那份事件清单当真往草稿上加
        time_called = self.script_chat(_time_json("20:00", "06:00"), _no_new_events_json())
        second = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "晚上8点到早上6点",
                                    "session_id": "sess-clarify"}))
        self.assertEqual(second["status"], "pending_confirm")
        self.assertEqual(second["task_id"], first["task_id"])
        self.assertEqual(tr_of(second["config"]),
                         {"start": "20:00", "end": "06:00", "cross_day": True})
        # 挂起前那句 understand 已经被步骤表缓存，续跑多打的是澄清那一遍 + 补抽那一遍
        self.assertEqual(time_called.n, 2)
        self.assertEqual(time_called.last_user().count("晚上8点到早上6点"), 1)

    async def test_clarify_answer_unparsable_falls_back_to_allday(self) -> None:
        """回答抽不出时间段：按「没限定」落配置，任务照常进「等确认」，且不再重复问。

        12-07 之前这里落的是 ``00:00~23:59`` 这个伪窗 —— 判定与「没限定」等价，却让客户
        以为那句话被我们听懂了，还会把后面每一轮的时段追问顶掉。现在整窗统一退成没填
        （判据见 :func:`common.alarm_core.norm_window`），确认句念「全天」，
        而「答过时段那一问」记在 ``time_said`` 里，下一句改成别的不再问第二遍。
        """
        self.script_chat(_intent_json(time_range=None))
        await self.client.post("/api/ai/intent", json={
            "message": "有人进店提醒我", "session_id": "sess-fallback"})
        self.script_chat("not json at all", "still not json", "nope")
        data = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "随便什么时候",
                                    "session_id": "sess-fallback"}))
        self.assertEqual(data["status"], "pending_confirm")
        self.assertIsNone(data["config"].get("time_range"),
                          "抽不出时间段却还是落了一个整窗：那会顶掉后面的追问")
        self.assertIn("全天", data["confirm_text"], "屏上要说清这是全天，别让客户自己猜")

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
        after = self.body_of(await self.client.post(
            "/api/ai/intent", json={"message": "取消", "session_id": "sess-reject"}))
        self.assertEqual(after["data"]["status"], "unsupported")
        self.assertIn("已取消保存", after["data"]["reply"])
        # 驳回是人的决定，不是这次调用坏了：CANCELED 让宏视知道「别再重推」
        self.assertEqual(after["code"], ec.CANCELED)

    async def test_almost_closing_is_asked_instead_of_borrowing_closing_default(self) -> None:
        """「快打烊」不套「打烊后」的默认值：那是两个时间段，宁可让客户输入。

        12-08 他照出来的：调试台输入「快打烊的时候有人来通知我」，回的是
        「当天 22:00 到第二天 08:00」并说「时间按『打烊后』默认取…」—— 表里根本没有
        「快打烊」，是模型把它归一成「打烊后」，那个"快"字在归一结果里已经没了。
        替身这里就按模型真实会给的那格喂（``time_alias="打烊后"``）。
        追问那句还要**念回客户自己的说法**，否则屏上看着像「我方没听懂」。
        """
        for i, (msg, said) in enumerate((("快打烊的时候有人来通知我", "快打烊"),
                                         ("打烊前有人来通知我", "打烊前"),
                                         ("还没打烊有人来通知我", "还没打烊"))):
            chat = self.script_chat(_intent_json(time_range=None, time_alias="打烊后"))
            with self.subTest(text=msg):
                before = chat.n
                data = self.data(await self.client.post("/api/ai/intent", json={
                    "message": msg, "session_id": "sess-almost-%d" % i}))
                self.assertEqual(data["status"], "clarify",
                                 f"替客户定义了一个时间段：{data}")
                self.assertIn(said, "%s%s" % (data.get("reply") or "",
                                              json.dumps(data.get("clarify") or {},
                                                         ensure_ascii=False)),
                              f"追问那句没带回客户自己的说法：{data.get('reply')}")
                self.assertNotIn("默认取", str(data.get("note") or ""), data.get("note"))
                self.assertIsNone(tr_of(data.get("config") or {}),
                                  f"没追问却替客户填了时间段：{data.get('config')}")
                # 拦住套默认值靠的是读原话，不是再打一次模型去确认「这个代称带没带修饰词」
                self.assertEqual(chat.n - before, 2, "这一轮只该有意图理解那一次调用")

    async def test_an_alias_the_customer_never_said_does_not_fill_the_window(self) -> None:
        """「营业时间」不被归成「开门前」：那句里既没有「开门」也没有「前」，套出来是半夜那段。

        台上实测（本机隔离实例，真模型）：这句的 ``signals.time_alias`` 回的是「开门前」，
        查表 00:00~08:00 —— 客户要的是营业期间盯着，结果配成只在前半夜响，正好相反。
        提示词只给了七个词根，模型被要求挑最近的，所以这一格不能只靠提示词收：
        带汉字的句子由代码拿原话核，核不上就当没给，回到时段那一问。
        """
        chat = self.script_chat(_intent_json(time_range=None, time_alias="开门前"))
        before = chat.n
        data = self.data(await self.client.post("/api/ai/intent", json={
            "message": "营业时间有人进店提醒我", "session_id": "sess-ungrounded"}))
        self.assertEqual(data["status"], "clarify",
                         f"替客户套了他没说过的那个时间段：{data.get('config')}")
        self.assertIsNone(tr_of(data.get("config") or {}), data.get("config"))
        self.assertNotIn("默认取", str(data.get("note") or ""), data.get("note"))
        self.assertEqual(chat.n - before, 2, "核依据读的是原话，不该多打一次模型")

    async def test_time_alias_uses_the_default_table_instead_of_asking(self) -> None:
        """只说代称时不再多问一轮：按宏视 11-23 那张表套默认值，note 把这一步说出来。

        改造前「打烊后」会被抽成 ``time_range=null`` 然后挂起追问 —— 清单里这一行写的是
        「不需追问」。两头只能有一头对：现在按表填，并把「按 X 默认取 Y，要改直接说」发回
        给调用方（这一句在 ``data.note``，以前一直写在步骤输出里却从不发出去）。
        """
        chat = self.script_chat(_intent_json(time_range=None))
        data = self.data(await self.client.post("/api/ai/intent", json={
            "message": "打烊后有人进店提醒我", "session_id": "sess-alias"}))
        self.assertEqual(data["status"], "pending_confirm", "代称该直接套默认值，不该再追问")
        self.assertEqual(tr_of(data["config"]),
                         {"start": "22:00", "end": "08:00", "cross_day": True})
        self.assertIn("打烊后", data["note"])
        self.assertIn("直接说改成几点到几点", data["note"])
        self.assertEqual(chat.n, 2, "查表不是再打一次模型：这一轮还是只有意图理解那一次")

    async def test_a_user_given_clock_beats_the_alias(self) -> None:
        """用户说了钟点就按钟点：「晚上10点后」不能被"晚上"两个字拽成 18:00~22:00。"""
        self.script_chat(_intent_json(time_range=None))
        data = self.data(await self.client.post("/api/ai/intent", json={
            "message": "晚上10点后有人进店提醒我", "session_id": "sess-alias2"}))
        self.assertEqual(data["status"], "clarify", "只给起点，仍然该追问另一端")
        self.assertIsNone(tr_of(data["config"]))
        self.assertNotIn("note", data, "没套默认值就不该有那一格（老形状零变化）")

    async def test_a_counting_question_offers_a_settable_alternative(self) -> None:
        """「数一下有多少辆车」仍按问句答（不存配置），但要给一句能照着说的替代。

        宏视语料 #14 的期望是「部分可做·降级设+说明」。以前这一句只解释了做不到，
        客户这一轮什么都配不上；「只答不存」那条口径不动，补的是后半句。
        一次模型都不打 —— 这一步在抽取之前就分岔了。
        """
        chat = self.script_chat(_intent_json())
        data = self.data(await self.client.post("/api/ai/intent", json={
            "message": "数一下有多少辆车", "session_id": "cnt-ask"}))
        self.assertEqual(data["status"], "clarify")
        self.assertIn("有车辆出现就提醒我", data["reply"])
        # 同 1dd6dcb3：问句这一路现在要一次调用换"从客户话里取的候选"，判与存仍由尺子定
        self.assertEqual(chat.n, 2, "问句那一条现在要花一次调用拿候选")

    async def test_a_panel_number_that_is_not_wired_up_is_said_in_the_note(self) -> None:
        """「第2个画面」这半句还没接上：规则照落，但要当场说出来，不能静默丢掉。

        钉两件事：那半句被**说出来了**（``data.note``），以及**剩下的部分照常落** ——
        不能因为接不上就把整句判成不支持，也不能默默按整张图配了还回一句「已设置」。
        格序本身等宏视定（对客稿 §13.2 第 2 条），这一条只保证不骗人。
        """
        chat = self.script_chat(_intent_json(focus_events=["人员出现"]))
        data = self.data(await self.client.post("/api/ai/intent", json={
            "message": "第2个画面有人就提醒", "session_id": "panel-1"}))
        self.assertEqual((data.get("config") or {}).get("focus_events"), ["人员出现"])
        self.assertIn("第2个画面", data["note"])
        self.assertIn("这次没接上", data["note"])
        self.assertEqual(chat.n, 2)

        # 反向：没提画面序号的句子不该冒出这一格（老形状逐字节不变）
        self.script_chat(_intent_json(focus_events=["人员出现"]))
        plain = self.data(await self.client.post("/api/ai/intent", json={
            "message": "晚上10点以后有人出现提醒我", "session_id": "panel-2"}))
        self.assertNotIn("还没接上", str(plain.get("note") or ""), plain.get("note"))

    async def test_a_reset_sentence_needs_no_model_at_all(self) -> None:
        """「重新配置」这种话不该送去抽取 —— 以前它回的是「'重新配置'不是具体画面事件」那句不支持。

        客户 12-04 的截图就是这一条：想清场，我们却跟他辩这是不是个事件，还得等十几秒。
        中文线索命中就走零调用快路径，一次模型都不打。
        """
        chat = self.script_chat(_intent_json())
        data = self.data(await self.client.post("/api/ai/intent", json={
            "message": "重新配置", "session_id": "reset-fast", "wait_secs": 110}))
        self.assertEqual(chat.n, 0, "清场这句话花了模型调用")
        self.assertIn("已重新开始", data["reply"])
        self.assertEqual((data.get("config") or {}).get("focus_events") or [], [],
                         "回包还带着刚才那半截草稿")
        self.assertEqual(data["clarify"]["options"], [], "这一屏没有可点候选，只给一个新会话")

    async def test_a_reset_sentence_cancels_the_turn_it_ends(self) -> None:
        """清场必须把旧那条挂起当场取消：不取消它会占着会话三天，下一句还可能续跑旧草稿。"""
        self.script_chat(_intent_json(time_range=None))
        first = self.data(await self.client.post("/api/ai/intent", json={
            "message": "有人出现就提醒我", "session_id": "reset-cancel", "wait_secs": 110}))
        self.assertEqual(first["status"], "clarify")
        self.script_chat(_intent_json())
        second = self.data(await self.client.post("/api/ai/intent", json={
            "message": "算了不弄了", "session_id": "reset-cancel", "wait_secs": 110}))
        self.assertNotEqual(second["session_id"], first["session_id"], "会话号没换，下一句还会续跑旧草稿")
        row = await task_repo.get(first["task_id"])
        self.assertEqual(row.status, task_db.CANCELED, "旧挂起没取消，它还占着这个会话")

    async def test_a_new_rule_sentence_is_not_mistaken_for_a_reset(self) -> None:
        """「重新配置一下，晚上有人出现就提醒我」是在说新规则，不能被当成清场吞掉。"""
        chat = self.script_chat(_intent_json(focus_events=["人员出现"],
                                             time_range={"start": "18:00", "end": "22:00"}))
        data = self.data(await self.client.post("/api/ai/intent", json={
            "message": "重新配置一下，晚上有人出现就提醒我",
            "session_id": "reset-not", "wait_secs": 110}))
        self.assertEqual(chat.n, 2, "这句带了新规则，该照常抽取而不是清场")
        self.assertNotIn("已重新开始", str(data.get("reply")))
        self.assertIn("人员出现", json.dumps(data["config"], ensure_ascii=False))

    async def test_a_foreign_reset_follows_the_model_signal(self) -> None:
        """外语那句「let's start over」中文尺子量不出来，由模型那一格认，同样走清场那一屏。"""
        self.script_chat(_intent_json(intent_kind="reset"))
        data = self.data(await self.client.post("/api/ai/intent", json={
            "message": "let's start over", "session_id": "reset-en", "lang": "en",
            "wait_secs": 110}))
        self.assertIn("已重新开始", data["reply"], "主格恒中文底稿")
        self.assertIn("starting over", (data.get("reply_display") or "").lower(),
                      f"这一屏读的那一版：{data.get('reply_display')}")
        self.assertEqual((data.get("config") or {}).get("focus_events") or [], [],
                         "清场那一屏不该还带着草稿")

    async def test_a_negated_window_is_inverted_before_the_model_gets_to_keep_it(self) -> None:
        """「8-10不要提醒」：模型填的 08:00~10:00 必须被程序换成补集，note 跟着出去。

        这条测线盯的是上一轮的实测结果：宏视那句「8-10不要提醒」，模型给的 time_range 正是
        ``08:00~10:00`` —— 契约里这一格是**提醒窗**，于是用户要静音的两小时变成了只在那两小时
        打搅他，而且屏幕上看不出任何异样（复述照念 08:00~10:00）。补集由程序算，出处只有一处。
        """
        chat = self.script_chat(_intent_json(time_range={"start": "08:00", "end": "10:00"}))
        data = self.data(await self.client.post("/api/ai/intent", json={
            "message": "有人进店提醒我，8-10不要提醒", "session_id": "sess-neg-win"}))
        self.assertEqual(tr_of(data["config"]),
                         {"start": "10:00", "end": "08:00", "cross_day": True},
                         "被排除的时段没换成补集")
        self.assertIn("8-10", data["note"])
        self.assertIn("取反", data["note"])
        self.assertEqual(chat.n, 2, "补集是程序查表算的，不该为它多打一次模型")

        # 判不准的那一类不许猜：两个被排除的时段 → 走追问，且模型那份反的窗要从草稿里摘掉
        # （挂着 08:00~10:00 去问，用户点确认就等于把静音段存成了提醒段）
        self.script_chat(_intent_json(time_range={"start": "08:00", "end": "10:00"}))
        got = self.data(await self.client.post("/api/ai/intent", json={
            "message": "8点到10点不要提醒，14点到16点也不要提醒", "session_id": "sess-neg-two"}))
        self.assertEqual(got["status"], "clarify", got["status"])
        self.assertIsNone((got.get("config") or {}).get("time_range"),
                          "多段否定里留着模型挑的那一段，等于替用户决定了另一段")

    async def test_a_foreign_exclusion_is_still_inverted(self) -> None:
        """外语那句「no alerts between 9 and 18」中文尺子一个字都量不出来 —— 模型那一格接上。

        上一轮盘多语时列的第一条：六道中文关键词兜底在外语会话里静默失效，其中最贵的就是
        这一条（客户要夜间、存成只推白天，而屏上看着完全合理）。取反的算术仍在代码这边。
        """
        chat = self.script_chat(_intent_json(time_range={"start": "09:00", "end": "18:00"},
                                             time_scope="exclude"))
        data = self.data(await self.client.post("/api/ai/intent", json={
            "message": "no alerts between 9 and 18, notify me otherwise",
            "session_id": "sess-neg-en", "lang": "en"}))
        self.assertEqual(tr_of(data["config"]),
                         {"start": "18:00", "end": "09:00", "cross_day": True},
                         f"模型说了方向、程序没算补集：{tr_of(data['config'])}")
        self.assertIn("09:00~18:00", data.get("note") or "", "中文底稿要念用户说的那一段")
        self.assertIn("取反", data.get("note") or "")
        self.assertIn("complement", data.get("note_display") or "",
                      "这一屏读的那一版也在")
        self.assertEqual(chat.n, 2, "补集是查表算的，不该为它多打一次模型")

    async def test_a_foreign_question_is_answered_not_saved(self) -> None:
        """「can you see behind the shelf?」是在问能力：只答不存，别把客户的问话存成规则。"""
        self.script_chat(_intent_json(intent_kind="ask", focus_events=[], mute_events=[]))
        data = self.data(await self.client.post("/api/ai/intent", json={
            "message": "can you see behind the shelf?", "session_id": "sess-ask-en",
            "lang": "en"}))
        self.assertEqual(data["status"], "clarify", data["status"])
        self.assertIn("can", (data.get("reply_display") or "").lower(), str(data))
        self.assertEqual((data.get("config") or {}).get("focus_events") or [], [],
                         "这句被当成规则存下来了")
        self.assertEqual(data["clarify"]["options"], [core.NO_QUESTION],
                         "那一屏只给一个「不设了」的出口")

    async def test_a_foreign_rule_carries_the_inference_and_panel_notes(self) -> None:
        """外语规则也能挂上「这一类是推断的」与「第几格还没接上」那两句（12-03）。"""
        self.script_chat(_intent_json(focus_events=["a person smoking"],
                                      inferred_events=["a person smoking"],
                                      frame_said="the 2nd camera"))
        data = self.data(await self.client.post("/api/ai/intent", json={
            "message": "notify me when a person is smoking on the 2nd camera",
            "session_id": "sess-note-en", "lang": "en"}))
        note = data.get("note") or ""
        # 底稿里出现客户自己写的那个英文词是对的：那是他存的规则名，硬翻成「吸烟」等于
        # 我方替客户改了配置；换的只是句子本身
        self.assertIn("一张画面可能看错", note, f"底稿该是那句中文提示：{note}")
        self.assertIn("a person smoking", note, f"推断类那句没挂上：{note}")
        self.assertIn("the 2nd camera", note, f"格序那句没念回客户自己的说法：{note}")
        self.assertIn("inferred", (data.get("note_display") or "").lower(),
                      "这一屏读的那一版也在")
        self.assertEqual(data["config"]["focus_events"], ["a person smoking"],
                         "标签一格都没因为多了提示而变")

    async def test_a_weekday_rule_now_lands_instead_of_being_called_out(self) -> None:
        """「工作日」这一句现在**落得下来**，那句「这一层还没接上」就不该再挡路。

        12-06 之前这条钉的是兜底（说破 + 念出实际窗口）；补上 ``days`` 这一格之后，
        兜底只在模型漏给且程序尺子也量不到时才发。两头都要钉：落点要对，那句不再出现。
        """
        self.script_chat(_intent_json(focus_events=["人员出现"], mute_events=[],
                                      time_range=None))
        data = self.data(await self.client.post("/api/ai/intent", json={
            "message": "只在工作日早上有人通知我", "session_id": "sess-cycle-1"}))
        cfg = data.get("config") or {}
        self.assertEqual(cfg.get("days"), ["周一", "周二", "周三", "周四", "周五"], cfg)
        self.assertNotIn("还没接上", str(data.get("note") or ""),
                         "落得下来的东西还在说没接上")

    async def test_a_rule_without_a_weekday_word_stays_quiet(self) -> None:
        """没提"哪几天"就别挂这句 —— 天天挂一句废话，客户很快就不看 note 了。"""
        self.script_chat(_intent_json(focus_events=["人员出现"], mute_events=[]))
        data = self.data(await self.client.post("/api/ai/intent", json={
            "message": "有人进店提醒我", "session_id": "sess-cycle-2"}))
        self.assertNotIn("哪几天", data.get("note") or "",
                         "这句没指工作日/周末，那条说明不该出现")

    def test_cycle_phrase_reads_the_table_rather_than_a_second_copy(self) -> None:
        """词表是唯一出处：尺子先量原话，量不到再吃模型那一格（外文的说法靠这一条）。"""
        self.assertEqual(core.cycle_phrase({}, "只在工作日早上有人通知我"), "工作日")
        self.assertEqual(core.cycle_phrase({}, "周末有人靠近店铺告诉我"), "周末")
        self.assertEqual(core.cycle_phrase({"time_alias": "工作日"}, "notify me on weekdays"),
                         "工作日")
        self.assertEqual(core.cycle_phrase({}, "有人进店提醒我"), "")
        self.assertEqual(core.cycle_phrase({"time_alias": "上班时间"}, "上班时间内有人通知我"),
                         "", "「上班时间」是钟点代称，不是「哪几天」那一层")

    async def test_the_table_beats_a_window_the_model_guessed(self) -> None:
        """模型自己编了窗口时也按宏视那张表填，并且 note 照样发出去。

        上线当天本机撞的就是这一条：同一句「打烊后有人进店提醒我」，模型一会儿回 null
        （走查表），一会儿回 08:00~12:00（直接进确认屏、note 消失）。「我方替用户填的默认值」
        和「模型猜的值」在用户屏幕上必须长得一样但出处不一样 —— 出处只有表那一份。
        """
        chat = self.script_chat(_intent_json(time_range={"start": "08:00", "end": "12:00"}))
        data = self.data(await self.client.post("/api/ai/intent", json={
            "message": "打烊后有人进店提醒我", "session_id": "sess-alias-guess"}))
        self.assertEqual(tr_of(data["config"]),
                         {"start": "22:00", "end": "08:00", "cross_day": True},
                         "代称的默认值来自表，不来自模型的猜测")
        self.assertIn("打烊后", data["note"])
        self.assertIn("直接说改成几点到几点", data["note"])
        self.assertEqual(chat.n, 2)

        # 反向：用户说了钟点，表一律让路（这一句里的 8 点是用户给的）
        self.script_chat(_intent_json(time_range={"start": "20:00", "end": "08:00"}))
        got = self.data(await self.client.post("/api/ai/intent", json={
            "message": "打烊后到早上8点之间有人进店就提醒我", "session_id": "sess-alias-clock"}))
        self.assertEqual(tr_of(got["config"]),
                         {"start": "20:00", "end": "08:00", "cross_day": True})
        self.assertNotIn("note", got, "有钟点时不查表，也就不该有「按默认值填」这句话")

    async def test_a_question_is_answered_and_nothing_is_saved(self) -> None:
        """「货架下面有人能看到吗」是问能力：答一句 + 给「先不设」，不存配置、不打模型。

        宏视 11-23 点的原话：这种句子模型照搬用户原话回「已设置：货架下面有人能看到时提醒您」
        —— 那是把问句当规则存了。现在按句子本身判，一次调用都不花。
        """
        chat = self.script_chat(_intent_json())
        data = self.data(await self.client.post("/api/ai/intent", json={
            "message": "货架下面有人能看到吗", "session_id": "sess-ask"}))
        self.assertEqual(data["status"], "clarify", data)
        self.assertIn("这次没给您设提醒", data["clarify"]["question"])
        self.assertEqual(data["clarify"]["options"], ["先不设，我就问问"])
        # 12-10 起这一路要**一次**调用：引导那一排的候选得模型从客户话里取
        # （「货架下面」→「货架下面有人出现」）。判"是不是问句"仍靠尺子，存不存也仍由它定，
        # 但屏上不再只回一段通用话 —— 代价与口径见 commit 1dd6dcb3。
        self.assertEqual(chat.n, 2, "候选是模型给的，这一路现在要一次调用")

        # 接着说一句真需求：那句话是新需求，不是上一问的回答，正常走完抽取
        self.script_chat(_intent_json())
        again = self.data(await self.client.post("/api/ai/intent", json={
            "message": "有人进货架那排就提醒我", "session_id": "sess-ask"}))
        self.assertEqual(again["status"], "pending_confirm", again)
        self.assertEqual(again["config"]["focus_events"], ["人员进入"])

        # 点「先不设」= 取消这一轮，什么都不存
        last = self.body_of(await self.client.post("/api/ai/intent", json={
            "message": "先不设，我就问问", "session_id": "sess-ask"}))
        self.assertEqual(last["code"], ec.CANCELED, last)
        self.assertEqual(last["data"]["status"], "unsupported")

    async def test_out_of_boundary_returns_reason(self) -> None:
        """B 类：超出能力边界不生成配置，原文带出模型的修改建议。"""
        self.script_chat(_intent_json(
            supported=False, understood=True,
            unsupported_reason="当前暂不支持「徘徊」等连续行为识别，"
                               "可改为有人进入商铺/门店时提醒。"))
        body = self.body_of(await self.client.post(
            "/api/ai/intent", json={"message": "有人在店门口徘徊超过5分钟提醒我"}))
        data = body["data"]
        self.assertEqual(data["status"], "unsupported")
        self.assertIn("暂不支持", data["reply"])
        # 回包那份是**出口形状**：没圈几何时 regions 这一格整个不给（「没有就不给」，
        # 与 dropped_events 当年被撤同一口径），所以拿 draft_default() 直接比会多出一格空列表
        self.assertEqual(data["config"], core.outward_config(core.draft_default()))
        self.assertNotIn("regions", data["config"])
        self.assertIsNone(data["confirm_text"])
        # 需求本身超出能力边界不在 §5.4.4.5 那七类里，但它是一条真实的返回：有自己的码。
        # 只给一次，在顶层 —— 原来 ``data.code`` 和顶层并存时，客户端得先猜信哪一格。
        self.assertEqual(body["code"], ec.NOT_SUPPORTED)
        self.assertNotIn("code", data)

    async def test_no_event_recognised_asks_with_candidates(self) -> None:
        """听得懂但一个事件都没落到：先按清单追问，不再一上来就判「不支持」。

        改造前这一句直接 unsupported + 「请重新描述」，用户照着改还是可能空 ——
        文档 3.3.2.2 C 类要的是追问或推荐修改。候选全是从清单/推荐表现出的原词。
        """
        self.script_chat(_intent_json(focus_events=[], mute_events=[]))
        data = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "帮我看着点店里"}))
        self.assertEqual(data["status"], "clarify")
        # 12-10 话术那一族（宏视两页的句式）：先说这句落到哪儿了、再说要什么、最后给一条
        # 当下做得动的动作。钉的是这三件事，不是那串字。
        self.assertIn("还没听出", data["clarify"]["question"])
        self.assertIn("事件", data["clarify"]["question"])
        self.assertIn("说一下要盯什么", data["clarify"]["question"])
        self.assertIn("人员进入", data["clarify"]["question"])   # 清单当场填进问话
        self.assertEqual(data["clarify"]["options"][:2],
                         [core._recommend_option("商铺/门店"), "人员进入"])
        self.assertEqual(set(data["clarify"]["options"][1:]), set(core.supported_events()))

    async def test_clarify_choice_saves_without_a_model_call(self) -> None:
        """点选候选：程序照同名落草稿，这一次模型一个字都不用打。"""
        self.script_chat(_intent_json(focus_events=[], mute_events=[]))
        first = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "帮我看着点店里",
                                    "session_id": "sess-pick"}))
        self.assertEqual(first["status"], "clarify")
        calls = self.script_chat(_intent_json())          # 真被调用就会记账，用来验没调用
        second = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "宠物出现", "session_id": "sess-pick"}))
        self.assertEqual(calls.n, 0)
        self.assertEqual(second["config"]["focus_events"], ["宠物出现"])
        self.assertEqual(second["status"], "pending_confirm")

    async def test_clarify_choice_of_recommendation_fills_both_lists(self) -> None:
        """选「按某场景的推荐配」：关注/勿扰一次配齐，这才是 C 类说的推荐修改出口。"""
        self.script_chat(_intent_json(focus_events=[], mute_events=[]))
        first = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "帮我看着点店里",
                                    "session_id": "sess-rec"}))
        option = first["clarify"]["options"][0]
        self.assertTrue(option.startswith("按「商铺/门店」的推荐配"), option)
        second = self.data(await self.client.post(
            "/api/ai/intent", json={"message": option, "session_id": "sess-rec"}))
        rec = core.RECOMMEND_TABLE["商铺/门店"]
        self.assertEqual(second["config"]["focus_events"], rec["focus_events"])
        self.assertEqual(second["config"]["mute_events"], rec["mute_events"])
        self.assertEqual(second["config"]["scene"], "商铺/门店")

    async def test_no_event_after_clarify_is_unsupported(self) -> None:
        """追问都答了还是落不到事件上：这才回那句「未识别到」，不返回空配置。"""
        self.script_chat(_intent_json(focus_events=[], mute_events=[]))
        await self.client.post("/api/ai/intent", json={
            "message": "帮我看着点店里", "session_id": "sess-still"})
        self.script_chat(_intent_json(focus_events=[], mute_events=[]))
        data = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "就是看着点", "session_id": "sess-still"}))
        self.assertEqual(data["status"], "unsupported")
        # 「未识别到」那三个字太短，客户读完不知道该干什么（12-09 客户第 1 条）。
        # 钉的是两件事：说清这句**为什么**落不到一条能盯的事上，并且给得出下一步怎么说。
        # 12-12 把第一件从结果话换成原因话（「还没落到一个可监控的事件上」客户读不出自己哪儿缺了）
        self.assertIn("没说要盯什么", data["reply"], data["reply"])
        self.assertIn("说一下要盯什么", data["reply"], "拒绝那句要给一条说得出口的下一步")

    async def test_bad_json_retries_three_times_then_parse_failed(self) -> None:
        """输出三次不合 Schema：码进 ``code``、``reply`` 只剩可读原因，且真跑满三遍。"""
        chat = self.script_chat("乱七八糟", "还是乱七八糟", "仍然乱七八糟", "再多一句")
        body = self.body_of(await self.client.post(
            "/api/ai/intent", json={"message": "晚上有人进店提醒我"}))
        self.assertEqual(chat.n, 4)
        self.assertEqual(body["data"]["status"], "unsupported")
        self.assertEqual(body["code"], ec.AI_PARSE_FAILED)
        self.assertNotIn(ec.AI_PARSE_FAILED, body["data"]["reply"])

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
        """空输入不进模型、也不进流程 —— 这一条 11-24 改过口径，旧期望本身是个洞。

        以前这条钉的是「200 + status=unsupported + reply 里出现 text」：那是流程内部的入参
        校验在说话，`text` 是 ctx 里的字段名，对外契约没有这一格，宏视照着去 body 找一个
        用不了的字段；而同一种错在接口二回的是 400。现在两边一致：门口 400、句子点得出
        `message`、不出现内部名、一次模型都不打。
        """
        chat = self.script_chat(_intent_json())
        for blank in ("   ", "　 ", ""):
            resp = await self.client.post("/api/ai/intent", json={"message": blank})
            self.assertEqual(resp.status_code, 400, f"{blank!r} 竟然 {resp.status_code}")
            body = resp.json()
            self.assertEqual(body["code"], ec.FIELD_MISSING, blank)
            self.assertIn("message", body["error"], blank)
            self.assertIn("不能为空", body["error"], blank)
            self.assertNotIn("text", body["error"], f"{blank!r} 又把内部字段名吐给客户了")
        self.assertEqual(chat.n, 0)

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
        self.assertTrue(data["task_id"])

    async def test_outward_body_is_exactly_the_declared_contract(self) -> None:
        """三个出口同一份声明：直调回执、按 event_id 查询、回调体，键集逐字相同。

        改造前直调这里手抄 ``match_rules`` 还多塞一个 ``trace``（步骤轨迹）——
        轨迹是排障用的，宏视按契约字段取值，多这一格既没人读又把内部步骤名泄出去。
        键集从 ``FLOW_META["output"]`` 现读，不写死一份清单：以后加一格业务字段，
        这条用例跟着走，而不是变成「又漏了一处」的假绿。

        ``usage`` 是白名单外唯一多出来的一格（11-18 加，宏视按条对账）：它和
        ``elapsed_ms`` 同一层，是计量读数而不是业务判定，所以不进 ``fields``。
        """
        from flows import FLOW_REGISTRY
        declared = set(FLOW_REGISTRY["alarm_recognize"]["output"]["fields"])
        self.script_vl(_perception_json())
        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/contract.jpg", "event_id": "ev-contract",
            "captured_at": "2026-11-05T23:00:00+08:00",
            "config": {"focus_events": ["人员进入"]}}))
        # display 是「带 lang 才有」的一格（11-19 加的显示名层），这一条请求没带 lang，
        # 所以期望集合要把它剔掉 —— 而不是让代码在中文场景下也吐一个空 dict。
        # 带 lang 时它长什么样，钉在 alarm_lang_test.RecognizeDisplayApiTest。
        # 区域那三格同理是「带了 config.regions 才出现」（11-25 加），这一条没带区域。
        # watch_targets 同理是「带了 config.watch_objects 才出现」（11-27 加），这一条没点名。
        # 通用规矩就一条：**条件出现的格子必须在这里显式减掉**，不能靠代码补空值来凑齐键集 ——
        # 凑齐的那一格会让下游以为「有这格、值是空」，而事实是「这次没配」。
        conditional = {"display", "events_in_region", "events_outside_region",
                       "region_check", "watch_targets", "standard_events", "custom_events",
                       "measured_size", "business_reason_display",
                       # 生效日那两格同理「配了 days 才出现」（12-06 加），这一条没配生效日
                       "days_in_range", "days_configured"}
        base = declared - conditional
        self.assertEqual(set(data), base | {"task_id", "elapsed_ms", "usage",
                                           "queue_pending", "queue_running", "throttle"})
        self.assertNotIn("display", data, "不带 lang 时这格不该出现（老调用方形状零变化）")
        self.assertNotIn("business_reason_display", data,
                         "中文底稿同一条规矩：这屏本来就是中文时不给第二格（12-03 方案甲）")
        self.assertEqual(data["captured_at"], "2026-11-05T23:00:00+08:00")

        got = self.data(await self.client.get("/api/ai/recognize/ev-contract"))
        self.assertEqual(set(got["result"]), base)
        self.assertNotIn("display", got["result"], "查询口同一口径：不带 lang 就不给这格")

        row = await task_repo.get(data["task_id"])
        payload = callback.build_payload(row, result=await outward.public_result(row))
        self.assertEqual(set(payload["result"]), base)
        self.assertNotIn("display", payload["result"], "回调体同一口径：不带 lang 就不给这格")
        # 档位跟着结果发出去（11-18）：三档单价差一个数量级，只给 token 数换不出钱。
        # 发的是实际跑的型号名，不是请求里那个档位词——换备用档、我们升级型号都看得见。
        self.assertEqual(data["model"], llm_client.default_vl_model())
        self.assertEqual(got["result"]["model"], data["model"])
        self.assertEqual(payload["result"]["model"], data["model"])
        # 三个出口同一本账（都读任务行那四列），不许一个有一个没有
        self.assertEqual(set(data["usage"]), {"tokens_prompt", "tokens_completion",
                                              "tokens_cached", "llm_calls"})
        self.assertEqual(got["usage"], data["usage"])
        self.assertEqual(payload["usage"], data["usage"])
        full = await task_repo.step_full(data["task_id"], "match_rules")
        self.assertEqual(full["data"]["model"], llm_client.default_vl_model())

    async def test_the_chinese_twin_is_in_all_three_exits(self) -> None:
        """带 lang 时，中文底稿在**三个出口**都要在且同值：直调回执、按 event_id 查询、回调体。

        这条是为「只增不改」那个形状本身钉的：底稿落在 ``match_rules`` 的步骤正文里，
        三出口共用同一份正文，所以它要么三处都有、要么三处都没有 —— 出现「直调有、回调没」
        就是回调那条径自己又抄了一遍字段清单（11-19 的 ``display`` 漏过一模一样的错）。
        """
        self.script_vl(_perception_json(detected_events=["人员进入"]))
        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/twin.jpg", "event_id": "ev-twin-3", "lang": "en",
            "config": {"focus_events": ["人员进入"]}}))
        twin = data["business_reason_display"]
        self.assertIn("人员进入", twin, f"底稿念的是规范值：{twin}")

        got = self.data(await self.client.get("/api/ai/recognize/ev-twin-3"))
        self.assertEqual(got["result"]["business_reason_display"], twin, "查询口同值")

        row = await task_repo.get(data["task_id"])
        payload = callback.build_payload(row, result=await outward.public_result(row))
        self.assertEqual(payload["result"]["business_reason_display"], twin, "回调体同值")
        self.assertEqual(set(payload["result"]), set(got["result"]),
                         "带 lang 时三出口的键集仍然一格不差（底稿不该只在一个出口出现）")

    async def test_image_size_is_measured_and_never_breaks_recognition(self) -> None:
        """尺寸这两格现在是**我方量到的**：三个出口同一份值，量不到就是 null 且识别照跑。

        11-30 起这两个键不再是入参（图是我方下载的，尺寸本来就在我们手里）。所以这里钉的
        从「原样回显对方给的数」变成「回的是我们量到的数」，另外三件事不能变：三个出口
        同一份、量不到时键恒在值为 null、这一格坏了不许拖累判定。
        """
        import io

        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (1920, 1080), (10, 20, 30)).save(buf, format="PNG")
        real = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()

        async def fetch(_url: str) -> str:
            return real

        with mock.patch("common.alarm_core.inline_image", new=fetch):
            self.script_vl(_perception_json(detected_events=["人员进入"]))
            data = self.data(await self.client.post("/api/ai/recognize", json={
                "image_url": "http://img/size.jpg", "event_id": "ev-size",
                "config": {"focus_events": ["人员进入"]}}))
        self.assertEqual((data["image_width"], data["image_height"]), (1920, 1080))

        got = self.data(await self.client.get("/api/ai/recognize/ev-size"))
        self.assertEqual((got["result"]["image_width"],
                          got["result"]["image_height"]), (1920, 1080))

        row = await task_repo.get(data["task_id"])
        payload = callback.build_payload(row, result=await outward.public_result(row))
        self.assertEqual((payload["result"]["image_width"],
                          payload["result"]["image_height"]), (1920, 1080))

        # 量不到（假地址、取图桩回原串）：键恒在、值为 null，业务字段一格不少
        plain = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/size-none.jpg", "event_id": "ev-size-none",
            "config": {"focus_events": ["人员进入"]}}))
        self.assertIn("image_height", plain)
        self.assertIsNone(plain["image_width"])
        self.assertIsNone(plain["image_height"])
        self.assertTrue(plain["suggest_alarm"])
        self.assertEqual(plain["focus_hit"], ["人员进入"])

        # 入参撤掉了：再传这两个数（哪怕是垃圾值）也不进契约、不影响任何东西
        junk = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/size-bad.jpg", "event_id": "ev-size-bad",
            "image_width": 0, "image_height": -400,
            "config": {"focus_events": ["人员进入"]}}))
        self.assertIsNone(junk["image_width"])
        self.assertTrue(junk["suggest_alarm"])
        self.assertEqual(junk["focus_hit"], ["人员进入"])
    async def test_node_tier_from_orchestrator_reaches_the_vl_call(self) -> None:
        """编排台上给 ``perceive_image`` 换档，识别那一次调用真发这个模型名。

        这条用例是收口项③（缺口 A3：视觉模型只能改 ``.env`` 再重启）的契约：清单、
        档位解析、调用点接线三段任意一段没接上，这里读到的就还是默认档。同时钉住
        ``match_rules`` 记账的那一格 ``model`` —— 业务对账时它必须是实际跑的那一档，
        不是「设置中心此刻写着什么」。
        """
        put = await self.client.put("/api/flow/config/prompt", json={
            "type": "alarm_recognize", "node": "perceive_image", "part": "model",
            "content": "qwen3.6-plus", "updated_by": "alarm_api_test"})
        self.assertTrue(put.json().get("ok"), put.text)
        try:
            vl = self.script_vl(_perception_json())
            data = self.data(await self.client.post("/api/ai/recognize", json={
                "image_url": "http://img/2.jpg", "event_id": "ev-tier"}))
            self.assertEqual(vl.calls[0][1]["model"], "qwen3.6-plus")
            # 页面上没表态思考 → 跟着设置中心「值守视觉调用开思考」（默认关）。这一档
            # 必须是明确的 False 而不是 None：三档默认开思考，不发这个键等于换了一次档。
            self.assertIs(vl.calls[0][1]["enable_thinking"], False)
            full = await task_repo.step_full(data["task_id"], "match_rules")
            self.assertEqual(full["data"]["model"], "qwen3.6-plus")
        finally:
            await self.client.delete("/api/flow/config/prompt", params={
                "type": "alarm_recognize", "node": "perceive_image",
                "part": "model"})
        vl2 = self.script_vl(_perception_json())
        self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/3.jpg", "event_id": "ev-tier-back"}))
        self.assertEqual(vl2.calls[0][1]["model"], llm_client.default_vl_model())

    async def test_model_tier_in_the_request_picks_the_model(self) -> None:
        """宏视在报文里点档 → 那一次调用发的就是对照表里的名字。

        三处必须同时接上才算数：接口收下 ``model_tier``、``receive_alarm`` 把它带进任务
        input、档位解析把它排在钉死档之上。少任何一处，回执照样成功、跑的却是默认档 ——
        客户以为按高档付了钱，这是最难发现的一种「设了没效果」。
        """
        for tier, want in (("high", "qwen4-max"), ("mid", "qwen3.7-plus"),
                           ("low", "qwen3.8-flash")):
            with self.subTest(tier=tier):
                vl = self.script_vl(_perception_json())
                data = self.data(await self.client.post("/api/ai/recognize", json={
                    "image_url": f"http://img/{tier}.jpg", "event_id": f"ev-t-{tier}",
                    "model_tier": tier}))
                self.assertEqual(vl.calls[0][1]["model"], want)
                full = await task_repo.step_full(data["task_id"], "match_rules")
                self.assertEqual(full["data"]["model"], want)

    async def test_high_tier_closes_thinking_without_any_registration(self) -> None:
        """点高档时「关思考」发不发得出去 —— 这一条不能靠「部署时记得登记」。

        ``accepts_thinking_switch`` 是一道按模型名的闸门：不认这个参数的模型收到它会拖长
        调用（qwen-max 实测 210 秒还不回合法 JSON），所以 ``False`` 也一样发不出去。族判
        以前只认 ``qwen3`` 开头，``qwen4-max`` 过不去 —— 新库一行都没登记时客户点的高档实际
        跑成默认开思考（实测同一任务贵 3.5 倍），而从回执上看不出来。11-16 把族判放宽到
        ``qwen[3-9]``，所以这一条既钉「三档都不依赖登记」，也钉清单仍是最高优先级：
        登记成「不认这个参数」时这个键照样消失。
        """
        await md.load(force=True)      # 清单缓存是进程级的：先让它对齐本用例那份空表
        for tier, want in (("high", "qwen4-max"), ("mid", "qwen3.7-plus"),
                           ("low", "qwen3.8-flash")):
            with self.subTest(tier=tier):
                self.assertIsNone(md.thinking_of(want))
                vl = self.script_vl(_perception_json())
                self.data(await self.client.post("/api/ai/recognize", json={
                    "image_url": f"http://img/{want}.jpg", "event_id": f"ev-reg-{want}",
                    "model_tier": tier}))
                self.assertEqual(vl.calls[0][1]["model"], want)
                self.assertIs(vl.calls[0][1]["enable_thinking"], False)

        await md.create("qwen4-max", purpose=md.PURPOSE_TEXT,
                        thinking=md.THINKING_OFF, created_by="alarm_api_test")
        try:
            declared_off = self.script_vl(_perception_json())
            self.data(await self.client.post("/api/ai/recognize", json={
                "image_url": "http://img/off.jpg", "event_id": "ev-reg-off",
                "model_tier": "high"}))
            self.assertIsNone(declared_off.calls[0][1]["enable_thinking"])
        finally:
            # 登记行删掉、缓存跟着重读：进程缓存是全局的，留着这一行会替后面的用例
            # 把 qwen4-max 判成「不认这个参数」，那就是拿上一条用例的结论验它自己。
            await md.remove("qwen4-max")

    async def test_model_tier_is_forgiving_on_form_and_strict_on_word(self) -> None:
        """大小写和空格顺着客户，认不出的词当场拒 —— 后者不能静默按默认档跑完。

        没带这一格仍然走今天那条链（视觉理解模型那格），这是「不点档就不变」的口径。
        """
        upper = self.script_vl(_perception_json())
        self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/upper.jpg", "event_id": "ev-t-upper",
            "model_tier": "  HIGH "}))
        self.assertEqual(upper.calls[0][1]["model"], "qwen4-max")

        blank = self.script_vl(_perception_json())
        self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/blank.jpg", "event_id": "ev-t-blank",
            "model_tier": ""}))
        self.assertEqual(blank.calls[0][1]["model"], llm_client.default_vl_model())

        bad = await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/bad.jpg", "event_id": "ev-t-bad",
            "model_tier": "ultra"})
        self.assertEqual(bad.status_code, 400, bad.text)
        body = bad.json()
        self.assertFalse(body["ok"])
        self.assertEqual(body["code"], ec.FIELD_MISSING)
        self.assertIn("model_tier", body["error"])
        # 被拒的这一次压根没登记任务：拿着 event_id 去查必须是「未找到」，
        # 否则宏视会以为这条已经排队了。
        missing = (await self.client.get("/api/ai/recognize/ev-t-bad")).json()
        self.assertFalse(missing["ok"], missing)

    async def test_node_override_still_beats_the_requested_tier(self) -> None:
        """编排台点名过这一格时，客户带的档位让位 —— 排障与验收要压得住。

        这一条把优先级写死：如果反过来，运维在页面上钉一个模型做对照实验会被线上报文
        随时打断，那种时候只能去改客户的推送，成本高到等于没有这个开关。
        """
        put = await self.client.put("/api/flow/config/prompt", json={
            "type": "alarm_recognize", "node": "perceive_image", "part": "model",
            "content": "qwen3.6-plus", "updated_by": "alarm_api_test"})
        self.assertTrue(put.json().get("ok"), put.text)
        try:
            vl = self.script_vl(_perception_json())
            self.data(await self.client.post("/api/ai/recognize", json={
                "image_url": "http://img/pin.jpg", "event_id": "ev-t-pinned",
                "model_tier": "high"}))
            self.assertEqual(vl.calls[0][1]["model"], "qwen3.6-plus")
        finally:
            await self.client.delete("/api/flow/config/prompt", params={
                "type": "alarm_recognize", "node": "perceive_image", "part": "model"})

    async def test_focus_and_mute_both_hit_are_returned_without_a_verdict(self) -> None:
        """关注与勿扰同时命中：两类都带回去，分析层不替宏视排优先级。

        docx §5.4.1「宏视报警服务器获取 AI 分析结果后，结合用户自定义报警配置及现有
        业务规则进行最终匹配判断」，§5.2.4.2 也把「与/或/并」的最终判断划给宏视。
        人+宠物同框时建议提醒 —— 纪要业务规则段那句「只要检测到人就推送」是这个意思。
        """
        self.script_vl(_perception_json(detected_events=["宠物出现", "人员进入"]))
        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/2.jpg", "event_id": "ev-mute",
            "config": {"focus_events": ["人员进入"], "mute_events": ["宠物出现"]}}))
        self.assertTrue(data["suggest_alarm"])
        self.assertEqual(data["focus_hit"], ["人员进入"])
        self.assertEqual(data["mute_hit"], ["宠物出现"])
        self.assertIn("命中重点关注事件", data["business_reason"])
        self.assertIn("命中勿扰事件", data["business_reason"])
        self.assertIn("系统规则判定", data["business_reason"])

    async def test_low_confidence_hit_is_marked_uncertain(self) -> None:
        """命中了但整帧最确定的目标只有 0.31：结论要写明「疑似」，不能当确定的发出去。

        宏视 11-23 给的原话是夜里切红外黑白、画面远、目标小、被遮挡这几类「认得出但不敢保证」。
        判据只看目标框上那个本来就在的 ``confidence``，不新增契约字段 —— 加一格要动 18 格。
        """
        low = [{"label": "人", "bbox": [0.1, 0.2, 0.3, 0.6], "confidence": 0.31}]
        self.script_vl(_perception_json(detected_events=["人员出现"], targets=low))
        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/low.jpg", "event_id": "ev-suspect",
            "config": {"focus_events": ["人员出现"]}}))
        self.assertTrue(data["suggest_alarm"], "疑似不等于压掉，推不推仍由他们判")
        self.assertIn("疑似", data["business_reason"])
        self.assertIn("0.31", data["business_reason"])

        # 反向：置信度够的时候这句话一个字都不加，老报文形状与内容都不变
        self.script_vl(_perception_json(detected_events=["人员出现"]))
        clean = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/high.jpg", "event_id": "ev-sure",
            "config": {"focus_events": ["人员出现"]}}))
        self.assertNotIn("疑似", clean["business_reason"], clean["business_reason"])

        # 建议不提醒时不挂「疑似」：结论本来就是不推，再加一层不确定只会让人等我们下决心
        self.script_vl(_perception_json(detected_events=["宠物出现"], targets=low))
        off = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/off.jpg", "event_id": "ev-suspect-off",
            "config": {"focus_events": ["人员出现"]}}))
        self.assertFalse(off["suggest_alarm"])
        self.assertNotIn("疑似", off["business_reason"], off["business_reason"])

    async def test_mute_alone_still_suppresses(self) -> None:
        """只命中勿扰、没有关注命中：这一条仍然压住，否则「宠物不提醒」就白设了。"""
        self.script_vl(_perception_json(detected_events=["宠物出现"]))
        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/2b.jpg", "event_id": "ev-mute-only",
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
        self.assertIn("要盯的目标", data["business_reason"])

    async def test_time_window_blocks_when_no_focus_hit(self) -> None:
        """拍摄时间在检测时段外、又没命中关注：压住，且原因里要说清是哪段。"""
        self.script_vl(_perception_json())
        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/4.jpg", "event_id": "ev-time",
            "captured_at": "2026-11-05T12:00:00+08:00",
            "config": {"focus_events": ["包裹出现"],
                       "time_range": {"start": "22:00", "end": "08:00"}}}))
        self.assertFalse(data["suggest_alarm"])
        self.assertIs(False, data["time_in_range"])
        self.assertIn("不在检测时间段内（当天 22:00 到第二天 08:00）", data["business_reason"])

    async def test_time_window_does_not_suppress_a_focus_hit(self) -> None:
        """时段外但命中关注：不再压掉，把「不在时段内」一起写进理由交给宏视判。

        时间窗和勿扰是同一类东西 —— 都是宏视规则引擎的输入，不是分析层的裁决权。
        """
        self.script_vl(_perception_json())
        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/4b.jpg", "event_id": "ev-time-focus",
            "captured_at": "2026-11-05T12:00:00+08:00",
            "config": {"focus_events": ["人员进入"],
                       "time_range": {"start": "22:00", "end": "08:00"}}}))
        self.assertTrue(data["suggest_alarm"])
        self.assertIs(False, data["time_in_range"])
        self.assertIn("不在检测时间段内（当天 22:00 到第二天 08:00）", data["business_reason"])
        self.assertIn("系统规则判定", data["business_reason"])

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

    async def test_a_echoed_cross_day_flag_is_not_trusted(self) -> None:
        """宏视把我们回的那格 cross_day 原样带回来也不采信：判定只认 start/end 两个钟点。

        故意给一个自相矛盾的窗（start 早于 end 却标 cross_day=true）。若我方改读这一格，
        窗会被扩成「08:00 到次日 22:00」那种近全天，凌晨 3 点就从「时段外」翻成「时段内」
        —— 这正是「设了夜间告警结果白天狂推」的反面现场，所以钉住：这一格纯展示。
        """
        self.script_vl(_perception_json())
        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/6b.jpg", "event_id": "ev-crossday-echo",
            "captured_at": "2026-11-05T03:00:00+08:00",
            "config": {"focus_events": ["包裹出现"],
                       "time_range": {"start": "08:00", "end": "22:00", "cross_day": True}}}))
        self.assertIs(False, data["time_in_range"])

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
        self.assertTrue(body["result"]["suggest_alarm"])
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
        """空图片地址现在在门口就拒，不再进到接收步骤里报内部字段名。

        以前这条是 200 + 「缺少必要字段 image_url 或 image_file_id」：状态码和「缺 image_url」
        那条（400）不一致，而且 `image_file_id` 是我们 ctx 里的名字，对外契约没这一格，
        对方照着去 body 找一个用不了的字段。加 ``min_length=1`` 之后走同一条 400 分支，
        句子换成中文的「不能为空」，也不吐英文的 "at least 1 character"。
        """
        vl = self.script_vl(_perception_json())
        resp = await self.client.post("/api/ai/recognize",
                                      json={"image_url": "", "event_id": "ev-noimg"})
        self.assertEqual(resp.status_code, 400, resp.text)
        body = resp.json()
        self.assertFalse(body["ok"])
        self.assertEqual(body["code"], ec.FIELD_MISSING)
        self.assertIn("image_url", body["error"])
        self.assertIn("不能为空", body["error"], body["error"])
        self.assertNotIn("image_file_id", body["error"], "内部字段名不该出现在对客报文里")
        self.assertNotIn("at least", body["error"], "框架那句英文不该出现在对客报文里")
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
        self.assertEqual({c[0] for c in cases}, set(ec.SYSTEM_CLASSES),
                         "§5.4.4.5 那七类有一类没被这条屏覆盖，交付文档就写不满七类")

    async def test_bad_perception_retries_three_times_then_parse_failed(self) -> None:
        """视觉输出不合 Schema：回灌重跑到第三遍仍不合才认输，码 AI_PARSE_FAILED。"""
        vl = self.script_vl("非 JSON", "还是非 JSON", "仍然非 JSON", "备用")
        body = self.body_of(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/junk.jpg", "event_id": "ev-junk"}))
        self.assertEqual(vl.n, 3)
        self.assertFalse(body["ok"])
        self.assertEqual(body["code"], ec.AI_PARSE_FAILED)

    async def test_out_of_range_bbox_is_dropped_not_rescaled(self) -> None:
        """模型把框写成 0~1000 那种数：越界就是越界，丢框，不猜它是哪种尺度。

        以前这里就地除 1000 当成合法坐标收下 —— 那是照着一档早已下架的模型写的，实测
        最近 200 条任务里 324 个目标**没有一个数越过 1**，那条分支从没生效过；留着它的代价
        是「模型写错」会被悄悄读成另一个意思（0.35 和 350 谁是谁说不清），而框是要给对方
        画到图上的。置信度同理：提示词说的是 0~1，回 900 就落默认值，不再除成 0.9。
        """
        self.script_vl(_perception_json(
            targets=[{"label": "人", "bbox": [200, 300, 600, 900], "confidence": 900},
                     {"label": "车", "bbox": [0.2, 0.3, 0.6, 0.9], "confidence": 0.8}]))
        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/10.jpg", "event_id": "ev-box-scale",
            "config": {"focus_events": ["人员进入"]}}))
        self.assertEqual([x["label"] for x in data["targets"]], ["车"], "越界那条没被丢掉")
        self.assertEqual(data["targets"][0]["confidence"], 0.8)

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

    async def test_base_category_is_returned_per_target(self) -> None:
        """宏视 11-27 要「基础标签与自定义标签分开」：每个目标多两格 ``base``/``base_code``。

        值域锁死成他们那八个（人/车/宠/包裹/车牌/火焰/烟雾/无）—— 这一格是下游决定画不画框
        的开关，开关有两套写法就等于没有开关。``label`` 不改写：白色SUV 还是白色SUV。
        """
        self.script_vl(_perception_json(targets=[
            {"label": "白色SUV", "base": "车", "bbox": [0.1, 0.1, 0.4, 0.5], "confidence": 0.9},
            {"label": "车牌特写", "base": "车牌", "bbox": [0.5, 0.5, 0.7, 0.6], "confidence": 0.7},
        ]))
        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/base1.jpg", "event_id": "ev-base1",
            "config": {"focus_events": ["人员进入"]}}))
        self.assertEqual([(t["label"], t["base"], t["base_code"]) for t in data["targets"]],
                         [("白色SUV", "车", "Vehicle"), ("车牌特写", "车牌", "License")])

    async def test_an_unknown_base_falls_back_to_none_not_to_a_guess(self) -> None:
        """模型给了值域外的类别：落「无」，不替它挑一个相近的 —— 挑错对方就照着画框。"""
        self.script_vl(_perception_json(targets=[
            {"label": "增氧机", "base": "设备", "bbox": [0.1, 0.1, 0.4, 0.5], "confidence": 0.9},
        ]))
        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/base2.jpg", "event_id": "ev-base2"}))
        self.assertEqual([(data["targets"][0]["base"], data["targets"][0]["base_code"])],
                         [("无", "None")])

    async def test_a_missing_base_is_derived_from_the_label_word(self) -> None:
        """模型没答 base（旧版正文、漏答）：按词根降级判，历史任务行重跑也是同一个形状。

        降级那一刀**会判错复合说法**：「骑电动车的人」里「电动车」排在「人」前面，落的是
        ``车``。这是不重跑模型就能给历史数据补上类别的代价 —— 权威来源始终是模型给的
        ``base``，词根只是兜底，所以测线把这个已知偏差钉住而不是藏起来。
        """
        self.script_vl(_perception_json(targets=[
            {"label": "金毛犬", "bbox": [0.1, 0.1, 0.3, 0.4], "confidence": 0.8},
            {"label": "骑电动车的人", "bbox": [0.4, 0.2, 0.6, 0.9], "confidence": 0.8},
            {"label": "纸箱货物", "bbox": [0.7, 0.7, 0.9, 0.95], "confidence": 0.6},
            {"label": "一棵树", "bbox": [0.05, 0.05, 0.1, 0.1], "confidence": 0.4},
        ]))
        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/base3.jpg", "event_id": "ev-base3"}))
        self.assertEqual([t["base"] for t in data["targets"]], ["宠", "车", "包裹", "无"])

    async def test_unit_bbox_keeps_enough_digits_for_the_pixel_conversion(self) -> None:
        """出口那串 0~1 归一值，乘回整图宽高就是像素框：``round(x × W)``。

        4 位小数（改造前）最多差 0.05 像素、6 位是 0.0005 像素 —— 这一条钉的就是那位数字
        够不够对方换像素。不再有「除 1000」那一层：我们出口是 0~1，他们要的是像素，
        中间不需要第三种尺度：入参、模型输出、出口都是 0~1，越界的数一律不当合法坐标收。
        """
        self.script_vl(_perception_json(targets=[
            {"label": "人", "bbox": [0.123, 0.456, 0.789, 0.999], "confidence": 0.9}]))
        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/base4.jpg", "event_id": "ev-base4"}))
        box = data["targets"][0]["bbox"]
        self.assertEqual(box, [0.123, 0.456, 0.789, 0.999])
        self.assertEqual([round(box[0] * 3000), round(box[1] * 2000),
                          round(box[2] * 3000), round(box[3] * 2000)],
                         [369, 912, 2367, 1998])
        self.assertEqual([round(box[0] * 1920), round(box[1] * 1080),
                          round(box[2] * 1920), round(box[3] * 1080)],
                         [236, 492, 1515, 1079])

    async def test_new_event_labels_pass_through(self) -> None:
        """模型回了清单外的事件（「有人跌倒」）照原样发出去 —— 11-23 起不再有削减这一手。

        改造前这条断言是 ``detected_events == ["人员进入"]``：宏视要「识别出什么就显示什么」，
        而我们自己也只是把对象标签送过去、由他们的规则引擎判推送。
        """
        self.script_vl(_perception_json(detected_events=["人员进入", "有人跌倒"]))
        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/12.jpg", "event_id": "ev-label",
            "config": {"focus_events": ["人员进入"]}}))
        self.assertEqual(data["detected_events"], ["人员进入", "有人跌倒"])
        self.assertNotIn("dropped_events", data, "这一格已从对客契约里下掉")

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
        got = self.body_of(await self.client.get("/api/ai/recognize/ev-asyncbad"))
        self.assertEqual(got["data"]["status"], task_db.FAILED)
        # 码和原因都在顶层信封：data 里原来那两格（code / error）删掉了，一处给值
        self.assertEqual(got["code"], ec.IMAGE_UNAVAILABLE)
        self.assertNotIn(ec.IMAGE_UNAVAILABLE, got["error"])
        self.assertNotIn("code", got["data"])
        self.assertNotIn("error", got["data"])
        # 失败任务没有 match_rules 那一步：对外是一份空结果，不是凭空造字段
        self.assertEqual(got["data"]["result"], {})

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
        # 一句没归类的失败也不发 null：兜给 PROVIDER_ERROR，对方的动作（看服务状态、
        # 恢复后重推）对这类同样成立。配置流程那两条业务结论已经各有码，走不到这里。
        business = callback.build_payload(row("当前暂不支持该需求"))
        self.assertEqual(business["code"], ec.PROVIDER_ERROR)
        self.assertEqual(business["error"], "当前暂不支持该需求")

    async def test_callback_outer_body_is_only_the_contract_keys(self) -> None:
        """回调体外层只留对账用得上的五组：内部诊断那四格不发出去，也不许有 "" 这种写法。

        ``flow_type`` / ``biz_key`` / ``session_id`` / ``attempt`` 改造前都在外层。前三样
        是服务端内部的列名（对账靠 ``task_id``，它同时在 ``X-Task-Id`` 头里），
        ``attempt`` 更危险：那是第几次**投递尝试**，不是第几次识别，调用方要是拿它当业务
        序号，一次网络抖动重投就变成「两条不同的结果」。

        成功那条单独断一次 ``error`` 是 ``null``、``code`` 是 ``SUCCESS``：任务跑成功时
        ``task.error`` 是空串，不摘这一刀就发出去 ``"error": ""``，而失败信封发的是
        ``null`` —— 同一个键两种空值写法，接收方要多写一个判空分支。``code`` 那格给
        ``SUCCESS`` 而不是 ``null``，是为了让接口回执和回调体用同一句判据。
        """
        declared_outer = {"task_id", "status", "result", "error", "code",
                          "created_at", "finished_at", "usage"}
        row = SimpleNamespace(task_id="cb-2", flow_type="alarm_recognize",
                              biz_key="ev-2", session_id="s-2", status=task_db.SUCCEEDED,
                              attempt=3, created_at=None, finished_at=None,
                              result={"steps": {}}, error="")
        payload = callback.build_payload(row, result={"suggest_alarm": True})
        self.assertEqual(set(payload), declared_outer)
        self.assertIsNone(payload["error"])
        self.assertEqual(payload["code"], ec.SUCCESS)
        for leaked in ("flow_type", "biz_key", "session_id", "attempt"):
            self.assertNotIn(leaked, payload)
        # 用量按流程声明发：回调体是所有流程共用的出口，没提对账诉求的流程不多这一格
        # （上一轮刚把 ``attempt`` 那四格收回去，道理同一句）
        other = SimpleNamespace(**{**row.__dict__, "flow_type": "alarm_config"})
        self.assertNotIn("usage", callback.build_payload(other, result={}))

    async def test_message_over_the_limit_is_refused_before_any_call(self) -> None:
        """``message`` 超上限：400 + FIELD_MISSING，一次模型都不打。

        上限只有一个出处（:data:`api.intent.MESSAGE_MAX_CHARS`，12-13 由 200 放到 300，
        依据写在那一行旁边），这条测线现读它 —— 数字再动不必回来改两个字符串。
        这一格必须拦在登记之前：整段对话记录粘进来照样回 200，钱是真花掉的，而它描述不出
        一条规则。超长不算新的异常类，和「缺字段」同一句「这次请求没写对，改对了重推」。
        """
        from api.intent import MESSAGE_MAX_CHARS as LIM

        chat = self.script_chat(_intent_json())
        resp = await self.client.post("/api/ai/intent",
                                      json={"message": "晚" * (LIM + 1)})
        self.assertEqual(resp.status_code, 400, resp.text)
        body = resp.json()
        self.assertEqual(body["code"], ec.FIELD_MISSING)
        self.assertIn(f"超过 {LIM} 字上限（本次 {LIM + 1} 字）", body["error"])
        self.assertNotIn("at most", body["error"], "框架那句英文不该出现在对客报文里")
        self.assertEqual(chat.n, 0, "拦在登记之前，一次模型都不该打")

        # 正好在上限放行：上限是「不超过」，别让边界值成为一个说不清的拒绝
        ok = await self.client.post("/api/ai/intent", json={"message": "晚" * LIM})
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(ok.json()["code"], ec.SUCCESS)

    async def test_validation_messages_never_leak_english(self) -> None:
        """两个对客入参模型能打出的每一类校验错，句子都必须是中文。

        11-24 把 ``_describe`` 从「三类本地化 + 其余原样带出框架 msg」改成逐类覆盖，
        漏的那几类实测在报文里是这样的：``config`` 传字符串 → "Input should be a valid
        dictionary or instance of AlarmConfig"；``bbox`` 给 3 个数 → "List should have at
        least 4 items after validation, not 3"；``wait_secs`` 给 -1 → "Input should be
        greater than or equal to 0"；``model_tier`` 给 medium → 直接把我们的正则吐出去。
        整份报文是中文的，中间夹一句英文等于让对方猜我们的元字符。

        反向也要钉住：我方自定义校验那句中文里带着**规则本身**（HH:MM、x1<x2、字数上限），
        本地化不能把它换成「本次给的是文本」—— 那是把规则删了只剩类型。
        """
        english = ("Input should", "should have", "unable to parse", "instance of",
                   "match pattern", "greater than", "less than", "^(", "(?:")
        cases = [
            ({"image_url": "http://x/y.jpg", "config": "y"}, "config", "对象"),
            ({"image_url": "http://x/y.jpg", "config": {"focus_events": "人员出现"}},
             "config.focus_events", "数组"),
            ({"image_url": "http://x/y.jpg", "config": {"regions": [{"bbox": [0, 0, 1]}]}},
             "config.regions.0.bbox", "个数不够"),
            ({"image_url": "http://x/y.jpg", "captured_at": 123}, "captured_at", "文本"),
            ({"image_url": "http://x/y.jpg", "wait_secs": -1}, "wait_secs", "不能小于"),
            ({"image_url": "http://x/y.jpg", "wait_secs": 999}, "wait_secs", "不能大于"),
            ({"image_url": "http://x/y.jpg", "model_tier": "medium"}, "model_tier", "high / mid / low"),
            ({"image_url": "http://x/y.jpg", "wait_secs": "abc"}, "wait_secs", "读不成数字"),
            ({"image_url": "http://x/y.jpg", "config": {"time_range": {"start": "8:0"}}},
             "config.time_range.start", "HH:MM"),
            ({"image_url": "http://x/y.jpg", "config": {"regions": [{"bbox": [0.5, 0.5, 0.2, 0.9]}]}},
             "config.regions.0.bbox", "x1<x2"),
            ({"image_url": "http://x/y.jpg", "config": {"region": "区" * 201}},
             "config.region", "200"),
        ]
        for body, field, expect in cases:
            resp = await self.client.post("/api/ai/recognize", json=body)
            self.assertEqual(resp.status_code, 400, f"{field} 竟然没在门口拦：{resp.text[:80]}")
            got = resp.json()["error"]
            self.assertIn(field, got, f"{field} 的句子没点出是哪一格：{got}")
            self.assertIn(expect, got, f"{field} 该说「{expect}」：{got}")
            for frag in english:
                self.assertNotIn(frag, got, f"{field} 把框架那句英文吐给客户了：{got}")
            # 本地化不能把同一件事说两遍：11-24 第一版的 float_parsing 那句是
            # 「要的是数字，本次给的值读不成数字，本次给的是文本」—— 后半句是拼上去的废话，
            # 而且把对方真正要看的值挤掉了。
            self.assertLessEqual(got.count("本次"), 1, f"{field} 同一句里说了两遍「本次」：{got}")

    async def test_empty_required_field_is_400_with_the_public_name(self) -> None:
        """空串以前放得进来：状态码 200，原因里还写着内部字段名。

        11-24 公网实测抓到的两条：``{"message":""}`` 回 200 + FIELD_MISSING +
        「缺少必要字段 **text**（自然语言输入）」，``{"image_url":""}`` 回 200 +
        「缺少必要字段 image_url 或 **image_file_id**」。两个毛病一起钉住：

        1. 同类错两个接口状态码不一样（接口二缺 image_url 是 400，空 image_url 却是 200），
           对客文档那句「入参写错是 HTTP 400 + FIELD_MISSING」就不成立了；
        2. `text` / `image_file_id` 是 ctx 与流程内部的名，对外契约里没有这一格，
           对方照着报错去 body 找一个用不了的字段。

        修法是这两格加 ``min_length=1``：门口就 400，原因里写的是对外的字段名。
        """
        chat = self.script_chat(_intent_json())

        for body, public, internal in (
                ({"message": ""}, "message", "text"),
                # 纯空格与全角空格：min_length=1 挡不住（长度是 3 和 2），11-24 对语料时
                # 撞出来的是这半截 —— 它们一路进流程，回 200 且原因写着内部名 text。
                ({"message": "   "}, "message", "text"),
                ({"message": "　 "}, "message", "text"),
                ({"image_url": ""}, "image_url", "image_file_id"),
                ({"image_url": "  "}, "image_url", "image_file_id")):
            path = "/api/ai/intent" if "message" in body else "/api/ai/recognize"
            if path.endswith("recognize"):
                body = dict(body, event_id="empty-url")
            resp = await self.client.post(path, json=body)
            self.assertEqual(resp.status_code, 400, f"{path} {body} 竟然 {resp.status_code}")
            got = resp.json()
            self.assertEqual(got["code"], ec.FIELD_MISSING, path)
            self.assertIn(public, got["error"], f"{path} 原因里该出现对外字段名 {public}")
            self.assertIn("不能为空", got["error"], f"{path} 空串该说人话：{got['error']}")
            self.assertNotIn(internal, got["error"],
                             f"{path} 又把内部名 {internal} 吐给调用方了")
            self.assertNotIn("at least", got["error"],
                             f"{path} 把框架那句英文原样吐给客户了")

        self.assertEqual(chat.n, 0, "空串拦在登记之前，一次模型都不该打")

    async def test_validation_failure_uses_the_same_envelope(self) -> None:
        """入参没写对不再吐框架那份 422：同一套五键信封 + FIELD_MISSING + HTTP 400。

        缺字段是「这次请求没写对」，改对了重推就好，和 §5.4.4.5 那七类走的是同一条兜底
        分支；原来那条路上客户端要额外写一份解析 ``detail`` 数组的代码，而 ``detail`` 里
        的 ``loc`` / ``ctx`` 是给人排错看的，不是给机器分支用的。
        """
        resp = await self.client.post("/api/ai/recognize", json={"event_id": "ev-x"})
        self.assertEqual(resp.status_code, 400, resp.text)
        body = resp.json()
        self.assertFalse(body["ok"])
        self.assertEqual(body["code"], ec.FIELD_MISSING)
        self.assertIn("image_url", body["error"])
        self.assertNotIn("detail", body)

        # 类型不对走同一条路，句子要说清是哪一格、怎么不合约定
        bad = await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/t.jpg", "wait_secs": "九十"})
        self.assertEqual(bad.status_code, 400, bad.text)
        self.assertEqual(bad.json()["code"], ec.FIELD_MISSING)
        self.assertIn("wait_secs", bad.json()["error"])

    async def test_queue_endpoint_matches_post_receipt(self) -> None:
        """队列信号单列一口，数要和 POST 回执里那三格同源 —— 两处不一致就没人敢信。

        走回调的调用方只在登记那一刻拿到一次拥塞标记，之后想知道忙不忙只能问这一口；
        ``worker_slots`` 给的是「能同时在跑几条」，配合积压数才决定得出发多少条。
        """
        self.script_vl(_perception_json())
        counts = await task_repo.count_by_status()
        q = self.data(await self.client.get("/api/ai/queue"))
        self.assertEqual(set(q), {"queue_pending", "queue_running",
                                  "throttle", "worker_slots"})
        self.assertEqual(q["worker_slots"], 2)  # 用例里 FLOW_WORKER_CONCURRENCY=2
        self.assertEqual(q["queue_pending"], counts.get(task_db.PENDING, 0))
        self.assertEqual(q["queue_running"], counts.get(task_db.RUNNING, 0))
        self.assertFalse(q["throttle"])

        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/queue.jpg", "event_id": "ev-queue",
            "config": {"focus_events": ["人员进入"]}}))
        again = self.data(await self.client.get("/api/ai/queue"))
        self.assertEqual(
            (data["queue_pending"], data["queue_running"], data["throttle"]),
            (again["queue_pending"], again["queue_running"], again["throttle"]))

    async def test_unusable_label_shapes_are_dropped_without_a_field(self) -> None:
        """写法不合形状的项就地丢掉，**不再回显任何一格**。

        原来这里钉的是 ``dropped_events``：11-23 先把它从「被值域削掉的标签」改成「写法没法比的
        原文」，接着查了 dev 库最近 200 条真任务 + 当天 12 次真机识别 —— 那一格**一次都没非空过**。
        契约里留一个恒为空的字段没有价值，所以整格下掉；模型真给出畸形项时，任务详情里的
        rationale/summary 仍然看得到它原话说了什么，排障不缺信息。
        """
        self.script_vl(_perception_json(detected_events=[
            "人员进入", "", "   ", "这句话太长已经没法当事件标签了宏视也不会这么填", 123]))
        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/dropped.jpg", "event_id": "ev-dropped",
            "config": {"focus_events": ["人员进入"]}}))
        self.assertEqual(data["detected_events"], ["人员进入"])
        self.assertNotIn("dropped_events", data, "这一格已从对客契约里下掉")
        self.assertTrue(data["suggest_alarm"])

        got = self.data(await self.client.get("/api/ai/recognize/ev-dropped"))
        self.assertNotIn("dropped_events", got["result"], "查询出口同一份字段集")

        # 反向：写法全合规时结果照原样给，字段集里也没有那一格
        self.script_vl(_perception_json(detected_events=["人员进入", "火焰出现"]))
        clean = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/clean.jpg", "event_id": "ev-clean",
            "config": {"focus_events": ["人员进入"]}}))
        self.assertNotIn("dropped_events", clean)
        self.assertEqual(clean["detected_events"], ["人员进入", "火焰出现"])

    async def test_alarm_task_row_leaves_session_id_for_dialogue(self) -> None:
        """``session_id`` 这一列只装「一轮对话」：告警不再把设备号塞进去。

        配置链路靠这一列查上一轮挂起的任务，告警链路以前把设备号写进同一列，一个名字两个
        意思 —— 按 session_id 捞会同时捞出对话轮次和设备，对账时一定踩。设备号本来就在
        ``input`` 里、也在结果的 ``device_id`` 那一格，两处都查得到，不缺这一列。
        """
        self.script_vl(_perception_json(detected_events=["人员进入"]))
        receipt = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/sess.jpg", "event_id": "ev-sess", "wait_secs": 0,
            "device_id": "80210000001320000001",
            "config": {"focus_events": ["人员进入"]}}))
        row = await self.wait_status(receipt["task_id"], *list(task_db.TERMINAL))
        self.assertIsNone(row.session_id)
        self.assertEqual(row.biz_key, "ev-sess")
        body = self.data(await self.client.get("/api/ai/recognize/ev-sess"))
        self.assertEqual(body["result"]["device_id"], "80210000001320000001")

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
        self.assertIn("按你设的「环境类勿扰」", data["business_reason"])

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
        self.assertIn("按你设的「环境类勿扰」", data["business_reason"])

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
        item = core.RECOMMEND_TABLE["商铺/门店"]
        data = self.data(await self.client.get("/api/ai/recommend?scene=商铺/门店"))
        self.assertEqual(data["scene"], "商铺/门店")
        self.assertEqual(data["focus_events"], item["focus_events"])
        self.assertEqual(data["mute_events"], item["mute_events"])

    async def test_unknown_scene_lists_options(self) -> None:
        """场景名不对要说清有哪些可选，否则 APP 侧只能靠猜。"""
        body = self.body_of(await self.client.get("/api/ai/recommend?scene=机房"))
        self.assertFalse(body["ok"])
        self.assertEqual(body["code"], ec.NOT_SUPPORTED)
        self.assertIn("暂不支持场景", body["error"])
        for scene in core.supported_scenes():
            self.assertIn(scene, body["error"])

    async def test_supported_scene_without_template_says_so(self) -> None:
        """在值域里但没推荐模板，与压根不支持是两件事，不能用同一句话糊过去。"""
        body = self.body_of(await self.client.get("/api/ai/recommend?scene=鱼塘"))
        self.assertFalse(body["ok"])
        self.assertEqual(body["code"], ec.NOT_SUPPORTED)
        self.assertIn("暂无推荐模板", body["error"])
        self.assertNotIn("暂不支持场景", body["error"])

    async def test_recommend_scenes_share_boundary_list(self) -> None:
        """推荐表的场景必须都在能力边界值域里（两处各写一份迟早会漂）。

        只要求子集：值域扩到语料覆盖的十个场景，而推荐模板只有宏视给过示例的那几个，
        没模板的场景由接口如实回「暂无推荐」，不编一份充数。
        """
        self.assertLessEqual(set(core.RECOMMEND_TABLE), set(core.supported_scenes()))

    async def test_recommended_events_are_all_detectable(self) -> None:
        """推荐的每个事件都必须在可检测词表里，否则用户确认后报警永远不命中。"""
        for item in core.RECOMMEND_TABLE.values():
            for event in item["focus_events"] + item["mute_events"]:
                self.assertIn(event, core.SUPPORTED_EVENTS, item["label"])

    async def test_envelope_shape(self) -> None:
        body = self.body_of(await self.client.get("/api/ai/recommend"))
        self.assertEqual(set(body), {"ok", "valuetype", "data", "error", "code"})
        self.assertEqual(body["code"], ec.SUCCESS)


# ===========================================================================
# 感知替身 —— 「模拟实际操作」页面推一条报警时走的那条路
# ===========================================================================
class StandInRecognizeTest(_AlarmBase):
    """``input.perception_stand_in`` 只从 /api/ai/tasks 进来，判定链一步不少。

    替身省的不是判定，是视觉模型：清洗尺子、时间窗、关注/勿扰命中必须和实图路径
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
        """识别流程声明了 FLOW_META.output，对外给的就是 match_rules 那几格（扁平）。"""
        return self.data(await self.client.get(
            f"/api/ai/tasks/{task_id}/result"))["result"]

    async def _run(self, stand_in, **over) -> tuple[dict, dict]:
        task = await self._submit(stand_in, **over)
        self.assertEqual(task["status"], task_db.SUCCEEDED, task.get("error"))
        return task, await self._result(task["task_id"])

    async def test_stand_in_needs_no_image_and_no_model_call(self) -> None:
        """没有公网真图也跑得通：一次模型都不打，关注命中照样算出来。"""
        fake = self.script_vl(_perception_json())
        task, match = await self._run(
            sim.perception_for("event:人员进入", "商铺/门店"),
            captured_at="2026-11-05T23:00:00",
            config={"focus_events": ["人员进入"],
                    "time_range": {"start": "22:00", "end": "08:00"}})
        self.assertEqual(fake.n, 0, "替身不该惊动视觉模型")
        # 替身标记是排障信息，不在对外契约里：从步骤全文读
        full = await task_repo.step_full(task["task_id"], "perceive_image")
        self.assertIs(full["data"]["stand_in"], True)
        self.assertEqual(match["focus_hit"], ["人员进入"])
        self.assertTrue(match["suggest_alarm"])
        self.assertTrue(match["time_in_range"])

    async def test_stand_in_focus_and_mute_both_reported(self) -> None:
        """全事件剧本：关注与勿扰同时命中时，两类都带回去，判定权在宏视。"""
        self.script_vl(_perception_json())
        _, match = await self._run(
            sim.perception_for("all_events"),
            captured_at="2026-11-05T23:00:00",
            config={"focus_events": ["人员进入"], "mute_events": ["车辆出现"]})
        self.assertIn("车辆出现", match["mute_hit"])
        self.assertIn("人员进入", match["focus_hit"])
        self.assertTrue(match["suggest_alarm"])
        self.assertIn("勿扰", match["business_reason"])

    async def test_stand_in_empty_scene_uses_the_same_fallback(self) -> None:
        self.script_vl(_perception_json())
        _, match = await self._run(
            sim.perception_for("empty"), config={"focus_events": ["人员进入"]})
        self.assertFalse(match["suggest_alarm"])
        self.assertIn("要盯的目标", match["business_reason"])

    async def test_stand_in_is_still_cleaned_by_the_same_ruler(self) -> None:
        """脏替身不享受豁免：越界坐标照样归一、场景退回「其他」、没法比对的写法才剔。

        11-23 起「不认识的标签」这一类不再是脏数据 —— 清单放开之后 ``UFO`` 也是合法标签，
        宏视把 ``focus_events=["UFO"]`` 设进去就该命中（改造前这里两头都削：识别侧丢标签、
        规则侧把这格清空，于是走「未配置关注事件」= 见谁都推）。
        """
        self.script_vl(_perception_json())
        dirty = {"scene": "火星", "has_valuable_target": True,
                 "detected_events": ["人员进入", "UFO", "", "这句话太长已经没法当事件标签了"],
                 "targets": [{"label": "人", "bbox": [0.1, 0.2, 0.3, 0.6]}],
                 "summary": "有人进店", "rationale": ""}
        _, match = await self._run(dirty, config={"focus_events": ["UFO"]})
        self.assertEqual(match["scene"], "其他")
        self.assertEqual(match["detected_events"], ["人员进入", "UFO"])
        self.assertNotIn("dropped_events", match, "畸形写法就地丢，不再回显一格")
        self.assertEqual(match["focus_hit"], ["UFO"], "新标签要能真的命中，不只是显示出来")
        self.assertEqual(match["targets"][0]["bbox"], [0.1, 0.2, 0.3, 0.6])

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

    # --- 区域位置：只报事实，不做过滤（11-23 与宏视确认的口径）-----------------

    def _two_targets(self) -> dict:
        """一个中心落在区域内、一个落在区域外，用来断言「区域外没被剔掉」。"""
        return {"scene": "商铺/门店", "has_valuable_target": True,
                "detected_events": ["人员进入"],
                "targets": [{"label": "人", "bbox": [0.10, 0.10, 0.30, 0.30], "confidence": 0.9},
                            {"label": "人", "bbox": [0.70, 0.70, 0.90, 0.90], "confidence": 0.8}],
                "summary": "两人进店", "rationale": "画面里有两个人"}

    async def test_regions_report_in_region_and_filter_nothing(self) -> None:
        self.script_vl(_perception_json())
        _, match = await self._run(self._two_targets(), config={
            "focus_events": ["人员进入"],
            "regions": [{"name": "门口", "bbox": [0.0, 0.0, 0.5, 0.5]}]})
        inside, outside = match["targets"][0], match["targets"][1]
        self.assertTrue(inside["in_region"])
        self.assertEqual(inside["in_region_names"], ["门口"])
        self.assertFalse(outside["in_region"])
        self.assertEqual(outside["in_region_names"], [])
        # 这一组才是这条测线的重点：区域外那个目标没被剔，事件清单与告警建议都不看区域
        self.assertEqual(len(match["targets"]), 2, "出现过滤就说明违背了确认的口径")
        self.assertEqual(match["detected_events"], ["人员进入"])
        self.assertTrue(match["suggest_alarm"])

    async def test_regions_absent_leaves_the_old_shape(self) -> None:
        """不传 regions：targets 里不多这两个键，老调用方读到的形状一格没变。"""
        self.script_vl(_perception_json())
        _, match = await self._run(self._two_targets(), config={"focus_events": ["人员进入"]})
        self.assertNotIn("in_region", match["targets"][0])
        self.assertNotIn("in_region_names", match["targets"][0])

    async def test_region_coordinates_are_strictly_unit_scaled(self) -> None:
        """区域框只认 0~1：写成 0~1000 那种数在门口就 400，不悄悄换算成另一种尺度。

        全工程一把尺子（入参、模型输出、出口都是 0~1）；混着收的话，「这块框到底盖了多大」
        会有两种读法，而 ``in_region`` 是按它判推送的。
        """
        self.script_vl(_perception_json())
        resp = await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/scale.jpg", "event_id": "ev-region-scale",
            "config": {"focus_events": ["人员进入"],
                       "regions": [{"name": "门口", "bbox": [0, 0, 500, 500]}]}})
        self.assertEqual(resp.status_code, 400, resp.text[:200])
        body = resp.json()
        self.assertFalse(body["ok"], body)
        self.assertIn("0~1", str(body["error"]), "拒的句子没说清只收哪一种尺度")

    async def test_every_hit_region_name_is_reported(self) -> None:
        """多块区域时命中的都列出来（按配置顺序），宏视才能区分「门口」和「左侧」。"""
        self.script_vl(_perception_json())
        _, match = await self._run(self._two_targets(), config={
            "regions": [{"name": "门口", "bbox": [0.0, 0.0, 0.5, 0.5]},
                        {"name": "左侧", "bbox": [0.0, 0.0, 0.4, 0.4]}]})
        self.assertEqual(match["targets"][0]["in_region_names"], ["门口", "左侧"])

    async def test_a_target_on_the_region_edge_counts_inside(self) -> None:
        """中心点正好压在线上算在内：判据要稳定，不能因为一次四舍五入在边界上翻脸。"""
        self.script_vl(_perception_json())
        stand_in = dict(self._two_targets())
        stand_in["targets"] = [{"label": "人", "bbox": [0.3, 0.3, 0.5, 0.5], "confidence": 0.7}]
        _, match = await self._run(stand_in, config={
            "regions": [{"name": "门口", "bbox": [0.0, 0.0, 0.5, 0.5]}]})
        self.assertTrue(match["targets"][0]["in_region"])

    async def test_a_broken_region_box_is_refused_not_ignored(self) -> None:
        """x1≥x2 这种写法不能静默丢掉：丢掉之后所有目标都会回「不在区域内」，那是一条假结论。"""
        self.script_vl(_perception_json())
        task = await self._submit(self._two_targets(), config={
            "regions": [{"name": "反了", "bbox": [0.5, 0.5, 0.2, 0.9]}]})
        self.assertEqual(task["status"], task_db.FAILED, task)
        self.assertEqual(ec.split(task["error"])[0], ec.FIELD_MISSING)
        self.assertIn("regions[0].bbox", task["error"])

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
        # ``time_range`` 是老键：alarmPush 读它（winsOf 折进 time_ranges），但不再单独发出去
        # —— 两处都给迟早出现「这里一段、那里另一段」
        for name in AlarmConfig.model_fields:
            if name == "time_range":
                self.assertIn("time_ranges:", body, "老键只读不发，发的是 time_ranges")
                continue
            if name == "mapping":
                # 那一列映射是我方在**保存那一屏**附出去的（12-09 定的标准：清单不参与识别，
                # 只在最后给一份对照），不是调用方带进来的配置 —— 模拟页不该发它。
                self.assertNotIn("mapping:", body, "mapping 是出参，别让页面把它当配置发回去")
                continue
            self.assertIn(f"{name}:", body, f"模拟页推送没带 {name}")


# ===========================================================================
# 登记/保存前的闸门：必备要素、区域、规则（11-23 上午一起收的权，下午放开事件值域）
# ===========================================================================
class RuleHitJudgmentTest(_AlarmBase):
    """命中判定交给模型：客户写「人员经过」，画面给「人员出现」，也算命中。

    11-24 宏视拿真图打出来的那条就是这一类：``focus_events=["人员经过"]``、
    ``detected_events=["人员出现", …]`` → ``focus_hit`` 为空、归因写「未命中任何重点关注事件」。
    代码臂上这种写法 6 张全灭（0/6），改由模型判之后 6/6，同图连打三次一次不漂，成本 +0~3%。

    这一屏钉的是**换判据之后不能丢的四件事**：依据必须落在画面报告过的事件里；模型漏答的规则
    退回老判据（不能反而把原来会中的判成不中）；替身路径行为不变；对外字段一格不多。
    """

    async def _recognize(self, focus, perception_over=None):
        self.script_vl(_perception_json(**(perception_over or {})))
        body = self.body_of(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img.invalid/x.jpg", "event_id": "rh-" + str(len(focus)),
            "captured_at": "2026-11-24T15:07:26+08:00",
            "config": {"focus_events": focus}}))
        self.assertTrue(body["ok"], body.get("error"))
        return body["data"]

    async def test_model_judged_hit_replaces_string_equality(self) -> None:
        """客户今天那一条：规则「人员经过」、画面「人员出现」，要算命中。"""
        d = await self._recognize(["人员经过"], {
            "detected_events": ["人员出现", "车辆出现"],
            "rule_hits": [{"rule": "人员经过", "kind": "focus", "hit": True,
                           "basis": "人员出现"}]})
        # 回的是**用户自己写的那条**，不是规范词 —— 他配的是什么就看到什么
        self.assertEqual(d["focus_hit"], ["人员经过"])
        self.assertTrue(d["suggest_alarm"])
        self.assertIn("依据：人员出现", d["business_reason"])
        self.assertIn("单帧只判到画面里有没有该主体", d["business_reason"])

    async def test_the_single_frame_caveat_does_not_depend_on_chinese_words(self) -> None:
        """后半句挂在「依据与原话不是同一个词」这个事实上，不挂在方向词表上。

        客户的规则有 24 种语言的写法：拿「经过/停留/徘徊」当触发条件，外语规则一条都点不亮，
        而那 345 字的词表还要乘语种维护。依据和原话是不是同一个词是代码本来就有的判断，
        任何语言都一样成立 —— 这也是宏视否掉码表时给的那个理由。
        """
        d = await self._recognize(["man walking"], {
            "detected_events": ["人员出现"],
            "rule_hits": [{"rule": "man walking", "kind": "focus", "hit": True,
                           "basis": "人员出现"}]})
        self.assertEqual(d["focus_hit"], ["man walking"])
        self.assertIn("单帧只判到画面里有没有该主体", d["business_reason"])

    async def test_basis_outside_detected_events_is_dropped(self) -> None:
        """依据造假必须拦得住：命中的事实依据没在 detected_events 里，就不算命中。"""
        d = await self._recognize(["人员经过"], {
            "detected_events": ["人员出现"],
            "rule_hits": [{"rule": "人员经过", "kind": "focus", "hit": True,
                           "basis": "飞机起飞"}]})
        self.assertEqual(d["focus_hit"], [], "拿画面没报告过的词算了一次命中")
        self.assertIn("未命中任何重点关注事件", d["business_reason"])

    async def test_rule_the_model_skipped_falls_back_to_string(self) -> None:
        """模型漏答一条规则时退回老判据 —— 换判据不能把本来会中的判成不中。"""
        d = await self._recognize(["人员经过", "车辆出现"], {
            "detected_events": ["人员出现", "车辆出现"],
            "rule_hits": [{"rule": "人员经过", "kind": "focus", "hit": True,
                           "basis": "人员出现"}]})
        self.assertEqual(sorted(d["focus_hit"]), ["人员经过", "车辆出现"])

    async def test_stand_in_perception_keeps_the_old_behavior(self) -> None:
        """替身感知没有 rule_hits 这一格：走字符串比对，行为和今天一致。"""
        d = await self._recognize(["人员出现"], {"detected_events": ["人员出现"]})
        self.assertEqual(d["focus_hit"], ["人员出现"])
        self.assertNotIn("依据", d["business_reason"], "全等命中不该多念一句依据")

    async def test_mute_side_uses_the_same_judgment(self) -> None:
        """勿扰侧同一套判据，归因里也写依据 —— 被压掉的那条要说清是按什么压的。"""
        self.script_vl(_perception_json(
            detected_events=["宠物出现", "人员出现"],
            rule_hits=[{"rule": "猫狗走动", "kind": "mute", "hit": True, "basis": "宠物出现"},
                       {"rule": "人员进入", "kind": "focus", "hit": False, "basis": ""}]))
        body = self.body_of(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img.invalid/x.jpg", "event_id": "rh-mute",
            "captured_at": "2026-11-24T15:07:26+08:00",
            "config": {"focus_events": ["人员进入"], "mute_events": ["猫狗走动"]}}))
        d = body["data"]
        self.assertEqual(d["mute_hit"], ["猫狗走动"])
        self.assertEqual(d["focus_hit"], [])
        self.assertFalse(d["suggest_alarm"])
        self.assertIn("依据：宠物出现", d["business_reason"])

    async def test_rule_hits_never_reach_the_outward_payload(self) -> None:
        """这一格是内部判定，不进对外契约。

        同步回执的 ``data`` 是 **23 格 = 17 业务 + 6 计量**（``task_id``/``elapsed_ms``/
        ``queue_pending``/``queue_running``/``throttle``/``usage``），别按 17 去数 ——
        第一版我就是这么写错的，报出来的 23 其实是对的。业务那 17 格由
        ``FLOW_META["output"]`` 声明，``rule_hits`` 不在里面，出口那一步会被挑掉。
        """
        d = await self._recognize(["人员经过"], {
            "detected_events": ["人员出现"],
            "rule_hits": [{"rule": "人员经过", "kind": "focus", "hit": True,
                           "basis": "人员出现"}]})
        self.assertNotIn("rule_hits", d)
        self.assertEqual(len(d), 23, f"对外字段格数变了：{sorted(d)}")
        # 查询口那份只剩业务 17 格，两处加起来才说明「没多塞字段」而不是「数错了一处」
        q = self.body_of(await self.client.get("/api/ai/recognize/rh-1"))["data"]["result"]
        self.assertNotIn("rule_hits", q)
        self.assertEqual(len(q), 17, sorted(q))

    async def _counted(self, focus, n_people, hits_extra=None, targets_extra=None, tag=""):
        """一张「数得清」的回包：n_people 个 base=人 的目标 + 模型给的 count 那格。"""
        tg = [{"label": f"人{i}", "base": "人", "bbox": [0.05 * i, 0.1, 0.05 * i + 0.05, 0.5]}
              for i in range(n_people)]
        tg += targets_extra or []
        # 同一条规则只能答一次：清洗按先到那条收，给两遍会把带 count 的那遍丢掉
        hits = hits_extra or [{"rule": focus[0], "kind": "focus", "hit": True,
                               "basis": "人员出现"}]
        self.script_vl(_perception_json(detected_events=["人员出现"], targets=tg,
                                        rule_hits=hits))
        body = self.body_of(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img.invalid/x.jpg", "event_id": "cnt-" + focus[0] + tag,
            "captured_at": "2026-12-02T10:00:00+08:00",
            "config": {"focus_events": focus}}))
        self.assertTrue(body["ok"], body.get("error"))
        return body["data"]

    async def test_a_count_rule_below_the_threshold_is_not_matched(self) -> None:
        """客户配的是「超过3个人」，画面只数到 2 个 —— 不能报，而且要说清为什么没报。

        12-02 放开「至少 N 个」这一层之后真链路量了一张街景十次：六次画面只有 2~3 个人，
        模型照样回「命中」。**语义交给模型判，算术归代码**：模型只说这条规则讲的是哪一类、
        要几个（``rule_hits[].count``），个数由代码按它标的 ``base`` 数。
        """
        d = await self._counted(["超过3个人出现"], 2, hits_extra=[
            {"rule": "超过3个人出现", "kind": "focus", "hit": True, "basis": "人员出现",
             "count": {"base": "人", "need": 3, "mode": "超过"}}])
        self.assertEqual(d["focus_hit"], [])
        self.assertFalse(d["suggest_alarm"])
        self.assertIn("画面里可见 2 个", d["business_reason"])
        self.assertIn("没达到", d["business_reason"])

    async def test_a_count_rule_that_reaches_the_threshold_is_matched(self) -> None:
        d = await self._counted(["超过3个人出现"], 4, hits_extra=[
            {"rule": "超过3个人出现", "kind": "focus", "hit": True, "basis": "人员出现",
             "count": {"base": "人", "need": 3, "mode": "超过"}}])
        self.assertEqual(d["focus_hit"], ["超过3个人出现"])
        self.assertTrue(d["suggest_alarm"])

    async def test_an_exact_count_rule_does_not_match_when_over(self) -> None:
        """「正好5个人」：6 个人不算命中（12-08 他拍放开这一族）。

        以前 mode 只有「超过 / 至少」两值，等值说法被归成「至少」—— 客户配「正好5个人开会」，
        6 个人时也报，那条规则已经不是他要的那条。归因句要说清是"多了"不是"少了"。
        """
        hit = {"rule": "正好5个人出现", "kind": "focus", "hit": True, "basis": "人员出现",
               "count": {"base": "人", "need": 5, "mode": "正好"}}
        six = await self._counted(["正好5个人出现"], 6, hits_extra=[hit], tag="-6")
        self.assertEqual(six["focus_hit"], [], six["business_reason"])
        self.assertIn("刚好5", six["business_reason"], six["business_reason"])
        self.assertIn("可见 6 个", six["business_reason"], six["business_reason"])
        five = await self._counted(["正好5个人出现"], 5, hits_extra=[hit], tag="-5")
        self.assertEqual(five["focus_hit"], ["正好5个人出现"], five)
        four = await self._counted(["正好5个人出现"], 4, hits_extra=[hit], tag="-4")
        self.assertEqual(four["focus_hit"], [], four["business_reason"])

    async def test_a_missing_count_does_not_invent_a_miss(self) -> None:
        """模型漏给 count 那一格时**不压**：宁可照今天的行为命中，也不凭空多一条不报警。

        这一条钉的是这刀的边界 —— 压错一次就是「客户配了却没报」，比阈值差一个更难看。
        """
        d = await self._counted(["超过3个人出现"], 2)
        self.assertEqual(d["focus_hit"], ["超过3个人出现"])

    async def test_a_class_outside_the_eight_values_is_not_guessed(self) -> None:
        """count.base 填了八个类别之外的说法就不压 —— 认不出类别不替客户猜。"""
        d = await self._counted(["超过3个人出现"], 2, hits_extra=[
            {"rule": "超过3个人出现", "kind": "focus", "hit": True, "basis": "人员出现",
             "count": {"base": "行人", "need": 3, "mode": "超过"}}])
        self.assertEqual(d["focus_hit"], ["超过3个人出现"])

    async def test_a_missing_count_is_said_out_loud(self) -> None:
        """模型漏答 count 那一格时**不压**，但归因要说清「这次没核到个数」。

        为什么不压：漏答时我方手里只剩「写法里有个数」这一条线索，去解析它就得分清那是
        人数、画面序号还是时长，解析错一次就是**客户配了却不报**，比阈值差一个更难看。
        但悄悄退回「只判有没有」也不能接受 —— 客户以为自己配的阈值在生效。
        12-02 他拍的 C：照发，把这一跳说出来。
        """
        d = await self._counted(["超过3个人出现"], 2)      # 只有一条不带 count 的回包
        self.assertEqual(d["focus_hit"], ["超过3个人出现"], "漏答不压：宁可不压也不凭空不报")
        self.assertTrue(d["suggest_alarm"])
        self.assertIn("没数出有几个", d["business_reason"], "这一跳必须让客户看得见")

    async def test_a_rule_without_a_number_says_nothing_about_counts(self) -> None:
        """写法里本来就没数，就不许冒出那句「没核到个数」——那是给阈值规则准备的。"""
        d = await self._counted(["人员出现"], 2)
        self.assertEqual(d["focus_hit"], ["人员出现"])
        self.assertNotIn("没数出有几个", d["business_reason"])

    async def test_a_range_rule_says_which_bound_it_judges(self) -> None:
        """规则写的是区间（「3到5个人」）：按下限判，但要说清判的是哪一头。

        宏视语料 #20 的期望是「有条件能·追问后设（区间要拆成两条规则）」。我方不拆两条、
        也不为它新加一问（一次运行只问一个歧义是 11-26 定的），但**不能什么都不说** ——
        客户会以为「超过 5 个」也算在这条里。
        """
        tg = [{"label": f"人{i}", "base": "人", "bbox": [0.05 * i, 0.1, 0.05 * i + 0.05, 0.5]}
              for i in range(4)]
        self.script_vl(_perception_json(detected_events=["人员出现"], targets=tg,
                                        rule_hits=[{"rule": "3到5个人出现", "kind": "focus",
                                                    "hit": True, "basis": "人员出现",
                                                    "count": {"base": "人", "need": 3,
                                                              "mode": "至少"}}]))
        d = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img.invalid/x.jpg", "event_id": "rng-1",
            "captured_at": "2026-12-02T10:00:00+08:00",
            "config": {"focus_events": ["3到5个人出现"]}}))
        self.assertEqual(d["focus_hit"], ["3到5个人出现"], "下限达到就算命中")
        self.assertIn("按下限判", d["business_reason"])
        self.assertIn("上限这次不管", d["business_reason"])

    async def test_explicit_denial_is_not_overridden_by_string_match(self) -> None:
        """模型明确判「不成立」的那条，不能因为清洗后表里还有项就退回字符串比对。

        这条是上一处改动的反面：清洗把空表整格删掉是对的（替身路径不该多一格），
        但**模型答过、答的是 false** 的那种项必须留在表里 —— 否则画面里恰好有同名标签时，
        老判据会把它的否决翻成命中。
        """
        d = await self._recognize(["人员出现"], {
            "detected_events": ["人员出现"],
            "rule_hits": [{"rule": "人员出现", "kind": "focus", "hit": False, "basis": ""}]})
        self.assertEqual(d["focus_hit"], [], "模型判不成立，却被字符串比对翻成了命中")
        self.assertIn("未命中任何重点关注事件", d["business_reason"])

    async def test_note_is_appended_only_when_rules_exist(self) -> None:
        """没配规则的请求不该多付那段输出：附加句只在真带关注/勿扰时拼进去。"""
        seen = []

        async def spy(system, user, image_url, **kw):
            seen.append(user)
            return _perception_json(detected_events=["人员出现"])

        with mock.patch("common.alarm_core.vl_completion", new=spy):
            await self.client.post("/api/ai/recognize", json={
                "image_url": "http://img.invalid/x.jpg", "event_id": "rh-note-0"})
            await self.client.post("/api/ai/recognize", json={
                "image_url": "http://img.invalid/x.jpg", "event_id": "rh-note-1",
                "config": {"focus_events": ["人员经过"], "mute_events": ["宠物出现"]}})
        self.assertNotIn("rule_hits", seen[0], "没配规则也追加了那段（每条白付输出 token）")
        self.assertIn("rule_hits", seen[1])
        # 原话照抄：这句里出现的必须是用户写的那个词，不是我们归一后的规范说法
        self.assertIn('"人员经过"', seen[1], seen[1][-200:])
        self.assertIn('"宠物出现"', seen[1])
        self.assertIn("静帧", seen[1], "少了那句「单帧判不出方向」的口径，实测会漏判")


class RegionEventMarkerTest(_AlarmBase):
    """事件级区域标识：几何由代码算，归属由模型给，判不了绝不写成区域外。

    宏视 11-25 定的口径是「区域只做关注提示，不做硬性过滤，你们把事件标签和是否落在区域内的
    结果给我们」。今天这个标只在目标上（``targets[].in_region``），事件上没有；而要把事件连到
    目标，代码就得建「人员出现 ↔ 行人」那张表 —— 今天上午刚因为同样的理由否掉过一次。
    所以分工是：模型给「事件 → 目标下标」，代码拿现成的中心点尺子算几何。
    """

    REGIONS = [{"name": "店门口", "bbox": [0.0, 0.2, 0.5, 0.6]}]

    async def _push(self, events, targets, attr, with_regions=True, focus=None,
                    rule_hits=None, tag=""):
        # 开关写成布尔而不是「传 None 表示不传」：第一版用 None 当哨兵，结果 None 又被
        # 当成「用默认区域」，那条本该验证「没配区域不多字段」的用例反而配上了区域。
        cfg = {"focus_events": focus if focus is not None else ["人员出现"]}
        if with_regions:
            cfg["regions"] = self.REGIONS
        self.script_vl(_perception_json(detected_events=events, targets=targets,
                                        **({"event_targets": attr} if attr is not None else {}),
                                        **({"rule_hits": rule_hits} if rule_hits else {})))
        body = self.body_of(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img.invalid/x.jpg",
            # tag 是给「同形状不同目标框」那几条留的：event_id 撞了会命中幂等，
             # 第二条直接返回第一条的结果，测线看着像「判定没变」
            "event_id": "rgn-" + tag + str(abs(hash((str(attr), with_regions, str(focus),
                                               str(rule_hits)))) % 9999),
            "captured_at": "2026-11-25T10:00:00+08:00",
            "config": cfg}))
        self.assertTrue(body["ok"], body.get("error"))
        return body["data"]

    async def test_events_split_by_region_using_target_geometry(self) -> None:
        """人在框内、车在框外 → 两条各归一侧；判据是目标框中心点，不是重叠比例。"""
        d = await self._push(
            ["人员出现", "车辆出现"],
            [{"label": "行人", "bbox": [0.1, 0.3, 0.2, 0.4], "confidence": 0.9},
             {"label": "轿车", "bbox": [0.8, 0.1, 0.95, 0.3], "confidence": 0.9}],
            {"人员出现": [0], "车辆出现": [1]})
        self.assertEqual(d["events_in_region"], ["人员出现"])
        self.assertEqual(d["events_outside_region"], ["车辆出现"])
        rc = d["region_check"]
        self.assertEqual((rc["targets_in"], rc["targets_out"]), (1, 1))
        self.assertFalse(rc["all_outside"])
        # 建议位不因区域改变：推送判定在宏视规则引擎那边（docx §5.4.1）
        self.assertTrue(d["suggest_alarm"])

    async def test_a_region_pressed_hit_also_stops_the_suggestion(self) -> None:
        """绑了块、支撑目标全在块外：命中摘掉之后，**建议位与归因句必须跟着翻**。

        12-03 客户在编排台上照出来的：「店门口」那条约束看着没生效 —— 回包
        ``focus_hit`` 已经空了，``suggest_alarm`` 却还是 true、归因还以「命中重点关注事件」
        开头。根因是顺序：那一刀当时写在建议与归因**之后**（代码注释本来就写着
        「必须在算建议之前」，实现漂了）。现在钉住三件事一起对。
        """
        d = await self._push(
            ["人员出现"],
            [{"label": "行人", "bbox": [0.8, 0.1, 0.95, 0.3], "confidence": 0.9}],
            {"人员出现": [0]},
            focus=[{"label": "人员出现", "regions": ["店门口"]}])
        self.assertEqual(d["focus_hit"], [], "人在块外，命中该被摘掉")
        self.assertFalse(d["suggest_alarm"],
                         "命中摘空了还建议推送 = 屏上两个字段互相打脸")
        self.assertNotIn("命中重点关注事件", d["business_reason"])
        self.assertIn("所以这条没算", d["business_reason"], "要说破是区域这一层把它挡掉的")

    async def test_a_bound_rule_without_geometry_is_not_pressed(self) -> None:
        """绑了块名、但这一帧没带几何块 = 判不了，不许当成「在块外」把命中摘掉。

        接口上这种请求进不来（``rule_region_unknown`` 当场 400），但 ``match`` 也被内部
        路径与测线直接调 —— 判据自己得站得住：把「没依据」当「有依据且为否」，那条规则
        就永远不报了。
        """
        d = core.match(
            {"scene": "商铺/门店", "has_valuable_target": True,
             "detected_events": ["人员出现"],
             "targets": [{"label": "行人", "bbox": [0.8, 0.1, 0.95, 0.3], "confidence": 0.9}],
             "summary": "x", "rationale": "y", "event_targets": {"人员出现": [0]}},
            {"focus_events": [{"label": "人员出现", "regions": ["店门口"]}],
             "mute_events": [], "mute_abstract": False,
             "time_range": None, "region": None, "regions": []})
        self.assertEqual(d["focus_hit"], ["人员出现"], "判不了不该压掉命中")
        self.assertTrue(d["suggest_alarm"])
        self.assertIsNone(d.get("region_check"), "没带几何块时那三格一概不出现")

    async def test_the_selfcheck_row_counts_the_frames_that_never_verified(self) -> None:
        """自检那一行读的就是这三个出口同一份正文：推三条，它要数出三种状态。

        钉的是「静默退化终于有人喊」这件事：``unknown`` 单条不压命中是既定口径，
        但没有汇总的话，模型连续给不出归属就等于约束悄悄没生效。
        """
        from common import selfcheck

        inside = await self._push(
            ["人员出现"], [{"label": "行人", "bbox": [0.1, 0.3, 0.2, 0.4], "confidence": 0.9}],
            {"人员出现": [0]}, focus=[{"label": "人员出现", "regions": ["店门口"]}])
        outside = await self._push(
            ["人员出现"], [{"label": "行人", "bbox": [0.8, 0.1, 0.95, 0.3], "confidence": 0.9}],
            {"人员出现": [0]}, tag="out-",
            focus=[{"label": "人员出现", "regions": ["店门口"]}])
        unknown = await self._push(
            ["人员出现"], [{"label": "行人", "bbox": [0.8, 0.1, 0.95, 0.3], "confidence": 0.9}],
            {}, tag="unk-",
            focus=[{"label": "人员出现", "regions": ["店门口"]}])
        self.assertEqual(inside["focus_hit"], ["人员出现"])
        self.assertEqual(outside["focus_hit"], [])
        self.assertEqual(unknown["focus_hit"], ["人员出现"])

        stat = await selfcheck.region_attribution(limit=50)
        self.assertEqual(stat["bound_rules"], 3, f"三条都该被数到：{stat}")
        self.assertEqual((stat["inside"], stat["outside"], stat["unknown"]), (1, 1, 1))
        self.assertEqual(stat["unknown_pct"], 33.3)
        # 样本少于 10 条不报警：比例在这个量上没有意义
        self.assertFalse(stat["warn"], "三条样本就报警，这一行天天红，等于没有")
        self.assertFalse(stat["meaningful"])

    def test_the_selfcheck_percentage_and_the_warning_line(self) -> None:
        """百分比与报警线是纯函数：窗口、阈值、最小样本量三件事都在这一处判。"""
        from common import selfcheck

        few = selfcheck.summarize(["unknown"] * 2, rows_read=2, window_size=200, threshold=20)
        self.assertEqual(few["unknown_pct"], 100.0)
        self.assertFalse(few["warn"], "样本没到最小量就别报")
        many = selfcheck.summarize(["unknown"] * 3 + ["inside"] * 7,
                                   rows_read=10, window_size=200, threshold=20)
        self.assertEqual(many["unknown_pct"], 30.0)
        self.assertTrue(many["warn"])
        self.assertTrue(many["meaningful"])
        edge = selfcheck.summarize(["unknown"] * 2 + ["inside"] * 8,
                                   rows_read=10, window_size=200, threshold=20)
        self.assertEqual(edge["unknown_pct"], 20.0)
        self.assertFalse(edge["warn"], "正好压线不算超线")

    async def test_a_global_writing_wins_over_a_bound_one_in_the_same_request(self) -> None:
        """入参清洗层不许把「全局那条」整条丢掉（12-03，与 rule_regions 同一条判据）。

        这一层原来是 dict 推导式 ``{lab: regs ... if lab and regs}`` —— 空 regions 那条
        直接被过滤掉，于是 ``["人员出现", {"label":"人员出现","regions":["店门口"]}]``
        当场收窄成「只在店门口算」：人在人行道就不报，而客户明明写了一条不分区域的。
        """
        d = await self._push(
            ["人员出现"],
            [{"label": "行人", "bbox": [0.8, 0.1, 0.95, 0.3], "confidence": 0.9}],
            {"人员出现": [0]},
            focus=["人员出现", {"label": "人员出现", "regions": ["店门口"]}])
        self.assertEqual(d["focus_hit"], ["人员出现"],
                         "全局那条被清洗吞了，约束被悄悄收窄成只算店门口")
        self.assertTrue(d["suggest_alarm"])

    async def test_the_region_gate_follows_the_semantic_basis_not_the_wording(self) -> None:
        """客户写「人员经过」、画面报「人员出现」时，区域那一刀查的是**画面那个词**。

        ``event_targets`` 的键是模型自己报的事件写法；拿客户原话去查永远查不到，于是每条
        绑了块的规则都被判成「判不了」而留着 —— 屏上就是「我明明限定在店门口了，人行道
        上的人照样报」。12-03 客户在编排台上照出来的正是这一条（比顺序那个更隐蔽）。
        """
        d = await self._push(
            ["人员出现"],
            [{"label": "行人", "bbox": [0.8, 0.1, 0.95, 0.3], "confidence": 0.9}],
            {"人员出现": [0]},
            focus=[{"label": "人员经过", "regions": ["店门口"]}],
            rule_hits=[{"rule": "人员经过", "kind": "focus", "hit": True,
                        "basis": "人员出现"}])
        self.assertEqual(d["focus_hit"], [], "换了说法就不压了？归属查的是画面那个词")
        self.assertFalse(d["suggest_alarm"], "命中摘空了，建议位必须跟着翻")
        self.assertIn("所以这条没算", d["business_reason"])
        self.assertEqual(d["region_check"]["rule_regions"]["focus"], {"人员经过": "outside"})

    async def test_unattributed_event_is_never_reported_as_outside(self) -> None:
        """模型没给归属的那条：两个列表都不出现 = 判不了，不许写成「区域外」。

        写成区域外，下游就会拿它去压推送 —— 那是把没依据的当成有依据，比少给一个结论严重得多。
        """
        d = await self._push(
            ["人员出现"],
            [{"label": "行人", "bbox": [0.1, 0.3, 0.2, 0.4], "confidence": 0.9}], {})
        self.assertEqual(d["events_in_region"], [])
        self.assertEqual(d["events_outside_region"], [])
        self.assertEqual(d["region_check"]["events_unknown"], ["人员出现"])

    async def test_bad_attribution_is_dropped_not_trusted(self) -> None:
        """假事件名、越界下标都得当场剔掉：留一个就会凭空多出一条没报告过的结论。"""
        d = await self._push(
            ["人员出现"],
            [{"label": "行人", "bbox": [0.1, 0.3, 0.2, 0.4], "confidence": 0.9}],
            {"人员消失": [0], "人员出现": [7]})
        self.assertEqual(d["events_in_region"], [], "假事件或越界下标被当成依据用了")
        self.assertEqual(d["events_outside_region"], [])
        self.assertEqual(d["region_check"]["events_unknown"], ["人员出现"])

    async def test_no_regions_means_no_new_fields(self) -> None:
        """没带 config.regions：这三格一概不出现，老调用方读到的字段集合一格不变。

        这也是成本闸 —— 那笔多出来的输出只在真带区域的请求上付。
        """
        d = await self._push(["人员出现"],
                             [{"label": "行人", "bbox": [0.1, 0.3, 0.2, 0.4], "confidence": 0.9}],
                             {"人员出现": [0]}, with_regions=False)
        for key in ("region_check", "events_in_region", "events_outside_region",
                    "standard_events", "custom_events"):
            self.assertNotIn(key, d, f"没配区域还是多出了 {key}")
        for key in ("targets", "focus_hit", "business_reason"):
            self.assertIn(key, d, key)

    async def test_note_is_appended_only_when_regions_exist(self) -> None:
        """区域归属那段附加句只在带区域时拼进去 —— 没配区域的请求不该多付输出。"""
        seen = []

        async def spy(system, user, image_url, **kw):
            seen.append(user)
            return _perception_json(detected_events=["人员出现"])

        with mock.patch("common.alarm_core.vl_completion", new=spy):
            for regions in (None, self.REGIONS):
                cfg = {"focus_events": ["人员出现"]}
                if regions:
                    cfg["regions"] = regions
                await self.client.post("/api/ai/recognize", json={
                    "image_url": "http://img.invalid/x.jpg",
                    "event_id": "rgn-note-" + str(len(seen)), "config": cfg})
        self.assertNotIn("event_targets", seen[0], "没配区域也追加了归属那段")
        self.assertIn("event_targets", seen[1])
        self.assertIn("店门口", seen[1], "区域名字没传给模型")
        # 几何结论明确不要模型说：它 11-25 实测三次全答空，硬要只会污染
        self.assertIn("你不要输出任何区域结论", seen[1])


class ConfigGateTest(_AlarmBase):
    """``config`` 的每一格在**花钱之前**过尺子；不合规回 400，不许静默削掉。

    改造前实测到的三条洞，各钉一条正向（拒）+ 一条反向（合规值必须照过）：

    * 关注/勿扰里的陌生标签被 :func:`common.alarm_core.match` 悄悄削掉，削完这格变空，接着走
      「未配置关注事件，画面存在有效目标」= 见谁都推，报文上一个字都看不出来。
      11-23 下午的结论是**根因在清单当值域**，所以这里改成：新标签照收照命中
      （:meth:`test_new_labels_are_accepted_and_actually_match`），只有没法比对的写法才拒；
    * ``8:00`` 这种一位小时让按字符串比的窗判反（夜窗少一半、白天窗变成夜窗）；
    * 坏掉的区域框（x1≥x2、负数、超 1000）要到 ``match_rules`` 才拒 —— 图已经看完了，
      一条报警就是**一次**视觉调用（11-23 起整张拼接图按一张算，双目三目都不切），所以这一格
      的代价是固定的：拦在登记前比跑完再说便宜，跑完再说要白烧一次调用。
    """

    async def test_new_labels_are_accepted_and_actually_match(self) -> None:
        """11-23 起事件标签不再比清单：宏视新设的「火焰出现」要存得下、也命中得了。

        改造前这里回 400（清单外），可同一批标签我们在识别结果里照样发得出去 ——
        自己跟自己不一致。现在拒的只剩写法没法比对的那几种（见下一条）。
        """
        vl = self.script_vl(_perception_json(detected_events=["火焰出现", "烟雾出现"]))
        ok = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/gate1.jpg", "event_id": "ev-gate-open",
            "config": {"focus_events": ["火焰出现"]}}))
        self.assertEqual(ok["detected_events"], ["火焰出现", "烟雾出现"])
        self.assertEqual(ok["focus_hit"], ["火焰出现"])
        self.assertNotIn("dropped_events", ok, "新标签照收，也不再需要一格来解释「谁被削了」")
        self.assertTrue(ok["suggest_alarm"])
        self.assertEqual(vl.n, 1)

    async def test_unusable_label_shapes_are_refused_before_any_call(self) -> None:
        """形状闸门：空项、非字符串、超过 ``EVENT_LABEL_MAX_CHARS`` 字的写法才拒。

        「不限清单」不等于「怎么写都行」：一个 30 字的句子当标签，比对必然对不上，
        还会原样进提示词。所以这一格从「比清单」换成「比形状」，拦的仍是登记之前。
        """
        vl = self.script_vl(_perception_json())
        long_ = "这句话太长已经没法当事件标签比对了宏视自己也不会这么填"
        for i, label in enumerate(("", "   ", long_, 123)):
            resp = await self.client.post("/api/ai/recognize", json={
                "image_url": "http://img/gate2.jpg", "event_id": f"ev-gate-shape-{i}",
                "config": {"focus_events": [label]}})
            self.assertEqual(resp.status_code, 400, f"{label!r} 竟然收了：{resp.text}")
            self.assertEqual(resp.json()["code"], ec.FIELD_MISSING)
        self.assertEqual(vl.n, 0, "拦在登记之前，一次视觉调用都不该打")

        # 反向：写法不规范（首尾空白、重复一项）是补正不是拒
        ok = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/gate3.jpg", "event_id": "ev-gate-space",
            "config": {"focus_events": ["人员进入 ", "人员进入"]}}))
        self.assertEqual(ok["focus_hit"], ["人员进入"])
        self.assertTrue(ok["suggest_alarm"])

    async def test_environment_words_need_no_back_door(self) -> None:
        """「镜头起雾」「树叶晃动」今天直接就是合法标签，原来那条环境类例外后门跟着值域一起删。

        ``mute_abstract`` 那个勾选照旧认（老配置和替身剧本只有事件名、没勾过），
        :func:`common.alarm_core.is_abstract_mute` 也仍按关键词表归因 —— 但那是在解释
        「为什么这条不推」，不再决定「这个词能不能进规则」。
        """
        self.script_vl(_perception_json(detected_events=["人员进入"]))
        ok = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/gate4.jpg", "event_id": "ev-gate-mute-env",
            "config": {"focus_events": ["人员进入"], "mute_events": ["镜头起雾"]}}))
        self.assertEqual(ok["mute_hit"], [],
                         "环境类词不进 mute_hit：它只解释空画面，不压真实目标")
        self.assertTrue(ok["suggest_alarm"])

        # 勿扰命中本身照旧算得出来（这条以前要靠关键词后门才进得了 mute_cfg）
        self.script_vl(_perception_json(detected_events=["树叶晃动"]))
        again = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/gate5.jpg", "event_id": "ev-gate-mute-hit",
            "config": {"mute_events": ["树叶晃动"]}}))
        self.assertEqual(again["mute_hit"], ["树叶晃动"])
        self.assertFalse(again["suggest_alarm"])

    async def test_frame_layout_is_taken_in_but_not_acting(self) -> None:
        """``frame_layout`` 照收不切：3×3 也不再拒，一条报警就是一次视觉调用。

        11-23 宏视定的口径是「整张拼接图按一张图算」，双目三目四目都不拆。这一格既然不
        做事，就既不能按它切图、也不能因为它拒单 —— 以前 "3×3" 会在登记前 400（说「一条
        报警要打 9 次」），那句话现在自己就不成立了。
        """
        vl = self.script_vl(_perception_json(detected_events=["人员进入"]))
        for grid in ({"rows": 2, "cols": 1}, {"rows": 3, "cols": 3}):
            data = self.data(await self.client.post("/api/ai/recognize", json={
                "image_url": "http://img/whole.jpg", "event_id": f"ev-grid-{grid['rows']}x{grid['cols']}",
                "frame_layout": grid, "config": {"focus_events": ["人员进入"]}}))
            self.assertTrue(data["suggest_alarm"], grid)
        self.assertEqual(vl.n, 2, "两种布局各一次；切片的时代已经过去了")

    async def test_one_digit_hour_is_padded_then_actually_judged(self) -> None:
        """夜窗写成 ``22:00~8:00``：补零后按跨天窗判，凌晨算窗内。

        改造前这一条回 ``False``（凌晨被排除在夜窗之外）—— 少一个前导 0 不是难看，是漏报。
        """
        self.script_vl(_perception_json(detected_events=["车辆出现"]))
        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/gate5.jpg", "event_id": "ev-gate-hour",
            "captured_at": "2026-11-23T03:00:00",
            "config": {"focus_events": ["人员进入"],
                       "time_range": {"start": "22:00", "end": "8:00"}}}))
        self.assertTrue(data["time_in_range"], data["business_reason"])

    async def test_a_window_that_is_not_a_clock_is_refused(self) -> None:
        vl = self.script_vl(_perception_json(detected_events=["车辆出现"]))
        resp = await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/gate6.jpg", "event_id": "ev-gate-clock",
            "config": {"focus_events": ["人员进入"],
                       "time_range": {"start": "25:00", "end": "08:00"}}})
        self.assertEqual(resp.status_code, 400, resp.text)
        self.assertIn("HH:MM", resp.json()["error"])
        self.assertEqual(vl.n, 0)

        # 反向：一位小时放行且当白天窗用（12:00 在窗内、凌晨不在 —— 见 :class:`RuleRulerTest`）
        ok = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/gate7.jpg", "event_id": "ev-gate-clock-ok",
            "captured_at": "2026-11-23T12:00:00",
            "config": {"focus_events": ["人员进入"],
                       "time_range": {"start": "8:00", "end": "18:00"}}}))
        self.assertTrue(ok["time_in_range"], ok["business_reason"])
        self.assertEqual(vl.n, 1)

    async def test_broken_region_box_is_refused_before_the_image_is_read(self) -> None:
        """坏框在 400 就拦：以前只查「是不是四个数」，x1≥x2 要等视觉调用打完才拒。"""
        vl = self.script_vl(_perception_json())
        for i, box in enumerate([[0.5, 0.5, 0.2, 0.9], [-0.1, 0.0, 0.5, 0.5],
                                 [0, 0, 1500, 1500], [0.2, 0.1, 0.8, 0.1]]):
            resp = await self.client.post("/api/ai/recognize", json={
                "image_url": "http://img/gate8.jpg", "event_id": f"ev-gate-box-{i}",
                "config": {"focus_events": ["人员进入"],
                           "regions": [{"name": "门口", "bbox": box}]}})
            self.assertEqual(resp.status_code, 400, f"{box} 竟然收了：{resp.text}")
            self.assertIn("x1<x2", resp.json()["error"])
        self.assertEqual(vl.n, 0)

        # 反向：写成 0~1000 那种数不再被「照收并换算」，而是当场拒
        bad = await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/gate9.jpg", "event_id": "ev-gate-box-bad",
            "config": {"focus_events": ["人员进入"],
                       "regions": [{"name": "门口", "bbox": [0, 0, 500, 500]}]}})
        self.assertEqual(bad.status_code, 400, bad.text[:160])

    async def test_the_region_count_limit_is_one_number_for_both_sides(self) -> None:
        """区域块数上限只有一处定义：接口入参和模型生成候选吃的是同一个 :data:`REGION_LIMIT`。

        以前接口收 8 块、模型切 6 块，对客文档只能写其中一个数。
        """
        self.script_vl(_perception_json())
        box = [0.0, 0.0, 0.4, 0.4]
        full = [{"name": f"区{i}", "bbox": box} for i in range(1, core.REGION_LIMIT + 1)]
        ok = await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/gate10.jpg", "event_id": "ev-gate-limit",
            "config": {"focus_events": ["人员进入"], "regions": full}})
        self.assertEqual(ok.status_code, 200, f"{core.REGION_LIMIT} 块该收：{ok.text}")

        over = await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/gate11.jpg", "event_id": "ev-gate-over",
            "config": {"regions": full + [{"name": "多一块", "bbox": box}]}})
        self.assertEqual(over.status_code, 400, over.text)
        self.assertIn("regions", over.json()["error"])

    async def test_more_than_twenty_rules_is_refused_instead_of_quietly_cut(self) -> None:
        """一条规则里超 20 项：当场拒，不再静默截断。

        12-02 之前是 21 项回 200、只留前 20 项、不带提示；而同一份入参里 regions 超 8 块
        和盯查对象超上限都是 400。三种超限两种硬拒一种静默，客户无从知道自己少配了一条规则。
        反向那条同样要紧：正好 20 项必须照收，别把闸门改成 19。
        """
        vl = self.script_vl(_perception_json(detected_events=["人员出现"]))
        over = await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/gate20.jpg", "event_id": "ev-gate-21",
            "config": {"focus_events": [f"目标{i}出现" for i in range(21)]}})
        self.assertEqual(over.status_code, 400, over.text[:200])
        self.assertEqual(over.json()["code"], ec.FIELD_MISSING)
        self.assertIn("20", str(over.json()["error"]))
        self.assertNotIn("{", str(over.json()["error"]),
                         "槽位没填上就把花括号发给客户了 —— 这句是给人照着改的，不是模板")
        self.assertEqual(vl.n, 0, "超条数在登记前就该拦下，一次模型都不许打")

        fit = await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/gate20.jpg", "event_id": "ev-gate-20",
            "config": {"focus_events": [f"目标{i}出现" for i in range(20)]}})
        self.assertEqual(fit.status_code, 200, f"正好 20 项该收：{fit.text[:160]}")

    async def test_watch_objects_over_the_limit_names_the_count_not_the_shape(self) -> None:
        """盯查对象超上限要报「条数超了」，不能报「写法不合约定」。

        这一条是量出来的：以前 ``watch_limit`` 那支拿的是**截断之后**的条数比上限，
        永远走不到 —— 25 样报的是「汉字不超过 12 个字」，客户会去改写法而不是删条数。
        """
        self.script_vl(_perception_json())
        resp = await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/gate22.jpg", "event_id": "ev-gate-watch",
            "config": {"focus_events": ["人员出现"],
                       "watch_objects": [f"对象{i}" for i in range(25)]}})
        self.assertEqual(resp.status_code, 400, resp.text[:200])
        err = str(resp.json()["error"])
        self.assertIn("watch_objects 一次最多点 20 样", err, err)
        self.assertNotIn("汉字不超过", err, "报错了方向：这条超的是条数，不是写法")

    async def test_the_400_sentence_follows_the_request_language(self) -> None:
        """入参写错那一句跟着 ``lang`` 走：英文屏不该夹一句中文报错。

        三条一起钉，缺一条就是半吊子：**不带 lang 时逐字节是今天那句中文**（老调用方
        一行不用改）、``lang=en`` 时是英文那句、而 ``code`` / 状态码 / 信封键集两种语言下
        完全一样 —— 语言只是给人看的那一半，分支条件从来不是文案。
        表里没有的自定义校验仍回中文那句：编一句没人校对过的英文是拔高。
        """
        self.script_vl(_perception_json())
        body = {"image_url": "http://img/gate23.jpg", "event_id": "ev-gate-lang",
                "config": {"focus_events": ["人员出现"],
                           "time_range": {"start": "25:00", "end": "08:00"}}}
        zh = (await self.client.post("/api/ai/recognize", json=body)).json()
        self.assertEqual(zh["error"][:8], "入参不符合约定：", zh["error"])
        self.assertIn("不合约定", zh["error"])

        en_body = dict(body, event_id="ev-gate-lang-en", lang="en")
        en = (await self.client.post("/api/ai/recognize", json=en_body)).json()
        self.assertEqual(en["error"][:15], "Invalid input: ", en["error"])
        self.assertNotIn("字段", en["error"], "英文报文里不许冒出一句中文")
        self.assertIn("HH:MM", en["error"], "规则本身要说清，不能只剩「类型不对」")

        # 同一类错在两种语言下：码、状态码、信封键集一个字都不能差
        self.assertEqual(zh["code"], en["code"])
        self.assertEqual(set(zh), set(en))

        # 英文句子没带 lang：与业务屏同一把尺子，看这句话本身写的是什么文字。
        # 这里用「超字数上限」那一种错，是因为它两种语言都要报同一句话（message 本身是合法的）。
        long_en = {"message": "alert me when a person enters the shop " * 8,
                   "session_id": "sess-lang-text"}
        got = (await self.client.post("/api/ai/intent", json=long_en)).json()
        self.assertIn("Invalid input: ", str(got.get("error") or ""), got.get("error"))
        self.assertNotIn("字段", str(got.get("error") or ""))

    async def test_region_hint_is_capped_because_it_reaches_the_prompt(self) -> None:
        """``region`` 那句提示整段进视觉提示词，字数上限必须在接口上，不能只在文档里。

        上限与配置口共用 :data:`common.alarm_core.REGION_HINT_MAX_CHARS`（见
        :meth:`RuleRulerTest.test_the_rule_the_config_api_emits_fits_the_recognize_gate`）：
        接口一交出的规则必须一定能进接口二。
        """
        lim = core.REGION_HINT_MAX_CHARS
        vl = self.script_vl(_perception_json())
        resp = await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/gate12.jpg", "event_id": "ev-gate-region",
            "config": {"focus_events": ["人员进入"], "region": "门" * (lim + 1)}})
        self.assertEqual(resp.status_code, 400, resp.text)
        self.assertIn(str(lim), resp.json()["error"])
        self.assertEqual(vl.n, 0)
        self.assertEqual((await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/gate13.jpg", "event_id": "ev-gate-region-ok",
            "config": {"focus_events": ["人员进入"], "region": "门" * lim}})).status_code, 200)

    async def test_a_change_at_the_confirm_screen_re_runs_instead_of_saving_stale(self) -> None:
        """确认屏上的一句「改规则」= 带着上一份草稿重跑一轮，不是按确认。

        改造前这里存下的是**改动前**的草稿并回 ``saved``（实测「把时间段改成全天」「先不保存」
        四句全 saved=True）。现在三件事都要成立：新草稿进得了模型、旧挂起行取消、下一句确认
        存的是改完那一份。
        """
        self.script_chat(_intent_json())
        first = self.data(await self.client.post("/api/ai/intent", json={
            "message": "晚上10点以后有人进店提醒我", "session_id": "sess-amend"}))
        self.assertEqual(first["status"], "pending_confirm")

        chat = self.script_chat(_intent_json(time_range={"start": "00:00", "end": "23:59"},
                                             summary="全天有人进店就提醒"))
        second = self.data(await self.client.post("/api/ai/intent", json={
            "message": "把时间段改成全天", "session_id": "sess-amend"}))
        self.assertNotEqual(second["task_id"], first["task_id"], "改规则是新一轮，不是同一条任务")
        self.assertEqual(second["status"], "pending_confirm", "改完回到确认屏，而不是 saved")
        # 「全天」= 没有限定，不是存一个 00:00~23:59 的伪窗（判据与理由见 norm_window）：
        # 伪窗在判定上与没填等价，却会在下一轮冒充"客户说过时间"，把时段那一问顶掉
        self.assertIsNone(second["config"].get("time_range"),
                          "客户说改成全天，存下来还带着一个整窗")
        self.assertIn("全天", second["confirm_text"], "确认屏念的得是「全天」这句人话")
        # 没重说的部分跟着草稿走：事件、场景一个都不掉
        self.assertEqual(second["config"]["focus_events"], ["人员进入"])
        self.assertEqual(second["config"]["scene"], "商铺/门店")
        # 交给模型的是「当前草稿 + 刚问的那句确认 + 这一句修改」，不是凭空一句
        # 看第一趟：第二趟是那份只问「这句新提到哪些事件」的小正文，本来就不带草稿
        system, user = chat.calls[0][0]
        self.assertIn("把时间段改成全天", user)
        self.assertIn("人员进入", system, "上一份草稿得跟着进提示词，否则改完事件就掉了")
        self.assertEqual(chat.n, 3, "改一句重跑意图理解（段1 + 段2）+ 一次事件补抽")
        # 旧那条挂起行留着，之后一次点击就会把过期草稿存回去
        self.assertEqual((await task_repo.get(first["task_id"])).status, task_db.CANCELED)

        third = self.data(await self.client.post("/api/ai/intent", json={
            "message": "确认", "action": "confirm", "session_id": "sess-amend"}))
        self.assertEqual(third["status"], "saved")
        self.assertEqual(third["config"], second["config"])

    async def test_a_failed_change_keeps_the_pending_rule_visible(self) -> None:
        """改不动不能顺手把待确认那份抹平：``config`` 回的还是刚才的配置，不是空草稿。"""
        self.script_chat(_intent_json())
        first = self.data(await self.client.post("/api/ai/intent", json={
            "message": "晚上10点以后有人进店提醒我", "session_id": "sess-amend2"}))
        self.script_chat(_intent_json(understood=False, supported=False,
                                      unsupported_reason="这个需求做不到"))
        body = self.body_of(await self.client.post("/api/ai/intent", json={
            "message": "把摸鱼的人提醒我", "session_id": "sess-amend2"}))
        self.assertEqual(body["data"]["status"], "unsupported")
        self.assertEqual(body["data"]["config"]["focus_events"], ["人员进入"])
        self.assertEqual(tr_of(body["data"]["config"]),
                         {"start": "22:00", "end": "08:00", "cross_day": True})

    async def test_confirm_step_only_lists_two_answers(self) -> None:
        """确认步骤自己也得有白名单：``/api/ai/intent`` 之外的入口（看板直投、老客户端）走的就是它。"""
        from flows.alarm_config import steps as cfg_steps
        from flows.engine import FlowSuspend

        draft = {"scene": "商铺/门店", "focus_events": ["人员进入"],
                 "mute_events": ["宠物出现"], "mute_abstract": False,
                 "time_range": {"start": "22:00", "end": "08:00"}, "region": None}
        base = {"clarify_time": {"draft": draft}, "lang": ""}

        async def call(decision):
            return await cfg_steps.confirm_save(dict(base, __decision__=decision))

        for word in ("确认", "确认保存", "approve", "OK", "Yes"):
            out = await call(word)
            self.assertTrue(out.ok and out.data["saved"], f"{word} 该存下来：{out.error}")

        for word in ("驳回", "取消", "先不保存", "NO"):
            out = await call(word)
            self.assertFalse(out.ok, f"{word} 不该存")
            self.assertEqual(ec.split(out.error)[0], ec.CANCELED, out.error)

        # 两边都不在名单上：不存，把话问回去，一次模型都不打
        with self.assertRaises(FlowSuspend) as box:
            await call("把时间段改成全天")
        self.assertIn("确认", str(box.exception))
        self.assertEqual(box.exception.options, ["确认", "驳回"])


class RuleRulerTest(unittest.TestCase):
    """那把尺子本身钉死：补零、拒绝、矛盾提示、勿扰那侧的例外。

    上面几条接口测线管的是接线（拦在哪一步、打不打模型），这几条管的是判定值 ——
    同一条规则在接口上和纯函数上必须得到同一个结论，否则改一处就漂一处。
    """

    def test_alias_table_fills_only_when_no_clock_is_given(self) -> None:
        """代称表 15 项按宏视那张表逐条钉：能填的填对，填不了的要说清为什么填不了。"""
        for word, s, e in (("白天", "08:00", "18:00"), ("凌晨", "00:00", "06:00"),
                           ("晚上", "18:00", "22:00"), ("夜里", "22:00", "06:00"),
                           ("深夜", "22:00", "06:00"), ("早上", "06:00", "09:00"),
                           ("大清早", "05:00", "08:00"), ("傍晚", "17:00", "19:00"),
                           ("上班时间", "09:00", "18:00"), ("下班以后", "18:00", "09:00"),
                           ("打烊后", "22:00", "08:00"), ("开门前", "00:00", "08:00"),
                           # 「半夜」是 12-09 回扫真句子补的一行（窗照抄夜里/深夜）
                           ("半夜", "22:00", "06:00")):
            tr, got, _ = core.alias_tr(f"{word}有人进院子就提醒")
            self.assertEqual(got, word)
            self.assertEqual(tr, {"start": s, "end": e}, word)
        # 句子里有钟点 → 绝不套（用户的说法优先）
        self.assertIsNone(core.alias_tr("晚上10点后有人进院子就提醒")[0])
        self.assertIsNone(core.alias_tr("19:30以后有人进院子就提醒")[0])
        # 中文数字写的钟点同样算「客户自己说了」：12-07 宏视那句「只在周末的晚上十点以后
        # 有人通知我」被「晚上」那张表盖成 18:00~22:00，比客户要的 22:00 起早了两小时
        for s in ("晚上十点以后有人进院子就提醒", "下午三点到五点有人进店提醒我",
                  "只在周末的晚上十点以后有人通知我"):
            self.assertIsNone(core.alias_tr(s)[0], s)
        # 已知代价（方向安全，故不补排除表）：「大一点」那种非钟点也会挡住默认表，
        # 代价只是那一句多问一次时段，而不是填出一个客户没说的窗
        self.assertIsNone(core.alias_tr("晚上声音大一点再提醒我")[0])
        # 星期几这一类装不进「两个钟点」这一格：认出来了，但不填
        tr, word, _ = core.alias_tr("周末有人靠近店铺告诉我")
        self.assertIsNone(tr)
        self.assertEqual(word, "周末")
        # 没提代称就什么都没有，note 也不会被发出去
        self.assertEqual(core.alias_tr("有人进店就提醒我"), (None, "", ""))

    def test_a_negated_alias_is_never_filled(self) -> None:
        """代称后面跟着否定词时一律不填 —— 那一段是用户要**排除**的，不是要盯的。

        实测这条不是假想：「白天不用管，其他时间都要报」模型自己给的是 ``time_range=null``
        （没乱猜），而我方查表会填成 08:00~18:00，等于把「白天不推、其余都推」做成
        「只推白天」。反过来「夜里再有动静再报」里夜里后面没有否定线索，该填的照填。
        """
        for s in ("白天不用管，其他时间都要报", "打烊后别提醒我", "凌晨那阵不要报",
                  "晚上有人进店就别推"):
            self.assertEqual(core.alias_tr(s), (None, "", ""), s)
        # 同一个代称，没被否定跟着就照填
        self.assertEqual(core.alias_tr("白天有人进店就提醒我")[1], "白天")
        self.assertEqual(core.alias_tr("夜里有人进院子就提醒我")[0],
                         {"start": "22:00", "end": "06:00"})

    def test_a_negated_window_becomes_the_complement(self) -> None:
        """「8-10不要提醒」要设的是这段时间**之外** —— 补集由程序算，不交给模型。

        上面那条测线只做到「不填」，那是半件事：不填之后模型给什么就用什么，而 11-24 实测
        模型给的是 ``08:00~10:00`` —— 用户要静音的两小时变成只在那两小时打搅他。所以这里
        取补集，并且 ``negated_note`` 必须跟着出去（这一跳是我方做的，不说等于偷偷翻了面）。

        三种判不准的情况一律不填、交回追问：两个及以上被排除的时段、排除的是全天、
        两个钟点写成同一个。补集算错比不填更坏，因为用户看不出。
        """
        cases = {
            # 句子: (期望补集, 期望念出来的那段话)
            "8-10不要提醒": ({"start": "10:00", "end": "08:00"}, "8-10"),
            "8:00至10:00别吵": ({"start": "10:00", "end": "08:00"}, "8:00至10:00"),
            "晚上8点到10点不要提醒": ({"start": "10:00", "end": "20:00"}, "晚上8点到10点"),
            # 「下午/晚上 + 小于 12 的点」要抬 12 小时；夜里/凌晨的 12 点是半夜，不是中午
            "夜里12点到早上6点不要报": ({"start": "06:00", "end": "00:00"}, "夜里12点到早上6点"),
            # 代称被否定跟着：默认窗来自宏视那张表，补集同样是查表算
            "白天不用管，其他时间都要报": ({"start": "18:00", "end": "08:00"}, "白天"),
            "晚上不要提醒": ({"start": "22:00", "end": "18:00"}, "晚上"),
            # 12-01 客户在 H5 上撞的两种写法：排除线索在钟点**前面**或紧跟「以外」。
            # 原来这组只看钟点后面八个字，「除了」在头里 → 时段被判成没说，回一句
            # 「是否需要设置特定时间段」，用户刚说过的话等于白说。
            "除了9点到18点，其他时候有人就提醒": ({"start": "18:00", "end": "09:00"}, "9点到18点"),
            "除9点到18点，别的时间有人提醒我": ({"start": "18:00", "end": "09:00"}, "9点到18点"),
            "9点到18点以外的时间有人提醒": ({"start": "18:00", "end": "09:00"}, "9点到18点"),
            "除了白天，其他时候有人提醒我": ({"start": "18:00", "end": "08:00"}, "白天"),
        }
        for s, (want, word) in cases.items():
            got = core.negated_window(s)
            self.assertEqual((got[0], got[1]), (want, word), s)
            self.assertEqual(got[2], "", s)
            self.assertIn("取反", core.negated_note(word, want), s)
        # 正向的句子一律不动：否定线索之前已经出现「提醒」，那句否定归后半句
        self.assertEqual(core.negated_window("8点-10点提醒我")[:2], (None, ""))
        self.assertEqual(core.negated_window("8-10提醒，晚上不要")[1], "晚上")
        # 「其他时间都不要提醒」里被排除的是**别的时间**，8-10 正是用户要推的那段：
        # 这一句取反就是把意思整个翻面，比不填更坏（用户看不出）。
        self.assertEqual(core.negated_window("8点到10点其他时间都不要提醒")[:2], (None, ""))
        self.assertEqual(core.negated_window("9点到18点，其他时候不要提醒")[:2], (None, ""))
        # 「删除/去除」里那个「除」不是排除时段，别被单字判据骗进去
        self.assertEqual(core.negated_window("删除9点到18点的提醒")[:2], (None, ""))
        # 12-07 客户原话照出来的第三种"看着像排除"：否定词离钟点只有四个字，
        # 但它管的是后面那个**对象**（宠物），不是这段时间。旧判据只看八个字内有没有「不要」，
        # 于是「14到19点，不要监控宠物」被翻成「当天 19:00 至次日 14:00」——
        # 客户要的下午窗变成了夜里到下午，而屏上那句取反说明看着还挺讲道理。
        for s in ("广场有人出现提醒我，14到19点，不要监控宠物，你直接去掉监控宠物",
                  "14到19点不要管宠物", "有人出现就提醒，14到19点，别监控车"):
            self.assertEqual(core.negated_window(s)[:2], (None, ""), s)
        # 但「不要」后面跟的是通知类说法，或干脆没宾语，仍算排除这段时间
        for s, want in (("14到19点，不要提醒", {"start": "19:00", "end": "14:00"}),
                        ("8点到10点不用管", {"start": "10:00", "end": "08:00"})):
            self.assertEqual(core.negated_window(s)[0], want, s)
        # 判不准的三种：多段 / 全天 / 两点相同
        self.assertEqual(core.negated_window("8点到10点不要提醒，14点到16点也不要提醒")[2], "多段")
        self.assertEqual(core.negated_window("00:00到24:00不要提醒")[2], "全天")
        self.assertEqual(core.negated_window("8点到8点不要提醒")[2], "同点")

    def test_capability_questions_are_told_apart_from_rules(self) -> None:
        """问句只答不存 —— 判据必须能把「能看到吗」和「能看到就提醒我」分开。"""
        for q in ("货架下面有人能看到吗", "全景里能看清脸吗", "这根柱子后面拍得到吗",
                  "门口有几个人？", "门是不是开着"):
            self.assertTrue(core.is_capability_question(q), q)
        # 「是不是陌生人」不在上面那一列了（12-10 他对着「是不是小偷」定的：
        # 问身份不是问视野，回一段"看不看得到"就是答非所问）。它落回抽取那一路，
        # 由"身份/意图判不了"那一族给联想替代。
        # 只钉这一条：它不再被零调用的能力说明兜住。往后归哪一族由模型判
        # （「陌生人」不在主观族词根里，硬加字表就是替模型下结论——12-10 定过的分工）
        self.assertFalse(core.is_capability_question("是不是陌生人"))
        for a in ("有人进店就提醒我", "能看到有人就提醒我，好吗", "货架下面有人就别吵我",
                  "打烊后有人进店提醒我", ""):
            self.assertFalse(core.is_capability_question(a), repr(a))

    def test_count_and_panel_shapes_are_told_apart(self) -> None:
        """三句「说出来」的话各有各的形状判据，正反都要钉。

        这三条都是形状判据（这句里有没有一个数、有没有指画面序号、是不是要一个累计数），
        不是语义判据 —— 语义那一层归模型给的 ``count``。之所以不能合成一条：
        「3到5个人」要的是「按下限判」那句，「数一下有多少辆车」要的是「换个说法能配上」那句，
        「第2个画面」要的是「这层还没接上」那句，混用就会在客户没问的时候插一句废话。
        """
        for s in ("门口3到5个人时提醒我", "鱼缸里两到三只猫出现提醒我"):
            self.assertTrue(core.mentions_count_range(s), s)
        for s in ("门口超过3个人提醒我", "有人出现就提醒我", ""):
            self.assertFalse(core.mentions_count_range(s), repr(s))

        for s in ("第2个画面有人就提醒", "第四个镜头有人提醒我", "第3格来人了告诉我"):
            self.assertTrue(core.mentions_frame_order(s), s)
        self.assertEqual(core.frame_order_said("第2个画面有人就提醒"), "第2个画面")
        # 「第3辆车」「第二个包裹」说的是对象顺序，不是画面顺序，不许误判成画面
        for s in ("第3辆车出现提醒我", "第二个包裹送达提醒我", "有人出现就提醒我"):
            self.assertFalse(core.mentions_frame_order(s), repr(s))

        for s in ("数一下有多少辆车", "今天一共来了几个人", "统计一下访客"):
            self.assertTrue(core.mentions_count_request(s), s)
        # 带阈值的规则不是「要一个数」，那句替代话术不该插进去
        for s in ("门口超过3个人提醒我", "有人出现就提醒我"):
            self.assertFalse(core.mentions_count_request(s), repr(s))

    def test_crowd_threshold_has_exactly_one_source(self) -> None:
        """「几个人算聚集」只有设置项一个来源，正文里那句跟着它变，不写死第二份。"""
        self.assertIn(f"{core.crowd_min()} 人及", core._perceive_system())
        self.assertNotIn("{crowd_min}", core._perceive_system(),
                         "花括号没填就发出去了 —— 模型看到的是占位符本身")

    def test_norm_tr_pads_a_one_digit_hour_and_refuses_the_rest(self) -> None:
        self.assertEqual(core.norm_tr({"start": "8:00", "end": "18:00"}),
                         {"start": "08:00", "end": "18:00"})
        for bad in ({"start": "9:5", "end": "10:00"},        # 补成 09:05 是替用户猜意思
                    {"start": "25:00", "end": "08:00"},      # 没这个钟点
                    {"start": "08:00x", "end": "18:00"},
                    {"start": "08:00"}, None, "08:00"):
            self.assertIsNone(core.norm_tr(bad), bad)

    def test_a_legacy_window_no_longer_flips_the_day_window(self) -> None:
        """``8:00~18:00`` 写成一位小时时，凌晨和深夜都不能算窗内（改造前两个都算）。"""
        tr = {"start": "8:00", "end": "18:00"}
        self.assertIs(core.in_time_range("2026-11-23T03:00:00", tr), False)
        self.assertIs(core.in_time_range("2026-11-23T23:00:00", tr), False)
        self.assertIs(core.in_time_range("2026-11-23T12:00:00", tr), True)
        # 认不出的窗（25:00）是「判不了」，不是「不在窗内」也不是「在窗内」
        self.assertIsNone(core.in_time_range("2026-11-23T12:00:00",
                                             {"start": "25:00", "end": "26:00"}))

    def test_cross_day_flag_follows_the_padded_window(self) -> None:
        cfg = core.with_cross_day({"time_range": {"start": "22:00", "end": "8:00"}})
        self.assertTrue(tr_of(cfg)["cross_day"], "改造前这里是 False：22:00~8:00 不跨天")
        self.assertEqual(tr_of(cfg)["end"], "08:00")

    def test_confirm_text_flags_only_a_self_contradictory_rule(self) -> None:
        ok = {"scene": "院子/庭院", "focus_events": ["人员进入"],
              "mute_events": ["宠物出现"], "mute_abstract": False,
              "time_range": None, "region": None}
        self.assertNotIn("注意", core.confirm_text(ok))
        clash = dict(ok, mute_events=["人员进入"])
        zh = core.confirm_text(clash)
        self.assertIn("人员进入 同时写在关注与勿扰里", zh)
        self.assertIn("命中关注时勿扰不压提醒", zh)
        self.assertIn("both as an event to watch and to ignore",
                      core.confirm_text(clash, "en"))

    def test_the_rule_the_config_api_emits_fits_the_recognize_gate(self) -> None:
        """配置口交出的每一份规则都必须进得了识别口——两处读同一个上限，不靠人记得同步改。

        这条是 11-23 自己踩出来的：先给 ``config.region`` 定了 40 字，而配置口会把用户原话
        整句落进 ``region``，于是接口一可能交出一个接口二不收的规则。改成两处共用
        :data:`common.alarm_core.REGION_HINT_MAX_CHARS`，并在落草稿时就截齐。
        """
        from api.recognize import AlarmConfig

        draft = core.merge_draft(core.draft_default(), {
            "scene": "院子/庭院", "focus_events": ["人员进入"],
            "region": "院" * (core.REGION_HINT_MAX_CHARS + 300),
            "time_range": {"start": "8:00", "end": "18:00"}})
        self.assertEqual(len(draft["region"]), core.REGION_HINT_MAX_CHARS)
        cfg = AlarmConfig.model_validate(draft)   # 不该抛：接口一的产出必须是接口二的合法入参
        self.assertEqual(cfg.time_ranges[0]["start"], "08:00",
                         "老库里的一位小时进得来，也会被补成两位")

    def test_clean_events_keeps_new_labels_and_only_rejects_shapes(self) -> None:
        """11-23 起这把尺子量写法，不量清单：新标签照收，空/非字符串/超长才出局。

        改造前这里断言的是 ``unknown == ["快递送达"]`` —— 清单外即拒；同一天宏视确认
        「识别出什么就关注什么」，所以那条后门（勿扰那侧的环境类关键词例外）也一起删了：
        「镜头起雾」今天本身就是合法标签，不需要例外才进得来。
        """
        kept, bad = core.clean_events(["人员进入 ", "人员进入", "火焰出现", "", 123])
        self.assertEqual(kept, ["人员进入", "火焰出现"])
        self.assertEqual(bad, ["", "123"])
        kept2, bad2 = core.clean_events(["这句话太长已经没法当事件标签了宏视也不会这么填"])
        self.assertEqual(kept2, [])
        self.assertEqual(len(bad2), 1)
        many = [f"标签{i}" for i in range(core.EVENT_MAX_COUNT + 5)]
        kept3, bad3 = core.clean_events(many)
        self.assertEqual(len(kept3), core.EVENT_MAX_COUNT, "超条数是截断，不是写错")
        self.assertEqual(bad3, [])

    def test_norm_label_folds_spacing_and_full_width(self) -> None:
        """写法归一一把管到底：首尾空白、内部连续空白、全角都折成同一种写法。

        清单放开之后，「人员出现 」和「人员出现」不同名就会静默不命中 —— 那是削减之外
        另一条悄悄失效的路径，所以匹配两边都过这一个函数。
        """
        self.assertEqual(core.norm_label("  人员出现  "), "人员出现")
        self.assertEqual(core.norm_label("人员 出现"), "人员 出现")
        self.assertEqual(core.norm_label("ｆｉｒｅ"), "fire")
        self.assertEqual(core.norm_label(""), "")
        self.assertEqual(core.norm_label(None), "")
        self.assertEqual(core.norm_label("超过十二个字的标签写法就不能用了"), "")


# ===========================================================================
# /api/ai/sim/* —— 模拟页的剧本清单与时间戳（全部现算，不打模型）
# ===========================================================================
class AlarmSimCatalogTest(_AlarmBase):
    """剧本条数、场景集合、时间戳都由 alarm_core 的清单推导，前端不抄第二份。"""

    async def test_envelope_and_field_shape(self) -> None:
        body = self.body_of(await self.client.get("/api/ai/sim/scripts"))
        self.assertEqual(set(body), {"ok", "valuetype", "data", "error"})
        self.assertEqual(set(body["data"]), {"scenes", "scene", "events",
                                            "abstract_mute_keywords",
                                            "max_image_bytes", "region_limit",
                                            "region_name_max_chars", "sample_images",
                                            "scripts"})

    async def test_sample_images_are_the_ones_the_service_can_fetch(self) -> None:
        """样张清单必须「列得出来就取到到」：门户推报警默认走的就是它。

        这一格是为了解决「参数设不齐」加上的 —— 公网预签名地址宏视还没给（一小时就过期），
        本地上传又得先传一次，于是推送那一屏经常凑不出一条能跑的请求。所以清单里的每条
        URL 都必须真能从同一个服务上下载得到，尺寸也必须是现读的（写死过一次 640×720，
        换图之后前端换算的像素框整体偏）。
        """
        data = self.data(await self.client.get("/api/ai/sim/scripts"))
        samples = data["sample_images"]
        self.assertTrue(samples, "样张清单空了：deliverables 下那批 assets 还在不在")
        for s in samples:
            self.assertTrue(s["url"].startswith("/h5/assets/"), s)
            self.assertTrue(s["width"] and s["height"], f"尺寸没读出来：{s}")
            self.assertGreater(s["bytes"], 0, s)
        # 路径只有一处定义：清单来自 alarm_sim.DEMO_DIR，服务挂的也是它（main.py 读同一个常量）
        self.assertTrue(os.path.isdir(os.path.join(sim.DEMO_DIR, "assets")), sim.DEMO_DIR)

    async def test_one_default_picture_for_both_screens(self) -> None:
        """「默认那一张」只许有一个出处，而且手机与门户必须是同一张画面。

        11-26 走查照出来的洞：门户「推一条报警」的默认样张取到的是三目·路口，
        手机那一屏的预置画面是双目·门店广场 —— 客户在手机上圈好的框按 640×720 归一化，
        发出去判的却是 640×1080 那张图，区域结论就成了「拿 A 图的框判 B 图」，
        而且错得很安静（框数、命中都正常，只是全错）。

        判据三条：清单第一条就是默认且只有一条默认；``DEFAULT_SAMPLE`` 这个文件真在 assets 里；
        H5 那份预置画面写的也是同一个文件名（离线打开时它读不到服务，靠这份字面量兜底）。
        """
        data = self.data(await self.client.get("/api/ai/sim/scripts"))
        samples = data["sample_images"]
        self.assertTrue(samples[0]["default"], "默认那张必须排在第一条，界面直接取第一条")
        self.assertEqual(sum(1 for s in samples if s["default"]), 1, "默认只能有一个")
        self.assertEqual(samples[0]["url"], f"/h5/assets/{sim.DEFAULT_SAMPLE}", sim.DEFAULT_SAMPLE)
        self.assertTrue(os.path.isfile(os.path.join(sim.DEMO_DIR, "assets", sim.DEFAULT_SAMPLE)))
        h5 = pathlib.Path(sim.DEMO_DIR, "index.html").read_text(encoding="utf-8")
        self.assertIn(f"assets/{sim.DEFAULT_SAMPLE}", h5,
                      "H5 的预置画面与后端那个常量漂开了 —— 两处会显示不同的图")
        self.assertNotIn("三目-路口", h5.split("const DEVICES")[1].split("};")[0],
                         "H5 里不该再留第二个预置机位（11-26 定的：一张默认图 + 一个上传按钮）")

    async def test_region_limits_come_from_the_same_two_constants(self) -> None:
        """区域那两格的数只有一处出处：``alarm_core.REGION_LIMIT`` / ``REGION_NAME_MAX_CHARS``。

        模拟页新加了框选，它要在「再加一块」之前先拒、给区域名输入框定长度；入参校验
        （``AlarmConfig.regions`` 的 ``max_length``、``Region.name`` 的 ``max_length``）读的是
        同两个常量。前端抄过一次 8 就会漂成「页面能画第九块、推出去被 400」，所以这里
        当场改常量再读清单，两边必须一起动。
        """
        from api.recognize import AlarmConfig, Region

        with mock.patch.object(core, "REGION_LIMIT", 3), \
                mock.patch.object(core, "REGION_NAME_MAX_CHARS", 7):
            data = self.data(await self.client.get("/api/ai/sim/scripts"))
        self.assertEqual(data["region_limit"], 3)
        self.assertEqual(data["region_name_max_chars"], 7)
        # 入参模型那一侧读的是同一枚常量：模块加载时就定下的约束，不随运行期打桩变
        self.assertEqual(AlarmConfig.model_fields["regions"].metadata[0].max_length,
                         core.REGION_LIMIT)
        self.assertEqual(Region.model_fields["name"].metadata[0].max_length,
                         core.REGION_NAME_MAX_CHARS)

    async def test_image_size_limit_comes_from_the_upload_ruler(self) -> None:
        """尺寸闸只有一个数：common/uploads.MAX_IMAGE_BYTES。

        前端「本地图片」的提示与上传前的拦截都读这份清单，不再自己抄一个 8MB ——
        抄过的那份漂过一次（前端说超限、后端放行），所以这里当场比对引用值，改一处
        另一处立刻红。
        """
        from common import uploads

        with mock.patch.object(uploads, "MAX_IMAGE_BYTES", 1234567):
            data = self.data(await self.client.get("/api/ai/sim/scripts"))
        self.assertEqual(data["max_image_bytes"], 1234567)

    async def test_one_script_per_supported_event_plus_edges(self) -> None:
        """事件剧本与支持事件一一对应；边界/组合剧本按 kind 数，不写死条数。"""
        data = self.data(await self.client.get("/api/ai/sim/scripts"))
        events, scenes = core.supported_events(), core.supported_scenes()
        keys = {s["key"] for s in data["scripts"]}
        for ev in events:
            self.assertIn(f"event:{ev}", keys)
        self.assertEqual(len([s for s in data["scripts"] if s["kind"] == "事件"]),
                         len(events))
        self.assertTrue([s for s in data["scripts"] if s["kind"] != "事件"])
        self.assertEqual(set(data["scenes"]), set(scenes))
        self.assertEqual(data["events"], events)

    async def test_every_script_body_is_already_valid(self) -> None:
        """页面拿到的剧本必须过得了清洗尺子：清洗后逐字节不变。

        以前这里还要先剥一格 ``dropped_events``（清洗层加的记账），因为清洗会往剧本 dict 里
        多写一格。11-24 那一格下掉之后，清洗只做归一与去重，剧本必须一个字都不变 ——
        变了就说明页面展示的和真推出来的不是同一份判定。顺带这一断也证明了：
        现有剧本没有一个越界或畸形的标签。
        """
        for item in sim.scripts("商铺/门店"):
            body = item["perception"]
            cleaned = core.validate_perception(dict(body))
            self.assertEqual(cleaned, body, item["key"])

    async def test_unsupported_scene_falls_back_to_the_default_one(self) -> None:
        data = self.data(await self.client.get("/api/ai/sim/scripts?scene=机房"))
        self.assertEqual(data["scene"], core.supported_scenes()[0])
        self.assertEqual(data["scripts"][0]["perception"]["scene"], data["scene"])

    async def test_times_for_a_cross_day_range(self) -> None:
        """22:00~08:00 跨天：两个时间戳都得给得出，且判定结果与名字相符（用同一把尺子验）。"""
        data = self.data(await self.client.get(
            "/api/ai/sim/times?start=22:00&end=08:00"))
        tr = {"start": "22:00", "end": "08:00"}
        self.assertTrue(core.in_time_range(data["in_range"]["captured_at"], tr))
        self.assertIs(core.in_time_range(data["out_of_range"]["captured_at"], tr), False)

    async def test_cross_day_flag_is_derived_on_the_way_out(self) -> None:
        """跨天怎么读法只有一处算法：界面渲染读 cross_day，不必自己比字符串。

        这一格刻意不落库、不进存储形状 —— 「存的」和「算的」一旦分开写就会漂，
        所以派生值只在出口现算（配置响应的 :func:`common.alarm_core.with_cross_day`、
        模拟页时间戳的 :func:`common.alarm_sim.times_for`）。
        """
        self.assertEqual(core.tr_text(None), "全天")
        self.assertEqual(core.tr_text({"start": "09:00", "end": "18:00"}), "09:00~18:00")
        self.assertEqual(core.tr_text({"start": "22:00", "end": "08:00"}),
                         "当天 22:00 到第二天 08:00")
        # 没配时段：出口给的是空表这一格，老键 time_range 不再回
        self.assertEqual(core.with_cross_day({"time_range": None}), {"time_ranges": []})
        self.assertEqual(core.with_cross_day({"time_ranges": []}), {"time_ranges": []})
        self.assertEqual(
            core.with_cross_day({"time_range": {"start": "22:00", "end": "08:00"}})["time_ranges"][0],
            {"start": "22:00", "end": "08:00", "cross_day": True})
        data = self.data(await self.client.get("/api/ai/sim/times?start=22:00&end=08:00"))
        self.assertIs(tr_of(data)["cross_day"], True)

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
        self.assertIsNone(tr_of(data))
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


# ===========================================================================
# 拍摄时间的时区口径（纪要：宏视可能统一给 UTC，用户配的时段是设备当地时间）
# ===========================================================================
class TimeWindowTimezoneTest(unittest.TestCase):
    """纯函数那一层：不碰库、不打模型，把「偏 8 小时会判反」这件事钉死。"""

    NIGHT = {"start": "22:00", "end": "08:00"}

    def test_utc_timestamp_is_converted_before_comparing(self) -> None:
        """UTC 15:00 = 北京 23:00，落在夜间窗口内；不换算就会当成下午而压掉。"""
        ts = "2026-11-05T15:00:00Z"
        self.assertIs(core.in_time_range(ts, self.NIGHT, "Asia/Shanghai"), True)
        self.assertIs(core.in_time_range(ts, self.NIGHT), False)

    def test_non_cross_day_window_also_shifts(self) -> None:
        """白天窗口同样要换算：UTC 01:00 = 北京 09:00，在 08:00~18:00 内。"""
        ts = "2026-11-05T01:00:00+00:00"
        day = {"start": "08:00", "end": "18:00"}
        self.assertIs(core.in_time_range(ts, day, "Asia/Shanghai"), True)
        self.assertIs(core.in_time_range(ts, day), False)

    def test_other_timezone_is_not_hardcoded_to_shanghai(self) -> None:
        """时区是配置项不是常量：莫斯科 UTC+3，同一时间戳算出来是 18:00。"""
        ts = "2026-11-05T15:00:00Z"
        self.assertIs(core.in_time_range(ts, self.NIGHT, "Europe/Moscow"), False)
        self.assertIs(core.in_time_range(ts, {"start": "17:00", "end": "19:00"},
                                         "Europe/Moscow"), True)

    def test_naive_timestamp_is_compared_as_is(self) -> None:
        """时间戳不带偏移时无从换算：按原样比，不能拿本地时区去猜。"""
        self.assertIs(core.in_time_range("2026-11-05T23:00:00", self.NIGHT,
                                         "Asia/Shanghai"), True)
        self.assertIs(core.in_time_range("2026-11-05T12:00:00", self.NIGHT,
                                         "Asia/Shanghai"), False)

    def test_unknown_timezone_reports_unknown_not_a_wrong_hour(self) -> None:
        """时区名写错 → 判不了就说判不了，不要拿一个错的小时数替用户决定。"""
        self.assertIsNone(core.in_time_range("2026-11-05T15:00:00Z", self.NIGHT,
                                             "Mars/Olympus"))

    def test_missing_inputs_still_report_unknown(self) -> None:
        self.assertIsNone(core.in_time_range(None, self.NIGHT, "Asia/Shanghai"))
        self.assertIsNone(core.in_time_range("2026-11-05T15:00:00Z", None,
                                             "Asia/Shanghai"))
        self.assertIsNone(core.in_time_range("不是时间", self.NIGHT, "Asia/Shanghai"))

    def test_date_only_is_unknown_not_midnight(self) -> None:
        """只有日期没有时刻：fromisoformat 会补 00:00，跨天窗就一律判「在时段内」。

        抓图路径常是 ``…/2026-11-16/xxx.jpg``，文件名那一层拿到的就是这种串，所以它必须
        回判不了，而不是回一个补出来的零点。真到 00:00 的那一条照样要判得住。
        """
        for date_only in ("2026-11-16", "20261116", "2026-11-16T", "2026-11-16 "):
            self.assertIsNone(core.in_time_range(date_only, self.NIGHT), date_only)
            self.assertIsNone(core.in_time_range(date_only, {"start": "09:00",
                                                              "end": "18:00"}), date_only)
        self.assertIs(core.in_time_range("2026-11-16T00:00:00", self.NIGHT), True)
        self.assertIs(core.in_time_range("2026-11-16T12:00:00", self.NIGHT), False)

    def test_basic_format_and_hour_only_still_judge(self) -> None:
        """分隔符后有数字就算带时刻：基本格式 ``20261116T233205``、只到时的 ``T23`` 都要判。"""
        self.assertIs(core.in_time_range("20261116T233205", self.NIGHT), True)
        self.assertIs(core.in_time_range("2026-11-16T23", self.NIGHT), True)
        self.assertIs(core.in_time_range("2026-11-16T09", self.NIGHT), False)

    def test_date_only_still_returns_the_other_hits(self) -> None:
        """判不了时间不影响别的命中条件：关注命中照旧回，时段那一格回 null 给宏视判。"""
        p = {"has_valuable_target": True, "detected_events": ["人员进入"],
             "scene": "商铺/门店", "targets": [], "summary": "有人进店", "rationale": ""}
        cfg = {"focus_events": ["人员进入"], "time_range": self.NIGHT}
        out = core.match(p, cfg, "2026-11-16")
        self.assertIsNone(out["time_in_range"])
        self.assertEqual(out["focus_hit"], ["人员进入"])
        self.assertTrue(out["suggest_alarm"])
        self.assertNotIn("时间段", out["business_reason"])

    def test_match_echoes_captured_at_and_honours_tz(self) -> None:
        """判定那一步要把拍摄时间原样带回去，且用的是同一个时区口径。"""
        p = {"has_valuable_target": True, "detected_events": ["人员进入"],
             "scene": "商铺/门店", "targets": [], "summary": "有人进店", "rationale": ""}
        cfg = {"focus_events": ["人员进入"], "time_range": self.NIGHT}
        ts = "2026-11-05T15:00:00Z"
        out = core.match(p, cfg, ts, tz="Asia/Shanghai")
        self.assertEqual(out["captured_at"], ts)
        self.assertIs(out["time_in_range"], True)
        self.assertIs(core.match(p, cfg, ts)["time_in_range"], False)


class TimezoneSettingTest(_AlarmBase):
    """设置中心那一格真的接到了流程上（不是只有纯函数认这个参数）。"""

    async def test_setting_reaches_the_time_window_step(self) -> None:
        await settings.set_many({"ALARM_TIMEZONE": "Asia/Shanghai"})
        self.script_vl(_perception_json())
        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/tz.jpg", "event_id": "ev-tz",
            "captured_at": "2026-11-05T15:00:00Z",
            "config": {"focus_events": ["包裹出现"],
                       "time_range": {"start": "22:00", "end": "08:00"}}}))
        self.assertIs(data["time_in_range"], True)
        self.assertEqual(data["captured_at"], "2026-11-05T15:00:00Z")
        self.assertFalse(data["suggest_alarm"])  # 没命中关注，时段内也不推

    async def test_blank_setting_keeps_the_old_behaviour(self) -> None:
        """留空 = 认时间戳自带的偏移：老配置不许因为加了这一格就变判定。"""
        await settings.set_many({"ALARM_TIMEZONE": ""})
        self.script_vl(_perception_json())
        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/tz2.jpg", "event_id": "ev-tz-blank",
            "captured_at": "2026-11-05T15:00:00Z",
            "config": {"focus_events": ["包裹出现"],
                       "time_range": {"start": "22:00", "end": "08:00"}}}))
        self.assertIs(data["time_in_range"], False)


# ===========================================================================
# 排队 / 超频信号（纪要：高峰达处理上限采取排队策略，并返回超频警告以便上游控流）
# ===========================================================================
class QueueSignalTest(_AlarmBase):

    async def test_receipt_carries_queue_depth_and_throttle_flag(self) -> None:
        """异步回执带三格：待跑条数、在跑条数、是否建议降速。默认阈值下不该误报拥塞。"""
        self.script_vl(_perception_json())
        receipt = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/q.jpg", "event_id": "ev-queue", "wait_secs": 0,
            "config": {"focus_events": ["人员进入"]}}))
        self.assertIsInstance(receipt["queue_pending"], int)
        self.assertIsInstance(receipt["queue_running"], int)
        self.assertGreaterEqual(receipt["queue_pending"] + receipt["queue_running"], 1)
        self.assertIs(receipt["throttle"], False)

    async def test_sync_success_also_carries_the_signal(self) -> None:
        """同步成功那一条也要带：轻度拥塞时每条都跑得完，只挂超时等于永远不提示降速。

        这一刻任务已经终态，两个数可能是 0 —— 所以这里钉的是「三格都在、判据与两个数
        同源」；阈值翻转由下面两条回执用例钉（那时任务还在队列里，数是确定的）。
        """
        self.script_vl(_perception_json())
        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/q5.jpg", "event_id": "ev-queue-sync",
            "config": {"focus_events": ["人员进入"]}}))
        self.assertTrue(data["suggest_alarm"])
        self.assertIsInstance(data["queue_pending"], int)
        self.assertIsInstance(data["queue_running"], int)
        self.assertIs(data["throttle"],
                      data["queue_pending"] + data["queue_running"]
                      >= settings.get_int("ALARM_QUEUE_WARN"))

    async def test_throttle_flips_when_the_threshold_is_reached(self) -> None:
        """阈值是配置项：调到 1 就该报拥塞，且任务照样登记（不是限流闸门）。"""
        await settings.set_many({"ALARM_QUEUE_WARN": "1"})
        self.script_vl(_perception_json())
        receipt = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/q2.jpg", "event_id": "ev-queue-hot",
            "callback_url": "http://127.0.0.1:9099/hook",
            "config": {"focus_events": ["人员进入"]}}))
        self.assertIs(receipt["throttle"], True)
        self.assertTrue(receipt["task_id"])
        row = await self.wait_status(receipt["task_id"], *list(task_db.TERMINAL))
        self.assertEqual(row.status, task_db.SUCCEEDED, "拥塞信号不许把任务拦下来")

    async def test_wait_timeout_receipt_also_carries_the_signal(self) -> None:
        """同步等超时转异步那条路也要带：宏视正是在这一刻决定要不要降速。

        这一刻任务已经被 worker 领走、正在跑，待跑队列是空的 —— 只数 pending 会报
        「不忙」，所以判据必须把在跑的那几条算进去。
        """
        await settings.set_many({"ALARM_QUEUE_WARN": "1"})
        self.script_vl(("sleep", 3, _perception_json()))
        receipt = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/q3.jpg", "event_id": "ev-queue-slow",
            "wait_secs": 0.3, "config": {"focus_events": ["人员进入"]}}))
        self.assertTrue(receipt["async"])
        self.assertIs(receipt["throttle"], True)
        self.assertGreaterEqual(receipt["queue_running"], 1)
        self.assertIn("可轮询", receipt["message"])

    async def test_signal_is_not_an_error_code(self) -> None:
        """拥塞是「服务正常、只是忙」，不许混进 §5.4.4.5 那七类失败码里。"""
        await settings.set_many({"ALARM_QUEUE_WARN": "1"})
        self.script_vl(_perception_json())
        body = self.body_of(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/q4.jpg", "event_id": "ev-queue-ok",
            "wait_secs": 0, "config": {"focus_events": ["人员进入"]}}))
        self.assertTrue(body["ok"])
        self.assertIsNone(body["error"])
        # 忙不忙看 throttle 三格；code 这一格只说「这次返回算哪类」，成功就是 SUCCESS
        self.assertEqual(body["code"], ec.SUCCESS)

    async def test_default_callback_url_only_covers_async_calls(self) -> None:
        """「默认回调地址」那一格只顶本来就不同步等的调用。

        三条都要钉住，少一条就是对外行为变了而没人知道：① 没带地址的异步调用投到这儿；
        ② 自己带了地址的照旧用它自己那个（我们不该替调用方改投递目标）；③ 同步那次
        不补 —— 结果已经在响应里了，再投一遍等于同一份正文发两遍（一条 0.19 MB）。
        留空那条（④）是今天的行为：不投，只能调用方自己来查。
        """
        await settings.set_many({"CALLBACK_URL_DEFAULT": "http://127.0.0.1:9099/hook"})
        try:
            self.script_vl(_perception_json())
            r = self.data(await self.client.post("/api/ai/recognize", json={
                "image_url": "http://img/cb-a.jpg", "event_id": "ev-cb-default",
                "wait_secs": 0, "config": {"focus_events": ["人员进入"]}}))
            row = await self.wait_status(r["task_id"], *list(task_db.TERMINAL))
            self.assertEqual(row.callback_url, "http://127.0.0.1:9099/hook",
                             "不带地址的异步调用该顶到默认那一格")

            r2 = self.data(await self.client.post("/api/ai/recognize", json={
                "image_url": "http://img/cb-b.jpg", "event_id": "ev-cb-own", "wait_secs": 0,
                "callback_url": "http://127.0.0.1:9098/hook",
                "config": {"focus_events": ["人员进入"]}}))
            row2 = await self.wait_status(r2["task_id"], *list(task_db.TERMINAL))
            self.assertEqual(row2.callback_url, "http://127.0.0.1:9098/hook",
                             "调用方自己带了地址，默认那一格不许盖掉它")

            data = self.data(await self.client.post("/api/ai/recognize", json={
                "image_url": "http://img/cb-c.jpg", "event_id": "ev-cb-sync",
                "config": {"focus_events": ["人员进入"]}}))
            self.assertIsNot(data.get("async"), True,
                             "同步已经拿到结果，配了默认地址也不该转成异步再投一遍")
            self.assertIn("detected_events", data)
        finally:
            await settings.set_many({"CALLBACK_URL_DEFAULT": ""})

        r3 = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/cb-d.jpg", "event_id": "ev-cb-none",
            "wait_secs": 0, "config": {"focus_events": ["人员进入"]}}))
        row3 = await self.wait_status(r3["task_id"], *list(task_db.TERMINAL))
        self.assertIsNone(row3.callback_url, "留空 = 那一格不存在，与今天逐字一致")


# ===========================================================================
# 备用档（纪要：模型调用异常或限额时自动切换备用模型，不触发重试）
# ===========================================================================
class WorthFallbackTest(unittest.TestCase):
    """哪些失败换一档能治，哪些不能 —— 判据单独测，不和调用链混在一起。"""

    def test_transport_and_gateway_failures_are_worth_switching(self) -> None:
        for exc in (httpx.TimeoutException("slow"), httpx.ConnectError("refused"),
                    httpx.ReadTimeout(""), _http_status(404, "model not found"),
                    _http_status(408, "timeout"), _http_status(429, "throttled"),
                    _http_status(500, "boom"), _http_status(503, "unavailable")):
            self.assertTrue(llm_client.worth_fallback(exc), type(exc).__name__)

    def test_bad_request_auth_and_image_are_not(self) -> None:
        """入参写错、钥匙不对、图下载不到：换模型治不了，换了只是多花一次钱。"""
        for exc in (_http_status(400, "Failed to download the image from url"),
                    _http_status(401, "invalid api key"), _http_status(403, "forbidden"),
                    ValueError("DASHSCOPE_API_KEY 未设置")):
            self.assertFalse(llm_client.worth_fallback(exc), str(exc))


class WithFallbackTest(unittest.IsolatedAsyncioTestCase):
    """换档机制本身：只换一次、不重试原档、该抛的照抛。

    冷却是按模型名记的进程内状态，同一个解释器里跑几百条测试就会串味（这三条第一次全红
    就是这个原因：前面某条测试把「主」记进冷却，这里第一次就直接走了「备」）。所以每例
    前后各清一次，别指望跑的顺序。
    """

    def setUp(self) -> None:
        llm_client.reset_cooldowns()
        self.addCleanup(llm_client.reset_cooldowns)

    async def test_primary_success_calls_once(self) -> None:
        calls = []

        async def call(*, model):
            calls.append(model)
            return "ok"

        out, used = await llm_client.with_fallback(call, model="主", backup="备")
        self.assertEqual((out, used), ("ok", "主"))
        self.assertEqual(calls, ["主"])

    async def test_failure_switches_once_and_reports_the_backup(self) -> None:
        calls = []

        async def call(*, model):
            calls.append(model)
            if model == "主":
                raise _http_status(429, "throttled")
            return "ok"

        out, used = await llm_client.with_fallback(call, model="主", backup="备")
        self.assertEqual((out, used), ("ok", "备"))
        self.assertEqual(calls, ["主", "备"], "不许重试原档，也不许换第二次")

    async def test_no_backup_or_same_name_raises_without_a_second_call(self) -> None:
        for backup in (None, "", "主"):
            calls = []

            async def call(*, model):
                calls.append(model)
                raise _http_status(429, "throttled")

            with self.assertRaises(httpx.HTTPStatusError):
                await llm_client.with_fallback(call, model="主", backup=backup)
            self.assertEqual(calls, ["主"], backup)

    async def test_untreatable_failure_raises_without_switching(self) -> None:
        calls = []

        async def call(*, model):
            calls.append(model)
            raise _http_status(400, "Failed to download the image from url")

        with self.assertRaises(httpx.HTTPStatusError):
            await llm_client.with_fallback(call, model="主", backup="备")
        self.assertEqual(calls, ["主"])

    async def test_backup_failure_raises_the_primary_exception(self) -> None:
        """备用档也失败时出去的是**主档那个异常**，不是备用档的。

        以前这一条断言的是「备用档的错误原样抛出去」—— 那等于主档那一次的 HTTP 状态和
        ``request_id`` 就此消失，宏视拿着一个另一个模型的错去网关侧查，什么都查不到
        （11-30 他提的那条：出错报文要原样返回，因为要用 request_id 去查）。
        备用档那一句现在挂在 ``_fallback_note`` 上，由 ``classify_exc`` 拼在号之前。
        """
        async def call(*, model):
            raise _http_status(503 if model == "主" else 429, f"{model} down")

        with self.assertRaises(httpx.HTTPStatusError) as ctx:
            await llm_client.with_fallback(call, model="主", backup="备")
        self.assertIn("主 down", ctx.exception.response.text)
        self.assertNotIn("备 down", ctx.exception.response.text)
        self.assertEqual(ctx.exception.response.status_code, 503)
        self.assertIn("备", str(getattr(ctx.exception, "_fallback_note", "")))


class FallbackWiringTest(_AlarmBase):
    """设置中心 → 档位解析 → 调用点 → 记账，四段接没接上，从接口出口断言。"""

    async def test_vl_rate_limit_switches_and_accounts_the_backup(self) -> None:
        await settings.set_many({"ALARM_VL_FALLBACK_MODEL": "qwen-backup-vl"})
        vl = self.script_vl(_http_status(429, "Requests are throttled"),
                            _perception_json())
        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/fb.jpg", "event_id": "ev-fallback",
            "config": {"focus_events": ["人员进入"]}}))
        self.assertTrue(data["suggest_alarm"])
        self.assertEqual(vl.n, 2)
        self.assertEqual(vl.calls[0][1]["model"], llm_client.default_vl_model())
        self.assertEqual(vl.calls[1][1]["model"], "qwen-backup-vl")
        full = await task_repo.step_full(data["task_id"], "match_rules")
        self.assertEqual(full["data"]["model"], "qwen-backup-vl",
                         "换过档还报主档名字，等于让报表说谎")

    async def test_image_unavailable_does_not_switch(self) -> None:
        """图下载不到：换一档也认不出同一张图，一次就该按 IMAGE_UNAVAILABLE 出去。"""
        await settings.set_many({"ALARM_VL_FALLBACK_MODEL": "qwen-backup-vl"})
        vl = self.script_vl(_http_status(400, "Failed to download the image from url"))
        body = self.body_of(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/fb2.jpg", "event_id": "ev-fallback-img"}))
        self.assertFalse(body["ok"])
        self.assertEqual(body["code"], ec.IMAGE_UNAVAILABLE)
        self.assertEqual(vl.n, 1)

    async def test_content_retry_does_not_multiply_with_switching(self) -> None:
        """答得不对走回灌（三遍、都在主档），打不通才换档：主档答得上时不叠。"""
        await settings.set_many({"ALARM_VL_FALLBACK_MODEL": "qwen-backup-vl"})
        vl = self.script_vl("非 JSON", "还是非 JSON", "仍然非 JSON")
        body = self.body_of(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/fb3.jpg", "event_id": "ev-fallback-junk"}))
        self.assertEqual(body["code"], ec.AI_PARSE_FAILED)
        self.assertEqual(vl.n, 3)
        self.assertEqual({c[1]["model"] for c in vl.calls},
                         {llm_client.default_vl_model()})

    async def test_a_dead_primary_cools_after_the_first_hit(self) -> None:
        """主档每轮都打不通、备用档每轮都答不对：撞过一次之后就不再每条都撞。

        上一条量的是「主档答得上」那一半。这一条量另一半，也是 11-28 加冷却的原因：回灌的
        每一轮原本都要先撞一次已知不通的主档，三轮就是 6 次尝试、白等三次连接耗时（识别链路
        一条报警本来就 6~9 秒）。现在第一轮撞过之后主档进入冷却，后两轮直接走备用 ——
        4 次尝试而不是 6 次。账上记的是 3 次而不是尝试数：``add_usage`` 在
        ``raise_for_status()`` 之后才调，打不通那几次网关没回 usage，一个 token 也没花。
        尝试次数和花钱次数不是一回事，报成本时别把前者当后者。
        """
        await settings.set_many({"ALARM_VL_FALLBACK_MODEL": "qwen-backup-vl"})
        primary = llm_client.default_vl_model()
        seen: list[str] = []

        async def vl(system, user, image_url, **kw):
            seen.append(kw.get("model"))
            if kw.get("model") != "qwen-backup-vl":
                raise _http_status(429, "Requests are throttled")
            return "非 JSON"

        self._patches.append(mock.patch("common.alarm_core.vl_completion", new=vl))
        self._patches[-1].start()
        body = self.body_of(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/fb5.jpg", "event_id": "ev-fallback-mixed"}))
        self.assertEqual(body["code"], ec.AI_PARSE_FAILED)
        self.assertEqual(seen, [primary, "qwen-backup-vl", "qwen-backup-vl",
                                "qwen-backup-vl"], seen)

    async def test_cooldown_zero_means_every_round_tries_the_primary(self) -> None:
        """这格设 0 = 不冷却：回到「每轮回灌都先撞一次主档」的旧行为（6 次尝试）。"""
        await settings.set_many({"ALARM_VL_FALLBACK_MODEL": "qwen-backup-vl",
                                 "LLM_COOLDOWN_SECS": 0})
        primary = llm_client.default_vl_model()
        seen: list[str] = []

        async def vl(system, user, image_url, **kw):
            seen.append(kw.get("model"))
            if kw.get("model") != "qwen-backup-vl":
                raise _http_status(429, "Requests are throttled")
            return "非 JSON"

        self._patches.append(mock.patch("common.alarm_core.vl_completion", new=vl))
        self._patches[-1].start()
        await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/fb6.jpg", "event_id": "ev-fallback-nocool"})
        self.assertEqual(len(seen), 6, seen)
        self.assertEqual((seen.count(primary), seen.count("qwen-backup-vl")), (3, 3))

    async def test_blank_backup_keeps_today_behaviour(self) -> None:
        """没配备用档：限流直接按 PROVIDER_ERROR 出去，不偷偷多打一次。"""
        vl = self.script_vl(_http_status(429, "Requests are throttled"))
        body = self.body_of(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/fb4.jpg", "event_id": "ev-fallback-off"}))
        self.assertEqual(body["code"], ec.PROVIDER_ERROR)
        self.assertEqual(vl.n, 1)

    async def test_text_path_switches_too(self) -> None:
        """意图理解那一路用的是另一个设置项，判据相同。"""
        await settings.set_many({"ALARM_FALLBACK_MODEL": "qwen-text-backup"})
        chat = self.script_chat(_http_status(503, "gateway down"), _intent_json())
        data = self.data(await self.client.post("/api/ai/intent", json={
            "message": "晚上10点后有人进店提醒我", "session_id": "sess-fb"}))
        self.assertGreaterEqual(chat.n, 3, "B-2：段1 + 段2 主档 + 段2 备用档")
        self.assertIn("qwen-text-backup", [k.get("model") for _s, _u, k in
                                           [(a, b, kw) for (a, b), kw in chat.calls]],
                      "文本那一路也要吃备用档")
        self.assertIn(data["status"], {"clarify", "pending_confirm", "saved"})

    async def test_other_flows_do_not_get_a_fallback_key(self) -> None:
        """备用档是按流程声明的：没声明的流程调用点一个字都不该变。"""
        from flows.badge_qc import prompt_parts as badge
        from flows.text_qc import prompt_parts as tqc
        for pp in (badge, tqc):
            self.assertNotIn("fallback", pp.llm_args(pp.nodes()[1]["node"]))


# ===========================================================================
# 本地上传件 —— 模拟页③「本地图片」推报警走的那条路
# ===========================================================================
class LocalImageRecognizeTest(_AlarmBase):
    """``image_file_id`` 与 ``image_url`` 二选一：上传件读字节内联送模型。

    任务入参里只许有 id 不许有 base64 —— 一张抓图内联后是十几万字节，存进任务行就是
    把之前压掉的写放大又请回来。所以这一份既断言模型吃到的是 data: 内联，也断言任务行
    里躺着的还是那个 32 位 id；取件尺子与 /api/ai/regions 共用 common/uploads 那一份。
    """

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        from common import uploads

        self.uploads = uploads
        self.updir = Path(self.tmpdir) / "uploads"
        self.updir.mkdir(parents=True, exist_ok=True)
        patch = mock.patch.object(uploads, "UPLOAD_DIR", self.updir)
        patch.start()
        self._patches.append(patch)
        # 1x1 PNG：够类型判断认成图片，不必往仓库里塞二进制素材
        self.png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
        self.fid = uuid.uuid4().hex
        (self.updir / f"{self.fid}.png").write_bytes(self.png)

    async def _submit(self, payload: dict) -> dict:
        return self.data(await self.client.post("/api/ai/tasks", json={
            "type": "alarm_recognize", "wait_secs": 20, "max_attempts": 1,
            "input": {"text": json.dumps(payload, ensure_ascii=False)},
        }))

    async def test_local_image_goes_inline_and_task_row_keeps_only_the_id(self) -> None:
        vl = self.script_vl(_perception_json())
        task = await self._submit({"image_file_id": self.fid, "event_id": "ev-local",
                                   "config": {"focus_events": ["人员进入"]}})
        self.assertEqual(task["status"], task_db.SUCCEEDED, task.get("error"))
        self.assertEqual(vl.n, 1)
        sent = vl.calls[-1][0][2]
        self.assertTrue(sent.startswith("data:image/png;base64,"), sent[:40])
        self.assertIn(base64.b64encode(self.png).decode(), sent)
        self.assertNotIn("127.0.0.1", sent)
        row = await task_repo.get(task["task_id"])
        stored = row.input["text"]
        self.assertIn(self.fid, stored)
        self.assertNotIn("base64", stored)
        self.assertLess(len(stored), 500, len(stored))

    async def test_missing_upload_fails_before_any_model_call(self) -> None:
        vl = self.script_vl(_perception_json())
        task = await self._submit({"image_file_id": "0" * 32, "event_id": "ev-local-gone"})
        self.assertEqual(task["status"], task_db.FAILED)
        self.assertIn(ec.IMAGE_UNAVAILABLE, task["error"])
        self.assertEqual(vl.n, 0)

    async def test_url_and_file_id_together_are_refused(self) -> None:
        vl = self.script_vl(_perception_json())
        task = await self._submit({"image_file_id": self.fid,
                                   "image_url": "http://img/1.jpg",
                                   "event_id": "ev-local-both"})
        self.assertEqual(task["status"], task_db.FAILED)
        self.assertIn("只能给一个", task["error"])
        self.assertEqual(vl.n, 0)

    async def test_oversized_upload_is_refused_before_the_call(self) -> None:
        vl = self.script_vl(_perception_json())
        with mock.patch.object(self.uploads, "MAX_IMAGE_BYTES", len(self.png) - 1):
            task = await self._submit({"image_file_id": self.fid, "event_id": "ev-local-big"})
        self.assertEqual(task["status"], task_db.FAILED)
        self.assertIn(ec.IMAGE_UNAVAILABLE, task["error"])
        self.assertEqual(vl.n, 0)


# ===========================================================================
# 感知那一次调用的 token 账 —— 「这一条报警花了多少」要实测，不能靠基线估
# ===========================================================================
class PerceptionUsageTest(_AlarmBase):
    """``perceive_image`` 的 token 账：步骤正文里的明细，和对外那格 ``usage`` 的总数。

    记账口开在 ``alarm_core.perceive`` → ``vl_completion(usage_out=…)`` 那一格，明细落在步骤表
    （``quality`` 那一层，编排台「步骤全文」读它）。对外的 ``usage`` 11-18 起也发 —— 宏视要按条
    对账 —— 但发的是任务行 ``flow_tasks.usage_*`` 那四列而不是步骤正文：列是按执行遍数累加的，
    重投那一遍的钱在正文里没有，在列里有。

    三次都没拿到合规结果时走的是失败信封，那格 ``data`` 过去天生是 ``None``，花掉的钱留在
    异常里而不是账上。现在 :meth:`common.result.Result.fail` 允许带一份小记账，这一路的失败
    正文里同样有 ``usage`` —— 形状、断言与「为什么并行不另抄进 trace」见
    :mod:`tests.alarm_usage_account_test`。
    """

    async def _recognize(self, event_id: str) -> dict:
        return self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/usage.jpg", "event_id": event_id,
            "config": {"focus_events": ["人员进入"]}}))

    async def test_one_alarm_bills_its_own_call(self) -> None:
        vl = self.script_vl_billing(_perception_json())
        data = await self._recognize("ev-usage-one")
        self.assertEqual(vl.n, 1)
        full = await task_repo.step_full(data["task_id"], "perceive_image")
        u = full["data"]["usage"]
        self.assertEqual((u["prompt"], u["completion"], u["total"], u["calls"]),
                         (1000, 200, 1200, 1))
        # 对外的四格是同一笔钱的另一种数法：正文带 total（= 输入 + 输出，不另记一遍），
        # 对外只给能相加、能换钱的三格数字加一个次数。
        self.assertEqual(data["usage"], {"tokens_prompt": 1000, "tokens_completion": 200,
                                         "tokens_cached": 0, "llm_calls": 1})

    async def test_the_receipt_of_an_async_submit_has_no_account_yet(self) -> None:
        """受理回执里没有 ``usage``：任务还没跑，发四个 0 会被读成「跑了但没消耗」。

        跑完之后同一条 ``event_id`` 在查询口就有账了 —— 这两份的差别是「还没花」和「花了」，
        对账的人要能一眼分得开，所以这里断言的是「键不存在」而不是「值为 0」。
        """
        vl = self.script_vl_billing(_perception_json())
        receipt = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/usage-async.jpg", "event_id": "ev-usage-async",
            "wait_secs": 0, "config": {"focus_events": ["人员进入"]}}))
        self.assertTrue(receipt["async"], receipt)
        self.assertNotIn("usage", receipt)
        self.assertEqual(vl.n, 0, "受理那一刻不该已经打上模型")
        await self.wait_status(receipt["task_id"], task_db.SUCCEEDED)
        got = self.data(await self.client.get("/api/ai/recognize/ev-usage-async"))
        self.assertEqual(got["usage"]["llm_calls"], 1, got)

    async def test_schema_retries_all_land_on_this_one_alarm(self) -> None:
        """回灌重试的那几遍钱也算在这一条报警头上，不是只记最后成功的那遍。

        替身每回报的数随次数变（第 N 回记 N 倍），所以「打了两遍」和「打了一遍记两遍」
        在这条用例里分得开。
        """
        vl = self.script_vl_billing(_perception_json(summary=""), _perception_json())
        data = await self._recognize("ev-usage-retry")
        self.assertEqual(vl.n, 2)
        u = (await task_repo.step_full(data["task_id"], "perceive_image"))["data"]["usage"]
        self.assertEqual((u["prompt"], u["completion"], u["total"], u["calls"]),
                         (3000, 600, 3600, 2))

    async def test_stand_in_bills_zero_calls_instead_of_nothing(self) -> None:
        """替身路径写「0 次」而不是留空：报表分得清「确实没花钱」和「没记账」。"""
        vl = self.script_vl_billing(_perception_json())
        task = self.data(await self.client.post("/api/ai/tasks", json={
            "type": "alarm_recognize", "wait_secs": 20, "max_attempts": 1,
            "input": {"text": json.dumps({"event_id": "ev-usage-stand"}, ensure_ascii=False),
                      "perception_stand_in": sim.perception_for("event:人员进入", "商铺/门店")}}))
        self.assertEqual(task["status"], task_db.SUCCEEDED, task.get("error"))
        self.assertEqual(vl.n, 0, "替身不该惊动视觉模型")
        full = await task_repo.step_full(task["task_id"], "perceive_image")
        self.assertEqual(full["data"]["usage"], {"calls": 0})


# ===========================================================================
# 出口那道占位符清洗（11-25）—— 三个真出口各自的关
# ===========================================================================
class PlaceholderGateTest(_AlarmBase):
    """模型把内部去标识写法抄进建议句时，客户拿到的那份不能带 ``[[``。

    判据写在**响应体**上而不是清洗函数上（函数那一层由 ``alarm_placeholder_test.py`` 钉）：
    这一份要钉的是「每个出口都真的接上了」—— 接口一四个分支、接口二的直调/查询/回调体。
    出处是 11-25 在宏视 ECS 上撞见的四条真回包。
    """

    async def test_intent_unsupported_reply_carries_no_placeholder(self) -> None:
        """接口一「做不到」那一句：建议句正是模型爱写占位符的地方。"""
        leaky = ('“人员聚集”要判人数与成团，静帧判不准；'
                 '建议改为"[[住址#1]]人员出现"或"[[住址#1]]人员聚集"')
        self.script_chat(_intent_json(supported=False, summary="",
                                      focus_events=[], unsupported_reason=leaky))
        body = self.body_of(await self.client.post(
            "/api/ai/intent", json={"message": "货架下面有人聚集就提醒我"}))
        self.assertEqual(body["code"], ec.NOT_SUPPORTED)
        self.assertNotIn("]]", json.dumps(body, ensure_ascii=False))
        # 剔完还得读得通（不是被遮成一串星号）：这句是客户在手机上看到的那一行
        self.assertIn('建议改为"该区域人员出现"', body["data"]["reply"])

    async def test_intent_confirm_reply_carries_no_placeholder(self) -> None:
        """确认屏那一路：模型写进 summary 的占位符也出不了口。"""
        self.script_chat(_intent_json(summary="[[住址#1]]有人进店时提醒您"))
        data = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "有人进店提醒我", "lang": "en",
                                    "session_id": "sess-ph-confirm"}))
        self.assertNotIn("]]", json.dumps(data, ensure_ascii=False))

    async def test_recognize_sync_query_and_callback_are_all_clean(self) -> None:
        """接口二三个出口共用一份声明：开关一处，直调、查询、回调体三处都过。"""
        leaky = "画面左下有行人跨入门槛，位置在[[住址#1]]附近"
        self.script_vl(_perception_json(rationale=leaky,
                                        summary="[[包裹#2]]被放在门口",
                                        detected_events=["人员进入"]))
        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/ph.jpg", "event_id": "ev-ph",
            "config": {"focus_events": ["人员进入"]}}))
        self.assertNotIn("]]", json.dumps(data, ensure_ascii=False))
        self.assertIn("该区域附近", data["rationale"])
        self.assertEqual(data["summary"], "该区域被放在门口")

        got = self.data(await self.client.get("/api/ai/recognize/ev-ph"))
        self.assertNotIn("]]", json.dumps(got, ensure_ascii=False))

        row = await task_repo.get(data["task_id"])
        payload = callback.build_payload(row, result=await outward.public_result(row))
        self.assertNotIn("]]", json.dumps(payload, ensure_ascii=False))

    async def test_the_words_the_user_set_are_not_rewritten(self) -> None:
        """清洗只动占位符那一段：用户原话照抄的 ``focus_hit`` 一个字节都不该变。"""
        self.script_vl(_perception_json(detected_events=["人员进入"]))
        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/ph2.jpg", "event_id": "ev-ph2",
            "config": {"focus_events": ["人员进入"]}}))
        self.assertEqual(data["focus_hit"], ["人员进入"])
        self.assertEqual(data["detected_events"], ["人员进入"])
        self.assertEqual(data["summary"], "一名人员进入店内")


# ===========================================================================
# 接口一收「界面上当前这份配置」（current，11-26）—— 先圈范围、再说要盯什么
# ===========================================================================
class CurrentConfigTest(_AlarmBase):
    """这一格修的是一个操作逻辑上的断层，不是加功能。

    以前 ``/api/ai/intent`` 只收一句话：客户在画面上圈的几何区域在接口这边无处安放，
    于是手机上圈手机的、接口回接口的，回包里的 config 也永远不带区域。
    判据按这个断层逐条钉：带过来要接得住、下一句不许把它抹掉、不带时老形状逐字节不变、
    形状不合在登记前就拒。
    """

    BOXES = [{"name": "门口", "bbox": [0.0, 0.2, 0.4, 0.6]},
             {"name": "店前", "bbox": [0.1, 0.7, 0.6, 0.95]}]

    async def test_the_regions_survive_a_sentence_about_events(self) -> None:
        """说一句「有人出现就提醒我」不能把客户刚圈的两块抹掉。"""
        chat = self.script_chat(_intent_json(focus_events=["人员出现"]))
        data = self.data(await self.client.post("/api/ai/intent", json={
            "message": "有人出现就提醒我", "session_id": "cur-1",
            "current": {"scene": "商铺/门店", "regions": self.BOXES}}))
        self.assertEqual(chat.n, 2)
        cfg = data["config"]
        self.assertEqual([r["name"] for r in cfg["regions"]], ["门口", "店前"])
        self.assertEqual(cfg["focus_events"], ["人员出现"])
        # 12-09 UAT 定的那句：**这条规则没绑块时，块名一个都不列**（列了就等于把它念成
        # 「只在这几块」，与下面那句「按整张画面都算」互相打脸）。配置里那两块照旧留着。
        self.assertNotIn("检测区域：", str(data["confirm_text"]),
                         f"圈过 ≠ 限定：{data['confirm_text']}")

    async def test_drawn_blocks_are_not_read_as_a_limit(self) -> None:
        """12-03 客户在 H5 上照出来的冲突：画面上圈过两块，规则却没绑 —— 屏上不能两套说法。

        钉的是改过之后的形状：**判定读规则里绑没绑**（``rule_regions``），文案不许把
        「画面上圈过」念成「这条规则只在这几块」。12-09 UAT 把那一半补上：没绑块时
        块名一个都不列，只留「按整张画面都算」那一句 —— 绑了的那条一个字都不许多说。
        """
        self.script_chat(_intent_json(focus_events=["人员出现"]))
        drawn = self.data(await self.client.post("/api/ai/intent", json={
            "message": "有人出现就提醒我", "session_id": "cur-limit-1",
            "current": {"scene": "商铺/门店", "regions": self.BOXES}}))
        self.assertIn("整张画面都算", str(drawn["confirm_text"]),
                      "没绑块时要把这层说破，否则与下面那句提示互相打脸")
        self.assertNotIn("检测区域：", str(drawn["confirm_text"]),
                         f"没绑块却列了块名：{drawn['confirm_text']}")
        self.assertEqual([r["name"] for r in drawn["config"]["regions"]], ["门口", "店前"],
                         "文案不列不等于把客户圈的块丢了")

        self.script_chat(_intent_json(
            focus_events=[{"label": "人员出现", "regions": ["门口"]}]))
        bound = self.data(await self.client.post("/api/ai/intent", json={
            "message": "只在门口那块有人出现就提醒我", "session_id": "cur-limit-2",
            "current": {"scene": "商铺/门店", "regions": self.BOXES}}))
        self.assertNotIn("整张画面都算", bound["confirm_text"],
                         "真绑了块，那句限定就是错的")
        self.assertEqual(bound["config"]["focus_events"],
                         [{"label": "人员出现", "regions": ["门口"]}],
                         "绑法一格没被文案改动带跑")

    async def test_a_sentence_about_the_window_keeps_the_blocks(self) -> None:
        """只说时间的一句话不该动区域：起点是界面那份，区域没被提到就原样留着。

        这条在 API 层用一次请求测（不带会话续跑那层变量），续跑那一半由
        :meth:`test_resume_keeps_the_blocks` 用同一份草稿接着测。
        """
        # 这一句抽出来的是「22:00~08:00 + 没说区域」—— 要验的就是没说的那部分不掉
        self.script_chat(_intent_json(focus_events=[], mute_events=[], mute_abstract=False,
                                      time_range={"start": "22:00", "end": "08:00"}))
        data = self.data(await self.client.post("/api/ai/intent", json={
            "message": "晚上10点到早上8点", "session_id": "cur-2",
            "current": {"regions": self.BOXES, "focus_events": ["人员出现"]}}))
        cfg = data["config"]
        self.assertEqual(tr_of(cfg)["start"], "22:00")
        self.assertEqual([r["name"] for r in cfg["regions"]], ["门口", "店前"],
                         "这句话没提区域，那两块就该还在")
        self.assertEqual(cfg["focus_events"], ["人员出现"], "起点里已有的事件不该掉")

    async def test_resume_keeps_the_blocks(self) -> None:
        """追问之后回来那一句也不该把区域抹掉（续跑走的是会话里那份草稿）。"""
        self.script_chat(_intent_json(focus_events=["人员出现"], time_range=None))
        first = self.data(await self.client.post("/api/ai/intent", json={
            "message": "有人出现就提醒我", "session_id": "cur-2b",
            "current": {"regions": self.BOXES}}))
        self.assertEqual(first["status"], "clarify")
        self.assertEqual(len(first["config"]["regions"]), 2)
        self.script_chat(_time_json("22:00", "08:00"), _no_new_events_json())
        second = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "晚上10点到早上8点", "session_id": "cur-2b"}))
        self.assertEqual(tr_of(second["config"])["start"], "22:00")
        self.assertEqual([r["name"] for r in second["config"]["regions"]], ["门口", "店前"])

    async def test_no_current_means_the_old_shape_byte_for_byte(self) -> None:
        """不带 current：回包 config 里没有 regions 这一格，形状与今天完全一致。

        12-07 起 config 里那格时段是 ``time_ranges``（列表，最多三段），老键 ``time_range``
        不再回 —— 这是这一版唯一变掉的键，其余逐字节照旧。"""
        self.script_chat(_intent_json())
        data = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "晚上10点以后有人进店提醒我", "session_id": "cur-3"}))
        self.assertNotIn("regions", data["config"])
        self.assertEqual(set(data["config"]),
                         {"scene", "focus_events", "mute_events", "mute_abstract",
                          "time_ranges", "region", "cross_day"} - {"cross_day"} | set())

    async def test_an_empty_selection_clears_the_blocks(self) -> None:
        """「全不选」要能真的清空：显式给空列表 = 变化，不给 = 没变化，两者得分开。"""
        self.script_chat(_intent_json())
        data = self.data(await self.client.post("/api/ai/intent", json={
            "message": "有人出现就提醒我", "session_id": "cur-4",
            "current": {"regions": self.BOXES}}))
        self.assertEqual(len(data["config"]["regions"]), 2)
        self.script_chat(_intent_json())
        off = self.data(await self.client.post("/api/ai/intent", json={
            "message": "整幅画面都管", "session_id": "cur-5",
            "current": {"regions": []}}))
        self.assertNotIn("regions", off["config"], "清空之后这一格整个不给")

    async def test_a_bad_box_is_refused_before_any_model_call(self) -> None:
        """坏框（x1≥x2）在门口就 400：这句话已经付过一次模型钱，别再让它跑一遍。"""
        chat = self.script_chat(_intent_json())
        r = await self.client.post("/api/ai/intent", json={
            "message": "有人出现就提醒我", "session_id": "cur-6",
            "current": {"regions": [{"name": "坏框", "bbox": [0.5, 0.5, 0.2, 0.9]}]}})
        self.assertEqual(chat.n, 0, "入参不合不该打模型")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["code"], ec.FIELD_MISSING)
        self.assertIn("bbox", str(r.json()["error"]))

    async def test_too_many_blocks_are_refused_with_the_shared_limit(self) -> None:
        """块数上限与接口二、与页面读的那一格是同一个数（8），两处不许漂。"""
        boxes = [{"name": f"区{i}", "bbox": [0.0, 0.0, 0.1, 0.1]} for i in range(9)]
        r = await self.client.post("/api/ai/intent", json={
            "message": "有人出现就提醒我", "session_id": "cur-7",
            "current": {"regions": boxes}})
        self.assertEqual(r.status_code, 400)
        self.assertIn("8", str(r.json().get("error")))

    def test_the_blocks_never_reach_the_prompt(self) -> None:
        """圈好的块一个字都不进提示词 —— 连名字都不给。

        走查撞出来的：给名字时模型把它们抄进 ``region``，下一环就按「区域对不上画面」反问客户，
        等于客户刚圈完框、系统回他一句「你说的是哪块」。几何这条链全程走代码，不经过模型。
        """
        draft = core.merge_draft(core.draft_default(), {"regions": self.BOXES})
        view = core._prompt_draft(draft)
        self.assertNotIn("regions", view)
        self.assertNotIn("门口", json.dumps(view, ensure_ascii=False))
        self.assertNotIn("0.2", json.dumps(view, ensure_ascii=False))
        # 正文里那一格（已确认草稿配置）也不该出现块名
        self.assertNotIn("机动车道", core._intent_system(draft, None))

    async def test_two_blocks_sharing_one_name_are_said_out_loud(self) -> None:
        """两块同名只会认第一块 —— 少掉那一块得当场说，不能让客户自己发现。

        块名是按块筛规则的键（``rule_regions`` 逐字比），所以 :func:`validate_regions`
        按名去重。客户在画面上画了两块、回包只剩一块，界面上看不出原因，读到的就是
        「我圈的框没了」。这一条钉的是**出声**：判据不改、也不拒收（公网现在就在发这种报文，
        把 200 改成 400 属于契约变更，不是补一句话）。
        """
        self.script_chat(_intent_json(focus_events=["人员出现"]))
        data = self.data(await self.client.post("/api/ai/intent", json={
            "message": "有人出现就提醒我", "session_id": "cur-dup1",
            "current": {"regions": [{"name": "门口", "bbox": [0.0, 0.2, 0.4, 0.6]},
                                    {"name": "门口", "bbox": [0.5, 0.2, 0.9, 0.6]}]}}))
        self.assertEqual([r["name"] for r in data["config"]["regions"]], ["门口"],
                         "仍然只认第一块，去重这条口径不动")
        self.assertIn("门口", data["note"])
        self.assertIn("只认第一块", data["note"])

    async def test_three_blocks_sharing_one_name_are_listed_once(self) -> None:
        """三块挤在同一个名字上，也只点那一个名字，不念三遍。"""
        self.script_chat(_intent_json(focus_events=["人员出现"]))
        data = self.data(await self.client.post("/api/ai/intent", json={
            "message": "有人出现就提醒我", "session_id": "cur-dup2",
            "current": {"regions": [{"name": "店前", "bbox": [0.0, 0.7, 0.3, 0.95]}] * 3}}))
        self.assertEqual(len(data["config"]["regions"]), 1)
        self.assertEqual(data["note"].count("店前"), 1, data["note"])

    async def test_distinct_block_names_add_no_note(self) -> None:
        """名字各不相同时整格不给：这一句只在水火里出现，老形状逐字节不变。"""
        self.script_chat(_intent_json(focus_events=["人员出现"]))
        data = self.data(await self.client.post("/api/ai/intent", json={
            "message": "有人出现就提醒我", "session_id": "cur-dup3",
            "current": {"regions": self.BOXES}}))
        self.assertNotIn("note", data)


# ===========================================================================
# 整屏按 lang（11-25）—— 从请求打到响应
# ===========================================================================
class LocalizeGateTest(_AlarmBase):
    """客户那一屏是不是跟着 ``lang`` 走，只在真 HTTP 那一层才判得准。

    判据三条，一条都不能少：**外语屏不再出现整句中文**、**回传值与落库值仍是中文原词**、
    **中英流量一次多余调用都不发**（现状基线与那 8 句校对过的常量都不该被动）。
    """

    TH = json.dumps({"note": "เวลาเริ่มต้น 22:00 ถึง 08:00 ของวันถัดไป",
                     "confirm_text": "ตั้งค่า: 22:00 ถึง 08:00 ของวันถัดไป เน้น: คนเข้าร้าน",
                     "reply": "ตั้งค่า: 22:00 ถึง 08:00 ของวันถัดไป",
                     # display 里出现过的规范值按先后去重：scene → focus → mute，三格都要有
                     "names_display": ["ร้านค้า", "คนเข้าร้าน", "สัตว์เลี้ยง"],
                     # 那一排「改哪儿」每轮都出（12-10），所以它也跟着这一屏翻一遍：
                     # 替身不带上这格，本地化就判「条数不是 3」→ 白回灌一次调用
                     "options_display": ["เปลี่ยนช่วงเวลา", "เปลี่ยนพื้นที่ตรวจจับ",
                                          "เปลี่ยนวิธีเรียกเหตุการณ์"]}, ensure_ascii=False)

    async def test_thai_screen_comes_back_in_thai(self) -> None:
        chat = self.script_chat(_intent_json(), self.TH)
        data = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "打烊后有人进店提醒我", "lang": "th",
                                    "session_id": "loc-th"}))
        self.assertEqual(chat.n, 3, "除 understand 那一次，本地化该正好多发一次")
        self.assertIn("ตั้งค่า", data["confirm_text_display"])
        self.assertIn("根据您的描述", str(data["reply"]), "主格是中文底稿（正常确认气泡三段式）")
        self.assertNotIn("根据您的描述", str(data["reply_display"]), "外语屏读的是改写那格")
        # 取值一个字不动：那是落库的键，也是回传要精确比对的键
        self.assertEqual(data["config"]["focus_events"], ["人员进入"])
        self.assertEqual(tr_of(data["config"])["start"], "22:00")

    async def test_the_display_layer_follows_the_screen_too(self) -> None:
        """整屏翻了、display 留中文 = 同一屏两种语言（11-25 首测漏在这一格）。"""
        self.script_chat(_intent_json(), self.TH)
        data = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "打烊后有人进店提醒我", "lang": "th",
                                    "session_id": "loc-th-display"}))
        self.assertEqual(data.get("display", {}).get("focus_events"), ["คนเข้าร้าน"])
        self.assertEqual(data.get("display", {}).get("scene"), "ร้านค้า")
        self.assertEqual(data["config"]["mute_events"], ["宠物出现"], "落库值不动")

    async def test_chinese_and_english_screens_make_no_extra_call(self) -> None:
        for lang in ("", "cn", "en"):
            chat = self.script_chat(_intent_json())
            data = self.data(await self.client.post(
                "/api/ai/intent", json={"message": "打烊后有人进店提醒我", "lang": lang,
                                        "session_id": f"loc-{lang or 'none'}"}))
            self.assertEqual(chat.n, 2, f"lang={lang!r} 不该多打一次")
            self.assertEqual(data["status"], "pending_confirm")
            self._patches.pop().stop()

    async def test_localization_never_breaks_the_answer(self) -> None:
        """本地化那一次调用炸了，这一屏仍然是正常回包（退到英文底稿，不是空、不是报错）。"""
        class Boom:
            def __init__(self, *a, **k):
                self.n = 0
                self.seen = []

            async def __call__(self, system, user, **k):
                self.n += 1
                self.seen.append(system)
                # B-2：段1 要的是 intent 那份，段2 才是抽取结果；第三次才是本地化
                if SEM_MARK in str(system):
                    return json.dumps({"intent": {"subject": "人", "subject_base": "人",
                                                  "direction": "present", "place": "",
                                                  "place_regions": [], "subject_scope": "single",
                                                  "openable": False, "end_topic": False,
                                                  "evidence": {"subject": "人", "direction": "",
                                                               "place": ""}}},
                                      ensure_ascii=False)
                if "界面文案本地化" in str(system):
                    raise RuntimeError("网关 502")     # 要炸的是本地化那一次
                return _intent_json()

        boom = Boom()
        self._patches.append(mock.patch("common.alarm_core.chat_completion", new=boom))
        self._patches[-1].start()
        body = self.body_of(await self.client.post(
            "/api/ai/intent", json={"message": "打烊后有人进店提醒我", "lang": "th",
                                    "session_id": "loc-boom"}))
        self.assertEqual(body["code"], ec.SUCCESS, body)
        self.assertEqual(body["data"]["status"], "pending_confirm")
        self.assertIn("Set as:", body["data"]["confirm_text_display"], "改写没成时留英文底稿，不能空着")
        self.assertIn("你希望设置为", body["data"]["confirm_text"], "主格恒中文底稿")


class ResetTurnTest(_AlarmBase):
    """「重新开始」那颗按钮（11-30 加）：结束这一次对话，不动已保存的配置。

    为什么要有服务端这一脚：以前前端自己把会话号一清就完事，可服务端那条挂在等回答上的
    任务还活着 —— 它会占住这个会话直到三天后过期。所以 reset 由服务端取消挂起、换一个全新
    会话号，屏上留的是接口自己回的那一句。
    """

    async def _reset(self, session=None, lang=None):
        body = {"message": "重新开始", "action": "reset"}
        if session:
            body["session_id"] = session
        if lang:
            body["lang"] = lang
        return self.data(await self.client.post("/api/ai/intent", json=body))

    async def test_reset_cancels_the_pending_turn_and_hands_back_a_new_session(self) -> None:
        self.script_chat(_intent_json())
        before = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "晚上10点以后有人进店提醒我",
                                    "session_id": "sess-reset-1"}))
        self.assertEqual(before["status"], "pending_confirm")

        after = await self._reset(session="sess-reset-1")
        self.assertEqual(after["status"], "clarify")
        self.assertIn("重新开始", after["reply"])
        self.assertNotEqual(after["session_id"], "sess-reset-1",
                            "换了会话号才算全新开始：下一句不会带着刚才那半截草稿")
        row = await task_repo.get(before["task_id"])
        self.assertEqual(row.status, task_db.CANCELED,
                         "旧挂起行必须当场关掉，不然是它在占这个会话")

    async def test_confirming_an_already_saved_turn_replays_the_same_result(self) -> None:
        """已保存的会话再点「确认」：重放同一份 saved，不再开一轮（12-08 DEV TC-IFC-010）。

        以前第三句「确认」因为会话里没有挂起行，被当成**新需求**送去抽取，回的是
        ``clarify`` 又问一遍 —— 同一个动作两次结果不一样，而点确认这件事本身不带新信息。
        用例期望写得很具体：第3步仍 ``saved``、两次 ``config`` 完全一致、不产生新规则。
        """
        self.script_chat(_intent_json())
        await self.client.post("/api/ai/intent", json={
            "message": "晚上10点以后有人进店提醒我", "session_id": "sess-dup-confirm"})
        first = self.data(await self.client.post("/api/ai/intent", json={
            "message": "确认", "action": "confirm", "session_id": "sess-dup-confirm"}))
        self.assertEqual(first["status"], "saved", first)

        again = self.data(await self.client.post("/api/ai/intent", json={
            "message": "确认", "action": "confirm", "session_id": "sess-dup-confirm"}))
        self.assertEqual(again["status"], "saved", f"重复确认被当成新需求：{again}")
        self.assertEqual(again["config"], first["config"],
                         "两次确认返回的 config 必须一致（用例原话：无漂移）")

    async def test_reset_leaves_a_saved_turn_alone(self) -> None:
        """已保存的那一份不受影响：我方不落规则库，保存动作只把契约字段回给调用方。"""
        self.script_chat(_intent_json())
        await self.client.post("/api/ai/intent", json={
            "message": "晚上10点以后有人进店提醒我", "session_id": "sess-reset-2"})
        saved = self.data(await self.client.post("/api/ai/intent", json={
            "message": "确认", "action": "confirm", "session_id": "sess-reset-2"}))
        self.assertEqual(saved["status"], "saved")

        after = await self._reset(session="sess-reset-2")
        self.assertEqual(after["status"], "clarify")
        row = await task_repo.get(saved["task_id"])
        self.assertEqual(row.status, task_db.SUCCEEDED,
                         "已经跑完的那一轮不该被「重新开始」改动状态")

    async def test_reset_without_any_pending_turn_still_answers(self) -> None:
        """没谈过也能点：回同一句引导，会话号是新的，config 是空草稿。"""
        after = await self._reset()
        self.assertEqual(after["status"], "clarify")
        self.assertIn("重新开始", after["reply"])
        self.assertEqual(after["config"]["focus_events"], [])

    async def test_the_reset_sentence_follows_the_language(self) -> None:
        """这一句也是程序文案：外语屏要跟着改写，不能留一句汉字。"""
        thai = json.dumps({"reply": "เริ่มการสนทนาใหม่", "question": "เริ่มการสนทนาใหม่"},
                          ensure_ascii=False)
        self.script_chat(thai)
        after = await self._reset(lang="th")
        self.assertIn("เริ่มการสนทนาใหม่", after["reply_display"])
        self.assertFalse(any("一" <= ch <= "鿿" for ch in after["reply_display"]),
                         f"这一屏那一版不该留汉字：{after['reply_display']}")


class PixelBoxTest(_AlarmBase):
    """像素框与尺寸：11-30 起**尺寸是我方从图头量到的**，不再是入参。

    以前 ``image_width`` / ``image_height`` 由调用方带、我方只回显，而 ``pixel_bbox`` 只在
    他们主动声明时才给 —— 图是我们下载的，尺寸本来就是我们手里的事实，实测 200 条任务里
    只有 6 条声明过，剩下 194 条明明能算却拿不到像素框。现在入参撤掉，出参那两格给的是
    **量到的值**（老前端一行都不用改），``pixel_bbox`` 也只依赖它。
    """

    def _real_fetch(self, w: int = 640, h: int = 720):
        """替身取图口：回一份**真能读出尺寸**的内联图（尺寸现造，不靠手拼的假头）。"""
        import io

        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (w, h), (180, 40, 40)).save(buf, format="PNG")
        url = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()

        async def fetch(_url: str) -> str:
            return url
        return fetch

    async def _one(self, *, fetch=None, **over):
        body = {"image_url": "http://img/pb.jpg", "event_id": f"pb-{uuid.uuid4().hex[:8]}",
                "config": {"focus_events": ["人员进入"], "mute_events": []}}
        body.update(over)
        self.script_vl(_perception_json())
        cm = mock.patch("common.alarm_core.inline_image", new=fetch) if fetch else None
        if cm:
            cm.start()
            self.addCleanup(cm.stop)
        return self.data(await self.client.post("/api/ai/recognize", json=body))

    async def test_measured_size_drives_both_echo_and_pixel_box(self) -> None:
        """调用方什么都不声明：量到的尺寸同时填进 ``image_width/height`` 和 ``pixel_bbox``。"""
        data = await self._one(fetch=self._real_fetch(640, 720))
        self.assertEqual([data["image_width"], data["image_height"]], [640, 720])
        self.assertEqual(data["measured_size"], [640, 720])
        box = data["targets"][0]["bbox"]
        self.assertEqual(data["targets"][0]["pixel_bbox"],
                         [round(box[0] * 640), round(box[1] * 720),
                          round(box[2] * 640), round(box[3] * 720)],
                         "像素 = 归一值 × 量到的宽或高，四角一起给")

    async def test_the_declared_dimensions_are_no_longer_input(self) -> None:
        """入参里这两个键已经撤掉：传了也不生效，回包给的是我们量到的数。

        钉这一条是因为"传了被忽略"和"传了被采信"在报文上看不出差别，只有断言能钉住 ——
        采信对方声明的话，一旦他们按缩放前的尺寸填，像素框会整体偏。
        """
        data = await self._one(fetch=self._real_fetch(320, 240),
                               image_width=640, image_height=720)
        self.assertEqual([data["image_width"], data["image_height"]], [320, 240])
        self.assertEqual(data["measured_size"], [320, 240])

    async def test_no_pixel_box_when_the_picture_cannot_be_measured(self) -> None:
        """量不到尺寸（假地址、替身演示那条）：不凭空造，三处都不给 / 给 null。"""
        for over in ({}, {"image_width": 640, "image_height": 720}):
            data = await self._one(**over)
            self.assertNotIn("pixel_bbox", data["targets"][0], f"{over} 还给了像素框")
            self.assertNotIn("measured_size", data, f"{over} 还给了量到的尺寸")
            self.assertIsNone(data["image_width"], f"{over} 凭空填了宽度")

    async def test_the_verdict_still_uses_the_normalized_box(self) -> None:
        """加了这些格也不许换算法：量到尺寸与量不到时，``in_region`` 必须逐条一致。"""
        regions = [{"name": "门口", "bbox": [0.0, 0.0, 0.5, 0.5]}]
        plain = await self._one(config={"focus_events": ["人员进入"], "regions": regions})
        with_px = await self._one(fetch=self._real_fetch(640, 720),
                                  config={"focus_events": ["人员进入"], "regions": regions})
        self.assertEqual([t["in_region"] for t in plain["targets"]],
                         [t["in_region"] for t in with_px["targets"]])
        self.assertEqual(with_px["targets"][0]["pixel_bbox"], [64, 144, 192, 432])


class RecognizeLocalizeTest(_AlarmBase):
    """接口二的归因句按 ``lang`` 出单语底稿 + 非中英改写（11-26）。

    宏视问题记录第 11 条剩下的那一半：识别结果里 ``summary`` / ``rationale`` 是模型按 lang
    写的，本来就跟着语种走；``business_reason`` 是程序拼的，以前主干硬编中文、只有依据句和
    疑似句有英文分支，于是 ``lang=en`` 拿到的也是「命中重点关注事件：人员经过 (basis: …)」
    这种**中文主干配英文括弧**（同一张双目图实测）。

    判据四条：**中文句子逐字不变**（现状基线与契约测线钉的就是它）、**中英流量一次多余调用都不发**、
    **非中英的程序骨架是本屏文字**、**改写不过闸时落的是英文底稿而不是混排**。
    最后一句要说清判的是什么：``focus_hit`` 收的是**用户自己写的那条规则原文**（11-23 定的
    口径「他配的是什么就看到什么」），中文规则配外语屏时那一截本来就该是汉字 —— 所以拦的是
    「整句没翻」（本族文字一个都没有），不是「句子里出现汉字」。取值一格都不动。
    """

    #: 程序写的中文骨架，出现在外语屏上就是没翻。
    #: 这几串跟着 12-09 文案那一族一起换（推送那几句从「未配置关注事件/画面无有价值目标」
    #: 改成用户读得懂的说法）—— 骨架漏一条，这一族就悄悄变成"外语屏永远绿"。
    ZH_SKELETON = ("命中重点关注事件", "命中勿扰事件", "拍摄时间不在检测时间段内",
                   "未命中任何重点关注事件", "这条规则没设要关注的事件", "是否提醒由系统规则判定",
                   "这些要盯的目标", "先按有没有出现判", "这次按下限判")

    async def _recognize(self, *, lang=None, focus=("人员进入",), time_range=None,
                         captured="2025-06-06T13:52:58+08:00", tag=""):
        body = {"image_url": "http://img/loc.jpg", "event_id": f"ev-loc-{tag}",
                "device_id": "94474111", "captured_at": captured,
                "config": {"focus_events": list(focus), "mute_events": []}}
        if lang is not None:
            body["lang"] = lang
        if time_range is not None:
            # 这个辅助函数一直收的是单个窗；发出去时按新契约给列表
            body["config"]["time_ranges"] = [time_range]
        return self.data(await self.client.post("/api/ai/recognize", json=body))

    async def test_the_chinese_sentence_is_untouched_and_costs_nothing(self) -> None:
        """不传 lang = 现状基线：句子逐字不变，而且一次改写都不发。"""
        self.script_vl(_perception_json())
        chat = self.script_chat()
        data = await self._recognize(tag="cn")
        self.assertEqual(data["business_reason"], "命中重点关注事件：人员进入")
        self.assertEqual(chat.n, 0, "中文流量不该多打一次调用")

    async def test_the_english_base_is_one_language_not_a_mix(self) -> None:
        """这一条就是混排本身：以前 lang=en 的主干是中文。"""
        self.script_vl(_perception_json())
        chat = self.script_chat()
        data = await self._recognize(lang="en", tag="en")
        self.assertIn("Matched watch events", data["business_reason_display"])
        self.assertFalse(any(k in data["business_reason_display"] for k in self.ZH_SKELETON),
                         f"这一屏那一版的骨架不该是中文：{data['business_reason_display']}")
        self.assertEqual(chat.n, 0, "英文底稿是校对过的常量，不用再翻一遍")

    async def test_thai_reason_comes_back_in_thai(self) -> None:
        """非中英才改写。改写这一刀发在步骤里，三出口读的都是这一份步骤正文。"""
        self.script_vl(_perception_json())
        # 用户那条规则是他自己用中文写的，译文里原样念它是正确的（见类注释）
        reply = json.dumps({"business_reason": "พบเหตุการณ์เฝ้าระวัง: 人员进入",
                            "names_display": ["คนเข้าร้าน", "ร้านค้า"]},
                           ensure_ascii=False)
        chat = self.script_chat(reply)
        data = await self._recognize(lang="th", tag="th")
        self.assertEqual(chat.n, 1, "除改写这一次，识别链路不该再打文本模型")
        self.assertIn("พบเหตุการณ์เฝ้าระวัง", data["business_reason_display"])
        # 取值一格都不动：那是宏视下游求交集与回传要精确比对的键
        self.assertEqual(data["focus_hit"], ["人员进入"])
        self.assertEqual(data["detected_events"], ["人员进入"])
        # 模型写的那两句归模型，本地化不许替它重写
        self.assertEqual(data["summary"], "一名人员进入店内")

    async def test_an_untranslated_rewrite_is_refused(self) -> None:
        """整句没翻（一个泰文字都没有）：拦下来，落的是英文底稿，不是这句中文。"""
        self.script_vl(_perception_json())
        self.script_chat(json.dumps(
            {"business_reason": "命中重点关注事件：人员进入",
             "names_display": ["คนเข้าร้าน", "ร้านค้า"]}, ensure_ascii=False))
        data = await self._recognize(lang="th", tag="bad")
        self.assertIn("Matched watch events", data["business_reason_display"])
        self.assertNotIn("พบ", data["business_reason_display"])

    async def test_the_clocks_must_survive_the_rewrite(self) -> None:
        """屏上那句外语里的钟点必须和 config 同一份；写错了就整句回落。"""
        self.script_vl(_perception_json())
        self.script_chat(json.dumps(
            {"business_reason": "เวลาตรวจไม่อยู่ในช่วง 12:00 ถึง 12:00",
             "names_display": ["คนเข้าร้าน", "ร้านค้า"]}, ensure_ascii=False))
        data = await self._recognize(lang="th", focus=("包裹出现",),
                                     time_range={"start": "22:00", "end": "08:00"},
                                     captured="2025-06-06T12:00:00+08:00", tag="clock")
        reason = data["business_reason_display"]
        self.assertIn("22:00", reason, "回落的那句要还带着 config 里那两个钟点")
        self.assertIn("08:00", reason)
        self.assertIn("next day", reason, "跨天必须说破，和中文那句同一把尺子")  # reason = _display 那一版
        self.assertNotIn("12:00", reason, "模型自己补的钟点不许留在屏上")


    async def test_a_half_translated_line_is_refused(self) -> None:
        """翻了一半的译文不许发：汉字只允许是用户自己写的规则名或画面报告过的标签。

        11-28 在 ECS 上实测撞到的原句：``ตรงกับการแจ้งเตือน重点关注``——
        ``重点关注`` 是我方术语，不是引用，属于没翻完。整句退回英文底稿，比发一句
        泰文里嵌着一个没人解释过的中文词强。
        """
        self.script_vl(_perception_json())
        self.script_chat(json.dumps(
            {"business_reason": "ตรงกับการแจ้งเตือน重点关注: 人员进入 "
                                "(อ้างอิงจาก: การปรากฏตัวของบุคคล)",
             "names_display": ["คนเข้าร้าน", "ร้านค้า"]}, ensure_ascii=False))
        data = await self._recognize(lang="th", tag="stray")
        self.assertIn("Matched watch events", data["business_reason_display"])
        self.assertNotIn("แจ้งเตือน", data["business_reason_display"], "回落就不该留下那句半生不熟的")
        self.assertIn("命中重点关注事件", data["business_reason"], "主格恒中文底稿")

    async def test_quoting_the_users_own_rule_name_is_allowed(self) -> None:
        """同一个位置换成用户自己写的那条规则名（在取值清单里），就该收下。"""
        self.script_vl(_perception_json())
        self.script_chat(json.dumps(
            {"business_reason": "ตรงกับเหตุการณ์เฝ้าระวัง: 人员进入 "
                                "(อ้างอิงจากรูปภาพหนึ่งเฟรม)",
             "names_display": ["คนเข้าร้าน", "ร้านค้า"]}, ensure_ascii=False))
        data = await self._recognize(lang="th", tag="quote-ok")
        self.assertIn("ตรงกับเหตุการณ์เฝ้าระวัง", data["business_reason_display"])
        self.assertIn("人员进入", data["business_reason_display"], "用户写的那条原话该照留")



class WatchTargetsTest(_AlarmBase):
    """点名要坐标（宏视 11-27：「画框，要有指定对象才出对象坐标的功能」）。

    判据三条：**按客户自己写的说法回**（不改写，否则他下游的键对不上）、**没认出来就整条
    不出现**（不是回一个空框让人照着画）、**没点名的请求一分不多花**（那段附加句不拼进去）。
    坐标不另起一套口径：框是从 ``targets[].bbox`` 现取的，和 ``config.regions`` 同一把尺子。
    """

    _TARGETS = [{"label": "骑电动车的人", "base": "车", "base_code": "Vehicle",
                 "bbox": [0.10, 0.20, 0.40, 0.90], "confidence": 0.9},
                {"label": "行人", "base": "人", "base_code": "Person",
                 "bbox": [0.60, 0.30, 0.80, 0.85], "confidence": 0.8}]

    def _reply(self, attr):
        return _perception_json(detected_events=["人员出现", "电动车骑行"],
                                targets=list(self._TARGETS),
                                **({"watch_targets": attr} if attr is not None else {}))

    async def _run(self, watch, attr):
        self.script_vl(self._reply(attr))
        cfg = {"focus_events": ["人员出现"]}
        if watch is not None:
            cfg["watch_objects"] = watch
        return self.body_of(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img.invalid/w.jpg",
            "event_id": "wt-" + str(abs(hash((str(watch), str(attr)))) % 99999),
            "captured_at": "2026-11-27T10:00:00+08:00", "config": cfg}))

    async def test_a_named_object_comes_back_with_its_boxes(self) -> None:
        body = await self._run(["电动车"], {"电动车": [0]})
        self.assertTrue(body["ok"], body)
        got = body["data"]["watch_targets"]
        self.assertEqual([(g["name"], [t["bbox"] for t in g["targets"]]) for g in got],
                         [("电动车", [[0.10, 0.20, 0.40, 0.90]])])
        # 基础类别跟着一起回来：他按类别决定画不画，不用再去比 label 的写法
        self.assertEqual(got[0]["targets"][0]["base_code"], "Vehicle")

    async def test_an_object_the_frame_did_not_show_is_absent_not_empty(self) -> None:
        """名单里有、画面里没有：那一整条不出现。空框会被照着画出一个不存在的目标。"""
        body = await self._run(["电动车", "火焰"], {"电动车": [0]})
        names = [g["name"] for g in body["data"]["watch_targets"]]
        self.assertEqual(names, ["电动车"], "没认出来的说法不该占一条")

    async def test_a_made_up_name_or_a_bad_index_is_dropped(self) -> None:
        """名单外的键（模型自己加的）与越界下标都不许把框发出去 —— 和区域归属同一把尺子。"""
        body = await self._run(["电动车"], {"电动车": [0, 9], "未知物体": [1]})
        got = body["data"]["watch_targets"]
        self.assertEqual([(g["name"], len(g["targets"])) for g in got], [("电动车", 1)])

    async def test_nothing_named_adds_no_field_and_no_prompt(self) -> None:
        """没点名：出口不多一格，提示词里那段附加句也不拼（没点的流量一分不多花）。"""
        seen = []

        async def spy(system, user, image_url, **kw):
            seen.append(user)
            return self._reply(None)

        with mock.patch("common.alarm_core.vl_completion", new=spy):
            for watch in (None, ["电动车"]):
                cfg = {"focus_events": ["人员出现"]}
                if watch:
                    cfg["watch_objects"] = watch
                await self.client.post("/api/ai/recognize", json={
                    "image_url": "http://img.invalid/w2.jpg",
                    "event_id": "wt-note-" + str(len(seen)), "config": cfg})
        self.assertNotIn("watch_targets", seen[0], "没点名也追加了那段附加句")
        self.assertIn("watch_targets", seen[1])
        self.assertIn("电动车", seen[1], "名单没传给模型")
        self.assertIn("你不要另外输出任何坐标数字", seen[1], "又让模型自己报坐标了")

    async def test_an_over_long_name_is_refused_not_silently_cut(self) -> None:
        """形状闸门与事件标签同一把尺子；超条数是当场拒（400 + 信封），不是悄悄丢掉最后几条。"""
        resp = await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img.invalid/w3.jpg", "event_id": "wt-shape",
            "config": {"watch_objects": ["门口停着的那辆红色的三轮电动货车带篷的"]}})
        self.assertEqual(resp.status_code, 400, resp.text[:200])
        body = resp.json()
        self.assertFalse(body["ok"], body)
        self.assertIn("watch_objects", str(body), "拒的原因没指到那一格，客户要猜半天")

    async def test_the_field_is_conditional_in_the_contract(self) -> None:
        """带了点名的请求，出口键集 = 声明的契约 + 那几格计量；没带时 watch_targets 不出现。"""
        from flows import FLOW_REGISTRY
        declared = set(FLOW_REGISTRY["alarm_recognize"]["output"]["fields"])
        self.assertIn("watch_targets", declared, "契约声明里没这一格，查询口与回调会把它剔掉")
        body = await self._run(["电动车"], {"电动车": [0]})
        self.assertIn("watch_targets", body["data"])


class IntentRuleBindingTest(_AlarmBase):
    """接口一也收「这一条只在哪几块里算」（11-30 直接动契约，不等客户确认形状）。

    接口二早就收了对象写法，接口一却只回字符串 —— 于是「店门口只盯人员」这句话在 APP
    侧配不出来：客户圈了块、说了地点，回来还是两条全局规则，推不推跟那几块没关系。
    现在两边同一个形状，客户把接口一回的 config 原样带去接口二就能生效。
    """

    _REGIONS = [{"name": "店门口", "bbox": [0.0, 0.2, 0.5, 0.6]},
                {"name": "路边", "bbox": [0.4, 0.7, 1.0, 1.0]}]

    async def _ask(self, reply, sid, current=None):
        self.script_chat(reply)
        body = {"message": "店门口有人出现就提醒，路边有车辆出现也提醒", "session_id": sid}
        if current is not None:
            body["current"] = current
        return self.body_of(await self.client.post("/api/ai/intent", json=body))

    async def test_bindings_survive_into_the_echoed_config(self) -> None:
        cur = {"scene": "商铺/门店", "focus_events": [], "mute_events": [],
               "regions": self._REGIONS}
        reply = _intent_json(focus_events=[{"label": "人员出现", "regions": ["店门口"]},
                                           {"label": "车辆出现", "regions": ["路边"]}],
                             mute_events=[])
        body = await self._ask(reply, "sess-bind-1", cur)
        rules = body["data"]["config"]["focus_events"]
        self.assertEqual(rules, [{"label": "人员出现", "regions": ["店门口"]},
                                 {"label": "车辆出现", "regions": ["路边"]}])
        # 确认文案念的还是那两个写法本身，不会因为换成对象形状就少念一条
        for word in ("人员出现", "车辆出现"):
            self.assertIn(word, body["data"]["confirm_text"] or body["data"]["reply"])

    async def test_a_block_name_that_was_never_drawn_widens_not_silences(self) -> None:
        """模型编了一块没圈过的名字：这条规则退回全局，而不是变成一条永远不响的。

        方向必须是「放宽」——收窄等于该报的不报，而「我们认不出那个名字」并不等于
        「客户不想在那块之外报」。接口二对同样的错法是 400，因为那是客户自己写的；
        这一路的块名是模型写的，拒不了客户的请求，只能就地放宽。
        """
        cur = {"scene": "商铺/门店", "focus_events": [], "mute_events": [],
               "regions": self._REGIONS}
        reply = _intent_json(focus_events=[{"label": "人员出现", "regions": ["大门口"]}])
        body = await self._ask(reply, "sess-bind-2", cur)
        self.assertEqual(body["data"]["config"]["focus_events"], ["人员出现"])

    async def test_the_same_label_written_twice_keeps_the_narrower_binding(self) -> None:
        """先一句「有人就提醒」、后一句「店门口只盯人员」：后一句是在收窄，要赢。"""
        cur = {"scene": "商铺/门店", "focus_events": ["人员出现"], "mute_events": [],
               "regions": self._REGIONS}
        reply = _intent_json(focus_events=[{"label": "人员出现", "regions": ["店门口"]}])
        body = await self._ask(reply, "sess-bind-3", cur)
        self.assertEqual(body["data"]["config"]["focus_events"],
                         [{"label": "人员出现", "regions": ["店门口"]}])

    async def test_the_addition_pass_does_not_flatten_bindings(self) -> None:
        """补抽那一遍（只问「这句说了哪些事件」）回的是裸字符串，不许把标好的块抹掉。

        12-01 真链路两句连调撞到的正是这一格：并集用 ``rule_items(两份拼一起)``，
        主正文好不容易写出的 ``{label, regions}`` 在补抽那份字符串面前退化，
        客户第二句换了块、界面上的检测区域还停在第一句那块。并集换成
        :func:`common.alarm_core.merge_rule_lists` —— 同一个标签取块的并集，
        新出现且没提地点的仍然落成字符串。
        """
        cur = {"scene": "商铺/门店",
               "focus_events": [{"label": "人员出现", "regions": ["店门口"]}],
               "mute_events": [], "regions": self._REGIONS}
        self.script_chat(
            _intent_json(focus_events=[{"label": "人员出现", "regions": ["店门口"]},
                                       {"label": "车辆出现", "regions": ["路边"]}]),
            _events_only_json(focus=["人员出现", "车辆出现"]))
        body = self.body_of(await self.client.post(
            "/api/ai/intent",
            json={"message": "路边有车辆出现也提醒", "session_id": "sess-bind-5",
                  "current": cur}))
        self.assertEqual(body["data"]["config"]["focus_events"],
                         [{"label": "人员出现", "regions": ["店门口"]},
                          {"label": "车辆出现", "regions": ["路边"]}])

    async def test_plain_string_rules_still_come_back_as_strings(self) -> None:
        """没提地点的一句：形状与今天逐字相同，不多这一层。"""
        cur = {"scene": "商铺/门店", "focus_events": [], "mute_events": [],
               "regions": self._REGIONS}
        body = await self._ask(_intent_json(focus_events=["人员出现"]), "sess-bind-4", cur)
        self.assertEqual(body["data"]["config"]["focus_events"], ["人员出现"])

    async def test_what_interface_one_echoes_is_what_interface_two_reads(self) -> None:
        """闭环：接口一回的那份 config 原样发给接口二，绑定就生效（不用客户二次翻译）。"""
        cur = {"scene": "商铺/门店", "focus_events": [], "mute_events": [],
               "regions": self._REGIONS}
        echoed = (await self._ask(_intent_json(
            focus_events=[{"label": "人员出现", "regions": ["店门口"]}]),
            "sess-bind-5", cur))["data"]["config"]
        self.script_vl(_perception_json(
            detected_events=["人员出现"],
            targets=[{"label": "行人", "bbox": [0.60, 0.80, 0.80, 0.95], "confidence": 0.9}],
            event_targets={"人员出现": [0]}))
        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/bind.jpg", "event_id": "ev-bind-loop",
            "config": {**echoed, "mute_events": []}}))
        self.assertEqual(data["focus_hit"], [],
                         "人员在路边、规则只认店门口，这条不该命中")
        self.assertEqual(data["region_check"]["rule_regions"]["focus"],
                         {"人员出现": "outside"})


class RegionAccumulationTest(_AlarmBase):
    """连着两句各说一个区域：后一句不许把前一句的块顶掉（11-30 客户实测到的那条）。

    以前 ``region`` 是标量、合并口径是「以后者为准」，于是「停车区有车通知我」+
    「电动停放区有车也要通知我」回来只剩第二个区域 —— 客户说的是两个范围，丢了一个，
    而且丢的那个是从不报警的那个。现在生效范围挂在规则上，提示语从绑定并集派生。

    收窄是另一件事，由模型说（``region_scope=replace``）：「改成只看店门口」要真的换掉，
    而不是和旧的并在一起。代码只认这个值、只校验块名真存在。
    """

    _REGIONS = [{"name": "路边停车区", "bbox": [0.0, 0.2, 0.5, 0.6]},
                {"name": "电动车停放区", "bbox": [0.4, 0.7, 1.0, 1.0]},
                {"name": "店铺门口", "bbox": [0.05, 0.05, 0.4, 0.3]}]

    def _turn(self, sid, rules, **extra):
        """跑一句：返回合并后的草稿（直接走 merge，不借模型，免得把判据和概率混在一起）。"""
        draft = core.merge_draft(core.draft_default(), {"regions": self._REGIONS,
                                                        "focus_events": rules, **extra})
        return core.merge_draft(draft, {"focus_events": rules[1] if len(rules) > 1 else [],
                                        **extra})

    def test_two_turns_keep_both_blocks(self) -> None:
        first = core.merge_draft(core.draft_default(), {
            "regions": self._REGIONS,
            "focus_events": [{"label": "车辆出现", "regions": ["路边停车区"]}]})
        second = core.merge_draft(first, {
            "focus_events": [{"label": "车辆出现", "regions": ["电动车停放区"]}]})
        self.assertEqual(second["focus_events"],
                         [{"label": "车辆出现", "regions": ["路边停车区", "电动车停放区"]}])
        # 提示语从绑定派生，两句都在
        self.assertEqual(second["region"], "路边停车区、电动车停放区")

    def test_an_explicit_narrowing_replaces_instead_of_adding(self) -> None:
        first = core.merge_draft(core.draft_default(), {
            "regions": self._REGIONS,
            "focus_events": [{"label": "车辆出现", "regions": ["路边停车区"]}]})
        narrow = core.merge_draft(first, {
            "focus_events": [{"label": "车辆出现", "regions": ["店铺门口"]}],
            "region_scope": "replace"})
        self.assertEqual(narrow["focus_events"],
                         [{"label": "车辆出现", "regions": ["店铺门口"]}])
        self.assertEqual(narrow["region"], "店铺门口")

    def test_narrowing_back_to_the_whole_picture_clears_the_hint(self) -> None:
        """收窄到「整张图都算」时，提示语必须一起清掉。

        留着旧块名就是两份事实：规则里没有 regions，屏上和发往模型的提示词却写着
        「检测区域：路边停车区」，下一问还会拿它去挑块。
        12-10 补的那半句：清块要看**这句真说了整张图**（第三个入参），光凭模型标了
        ``region_scope=replace`` 不许清 —— 客户点完两块回头说一句「确认保存」，模型把写法
        原样重述一遍并标 replace，那一版就把刚点好的两块顶成了"不限定"（丢配置）。
        """
        first = core.merge_draft(core.draft_default(), {
            "regions": self._REGIONS,
            "focus_events": [{"label": "车辆出现", "regions": ["路边停车区"]}]})
        back = core.merge_draft(first, {"focus_events": ["车辆出现"],
                                        "region_scope": "replace"}, "就按整张画面都算")
        self.assertEqual(back["focus_events"], ["车辆出现"])
        self.assertIsNone(back["region"], "规则已经不绑块，提示语还写着旧块")

    def test_a_restatement_with_replace_keeps_the_blocks(self) -> None:
        """反面钉住：这句没提区域，哪怕模型标了 replace，已绑的块也一个字不能动。"""
        first = core.merge_draft(core.draft_default(), {
            "regions": self._REGIONS,
            "focus_events": [{"label": "车辆出现", "regions": ["路边停车区"]}]})
        again = core.merge_draft(first, {"focus_events": [{"label": "车辆出现", "regions": []}],
                                         "region_scope": "replace"}, "确认保存")
        self.assertEqual(again["focus_events"],
                         [{"label": "车辆出现", "regions": ["路边停车区"]}])
        self.assertEqual(again["region"], "路边停车区")

    def test_a_sentence_about_time_does_not_touch_the_blocks(self) -> None:
        """「改成晚上10点后」这句没提区域：块与绑定原样留着（覆盖只该覆盖它说到的）。"""
        first = core.merge_draft(core.draft_default(), {
            "regions": self._REGIONS,
            "focus_events": [{"label": "车辆出现", "regions": ["路边停车区"]}]})
        later = core.merge_draft(first, {"time_range": {"start": "22:00", "end": "08:00"}})
        self.assertEqual(later["focus_events"], first["focus_events"])
        self.assertEqual(later["region"], "路边停车区")

    def test_the_hint_order_follows_the_drawn_boxes(self) -> None:
        """派生出来的那句按客户圈框的先后排，不按模型给的顺序 —— 界面和文案要能对上。"""
        draft = core.merge_draft(core.draft_default(), {
            "regions": self._REGIONS,
            "focus_events": [{"label": "车辆出现",
                              "regions": ["电动车停放区", "路边停车区"]}]})
        self.assertEqual(draft["region"], "路边停车区、电动车停放区")

    def test_the_block_named_by_this_sentence_lands_even_when_the_model_forgets_it(
            self) -> None:
        """模型把「这句指的是哪一块」答对了、却没把它写进规则 —— 代码按那一格补。

        12-01 真链路走查（挂在「要不要特定时间段？」后面那句「电动车停放区有车也要通知我」）
        实测回来的是 ``{"label": "车辆出现", "regions": ["路边停车区"]}`` 加一个
        ``region_choice: ["电动车停放区"]``：块挑对了，绑定没并上，客户看到的就是
        「说了两个区域只剩一个」。补的依据是已经验过名字的 region_choice，不是猜词。
        """
        first = core.merge_draft(core.draft_default(), {
            "regions": self._REGIONS,
            "focus_events": [{"label": "车辆出现", "regions": ["路边停车区"]}]})
        second = core.merge_draft(first, {
            "focus_events": [{"label": "车辆出现", "regions": ["路边停车区"]}],
            "region_choice": ["电动车停放区"]})
        self.assertEqual(second["focus_events"],
                         [{"label": "车辆出现", "regions": ["路边停车区", "电动车停放区"]}])
        self.assertEqual(second["region"], "路边停车区、电动车停放区")

    def test_a_global_rule_is_not_narrowed_by_another_sentence_block(self) -> None:
        """草稿里那条全局规则不许因为别的句子点了块就被收窄。

        挂块意味着「别处不算」，把一个整张图都算的规则改窄等于该报的不报 —— 这个方向
        比丢一块更糟，所以这种一律不动。
        """
        first = core.merge_draft(core.draft_default(), {
            "regions": self._REGIONS, "focus_events": ["人员出现"]})
        second = core.merge_draft(first, {
            "focus_events": ["人员出现", {"label": "车辆出现", "regions": ["店铺门口"]}],
            "region_choice": ["店铺门口"]})
        self.assertEqual(second["focus_events"],
                         ["人员出现", {"label": "车辆出现", "regions": ["店铺门口"]}])
        self.assertEqual(second["region"], "店铺门口")

    def test_a_new_rule_the_sentence_scopes_gets_that_block(self) -> None:
        """这句新加的那条、客户嘴上点了块的：即使模型写成字符串，也按挑中的块绑上。"""
        first = core.merge_draft(core.draft_default(), {
            "regions": self._REGIONS,
            "focus_events": [{"label": "车辆出现", "regions": ["路边停车区"]}]})
        second = core.merge_draft(first, {
            "focus_events": [{"label": "车辆出现", "regions": ["路边停车区"]}, "宠物出现"],
            "region_choice": ["店铺门口"]})
        self.assertEqual(second["focus_events"],
                         [{"label": "车辆出现", "regions": ["路边停车区"]},
                          {"label": "宠物出现", "regions": ["店铺门口"]}])

    def test_replace_does_not_get_the_union_back(self) -> None:
        """「只看这一块的」那句：补块那一刀不能把旧块并回去，否则收窄等于没生效。"""
        first = core.merge_draft(core.draft_default(), {
            "regions": self._REGIONS,
            "focus_events": [{"label": "车辆出现", "regions": ["路边停车区"]}]})
        narrow = core.merge_draft(first, {
            "focus_events": [{"label": "车辆出现", "regions": ["店铺门口"]}],
            "region_choice": ["店铺门口"], "region_scope": "replace"})
        self.assertEqual(narrow["focus_events"],
                         [{"label": "车辆出现", "regions": ["店铺门口"]}])


class RequestIdOutwardTest(_AlarmBase):
    """出错报文里的网关请求号：原文照发，号单独一格（宏视 11-30 那条）。

    百炼把 ``request_id`` 放在 JSON **最末尾**，实测距结尾只有 51 个字符；我方句子以前
    截到 500 字，于是「错误消息本身长过 449 字」这一类会把对方唯一能去查的号正好切掉。
    现在两头都要：原文仍截 500（不让一句错误顶满任务表那一列），号从尾巴上摘下来另发一格。
    """

    def _body(self, rid: str, pad: int) -> str:
        """一份网关原文：``pad`` 那么长的 message，号在最后（故意让它越过 500 字）。"""
        return ('{"error":{"message":"' + "x" * pad +
                f'","type":"invalid_request_error","code":"rate_limited"}},'
                f'"request_id":"{rid}"}}')

    async def test_a_long_gateway_body_still_yields_the_id(self) -> None:
        rid = "082ce63d-fe1b-9499-9e3b-29fa764b561a"
        err = ec.classify_exc(_http_status(429, self._body(rid, 600)))
        self.assertEqual(err.code, ec.PROVIDER_ERROR)
        self.assertIn("HTTP 429", err.detail)
        self.assertLess(len(err.detail), 700, "句子本身不该跟着原文无限长")
        text, got = ec.request_id_of(err.detail)
        self.assertEqual(got, rid, "截断把号切没了 —— 对方就没法去网关侧查这一次")
        self.assertNotIn("request_id=", text, "号已经另发一格，句子里不该再留第二份")

    async def test_the_three_exits_all_carry_it_as_a_field(self) -> None:
        """直调回执、按 event_id 查询、出站回调：同一件事只有一份写法。"""
        rid = "aaaa1111-bbbb-cccc-dddd-222233334444"
        self.script_vl(_http_status(429, self._body(rid, 600)))
        body = self.body_of(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/rid.jpg", "event_id": "ev-rid-1",
            "config": {"focus_events": ["人员出现"]}}))
        self.assertFalse(body["ok"], body)
        self.assertEqual(body.get("request_id"), rid, "直调回执没带号")
        self.assertNotIn("request_id=", str(body["error"]))
        self.assertNotIn(rid, str(body["error"]),
                         "号在 error 里还留了一份 —— 两处同一个值，改哪一处都不算数")

        got = await self.client.get("/api/ai/recognize/ev-rid-1")
        self.assertEqual(got.json().get("request_id"), rid, "查询口没带号")

        row = await task_repo.get_by_biz_key("alarm_recognize", "ev-rid-1")
        payload = callback.build_payload(row)
        self.assertEqual(payload.get("request_id"), rid, "回调体没带号")
        self.assertNotIn("request_id=", str(payload["error"]))

    async def test_a_failure_without_a_gateway_id_adds_no_key(self) -> None:
        """连接失败/超时根本没有网关号：那一格干脆不给，而不是回一个 null 让对方分支。"""
        self.script_vl(httpx.ConnectError("name resolution failed"))
        body = self.body_of(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/rid2.jpg", "event_id": "ev-rid-2"}))
        self.assertFalse(body["ok"], body)
        self.assertNotIn("request_id", body, f"没有号却多了一格：{body}")

    async def test_switching_backup_keeps_the_primary_id(self) -> None:
        """换备用档不能把主档那次的原文吞掉：出去的仍是主档的错、主档的号。

        宏视 11-30 那条和「我方自动换档」本来就是冲突的：主档 429 之后换档重打，调用方
        拿到的是备用档的结果或备用档的错，主档那个 request_id 就此消失、查无可查。
        现在备用档也失败时抛的是**主档的异常**，句尾只补一句备用档也没打通。
        """
        await settings.set_many({"ALARM_VL_FALLBACK_MODEL": "qwen-backup-vl"})
        primary_rid = "11112222-3333-4444-5555-666677778888"
        backup_rid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        vl = self.script_vl(_http_status(429, self._body(primary_rid, 300)),
                           _http_status(503, self._body(backup_rid, 300)))
        body = self.body_of(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/rid3.jpg", "event_id": "ev-rid-3"}))
        self.assertEqual(vl.n, 2, "备用档该打还是打了")
        self.assertFalse(body["ok"], body)
        self.assertEqual(body.get("request_id"), primary_rid,
                         f"出去的是备用档那次的号（{body.get('request_id')}），主档那一次查不到了")
        self.assertIn("备用档 qwen-backup-vl 同样没打通", str(body["error"]))
        self.assertNotIn(backup_rid, str(body["error"]), "备用档的号不该混进这一句")


class AlternativesOutwardTest(_AlarmBase):
    """「做不到」那 1~3 个近似说法现在是**可点的一份**（宏视 11-30 确认的接口变更）。

    以前这句只活在 ``reply`` 里：``…可改为有人进入商铺/门店时提醒。最接近、而且能设上的
    有这几个：「人员出现」「车辆出现」（差在连续行为要跟踪这一层）。``  —— APP 要渲染成按钮
    就得去切一句中文。现在出路是一份**能点的东西**：走转写那一屏时它就是 ``clarify.options``
    那一排（12-10：我方起的取值先让他点头），当场拒那一屏才另附 ``data.alternatives``。

    盯四件事：**选项与句子里出现的逐字相同**（同一份事实只有一处造，点下去回传的就是它）；
    **没有出路就不给这一格**（不给一份空选项让对方渲染出一排没内容的按钮）；
    **失败那一步的正文真落库**（三个出口都读得到，不靠 trace 那条异步刷新的路）；
    **外语屏这句跟着翻、选项不翻**（选项是取值）。
    """

    _WAY = {"supported": False, "understood": True,
            "unsupported_reason": "「徘徊」这类连续行为要跟踪，单帧判不出来。",
            "nearest": ["人员出现", "车辆出现"], "gap": "连续行为要跟踪"}

    async def _ask(self, message: str, sid: str, **over) -> dict:
        self.script_chat(_intent_json(**self._WAY))
        return self.body_of(await self.client.post(
            "/api/ai/intent", json={"message": message, "session_id": sid, **over}))

    async def test_the_options_are_the_same_words_as_the_sentence(self) -> None:
        """可点出路那几条，必须和句子里出现的写法逐字同一份（12-07 起这一句走转写）。

        口径变化两次：这句以前回 ``NOT_SUPPORTED`` + 替代；12-07 起对象认得出、只是判断方式
        做不到 → **替客户起好草稿**；12-10 再补一条 → 我方起的那条要他先点头，所以这一屏是
        ``clarify``，出路本身就是那一排的候选。
        逐字同一份这条不能松 —— 界面点下去回传的是 options 那个值，屏幕上念的是另一串字，
        客户就会以为点错了行。
        """
        body = await self._ask("有人在店门口徘徊超过5分钟提醒我", "sess-alt-1")
        self.assertEqual(body["code"], ec.SUCCESS, body["code"])
        self.assertEqual(body["data"]["status"], "clarify", body["data"])
        alt = ((body["data"].get("clarify") or {}).get("options")) or []
        self.assertEqual(alt, ["人员出现", "车辆出现"])
        self.assertNotIn("alternatives", body["data"],
                         "同一份出路不该在候选之外再挂一处")
        chosen = ((body["data"].get("config") or {}).get("focus_events") or [None])[0]
        self.assertEqual(chosen, "人员出现", "起草稿用的是第一条出路，且要能在 config 里看到")
        self.assertEqual((body["data"].get("config") or {}).get("approximate"), ["人员出现"],
                         "转写必须留痕：这一条不是客户原话")
        note = str(body["data"].get("note") or "")
        ask = str(((body["data"].get("clarify") or {}).get("question")) or "")
        # 12-12 A1 之后这句报在哪一屏里说不定：追问那句已经说过「先按「人员出现」列进这条规则了」，
        # note 就不再重念 —— 钉的性质不变：**屏幕上念的写法必须与 config/回传值逐字同一份**
        self.assertIn(f"「{chosen}」", ask + note, "留痕那句念的就是存进 config 的那条")
        self.assertIn("（因为连续行为要跟踪）", note)

    async def test_no_way_out_gives_no_field(self) -> None:
        """nearest 写成整句话 = 形状闸挡下：这一格整个不给，而不是给一份空选项。"""
        self.script_chat(_intent_json(
            supported=False, understood=True, unsupported_reason="这句要的是轨迹跟踪",
            nearest="把徘徊超过五分钟这种连续行为改成有人出现就提醒", gap=""))
        body = self.body_of(await self.client.post("/api/ai/intent", json={
            "message": "有人徘徊超过五分钟提醒我", "session_id": "sess-alt-2"}))
        self.assertEqual(body["code"], ec.NOT_SUPPORTED)
        self.assertNotIn("alternatives", body["data"],
                         f"没出路却带了这一格：{body['data'].get('alternatives')}")

    async def test_the_failed_step_record_survives_to_the_query_exit(self) -> None:
        """转写那一步的正文要落库：按 task_id 查也能拿到同一份出路，排查才知道为什么选它。

        12-07 前这句是失败出口，正文靠 ``_dead_end`` 落；现在它走成功那一路，
        但**留痕的要求一模一样** —— 只回一句人话、事后查「为什么给客户设成人员出现」
        会什么都看不到。以前失败步骤只有 ``{name}__error`` 一行、正文只活在 trace 里，
        而 trace 是异步刷的，这一条钉的就是那个洞。
        """
        body = await self._ask("有人在店门口徘徊超过5分钟提醒我", "sess-alt-3")
        self.assertEqual(body["code"], ec.SUCCESS, body["code"])
        row = await task_repo.get_by_biz_key("alarm_config", "intent:sess-alt-3")
        self.assertIsNotNone(row, "配置流程那条任务行没找到，这一条测线等于没跑")
        step = await task_repo.step_full(row.task_id, "understand")
        self.assertEqual(((step or {}).get("data") or {}).get("alternatives", {})
                         .get("options"), ["人员出现", "车辆出现"],
                         "转写那一步的正文没落库，查询口与回调就读不到这一格")
        self.assertEqual(((step or {}).get("data") or {}).get("guided"), "人员出现",
                         "没记下「这条是转写来的」，事后就分不清是客户说的还是我方挑的")
        names = [s.get("step") for s in await task_repo.step_summaries(row.task_id)]
        self.assertIn("understand", names,
                      f"步骤表里只有 {names}：那一步只剩摘要，正文没落库")

    async def test_an_english_screen_uses_the_proofed_sentence_not_a_rewrite(self) -> None:
        """英文那一句是校对过的常量（和追问句 ``ASK_*_EN`` 同一套路数），不为此多打一次模型。

        小语种（泰/阿/俄…）仍由出口那一次本地化整屏一起翻，``note`` 已接进那几格里。
        """
        chat = self.script_chat(_intent_json(**self._WAY))
        body = self.body_of(await self.client.post("/api/ai/intent", json={
            "message": "someone loitering at the door for five minutes",
            "session_id": "sess-alt-en", "lang": "en"}))
        chosen = body["data"].get("clarify") or {}
        alt = chosen.get("options") or []
        self.assertEqual(alt, ["人员出现", "车辆出现"], "选项是取值，不许翻")
        note_disp = str(body["data"].get("note_display") or "")
        # 12-09 第 1 条：转写那一屏已存的那条不再列回出路那句，英文式跟着换成
        # 「You can also set …」—— 仍是校对过的常量，不为此多打一次模型。
        self.assertIn("You can also set", note_disp)
        self.assertIn('"车辆出现"', note_disp, "这一版英文句里念的还是那两个候选的写法，客户点的就是它")
        self.assertNotIn("最接近", note_disp, "这一屏那一版里不该夹中文骨架")
        self.assertIn("还能改成", str(body["data"].get("note") or ""), "主格恒中文底稿")
        self.assertEqual(chat.n, 2, "英文这一句不该多打一次本地化调用")


class EventLayerSplitTest(_AlarmBase):
    """标准标签与模型自拟标签从字段上分开（宏视 11-30 那条）。

    判据归模型（它自己标的 ``event_layers``），代码只校验那个键真在 ``detected_events`` 里 ——
    不拿设置中心那份可编辑的常见清单做集合减法，理由写在 :func:`alarm_core.split_event_layers`。
    钉四件事：**两份加起来逐字等于** ``detected_events``（顺序也照它）；**模型没标时两格都不出**
    （免得「没标」被读成「一个规范层都没有」）；**编出来的事件不进任何一份**；
    **值写近义不算**（``"标准"`` 落细节层，这一格只分摆、不参与判定，所以不报错也不重试）。
    """

    async def _run(self, events, layers):
        self.script_vl(_perception_json(
            detected_events=events,
            **({"event_layers": layers} if layers is not None else {})))
        body = self.body_of(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/layer.jpg",
            "event_id": "ev-layer-" + str(abs(hash((str(events), str(layers)))) % 99999),
            "config": {"focus_events": ["人员出现"]}}))
        return body["data"]

    async def test_the_two_lists_rebuild_detected_events(self) -> None:
        events = ["人员出现", "车辆出现", "人员骑行", "电动车停放"]
        data = await self._run(events, {"人员出现": "规范", "车辆出现": "规范",
                                        "人员骑行": "自拟", "电动车停放": "自拟"})
        self.assertEqual(data["standard_events"], ["人员出现", "车辆出现"])
        self.assertEqual(data["custom_events"], ["人员骑行", "电动车停放"])
        self.assertEqual(data["standard_events"] + data["custom_events"],
                         data["detected_events"], "分开摆之后合起来不等于原列表 = 两份事实")

    async def test_no_marks_gives_neither_field(self) -> None:
        data = await self._run(["人员出现", "有人跌倒"], None)
        self.assertNotIn("standard_events", data)
        self.assertNotIn("custom_events", data)
        self.assertEqual(data["detected_events"], ["人员出现", "有人跌倒"])

    async def test_invented_events_and_loose_values_do_not_leak(self) -> None:
        data = await self._run(["人员出现", "有人跌倒"],
                               {"人员出现": "规范", "有人跌倒": "标准", "画面很安静": "规范"})
        self.assertEqual(data["standard_events"], ["人员出现"],
                         "值只认「规范」，编出来的键不进任何一份")
        self.assertEqual(data["custom_events"], ["有人跌倒"])

    async def test_a_partial_mark_keeps_order_within_each_layer(self) -> None:
        data = await self._run(["车辆出现", "人员出现", "货物倒塌"],
                               {"人员出现": "规范"})
        self.assertEqual(data["standard_events"], ["人员出现"])
        self.assertEqual(data["custom_events"], ["车辆出现", "货物倒塌"],
                         "没标的按细节层收，但顺序仍照 detected_events")


class RuleRegionBindingTest(_AlarmBase):
    """一条规则可以只挂在某几块检测区域上（宏视在问题记录里提的「多个区域」）。

    语义必须说死：``{"label": "人员出现", "regions": ["店门口"]}`` = 这一条**只在店门口那块里
    算命中**；人员出现在别处就不该推。三态与 ``time_in_range`` 同源，其中
    **``unknown`` 不压命中** —— 「我们没能把它对应到某个目标上」不是「它不在那块里」，
    压掉就是一条该推的没推，出事后谁也查不出来。
    """

    _P = {"scene": "商铺/门店", "has_valuable_target": True,
          "detected_events": ["人员出现", "车辆出现"],
          "targets": [{"label": "行人", "base": "人", "base_code": "Person",
                       "bbox": [0.02, 0.28, 0.10, 0.43], "confidence": 0.9},
                      {"label": "电动车", "base": "车", "base_code": "Vehicle",
                       "bbox": [0.60, 0.80, 0.90, 0.98], "confidence": 0.9}],
          "summary": "一人一车", "rationale": ""}
    _REGIONS = [{"name": "店门口", "bbox": [0.0, 0.2, 0.5, 0.6]},
                {"name": "路边", "bbox": [0.4, 0.7, 1.0, 1.0]}]

    def _perception(self, attr):
        p = json.loads(json.dumps(self._P))
        if attr is not None:
            p["event_targets"] = attr
        return p

    def _cfg(self, rules):
        return {"focus_events": rules, "mute_events": [], "regions": self._REGIONS}

    def test_the_two_writings_both_work_and_are_not_mixed_up(self) -> None:
        """老写法（字符串）是全局规则，绝不能被当成对象拆坏。

        ``list[str | RuleEvent]`` 那种写法实测会把 ``"人员出现"`` 塞成
        ``label="人员出现", regions=["人","员","出","现"]`` —— 一句正常规则当场变成
        一条永远不响的。这一条钉的就是那个坑。
        """
        scope = core.rule_regions(["人员出现", {"label": "车辆出现", "regions": ["路边"]}])
        self.assertEqual(scope, {"人员出现": [], "车辆出现": ["路边"]})
        labels = core.rule_labels(["人员出现", {"label": "车辆出现", "regions": ["路边"]}])
        self.assertEqual(labels, ["人员出现", "车辆出现"],
                         "拿 dedupe_labels 直接吃对象会把规则整批洗没")

    def test_a_binding_to_a_block_that_has_no_geometry_is_not_outside(self) -> None:
        """绑到的块名在这份配置里没有几何（名字打错、或那块只有名字没框）= 判不了，不是「在块外」。

        接口上 ``rule_region_unknown`` 会当场 400，但 ``match`` 也被草稿重放与测线直接调；
        把「没有依据」当成「有依据且为否」，那条规则就永远不响，而报文每一格都合法。
        """
        cfg = {"focus_events": [{"label": "人员出现", "regions": ["门口"]}],
               "mute_events": [], "regions": [{"bbox": [0.0, 0.0, 1.0, 1.0]}]}  # 那块没名字
        r = core.match(self._perception({"人员出现": [0]}), cfg)
        self.assertEqual(r["focus_hit"], ["人员出现"], "没有几何依据时被当成「在块外」压掉了")
        self.assertEqual(r["region_check"]["rule_regions"]["focus"], {"人员出现": "unknown"})

    def test_the_attribution_is_cleaned_before_anyone_reads_it(self) -> None:
        """模型给的「事件 → 目标下标」先洗一遍：键归一、下标只留合法的。

        两种错法方向相反、都很贵，所以不能留给读的人各自判：

        * ``[-1]`` 在 Python 里合法地取到**最后一个目标** —— 那是拿别人的位置当这条事件的
          依据，会把该压的压不掉（多报，归因句还看着很合理）；
        * 键写成 ``"人员出现 "``（带空格）时查不到 → 整条判不了 → 不压，约束在这一帧悄悄没生效。
        """
        bound = [{"label": "人员出现", "regions": ["店门口"]}]
        # 0 号是行人（在店门口那块里），1 号是电动车（在路边）
        inside = core.match(self._perception({"人员出现": [0]}), self._cfg(bound))
        self.assertEqual(inside["focus_hit"], ["人员出现"], "正常依据在块内，该留")
        outside = core.match(self._perception({"人员出现": [1]}), self._cfg(bound))
        self.assertEqual(outside["focus_hit"], [], "正常依据在块外，该压")
        # 负数与越界：都不许当成依据，落「判不了」那一档（不压）
        for bad in ({"人员出现": [-1]}, {"人员出现": [9]}, {"人员出现": ["0"]}):
            r = core.match(self._perception(bad), self._cfg(bound))
            self.assertEqual(r["focus_hit"], ["人员出现"], f"{bad} 被当成依据用了")
            self.assertEqual(r["region_check"]["rule_regions"]["focus"],
                             {"人员出现": "unknown"}, f"{bad} 该判不了而不是 inside/outside")
        # 键归一：带空格的写法要能对上，否则约束静默不生效
        spaced = core.match(self._perception({"人员出现 ": [1]}), self._cfg(bound))
        self.assertEqual(spaced["focus_hit"], [], "键带空格就查不到，约束悄悄没生效")

    def test_regions_written_as_a_string_is_one_block_name(self) -> None:
        """``regions: "店门口"`` 是一份说法，不是一个数组 —— 不许逐字符扫成 ``["店","门","口"]``。

        扫成单字之后那个块名永远匹配不上，这条规则当场变成「永远不在那块里」→ 被压掉（少报）。
        与 11-24 那次「联合类型把字符串当可迭代」是同一个坑，这次补在读侧。
        """
        self.assertEqual(core.rule_regions([{"label": "人员出现", "regions": "店门口"}]),
                         {"人员出现": ["店门口"]})
        self.assertEqual(core.rule_items([{"label": "人员出现", "regions": "店门口"}]),
                         [{"label": "人员出现", "regions": ["店门口"]}])
        r = core.match(self._perception({"人员出现": [1]}),
                       self._cfg([{"label": "人员出现", "regions": "店门口"}]))
        self.assertEqual(r["focus_hit"], [], "按一个块名算，该压就压")

    def test_the_readers_of_one_rule_list_all_agree(self) -> None:
        """同一份规则表在**一份列表内**的重复写法：三个读处必须给同一个答案。

        12-03 之前是三处三样：``rule_regions`` 后写覆盖、``rule_items`` 明写「带块那份赢」、
        ``api/recognize`` 的清洗层把全局那条整条丢掉。判据分叉本身就是下一个 bug 的温床，
        现在统一到一条：并集 + 全局压过绑定。跨句的收窄不在这一条里（那是
        ``merge_rule_lists`` 按模型的 ``region_scope`` 做的事，12-01 那两条测线钉着）。
        """
        both = ["人员出现", {"label": "人员出现", "regions": ["门口"]}]
        for items in (both, list(reversed(both))):
            self.assertEqual(core.rule_regions(items), {"人员出现": []})
            self.assertEqual(core.rule_items(items), ["人员出现"])
        two_blocks = [{"label": "人员出现", "regions": ["门口"]},
                      {"label": "人员出现", "regions": ["路边"]}]
        self.assertEqual(core.rule_regions(two_blocks), {"人员出现": ["门口", "路边"]})
        self.assertEqual(core.rule_items(two_blocks),
                         [{"label": "人员出现", "regions": ["门口", "路边"]}])

    def test_the_same_label_written_twice_is_a_union_not_the_last_one(self) -> None:
        """同一个标签写多次：取并集；只要有一条是全局，就收不窄（12-03）。

        以前是「后一份覆盖前一份」，于是三种写法都静默变样：全局+绑定 → 变成只在块里算
        （少报）；绑定+全局 → 变成整张图都算（客户那句「只在门口」被吞）；
        两条各绑一块 → 只剩最后一块。方向统一成「宁可多推一条让人看一眼」。
        """
        self.assertEqual(core.rule_regions(["人员出现",
                                            {"label": "人员出现", "regions": ["门口"]}]),
                         {"人员出现": []}, "有一条是全局，另一条绑块不能把它收窄")
        self.assertEqual(core.rule_regions([{"label": "人员出现", "regions": ["门口"]},
                                            "人员出现"]),
                         {"人员出现": []}, "顺序反过来结果必须一样")
        self.assertEqual(core.rule_regions([{"label": "人员出现", "regions": ["门口"]},
                                            {"label": "人员出现", "regions": ["路边"]}]),
                         {"人员出现": ["门口", "路边"]}, "两条各绑一块要并起来")
        self.assertEqual(core.rule_regions([{"label": "人员出现", "regions": ["门口"]},
                                            {"label": "人员出现", "regions": ["门口"]}]),
                         {"人员出现": ["门口"]}, "重复的块名不重复计")

    def test_a_rule_bound_to_the_block_where_it_was_seen_still_hits(self) -> None:
        r = core.match(self._perception({"人员出现": [0], "车辆出现": [1]}),
                       self._cfg([{"label": "人员出现", "regions": ["店门口"]},
                                  {"label": "车辆出现", "regions": ["路边"]}]),
                       "2026-11-30T12:00:00+08:00")
        self.assertEqual(r["focus_hit"], ["人员出现", "车辆出现"])
        self.assertTrue(r["suggest_alarm"])
        self.assertEqual(r["region_check"]["rule_regions"]["focus"],
                         {"人员出现": "inside", "车辆出现": "inside"})

    def test_the_same_event_in_another_block_is_not_counted(self) -> None:
        """人员其实出现在路边：绑了「店门口」的那条不计中，另一条照计。"""
        r = core.match(self._perception({"人员出现": [1], "车辆出现": [1]}),
                       self._cfg([{"label": "人员出现", "regions": ["店门口"]},
                                  {"label": "车辆出现", "regions": ["路边"]}]),
                       "2026-11-30T12:00:00+08:00")
        self.assertEqual(r["focus_hit"], ["车辆出现"])
        self.assertEqual(r["region_check"]["rule_regions"]["focus"]["人员出现"], "outside")
        self.assertIn("都出现在这条规则圈的检测区域外面", r["business_reason"],
                      "不计中了却不说是为什么，客户只会以为「配了却不响」")

    def test_unattributed_events_are_never_suppressed(self) -> None:
        """模型没给支撑目标 = 判不了：命中原样留着，状态写 unknown，绝不压掉。"""
        r = core.match(self._perception(None),
                       self._cfg([{"label": "人员出现", "regions": ["店门口"]}]),
                       "2026-11-30T12:00:00+08:00")
        self.assertEqual(r["focus_hit"], ["人员出现"], "判不了被当成不在区域内 = 漏推一条")
        self.assertEqual(r["region_check"]["rule_regions"]["focus"], {"人员出现": "unknown"})

    def test_events_by_block_rebuilds_the_per_target_membership(self) -> None:
        r = core.match(self._perception({"人员出现": [0], "车辆出现": [1]}),
                       self._cfg(["人员出现", "车辆出现"]), "2026-11-30T12:00:00+08:00")
        by_block = r["region_check"]["events_by_block"]
        self.assertEqual(by_block, {"店门口": ["人员出现"], "路边": ["车辆出现"]})
        # 同一份事实只有一处造：分块账目必须能从逐目标的块名那一格原样推回来
        again: dict[str, list[str]] = {n["name"]: [] for n in self._REGIONS}
        for i, word in enumerate(("人员出现", "车辆出现")):
            for name in r["targets"][i]["in_region_names"]:
                if word not in again[name]:
                    again[name].append(word)
        self.assertEqual(by_block, again, "分块账目与逐目标的块名不是同一份事实")

    async def test_a_plain_string_rule_is_unchanged_end_to_end(self) -> None:
        """老报文（字符串规则 + 区域）：新增的几格之外，判定与归因句逐字不变。"""
        self.script_vl(_perception_json(detected_events=["人员出现"],
                                        targets=[{"label": "行人", "bbox": [0.1, 0.3, 0.2, 0.4],
                                                  "confidence": 0.9}],
                                        event_targets={"人员出现": [0]}))
        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/legacy.jpg", "event_id": "ev-rule-legacy",
            "config": {"focus_events": ["人员出现"], "regions": self._REGIONS}}))
        self.assertEqual(data["focus_hit"], ["人员出现"])
        self.assertEqual(data["region_check"]["rule_regions"], {"focus": {}, "mute": {}},
                         "没配归属时这一格该是空账，不该凭空长出状态")
        # 对象写法但不绑块 = 与字符串写法同一份结论（包括归因句逐字相同）
        self.script_vl(_perception_json(detected_events=["人员出现"],
                                        targets=[{"label": "行人", "bbox": [0.1, 0.3, 0.2, 0.4],
                                                  "confidence": 0.9}],
                                        event_targets={"人员出现": [0]}))
        obj = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/legacy2.jpg", "event_id": "ev-rule-legacy-obj",
            "config": {"focus_events": [{"label": "人员出现"}], "regions": self._REGIONS}}))
        self.assertEqual(obj["focus_hit"], data["focus_hit"])
        self.assertEqual(obj["business_reason"], data["business_reason"],
                         "写成对象却没绑区域，与写成字符串必须是同一句话")

    async def test_a_rule_naming_a_block_that_was_never_drawn_is_refused(self) -> None:
        """块名打错一个字就是一条永远不响的规则：入参当场拒，不等识别跑完才说。"""
        resp = await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/typo.jpg", "event_id": "ev-rule-typo",
            "config": {"focus_events": [{"label": "人员出现", "regions": ["门口"]}],
                       "regions": self._REGIONS}})
        self.assertEqual(resp.status_code, 400, resp.text[:200])
        self.assertIn("门口", resp.text, "拒的原因没把那个错名字说出来")


class CaveatNoteTest(_AlarmBase):
    """「这一类是按推断识别的」那句：不看把握度、只看名单，配置与识别两侧各说一次。

    12-02 他拍的预期管理。与「疑似」分开钉是重点：那句的条件是这一帧最确定的目标置信度
    低于阈值，这句的条件是这一类本来就靠姿态与位置推——高把握度的推断事件照样要挂，
    否则客户看到 0.9 的把握就把「吸烟」当直接认出的事实推送了。
    """

    async def test_an_exclusivity_rule_is_saved_and_warned_not_refused(self) -> None:
        """「孩子一个人在客厅」这类要存得下，等值判不准由那句提示兜住。

        12-02 晚他指出的：那是最常见的说法之一，而**存不存得下**与**要不要提醒**是两件事，
        后者不归这次抽取。以前它落在「恰好等于某个数 = 拒」那一格里，整句被拦。
        """
        self.script_chat(_intent_json(focus_events=["儿童独自出现"]))
        data = self.data(await self.client.post("/api/ai/intent", json={
            "message": "孩子一个人在客厅提醒我", "session_id": "cav-solo"}))
        self.assertNotEqual(data["status"], "unsupported", data.get("reply"))
        self.assertEqual((data.get("config") or {}).get("focus_events"), ["儿童独自出现"])
        self.assertIn("独自", data["note"], "存下来了，那句预期提示必须跟着出来")

    async def test_the_confirm_screen_says_it_before_the_customer_saves(self) -> None:
        """客户把推断类存成规则那一刻，确认屏的 note 就要说，不等第一次识别。"""
        self.script_chat(_intent_json(focus_events=["吸烟出现"]))
        data = self.data(await self.client.post("/api/ai/intent", json={
            "message": "有人吸烟就提醒我", "session_id": "cav-1"}))
        self.assertEqual(data["status"], "pending_confirm")
        # 12-09 文案那一族：这句从「单帧会误判」改成用户读得懂的「一张画面可能看错」，
        # 钉的还是那两件事 —— 说清这条是看出来的、说清它会看错。
        self.assertIn("样子和所处位置推断", data["note"], data.get("note"))
        self.assertIn("一张画面可能看错", data["note"])

        # 反向：普通事件不该多出这一格（老形状逐字节不变）
        self.script_chat(_intent_json(focus_events=["人员出现"]))
        plain = self.data(await self.client.post("/api/ai/intent", json={
            "message": "有人出现就提醒我", "session_id": "cav-2"}))
        self.assertNotIn("样子和所处位置推断", str(plain.get("note") or ""), plain.get("note"))

    async def test_the_recognize_reason_says_it_even_at_high_confidence(self) -> None:
        """识别侧那句挂在归因里，而且**不靠低置信**——0.9 的推断照样要说。"""
        self.script_vl(_perception_json(
            detected_events=["吸烟出现"],
            targets=[{"label": "吸烟的人", "bbox": [0.1, 0.2, 0.3, 0.6], "confidence": 0.9}],
            rule_hits=[{"rule": "吸烟出现", "kind": "focus", "hit": True,
                        "basis": "吸烟出现"}]))
        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/cav.jpg", "event_id": "ev-cav-1",
            "captured_at": "2026-12-02T10:00:00+08:00",
            "config": {"focus_events": ["吸烟出现"]}}))
        self.assertTrue(data["suggest_alarm"], data["business_reason"])
        self.assertIn("样子和所处位置推断", data["business_reason"])
        self.assertNotIn("疑似", data["business_reason"],
                         "0.9 的把握不该被写成「这一帧没看清」，那是另一件事")

    async def test_a_frame_mentioning_an_inferred_event_does_not_borrow_the_warning(
            self) -> None:
        """告警结论没用到推断类时，那句不该跟着出来。

        这条是改自己写错的那一版：判据原本是「这一帧报的事件里有没有名单内的类别」，
        于是规则配「车辆出现」、画面顺便报了「人员出现」时也挂一句——客户配的是车辆，
        看到的却是"人员出现是推测"，是噪音。判据收窄成这次结论用到的那几类。
        """
        self.script_vl(_perception_json(
            detected_events=["车辆出现", "人员出现"],
            targets=[{"label": "白色轿车", "bbox": [0.1, 0.2, 0.4, 0.6], "confidence": 0.9},
                     {"label": "行人", "bbox": [0.6, 0.2, 0.7, 0.5], "confidence": 0.9}],
            rule_hits=[{"rule": "车辆出现", "kind": "focus", "hit": True,
                        "basis": "车辆出现"}]))
        from common import settings
        try:
            # 「人员出现」放进名单才构成这个场景：画面报了它，但这次告警的结论没用到它
            await settings.set_many({"ALARM_CAVEAT_EVENTS": "人员出现"})
            data = self.data(await self.client.post("/api/ai/recognize", json={
                "image_url": "http://img/cav.jpg", "event_id": "ev-cav-quiet",
                "captured_at": "2026-12-02T10:00:00+08:00",
                "config": {"focus_events": ["车辆出现"]}}))
            self.assertTrue(data["suggest_alarm"], data["business_reason"])
            self.assertIn("人员出现", data["detected_events"])
            self.assertNotIn("样子和所处位置推断", data["business_reason"],
                             "这次告警没用到推断类，不该跟着挂那一句")

            # 反向：结论真用到名单内类别时，那句必须回来
            data2 = self.data(await self.client.post("/api/ai/recognize", json={
                "image_url": "http://img/cav.jpg", "event_id": "ev-cav-loud",
                "captured_at": "2026-12-02T10:00:00+08:00",
                "config": {"focus_events": ["人员出现"]}}))
            self.assertIn("样子和所处位置推断", data2["business_reason"])
        finally:
            await settings.set_many({"ALARM_CAVEAT_EVENTS": ""})

    async def test_the_list_matches_on_keywords_not_full_event_names(self) -> None:
        """名单按关键词命中，且族是从语料归出来的——不是照客户举的三个例子抄。

        默认那份第一版写成「牲畜倒地」，实测「有牛倒地就提醒我」落成写法「牛倒地」，
        两个词互不包含 → 那句没出来，而这正是最需要它的一句。改成写关键词后，
        一族盖住多个说法；族本身来自 11-24 语料里 35 行「有条件能·按疑似」的判定依据。
        """
        # 每一族抽一个真说法：姿态、出界、细动作、携带、人数、属性
        for say, fam in (("牛倒地", "倒地"), ("老人摔倒", "摔倒"), ("牛跑出围栏", "跑出"),
                         ("钱箱被打开", "钱箱"), ("有人拿着包裹", "拿着"), ("有人吸烟", "吸烟"),
                         ("门口有人聚集", "聚集"), ("画面无人", "无人"),
                         ("孩子一个人在客厅", "孩子")):
            self.assertIn(fam, core.caveat_matched([say]), say)
        # 同一族的不同写法都要盖住：这句实测两次分别落成「人员聚集」和「多人出现」
        self.assertIn("聚集", core.caveat_matched(["人员聚集"]))
        self.assertIn("多人", core.caveat_matched(["多人出现"]),
                      "只写「聚集」就漏掉「多人出现」，而这正是最需要降预期的那次")
        # 两族故意不放进名单：带运动的说法归因里已有那句单帧说明；主观模糊本来就被拒
        self.assertEqual(core.caveat_matched(["人员离开"]), [])
        self.assertEqual(core.caveat_matched(["有人在摸鱼"]), [])
        # 普通对象不挂：一个字节都不该多
        self.assertEqual(core.caveat_note(["人员出现", "车辆出现"], ""), "")

    async def test_the_warning_survives_the_model_normalising_the_wording(self) -> None:
        """客户说了「正好」，模型把写法归一成「两只猫出现」——这一屏仍要有一句降预期的话。

        配置侧的判据因此看**原话**，不只看归一后的事件写法：等值这一族恰恰最需要
        降预期，而「正好 / 恰好」在归一里最容易丢。识别侧不看原话（那边没有原话可看），
        仍按画面事实判。

        12-11 断言换过一次：原先断的是 `note` 里出现「正好」，因为那时挂的是
        「正好这类是按姿态和位置看出来的」——主语套错（「正好」不是一个能看姿态的对象，
        他这句：「孩子能和你这句话是一回事吗？合不合理都不管的？」）。那句今天撤了，
        等值这一族改由数量那句说准不准。所以这里断的是**性质**：有一句降预期的话，
        且说的是数得准不准，而不是那两个字必须被念出来。
        """
        self.script_chat(_intent_json(focus_events=["两只猫出现"]))
        data = self.data(await self.client.post("/api/ai/intent", json={
            "message": "正好两只猫出现才提醒我", "session_id": "cav-exact"}))
        self.assertEqual((data.get("config") or {}).get("focus_events"), ["两只猫出现"])
        self.assertIn("数不准", data["note"], "等值线索不能因为归一就一句提醒都没有")
        self.assertNotIn("样子和所处位置推断", data["note"], "「正好」套不进那句讲推断来源的话")

    async def test_the_list_is_editable_and_blank_falls_back_to_code_default(self) -> None:
        """名单是设置中心一格：改了就跟着改，留空回落代码默认——宏视加一类不用等发版。"""
        from common import settings
        try:
            await settings.set_many({"ALARM_CAVEAT_EVENTS": "钱箱"})
            self.assertEqual(core.caveat_matched(["吸烟出现"]), [],
                             "名单被显式改掉后旧默认不再挂")
            self.assertEqual(core.caveat_matched(["钱箱被打开"]), ["钱箱"])
            await settings.set_many({"ALARM_CAVEAT_EVENTS": ""})
            self.assertEqual(core.caveat_matched(["吸烟出现"]), ["吸烟"],
                             "留空要回落代码默认清单")
        finally:
            await settings.set_many({"ALARM_CAVEAT_EVENTS": ""})


class RateLimitTest(_AlarmBase):
    """12-03 补的那道门：除登录之外，全平台原本一条限流都没有。

    钉住五件事：挡在哪一路、挡下来的形状、这一条没烧钱、按家分开、填 0 就是关掉。
    判据与桶名在 :mod:`api._rate`，阈值在设置中心「限流」那一组。
    """

    async def _bucket(self, value: str) -> None:
        from api import _rate as rate

        rate.reset()
        self.addCleanup(rate.reset)
        await settings.set_many({"RATE_LIMIT_RECOGNIZE_PER_MIN": value})
        self.addAsyncCleanup(self._restore)

    @staticmethod
    async def _restore() -> None:
        await settings.set_many({"RATE_LIMIT_RECOGNIZE_PER_MIN": ""})

    async def _push(self, idx: int, **over):
        body = {"image_url": "http://img/rl.jpg", "event_id": f"ev-rl-{idx}",
                "config": {"focus_events": ["人员进入"]}}
        body.update(over)
        return await self.client.post("/api/ai/recognize", json=body)

    async def test_the_push_over_the_cap_is_blocked_with_a_code(self) -> None:
        await self._bucket("3")
        self.script_vl(_perception_json())
        codes = [(await self._push(i)).json()["code"] for i in range(4)]
        self.assertEqual(codes, [ec.SUCCESS, ec.SUCCESS, ec.SUCCESS, ec.RATE_LIMITED])

        env = (await self._push(9)).json()
        self.assertFalse(env["ok"])
        self.assertGreaterEqual(env["data"]["retry_after"], 1)
        self.assertEqual(env["data"]["limit_per_min"], 3)
        self.assertIn("本服务自己挡的", env["error"])
        # 形状不变：还是那五键，HTTP 也不新开 429（同步口一直是 200 + 信封）
        self.assertEqual(set(env), {"ok", "valuetype", "data", "error", "code"})

    async def test_a_blocked_push_reaches_neither_the_queue_nor_the_model(self) -> None:
        """挡在登记任务之前：这一条没入队、没打模型，也就没有「跑一半才发现没额度」。"""
        await self._bucket("1")
        vl = self.script_vl(_perception_json())
        first = (await self._push(0)).json()
        self.assertEqual(first["code"], ec.SUCCESS)
        model_calls = vl.n
        second = await self._push(1)
        self.assertEqual(second.json()["code"], ec.RATE_LIMITED)
        self.assertEqual(vl.n, model_calls, "被拦的这条一次模型都没打")
        got = (await self.client.get(f"/api/ai/recognize/ev-rl-1")).json()
        self.assertEqual(got["code"], ec.NOT_FOUND, "被拦的这条根本没登记成任务")

    async def test_the_cap_is_per_account(self) -> None:
        from api import _rate as rate

        await settings.set_many({"RATE_LIMIT_RECOGNIZE_PER_MIN": "2"})
        self.addAsyncCleanup(self._restore)
        rate.reset()
        self.addCleanup(rate.reset)
        self.assertEqual([rate.admit("recognize", "t-A")[0] for _ in range(2)], [0, 0])
        wait = rate.admit("recognize", "t-A")[0]
        self.assertGreaterEqual(wait, 1, "第三次要等")
        self.assertLessEqual(wait, 60, "等的是「最早那笔滚出窗口」，不是一整分钟以上")
        self.assertEqual(rate.admit("recognize", "t-B")[0], 0, "别家不该跟着挨限")

    async def test_zero_means_the_bucket_is_open(self) -> None:
        await self._bucket("0")
        self.script_vl(_perception_json())
        codes = {(await self._push(i)).json()["code"] for i in range(5)}
        self.assertEqual(codes, {ec.SUCCESS})

    async def test_the_refusal_sentence_follows_lang(self) -> None:
        """被挡的那句和 400 同一把尺子：``lang=en`` 就整句英文，别中英夹着说。"""
        await self._bucket("1")
        self.script_vl(_perception_json())
        await self._push(0)
        env = (await self._push(1, lang="en")).json()
        self.assertEqual(env["code"], ec.RATE_LIMITED)
        self.assertFalse(any("\u4e00" <= ch <= "\u9fff" for ch in env["error"]), env["error"])
        self.assertIn("Rate limit", env["error"])


class GateMessageShapeTest(_AlarmBase):
    """每条 400 都得是填好的句子（与限流无关，同属「出口形状」这一类钉子）。"""

    async def test_no_gate_message_ships_an_unfilled_placeholder(self) -> None:
        """回包里不许带模板花括号。

        12-03 打注入时撞见的现形案：同一条 ``event_shape`` 文案分两段字面量拼，前一段是
        f-string、后一段忘了加 ``f``，``{{lim}}`` 原样发给客户，回包读起来是「汉字不超过
        {12} 个字」。逐条钉住而不是只钉那一条：以后再加闸门，句子从这条用例路过。
        """
        cases = [
            {"focus_events": ["这是一个明显超过十二个汉字的很长很长的标签写法"]},
            {"watch_objects": ["这是一整句话而不是一个对象说法，用来撞形状闸门"]},
            {"regions": [{"name": "这是一个明显超过三十个字符的候选区域名称写法用来撞长度闸门",
                          "bbox": [0.1, 0.1, 0.6, 0.6]}]},
            {"regions": [{"name": "门口", "bbox": [0.9, 0.1, 0.1, 0.6]}]},
        ]
        refused = 0
        for i, cfg in enumerate(cases):
            r = await self.client.post("/api/ai/recognize", json={
                "image_url": "http://img/ph.jpg", "event_id": f"ev-ph-{i}", "config": cfg})
            if r.status_code == 400:
                refused += 1
                self.assertNotIn("{", str(r.json()["error"]), r.text[:240])
                self.assertNotIn("}", str(r.json()["error"]), r.text[:240])
        self.assertGreaterEqual(refused, 3, f"这几条本该 400，只拦住 {refused} 条")


# ===========================================================================
# 「哪几天生效」（config.days）—— 12-06 加的这一维，判据全钉在这里
# ===========================================================================
class DaysContractTest(_AlarmBase):
    """值域、跨天归属、兜底、出参与两个接口的读数。

    为什么这一族要单独钉：「周六夜里有人进店」这种句子，钟点那一半永远算得对，
    日子那一半丢了也不报错 —— 客户看到的是配好了，实际是每天。DEV 清单第 13 条
    照出来的正是这一类静默降级。
    """

    def test_the_h5_week_list_is_the_backends(self) -> None:
        """手机那一屏的七个值必须与 ``WEEK_DAYS`` 逐字相同（跨语言同源，谁也不能另抄）。"""
        import pathlib
        import re

        from common import alarm_core as core
        root = pathlib.Path(_APP_ROOT).resolve().parent
        h5 = (root / "deliverables" / "AI值守-H5设置界面模拟" / "index.html").read_text(
            encoding="utf-8")
        m = re.search(r"const WEEK = \[([^\]]+)\]", h5)
        self.assertIsNotNone(m, "H5 里那排生效日的值域找不到了：它抄的是哪一份？")
        listed = [x.strip().strip('"') for x in m.group(1).split(",")]
        self.assertEqual(listed, list(core.WEEK_DAYS),
                         "H5 与后端的星期值域漂开了：界面上勾的日子存不进配置")

    def test_every_spelling_lands_on_concrete_days(self) -> None:
        """周六/星期六/礼拜六/周末/工作日/英文复数都归成具体几天；节假日那种**不认**。"""
        from common import alarm_core as core
        cases = [
            ("周六有人进店", ["周六"]),
            ("星期六和星期天", ["周六", "周日"]),
            ("礼拜三有人提醒", ["周三"]),
            ("周末夜里有人进店", ["周六", "周日"]),
            ("工作日上午有人进仓库", ["周一", "周二", "周三", "周四", "周五"]),
            ("on Saturdays and Sundays", ["周六", "周日"]),
            ("alert me on weekdays after 10pm", ["周一", "周二", "周三", "周四", "周五"]),
            ("during the weekend", ["周六", "周日"]),
            ("working days only", ["周一", "周二", "周三", "周四", "周五"]),
            ("有人进店提醒我", []),
            # 节假日不是星期几：认了就等于我方替客户决定哪天算工作日
            ("国庆节假日不要提醒", []),
            # 12-08：排除说法要认。「周末不算」客户说的是周一到周五，兜底只认词不认否定时
            # 会展开成「只在周六周日」—— 线上 6 次里真出过一次反的
            ("上班时间在收银台区域发现有人停留超过五分钟提醒我，周末不算",
             ["周一", "周二", "周三", "周四", "周五"]),
            ("除了周末，其他时候有人进店提醒我",
             ["周一", "周二", "周三", "周四", "周五"]),
            ("周日不用管，周一、周三有人提醒", ["周一", "周三"]),
            # 「别人」那个「别」不是排除：按排除处理就把客户要的两天关掉了
            ("周末别人进店提醒我", ["周六", "周日"]),
            # 七天全排除 = 这句自相矛盾，不替客户猜（回空 = 每天，由确认屏念出来）
            ("周末不算，工作日也别", []),
            # 12-11 DEV N-075：「隔周一次」是**次数**不是星期几。这把尺子从前按子串认，
            # 「隔周一 次」里那个「周一」被认成生效日 —— 同一处还连着错三条
            ("隔周一次", []),
            ("每周一次有人进店提醒", []),
            ("一周三次", []),
            ("两周一次盘点", []),
            # 让路只让"次/回/遍"紧跟的那一种：真说了星期几的两句必须照旧认
            ("周三那次报警也提醒我", ["周三"]),
            ("每周一早上有人进店提醒", ["周一"]),
        ]
        for text, want in cases:
            with self.subTest(text=text):
                self.assertEqual(core.days_from_text(text), want)

    def test_the_cycle_schedule_is_named_not_invented(self) -> None:
        """「隔周/一周三次」那一族要认得出来（说破用），也别把「每周一」当周期。

        判点写在 :func:`common.alarm_core.cycle_freq_said`：这一句落不成「哪几天」，
        尺子让路之后必须当场说一句 —— 不说破就等于悄悄按每天配上，客户要等没收到提醒才发现。
        """
        for text in ("隔周一次", "每周一次有人进店提醒", "一周三次", "每隔一周盘一次", "双周一次",
                     "每隔一天提醒", "每两天有人进店里提醒我", "隔一个月报一次"):
            with self.subTest(text=text):
                self.assertTrue(core.cycle_freq_said(text), text)
        for text in ("每周一早上有人进店提醒", "周三下午盘点", "周末一次", "有人进店提醒我",
                     "每天傍晚有人进店提醒", "每日盘点一次"):
            with self.subTest(text=text):
                self.assertEqual("", core.cycle_freq_said(text), text)

    async def test_the_cycle_schedule_says_so_on_the_screen(self) -> None:
        """整屏读数：这句不再记成"每周一"，且屏上必须出现那句「按周期轮着来…做不到」。"""
        self.script_chat(_intent_json(focus_events=["人员进店"], days=[]))
        data = self.data(await self.client.post("/api/ai/intent", json={
            "message": "隔周一次有人进店就提醒我", "session_id": "days-freq"}))
        self.assertNotIn("周一", (data.get("config") or {}).get("days") or [],
                         "频次说法不许被落成某一天")
        self.assertIn("按周期轮着来", str(data.get("note") or ""),
                      "让路之后不挂那句，就是静默按每天配上")

    def test_reconcile_days_undoes_an_inverted_model_value(self) -> None:
        """模型给的 days 和原话里的排除撞了：以否定为准摘掉并取补，不是留着反的那份。

        兜底只在「模型没给」时跑，所以「给了但给反」这一半得由同一处收 —— 判据、
        三种形状与为什么不替客户猜，都写在 :func:`common.alarm_core.reconcile_days`。
        """
        from common import alarm_core as core
        got = core.reconcile_days({"days": ["周六", "周日"]},
                                  "上班时间在收银台区域发现有人，周末不算")
        self.assertEqual(got["days"], ["周一", "周二", "周三", "周四", "周五"], got)
        # 没有排除说法时逐字不动（也不换个对象出来，免得后面比身份的地方踩空）
        same = {"days": ["周六", "周日"]}
        self.assertIs(core.reconcile_days(same, "周六周日有人进店"), same)
        # 模型没给 + 原话只说了排除 → 取补，而不是"没提过"
        self.assertEqual(core.reconcile_days({"days": []}, "周日不要提醒")["days"],
                         ["周一", "周二", "周三", "周四", "周五", "周六"])

    def test_norm_days_wipes_values_outside_the_domain(self) -> None:
        from common import alarm_core as core
        self.assertEqual(core.norm_days(["周六", "周日", "周六", "节假日", "星期六"]),
                         ["周六", "周日"])
        self.assertEqual(core.norm_days("周六、周日"), ["周六", "周日"])
        self.assertEqual(core.norm_days(None), [])
        self.assertEqual(core.norm_days(["工作日"]),
                         ["周一", "周二", "周三", "周四", "周五"],
                         "库里不存「工作日」这种符号：存了就每个读配置的人各自展开一次")

    def test_cross_day_window_belongs_to_the_day_it_started_on(self) -> None:
        """跨天窗的后半夜属于**前一天那个晚上**：配「周六 22:00~08:00」不该管周日夜里。"""
        from common import alarm_core as core
        tr = {"start": "22:00", "end": "08:00"}
        # 2026-12-05 周六 / 12-06 周日 / 12-07 周一 / 12-08 周二
        self.assertIs(True, core.in_window("2026-12-05T23:00:00", tr, ["周六"]))
        self.assertIs(True, core.in_window("2026-12-06T03:00:00", tr, ["周六"]),
                      "周日凌晨 3 点是周六那个晚上的后半段，必须算命中")
        self.assertIs(False, core.in_window("2026-12-06T23:00:00", tr, ["周六"]),
                      "周日夜里 11 点是**周日**那个晚上，客户没说它")
        self.assertIs(False, core.in_window("2026-12-05T12:00:00", tr, ["周六"]),
                      "日子对了钟点不对，也该压掉")

    def test_no_days_is_the_same_verdict_as_the_clock_alone(self) -> None:
        """没配生效日时，新函数与老函数必须给同一个答案（老配置行为逐字节不变）。"""
        from common import alarm_core as core
        for tr in ({"start": "22:00", "end": "08:00"}, {"start": "09:00", "end": "18:00"}, None):
            for stamp in ("2026-12-05T23:00:00", "2026-12-06T03:00:00", "2026-12-07T12:00:00",
                          "2026-12-07", "2026-12-07T18:00:00Z"):
                with self.subTest(tr=tr, stamp=stamp):
                    self.assertEqual(core.in_window(stamp, tr, []),
                                     core.in_time_range(stamp, tr))
        # 只有日期没时刻：判不了就说判不了，别由星期那一层盖成一个假 False
        self.assertIsNone(core.in_window("2026-12-07", {"start": "22:00", "end": "08:00"}, ["周三"]))

    def test_outward_config_only_carries_days_when_configured(self) -> None:
        """「没有就不给」：没配生效日的回包键集与今天完全一致。"""
        from common import alarm_core as core
        plain = core.outward_config({"focus_events": ["人员进入"], "time_range": None,
                                     "days": [], "regions": []})
        self.assertNotIn("days", plain, "空数组留在包里 = 客户以为一天都不生效")
        self.assertNotIn("days", core.outward_config(core.draft_default()))
        picked = core.outward_config({"focus_events": ["人员进入"], "days": ["周六", "周日"]})
        self.assertEqual(picked["days"], ["周六", "周日"])

    async def test_intent_lands_days_and_reads_them_back(self) -> None:
        """替身给了 days 就要落进配置，并且确认句里念出来（不念=客户看不见自己配了哪天）。"""
        self.script_chat(_intent_json(focus_events=["人员进入"], mute_events=[],
                                      time_range={"start": "22:00", "end": "08:00"},
                                      days=["周六", "周日"]))
        data = self.data(await self.client.post("/api/ai/intent", json={
            "message": "周六周日晚上10点以后有人进店提醒我", "session_id": "sess-days-1"}))
        cfg = data.get("config") or {}
        self.assertEqual(cfg.get("days"), ["周六", "周日"], cfg)
        said = str(data.get("confirm_text") or data.get("reply") or "")
        self.assertIn("生效日：周六、周日", said, f"确认屏没念出生效日：{said}")

    async def test_the_ruler_backs_up_a_model_that_forgot_days(self) -> None:
        """模型漏给那一格时程序按原话兜：客户说周六、配成每天，是这一维最坏的错法。"""
        self.script_chat(_intent_json(focus_events=["人员进入"], mute_events=[],
                                      time_range={"start": "22:00", "end": "08:00"}))
        data = self.data(await self.client.post("/api/ai/intent", json={
            "message": "周六晚上10点以后有人进店提醒我", "session_id": "sess-days-2"}))
        self.assertEqual((data.get("config") or {}).get("days"), ["周六"],
                         "模型没给 days，程序尺子也没兜住")

    async def test_holiday_phrasing_is_called_out(self) -> None:
        """「节假日/调休」这种不是星期几的说法：不认，但当场说一句并念出落成的窗口。"""
        self.script_chat(_intent_json(focus_events=["人员进入"], mute_events=[],
                                      time_range={"start": "22:00", "end": "08:00"}))
        data = self.data(await self.client.post("/api/ai/intent", json={
            "message": "国庆节假日晚上有人进店提醒我", "session_id": "sess-days-3"}))
        note = str(data.get("note") or "")
        self.assertIn("不是星期几", note, f"节假日这一层没说破：{note}")
        # 那句里必须带上**这次真正落成的窗口**：写死一句「当天 22:00 到第二天 08:00」会把
        # 这句测线钉在自己的假设上 —— 这句里「晚上」套的是代称默认窗，不是 22:00。
        landed = (data.get("config") or {}).get("time_ranges")
        from common import alarm_core as core
        self.assertIn(core.windows_text(landed), note, f"那句里没带这次落成的窗口：{note}")

    async def test_recognize_suppresses_on_the_wrong_weekday(self) -> None:
        """接口二：日子不对时，归因要说「不在生效日」而不是「不在时间段」。

        压不压由宏视规则引擎定（11-23 既定口径：时段与勿扰都是他们的输入，不是分析层的
        裁决权）—— 命中关注就照样 suggest，但这一格必须说清是哪一层对不上，
        否则客户拿着「不在检测时间段内」去改钟点，而钟点本来就是对的。
        """
        self.script_vl(_perception_json(detected_events=["人员进入"]))
        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/day1.jpg", "event_id": "ev-day-wrong",
            "captured_at": "2026-12-09T23:00:00+08:00",      # 周三晚上
            "config": {"focus_events": ["人员进入"],
                       "time_range": {"start": "22:00", "end": "08:00"},
                       "days": ["周六"]}}))
        self.assertIs(True, data["time_in_range"], "钟点其实是对的")
        self.assertIs(False, data["days_in_range"])
        self.assertEqual(data["days_configured"], ["周六"])
        self.assertIn("不在生效日里", data["business_reason"], data["business_reason"])
        self.assertNotIn("不在检测时间段内", data["business_reason"],
                         "对不上的是日子，归因写成时段会把人引去改钟点")

    async def test_recognize_rejects_a_value_that_is_not_a_weekday(self) -> None:
        """贵方直传 config 时值域外的写法当场 400：这一路没有自然语言可以再问一句。"""
        self.script_vl(_perception_json(detected_events=["人员进入"]))
        resp = await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/day4.jpg", "event_id": "ev-day-bad",
            "captured_at": "2026-12-06T23:00:00+08:00",
            "config": {"focus_events": ["人员进入"], "days": ["节假日"]}})
        self.assertFalse(resp.json()["ok"], resp.text[:200])
        self.assertIn("不是星期几", str(resp.json()["error"]), resp.text[:200])

    async def test_recognize_expands_group_words_from_the_client(self) -> None:
        """贵方传「周末」这种集合词也收：当场展开成两天，库里与出参都是具体几天。"""
        self.script_vl(_perception_json(detected_events=["人员进入"]))
        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/day5.jpg", "event_id": "ev-day-group",
            "captured_at": "2026-12-06T23:00:00+08:00",      # 周日 23:00 = 周日那个晚上
            "config": {"focus_events": ["人员进入"],
                       "time_range": {"start": "22:00", "end": "08:00"},
                       "days": ["周末"]}}))
        self.assertEqual(data["days_configured"], ["周六", "周日"],
                         "出参里存的该是展开后的两天，不是「周末」这个符号")
        self.assertIs(True, data["days_in_range"])

    async def test_recognize_alerts_in_the_second_morning_hours(self) -> None:
        """周六夜里配到次日 08:00：周日凌晨 3 点那条要照报（同一个晚上）。"""
        self.script_vl(_perception_json(detected_events=["人员进入"]))
        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/day2.jpg", "event_id": "ev-day-early",
            "captured_at": "2026-12-06T03:00:00+08:00",      # 周日凌晨
            "config": {"focus_events": ["人员进入"],
                       "time_range": {"start": "22:00", "end": "08:00"},
                       "days": ["周六"]}}))
        self.assertTrue(data["suggest_alarm"], data["business_reason"])
        self.assertIs(True, data["days_in_range"])

    async def test_recognize_shape_is_unchanged_without_days(self) -> None:
        """没配生效日时这两格整个不给：老调用方读到的键集与今天逐字相同。"""
        self.script_vl(_perception_json(detected_events=["人员进入"]))
        data = self.data(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/day3.jpg", "event_id": "ev-day-none",
            "captured_at": "2026-12-06T03:00:00+08:00",
            "config": {"focus_events": ["人员进入"],
                       "time_range": {"start": "22:00", "end": "08:00"}}}))
        self.assertNotIn("days_in_range", data)
        self.assertNotIn("days_configured", data)
        self.assertTrue(data["suggest_alarm"])


class RiskWayOutOnConfirmTest(_AlarmBase):
    """⚠️ 那句之后的出路：确认屏给不给得出、点下去是不是只换不加（12-10 他勾的前三条）。"""

    async def test_confirm_screen_offers_the_flame_wording(self) -> None:
        self.script_chat(_intent_json(focus_events=["烟雾出现"], mute_events=[]))
        data = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "车棚有烟雾了提醒我，全天都算"}))
        self.assertEqual(data["status"], "pending_confirm", data)
        self.assertIn("初起小火可能漏看", data.get("note") or "", data)
        self.assertIn("明火出现", (data.get("clarify") or {}).get("options") or [], data)

    async def test_clicking_it_swaps_instead_of_adding(self) -> None:
        """点「明火出现」= 把刚起的那条烟雾换掉。留两条的话客户看到的是两条都在响。"""
        self.script_chat(_intent_json(focus_events=["烟雾出现"], mute_events=[]))
        first = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "车棚有烟雾了提醒我，全天都算"}))
        sid = first["session_id"]
        self.script_chat(_intent_json(focus_events=["明火出现"], mute_events=[]))
        again = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "明火出现", "session_id": sid}))
        self.assertEqual(["明火出现"], again["config"]["focus_events"], again)

    async def test_the_ask_screen_does_not_take_the_risk_way_out(self) -> None:
        """追问那一屏的选项只回答当前这一问（12-09 他定的），出路只在确认屏给。

        出路值确实进了 ``offered``（点下去要认成换说法），但它不能出现在时段那一问的候选里，
        否则「全天」和「明火出现」并排，客户点哪个算哪个意思。
        """
        self.script_chat(_intent_json(focus_events=["烟雾出现"], mute_events=[],
                                     time_range=None))
        first = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "车棚有烟雾了提醒我"}))
        self.assertEqual(first["status"], "clarify", first)
        asked = (first.get("clarify") or {}).get("options") or []
        self.assertTrue(asked, first)
        self.assertNotIn("明火出现", asked, f"出路挤进了追问那一屏：{asked}")

    async def test_the_count_button_is_a_zero_call_action(self) -> None:
        """动作句在登记任务之前接住：这条路径一次模型都不打，且没阈值时不假装改过。"""
        chat = self.script_chat(_intent_json())
        data = self.data(await self.client.post("/api/ai/intent", json={
            "message": core.RISK_COUNT_OFF,
            "current": {"focus_events": ["人员出现"],
                        "time_range": {"start": "09:00", "end": "18:00"}}}))
        self.assertEqual(chat.n, 0, "摘阈值不该打模型")
        self.assertEqual(data["status"], "clarify", data)
        self.assertIn("没有按个数算", data["reply"], data)


    async def test_a_plain_confirm_still_gets_a_row(self) -> None:
        """没有任何异议的那一屏也要有一排可点（12-10 他定的模型：不许一会有一会没有）。"""
        self.script_chat(_intent_json())
        data = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "晚上10点以后有人进店提醒我，宠物不要提醒"}))
        self.assertEqual(data["status"], "pending_confirm", data)
        opts = (data.get("clarify") or {}).get("options") or []
        self.assertTrue(1 <= len(opts) <= 3, f"这一排该有 1~3 条：{opts}")
        self.assertIn("换个时间段", opts, opts)

    async def test_the_saved_screen_also_offers_a_row(self) -> None:
        self.script_chat(_intent_json())
        first = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "晚上10点以后有人进店提醒我"}))
        sid = first["session_id"]
        self.script_chat(_intent_json())
        saved = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "确认", "session_id": sid}))
        self.assertEqual(saved["status"], "saved", saved)
        self.assertTrue(((saved.get("clarify") or {}).get("options") or [])[:1], saved)

    async def test_tapping_an_edit_entry_asks_that_question_without_the_model(self) -> None:
        """点「换个时间段」= 直接问那一问，一次模型都不打；候选就是现成的那一条。"""
        chat = self.script_chat(_intent_json())
        data = self.data(await self.client.post("/api/ai/intent", json={
            "message": "换个时间段",
            "current": {"focus_events": ["人员进入"],
                        "time_range": {"start": "22:00", "end": "08:00"}}}))
        self.assertEqual(chat.n, 0, "改哪儿不该重跑抽取")
        self.assertEqual(data["status"], "clarify", data)
        self.assertIn("几点到几点", data["reply"], data)
        self.assertEqual([core.TIME_ASK_ALL_DAY], data["clarify"]["options"], data)

    async def test_the_area_entry_offers_drawn_blocks_when_they_exist(self) -> None:
        data = self.data(await self.client.post("/api/ai/intent", json={
            "message": "改检测区域",
            "current": {"focus_events": ["人员进入"],
                        "regions": [{"name": "店门口桌椅区", "bbox": [0.1, 0.1, 0.4, 0.4]}]}}))
        self.assertEqual(data["status"], "clarify", data)
        asked = data["clarify"]["options"]
        self.assertIn("店门口桌椅区", asked, asked)
        self.assertIn(core.NO_REGION, asked, asked)


class ApplyActionTest(_AlarmBase):
    """需补充那一屏三格选完一起交：照那份选择进待确认，一次模型都不打（12-10 他定的形状）。"""

    async def test_apply_uses_the_picked_config_as_is(self) -> None:
        chat = self.script_chat(_intent_json())
        data = self.data(await self.client.post("/api/ai/intent", json={
            "message": "就按这三条设", "action": "apply",
            "current": {"focus_events": [{"label": "火焰出现",
                                         "regions": ["电动车停放区"]}],
                        "mute_events": [], "time_ranges": [],
                        "regions": [{"name": "电动车停放区", "bbox": [0.1, 0.1, 0.5, 0.5]},
                                    {"name": "广场步行通道", "bbox": [0.1, 0.6, 0.5, 0.9]}]}}))
        self.assertEqual(chat.n, 0, "客户刚确认过的抽取不该再让模型抽一遍")
        self.assertEqual(data["status"], "pending_confirm", data)
        self.assertEqual(data["config"]["focus_events"],
                         [{"label": "火焰出现", "regions": ["电动车停放区"]}], data)
        self.assertIn("检测区域：电动车停放区", data["confirm_text"], data)
        self.assertIn("火焰出现", data["config"]["focus_events"][0]["label"], data)

    async def test_apply_keeps_the_picked_days(self) -> None:
        """③ 生效日那一格点出来的日子必须跟着进去（12-10 他这句：「别人不是不清楚你到底选了个啥」）。

        后端一直抽得出「只在周末」→ ``days=['周六','周日']``，确认屏那句也一直在念「生效日：…」；
        缺的是**这一格在「需补充」屏上没有落点**，而补上落点之后 ``_apply_screen`` 又没接
        ``current.days`` —— 客户在屏上点了「工作日」，存下来的还是上一轮那份。
        """
        data = self.data(await self.client.post("/api/ai/intent", json={
            "message": "就按这三条设", "action": "apply",
            "current": {"focus_events": ["人员出现"], "mute_events": [], "time_ranges": [],
                        "days": ["周一", "周二", "周三", "周四", "周五"]}}))
        cfg = data.get("config") or {}
        self.assertEqual(cfg.get("days"), ["周一", "周二", "周三", "周四", "周五"], cfg)
        self.assertIn("生效日：周一、周二、周三、周四、周五", data["confirm_text"], data)

    async def test_apply_with_no_days_clears_them(self) -> None:
        """反面：这一格点「每天」= 空表，不能把上一轮那份周末留在里面。"""
        data = self.data(await self.client.post("/api/ai/intent", json={
            "message": "就按这三条设", "action": "apply",
            "current": {"focus_events": ["人员出现"], "time_ranges": [], "days": []}}))
        cfg = data.get("config") or {}
        self.assertEqual(cfg.get("days") or [], [], cfg)
        self.assertNotIn("生效日", str(data.get("confirm_text")), data)

    async def test_apply_without_an_event_asks_again(self) -> None:
        """一格事件都没选：不存一条永远不会响的规则，也不许把那颗按钮的固定中文交给模型。

        12-13 前端走查实测：这一路以前落回正常那一轮，模型按字面找「这三条」→ 判指代不清回
        ``NOT_SUPPORTED``，客户点的是一颗本该确定性的按钮，看到的却是一屏没有出路的话
        （四个干净会话两轮如此）。现在当场回事件那一问：一次模型都不打，也不把没选过的
        事件当成已勾选（与 12-12「没碰过的格子保持未选」同一条口径）。
        """
        chat = self.script_chat(_intent_json())
        data = self.data(await self.client.post("/api/ai/intent", json={
            "message": "就按这三条设", "action": "apply",
            "current": {"focus_events": [], "regions": []}}))
        self.assertEqual(chat.n, 0, "那颗确认不该让模型解释中文固定句")
        self.assertEqual(data["status"], "clarify", data)
        self.assertNotEqual(data.get("code"), "NOT_SUPPORTED", data)
        opts = (data.get("clarify") or {}).get("options") or []
        self.assertIn("人员进入", opts, opts)
        self.assertEqual(((data.get("config") or {}).get("focus_events") or []), [],
                         "重问那一屏不许顺手把事件填进规则里")

    async def test_apply_with_wiped_event_list_reasks_instead_of_refusing(self) -> None:
        """页面把接口抽到的事件抹空那一形（① 按住不落选 + 差集覆盖）：当场重问，不判不支持。

        钉的是走查里那个真实形状：会话里已经抽到一条写法，客户端发来的 ``current`` 却是空表
        —— 后端既不能照空表存（永远不会响），也不能拿那句固定中文去问模型。
        """
        self.script_chat(_intent_json())
        first = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "晚上有陌生人靠近就提醒我"}))
        sid = first["session_id"]
        cur = dict(first.get("config") or {})
        cur["focus_events"] = []
        chat = self.script_chat(_intent_json())
        data = self.data(await self.client.post("/api/ai/intent", json={
            "message": "就按这三条设", "action": "apply", "session_id": sid, "current": cur}))
        self.assertEqual(chat.n, 0, "这颗确认一次模型都不该打")
        self.assertEqual(data["status"], "clarify", data)
        self.assertNotEqual(data.get("code"), "NOT_SUPPORTED", data)
        self.assertTrue(((data.get("clarify") or {}).get("options") or []), data)
        self.assertEqual(data["session_id"], sid, data)

    async def test_apply_marks_time_and_label_as_answered(self) -> None:
        """三格都是客户亲手选的：时段那一问与「按哪个说法设」那一问不该再问第二次。"""
        self.script_chat(_intent_json())
        first = self.data(await self.client.post("/api/ai/intent", json={
            "message": "就按这三条设", "action": "apply",
            "current": {"focus_events": ["火焰出现"], "time_ranges": []}}))
        sid = first["session_id"]
        self.script_chat(_intent_json())
        again = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "再加一个宠物不要提醒", "session_id": sid,
                                    "current": first["config"]}))
        self.assertNotEqual(again["status"], "running", again)


class RuleCountRoundTripTest(unittest.TestCase):
    """阈值跟着配置走一个来回：宏视原样推回来不该变成「有人就报」（12-10 他点的第 5 条）。

    以前 ``RuleEvent`` 只有 label/regions，清洗那一层重建行时又只带这两样 ——
    ``count`` 在入参闸门就被当多余键扔了。存他们在库里、推给我们判定的那一头就成了
    「至少 8 个人才算」没了。
    """

    def test_the_field_survives_the_shape_gate(self) -> None:
        from api.recognize import AlarmConfig
        cfg = AlarmConfig(focus_events=[{"label": "多人出现",
                                         "count": {"mode": "至少", "need": 4, "base": "人"}}])
        self.assertEqual(cfg.focus_events,
                         [{"label": "多人出现",
                           "count": {"mode": "至少", "need": 4, "base": "人"}}], cfg.focus_events)

    def test_regions_and_count_travel_together(self) -> None:
        """两块闸门谁也不许吃掉谁：绑块与阈值同时存在时两份都要在。"""
        from api.recognize import AlarmConfig
        cfg = AlarmConfig(
            regions=[{"name": "门口", "bbox": [0.0, 0.0, 0.5, 0.5]}],
            focus_events=[{"label": "多人出现", "regions": ["门口"],
                           "count": {"mode": "超过", "need": 8, "base": "人"}}])
        row = cfg.focus_events[0]
        self.assertEqual(row["regions"], ["门口"], row)
        self.assertEqual(row["count"]["need"], 8, row)

    def test_a_plain_string_rule_still_has_no_count(self) -> None:
        """老形状零变化：纯字符串不该被升成带空 count 的对象。"""
        from api.recognize import AlarmConfig
        self.assertEqual(AlarmConfig(focus_events=["人员出现"]).focus_events, ["人员出现"])

    def test_uncountable_base_and_mode_are_refused_not_dropped(self) -> None:
        """「无」也在 TARGET_BASE 八个里，拿它数目标就是数到 0 → 那条规则永远不响；
        「正好」这一类配置侧本来就不收。两种都要当场说清，不能悄悄当没给。"""
        from pydantic import ValidationError
        from api.recognize import AlarmConfig
        for bad, want in (({"mode": "至少", "need": 3, "base": "无"}, "不是一类对象"),
                          ({"mode": "正好", "need": 3, "base": "人"}, "只认「至少」")):
            with self.assertRaises(ValidationError) as cm:
                AlarmConfig(focus_events=[{"label": "多人出现", "count": bad}])
            self.assertIn(want, str(cm.exception), bad)


class CrossScreenDedupeTest(_AlarmBase):
    """「几个屏都拍到了，只发一条」这一类：当场拒、说清为什么，不许回一个没原因的三格屏。"""

    _SAID = "那个角两个屏都看得到，能不能只给我发一条"

    async def test_it_is_refused_with_the_reason_and_a_way_out(self) -> None:
        chat = self.script_chat(_intent_json())
        data = self.data(await self.client.post(
            "/api/ai/intent", json={"message": self._SAID}))
        body = self.body_of(await self.client.post(
            "/api/ai/intent", json={"message": self._SAID}))
        self.assertEqual(chat.n, 0, "这一族不该打模型")
        self.assertEqual(data["status"], "unsupported", data)
        self.assertEqual(body["code"], ec.NOT_SUPPORTED, body)
        # 原因（跨画面认人）与替代（每屏各设一条）都要在同一句里说到，缺一个就是「随便给一个回复」
        self.assertIn("跨画面认人", data["reply"], data)
        self.assertIn("每个屏各设一条", data["reply"], data)

    async def test_each_screen_reporting_on_its_own_is_not_refused(self) -> None:
        """反例：「两个屏各报一次就行」是要各报，不是要合并 —— 不能判成同一族。"""
        self.assertEqual(core.cross_screen_dedupe_said("两个屏各报一次就行"), "")
        self.assertTrue(core.cross_screen_dedupe_said(self._SAID),
                        "正例要命中：两类线索都在，且挨着")

    def test_the_count_ruler_does_not_swallow_screen_counts(self) -> None:
        """「两个屏」「只发一条」都不是在数目标：数量那一族不该挂上来。"""
        self.assertEqual(core.misread_keys([], self._SAID), [])
        self.assertEqual(core.misread_keys([], "两个屏各报一次就行"), [])
        # 正例一个不丢
        self.assertIn("misread_count_people", core.misread_keys([], "超过8个人提醒我"))
        self.assertIn("misread_count_vehicle", core.misread_keys([], "数一下有多少辆车"))

    def test_a_pet_count_is_not_the_vehicle_family(self) -> None:
        """「只 / 头」是动物的量词：「两只猫」不能吃甲方那句「车多会数不准」（12-11 红测照出来）.

        三族各有各的那句 —— 挂错族比不挂更误导，客户会以为我们在说车。
        """
        keys = core.misread_keys(["两只猫出现"], "正好两只猫出现才提醒我")
        self.assertIn("misread_count_other", keys, keys)
        self.assertNotIn("misread_count_vehicle", keys, keys)
        self.assertNotIn("misread_count_people", keys, keys)


class NoteDedupeTest(unittest.TestCase):
    """同一屏同一件事只说一遍（判据见 api.intent._note 的 announced）。"""

    _RESULT = {"understand": {"guided": "羊出现", "nearest": ["羊倒地"], "gap": "要两帧比",
                              "signals": {}, "inferred_events": []}}
    _DRAFT = {"focus_events": ["羊出现"], "mute_events": [], "approximate": ["羊出现"]}
    _ASK = "这句我们听出几种可能，先按「羊出现」列进这条规则了。您选一个，或者直接说一句要盯什么。"

    def test_no_second_announcement(self) -> None:
        from api import intent as I
        got = I._note(dict(self._RESULT), "cn", [], dict(self._DRAFT), "羊躺着不动",
                      announced=self._ASK)
        note = str(got.get("note") or "")
        self.assertNotIn("为您设置了", note, note)
        self.assertNotIn("给您设上", note, note)
        # 但出路清单与"怎么改回"必须留着 —— 那两件问话里没有，去重不能把信息删没
        self.assertIn("羊倒地", note, note)
        self.assertIn("要改哪里", note, note)

    def test_other_screens_still_say_it(self) -> None:
        """没在问话里报过的屏（确认屏、末屏）照今天念 —— 这条抑制不能顺手把话删没。"""
        from api import intent as I
        got = I._note(dict(self._RESULT), "cn", [], dict(self._DRAFT), "羊躺着不动")
        self.assertIn("为您设置了", str(got.get("note") or ""), got)


class OpenStateWayOutApiTest(_AlarmBase):
    """开合状态那一族的两个观感缺陷（12-10 台上读数照出来的）。"""

    async def test_the_alternative_is_not_the_label_already_set(self) -> None:
        """「卷帘门开启报警」抽出来就是「卷帘门开启」——再摆一颗同样的按钮等于没按钮。"""
        self.script_chat(_intent_json(focus_events=["卷帘门开启"], mute_events=[]))
        data = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "卷帘门开启报警"}))
        opts = ((data.get("alternatives") or {}).get("options")) or []
        self.assertNotIn("卷帘门开启", opts, data)

    async def test_the_caveat_does_not_end_up_with_two_periods(self) -> None:
        """族话术自带句号收尾，动作句又以一个句号领起 —— 拼起来就是「请留意。。」那种。"""
        self.script_chat(_intent_json(focus_events=["门被打开"], mute_events=[]))
        data = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "门被打开就通知我"}))
        note = str(data.get("note") or "")
        self.assertNotIn("。。", note, note)
        self.assertNotIn("..", note, note)

    async def test_the_recommended_wording_is_the_one_a_frame_can_decide(self) -> None:
        """① 那格的推荐位给「门开着」，客户原话那条留在旁边可点回来（12-10 他选的）。

        原先的形状自相矛盾：同一屏上 ⚠️ 说「门、卷帘门看的是这一帧里的状态，不是开合那一下」，
        而写进规则的却是那条判不了的「门被打开」——客户默认点下去存的、复述句念的、
        识别侧永远不报的都是它。出路那条（判得了的）反而排在第二个当"建议"。
        """
        chat = self.script_chat(_intent_json(focus_events=["门被打开"], mute_events=[],
                                             time_range=None))
        data = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "门被打开就通知我",
                                    "session_id": "oswap-api-1"}))
        cfg = data.get("config") or {}
        self.assertEqual(cfg.get("focus_events"), ["门开着"],
                         f"默认存的还是判得了的那条以外：{cfg}")
        self.assertEqual(cfg.get("approximate"), ["门开着"],
                         "换过去的那条要按「我方起的写法」留痕")
        clickable = [*((data.get("clarify") or {}).get("options") or []),
                     *((data.get("alternatives") or {}).get("options") or [])]
        self.assertIn("门被打开", clickable, "原话那条必须还在同一格里点得到")
        # 不多问一句「这条按哪个说法设」：那一问是替我方凭空起的词兜底的，这里不是凭空
        self.assertNotIn("听出几种可能", str((data.get("clarify") or {}).get("question") or ""),
                         data.get("clarify"))
        self.assertIn("不是开合那一下", str(data.get("note") or ""), data.get("note"))
        self.assertEqual(chat.n, 2, "换写法是程序按物件推的，不该多打一次模型")

    async def test_typing_the_original_wording_back_also_replaces_it(self) -> None:
        """客户不点按钮、照自己那句**再打一遍**，也必须换回原话，而不是被再换一次。

        上一版只接住了点选那一路：打字这一路 `understand` 重跑，`open_state_swap` 又把
        「门被打开」换成了「门开着」，等于他改不回自己的词（台上实测 T2 仍是 ['门开着']）。
        """
        sid = "oswap-api-3"
        self.script_chat(_intent_json(focus_events=["门被打开"], mute_events=[], time_range=None),
                         _intent_json(focus_events=["门被打开"], mute_events=[], time_range=None))
        first = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "门被打开就通知我", "session_id": sid}))
        self.assertEqual((first.get("config") or {}).get("focus_events"), ["门开着"], first)
        back = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "门被打开", "session_id": sid}))
        cfg = back.get("config") or {}
        self.assertEqual(core.rule_labels(cfg.get("focus_events") or []), ["门被打开"],
                         f"再说一遍自己的那句没换回来：{cfg}")
        self.assertEqual(cfg.get("approximate") or [], [],
                         "这是他自己话里的词，不该还标成我方起的写法")


class StudyDowngradeApiTest(_AlarmBase):
    """「孩子在书桌前学习」这一屏：默认设判得了的那条，原话与其余几条在同一格可点。

    12-10 他这三句连着定的：「算能判」→「按这种方式：说破判不了、先按降级那条设」→
    「或者儿童玩手机或儿童看书都可以，反正是让客户选有啥关系？」
    """

    async def test_the_default_is_a_wording_that_can_actually_fire(self) -> None:
        chat = self.script_chat(_intent_json(
            focus_events=["儿童在书桌前学习"], mute_events=[], time_range=None,
            nearest=["儿童玩手机", "儿童看书"]))
        data = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "孩子在书桌前学习就提醒我",
                                    "session_id": "study-api-1"}))
        cfg = data.get("config") or {}
        self.assertEqual(cfg.get("focus_events"), ["儿童玩手机"],
                         f"默认那条不是判得了的替代：{cfg}")
        self.assertEqual(cfg.get("approximate"), ["儿童玩手机"], "换过去的那条要留痕")
        opts = ((data.get("alternatives") or {}).get("options")) or []
        self.assertIn("儿童在书桌前学习", opts, f"他自己那句必须还能点回来：{opts}")
        note = str(data.get("note") or "")
        self.assertIn("先按「儿童玩手机」为您设置", note, note)
        self.assertIn("学习和玩手机等姿态接近", note, "甲方写好的那句精度提示要同在")
        # 不多问一句「这条按哪个说法设」：替代就在同一格里可点
        self.assertNotIn("听出几种可能", str((data.get("clarify") or {}).get("question") or ""),
                         data.get("clarify"))
        self.assertEqual(chat.n, 2, "替代是模型给的，这一族只花一次调用")

    async def test_picking_the_original_wording_replaces_not_adds(self) -> None:
        sid = "study-api-2"
        self.script_chat(_intent_json(focus_events=["儿童在书桌前学习"], mute_events=[],
                                      time_range=None, nearest=["儿童玩手机"]),
                         _intent_json(focus_events=["儿童在书桌前学习"], mute_events=[]))
        first = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "孩子在书桌前学习就提醒我", "session_id": sid}))
        self.assertEqual((first.get("config") or {}).get("focus_events"), ["儿童玩手机"], first)
        back = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "儿童在书桌前学习", "session_id": sid}))
        cfg = back.get("config") or {}
        self.assertEqual(core.rule_labels(cfg.get("focus_events") or []), ["儿童在书桌前学习"],
                         f"点回原话那条变成两条并存：{cfg}")
        self.assertEqual(cfg.get("approximate") or [], [], "这是他自己话里的词，不该还标成我方起的")

    async def test_phone_playing_is_not_downgraded(self) -> None:
        """反面钉住：玩手机/看书 本来就判得出，不许顺手降级（那等于替客户把需求改窄）。"""
        self.script_chat(_intent_json(focus_events=["儿童玩手机"], mute_events=[],
                                      time_range=None))
        data = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "孩子在玩手机通知我", "session_id": "study-api-3"}))
        cfg = data.get("config") or {}
        self.assertEqual(cfg.get("focus_events"), ["儿童玩手机"], cfg)
        self.assertEqual(cfg.get("approximate") or [], [], cfg)
        self.assertIsNone(data.get("alternatives"), "没有降级就不该摆那一排")


class InferredWayOutChoicesTest(_AlarmBase):
    """判得出、但只能按姿态推断那一族：默认留客户原话，旁边要有联想出来的几条可选。

    他对着「没戴安全帽要提醒」问的：「这种不是直接认出来的，也还是没有能被识别的，
    就给了一个推荐，没有多余的选择吗？」—— 这一族和「学习」那一族差别只在**不换默认**：
    原话那条本来就设得上，客户要的是旁边有得挑。
    """

    async def test_the_inferred_label_stays_but_choices_are_offered(self) -> None:
        self.script_chat(_intent_json(focus_events=["人员未戴安全帽"], mute_events=[],
                                      time_range=None,
                                      nearest=["戴安全帽的人员出现", "人员出现"]))
        data = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "没戴安全帽要提醒", "session_id": "inferred-1"}))
        cfg = data.get("config") or {}
        self.assertEqual(cfg.get("focus_events"), ["人员未戴安全帽"],
                         f"这一族不该换默认：{cfg}")
        opts = ((data.get("alternatives") or {}).get("options")) or []
        # 12-13 口径变更：联想排要**同族**，退成泛化条的那一种（「人员出现」= 任何人出现都报）
        # 不再当候选摆出来（判据见 core.drops_attribute）。这一族旁边仍然有得挑（换极性那条在），
        # 12-10 那条「只给了一个推荐、没得挑」的毛病不因此回来。
        self.assertEqual(opts, ["戴安全帽的人员出现"],
                         f"联想出来的同族那条没摆出来，或混进了泛化条：{opts}")
        self.assertNotIn("人员出现", opts, "丢掉属性轴的候选不该出现在这一排")

    async def test_the_label_already_set_is_not_offered_again(self) -> None:
        """已经设上的那条不许当"另一个选择"摆第二遍：点它等于没点。"""
        self.script_chat(_intent_json(focus_events=["人员未戴安全帽"], mute_events=[],
                                      time_range=None,
                                      nearest=["人员未戴安全帽", "戴安全帽的人员出现", "人员出现"]))
        data = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "有人没戴安全帽通知我", "session_id": "inferred-2"}))
        opts = ((data.get("alternatives") or {}).get("options")) or []
        self.assertNotIn("人员未戴安全帽", opts, f"默认那颗又在备选里：{opts}")
        self.assertEqual(opts, ["戴安全帽的人员出现"], opts)   # 12-13：泛化条不再当候选
        self.assertNotIn("人员出现", opts, opts)


class MultiAliasApiTest(_AlarmBase):
    """「白天所有事件…晚上只…」这一句：两段时段都要在，且钟点从表出（12-10 第三刀）。"""

    async def test_both_windows_survive_to_the_reply(self) -> None:
        self.script_chat(_intent_json(focus_events=["人员出现", "人员靠近收银台"],
                                      mute_events=[],
                                      time_range={"start": "06:00", "end": "18:00"}))
        data = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "白天所有事件都通知，晚上只通知有人靠近收银台",
                                    "session_id": "multi-alias-1"}))
        trs = [(w.get("start"), w.get("end"))
               for w in ((data.get("config") or {}).get("time_ranges") or [])]
        self.assertIn(("08:00", "18:00"), trs, f"白天那段没了：{trs}")
        self.assertIn(("18:00", "22:00"), trs, f"晚上那段没从表出：{trs}")
        self.assertNotIn(("06:00", "18:00"), trs, f"模型自己编的钟点留下了：{trs}")


class OperationAskApiTest(_AlarmBase):
    """要我方做操作的句子（圈一块 / 把图发我）：当场答、一个模型都不打、什么都不存。

    12-10 他这句「先把这类的问题处理掉」：裸「能不能」从问能力那张表里摘掉之后，
    这类句子落到了抽取那一路，屏上回的是「这句不是在给这台设备设提醒」——
    既没答做法，也没告诉他下一步。两族答案不同，各自钉一条。
    """

    async def test_drawing_an_area_answers_with_the_steps(self) -> None:
        for said in ("怎么把这块圈出来", "如何重新圈一个区域", "能不能发张图片圈出来这块"):
            chat = self.script_chat(_intent_json())
            data = self.data(await self.client.post("/api/ai/intent", json={
                "message": said, "session_id": "op-draw-" + said[:4]}))
            with self.subTest(said=said):
                self.assertEqual(chat.n, 0, f"这一屏该零调用：{said}")
                self.assertIn("上传", str(data.get("reply") or ""), data)
                self.assertEqual((data.get("config") or {}).get("focus_events") or [], [],
                                 "答做法那一屏不该顺手存下一条规则")

    async def test_asking_for_a_picture_says_what_cannot_be_done(self) -> None:
        for said in ("能不能把那张图发我看看", "能不能截个图给我"):
            chat = self.script_chat(_intent_json())
            data = self.data(await self.client.post("/api/ai/intent", json={
                "message": said, "session_id": "op-send-" + said[:4]}))
            with self.subTest(said=said):
                self.assertEqual(chat.n, 0, f"这一屏该零调用：{said}")
                reply = str(data.get("reply") or "")
                self.assertIn("发不出去", reply, reply)
                self.assertIn("上传", reply, "做不到那句要给一条当下做得动的出路")


class IdentifyAskTest(_AlarmBase):
    """「是货车还是叉车」这一档：对象说得出就给可点的写法，说不出就说出缺的是哪一块。

    12-10 他这句：「你现在问句或者找不到主体，退到默认的回复了吧，导致了别人认为你文不对题…
    搞两个主体，货车出现，叉车出现让客户选吗…真的实在没法修改，那就婉转一点拒绝」。
    """

    async def test_nameable_objects_become_clickable_choices(self) -> None:
        chat = self.script_chat(_intent_json(understood=True, supported=True,
                                             focus_events=[], mute_events=[],
                                             intent_kind="identify",
                                             nearest=["货车出现", "叉车出现"], gap=""))
        data = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "是货车还是叉车", "session_id": "idn-1"}))
        self.assertEqual(data["status"], "clarify", data)
        self.assertEqual((data.get("clarify") or {}).get("options"), ["货车出现", "叉车出现"], data)
        self.assertIn("画面里那一个是什么", str((data.get("clarify") or {}).get("question")), data)
        self.assertEqual((data.get("config") or {}).get("focus_events") or [], [],
                         "只答不存：这一屏不该顺手存下一条规则")
        self.assertNotIn("看不看得到", str(data.get("reply") or ""), data)
        self.assertEqual(chat.n, 2, "判这一档要花一次模型，不该再打第二遍")

    async def test_no_object_names_the_missing_part_instead(self) -> None:
        """「门口那个是啥」：一个对象都没说出来 → 不摆清单词兜底，说出缺的是哪一块。"""
        self.script_chat(_intent_json(understood=True, supported=True, focus_events=[],
                                      mute_events=[], intent_kind="identify", nearest=[],
                                      gap="这句没说出是什么东西"))
        data = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "门口那个是啥", "session_id": "idn-2"}))
        said = str((data.get("clarify") or {}).get("question") or data.get("reply") or "")
        self.assertIn("没认出您说的是哪一个东西", said, data)
        self.assertIn("那辆货车", said, "引导那句要含当下做得动的说法")
        self.assertEqual((data.get("clarify") or {}).get("options"), [core.NO_QUESTION],
                         "没有依据就不给按钮，只留「先不设，我就问问」那一条")

    async def test_a_capability_question_leads_to_a_settable_wording(self) -> None:
        """问能力那一路也引导：候选从**他话里那些词**取，不再回那句带无关例子的默认话术。

        他这句：「能不能看到门口／货架下面有人能看到吗，那这种不能引导吗？…
        我要引导按可以设置的方向去讲…就是不要回那个默认的话术」。
        代价一并钉住：这一路从 0 次调用变成 1 次（候选得模型给），
        但**存不存仍由中文尺子判** —— 模型就算抽出了事件也不许存。
        """
        chat = self.script_chat(_intent_json(understood=True, supported=True,
                                             focus_events=["门口有人出现"], mute_events=[],
                                             intent_kind="ask",
                                             nearest=["门口有人出现"], gap=""))
        data = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "能不能看到门口", "session_id": "idn-3"}))
        opts = (data.get("clarify") or {}).get("options") or []
        self.assertEqual(chat.n, 2, "候选是模型给的，这一路现在要一次调用")
        self.assertIn("门口有人出现", opts, f"引导那一排没带上他自己说的那个：{opts}")
        self.assertIn("点下面一个", str((data.get("clarify") or {}).get("question") or ""), data)
        self.assertNotIn("有人进院子", str(data.get("reply") or ""),
                         "末尾那个与他无关的例子已经摘掉")
        self.assertEqual((data.get("config") or {}).get("focus_events") or [], [],
                         "问句照旧只答不存：模型抽出了事件也不能存")


class NextTurnReplayTest(_AlarmBase):
    """换轮那一问的两颗答案：答"不用"回到刚才那一屏，答"是"换会话号且只说一遍。

    这一条测线是补的：12-12 浏览器走查照出来，接口层当时没有任何测线覆盖这两答 ——
    屏上出现的是一张 ① 空着却带「确认」的卡（旧实现只拿挂起那行带回的草稿现拼确认屏，
    刚才那句做不到的说法与那颗出路按钮整个不见了）。
    """

    SID = "sess-next-turn"

    async def _ask(self, scripted) -> dict:
        self.stub = self.script_chat(*scripted)
        first = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "有人进店的时候提醒我",
                                    "session_id": self.SID}))
        self.assertEqual("clarify", first["status"], first)
        asked = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "换个话题", "session_id": self.SID}))
        self.assertEqual([core.NEXT_TURN_YES, core.NEXT_TURN_NO],
                         (asked.get("clarify") or {}).get("options"), asked)
        return first

    async def test_no_goes_back_to_the_screen_before_that_question(self) -> None:
        first = await self._ask([_intent_json(time_range=None)])
        before = len(self.stub.calls)
        back = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "不用", "session_id": self.SID}))
        self.assertEqual(self.SID, back["session_id"], '答「不用」不该换会话号')
        self.assertEqual(first["status"], back["status"], back)
        self.assertEqual(first["reply"], back["reply"], "回的不是刚才那一屏那句话")
        self.assertEqual((first.get("clarify") or {}).get("options"),
                         (back.get("clarify") or {}).get("options"), "刚才那排候选没带回来")
        # 这一答是「回上一屏」，不是重新理解一句需求：一次模型都不该多打
        self.assertEqual(before, len(self.stub.calls), back)

    async def test_a_way_out_screen_comes_back_with_its_button(self) -> None:
        """上一屏是「做不到 + 出路」：答「不用」回的就是那一屏，那颗出路照旧在。

        钉的是 12-12 浏览器实测那张空卡：① 一个都没有、上面连一句复述都没有，屏上却写着
        「待确认」并挂一颗「确认」—— 客户点下去存的是空规则。
        """
        sid = "sess-next-turn-deadend"
        way = {"supported": False, "understood": True,
               "unsupported_reason": "「被拿走」要对比前后两张画面才看得出来。",
               "nearest": ["快递出现"], "gap": "前后两帧"}
        cur = {"scene": "未提及", "regions": [{"name": "门口", "bbox": [0.0, 0.2, 0.4, 0.6]}]}
        self.stub = self.script_chat(_intent_json(**way))
        first = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "门口有快递被拿走", "session_id": sid,
                                    "current": cur}))
        asked = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "换个话题", "session_id": sid, "current": cur}))
        self.assertEqual([core.NEXT_TURN_YES, core.NEXT_TURN_NO],
                         (asked.get("clarify") or {}).get("options"), asked)
        before = len(self.stub.calls)
        back = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "不用", "session_id": sid, "current": cur}))
        self.assertEqual(sid, back["session_id"], '答「不用」不该换会话号')
        self.assertEqual(first["status"], back["status"], back)
        self.assertEqual(first["reply"], back["reply"], "回的不是刚才那一屏那句话")
        self.assertEqual((first.get("clarify") or {}).get("options"),
                         (back.get("clarify") or {}).get("options"), "那颗出路没带回来")
        self.assertNotEqual("pending_confirm", back["status"], "又拼了一张空确认卡")
        self.assertEqual(before, len(self.stub.calls), "回上一屏不该再打模型")

    async def test_yes_reopens_the_session(self) -> None:
        await self._ask([_intent_json(time_range=None)])
        moved = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "可以", "session_id": self.SID}))
        self.assertNotEqual(self.SID, moved["session_id"], "答「是」要换成新会话号")


class PendingViewNoteSlotsTest(IsolatedAsyncioTestCase):
    """「等人」那一屏接回来时也要带按格归位的那份提醒。

    12-13 他在后台 sim 页照出来的：四格屏上一句提醒都没有。那一屏是超时后从任务详情
    的 ``pending`` 取回来的，而这里原先只补了整句 ``note`` —— H5 的 ①②③④ 每格读的是
    ``note_slots.<格>``，不读整句，所以慢的那一次就比正常回包少一句解释。
    """

    async def test_pending_view_passes_the_per_slot_note_through(self):
        from api import tasks as tasks_api

        row = SimpleNamespace(task_id="t-slots", suspend_step="clarify_time",
                              input={"lang": "cn", "text": "增氧机停了告诉我"})
        event = SimpleNamespace(status="awaiting", data={
            "reason": "这条规则要限定在几点到几点吗？", "reason_display": "", "options": ["全天"]})
        draft = {"focus_events": ["增氧机停止运转"], "mute_events": [], "time_ranges": [],
                 "days": [], "regions": [], "region": None, "scene": "鱼塘",
                 "misread_hits": ["misread_absent"], "misread_labels": ["增氧机停止运转"]}

        async def fake_events(*_a, **_k):
            return [event]

        async def fake_step_full(*_a, **_k):
            return {"draft": draft}

        async def fake_suspended(*_a, **_k):
            return {"understand": {"nearest": [], "gap": ""}}

        packed = {"note": "整句提醒", "note_slots": {"events": "① 那一格的提醒"}}
        from common import flow_runner
        from api import intent as intent_api
        with mock.patch.object(tasks_api.task_repo, "read_events", fake_events), \
                mock.patch.object(tasks_api.task_repo, "step_full", fake_step_full), \
                mock.patch.object(flow_runner, "suspended_steps", fake_suspended), \
                mock.patch.object(intent_api, "_note", lambda *_a, **_k: packed):
            out = await tasks_api._pending_view(row)
        self.assertEqual("整句提醒", out.get("note"), out)
        self.assertEqual({"events": "① 那一格的提醒"}, out.get("note_slots"), out)


class RiskNoteFromModelTest(unittest.TestCase):
    """接口二那句「可能看错」交给模型按这张图说，不合格才回退到写死那句。

    12-13 他这条：这类话是给设备主人**降预期**，不是承诺，写死的版本跨 46 条用例一字不差，
    客户读着就是套话，而且说的常常不是这一帧。闸门判据见 :func:`core.risk_note_gate`。
    """

    P = {"has_valuable_target": True, "detected_events": ["人员出现"], "scene": "商铺/门店",
         "targets": [{"label": "人员", "base": "人", "bbox": [0.1, 0.1, 0.2, 0.3],
                      "confidence": 0.2}],
         "summary": "夜里有人", "rationale": ""}
    CFG = {"focus_events": ["人员出现"], "mute_events": []}

    def _reason(self, note: str) -> str:
        p = dict(self.P, risk_note=note)
        return core.match(p, self.CFG, "2026-12-13T23:00:00+08:00")["business_reason"]

    def test_a_clean_note_replaces_the_fixed_sentence(self) -> None:
        reason = self._reason("夜里红外，「人员出现」看得见，戴没戴口罩容易看错")
        self.assertIn("戴没戴口罩容易看错", reason, reason)
        self.assertNotIn("疑似：", reason, "模型说了就不该再挂那句写死的")

    def test_a_promise_does_not_pass_the_gate(self) -> None:
        reason = self._reason("这张图很清楚，一定不会看错")
        self.assertNotIn("一定不会看错", reason)
        self.assertIn("疑似：", reason, "不合格回退到写死那句")

    def test_an_unreported_event_does_not_pass_the_gate(self) -> None:
        reason = self._reason("「车辆出现」离得远，号码认不全")
        self.assertNotIn("号码认不全", reason)
        self.assertIn("疑似：", reason)

    def test_a_note_promising_a_push_when_we_do_not_is_dropped(self) -> None:
        """结论是不推时，模型那句不能替我方下推送结论。"""
        cfg = {"focus_events": ["车辆出现"], "mute_events": []}
        p = dict(self.P, risk_note="「人员出现」清楚，建议推送")
        reason = core.match(p, cfg, "2026-12-13T23:00:00+08:00")["business_reason"]
        self.assertNotIn("建议推送", reason)

    def test_no_note_keeps_today_wording(self) -> None:
        reason = self._reason("")
        self.assertIn("疑似：", reason, "没给这一格时行为一字不变")


if __name__ == "__main__":
    unittest.main(verbosity=2)
