# -*- coding: utf-8 -*-
"""「一张画面看不出来的事」那一刀（12-07 他拍的：当场拒 + 给可设替代）。

DEV 测试记录里 24 条属于这一族：物品被动了、被拿走、消失、剐蹭、躺着不动、动着、停转，
以及要靠意图判断的偷懒/摸鱼/困人/没人陪。以前这些会被起成标签**直接存进配置** ——
存得下、判不了，识别侧每次给一个没依据的命中，客户看到的是「配好了并且会报」。
判据必须认得清边界：「人员离开」是标准事件，本来就该能设。
"""
import os
import sys
import unittest
from unittest.async_case import IsolatedAsyncioTestCase

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)
_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from alarm_api_test import _AlarmBase, _intent_json  # noqa: E402
from common import alarm_core as core  # noqa: E402

# 该拦下来的（DEV 记录里的原句）
CHANGE = ["货架上的物品被动了告诉我", "东西被人拿走提醒我", "目标消失了告诉我",
          "购物袋被移动通知我", "车被剐蹭了通知我", "羊躺着不动", "吊车动着就报",
          "增氧机停了告诉我", "钱箱被打开提醒我"]
SUBJECTIVE = ["员工在偷懒", "有人在摸鱼", "电梯困人了提醒我", "老人在家没人陪",
              "有人偷摘果实通知我", "有人在偷东西", "这个人看起来很可疑",
              "帮我判断这个人是不是小偷"]
# 必须放过的：标准事件与直接看得见的动作
PASS = ["车辆离开告诉我", "人员离开提醒我", "有人离开画面告诉我", "包裹出现就提醒",
        "宠物出现不要提醒", "有人进店提醒我", "有人翻墙进院子了", "早上6点到8点有人出现提醒",
        "有人在结账", "门口有人出现提醒我"]


class ChangeRulerTest(unittest.TestCase):
    def test_displacements_are_caught_as_changes(self) -> None:
        for s in CHANGE:
            with self.subTest(text=s):
                self.assertEqual(core.unreadable_change(s)[1], "change")

    def test_intent_and_condition_are_caught_as_subjective(self) -> None:
        for s in SUBJECTIVE:
            with self.subTest(text=s):
                self.assertEqual(core.unreadable_change(s)[1], "subjective",
                                 "「偷懒」不该被认成变化（在偷 撞进 偷懒 是撞过的）")

    def test_standard_events_are_never_caught(self) -> None:
        """这一刀最容易犯的错是把标准事件一起拒掉：「人员离开」本来就能设。"""
        for s in PASS:
            with self.subTest(text=s):
                self.assertEqual(core.unreadable_change(s), ("", ""))


class ChangeExitTest(unittest.TestCase):
    def test_the_sentence_quotes_the_users_own_words(self) -> None:
        sent, block = core.change_unsupported("货架上的物品被动了告诉我", "")
        self.assertIn("货架上的物品被动了", sent)
        self.assertIn("前后两帧", sent)
        self.assertEqual(block["options"], list(core.CHANGE_WAY_OUT),
                         "出路要结构化给出去，APP 侧不用切中文句子")
        self.assertNotIn("。最接近", sent.split("最接近")[0], "出路只在后半句出现一次")
        self.assertEqual(sent.count("人员出现"), 1, "同一份出路不能念两遍")

    def test_foreign_screen_names_the_way_out_in_its_own_writing(self) -> None:
        sent, block = core.change_unsupported("员工在偷懒", "en")
        self.assertIn("Person detected", sent)
        self.assertNotIn("人员出现", sent, "外语屏的出路那句不该掉回汉字")
        self.assertEqual(block["options"], list(core.SUBJECTIVE_WAY_OUT),
                         "点选回传仍是中文规范值")


class ChangeApiTest(_AlarmBase):
    """接口上真走这一刀：当场拒、一个标签都不存、可点替代带出去、不花模型。"""

    async def test_displacement_is_refused_with_a_pickable_way_out(self) -> None:
        chat = self.script_chat(_intent_json(focus_events=["货架物品被移动"]))
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "货架上的物品被动了告诉我", "wait_secs": 60,
            "session_id": "sess-chg-1"}))
        self.assertEqual(d.get("status"), "unsupported", d)
        cfg = d.get("config") or {}
        self.assertEqual(cfg.get("focus_events") or [], [],
                         "标签一旦存进去，后面每一刀都照它走")
        opts = ((d.get("clarify") or {}).get("options")
                or (d.get("alternatives") or {}).get("options") or [])
        self.assertIn("人员出现", opts, f"可点替代没带出去：{d}")
        # 接口一的响应里没有 usage 这格（记账在任务行上），所以直接数替身被打了几次
        self.assertEqual(chat.n, 0, "这一刀走在抽取之前，一次模型都不该打")

    async def test_standard_event_still_settable(self) -> None:
        """对照组：同一批里「车辆离开」这种标准事件不许被这一刀带走。"""
        self.script_chat(_intent_json(focus_events=["车辆离开"], mute_events=[]))
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "车辆离开就提醒我", "wait_secs": 60, "session_id": "sess-chg-2"}))
        self.assertNotEqual(d.get("status"), "unsupported", d)


if __name__ == "__main__":
    unittest.main(verbosity=2)
