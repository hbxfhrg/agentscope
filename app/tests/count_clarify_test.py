# -*- coding: utf-8 -*-
"""数量没给准数时追问那一问（12-07 他拍：追问一次 + 候选阈值 + 手工输入）。

以前「3-5 个人」按下限落一个阈值并说出来（11-26 那条「不拆、不新加一问」）。
现在问一次：候选阈值摆出来，同时给一句「也可以直接回一句」——
点选与打字必须走同一条路，否则点选能用、打字就废，那种洞在界面上看不出来。
"""
import os
import sys
import unittest

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)
_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from alarm_api_test import _AlarmBase, _intent_json  # noqa: E402
from common import alarm_core as core  # noqa: E402
from common import settings  # noqa: E402


class CountQuestionUnitTest(unittest.TestCase):
    def test_range_and_vague_ask_but_a_concrete_threshold_does_not(self) -> None:
        for label, want in [("3-5个人", core.ASK_COUNT), ("几个人聚集", core.ASK_COUNT),
                            ("超过5个人", ""), ("至少3个人", ""), ("人员出现", "")]:
            with self.subTest(label=label):
                draft = {"focus_events": [label], "mute_events": [],
                         "region": None, "regions": []}
                self.assertEqual(core.ambiguity_kind(draft), want)

    def test_a_time_window_is_never_read_as_a_headcount(self) -> None:
        """12-07 全量报的红就在这一条上：「8-10不要提醒」撞「有人进店」的「人」。

        判据原来是"句中有区间 + 句中有量词"，两头分属两件事也算命中 ——
        客户刚把静音时段说清，就被问「按几个算」。量词必须紧贴区间。
        """
        draft = {"focus_events": ["人员进店"], "mute_events": [],
                 "region": None, "regions": []}
        for text in ["有人进店提醒我，8-10不要提醒", "晚上10点到早上8点",
                     "22:00~08:00 以外都提醒", "12~13号"]:
            with self.subTest(text=text):
                self.assertEqual(core.ambiguity_kind(draft, text), "")

    def test_crowd_words_ask_too(self) -> None:
        """「人群」「成群」说的是很多，一个准数都没给 —— DEV 清单 TC-INT-053 要这一问。"""
        draft = {"focus_events": ["人群聚集"], "mute_events": [],
                 "region": None, "regions": []}
        for text in ["门口人群聚集就通知我", "一群人进店就提醒"]:
            with self.subTest(text=text):
                self.assertEqual(core.ambiguity_kind(draft, text), core.ASK_COUNT)
        # 但已经给了准数的不许多问
        self.assertEqual(core.ambiguity_kind(
            {"focus_events": ["人群聚集"], "mute_events": [], "region": None, "regions": []},
            "人群聚集超过5个就提醒"), "")

    def test_options_come_from_the_numbers_the_user_said(self) -> None:
        """12-07 他拍：**没有默认的 3/5/10**，候选从这句里出现的数字推。

        原话里一个数字都没有（「几个人聚集」）就没有候选 —— 那种句子问句要换成
        「直接说一句就行」，不能问"点下面一个"而下面一排是空的。
        """
        self.assertEqual(core.count_options("门口3到5个人就提醒我"), ["至少 3 个", "至少 5 个"])
        self.assertEqual(core.count_options("五六个人聚集"), ["至少 5 个", "至少 6 个"])
        self.assertEqual(core.count_options("几个人聚集就提醒"), [])
        # 时段那种区间不是数量（判据两头都要紧贴量词，这里两处必须一致）
        self.assertEqual(core.count_options("晚上10点到早上8点有人进店"), [])
        self.assertEqual(core.count_options("有人进店提醒我，8-10不要提醒"), [])
        # 问句跟着候选换说法
        self.assertIn("点下面一个", core.ask_question(core.ASK_COUNT, "", None,
                                                 "门口3到5个人就提醒我"))
        self.assertNotIn("点下面一个", core.ask_question(core.ASK_COUNT, "", None,
                                                     "几个人聚集就提醒"),
                         "没有候选还让客户点下面一个，读起来就是坏了")
        self.assertEqual(core.apply_choice(core.ASK_COUNT, "至少 5 个",
                                           {"focus_events": ["3-5个人"], "mute_events": []}),
                         None, "点选不本地落阈值：猜错一次就是客户配了 3 却按 5 判")

    def test_drop_vague_counts_keeps_the_others(self) -> None:
        d = core.drop_vague_counts({"focus_events": ["3-5个人", "人员出现"],
                                    "mute_events": ["几个人聚集"]})
        self.assertEqual(d["focus_events"], ["人员出现"])
        self.assertEqual(d["mute_events"], [])

    def test_the_question_offers_free_text_too(self) -> None:
        q = core.ask_question(core.ASK_COUNT, "")
        self.assertIn("按几个算", q)
        self.assertIn("直接回一句", q, "只有按钮没有手工输入，客户心里的数是 8 就没法说")


class CountClarifyApiTest(_AlarmBase):
    async def _ask(self, msg, sid, current=None):
        return self.data(await self.client.post("/api/ai/intent", json={
            "message": msg, "wait_secs": 60, "session_id": sid,
            **({"current": current} if current else {})}))

    async def test_a_range_number_asks_once_with_candidates(self) -> None:
        self.script_chat(_intent_json(focus_events=["3-5个人"], mute_events=[],
                                      time_range={"start": "22:00", "end": "08:00"}))
        d = await self._ask("门口3到5个人就提醒我", "sess-cnt-1")
        self.assertEqual(d.get("status"), "clarify", d)
        opts = (d.get("clarify") or {}).get("options") or []
        self.assertEqual(opts, ["至少 3 个", "至少 5 个"], d)
        self.assertIn("直接回一句", str(d.get("reply") or ""))

    async def test_answering_replaces_the_range_instead_of_adding_a_second_rule(self) -> None:
        """回答之后不能同时留「3-5个人」和「至少5个人」—— 客户改的是同一件事。"""
        self.script_chat(_intent_json(focus_events=["3-5个人"], mute_events=[],
                                      time_range={"start": "22:00", "end": "08:00"}),
                         _intent_json(focus_events=["至少 5 个人"], mute_events=[],
                                      time_range={"start": "22:00", "end": "08:00"}))
        sid = "sess-cnt-2"
        first = await self._ask("门口3到5个人就提醒我", sid)
        self.assertEqual(first.get("status"), "clarify", first)
        second = await self._ask("至少 5 个", sid)
        labels = [i.get("label") if isinstance(i, dict) else i
                  for i in (second.get("config") or {}).get("focus_events") or []]
        self.assertNotIn("3-5个人", labels, f"旧的区间写法没摘掉：{labels}")
        self.assertTrue(any("5" in str(x) for x in labels), f"新阈值没落下来：{labels}")

    async def test_a_concrete_threshold_is_not_asked_about(self) -> None:
        self.script_chat(_intent_json(focus_events=["超过 5 个人"], mute_events=[],
                                      time_range={"start": "22:00", "end": "08:00"}))
        d = await self._ask("门口超过5个人就提醒我", "sess-cnt-3")
        self.assertNotEqual((d.get("clarify") or {}).get("question"),
                            core.ask_question(core.ASK_COUNT, ""),
                            f"给了准数还追问数量：{d}")

    async def test_zero_means_no_buttons_but_the_free_text_way_stays(self) -> None:
        """填 0 只关按钮，不关这一问：这一格是人工覆盖，不是默认值。"""
        await settings.set_many({"ALARM_COUNT_OPTIONS": "0"})
        try:
            self.assertEqual(core.count_options("门口3到5个人"), [])
            self.assertEqual(core.ask_options(core.ASK_COUNT, {}, "门口3到5个人"), [])
            self.assertIn("直接回一句", core.ask_question(core.ASK_COUNT, "", None,
                                                      "门口3到5个人"))
        finally:
            await settings.set_many({"ALARM_COUNT_OPTIONS": ""})

    async def test_the_setting_is_an_override_not_a_default(self) -> None:
        """留空 = 按原话推；填了才用填的那些（12-07 他拍：不再有固定的 3/5/10）。"""
        self.assertEqual(core.count_options("门口3到5个人"), ["至少 3 个", "至少 5 个"])
        await settings.set_many({"ALARM_COUNT_OPTIONS": "8,20"})
        try:
            self.assertEqual(core.count_options("门口3到5个人"), ["至少 8 个", "至少 20 个"])
        finally:
            await settings.set_many({"ALARM_COUNT_OPTIONS": ""})
        self.assertEqual(core.count_options("门口3到5个人"), ["至少 3 个", "至少 5 个"],
                         "删掉覆盖行之后要回到「按原话推」，不是回到一串固定数")


if __name__ == "__main__":
    unittest.main(verbosity=2)
