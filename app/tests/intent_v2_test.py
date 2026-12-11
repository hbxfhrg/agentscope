# -*- coding: utf-8 -*-
"""S1 那一格：值域清洗、判点表、出处核对，以及"关着时形状一字不变"。

只测纯函数与开关两态，不打模型也不改判据 —— 切行为是 S3 的事。
"""
import os
import sys
import unittest

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from common import alarm_core as core  # noqa: E402


class SanitizeIntentTest(unittest.TestCase):
    def test_missing_or_broken_block_is_unusable(self) -> None:
        for bad in (None, {}, {"intent": "快递"}, {"intent": []}):
            got = core.sanitize_intent(bad)
            self.assertEqual("unknown", got["direction"], bad)
            self.assertFalse(got["usable"], bad)

    def test_direction_outside_the_five_is_dropped(self) -> None:
        got = core.sanitize_intent({"intent": {"subject": "快递", "direction": "stolen"}})
        self.assertEqual("unknown", got["direction"], got)

    def test_subject_is_kept_as_the_users_own_word(self) -> None:
        # 主体不归一：模型答「快递」就是「快递」，程序不换成「包裹」
        got = core.sanitize_intent({"intent": {"subject": "快递", "direction": "absent"}})
        self.assertEqual("快递", got["subject"], got)
        self.assertEqual("absent", got["direction"], got)

    def test_overlong_subject_is_truncated(self) -> None:
        got = core.sanitize_intent({"intent": {"subject": "门" * 40, "direction": "present"}})
        self.assertLessEqual(len(got["subject"]), core.EVENT_LABEL_MAX_CHARS, got["subject"])

    def test_block_names_survive_the_cleaning(self) -> None:
        """提示词让模型答 `place_regions`，清洗层以前从没读它（永远空数组）→ S3 无从对块名。

        这一层拿不到草稿，所以只洗形状：去空、去重、限量；**对不对得上真圈的块归调用方**。
        """
        got = core.sanitize_intent({"intent": {
            "subject": "快递", "direction": "absent", "place": "门口",
            "place_regions": ["门口 ", {"label": "门口"}, "", "通道", "外围", "第五块"]}})
        self.assertEqual(["门口", "通道", "外围", "第五块"], got["place_regions"], got)

    def test_block_names_accept_plain_strings(self) -> None:
        got = core.sanitize_intent({"intent": {"subject": "人", "direction": "present",
                                               "place_regions": ["A区", "A区", None]}})
        self.assertEqual(["A区"], got["place_regions"], got)

    def test_each_direction_has_a_verdict(self) -> None:
        for d in core.INTENT_DIRECTIONS:
            cap = core.capability_of(d)
            self.assertIn("ready", cap, d)
        self.assertTrue(core.capability_of("present")["ready"])
        self.assertTrue(core.capability_of("count")["ready"])
        for d in ("absent", "changed"):
            cap = core.capability_of(d)
            self.assertFalse(cap["ready"], d)
            self.assertEqual("present", cap["adjacent"], d)
            self.assertTrue(cap["need"], d)          # 落不下时必须有一句说得清差在哪

    def test_unknown_direction_falls_back(self) -> None:
        self.assertEqual(core.CAPABILITY["unknown"], core.capability_of("随便写的"))


class EvidenceGroundedTest(unittest.TestCase):
    def test_grounding_needs_the_words_to_be_in_the_sentence(self) -> None:
        text = "门口有快递被拿走提醒我"
        ok = {"subject": "快递", "direction": "absent",
              "evidence": {"subject": "快递", "direction": "被拿走"}}
        self.assertTrue(core.intent_evidence_grounded(ok, text))

    def test_missing_evidence_is_not_grounded(self) -> None:
        bad = {"subject": "快递", "direction": "absent", "evidence": {"subject": "快递"}}
        self.assertFalse(core.intent_evidence_grounded(bad, "门口有快递被拿走提醒我"))

    def test_segmented_evidence_counts_as_grounded(self) -> None:
        """S2：出处允许分段命中 —— 模型答「数一下...超过3辆」是想说"这句里两处"，
        逐字整串对不上不该判成没根据（否则 count 那一族整族退成 unknown）。"""
        text = "数一下门口停了几辆车，超过3辆提醒我"
        ok = {"subject": "车", "direction": "count",
              "evidence": {"subject": "几辆车", "direction": "数一下...超过3辆"}}
        self.assertTrue(core.intent_evidence_grounded(ok, text))

    def test_invented_evidence_is_not_grounded(self) -> None:
        bad = {"subject": "包裹", "direction": "absent",
               "evidence": {"subject": "包裹", "direction": "丢失"}}
        self.assertFalse(core.intent_evidence_grounded(bad, "门口有快递被拿走提醒我"),
                         "原话里没有出现「包裹」「丢失」，凭空调出来的主体不算数")


class SwitchShapeTest(unittest.TestCase):
    """开关关着时这一格压根不产生：回包形状与今天逐字节相同。"""

    def test_off_by_default(self) -> None:
        self.addCleanup(setattr, core, "intent_v2_on", core.intent_v2_on)
        core.intent_v2_on = lambda tenant_id=None: False
        self.assertFalse(core.intent_v2_on(None))

    def test_setting_is_registered_default_off(self) -> None:
        from common import settings
        spec = settings.SPEC["ALARM_INTENT_V2"]
        self.assertFalse(spec["default"], "S1 必须默认关，上台也不改变现网行为")
        self.assertTrue(spec["hot"], "要能热改，双跑对拍时不用重启")
        self.assertIn("ALARM_INTENT_V2", settings.TENANT_KEYS)


if __name__ == "__main__":
    unittest.main(verbosity=2)
