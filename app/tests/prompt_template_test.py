# -*- coding: utf-8 -*-
"""整份模板那层的单测：槽位、推导、渲染、字面化记账、转义。

这一层要守的只有一件事：**没存过模板时，输出和逐段拼装逐字节相同**。流程侧那份
等价性由 ``prompt_config_test`` 和探针去比，这里管的是机制本身 —— 条件块的分隔符
为什么能自己吞掉、``format_map`` 为什么不炸、字面化为什么数得出来。写不出这些用例，
下一层（别的流程接进来）就只能靠人肉对正文。
"""
import os
import sys
import unittest

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from common import prompt_template as pt  # noqa: E402


class SlotsTest(unittest.TestCase):
    def test_slots_in_keeps_first_seen_order_and_dedupes(self):
        self.assertEqual(pt.slots_in("{b}\n{a}\n{b}"), ["b", "a"])

    def test_slots_in_ignores_business_variables(self):
        """中文变量名不是槽位：那是 flow_params 那一层先填的东西，形状也不许撞。"""
        self.assertEqual(pt.slots_in("{品牌名} 和 {a1}"), ["a1"])

    def test_slots_in_ignores_json_examples(self):
        self.assertEqual(pt.slots_in('输出 {"id": "1672"}'), [])


class DeriveTest(unittest.TestCase):
    def test_blocks_become_slots_joined_by_sep(self):
        blocks = [{"slot": "a"}, {"slot": "b"}]
        self.assertEqual(pt.derive(blocks, sep="\n\n"), "{a}\n\n{b}")

    def test_conditional_block_does_not_take_a_separator(self):
        """条件块把分隔符带在值里：不适用时整段消失，不留空行。"""
        blocks = [{"slot": "a"}, {"slot": "c", "conditional": True}, {"slot": "b"}]
        self.assertEqual(pt.derive(blocks), "{a}{c}\n\n{b}")

    def test_tail_reproduces_messages_that_end_with_a_newline(self):
        self.assertEqual(pt.derive([{"slot": "a"}], tail="\n"), "{a}\n")


class RenderTest(unittest.TestCase):
    def test_conditional_value_carries_its_own_separator(self):
        tpl = pt.derive([{"slot": "a"}, {"slot": "c", "conditional": True}, {"slot": "b"}])
        filled = {"a": "A", "b": "B", "c": "\n\nC"}
        self.assertEqual(pt.render(tpl, filled), "A\n\nC\n\nB")
        self.assertEqual(pt.render(tpl, {**filled, "c": ""}), "A\n\nB")

    def test_unknown_slot_is_left_literal_instead_of_raising(self):
        """另一个进程刚删了某个块：这次调用的钱已经付了，不能因为渲染悬空就炸任务。"""
        self.assertEqual(pt.render("{a} {gone}", {"a": "A"}), "A {gone}")

    def test_empty_template_renders_empty(self):
        self.assertEqual(pt.render("", {"a": "A"}), "")

    def test_literal_braces_in_the_template_must_be_doubled(self):
        """红线、输出契约这些块里本来就写着字面 JSON —— 把它们**贴进模板正文**时必须转义。"""
        literal = '输出 {"id": "1672"}'
        self.assertEqual(pt.render("格式：" + pt.escape(literal), {}), f"格式：{literal}")

    def test_slot_values_are_inserted_verbatim(self):
        """填进槽位的值不再过一遍 format：值里的花括号原样出现，所以取值方不必转义。

        这一条区分了两种「往模板里放文字」：模板正文要转义，槽位的值不要。页面上的
        「展开成文字」走的是前者，程序填内容走的是后者。
        """
        self.assertEqual(pt.render("{b}", {"b": '输出 {"id": "1672"}'}),
                         '输出 {"id": "1672"}')


class DroppedTest(unittest.TestCase):
    def test_reports_only_the_slots_that_disappeared(self):
        default = pt.derive([{"slot": "persona"}, {"slot": "red_lines"}, {"slot": "out"}])
        saved = "{persona}\n\n只按字面判。\n\n{out}"
        self.assertEqual(pt.dropped(saved, default), ["red_lines"])

    def test_reordering_is_not_dropping(self):
        default = pt.derive([{"slot": "a"}, {"slot": "b"}])
        self.assertEqual(pt.dropped("{b}\n\n{a}", default), [])

    def test_a_default_template_drops_nothing(self):
        default = pt.derive([{"slot": "a"}, {"slot": "b", "conditional": True}])
        self.assertEqual(pt.dropped(default, default), [])


class EscapeTest(unittest.TestCase):
    def test_escape_is_idempotent_on_plain_text(self):
        self.assertEqual(pt.escape("没有花括号"), "没有花括号")

    def test_escape_handles_empty(self):
        self.assertEqual(pt.escape(None), "")


if __name__ == "__main__":
    unittest.main()
