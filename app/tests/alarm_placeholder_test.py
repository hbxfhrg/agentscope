# -*- coding: utf-8 -*-
"""对客文本里的我方内部记法：出口清洗 + 提示词禁止，两道防线各自的自测。

跑法::

    NO_PROXY= no_proxy= python app/tests/alarm_placeholder_test.py

出处是 11-25 那次：在宏视 ECS 上查别的事，撞见四条真回包的建议句写着 ``[[住址#1]]``、
``[[住址#1]]人员出现``。把语料表、任务表、提示词模板全扫了一遍 —— 历史输入里 ``[[``
出现 **0 次**，也就是说这不是上游带进来的，是模型自己抄的写法：``[[{标签}#{序号}]]``
是我们 PIA 那条链的去标识约定（:mod:`common.pia.pii`），那边有保险箱能还原，
告警链路根本没有，于是客户屏幕上就剩下一个还原不了的方括号。

他当场定的口径是两句：「出口清洗……保证剔完句子还读得通」和「提示词补一条……
少触发比多清洗好，但不能只靠它」，并明确「这两道我觉得都该做」。所以这一份钉的是：

1. **清洗真的去掉**：四条真句子（原样抄自 ECS 回包）里没有 ``[[`` 残留；
2. **剔完还读得通**：不许留空引号 ``“”``、孤立连接词（``建议改为或``）、叠标点（``。。``）、
   也不许把有内容的半句一起摘掉（``例如晚上8点后`` 那种不属于残迹）；
3. **不该动的逐字节不动**：一批正常对客文案原样通过，且幂等 —— 只写「该去的去掉了」
   会放过「逢句子就改写」的实现，那正是排障时看不懂的来源；
4. **两道防线各在自己那一层**：正文里那一句在两条链路的 system 里都在（同一个常量拼的，
   所以断言「两处逐字相同」）；
5. **开关按流程生效**：接口二那三个出口（直调 / 回调 / 查询）走同一份声明，洗；
   标签提取和 PIA 那两条带同样形状但是**合法契约字段**，不洗。
"""
import os
import sys
import unittest
from pathlib import Path

_APP_ROOT = str(Path(__file__).resolve().parents[1])
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from common import alarm_core as ac            # noqa: E402
from common import alarm_prompts as ap         # noqa: E402
from common import outward                     # noqa: E402

# 四条真回包（11-25，宏视 ECS 上按 event_id 查回来的原句，只把外层引号统一成中文引号）
REAL_LEAKS = [
    ('“人员聚集”要求同一时刻多人成团，静帧判不准人数；建议改为"[[住址#1]]人员出现"'
     '或"[[住址#1]]人员聚集"。'),
    '“车辆进入”这类要判运动方向与归属，静帧给不出；可把需求改为"[[住址#1]]里有人出现时通知我"。',
    '判不了连续过程；例如"人员出现""[[住址#1]]"或"人员在门口停留"。',
    '“货物倒塌”我们认，但“[[包裹#2]]”这一格没有画面依据。',
]


def _readable(out: str) -> str:
    """一句清洗完的话还得读得通 —— 这几条是「剔干净但剔坏了」的形状。"""
    if "[[" in out or "]]" in out:
        return "还留着双方括号"
    if "“”" in out or '""' in out or "‘’" in out:
        return "留了空引号"
    if out.rstrip().endswith(("改为", "例如", "比如", "可改成", "或", "和", "、", "，")):
        return "半句悬空在引导词/连接词上"
    if "或。" in out or "或，" in out or "、或" in out:
        return "孤立连接词没收"
    for pair in ("。。", "，。", "、。", "；。", "。；"):
        if pair in out:
            return f"叠标点 {pair}"
    return ""


class DeplaceholderTest(unittest.TestCase):
    def test_each_real_leak_loses_the_brackets_and_still_reads(self):
        for src in REAL_LEAKS:
            out = ac.deplaceholder(src)
            self.assertEqual(_readable(out), "", f"没读通：{out}  ← {src}")
            self.assertNotEqual(out, src, "真句子里的占位符没被处理")

    def test_a_clause_that_only_points_at_the_placeholder_is_dropped_whole(self):
        """``；建议改为“[[…]]人员出现”`` 摘完项要留得下前半句，也不能留下引导词尾巴。"""
        src = '“人员聚集”判不准人数；建议改为"[[住址#1]]人员出现"。'
        self.assertEqual(ac.deplaceholder(src),
                         '“人员聚集”判不准人数；建议改为"该区域人员出现"。')

    def test_placeholder_inside_a_sentence_becomes_a_word_not_a_hole(self):
        src = '可把需求改为"[[住址#1]]里有人出现时通知我"。'
        self.assertEqual(ac.deplaceholder(src), '可把需求改为"该区域里有人出现时通知我"。')

    def test_shell_only_item_loses_the_item_and_keeps_the_conjunction(self):
        """中间那一项是空壳：摘掉项，「或」得留给后面那项，否则并列关系就断了。"""
        src = '例如"人员出现""[[住址#1]]"或"人员在门口停留"。'
        self.assertEqual(ac.deplaceholder(src), '例如"人员出现"或"人员在门口停留"。')

    def test_when_every_suggested_item_is_a_shell_the_clause_disappears(self):
        src = '“人员聚集”判不准人数；建议改为"[[住址#1]]"或"[[包裹#2]]"。'
        self.assertEqual(ac.deplaceholder(src), '“人员聚集”判不准人数。')

    def test_an_english_sentence_gets_the_english_word(self):
        """替换词跟着句子本身的语种，不是跟着 ``lang`` 入参 —— 模型爱用什么写就用什么填。"""
        src = ('A still frame cannot confirm "[[person#1]]" is present; '
               'consider "[[person#1]] person appearing" instead.')
        out = ac.deplaceholder(src)
        self.assertNotIn("该区域", out, "英文句子里塞了中文替换词")
        self.assertIn("the area", out)
        self.assertEqual(_readable(out.replace("“", '"').replace("”", '"')), "")

    def test_ordinary_customer_text_passes_through_byte_for_byte(self):
        for text_ in (
            '“人员聚集”要求同一时刻多人成团，静帧判不准人数；建议改为"人员出现"。',
            '已设置：院内有人出现时提醒您，时间段 18:00~23:00。',
            '缺少必要字段 text（自然语言输入）',
            'model_tier 只能是 high / mid / low（三档对照表在设置中心），实为 ultra',
            "The frame shows a person near the door, bbox [0.21, 0.44, 0.35, 0.92].",
            "",
        ):
            self.assertEqual(ac.deplaceholder(text_), text_)

    def test_running_it_twice_changes_nothing(self):
        """两个收口点可能叠着调（清洗过的文案再进一次出口），第二次不许改形。"""
        for src in REAL_LEAKS:
            once = ac.deplaceholder(src)
            self.assertEqual(ac.deplaceholder(once), once)

    def test_a_bracket_that_is_not_a_placeholder_is_left_alone(self):
        """坐标、数组这些写法里也有方括号，但不是占位符，不能碰。"""
        self.assertEqual(ac.deplaceholder("bbox=[0.2,0.4,0.3,0.9]"),
                         "bbox=[0.2,0.4,0.3,0.9]")
        self.assertEqual(ac.deplaceholder("targets 为空数组 []"), "targets 为空数组 []")

    def test_overlong_inside_is_not_treated_as_a_placeholder(self):
        """真占位符是「标签#序号」那种短段；正文里一段超长方括号是用户原文，不裁。"""
        src = "[" + "注" * 40 + "]"
        self.assertEqual(ac.deplaceholder(src), src)


class ScrubOutwardTest(unittest.TestCase):
    def test_every_string_at_any_depth_is_cleaned(self):
        data = {
            "summary": "看到 [[住址#1]] 有人",
            "targets": [{"label": "人员出现"}, {"label": "行人", "note": "[[人员#2]]"}],
            "display": {"scene": "院子", "events": ["[[包裹#3]]"]},
            "time_in_range": True,
            "image_width": 3840,
            "region_check": None,
        }
        out = ac.scrub_outward(data)
        self.assertEqual(out["summary"], "看到 该区域 有人")
        self.assertEqual(out["targets"][1]["note"], "该区域")
        self.assertEqual(out["display"]["events"], ["该区域"])
        self.assertIs(out["time_in_range"], True)
        self.assertEqual(out["image_width"], 3840)
        self.assertIsNone(out["region_check"])

    def test_keys_and_shape_are_untouched(self):
        src = {"[[怪键]]": 1, "a": [2, 3]}
        self.assertEqual(sorted(ac.scrub_outward(src)), ["[[怪键]]", "a"])

    def test_a_payload_without_brackets_is_identical(self):
        src = {"focus_hit": ["人员经过"], "code": "SUCCESS", "usage": {"llm_calls": 1}}
        self.assertEqual(ac.scrub_outward(src), src)


class OutwardGateTest(unittest.IsolatedAsyncioTestCase):
    """清洗开关按流程声明：接口二洗，标签提取与 PIA 不洗。"""

    def test_recognize_declares_it_and_the_three_exits_all_scrub(self):
        self.assertTrue(outward.declaration("alarm_recognize")["clean_placeholders"])
        ctx = {"receive_alarm": {"x": 1},
               "match_rules": {"rationale": "画面里有 [[住址#1]]",
                               "targets": [{"label": "人员出现"}]}}
        self.assertEqual(outward.from_ctx("alarm_recognize", ctx)["rationale"],
                         "画面里有 该区域")

    async def test_public_result_scrubs_for_recognize_only(self):
        """回调与按 event_id 查询都走这一层，所以一处声明管三个出口。"""
        class Row:
            task_id = "t1"
            flow_type = "alarm_recognize"
            result = {"steps": {"match_rules": {"summary": "有 [[人员#1]]"}}}

        self.assertEqual((await outward.public_result(Row()))["summary"], "有 该区域")

        # 换成正经声明了 ``assemble_result`` 的标签提取：那里的 [[…]] 是契约字段
        Row.flow_type = "tag_extract"
        Row.result = {"steps": {"assemble_result": {"summary_tags": {"住址": "[[住址#1]]"}}}}
        self.assertEqual((await outward.public_result(Row()))["summary_tags"],
                         {"住址": "[[住址#1]]"},
                         "标签提取的去标识写法是合法契约字段，不能在这道关被改掉")

    def test_flows_without_the_flag_keep_their_bytes(self):
        ctx = {"assemble_result": {"summary_tags": {"住址": "[[住址#1]]"}}}
        self.assertEqual(outward.from_ctx("tag_extract", ctx)["summary_tags"],
                         {"住址": "[[住址#1]]"})


class PromptProhibitionTest(unittest.TestCase):
    """第二道防线：正文里那条禁止句 —— 少触发比多清洗好。"""

    def test_both_chains_carry_the_same_sentence(self):
        rule = ap.NO_PLACEHOLDER_RULE
        self.assertIn(rule, ap.PERCEIVE_SYSTEM)
        self.assertIn(rule, ap.INTENT_SYSTEM)
        self.assertIn(rule, ac._perceive_system())
        self.assertIn(rule, ac._intent_system(None, None))

    def test_the_rule_names_the_shape_it_forbids(self):
        self.assertIn("[[", ap.NO_PLACEHOLDER_RULE)
        # 句子本身不许带花括号：两段正文都走 {槽位} 展开，带了就被当成槽位名
        self.assertNotIn("{", ap.NO_PLACEHOLDER_RULE)

    def test_the_rule_is_part_of_the_editable_default_body(self):
        """段清单里的默认值就是模型吃到的那份，业务在编排台上改正文时看得见这一句。"""
        self.assertEqual(ap.default_body(ap.FLOW_RECOGNIZE, ap.NODE_PERCEIVE, "system"),
                         ap.PERCEIVE_SYSTEM)
        # B-2：understand 节点的默认正文是**段2**（不含第 10 条 intent 格），
        # 段1 在 semantic 节点上 —— 两段的默认值都得是业务在编排台上看得见的那份
        self.assertEqual(ap.default_body(ap.FLOW_CONFIG, ap.NODE_UNDERSTAND, "system"),
                         ap.config_system())
        self.assertEqual(ap.default_body(ap.FLOW_CONFIG, ap.NODE_SEMANTIC, "system"),
                         ap.semantic_system())


class MarkdownLeakTest(unittest.TestCase):
    """提示词里写惯的加粗（``**词**``）漏进对客句子，客户读到的就是星号。

    12-13 发完 ECS 在机器上真打一句照出来的：屏上回「要确认它**变了没有**得对比前后两张画面」。
    文案那处已改，这里补的是**出口那道网**：以后哪一句带星号，出口一律摘掉，不再靠人逐句看。
    """

    def test_bold_marks_are_stripped_at_the_outward_gate(self):
        self.assertEqual("要确认它变了没有", ac.scrub_outward("要确认它**变了没有**"))

    def test_single_asterisks_and_normal_text_are_untouched(self):
        for text in ("门口出现人员", "a*b*c", "至少 3 个*"):
            with self.subTest(text=text):
                self.assertEqual(text, ac.scrub_outward(text))

    def test_the_screen_sentence_itself_carries_no_marks(self):
        """那一屏的正文里本来就不该有星号（网是兜底，不是让文案随便写）。"""
        self.assertNotIn("**", ac.ui_text("change_no_way_out", "cn", word="被拿走"))
        self.assertNotIn("**", ac.ui_text("misread_absent", "cn"))



if __name__ == "__main__":
    unittest.main(verbosity=2)
