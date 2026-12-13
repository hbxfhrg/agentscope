# -*- coding: utf-8 -*-
"""整窗（00:00~23:59）算「没填」，时段那一问该触发就触发（12-07 他拍：还是改成追问）。

起因是一条线上任务：客户那句「有车停在门口但不是送货的车」一个字没提时间，回包却带着
``time_range: 00:00~23:59``，也没问时段 —— 那一格是调用方 ``current`` 里带进来的默认值，
被我们当成"客户说过时间"。判据从「草稿里有没有窗」改成「这句说没说时间」：

  · 真窗（``22:00~08:00``）仍然算说过，改别的时不重问；
  · 整窗退成没填，该问就问；
  · 客户点了「全天」也记成说过（答过一次就是答案，别下一句又问）。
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


class FullDayShapeTest(unittest.TestCase):
    def test_a_full_window_is_the_same_as_not_filling_it_in(self) -> None:
        for tr in [{"start": "00:00", "end": "23:59"}, {"start": "00:00", "end": "00:00"},
                   {"start": "0:00", "end": "23:59"}]:
            with self.subTest(tr=tr):
                self.assertIsNone(core.norm_window(tr))

    def test_a_real_window_is_left_alone(self) -> None:
        self.assertEqual(core.norm_window({"start": "22:00", "end": "08:00"}),
                         {"start": "22:00", "end": "08:00"})
        self.assertIsNone(core.norm_window({"start": "8:5", "end": "18:00"}),
                          "不合规的形状仍然不给值，别顺手替客户猜 08:05 还是 08:50")

    def test_the_single_clock_check_still_accepts_midnight(self) -> None:
        """接口二借 ``norm_tr`` 校验**单个钟点**，00:00 是真值，不能被整窗那一刀吞掉。"""
        self.assertEqual(core.norm_tr({"start": "00:00", "end": "00:00"}),
                         {"start": "00:00", "end": "00:00"})

    def test_all_day_words_count_as_said(self) -> None:
        self.assertTrue(core.all_day_said("全天有人出现都提醒我"))
        # 「任何时间不就是全天吗」（12-08 他问的）：这些说法没有歧义，都算不限定
        for t in ("每天任何时间有人出现都提醒我", "随时有人出现就提醒我",
                  "一整天有人出现都报", "24小时有人出现提醒", "任何时候有人出现提醒我"):
            with self.subTest(t=t):
                self.assertTrue(core.all_day_said(t))
        self.assertFalse(core.all_day_said("晚上有人出现提醒我"),
                         "「晚上」是代称时段，不是「不限定」")

    def test_any_time_inside_a_span_is_still_that_span(self) -> None:
        """「白天任何时间」说的是那段里的每时每刻，客户要的仍是白天的窗 —— 不能当全天。"""
        for t in ("白天任何时间有人出现提醒我", "早上随时有人出现提醒",
                  "晚上8点到10点任何时间有人出现提醒我"):
            with self.subTest(t=t):
                self.assertFalse(core.all_day_said(t))


class FullDayApiTest(_AlarmBase):
    async def _ask(self, msg, sid, current=None):
        return self.data(await self.client.post("/api/ai/intent", json={
            "message": msg, "wait_secs": 60, "session_id": sid,
            **({"current": current} if current else {})}))

    async def test_a_seeded_full_day_window_still_asks(self) -> None:
        """界面上带的默认整窗不算客户说过时间：这句没提时间就得问。"""
        self.script_chat(_intent_json(focus_events=["车辆出现"], time_range=None))
        d = await self._ask("有车停在门口就提醒我", "sess-fd-1", {
            "scene": "未提及", "focus_events": [], "mute_events": [], "mute_abstract": False,
            "time_range": {"start": "00:00", "end": "23:59"}, "region": None, "regions": []})
        self.assertEqual(d.get("status"), "clarify", d)
        self.assertIn("几点到几点", str((d.get("clarify") or {}).get("question") or ""),
                      f"问的不是时段这一格：{d.get('clarify')}")
        self.assertIsNone((d.get("config") or {}).get("time_range"),
                          "回包里还留着一个客户没说过的伪窗")

    async def test_answering_all_day_does_not_ask_again(self) -> None:
        """答过「全天」之后，下一句改成别的内容不该把这一问再来一遍。"""
        sid = "sess-fd-2"
        self.script_chat(_intent_json(focus_events=["人员出现"], time_range=None),
                         _intent_json(focus_events=["人员出现", "车辆出现"], time_range=None))
        first = await self._ask("有人出现提醒我", sid)
        self.assertEqual(first.get("status"), "clarify", first)
        second = await self._ask("全天（每天24小时）", sid)
        self.assertIsNone((second.get("config") or {}).get("time_range"),
                          f"点「全天」存的仍是伪窗：{second.get('config')}")
        third = await self._ask("再加一条车辆出现", sid)
        self.assertNotEqual(
            (third.get("clarify") or {}).get("question"),
            core.ui_text("ask_time", "cn"),
            f"已经答过一次时段，这句没提时间却又问了一遍：{third.get('clarify')}")

    async def test_a_said_all_day_needs_no_question(self) -> None:
        """客户自己说了「全天」：不问，也存成「没限定」。"""
        self.script_chat(_intent_json(focus_events=["人员出现"],
                                      time_range={"start": "00:00", "end": "23:59"}))
        d = await self._ask("全天有人出现就提醒我", "sess-fd-3")
        self.assertNotEqual((d.get("clarify") or {}).get("question"),
                            core.ui_text("ask_time", "cn"), f"说了全天还问：{d}")
        self.assertIsNone((d.get("config") or {}).get("time_range"), d)
        self.assertIn("全天", str(d.get("confirm_text") or ""),
                      "「全天」交给确认屏时间格/confirm_text 念，气泡不重复")

    async def test_answering_all_day_in_words_clears_the_window(self) -> None:
        """挂在时段那一问上，答「把时间段改成全天」：确认句与 config 必须是同一件事。

        12-07 台上照出来的形状：回包 ``config.time_range=null`` 而确认句念「00:00~23:59」——
        时间抽取器答全天时给的就是那个整窗，没过 ``norm_window`` 就进了草稿。
        """
        sid = "sess-fd-5"
        self.script_chat(_intent_json(focus_events=["人员进店"], time_range=None),
                         _intent_json(time_range={"start": "00:00", "end": "23:59"}),
                         _intent_json(focus_events=["人员进店"]))
        first = await self._ask("有人进店提醒我", sid)
        self.assertEqual(first.get("status"), "clarify", first)
        second = await self._ask("把时间段改成全天", sid)
        self.assertEqual(second.get("status"), "pending_confirm", second)
        self.assertIsNone((second.get("config") or {}).get("time_range"), second)
        self.assertIn("全天", str(second.get("confirm_text") or ""),
                      "config 说是没限定，confirm_text/时间格也要念「全天」，别留着那对钟点")

    async def test_a_real_seeded_window_is_not_asked_about(self) -> None:
        """真窗仍算"已经定了"：改别的格子不该把时段再问一遍。"""
        self.script_chat(_intent_json(focus_events=["人员出现"], time_range=None))
        d = await self._ask("有人出现提醒我", "sess-fd-4", {
            "scene": "未提及", "focus_events": [], "mute_events": [], "mute_abstract": False,
            "time_range": {"start": "22:00", "end": "08:00"}, "region": None, "regions": []})
        self.assertNotEqual((d.get("clarify") or {}).get("question"),
                            core.ui_text("ask_time", "cn"), f"客户配过的夜窗被当成没填：{d}")

    async def test_the_internal_mark_never_leaves_the_house(self) -> None:
        """``time_said`` 是我方记账：不进对客 config，也不进提示词正文。"""
        d = core.draft_default()
        self.assertIn("time_said", d)
        self.assertNotIn("time_said", core.outward_config(dict(d, time_said=True)))
        # 提示词那份也不能带：它一进去，正文就随「答没答过时段」漂字节，基线钉子会红
        sent = core._prompt_draft(dict(d, time_said=True, focus_events=["人员出现"]))
        self.assertNotIn("time_said", sent)


class PendingScreenTest(_AlarmBase):
    """``running`` 不能是死路：拿任务号回业务口，要能把「等人」那一屏取回来。

    线上量过（近 3 天 400 轮 alarm_config）：提交到落第一步 P50=39 秒、P90=70 秒、
    16% 超过 60 秒，而接口一的 ``wait_secs`` 上限就是 120 —— 到点只回 task_id。
    挂起那一屏的问句/候选原先只在流程内部事件里，页面拿不到就只能一直转圈。
    """

    async def _intent(self, msg, sid):
        return self.data(await self.client.post("/api/ai/intent", json={
            "message": msg, "wait_secs": 60, "session_id": sid}))

    async def test_a_waiting_task_carries_the_screen_back(self) -> None:
        self.script_chat(_intent_json(focus_events=["人员出现"], time_range=None))
        d = await self._intent("有人出现就提醒我", "sess-pend-1")
        self.assertEqual(d.get("status"), "clarify", d)
        row = await self._intent_task(d["task_id"])
        self.assertEqual(row["status"], "awaiting", row)
        p = row.get("pending") or {}
        self.assertEqual(p.get("question"), (d.get("clarify") or {}).get("question"),
                         "取回来的问句与当时那一屏不是同一句")
        self.assertEqual(p.get("options"), (d.get("clarify") or {}).get("options"))
        self.assertEqual((p.get("config") or {}).get("focus_events"),
                         (d.get("config") or {}).get("focus_events"))

    async def test_the_recovered_screen_carries_note_and_way_out(self) -> None:
        """接回来的那一屏不能比正常回包少东西：note 与出路那排都得在 ``pending`` 里。

        12-08 客户照出来的缺口：慢轮次靠任务号取回那一屏时，只有问句和候选，
        「这句我按 X 设的」和「换成这些说法试试」两样都不见了 —— 同一个问题两屏不一样，
        客户只会认为慢的那一次没听懂。
        """
        self.script_chat(_intent_json(supported=False, focus_events=["羊躺卧不动"],
                                      mute_events=[], nearest=["羊只出现"],
                                      gap="躺卧不动属于姿态推断"))
        d = await self._intent("羊躺着不动提醒我", "sess-pend-3")
        self.assertIn(d.get("status"), ("clarify", "pending_confirm"), d)
        row = await self._intent_task(d["task_id"])
        p = row.get("pending") or {}
        self.assertIn("这条规则我们先按", str(p.get("note") or ""),
                      f"接回那一屏没有留痕那句：{list(p)}")
        self.assertEqual((p.get("alternatives") or {}).get("options"), ["羊只出现"], p)
        # 同源：出路那几条必须逐字出现在那句 note 里（两处各写一份就红）
        for word in (p.get("alternatives") or {}).get("options") or []:
            self.assertIn(word, str(p.get("note")), f"选项与 note 不是同一份：{word}")

    async def test_a_finished_task_does_not_carry_one(self) -> None:
        """谈完了就没有这一格：别在别人的状态上多挂一个空对象。"""
        self.script_chat(_intent_json(focus_events=["人员出现"],
                                      time_range={"start": "22:00", "end": "08:00"}))
        d = await self._intent("晚上10点后有人出现提醒我", "sess-pend-2")
        self.assertEqual(d.get("status"), "pending_confirm", d)
        done = await self._intent("确认", "sess-pend-2")
        self.assertEqual(done.get("status"), "saved", done)
        row = await self._intent_task(done["task_id"])
        self.assertNotIn("pending", row, f"已保存的任务还带着挂起屏：{list(row)}")

    async def _intent_task(self, task_id):
        return self.data(await self.client.get("/api/ai/tasks/" + task_id))


if __name__ == "__main__":
    unittest.main()
