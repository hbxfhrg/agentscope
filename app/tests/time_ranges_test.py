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

    async def test_the_sentence_had_four_but_the_model_gave_three(self) -> None:
        """模型自己吞了第四段时也要说破：溢出按**客户那句**数，不是按模型回的数。

        台上实测就是这个形状（四段的句子，模型只回三段），只看合并那一头会以为没溢出，
        客户看到的就是一句"配好了"，而他的凌晨那一段根本没进规则。
        """
        self.script_chat(_intent_json(focus_events=["人员出现"], time_range=None,
                                      time_ranges=[{"start": "07:00", "end": "09:00"},
                                                   {"start": "12:00", "end": "14:00"},
                                                   {"start": "20:00", "end": "22:00"}]))
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "早上7点到9点、中午12点到14点、晚上8点到10点、凌晨0点到2点有人出现提醒我",
            "wait_secs": 60, "session_id": "sess-win-4"}))
        self.assertEqual(len((d.get("config") or {}).get("time_ranges") or []), 3, d)
        self.assertIn("再说一句", str(d.get("note") or ""),
                      f"第四段丢了却没说：{d.get('note')}")
        self.assertIn("晚上8点到10点", str(d.get("note") or ""),
                      "要说破就得给一句照着说的写法，只说「请另配一条规则」是方向不是动作")


    async def test_answering_the_time_question_with_all_day_is_not_called_unrecognized(
            self) -> None:
        """答「全天」是**认得的写法**，不许挂那句「未能识别时间段，已默认全天」。

        12-08 台上照出来的：三种答法（「全天」/「任何时间都行」/一整句带全天）全中，
        因为 `all_day_said` 这把尺子在 understand 那一路用了、在时段这一问没接 ——
        客户的回答被写成了我方的兜底。这一路现在一次模型都不打。
        """
        for i, answer in enumerate(("全天", "任何时间都行", "全天外部行车道有人提醒我")):
            with self.subTest(answer=answer):
                chat = self.script_chat(_intent_json(focus_events=["人员出现"],
                                                     time_range=None))
                # 每个答法一条独立会话：共用 session_id 会撞在前一轮留下的草稿上，
                # 第二、三轮第一句就不再问时段了（这条坑今天踩过两次）
                sid = "sess-win-allday-%d" % i
                first = self.data(await self.client.post("/api/ai/intent", json={
                    "message": "外部行车道有人提醒我", "wait_secs": 60, "session_id": sid}))
                self.assertEqual(first.get("status"), "clarify", first)
                got = self.data(await self.client.post("/api/ai/intent", json={
                    "message": answer, "wait_secs": 60, "session_id": sid}))
                self.assertEqual((got.get("config") or {}).get("time_ranges"), [], got)
                self.assertNotIn("未能识别", str(got.get("note") or ""), got)
                self.assertEqual(chat.n, 1, f"认得的答法还打了模型：{answer}")

    async def test_all_day_answer_carrying_days_is_not_dropped(self) -> None:
        """短路那一刀不能把客户顺手说的日子一起丢掉（半边钟点同族的错）。"""
        self.script_chat(_intent_json(focus_events=["人员出现"], time_range=None))
        sid = "sess-win-allday2"
        await self.client.post("/api/ai/intent", json={
            "message": "外部行车道有人提醒我", "wait_secs": 60, "session_id": sid})
        got = self.data(await self.client.post("/api/ai/intent", json={
            "message": "全天，周末有人就提醒", "wait_secs": 60, "session_id": sid}))
        cfg = got.get("config") or {}
        self.assertEqual(cfg.get("time_ranges"), [], cfg)
        self.assertEqual(cfg.get("days"), ["周六", "周日"],
                         f"日子被短路那一刀丢了：{cfg}")


class TooManyRangesTest(unittest.TestCase):
    def test_the_fourth_range_is_kept_out_loudly(self) -> None:
        """模型一句里回了四段：存前三段，但要把"第四段没存"记下来由确认屏说。

        静默截断就是替客户丢了需求 —— 与「一句两个时段只落第一个」是同一个错，只是方向反过来。
        """
        four = [{"start": "0%d:00" % i, "end": "0%d:30" % i} for i in range(1, 5)]
        d = core.merge_draft(core.draft_default(), {"time_ranges": four})
        self.assertEqual(len(d["time_ranges"]), core.TIME_RANGE_MAX)
        self.assertEqual(d["time_overflow"], 1, d)
        # 这一格是内部记账：不进对客 config，也不进提示词
        self.assertNotIn("time_overflow", core.outward_config(d))
        self.assertNotIn("time_overflow", core._prompt_draft(d))

    def test_the_gate_tells_them_how_to_fix_it(self) -> None:
        from api.recognize import AlarmConfig
        with self.assertRaises(Exception) as ctx:
            AlarmConfig(time_ranges=[{"start": "0%d:00" % i, "end": "0%d:30" % i}
                                     for i in range(1, 5)])
        self.assertIn("分几条规则", str(ctx.exception))


class AllSevenDaysTest(unittest.TestCase):
    def test_seven_days_is_the_same_as_no_days(self) -> None:
        """七天全给 = 每天 = 没限定日子（12-08 他拍：等价写法只留一种）。

        留着七天，回包就多一种"看着像客户说过日子"的形状，跟 00:00~23:59 那个伪窗同族。
        """
        self.assertEqual(core.norm_days(core.WEEK_DAYS), [])
        self.assertEqual(core.norm_days(["工作日", "周末"]), [])
        d = core.outward_config(dict(core.draft_default(), days=core.WEEK_DAYS))
        self.assertNotIn("days", d, "空表这一格整个不给，与没说日子时逐字节相同")
        # 判定不变：七天与没配必须是同一个结果（这里不比具体 true/false，比的是两写法等价）
        for tr in (None, {"start": "22:00", "end": "08:00"}):
            for stamp in ("2026-12-08T10:00:00+08:00", "2026-12-08T23:30:00+08:00",
                          "2026-12-09T01:00:00+08:00"):
                with self.subTest(tr=tr, stamp=stamp):
                    self.assertEqual(
                        core.in_window(stamp, tr, core.WEEK_DAYS, "Asia/Shanghai"),
                        core.in_window(stamp, tr, [], "Asia/Shanghai"))


if __name__ == "__main__":
    unittest.main()
