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


class ClockInboundTest(unittest.TestCase):
    """入口那道钟点校验必须和 `norm_tr` 同一把尺子：**终点收 24:00，起点不收**。

    12-11 台上照出来的：出口回 `end="24:00"`，界面把回包原样带回来却 400，
    屏上写成「不支持 / CALL_FAILED」—— 自己回出去的东西自己不收，客户什么都没做错。
    """

    def test_end_2400_round_trips(self) -> None:
        from api.recognize import TimeRange
        from pydantic import ValidationError
        self.assertEqual("24:00", TimeRange(start="20:00", end="24:00").end)
        self.assertEqual("08:00", TimeRange(start="22:00", end="08:00").end)
        with self.assertRaises(ValidationError):
            TimeRange(start="24:00", end="20:00")
        with self.assertRaises(ValidationError):
            TimeRange(start="9:5", end="20:00")


class WindowsRulerTest(unittest.TestCase):
    def test_windows_of_prefers_the_list_and_folds_the_old_field(self) -> None:
        self.assertEqual(core.windows_of({"time_ranges": [W1, W2]}), [W1, W2])
        self.assertEqual(core.windows_of({"time_range": W2}), [W2])
        # 两格都给以 time_ranges 为准：并起来等于替客户判断第二段包不包住第一段
        self.assertEqual(core.windows_of({"time_ranges": [W1], "time_range": W2}), [W1])
        self.assertEqual(core.windows_of({"time_range": {"start": "00:00", "end": "23:59"}}), [],
                         "整窗与没填是同一件事，不能留一个伪窗冒充客户说过时间")

    def test_qualifiers_that_change_the_window_are_detected(self) -> None:
        """「快打烊 / 打烊前 / 还没打烊」跟表里的「打烊后」不是一个时间段。

        模型会把它们统一归成「打烊后」，所以只看模型给的词根必套错；修饰语必须
        **紧贴那个词根**才算数，隔得远的别咬。12-08 他定的口径：这种情况宁可让客户输入。
        回的是**客户自己那个说法**，因为追问那句要把它念回去（让他看出我方是不敢替他定，
        不是没听懂）。
        """
        for text, want in (("快打烊的时候有人来", "快打烊"), ("临近打烊有人进店", "临近打烊"),
                           ("打烊前把门关上提醒我", "打烊前"), ("还没打烊有人来通知", "还没打烊")):
            with self.subTest(text=text):
                self.assertEqual(core.hedged_alias(text, "打烊后"), want,
                                 f'{text} 该判成改了方向，不许套默认值')
        for text in ("打烊后有人进店提醒我", "打烊以后有人来", "闭店后有人进店"):
            with self.subTest(text=text):
                self.assertEqual(core.hedged_alias(text, "打烊后"), "",
                                 f"{text} 就是表里那个说法，不该被拦")
        # 不紧贴的别咬：「快递站打烊后」里那个「递」不是方向修饰
        self.assertEqual(core.hedged_alias("快递站打烊后有人来", "打烊后"), "")

    def test_the_model_alias_needs_evidence_in_a_chinese_sentence(self) -> None:
        """模型归的代称要能在客户原话里找到依据，否则那段时间是我方编的。

        提示词第 9 条只给了七个词根（打烊/开门/上班/下班/夜里/白天/周末），碰到
        「营业时间」这种没指方向的说法，它挑最近的那个 —— 12-09 台上实测 2 次里 1 次归成
        「开门前」，查表就是 00:00~08:00，与客户要的正好相反。纯外语句子没有原话可对，照旧信模型那一格。
        """
        for text, alias, want in (
                ("营业时间有人进店提醒我", "开门前", None),
                ("打烊的时候有人进店", "打烊后", ("22:00", "08:00")),
                ("下班有人进店提醒我", "下班以后", ("18:00", "09:00")),
                # 同义说法各 2/2 归成「打烊后」，词根本身不在句里，靠方向字算依据：
                # 拦掉就是拿「不需追问」那几行清单换成多问一轮（宏视 11-23 那张表）
                ("关门以后有人进店提醒我", "打烊后", ("22:00", "08:00")),
                ("歇业后有人来通知我", "打烊后", ("22:00", "08:00")),
                ("after closing time someone enters", "打烊后", ("22:00", "08:00"))):
            with self.subTest(text=text):
                tr, word, _note = core.alias_from_model({"time_alias": alias}, text)
                got = (tr or {}).get("start"), (tr or {}).get("end")
                self.assertEqual(got, want if want else (None, None),
                                 f"{text} 那句既没说「{alias}」也没说它的方向，不该套默认窗")
        # 原话里带钟点时这一格本来就不参与（alias_tr 先挡），这里只核代称本身：
        # 「早上七点前」把方向字说了，所以「开门前」算有依据（填的正是客户说的那一段之前）
        self.assertEqual(core.alias_evidenced("开门前", "早上七点前有人进店"), True)
        # 繁体：方向字简繁同形，客户整句写的是「開門前」，那就是他自己说的时间段 —— 照套表。
        # 只核词根会把繁体屏全打成追问，那是 12-07 刚修过的那族混屏换个地方长回来。
        self.assertEqual(core.alias_from_model({"time_alias": "打烊后"}, "打烊後有人進店")[1],
                         "打烊后")
        tr, word, _n = core.alias_from_model({"time_alias": "开门前"}, "開門前有人進店")
        self.assertEqual((word, (tr or {}).get("start")), ("开门前", "00:00"))
        # 「半夜」是 12-09 回扫 30 天真句子补进表里的一行（模型过去把它归成「夜里」）：
        # 中文尺子现在自己认得，就不必再走「核依据」那一步被改成追问。
        tr, word, _note = core.alias_tr("半夜有人进仓库通知我")
        self.assertEqual((word, tr), ("半夜", {"start": "22:00", "end": "06:00"}))

    def test_the_two_rulers_do_not_reach_past_their_own_cases(self) -> None:
        """回扫 30 天真句子（103 句去重）照出来的两处误伤，各钉一条。

        判据放松不靠砍阈值，靠把尺子写准（[[acceptance-drafts-loosen-by-criteria-not-thresholds]]）：
        这两条都不是"边界模糊的说法"，是**明摆着该照旧套表**的行被拦成追问。
        """
        # 一：词尾没有方向主张的代称（夜里/白天/上班时间）没有可核的东西，别要求依据。
        #     误伤形状：「晚上有人进院子就提醒」→ 模型归「夜里」，原话里既没有「夜里」也没有方向字。
        self.assertEqual(core.alias_evidenced("夜里", "晚上有人进院子就提醒"), True)
        tr, word, _n = core.alias_from_model({"time_alias": "夜里"}, "晚上有人进院子就提醒")
        self.assertEqual((word, tr), ("夜里", {"start": "22:00", "end": "06:00"}))
        # 二：表里那个说法**整词在句里**时，它自己的尾巴不是叠上去的修饰词。
        #     误伤形状：「开门前有人到店就通知我」被当成「在『开门后』前面」而拦下。
        self.assertEqual(core.hedged_alias("开门前有人到店就通知我", "开门前"), "")
        self.assertEqual(core.hedged_alias("打烊后有人进店提醒我", "打烊后"), "")
        # 而真正改了方向的那三种照旧拦（他定的口径）
        for text, want in (("快打烊的时候有人来通知我", "快打烊"),
                           ("打烊前有人来通知我", "打烊前"),
                           ("还没打烊有人来通知我", "还没打烊")):
            with self.subTest(text=text):
                self.assertEqual(core.hedged_alias(text, "打烊后"), want)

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
                         "09:00~11:00、当天 22:00 到第二天 08:00")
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
        self.assertIn("09:00~11:00、当天 22:00 到第二天 08:00", str(d.get("confirm_text") or ""),
                      f"确认屏时间格没把两段都念出来：{d.get('confirm_text')}")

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
                # 2 = 第一轮那两段（B-2）；答「全天」这一轮必须**不再新增**调用
                self.assertEqual(chat.n, 2, f"认得的答法还打了模型：{answer}")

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


class AddWindowTest(unittest.TestCase):
    """「再加上周末22点到24点」这一句（12-10 他问「增加这的这种处理不了？是不是②单选」）。

    两处都不是：模型给对了，是**钟点闸门把 24:00 判非法**、整段无声消失，
    合并于是当"这句没提时间"，旧段照留。所以钉两件事：终点收 24:00；吃不进去的要出声。
    """

    _BASE = {"focus_events": ["人员出现"], "mute_events": [],
             "time_ranges": [{"start": "21:00", "end": "09:00"}], "days": []}

    def test_24_is_accepted_as_an_end_only(self) -> None:
        self.assertEqual({"start": "22:00", "end": "24:00"},
                         core.norm_tr({"start": "22:00", "end": "24:00"}))
        self.assertIsNone(core.norm_tr({"start": "24:00", "end": "06:00"}),
                          "起点不许是 24:00：那是一段没有起点的窗")

    def test_an_added_window_is_appended_not_swallowed(self) -> None:
        ext = {"focus_events": ["人员出现"], "mute_events": [],
               "time_ranges": [{"start": "22:00", "end": "24:00"}], "time_append": True}
        got = core.merge_draft(dict(self._BASE), ext)["time_ranges"]
        self.assertEqual([{"start": "21:00", "end": "09:00"},
                          {"start": "22:00", "end": "24:00"}], got, got)

    def test_a_rejected_window_is_recorded_instead_of_vanishing(self) -> None:
        ext = {"focus_events": ["人员出现"], "mute_events": [],
               "time_ranges": [{"start": "9:5", "end": "25:00"}], "time_append": True}
        merged = core.merge_draft(dict(self._BASE), ext)
        self.assertEqual([{"start": "21:00", "end": "09:00"}], merged["time_ranges"])
        self.assertEqual(["9:5到25:00"], merged.get("time_dropped"), merged)

    def test_a_full_day_is_not_reported_as_dropped(self) -> None:
        """整窗是「没限定」的另一种写法（norm_window 的口径），不是我方没听懂。"""
        ext = {"focus_events": ["人员出现"], "mute_events": [],
               "time_ranges": [{"start": "00:00", "end": "23:59"}]}
        self.assertIsNone(core.merge_draft(dict(self._BASE), ext).get("time_dropped"))

    def test_the_dropped_window_is_said_out_loud(self) -> None:
        from api.intent import _note
        draft = dict(core.draft_default(), focus_events=["人员出现"],
                     time_ranges=[{"start": "21:00", "end": "09:00"}],
                     time_dropped=["9:5-25:00"])
        got = _note({}, "cn", None, draft, "时间按增加9:5到25:00")
        self.assertIn("没能当成时间段", str(got.get("note")), got)
        self.assertIn("22:00 到 24:00", str(got.get("note")), got)
        self.assertIn("time", got.get("note_slots") or {}, got)


if __name__ == "__main__":
    unittest.main()


class NegatedAliasWindowTest(unittest.TestCase):
    """「白天不用管，其他时间都要报」：代称被否定时，填的必须是**补集**。

    12-10 台上照出来的语义反转：模型把「白天」归进 `signals.time_alias`，
    `alias_from_model` 就填成 08:00~18:00 —— 那正是客户要排除的那一段，
    note 还念「你说的白天，我们按此设置」。`alias_tr`（中文尺子那条）早就跳过了被否定的代称，
    模型这一格漏了同一道检查。
    """

    def test_negated_alias_returns_the_complement(self) -> None:
        for text, word in (("白天不用管，其他时间都要报", "白天"),
                           ("除了晚上，其他时间有人就提醒", "晚上")):
            with self.subTest(text=text):
                tr, got = core.negated_alias_fill({"time_alias": word}, text)
                self.assertTrue(tr, text)
                self.assertEqual(got, word)
                item = next(i for i in core.TIME_ALIASES if i["word"] == word)
                # 填的必须**不是**表里那一段（那正是客户排除掉的），而是它的补集
                self.assertNotEqual((tr.get("start"), tr.get("end")),
                                    (item["start"], item["end"]),
                                    f"填的还是被排除那一段：{tr}")

    def test_a_plain_alias_is_not_flipped(self) -> None:
        """没否定的代称不许翻：「打烊后有人进店」该是 22:00~08:00，不是它的补集。"""
        self.assertEqual((None, ""), core.negated_alias_fill({"time_alias": "打烊后"},
                                                             "打烊后有人进店提醒我"))

    def test_foreign_sentences_are_left_to_the_model_tier(self) -> None:
        """纯外语句子没有汉字可核，这一判不接管（那条路 12-09 已交给 time_scope）。"""
        self.assertEqual((None, ""), core.negated_alias_fill({"time_alias": "白天"},
                                                             "no alerts during the day"))


class MultiAliasWindowsTest(unittest.TestCase):
    """同句提了两段时间（「白天…晚上…」）：两段都要留，钟点一律从表出。

    12-10 探针（`devtools/alias_probe.py`）照出来的是两件叠在一起：
    ① `understand` 那一步模型自己编了钟点（表里白天 08:00~18:00，它给成 06:00~18:00）；
    ② `clarify_time` 的 `alias_tr` 只认第一个代称，回**一段**覆盖掉已有两段
       → 客户要的"白天全部 + 晚上只某条"变成"晚上报全部"。
    """

    def test_both_windows_come_from_the_table(self) -> None:
        got = core.alias_windows_from_text("白天所有事件都通知，晚上只通知有人靠近收银台")
        words = [w for w, _t in got]
        self.assertEqual({"白天", "晚上"}, set(words), got)
        trs = {(t["start"], t["end"]) for _w, t in got}
        self.assertIn(("08:00", "18:00"), trs, f"白天天没从表出：{got}")
        self.assertIn(("18:00", "22:00"), trs, f"晚上没从表出：{got}")

    def test_a_written_clock_wins_over_the_table(self) -> None:
        """句子里写了钟点就不套表 —— 客户的说法优先（12-08 定过）。"""
        self.assertEqual([], core.alias_windows_from_text("晚上10点到早上8点有人出现提醒我"))

    def test_a_negated_alias_is_not_filled_as_a_window(self) -> None:
        """「白天不用管」里白天是被排除那段：这里不许填它（补集走 negated_alias_fill）。"""
        words = [w for w, _t in core.alias_windows_from_text("白天不用管，其他时间都要报")]
        self.assertNotIn("白天", words, words)

    def test_overlapping_words_count_once(self) -> None:
        """「晚上」「夜里」互相包含时只算一段，别把同一段时间摆两遍。"""
        got = core.alias_windows_from_text("晚上有人出现提醒我，夜里也别漏")
        self.assertEqual(1, len(got), got)
