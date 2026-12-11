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


if __name__ == "__main__":
    unittest.main(verbosity=2)
