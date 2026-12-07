# -*- coding: utf-8 -*-
"""一句里几段要提醒的时间，现在都存得下（12-07 他拍：改成支持三个时间返回）。

改前的形状（DEV 清单 D 那一族）：「早上9点到11点、晚上8点到10点都提醒我」只落第一段，
屏上念出来的也是第一段 —— 客户以为两段都配好了，实际只有一段会响，而这一跳没有任何地方
说"第二段没存"。现在 ``config.time_ranges`` 最多三段，判定按**任一窗内**，确认句顿号连读。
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

W1 = {"start": "09:00", "end": "11:00"}
W2 = {"start": "22:00", "end": "08:00"}


class WindowsRulerTest(unittest.TestCase):
    def test_windows_of_prefers_the_list_and_folds_the_old_field(self) -> None:
        self.assertEqual(core.windows_of({"time_ranges": [W1, W2]}), [W1, W2])
        self.assertEqual(core.windows_of({"time_range": W2}), [W2])
        # 两格都给以 time_ranges 为准：并起来等于替客户判断第二段包不包住第一段
        self.assertEqual(core.windows_of({"time_ranges": [W1], "time_range": W2}), [W1])
        self.assertEqual(core.windows_of({"time_range": {"start": "00:00", "end": "23:59"}}), [],
                         "整窗与没填是同一件事，不能留一个伪窗冒充客户说过时间")

    def test_any_window_counts_as_inside(self) -> None:
        for stamp, want in [("2026-12-05T10:00:00+08:00", True),    # 只在第一段
                            ("2026-12-05T23:00:00+08:00", True),    # 只在第二段（跨天）
                            ("2026-12-05T06:00:00+08:00", True),    # 第二段的后半段
                            ("2026-12-05T15:00:00+08:00", False)]:  # 两段都不在
            with self.subTest(stamp=stamp):
                self.assertIs(core.in_windows(stamp, [W1, W2], [], "Asia/Shanghai"), want)

    def test_an_unjudgeable_window_is_not_silently_a_miss(self) -> None:
        """一段判得了（不在）、一段时刻读不出来 → 整条回 None，不回 False。

        回 False 就是"配了三段却悄悄不报"，客户从屏上看不出来。
        """
        self.assertIsNone(core.in_windows("2026-12-05", [W1, W2], [], "Asia/Shanghai"))
        self.assertTrue(core.in_windows("2026-12-05T10:00:00+08:00", [W1, {"start": "x"}],
                                        [], "Asia/Shanghai"),
                        "已经命中一段，不必因为另一段读不出来而含糊")

    def test_cross_day_owner_is_still_the_window_start_day(self) -> None:
        # 跨天窗的后半段属于前一天那个晚上（11-27 定死那一处），几个窗都是这一条
        self.assertIs(core.in_windows("2026-12-06T01:00:00+08:00", [W2], ["周六"],
                                      "Asia/Shanghai"), True)
        self.assertIs(core.in_windows("2026-12-05T01:00:00+08:00", [W2], ["周六"],
                                      "Asia/Shanghai"), False,
                     "周六那扇窗不该把周五夜里到周六凌晨那一段也算进去")

    def test_several_windows_read_as_one_sentence(self) -> None:
        self.assertEqual(core.windows_text([W1, W2], "cn"),
                         "09:00~11:00、当天 22:00 至次日 08:00")
        self.assertEqual(core.windows_text([], "cn"), "全天")

    def test_excluding_several_windows_complements_each_or_asks(self) -> None:
        sig = {"time_scope": "exclude"}
        comps, word = core.excluded_windows(sig, [W1, W2])
        self.assertEqual(comps, [{"start": "11:00", "end": "09:00"},
                                 {"start": "08:00", "end": "22:00"}])
        self.assertIn("09:00~11:00", word)
        # 有一段取不出补集（两头相同那种空窗）→ 整条不猜，交回追问
        self.assertEqual(core.excluded_windows(sig, [W1, {"start": "08:00", "end": "08:00"}]),
                         ([], ""), "只翻一段等于客户两段静音里的一段被存成了提醒段")

    def test_retracting_the_time_clears_every_window(self) -> None:
        d = core.draft_default()
        d["time_ranges"] = [W1, W2]
        got, removed = core.apply_retract(d, "时间段")
        self.assertEqual(core.windows_of(got), [], "客户说去掉，留一段就是没听懂")
        self.assertEqual(removed, 2, "撤掉的条数按几段算，屏上那句「已撤掉」才对得上")


class WindowsContractTest(unittest.TestCase):
    def test_the_gate_accepts_three_and_refuses_four(self) -> None:
        from api.recognize import AlarmConfig
        cfg = AlarmConfig(time_ranges=[W1, W2, {"start": "15:00", "end": "16:00"}])
        self.assertEqual(len(cfg.time_ranges), 3)
        with self.assertRaises(Exception) as ctx:
            AlarmConfig(time_ranges=[W1, W2, {"start": "15:00", "end": "16:00"},
                                     {"start": "17:00", "end": "18:00"}])
        self.assertIn("time_ranges_too_many", str(ctx.exception))

    def test_the_old_single_field_still_works(self) -> None:
        from api.recognize import AlarmConfig
        self.assertEqual(AlarmConfig(time_range=W2).time_ranges, [W2])
        self.assertEqual(AlarmConfig().time_ranges, [])


class WindowsApiTest(_AlarmBase):
    async def test_two_windows_in_one_sentence_are_both_kept(self) -> None:
        self.script_chat(_intent_json(focus_events=["人员出现"],
                                      time_ranges=[W1, W2], time_range=W1))
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "早上9点到11点、晚上8点到10点有人出现就提醒我",
            "wait_secs": 60, "session_id": "sess-win-1"}))
        cfg = d.get("config") or {}
        self.assertEqual(cfg.get("time_ranges"),
                         [{"start": "09:00", "end": "11:00", "cross_day": False},
                          {"start": "22:00", "end": "08:00", "cross_day": True}], cfg)
        self.assertNotIn("time_range", cfg, "出参只该有一份时段，两处都给迟早漂")
        self.assertIn("09:00~11:00、当天 22:00 至次日 08:00", str(d.get("reply") or ""),
                      f"确认句没把两段都念出来：{d.get('reply')}")

    async def test_a_single_window_is_one_item_not_two_fields(self) -> None:
        self.script_chat(_intent_json(focus_events=["人员出现"], time_range=W2))
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "晚上10点到早上8点有人出现提醒我",
            "wait_secs": 60, "session_id": "sess-win-2"}))
        self.assertEqual(len((d.get("config") or {}).get("time_ranges") or []), 1, d)
        self.assertNotIn("time_range", d.get("config") or {}, d)


if __name__ == "__main__":
    unittest.main()
