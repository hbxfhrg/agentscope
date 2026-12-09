# -*- coding: utf-8 -*-
"""客户对同一个对象明说"不要监控"：那条从关注里摘掉，并在确认屏说清（12-07 他拍）。

起因是客户在调试台上打的那句：「广场有人出现提醒我，14到19点，不要监控宠物，你直接去掉监控宠物」
—— 那一次回包把「宠物出现」同时写进关注与勿扰，屏上靠「同时写在关注与勿扰里 —— 命中关注时
勿扰不压提醒」那句兜着。他的判据是「明确不要就是移除，不然别人以为你程序有问题」。

总口径没动：同一帧两个都命中时仍是关注优先（那是接口二收到矛盾配置时的说法，
见 :func:`common.alarm_core.conflict_note` 那条测线）。这里只修配置侧的抽取错误。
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


class DropMutedFocusTest(unittest.TestCase):
    def test_the_object_the_user_said_no_to_leaves_the_watch_list(self) -> None:
        d = {"focus_events": ["宠物出现", "人员出现"], "mute_events": ["宠物出现"]}
        got, dropped = core.drop_conflicting_focus(d)
        self.assertEqual(got["focus_events"], ["人员出现"], got)
        self.assertEqual(dropped, ["宠物出现"])
        self.assertEqual(got["mute_events"], ["宠物出现"], "勿扰那份一个字不动")

    def test_object_form_rules_are_split_by_label(self) -> None:
        """规则是对象写法（带区域归属）时按 label 比 —— 拿 dict 去比字符串永远不相等。"""
        d = {"focus_events": [{"label": "宠物出现", "regions": ["院子"]}],
             "mute_events": ["宠物出现"]}
        got, dropped = core.drop_conflicting_focus(d)
        self.assertEqual(got["focus_events"], [])
        self.assertEqual(dropped, ["宠物出现"])

    def test_no_clash_changes_nothing(self) -> None:
        d = core.draft_default()
        d["focus_events"] = ["人员出现"]
        d["mute_events"] = ["宠物出现"]
        got, dropped = core.drop_conflicting_focus(d)
        self.assertEqual(got, d, "没有矛盾时草稿必须逐字节不变")
        self.assertEqual(dropped, [])

    def test_the_mark_never_leaves_the_house(self) -> None:
        d = dict(core.draft_default(), conflict_dropped=["宠物出现"])
        self.assertNotIn("conflict_dropped", core.outward_config(d))
        self.assertNotIn("conflict_dropped", core._prompt_draft(d))


class DropMutedFocusApiTest(_AlarmBase):
    async def test_the_said_no_is_not_left_in_focus(self) -> None:
        """模型把「宠物出现」同时塞进两栏时：配置交出来只剩勿扰，确认屏说清这一跳。"""
        self.script_chat(_intent_json(focus_events=["人员出现", "宠物出现"],
                                      mute_events=["宠物出现"],
                                      time_range={"start": "14:00", "end": "19:00"}))
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "广场有人出现提醒我，14到19点，不要监控宠物",
            "wait_secs": 60, "session_id": "sess-clash-1"}))
        cfg = d.get("config") or {}
        self.assertNotIn("宠物出现", cfg.get("focus_events") or [],
                         f"客户明说不要监控，它还留在关注里：{cfg}")
        self.assertIn("宠物出现", cfg.get("mute_events") or [], cfg)
        self.assertIn("已从「重点关注」里去掉", str(d.get("note") or ""),
                      f"摘掉了却不吭声：{d.get('note')}")
        # 旧的"两边都写着"那句在对话里不该再出现（那句是给接口二那种矛盾配置留的）
        self.assertNotIn("同时写在关注与勿扰里", str(d.get("note") or "")
                         + str(d.get("reply") or ""), d)

    async def test_the_foreign_screen_says_the_same_thing(self) -> None:
        """外语那一屏也要说出来：note 的两版同源，不能中文有、那一屏没有。"""
        self.script_chat(_intent_json(focus_events=["person appearing", "宠物出现"],
                                      mute_events=["宠物出现"]))
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "alert me when someone appears, do not monitor pets",
            "wait_secs": 60, "session_id": "sess-clash-2", "lang": "en"}))
        disp = str(d.get("note_display") or "")
        self.assertIn("removed from the events to watch", disp, d)


if __name__ == "__main__":
    unittest.main()
