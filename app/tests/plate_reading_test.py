# -*- coding: utf-8 -*-
"""车牌这一层（12-08 定案：一次调用做完，读牌那句 prompt 只在规则提到车牌时才拼）。

先纠一条我自己的错：车牌**不需要新增出参字段** —— 宏视 11-27 给的基础类别清单里
「车牌」本来就是一个 ``base``（``License``），所以读到的牌就是 ``targets`` 里
``base="车牌"`` 的一项，``label`` 是牌面原文。对宏视的形状零变化。

成本这一层是用数定的，不是拍的：同一帧加读牌实测多花 4~21 秒、token 约 +9%
（``prompt +36``、``completion +318``），所以那句 prompt 只在该用的时候拼。
"""
import os
import sys
import unittest

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from common import alarm_core as core  # noqa: E402


class PlatePromptGateTest(unittest.TestCase):
    def test_the_plate_line_only_appears_when_a_rule_asks_for_it(self) -> None:
        self.assertTrue(core.need_plates({"focus_events": ["陌生车牌进院提醒我"]}))
        self.assertTrue(core.need_plates({"focus_events": ["人员出现"],
                                          "mute_events": ["无牌车辆出现"]}))
        self.assertFalse(core.need_plates({"focus_events": ["人员出现", "车辆出现"]}))
        self.assertFalse(core.need_plates(None))

    def test_a_rule_in_object_form_still_counts(self) -> None:
        """规则是对象写法（带区域归属）时按 label 判 —— 拿 dict 比字符串永远不命中。"""
        self.assertTrue(core.need_plates(
            {"focus_events": [{"label": "车牌出现在门口", "regions": ["院子"]}],
             "mute_events": []}))

    def test_the_default_prompt_is_byte_for_byte_unchanged(self) -> None:
        """没配车牌的设备：感知正文与今天逐字节相同（两枚基线号因此不用换）。"""
        self.assertEqual(core._perceive_system(""), core._perceive_system("", None))
        self.assertNotIn("要看车牌", core._perceive_system(""))
        self.assertNotIn("要看车牌", core._perceive_system("en", {"focus_events": ["人员出现"]}))

    def test_the_plate_line_is_appended_after_the_body(self) -> None:
        cn = core._perceive_system("", {"focus_events": ["陌生车牌进院"]})
        self.assertTrue(cn.startswith(core._perceive_system("")))
        self.assertIn("base 填「车牌」", cn)
        self.assertIn("不要编", cn, "「不许编牌号」这句必须在：读不清时模型会补一个像的")
        en = core._perceive_system("en", {"focus_events": ["陌生车牌进院"]})
        self.assertIn("do NOT invent", en)
        self.assertNotIn("要看车牌", en, "英文那一屏不能夹进中文指令")


class PlateLabelTest(unittest.TestCase):
    def test_the_plate_text_is_squeezed_not_deleted(self) -> None:
        for raw, want in [(" 桂d jg627 ", "桂DJG627"), ("粤B·DX777", "粤BDX777"),
                          ("粤B DX 777", "粤BDX777")]:
            with self.subTest(raw=raw):
                self.assertEqual(core.plate_label_clean(raw), want)

    def test_text_that_is_not_a_plate_is_left_alone(self) -> None:
        """不像牌号的原样留着：删一个框比留一个长得怪的框更危险，宏视仍看得见那条目标。"""
        self.assertEqual(core.plate_label_clean("车牌见车上"), "车牌见车上")
        self.assertEqual(core.plate_label_clean(""), "")

    def test_validation_normalizes_a_plate_target_without_dropping_it(self) -> None:
        d = {"scene": "门口/入口", "detected_events": ["车辆出现"],
             "targets": [{"label": "粤b dx777", "base": "车牌",
                          "bbox": [0.6, 0.8, 0.74, 0.86], "confidence": 0.7}],
             "has_valuable_target": True, "summary": "s", "rationale": "r"}
        out = core.validate_perception(d)
        row = out["targets"][0]
        self.assertEqual(row["base"], "车牌")
        self.assertEqual(row["label"], "粤BDX777", row)


class PlateMatchTest(unittest.TestCase):
    def test_the_whole_string_is_compared_including_the_province(self) -> None:
        """口径定死：整串逐字比，省份算在内（12-08 他答「不算同一辆」）。"""
        self.assertTrue(core.plate_matches("桂D·JG627", ["桂DJG627"]))
        self.assertFalse(core.plate_matches("桂D·JG628", ["桂DJG627"]))
        self.assertFalse(core.plate_matches("桂A12345", ["京A12345"]),
                         "邻省同号不是同一辆车，忽略省份那种松口径已经删掉了")

    def test_the_only_difference_may_be_punctuation_or_case(self) -> None:
        self.assertTrue(core.plate_matches("桂A 12345", ["桂A·12345", "桂a12345"]))

    def test_an_empty_list_matches_nothing(self) -> None:
        """名单没到 = 不判归属：默认留空时一条都不算在名单里，也不因此多推少推。"""
        self.assertFalse(core.plate_matches("桂DJG627", []))
        self.assertFalse(core.plate_matches("桂DJG627", None))
        self.assertFalse(core.plate_matches("", ["桂DJG627"]))

    def test_there_is_no_loose_match_setting(self) -> None:
        """松口径不留设置格：一个只有一个取值的 select 是噪音，将来被打开就是事故。"""
        from common import settings
        self.assertNotIn("ALARM_PLATE_MATCH", settings.SPEC)
        self.assertNotIn("ALARM_PLATE_MATCH", settings.TENANT_KEYS)


if __name__ == "__main__":
    unittest.main()
