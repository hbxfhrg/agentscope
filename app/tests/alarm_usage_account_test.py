# -*- coding: utf-8 -*-
# pylint: disable=protected-access
"""AI 值守花钱口子的 token 账：配置对话、候选区域、失败那几条，以及任务行上那四列。

跑法::

    python app/tests/alarm_usage_account_test.py

盯的是五类账。前三类是 ①②（``perceive`` 那一路）交付后剩下的「步骤正文里有没有账」，
后两类是汇总口 —— 「这一家这个月烧了多少」要能一句 SQL 的 ``SUM`` 问出来，前提是用量落在
``flow_tasks`` 的列上：

1. **配置对话那一路**（``extract_intent`` / ``extract_time``）：账写进 ``understand`` /
   ``clarify_time`` 的步骤正文，跟识别流程的 ``perceive_image`` 同一口径 —— 桶由调用方
   （步骤）持有，抽取函数只管往里记，判定 dict 里不掺记账键。
2. **候选区域那一路**（``suggest_regions`` / ``/api/ai/regions``）：这一条没有任务行也没有
   步骤正文，响应体是它唯一的出口，所以 ``usage`` 直接在回参里；这是**对外载荷的一处有意
   偏离**（``model`` 同性质：记账与排障，不进契约），交付时要单独点名。
3. **失败也要有账**：三次都没出合规结果时走的是失败信封，``data`` 天生为空，钱却真花了。
   现在 ``Result.fail`` 允许带一份小记账（见 common/result.py），三条出口各有一个断言：
   并行失败步骤落进步骤行、串行失败落进 trace 的 ``failed_data``、同步接口落进失败信封。
4. **worker 收尾把这一次执行的总账写进行**：成功、业务失败、挂起等确认、停机退回 pending
   四条出口都记，只有「租约已易主」那一遍刻意不写（写了会踩别人的数据），这一处已知少记
   单独断言，不许哪天被顺手改松。
5. **四列是累加不是覆盖**：一条任务可能被跑好几遍，每一遍的钱都是真花出去的；顺带钉住
   「没账就不发 UPDATE」—— 空桶把已经记上的数字盖成 0，比漏记更难查。

顺带一条防漂移：失败步骤的行里现在躺着 ``{"usage": …}``，断点续跑时 :func:`engine._unwrap`
必须给 ``None`` 而不是这份正文 —— 把记账当感知结果喂给规则匹配，出来的是一条看着正常、
实则凭空判出来的报警。
"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from common import alarm_core as core  # noqa: E402
from common import error_codes as ec  # noqa: E402
from common import llm_client, settings, task_db, task_repo  # noqa: E402
from flows import engine  # noqa: E402
from tests.alarm_api_test import (  # noqa: E402
    _AlarmBase, _http_status, _intent_json, _perception_json)

_CONFIG_FLOW = "alarm_config"


SEM_MARK = "这一步只做一件事"
SEM_PROMPT, SEM_COMPLETION = 300, 30   # 段1 那一小笔账（正文比段2 小得多）


def derived_semantic(payload):
    """段1 的替身答案：从测线备好的那份抽取结果里派生 intent（不占脚本序号）。"""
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


class _BillingChat:
    """会记账的文本替身：照 :class:`tests.alarm_api_test._BillingVl` 那套，只是换文本接口。

    每回的数随次数变，所以「打了两遍」和「打了一遍记两遍」在用例里分得开。
    """

    def __init__(self, *replies, prompt: int = 900, completion: int = 120):
        self.replies = list(replies) or [_intent_json()]
        self.prompt, self.completion = prompt, completion
        self.calls: list = []
        self.taken = 0        # 已经"吃掉"的脚本条数（段1 不占，见 __call__）

    async def __call__(self, system, user, *, temperature=None, model=None,  # noqa: ARG002
                       enable_thinking=None, usage_out=None):
        self.calls.append((model, user))
        n = len(self.calls)
        if SEM_MARK in str(system):
            # 派生用的是"下一次抽取会给的那份"，不是按总次数取 —— 否则第二段拿到的是下一轮的答案
            # B-2：段1（语义归一）**照旧记账**（它真花一次调用），只是不占脚本序号 ——
            # 答案由夹具从下一份抽取结果派生。所以一轮 understand = 两笔账，
            # 下面每条断言的数都是按这个算的（藏账就等于把成本改动说成没发生）
            llm_client.add_usage(usage_out, {
                "model": model or "stub-chat",
                "usage": {"prompt_tokens": self.prompt // 3,
                          "completion_tokens": self.completion // 4,
                          "total_tokens": self.prompt // 3 + self.completion // 4}})
            return derived_semantic(self.replies[min(self.taken, len(self.replies) - 1)])
        k = self.taken + 1          # 抽取的第几遍（段1 不算在内）
        llm_client.add_usage(usage_out, {
            "model": model or "stub-chat",
            "usage": {"prompt_tokens": self.prompt * k,
                      "completion_tokens": self.completion * k,
                      "total_tokens": (self.prompt + self.completion) * k}})
        reply = self.replies[min(self.taken, len(self.replies) - 1)]
        self.taken += 1
        if isinstance(reply, Exception):
            raise reply
        return reply

    @property
    def n(self) -> int:
        return len(self.calls)

    def last_user(self) -> str:
        return self.calls[-1][1]


class _ChatBilling:
    """把会记账的文本替身装到用例上（需要 ``_AlarmBase`` 的 ``_patches`` 拆卸清单）。

    放在模块级而不是 :class:`_AlarmBase` 里：装的是「会记账的」那个替身，只有关心钱的
    那两组用例要它，识别接口那一路用的还是 ``script_vl_billing``。
    """

    def _billing_chat(self, *replies, **kw) -> _BillingChat:
        fake = _BillingChat(*replies, **kw)
        patch = mock.patch("common.alarm_core.chat_completion", new=fake)
        self._patches.append(patch)
        return patch.start()


def _regions_json(*names) -> str:
    return json.dumps({"regions": [{"name": nm, "bbox": [0.1, 0.2, 0.5, 0.6]}
                                   for nm in (names or ("店门口",))]}, ensure_ascii=False)


# ===========================================================================
# 配置对话那一路 —— understand / clarify_time 的步骤正文
# ===========================================================================
class ConfigFlowUsageTest(_AlarmBase, _ChatBilling):
    """``/api/ai/intent`` 背后那条流程里，两次文本调用各记各的账。"""

    async def _intent(self, message: str, session_id: str) -> dict:
        return self.data(await self.client.post("/api/ai/intent", json={
            "message": message, "session_id": session_id}))

    async def test_the_one_call_that_answered_is_billed(self) -> None:
        chat = self._billing_chat(_intent_json())
        data = await self._intent("晚上10点到早上8点，有人进店提醒我", "sess-bill-1")
        self.assertEqual(data["status"], "pending_confirm", data)
        self.assertEqual(chat.n, 2, "B-2：一轮 understand = 段1 + 段2")
        full = await task_repo.step_full(data["task_id"], "understand")
        u = full["data"]["usage"]
        # 段1 一小笔（正文只有段2 的三分之一）+ 段2 一遍：calls 从 1 变 2 是 B-2 的代价
        self.assertEqual((u["prompt"], u["completion"], u["calls"]),
                         (900 + SEM_PROMPT, 120 + SEM_COMPLETION, 2), u)

    async def test_time_already_said_bills_zero_calls(self) -> None:
        """第一句就说了时间：``clarify_time`` 没惊动模型，记 0 次而不是不给这格。

        「确实没花钱」和「这一路没记账」在报表上必须是两个值，混成一个就读不出省了多少。
        """
        self._billing_chat(_intent_json())
        data = await self._intent("晚上10点到早上8点，有人进店提醒我", "sess-bill-2")
        full = await task_repo.step_full(data["task_id"], "clarify_time")
        self.assertEqual(full["data"]["usage"], {"calls": 0})

    async def test_the_option_click_bills_no_call(self) -> None:
        """点那颗现成的「全天」就是确定答案：这一步一次模型都不打。

        以前「全天（每天24小时）」「晚上10点到早上8点」这两句也要走一遍时间抽取，
        花的是能省的一笔 —— 答案的字符串本来就是我们从回包里发出去的。
        """
        chat = self._billing_chat(_intent_json(time_range=None), _time_json_ok())
        first = await self._intent("有人进店提醒我", "sess-bill-opt")
        self.assertEqual(first["status"], "clarify", first)
        # 12-09 文案那一族只留「全天」那颗（写死的夜间选项撤了），点选不花钱这条改钉这一颗
        second = await self._intent(core.TIME_ASK_ALL_DAY, "sess-bill-opt")
        self.assertIn(second["status"], {"pending_confirm", "saved"}, second)
        self.assertEqual(chat.n, 2, "第二轮吃的是选项原文，不该再打模型（第一轮两段 = 2）")
        u = (await task_repo.step_full(second["task_id"],
                                       "clarify_time"))["data"]["usage"]
        self.assertEqual(u, {"calls": 0}, u)
        wins = second["config"]["time_ranges"]
        # 点「全天」落的是**空表**（= 没限定），不是一个 00:00~23:59 的伪窗：伪窗会让下一轮
        # 以为客户说过钟点，把时段那一问顶掉。这一格与「不花钱」那条同批钉住。
        self.assertEqual(wins, [], f"点全天该存「没限定」，不该留一个填满的伪窗：{wins}")

    async def test_the_clarify_answer_is_billed_separately(self) -> None:
        """追问那一句另打模型，另开一格账 —— 不与 understand 合账。

        两步各持各的桶：合在一起就读不出「问清楚了花几遍」。自由文本的回答现在打两遍
        （时间那一遍 + 「这句除了时间还说了什么」那一遍），11-26 那一刀换来的：
        挂着时间那一问说「有车辆也提醒」，以前只留时间、客户加的项静默消失。
        """
        chat = self._billing_chat(_intent_json(time_range=None), _time_json_ok())
        first = await self._intent("有人进店提醒我", "sess-bill-3")
        self.assertEqual(first["status"], "clarify", first)
        self.assertEqual(chat.n, 2, "B-2：一轮 understand = 段1 + 段2")
        second = await self._intent("晚上11点到早上7点", "sess-bill-3")
        self.assertIn(second["status"], {"pending_confirm", "saved"}, second)
        self.assertEqual(chat.n, 4, "B-2：两轮各两段 = 4（第二轮自由文本还要多打一遍补抽）")
        # 这两次吃的都是用户的回答原文，不是第一句需求
        self.assertIn("晚上11点到早上7点", chat.last_user())
        u = (await task_repo.step_full(second["task_id"],
                                       "clarify_time"))["data"]["usage"]
        self.assertEqual((u["prompt"], u["completion"], u["calls"]),
                         (4500, 600, 2),
                         "时间那一遍 + 「这句还说了什么」那一遍，都记在这一步")

    async def test_unsupported_still_bills_the_answer_it_gave(self) -> None:
        """「这句不支持」是模型答完才判的，那一次调用的钱照样花：账走 trace 的 ``failed_data``。

        串行步骤失败不落步骤行，trace 是这一步唯一的出口。语料里三成输入走的就是这条出口，
        不带上账就成了「越多人问不支持，越说不清烧了多少」。
        """
        chat = self._billing_chat(_intent_json(understood=True, supported=False,
                                              unsupported_reason="现在只支持商铺/门店"))
        data = await self._intent("帮我识别SmokeDetector", "sess-bill-4")
        self.assertEqual(data["status"], "unsupported", data)
        self.assertEqual(chat.n, 2, "B-2：段1 + 段2")
        row = await task_repo.latest_by_session("sess-bill-4", _CONFIG_FLOW)
        item = [t for t in (row.trace or []) if t.get("step") == "understand"][0]
        self.assertEqual(item["status"], "failed")
        self.assertEqual(item["failed_data"]["usage"]["calls"], 2, "B-2：段1 + 段2")
        self.assertEqual(item["failed_data"]["usage"]["prompt"], 900 + SEM_PROMPT)

    async def test_three_bad_answers_bill_all_three(self) -> None:
        """Schema 回灌三遍都没答对：码归「无法解析」，账记三遍，而不是记最后一遍。"""
        chat = self._billing_chat("非 JSON")
        body = self.body_of(await self.client.post(
            "/api/ai/intent", json={"message": "有人进店提醒我",
                                    "session_id": "sess-bill-5"}))
        self.assertEqual(body["data"]["status"], "unsupported", body)
        self.assertEqual(body["code"], ec.AI_PARSE_FAILED, body)
        self.assertEqual(chat.n, 4, "B-2：段1 一遍 + 段2 三遍")
        row = await task_repo.latest_by_session("sess-bill-5", _CONFIG_FLOW)
        item = [t for t in (row.trace or []) if t.get("step") == "understand"][0]
        self.assertEqual(item["failed_data"]["usage"]["calls"], 4)
        # 段2 三遍 900+1800+2700，段1 一小笔
        self.assertEqual(item["failed_data"]["usage"]["prompt"], 900 * 6 + SEM_PROMPT)


def _time_json_ok(start="22:00", end="08:00") -> str:
    return json.dumps({"start": start, "end": end})


# ===========================================================================
# 候选区域那一路 —— /api/ai/regions 的响应体是它唯一的出口
# ===========================================================================
class RegionsUsageTest(_AlarmBase):
    """一次同步的看图回答：没有任务行、没有步骤正文，账只能写在回参里。

    所以这一份同时把「对外载荷多了一格」这件事钉在测试里：``usage`` 与 ``model`` 同性质，
    是记账与排障，不是给宏视的业务结论。要收口成契约字段还是 ``include_in_schema=False``，
    改的应该是这里和 ``app/api/regions.py`` 的口径说明，不是让它悄悄多在外面。
    """

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        from api import regions as regions_api

        self.api = regions_api
        # 模拟页选的本地图只存在 uploads/ 里；这一路只管「取回图之后」的账，
        # 取件那一段已有 LocalImageRecognizeTest 与上传页测过，这里替掉免得再叠一层磁盘夹具。
        patch = mock.patch.object(
            regions_api.uploads, "image_data_url",
            new=mock.AsyncMock(return_value="data:image/png;base64,AAAA"))
        self._patches.append(patch)
        patch.start()

    async def _regions(self, file_id: str = "f" * 32) -> dict:
        return self.body_of(await self.client.post("/api/ai/regions",
                                                    json={"file_id": file_id}))

    async def test_a_region_pass_bills_its_one_call(self) -> None:
        vl = self.script_vl_billing(_regions_json())
        body = await self._regions()
        self.assertTrue(body["ok"], body)
        self.assertEqual([r["name"] for r in body["data"]["regions"]], ["店门口"])
        self.assertEqual(vl.n, 1)
        u = body["data"]["usage"]
        self.assertEqual((u["prompt"], u["completion"], u["calls"]), (1000, 200, 1), u)

    async def test_the_region_call_says_whether_to_think(self) -> None:
        """候选区域那一次也得把「开不开思考」说清楚：不传这个键 = 按模型默认**开**。

        识别流程那一次早就显式关了，这一口漏了接线，量出来是同一张 640×720 样张
        21~61 秒（每张多想 1030~4003 个 token）对显式关的 4.2~6.2 秒。断言吃同一个键：
        页面上把那一格翻开，这一路跟着翻，别再留「界面有格子、这条路上没人读」。
        """
        vl = self.script_vl_billing(_regions_json())
        await self._regions()
        self.assertEqual(vl.thinkings, [False])

        await settings.set_many({"ALARM_VL_THINKING": "true"})
        try:
            vl2 = self.script_vl_billing(_regions_json())
            await self._regions()
            self.assertEqual(vl2.thinkings, [True])
        finally:
            await settings.set_many({"ALARM_VL_THINKING": ""})

    async def test_internal_placeholder_never_reaches_the_region_list(self) -> None:
        """区域名和识别那路的建议句同源（都是模型写的短语），所以同一道出口清洗也盖这里。

        这一口没有任务行、没有步骤正文，响应体是它唯一的出口 —— 不在这里关掉，
        11-25 那种 ``[[住址#1]]`` 就会从「候选区域」这一路再漏一次。
        """
        self.script_vl_billing(_regions_json("[[住址#1]]门口", "仓库区"))
        body = await self._regions()
        blob = json.dumps(body, ensure_ascii=False)
        self.assertNotIn("]]", blob)
        self.assertEqual([r["name"] for r in body["data"]["regions"]], ["该区域门口", "仓库区"])

    async def test_schema_retries_all_land_on_this_one_pass(self) -> None:
        vl = self.script_vl_billing("非 JSON", _regions_json())
        body = await self._regions()
        self.assertEqual(vl.n, 2)
        u = body["data"]["usage"]
        self.assertEqual((u["prompt"], u["completion"], u["calls"]), (3000, 600, 2), u)

    async def test_backup_tier_bills_both_calls(self) -> None:
        await settings.set_many({"ALARM_VL_FALLBACK_MODEL": "qwen-backup-vl"})
        vl = self.script_vl_billing(_http_status(429, "Requests are throttled"),
                                    _regions_json())
        body = await self._regions()
        self.assertTrue(body["ok"], body)
        self.assertEqual(vl.n, 2)
        # 这一路的调用点不传主档（走设置中心那一档），所以替身收到的是 None
        self.assertEqual(vl.calls, [None, "qwen-backup-vl"])
        self.assertEqual(body["data"]["usage"]["calls"], 2)

    async def test_three_bad_answers_bill_all_three_on_the_failure(self) -> None:
        """三次都没出合规区域：走失败信封，但 ``data`` 带着这三遍的钱。"""
        vl = self.script_vl_billing("非 JSON")
        body = await self._regions()
        self.assertFalse(body["ok"])
        self.assertEqual(body["code"], ec.AI_PARSE_FAILED, body)
        self.assertEqual(vl.n, 3)
        self.assertEqual((body["data"]["usage"]["prompt"],
                          body["data"]["usage"]["calls"]), (1000 * 6, 3))

    async def test_no_account_when_the_image_never_reached_the_model(self) -> None:
        """图没取到就没打模型：失败信封里不该出现 ``usage``，出现 0 也是说谎。"""
        vl = self.script_vl_billing(_regions_json())
        with mock.patch.object(self.api.uploads, "image_data_url",
                               new=mock.AsyncMock(return_value=None)):
            body = await self._regions()
        self.assertFalse(body["ok"])
        self.assertEqual(vl.n, 0)
        self.assertNotIn("usage", body["data"] or {})


# ===========================================================================
# 失败那几条报警 —— 账落进步骤行，且不许被当成正文往下喂
# ===========================================================================
class FailedAlarmAccountTest(_AlarmBase):
    """识别流程的感知步骤失败后，钱在步骤行里；续跑时这格不能作为感知结果。"""

    async def _submit(self, payload: dict, *, max_attempts: int = 1) -> dict:
        return self.data(await self.client.post("/api/ai/tasks", json={
            "type": "alarm_recognize", "wait_secs": 20, "max_attempts": max_attempts,
            "input": {"text": json.dumps(payload, ensure_ascii=False)}}))

    async def test_a_failed_alarm_still_bills_its_three_tries(self) -> None:
        vl = self.script_vl_billing(_perception_json(summary=""))
        task = await self._submit({"image_url": "http://img/bad.jpg",
                                   "event_id": "ev-bill-fail",
                                   "config": {"focus_events": ["人员进入"]}})
        self.assertEqual(task["status"], task_db.FAILED, task)
        self.assertEqual(vl.n, 3)
        full = await task_repo.step_full(task["task_id"], "perceive_image")
        self.assertFalse(full["ok"], "存的是失败信封，不是半成品结果")
        self.assertEqual((full["data"]["usage"]["prompt"],
                          full["data"]["usage"]["calls"]), (1000 * 6, 3))
        # 看板读的那一格（步骤全文）跟着到位：并行失败子步的行里就有这份账，
        # trace 不再抄第二份（串行失败不落步骤行，那才用 failed_data）
        step = self.data(await self.client.get(
            f"/api/ai/tasks/{task['task_id']}/steps/perceive_image"))
        self.assertEqual(step["data"]["usage"]["calls"], 3, step)

    async def test_the_queue_does_not_rebill_a_business_failure(self) -> None:
        """三遍没答上是业务结论：任务层不许按退避表再投两轮，否则一条报警烧九遍。

        回灌那三遍管的是「答得不对」，重投只会把同一个答不对再撞一遍。``max_attempts``
        给到默认 3 来量这件事：真重投的话模型会被打 9 次，这里必须是 3 次、attempt 1。
        """
        vl = self.script_vl_billing(_perception_json(summary=""))
        task = await self._submit({"image_url": "http://img/bad-retry.jpg",
                                   "event_id": "ev-no-retry",
                                   "config": {"focus_events": ["人员进入"]}},
                                  max_attempts=3)
        self.assertEqual(task["status"], task_db.FAILED, task)
        self.assertEqual(vl.n, 3, "重投两轮就是 9 次调用，钱白烧两倍")
        row = await task_repo.get(task["task_id"])
        self.assertEqual(row.attempt, 1)

    async def test_the_outward_failure_bills_the_tries_it_spent(self) -> None:
        """/api/ai/recognize 的失败信封带一格 ``data.usage``：三遍真打了模型，钱在花。

        11-18 改的口径 —— 原来这一条断言的是 ``data`` 恒为 null（账不外发），宏视要按条
        对账之后，失败那几条恰恰是对不上账的那几条：只回一句「解析不出来」，他们分不清
        这一条是白烧了三遍还是压根没打到模型。带出去的只有这本账，业务字段一个不给，
        所以「失败时不许把半成品正文塞进契约」那半句仍然成立。
        """
        vl = self.script_vl_billing("非 JSON", "还是非 JSON", "仍然非 JSON")
        body = self.body_of(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/bad2.jpg", "event_id": "ev-bill-fail2",
            "config": {"focus_events": ["人员进入"]}}))
        self.assertFalse(body["ok"])
        self.assertEqual(body["code"], ec.AI_PARSE_FAILED)
        self.assertEqual(vl.n, 3)
        # 第 N 遍记 N 倍（见 _BillingVl）：三遍并进同一本账 = 6000 / 1200 / 3 次
        self.assertEqual(body["data"], {"usage": {
            "tokens_prompt": 6000, "tokens_completion": 1200,
            "tokens_cached": 0, "llm_calls": 3}}, body["data"])

    async def test_a_picture_that_never_arrived_bills_nothing(self) -> None:
        """取图就失败的那一条：账上是干净的 0 次，而不是没有这本账。

        和上一条配成一对 —— 「白烧三遍」和「一个 token 没花」在回执里必须分得开，
        这正是把账发出去的意义。替身自己写：``_BillingVl`` 是先记账再抛，而真的
        ``vl_completion`` 在 ``raise_for_status()`` 之后才记，打不通的那些遍一个 token 也没有。
        """
        attempts: list[int] = []

        async def dead(system, user, image_url, **kw):        # noqa: ARG001
            attempts.append(1)
            raise _http_status(400, "Failed to download the image from url")

        self._patches.append(mock.patch("common.alarm_core.vl_completion", new=dead))
        self._patches[-1].start()
        body = self.body_of(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/no-picture.jpg", "event_id": "ev-bill-none",
            "config": {"focus_events": ["人员进入"]}}))
        self.assertFalse(body["ok"])
        self.assertEqual(body["code"], ec.IMAGE_UNAVAILABLE)
        self.assertEqual(len(attempts), 1)
        self.assertEqual(body["data"]["usage"]["llm_calls"], 0, body["data"])

    async def test_failed_row_is_not_handed_to_the_next_stage(self) -> None:
        """:func:`engine._unwrap` 见 ``ok=False`` 给 ``None``：拿不到结果要响亮地坏。

        断点续跑读的是步骤行。今天并行失败子步的行里真躺着一份 ``{"usage": …}``，
        把它当感知结果交给规则匹配，出来的是一条看着正常、实则凭空判出来的报警。
        """
        row = {"ok": False, "valuetype": "json", "data": {"usage": {"calls": 3}},
               "error": "连续 3 次没有得到合规的感知结果"}
        self.assertIsNone(engine._unwrap(row))
        ok = {"ok": True, "valuetype": "json", "error": None,
              "data": {"scene": "商铺/门店", "usage": {"calls": 1}}}
        self.assertEqual(engine._unwrap(ok)["scene"], "商铺/门店")


# ===========================================================================
# 任务行那四列 —— 「这一家这个月烧了多少」能一句 SQL 问出来的前提
# ===========================================================================
class TaskUsageColumnTest(_AlarmBase, _ChatBilling):
    """worker 收尾时把这一次执行的总账写进 ``flow_tasks.usage_*``。

    上面几组盯的是「步骤正文里有没有账」，这一组盯「任务行上有没有」。前者只能一条条翻，
    后者才是汇总口：门户和后台租户列表那一格是这四列按家 SUM 出来的。

    记账口在 :func:`common.llm_client.add_usage`（全工程唯一一处），所以这里不装新的桩，
    只把真的 ``_BillingVl`` / ``_BillingChat`` 打出去，看数字最后有没有落到行上 —— 测的是
    「worker 绑的那本桶」和「收尾那条 UPDATE」之间的接线，桶键名一改就会红。
    """

    async def _row(self, task_id: str):
        row = await task_repo.get(task_id)
        self.assertIsNotNone(row, task_id)
        return row

    async def _recognize(self, event_id: str,
                         payload: dict | None = None) -> dict:
        body = payload if payload is not None else {
            "image_url": f"http://img/{event_id}.jpg", "event_id": event_id,
            "config": {"focus_events": ["人员进入"]}}
        return self.data(await self.client.post("/api/ai/tasks", json={
            "type": "alarm_recognize", "wait_secs": 20, "max_attempts": 1,
            "input": {"text": json.dumps(body, ensure_ascii=False)}}))

    async def test_a_finished_task_row_carries_the_bill(self) -> None:
        vl = self.script_vl_billing(_perception_json())
        task = await self._recognize("ev-row-ok")
        self.assertEqual(task["status"], task_db.SUCCEEDED, task.get("error"))
        self.assertEqual(vl.n, 1)
        row = await self._row(task["task_id"])
        self.assertEqual((row.usage_calls, row.usage_prompt_tokens,
                          row.usage_completion_tokens), (1, 1000, 200), row.usage_calls)

    async def test_the_failed_alarm_bills_the_row_too(self) -> None:
        """失败那一条的钱也在行上：三遍回灌是真打了三次模型，只是没打出合规结果。

        这一格缺了的话，「失败率高的那家反而最省」会一直留在报表里读不出来。
        """
        vl = self.script_vl_billing(_perception_json(summary=""))
        task = await self._recognize("ev-row-fail")
        self.assertEqual(task["status"], task_db.FAILED, task)
        self.assertEqual(vl.n, 3)
        row = await self._row(task["task_id"])
        self.assertEqual((row.usage_calls, row.usage_prompt_tokens), (3, 1000 * 6),
                         "回灌的三遍并成一格，不是只留最后一遍")

    async def test_awaiting_releases_the_lease_but_keeps_the_bill(self) -> None:
        """挂起等人工确认：租约放了，这一遍花掉的不能跟着放掉。

        配置一条规则实际是「问清楚 → 人点头」两遍执行，中间隔着不知道多久。第一遍的钱
        落在 awaiting 那一行上，第二遍再往上加 —— 只写终态的话这一条永远显示 0。
        """
        chat = self._billing_chat(_intent_json(time_range=None))
        data = self.data(await self.client.post("/api/ai/intent", json={
            "message": "有人进店提醒我", "session_id": "sess-row-await"}))
        self.assertEqual(data["status"], "clarify", data)
        self.assertEqual(chat.n, 2, "B-2：段1 + 段2")
        row = await self._row(data["task_id"])
        self.assertEqual((row.status, row.usage_calls, row.usage_prompt_tokens),
                         (task_db.AWAITING, 2, 900 + SEM_PROMPT), (row.status, row.usage_calls))

    async def test_a_task_that_never_reached_the_model_reads_zero(self) -> None:
        """一次模型都没打的那条：四格读回来是 0，不是 None。

        这不是抠细节：``SUM`` 撞上一个 NULL 会整段算成空，一行坏数据能把一家租户这个月的账
        抹掉，报表上看起来只是「这家没用量」。默认值 0 要在真的 INSERT + 收尾链路上断言一遍，
        只看建表语句不算数。
        """
        vl = self.script_vl_billing(_perception_json())
        task = await self._recognize("ev-row-nocall",
                                     {"event_id": "ev-row-nocall", "config": {}})
        self.assertEqual(task["status"], task_db.FAILED, task)
        self.assertEqual(vl.n, 0, "缺抓图地址该在收件那一步判掉，不许惊动模型")
        row = await self._row(task["task_id"])
        self.assertEqual((row.usage_calls, row.usage_prompt_tokens,
                          row.usage_completion_tokens, row.usage_cached_tokens),
                         (0, 0, 0, 0), row.flow_type)


class UsageColumnAccumulateTest(unittest.IsolatedAsyncioTestCase):
    """这四列是「列 = 列 + 增量」，不是覆盖 —— 一遍一遍真花掉的钱不能互相抹。

    这一组不开 worker（自己抢租约、自己收尾），为的是把「同一条任务被跑两遍」摆成
    确定的一等公民：真实环境里退避重投、停机退回 pending、租约易主都能造成第二遍。
    """

    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="usage_cols_")
        await task_db.init_db("sqlite+aiosqlite:///" +
                              os.path.join(self.tmp, "u.db").replace("\\", "/"))

    async def asyncTearDown(self) -> None:
        await task_db.dispose_db()

    async def _claim(self, task_id: str):
        row = await task_repo.claim_next("node-acc", 60)
        self.assertIsNotNone(row, "抢不到自己刚提交的任务")
        self.assertEqual(row.task_id, task_id)
        return row

    async def test_two_executions_add_instead_of_replacing(self) -> None:
        row, _ = await task_repo.submit("tag_extract", input={})
        await self._claim(row.task_id)
        # 第一遍被优雅停机退回 pending：这一遍的 1000 个 token 已经真花出去了
        await task_repo.release_to_pending(row.task_id, "node-acc",
                                           usage={"prompt": 1000, "completion": 200,
                                                  "calls": 1})
        await self._claim(row.task_id)
        await task_repo.finish_succeeded(row.task_id, "node-acc", {"steps": {}},
                                         usage={"prompt": 500, "completion": 50,
                                                "calls": 1})
        done = await task_repo.get(row.task_id)
        self.assertEqual((done.usage_calls, done.usage_prompt_tokens,
                          done.usage_completion_tokens), (2, 1500, 250),
                         "覆盖写法会把第一遍的 1000 抹掉，那笔钱从报表里消失")

    async def test_zero_and_missing_buckets_write_nothing(self) -> None:
        """没账就别发 UPDATE：空桶、全 0 桶、干脆不传，三种都不许把已有数字盖掉。"""
        row, _ = await task_repo.submit("tag_extract", input={})
        await self._claim(row.task_id)
        await task_repo.finish_succeeded(row.task_id, "node-acc", {"steps": {}},
                                         usage={"prompt": 700, "calls": 1})
        first = await task_repo.get(row.task_id)
        self.assertEqual((first.usage_calls, first.usage_prompt_tokens), (1, 700))

        # 手动摆回 running，再走一遍「这一遍没打模型」的收尾
        async with task_db.session() as s:
            r = await s.get(task_db.FlowTaskRow, row.task_id)
            r.status = task_db.RUNNING
            r.processing_node = "node-acc"
            await s.commit()
        for bucket in (None, {}, {"prompt": 0, "completion": 0, "calls": 0}):
            await task_repo.finish_succeeded(row.task_id, "node-acc", {"steps": {}},
                                             usage=bucket)
            again = await task_repo.get(row.task_id)
            self.assertEqual((again.usage_calls, again.usage_prompt_tokens), (1, 700),
                             f"{bucket} 不该改动已经记上的账")
            async with task_db.session() as s:
                r = await s.get(task_db.FlowTaskRow, row.task_id)
                r.status = task_db.RUNNING
                r.processing_node = "node-acc"
                await s.commit()

    async def test_lease_lost_pass_is_the_only_silent_one(self) -> None:
        """收尾前的 CAS 挡住僵尸 worker：租约易主那一遍不写行，钱也就进不了账。

        这是行上一处已知的少记（``_usage_updates`` 的说明里有）。断言它而不是假装没有：
        哪天有人为了让那一遍也记账、把 CAS 松掉，踩的就是别人的数据。
        """
        row, _ = await task_repo.submit("tag_extract", input={})
        await self._claim(row.task_id)
        with self.assertRaises(task_repo.LeaseLost):
            await task_repo.finish_succeeded(
                row.task_id, "node-别的机器", {"steps": {}},
                usage={"prompt": 9999, "calls": 1})
        untouched = await task_repo.get(row.task_id)
        self.assertEqual(untouched.usage_calls, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)