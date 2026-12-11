# -*- coding: utf-8 -*-
"""五格逐条确认（`ALARM_SLOT_FLOW`）：一问一屏是否真的换格、进度对不对。

为什么走进程内 ASGI 而不是打本机 :8000（12-11 夜）：
本机那台服务被别的进程共用、会自己重启，开关写库还要过 5 秒缓存，
同一条句子三次跑出三种结果 —— 那种证据会把人带偏（我今晚就被它带偏过两次：
一次误判"游标不通"，一次误判"设置缓存是根因"）。这里跑真实步骤 + 真实 resume 语义，
不打网络不打模型，结论可重复。

判据钉三件事：
1. 开着开关时，第一问是游标点的那一格，且**每答一屏换一格**（不是把五格一次铺满）；
2. 每屏都带 `slot` / `slot_total`，`slot_total` 按 B 口径数（这句提过 / 我方填了非默认值）；
3. 格子问完才进确认屏；关着开关时第一问仍是时段那一问（今天的形状，逐字节不变）。
"""
import os  # noqa: F401  （基类要改环境变量，这里保持导入顺序一致）
import sys
import unittest
from unittest.async_case import IsolatedAsyncioTestCase

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)
_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from alarm_api_test import API_KEY, _AlarmBase, _intent_json  # noqa: E402
from common import alarm_core as core  # noqa: E402


class _SlotBase(_AlarmBase):
    """把开关按用例需要打开/关掉，其余与接口测线同一套壳。"""

    def _flow_on(self, on: bool) -> None:
        # 服务侧读设置要过缓存，直接钉这个判据比写库再等 TTL 干净：
        # 测线要验的是"开着以后流程怎么走"，不是设置层的缓存
        self.addCleanup(setattr, core, "slot_flow_on", core.slot_flow_on)
        core.slot_flow_on = lambda tenant_id=None: on


class UnconfirmedSlotsTest(_SlotBase):
    """对外回的是「哪几类还没跟客户确认过」，不是「草稿里缺不缺值」。

    12-11 他把口径钉死：「我要是每项有没和客户确认过…你直接把所有默认都打上了，
    那每次差不多就是最终屏，那有啥意义？」—— 所以解析一次全填上，四类也仍是未确认，
    必须逐类让客户点过才收口。
    """

    async def test_a_fresh_parse_leaves_all_four_unconfirmed(self) -> None:
        """对象、时间、区域、勿扰都要过客户 —— 哪怕值都已经解析出来了。"""
        self._flow_on(True)
        self.script_chat(_intent_json(focus_events=["人员出现"], mute_events=["宠物出现"],
                                      time_range={"start": "22:00", "end": "08:00"}))
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "晚上10点后门口有人出现，宠物不要提醒", "session_id": "unc-1"}))
        self.assertEqual(["object", "when", "area", "mute"], d.get("unconfirmed"),
                         f"刚解析完就该四类都没确认：{d.get('unconfirmed')}")

    async def test_apply_confirms_every_shown_kind(self) -> None:
        """页面在四项点齐前不给按；点了 apply = 客户都确认过 → `unconfirmed` 变空。"""
        self._flow_on(True)
        sid = "unc-2"
        self.script_chat(_intent_json(focus_events=["人员出现"], mute_events=[],
                                      time_range=None))
        self.data(await self.client.post("/api/ai/intent", json={
            "message": "门口有人出现提醒我", "session_id": sid}))
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "就按这些设", "action": "apply", "session_id": sid,
            "current": {"focus_events": ["人员出现"], "mute_events": [], "time_ranges": [],
                        "days": [], "regions": []}}))
        self.assertEqual([], d.get("unconfirmed"), d)
        self.assertEqual(d.get("status"), "pending_confirm", d)

    async def test_switch_off_hides_the_field(self) -> None:
        """开关关着 = 线上现在那一档：这个字段整格不给，页面才退回"四类一次画完"。
        12-11 浏览器走查照出来的：只要字段在，页面就跟着走一屏一组，与开关无关。"""
        self._flow_on(False)
        self.script_chat(_intent_json(focus_events=["人员出现"]))
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "门口有人出现提醒我", "session_id": "unc-3"}))
        self.assertIsNone(d.get("unconfirmed"), d.get("unconfirmed"))

    def test_unconfirmed_is_derived_from_one_place(self) -> None:
        """纯函数：同一份草稿任何时候算出来一样，没有藏在别处的计数器。"""
        d = core.merge_draft(core.draft_default(), {"focus_events": ["人员出现"]})
        self.assertEqual(["object", "when", "area", "mute"], core.unconfirmed_slots(d))
        self.assertEqual(core.unconfirmed_slots(d), core.unconfirmed_slots(d))

class SlotRiskNoteTest(_SlotBase):
    """「可能有误判」那句要跟着中间每一屏走；最终那一屏只给结果。

    12-11 他这两句定的：「中间过程提醒就完事了，最后一屏显示他干啥、最后一屏就显示结果」。
    先前 `confirm_slot` 那个出口自己拼回包、没接 :func:`_note`，于是只有第 1 屏有这句 ——
    客户在②③④屏看到的全是「可以设」，到落库前一句风险都没再听过。
    """

    async def _first(self, sid: str) -> dict:
        self.script_chat(_intent_json(focus_events=["烟雾出现"]))
        return self.data(await self.client.post("/api/ai/intent", json={
            "message": "仓库里有烟出现提醒我", "session_id": sid}))

    async def test_risk_note_survives_each_slot_screen(self) -> None:
        """逐格确认那几屏（后端零模型调用）仍带那句提醒，且归在事件那一格。"""
        self._flow_on(True)
        sid = "risk-1"
        d = await self._first(sid)
        self.assertIn("初起小火可能漏看", d.get("note") or "", d)
        seen = []
        for _ in range(3):
            left = d.get("unconfirmed") or []
            if len(left) < 2:
                break
            d = self.data(await self.client.post("/api/ai/intent", json={
                "message": "就这个", "session_id": sid, "action": "confirm_slot",
                "slot": left[0]}))
            seen.append(d.get("note") or "")
        self.assertTrue(seen, f"一格都没确认成：{seen}")
        for one in seen:
            self.assertIn("初起小火可能漏看", one, one)

    async def test_final_screen_shows_only_the_result(self) -> None:
        """四类点齐那一屏：提醒整格不给，屏上只剩复述与那颗保存。"""
        self._flow_on(True)
        sid = "risk-2"
        d = await self._first(sid)
        for _ in range(6):
            left = d.get("unconfirmed") or []
            if not left:
                break
            d = self.data(await self.client.post("/api/ai/intent", json={
                "message": "就这个", "session_id": sid, "action": "confirm_slot",
                "slot": left[0]}))
        self.assertEqual(d.get("status"), "pending_confirm", d)
        self.assertIsNone(d.get("note"), "最终那一屏不该再挂提醒")
        self.assertIn("烟雾出现", d.get("confirm_text") or "", d)


class SlotFilledPromptTest(_SlotBase):
    """这一格里已经有值 → 那一屏说的是「按这条设」，不是「还没听出您想盯的是哪一类」。

    12-11 他这两句：「烟雾出现你不是可以正常出现吗，为啥还有这一句？」
    「（人员进入、人员离开）和这句有半毛钱关系吗？」
    """

    async def test_filled_object_asks_to_confirm_not_to_restate(self) -> None:
        self._flow_on(True)
        self.script_chat(_intent_json(focus_events=["烟雾出现"]))
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "仓库里有烟出现提醒我", "session_id": "prompt-1"}))
        q = str(d.get("reply") or "")
        self.assertIn("烟雾出现", q, d)
        self.assertNotIn("还没听出", q, "值都抽出来了还问「没听出」= 屏上自己跟自己矛盾")
        opts = ((d.get("clarify") or {}).get("options") or [])
        self.assertNotIn("人员进入", opts, f"这句没提人员，通用清单不该塞进候选：{opts}")
        self.assertNotIn(core.KEEP_AS_SPOKEN, opts,
                         f"「不改」由那颗「就这个」说，候选里不该再有一颗同义的：{opts}")

    async def test_confirm_slot_takes_the_picked_block(self) -> None:
        """确认 area 时带上的那块绑定必须进草稿，并念进末屏那句复述。

        这一条钉的是 `req.current` 那个 `isinstance(…, dict)` —— 它对 pydantic 对象永假，
        客户勾的块全被丢掉，而回包形状照样好看，不真带值进测线就发现不了。
        """
        self._flow_on(True)
        self.script_chat(_intent_json(focus_events=["烟雾出现"]))
        sid = "prompt-2"
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "仓库里有烟出现提醒我", "session_id": sid}))
        block = {"name": "店门口桌椅区", "bbox": [0.05, 0.55, 0.45, 0.95]}
        for kind in ("object", "when"):
            d = self.data(await self.client.post("/api/ai/intent", json={
                "message": "就这个", "session_id": sid, "action": "confirm_slot",
                "slot": kind, "current": d.get("config")}))
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "就这一块", "session_id": sid, "action": "confirm_slot",
            "slot": "area",
            "current": {"focus_events": [{"label": "烟雾出现", "regions": ["店门口桌椅区"]}],
                        "regions": [block], "region": None}}))
        cfg = d.get("config") or {}
        self.assertEqual([block["name"]], [r.get("name") for r in (cfg.get("regions") or [])],
                         f"客户勾的那块没进回包：{cfg}")
        for _ in range(3):
            left = d.get("unconfirmed") or []
            if not left:
                break
            d = self.data(await self.client.post("/api/ai/intent", json={
                "message": "就这个", "session_id": sid, "action": "confirm_slot",
                "slot": left[0], "current": d.get("config")}))
        self.assertEqual(d.get("status"), "pending_confirm", d)
        self.assertIn("店门口桌椅区", str(d.get("confirm_text") or ""), d)

    async def test_a_new_sentence_voids_the_confirmations(self) -> None:
        """重说一句新需求 = 四类重新过一遍：确认标记不许跨句留着。"""
        self._flow_on(True)
        self.script_chat(_intent_json(focus_events=["烟雾出现"]))
        sid = "prompt-3"
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "仓库里有烟出现提醒我", "session_id": sid}))
        for _ in range(5):
            left = d.get("unconfirmed") or []
            if not left:
                break
            d = self.data(await self.client.post("/api/ai/intent", json={
                "message": "就这个", "session_id": sid, "action": "confirm_slot",
                "slot": left[0], "current": d.get("config")}))
        self.assertEqual([], d.get("unconfirmed"), d)
        self.script_chat(_intent_json(focus_events=["车辆出现"]))
        again = self.data(await self.client.post("/api/ai/intent", json={
            "message": "门口有车出现提醒我", "session_id": sid}))
        self.assertEqual(["object", "when", "area", "mute"], again.get("unconfirmed"),
                         f"新的一句把上一轮的确认全带过来了：{again.get('unconfirmed')}")


class ConfirmScreenOptionsTest(_SlotBase):
    """待确认那一屏只剩「改哪儿」三条（12-11 他这两句：「这个明火出现，是个什么鬼？」
    「选A，末屏只留改哪儿那几条」）。"""

    async def test_final_screen_offers_only_edit_asks(self) -> None:
        """⚠️ 那族的出路写法（「明火出现」）不许出现在末屏那一排 —— 它的说明在过程屏那句里。
        开关关着那一档没有过程屏，这一档的确认屏照旧给出路（判据见 intent 那两处 `slot_mode`）。
        """
        self._flow_on(True)
        self.script_chat(_intent_json(focus_events=["烟雾出现"], time_range=None))
        sid = "final-opts"
        self.data(await self.client.post("/api/ai/intent", json={
            "message": "仓库里有烟出现提醒我", "session_id": sid}))
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "就按这些设", "action": "apply", "session_id": sid,
            "current": {"focus_events": ["烟雾出现"], "mute_events": [], "time_ranges": [],
                        "days": [], "regions": []}}))
        self.assertEqual(d.get("status"), "pending_confirm", d)
        opts = ((d.get("clarify") or {}).get("options") or [])
        self.assertTrue(opts, f"末屏那一排不该空着：{opts}")
        for one in opts:
            self.assertIn(one, core.EDIT_ASKS, f"末屏出现了不是「改哪儿」的一条：{opts}")
        self.assertNotIn("明火出现", opts, d)

    async def test_the_risk_way_out_moves_to_the_events_screen(self) -> None:
        """撤掉末屏那颗不是把它弄丢：它跟着那句误判提醒落在①那一屏（同屏才看得懂）。"""
        self._flow_on(True)
        self.script_chat(_intent_json(focus_events=["烟雾出现"]))
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "车棚有烟雾了提醒我", "session_id": "way-1"}))
        opts = ((d.get("clarify") or {}).get("options") or [])
        self.assertIn("明火出现", opts, f"出路写法该跟着那句提醒落在①那一屏：{opts}")
        self.assertIn("初起小火可能漏看",
                      str((d.get("note_slots") or {}).get("events") or ""), d)

    async def test_slot_screen_does_not_recite_the_guided_note(self) -> None:
        """逐格那一屏不许把屏上已有的东西再念一遍：名单、按钮名、「先按 X 设」。

        12-11 他问「这一句是不是硬套模板的」——最长的那段就是转写留痕那句，它列的候选
        与下面那排一模一样，还写着「点『确认』」，而那一屏那颗叫「就这个」。
        """
        self._flow_on(True)
        # 不带 `approximate`：那种形态下「按哪个说法设」那一问还挂着，族话术本就该只出现在
        # 选项前面一次（12-10 定的那条），与这里要钉的接缝是两件事
        self.script_chat(_intent_json(focus_events=["儿童在书桌前"],
                                      guided="学习是推断行为、单帧易误判",
                                      nearest=["儿童看书", "儿童玩手机", "儿童在书桌前学习"]))
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "孩子在书桌前学习提醒我", "session_id": "guided-1"}))
        note = str(d.get("note") or "")
        self.assertNotIn("还能改成这几个", note, note)
        self.assertNotIn("点「确认」", note, note)
        self.assertIn("学习和玩手机等姿态接近", note, f"族话术那句要留着：{note}")
        self.assertNotIn("看一眼 不过", note, note)

    async def test_no_alternatives_drops_that_clause(self) -> None:
        """没有可换的说法时，那句里不能写「下面列的是最接近的说法」——下面什么都没有。"""
        self._flow_on(True)
        self.script_chat(_intent_json(focus_events=["人员出现"], mute_events=[]))
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "门口有人出现提醒我", "session_id": "plain-1"}))
        opts = ((d.get("clarify") or {}).get("options") or [])
        q = str(d.get("reply") or "")
        if not opts:
            self.assertNotIn("下面列的是", q, f"没有候选却指了下面：{q}")
            self.assertIn("人员出现", q, q)

    def test_two_notes_join_without_a_stray_space(self) -> None:
        """接缝归一处：中文两段之间不留半角空格，也不挂第二句领起。"""
        cav = "「孩子」这类是按姿态看出来的，一张画面可能看错；建议当线索用，再人工看一眼"
        mis = core.misread_note(["儿童在书桌前"], "孩子在书桌前学习", "cn",
                                ["misread_study"], head=False)
        self.assertTrue(mis, "族话术没出来，这条测线就是空的")
        joined = core.join_notes(cav, mis, "cn")
        self.assertNotIn("看一眼 不过", joined, joined)
        self.assertNotIn("不过要提醒一句", joined, "泛化那句本身就是提醒，不再领第二次")
        self.assertIn("学习和玩手机等姿态接近", joined, joined)
        with_head = core.misread_note(["儿童在书桌前"], "孩子在书桌前学习", "cn",
                                      ["misread_study"])
        self.assertTrue(with_head.startswith("不过要提醒一句："), with_head)


class SlotCopyTest(unittest.TestCase):
    """那一屏那句话怎么说（12-11 他这两句：「为啥不是推荐这个设置，还有其他选择？」
    「『孩子』这类是按人的姿态看出来的——孩子能和你这句话是一回事吗？合不合理都不管的？」）"""

    def test_confirm_line_says_recommend(self) -> None:
        """说「推荐按这条设」并交代还有别的可选，不写「就按这个设」那种定论。"""
        for key in ("slot_confirm", "slot_confirm_plain"):
            line = core.ui_text(key, "cn", value="儿童在书桌前")
            self.assertIn("推荐", line, line)
            self.assertIn("儿童在书桌前", line, line)

    def test_attribute_cue_names_the_rule_wording_not_the_person(self) -> None:
        """属性线索「孩子」量的是这人是谁，不是事件写法：那句的主语要换成要存的写法。"""
        d = dict(core.draft_default(), focus_events=["儿童在书桌前"])
        line = core.caveat_for_draft(d, "cn", "孩子在书桌前学习提醒我", [])
        self.assertIn("儿童在书桌前", line, line)
        self.assertNotIn("「孩子」这类", line, f"对象词被当成事件写法：{line}")

    def test_behaviour_cue_still_names_itself(self) -> None:
        """行为类线索（徘徊/倒地）本来就是事件说法，照旧用它，别一起改掉。"""
        d = dict(core.draft_default(), focus_events=["有人在门外徘徊"])
        line = core.caveat_for_draft(d, "cn", "深夜有人在门外徘徊提醒我", [])
        self.assertIn("徘徊", line, line)

    def test_no_rule_wording_means_no_line(self) -> None:
        """属性线索对不上任何要存的写法、且规则不止一条时，宁可不挂这句。"""
        d = dict(core.draft_default(), focus_events=["人员出现", "车辆出现"])
        line = core.caveat_for_draft(d, "cn", "有个孩子路过", [])
        self.assertEqual("", line, line)


class HitsCarryTest(unittest.TestCase):
    """族话术跟着**这一句**走：新的一句不该带上上一句的族。

    12-11 走查照出来的：上一句「仓库里有烟」，这一句「孩子在书桌前学习」，屏上却还念
    「初起小火可能漏看」。而 12-09 那条"答完「全天」落库那屏还要念这句"必须留着 ——
    分界就是这一轮**是不是在回答刚才那一问**。
    直接点这一步，不走接口：`amend` 那一刀要等旧任务取消，测线里等 60 秒不值得。
    """

    def _understand(self, text: str, seeded: dict, ctx_over: dict | None = None) -> dict:
        import asyncio
        import json as _json
        from unittest import mock

        from common import alarm_core
        from flows.alarm_config import steps

        async def fake(system, user, **kw):
            return _json.dumps({"understood": True, "supported": True,
                                "scene": "仓库", "focus_events": ["儿童在书桌前"],
                                "mute_events": [], "time_range": None, "region": None,
                                "summary": "孩子在书桌前学习就提醒"}, ensure_ascii=False)

        ctx = {"text": text, "draft": seeded}
        ctx.update(ctx_over or {})
        with mock.patch.object(alarm_core, "chat_completion", fake):
            res = asyncio.run(steps.understand(ctx))
        return (getattr(res, "data", None) or {}).get("draft") or {}

    def _seeded(self) -> dict:
        d = core.merge_draft(core.draft_default(), {"focus_events": ["烟雾出现"]})
        return dict(d, misread_hits=["misread_fire_smoke"])

    def test_new_sentence_drops_the_previous_family(self) -> None:
        got = self._understand("孩子在书桌前学习提醒我", self._seeded())
        self.assertNotIn("misread_fire_smoke", got.get("misread_hits") or [],
                         f"上一句的族带进来了：{got.get('misread_hits')}")

    def test_answering_a_question_still_carries_it(self) -> None:
        """答「全天」那一轮：原话已经不是那句了，族必须留着（12-09 定的那条）。"""
        got = self._understand("全天", self._seeded(), {"__decision__": "全天",
                                                       "_suspend_asked": core.ASK_TIME
                                                       if hasattr(core, "ASK_TIME") else "ask_time"})
        self.assertIn("misread_fire_smoke", got.get("misread_hits") or [],
                      f"回答那一轮把族丢了，落库那屏就不提醒了：{got.get('misread_hits')}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
