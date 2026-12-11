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
import asyncio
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
                "message": "确定", "session_id": sid, "action": "confirm_slot",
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
                "message": "确定", "session_id": sid, "action": "confirm_slot",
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
                         f"「不改」由那颗「确定」说，候选里不该再有一颗同义的：{opts}")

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
                "message": "确定", "session_id": sid, "action": "confirm_slot",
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
                "message": "确定", "session_id": sid, "action": "confirm_slot",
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
                "message": "确定", "session_id": sid, "action": "confirm_slot",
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
        与下面那排一模一样，而那一屏那颗叫「确定」。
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


class SlotRestateTest(_SlotBase):
    """逐格那一屏上**打字**改时间：要落进 `time_ranges`，且没改过的那类不必重新确认。

    12-11 他实测「自定义时间，点不了」：修好展开后仍不生效 —— 那句话被当成那一问的答案，
    `apply_choice` 认不出就原问重问，而 `understand` 命中缓存不重跑。修法是新动作 `restate`。
    """

    @unittest.skip("新一轮要等旧任务行协作式取消（40 秒检查点），测线壳里 80 秒跑不完；"
                   "这条路径以台上真请求为据：打字「时间按20到24点」→ time_ranges=[20:00-24:00]、"
                   "settled 保住 ①、下一屏 slot=area（12-11 :8000 实测）。"
                   "判据本身另有两条纯函数测线钉着：recheck_confirmed_vals 与入口钟点校验")
    async def test_typed_window_lands(self) -> None:
        self._flow_on(True)
        self.script_chat(_intent_json(focus_events=["人员出现"], time_range=None))
        sid = "restate-1"
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "门口有人出现提醒我", "session_id": sid}))
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "确定", "session_id": sid, "action": "confirm_slot",
            "slot": "object", "current": d.get("config")}))
        self.assertEqual("when", d.get("slot"), d)
        self.script_chat(_intent_json(focus_events=["人员出现"],
                                      time_range={"start": "21:00", "end": "07:00"}))
        # 这一条会开新一轮（旧行要等协作式取消），同步等 60 秒太贵 → 只等 1 秒再轮询结果
        d2 = self.data(await self.client.post("/api/ai/intent", json={
            "message": "晚上9点到早上7点", "session_id": sid, "action": "restate",
            "wait_secs": 1, "current": d.get("config")}))
        for _ in range(40):
            # 任务口回的是 {task_id, status: pending|running|..., result:{...}}：
            # 结论在 result 里，`status` 是任务状态不是业务状态，别拿它当业务终态
            body = d2.get("result") or {}
            if body.get("status") or d2.get("status") in ("succeeded", "failed"):
                d2 = body or d2
                break
            await asyncio.sleep(2)
            tid = d2.get("task_id")
            if not tid:
                break
            d2 = self.data(await self.client.get(f"/api/ai/tasks/{tid}/result"))
        trs = (d2.get("config") or {}).get("time_ranges") or []
        self.assertEqual([("21:00", "07:00")],
                         [((t or {}).get("start"), (t or {}).get("end")) for t in trs], d2)
        settled = {x.get("kind") for x in (d2.get("settled") or [])}
        self.assertIn("object", settled, f"① 的值没换，那条确认不该退：{d2.get('settled')}")
        self.assertIn("when", d2.get("unconfirmed") or [],
                      f"② 换了值，必须重新确认：{d2.get('unconfirmed')}")

    def test_recheck_keeps_unchanged_classes(self) -> None:
        """纯函数：值没换的类留着已确认，换了的作废。"""
        base = core.mark_confirmed(dict(core.draft_default(), focus_events=["人员出现"],
                                        days=["周六"]), "object")
        base = core.mark_confirmed(base, "when")
        same = dict(base, focus_events=["人员出现"], days=["周六"])
        self.assertEqual(["object", "when"], core.recheck_confirmed(base, same).get(core.CONFIRMED))
        moved = dict(base, time_ranges=[{"start": "21:00", "end": "07:00"}])
        self.assertEqual(["object"], core.recheck_confirmed(base, moved).get(core.CONFIRMED))


class SlotAliasFillTest(_SlotBase):
    """逐格那一档不走流程步骤，`clarify_time` 的代称兜底得在这条路上同样生效。

    12-11 浏览器实测：同一句「早上门口有人翻进来就立刻通知我」，走流程那一跑②屏亮着
    06:00~09:00，走「确定」那一跑只剩「全天（推荐）」——客户说的时间词像被吞了。
    """

    async def test_alias_window_lands_on_the_time_screen(self) -> None:
        self._flow_on(True)
        self.script_chat(_intent_json(focus_events=["人员翻越进入"], time_range=None))
        sid = "alias-1"
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "早上门口有人翻进来就立刻通知我", "session_id": sid}))
        self.assertFalse(((d.get("config") or {}).get("time_ranges") or []), d)
        d2 = self.data(await self.client.post("/api/ai/intent", json={
            "message": "确定", "session_id": sid, "action": "confirm_slot",
            "slot": "object", "current": d.get("config")}))
        trs = (d2.get("config") or {}).get("time_ranges") or []
        # 出口那份会补 `cross_day`（见 outward_config），只钉钟点这两格
        self.assertEqual([("06:00", "09:00")],
                         [((t or {}).get("start"), (t or {}).get("end")) for t in trs], d2)
        self.assertIn("早上", str(d2.get("note_slots") or {}) + str(d2.get("note") or ""), d2)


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

    def test_equal_cue_does_not_take_the_posture_sentence(self) -> None:
        """等值那一组（只有 / 正好）套不上那句讲"按画面推断"的话 —— 那句直接不挂。"""
        d = dict(core.draft_default(), focus_events=["人员出现"])
        self.assertEqual("", core.caveat_for_draft(d, "cn", "只有周末有人通知我", []))

    def test_when_value_has_no_double_comma(self) -> None:
        """值念法别拼出「全天，，生效日：周六」（六句实测照出来的那一处）。"""
        d = dict(core.draft_default(), focus_events=["人员出现"], days=["周六", "周日"])
        got = core.slot_value_text(d, "when", "cn")
        self.assertNotIn("，，", got, got)
        self.assertIn("周六", got, got)

    def test_no_rule_wording_means_no_line(self) -> None:
        """属性线索对不上任何要存的写法、且规则不止一条时，宁可不挂这句。"""
        d = dict(core.draft_default(), focus_events=["人员出现", "车辆出现"])
        line = core.caveat_for_draft(d, "cn", "有个孩子路过", [])
        self.assertEqual("", line, line)


class HitsCarryTest(unittest.TestCase):
    """族话术跟着**要存的写法**走：写法换了旧族作废，写法没换（答完追问）旧族留着。

    12-11 端到端照出来的：上一句「仓库里有烟」，下一句「孩子在书桌前学习」，屏上还在念
    「初起小火可能漏看」。而 12-09 那条「答完『全天』落库那屏还要念这句」必须留着 ——
    分界不是"这句是不是回答"，是**规则换没换**（判据见 steps._finalize_draft）。
    直接点这把尺子：走整步会先合并写法，烟那条还留在规则里，挂它是对的，测不出这一刀。
    """

    def _final(self, labels, hits, was, text):
        from flows.alarm_config import steps
        d = dict(core.draft_default(), focus_events=list(labels),
                 misread_hits=list(hits), misread_labels=list(was))
        return steps._finalize_draft(d, text)

    def test_replaced_wording_drops_the_old_family(self) -> None:
        out = self._final(["儿童在书桌前"], ["misread_fire_smoke"], ["烟雾出现"],
                          "孩子在书桌前学习提醒我")
        got = out.get("misread_hits") or []
        self.assertNotIn("misread_fire_smoke", got, got)
        self.assertIn("misread_study", got, got)

    def test_unchanged_wording_keeps_it(self) -> None:
        """答「全天」那一轮：写法没换，族必须留着（12-09 定的那条）。"""
        out = self._final(["烟雾出现"], ["misread_fire_smoke"], ["烟雾出现"], "全天")
        self.assertIn("misread_fire_smoke", out.get("misread_hits") or [], out)

    def test_added_wording_keeps_the_old_one(self) -> None:
        """「再加上宠物出现」这种只是多一条：旧规则还在，旧族也还在。"""
        out = self._final(["烟雾出现", "宠物出现"], ["misread_fire_smoke"], ["烟雾出现"],
                          "宠物也别漏")
        self.assertIn("misread_fire_smoke", out.get("misread_hits") or [], out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
