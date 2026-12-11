# -*- coding: utf-8 -*-
"""识别性优先那几条判据（12-11 他这句：「他的优先是图像大模型能识别，其他的规则都得让路」）。"""
import os
import sys
import unittest

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from common import alarm_core as core  # noqa: E402


class WatchFirstTest(unittest.TestCase):
    def _apply(self, question, opts, watch, value, lang="cn"):
        from api import intent as I
        return I._apply_watch(question, opts, watch, value, lang)

    def test_unwatchable_value_yields_to_a_watchable_option(self) -> None:
        """现值认不出、候选里有认得出的 → 推荐位让出去，并把这件事说破。"""
        q, opts = self._apply("原句", ["小孩写作业", "人员出现"],
                              {"人员出现": "人"}, "小孩写作业")
        self.assertIn("小孩写作业", q, q)
        self.assertIn("人员出现", q, q)
        self.assertNotEqual("原句", q, "现值认不出还照原样推荐 = 没把识别性当第一优先")
        self.assertEqual(["小孩写作业", "人员出现"], opts, "候选原样留着，让说破那句去解释")

    def test_nothing_watchable_falls_back_to_the_question(self) -> None:
        """一条都认不出 → 不推荐任何写法，退回那一问（宁可不给推荐）。"""
        q, opts = self._apply("原句", ["员工偷懒"], {"员工偷懒": "无"}, "员工偷懒")
        self.assertEqual([], opts, opts)
        self.assertNotEqual("原句", q, q)
        self.assertIn("说不出画面里能认出的对象", q, q)

    def test_watchable_value_is_left_alone(self) -> None:
        q, opts = self._apply("原句", ["明火出现"], {"烟雾出现": "烟雾", "明火出现": "火焰"},
                              "烟雾出现")
        self.assertEqual(("原句", ["明火出现"]), (q, opts))

    def test_missing_watch_does_not_rewrite(self) -> None:
        """这一层没参与（watch 为 None）时不许改屏上的句子。"""
        self.assertEqual(("原句", ["a"]), self._apply("原句", ["a"], None, "v"))

    def test_say_break_line_names_both_sides(self) -> None:
        """说破那句必须同时点出"认不出的那条"和"能认出的那条"，否则客户不知道换了什么。"""
        line = core.ui_text("slot_unwatchable", "cn", value="小孩写作业", alt="人员出现")
        self.assertIn("小孩写作业", line, line)
        self.assertIn("人员出现", line, line)
        self.assertTrue(core.ui_text("slot_none_watchable", "cn"), "没有这一句就没法收口")


class QuotedGateTest(unittest.TestCase):
    def test_explanatory_quoted_word_is_allowed(self) -> None:
        """「明火」这类解释性用词不是可存写法，别把它当成编造而回退整句。"""
        from common import alarm_say as say
        facts = {"said": "仓库里有烟出现提醒我", "value": "烟雾出现",
                 "options": ["明火出现"], "buttons": ["确定"]}
        self.assertTrue(say._ok("画面里能认出来的是「烟雾出现」，"
                                "要更稳一点可以按「明火」那种看得见的情况设。", facts))

    def test_invented_event_wording_still_blocked(self) -> None:
        from common import alarm_say as say
        facts = {"said": "仓库里有烟出现提醒我", "value": "烟雾出现",
                 "options": ["明火出现"], "buttons": ["确定"]}
        self.assertFalse(say._ok("这条我按「仓库进水出现」给您设上了。", facts))


if __name__ == "__main__":
    unittest.main(verbosity=2)
