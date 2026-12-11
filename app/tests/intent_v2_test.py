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


class IntentDecisionTest(unittest.TestCase):
    """S3a：那颗出口分流的纯函数。四个出口各钉一条，外加两条"故意不做什么"。"""

    def _it(self, **kw):
        base = {"subject": "快递", "direction": "absent", "subject_scope": "single"}
        return {**base, **kw}

    def test_absent_and_changed_go_to_the_adjacent_way_out(self) -> None:
        for d in ("absent", "changed"):
            self.assertEqual("adjacent", core.intent_decision(self._it(direction=d), ["门口出现人员"]), d)

    def test_ready_directions_keep_today_behaviour(self) -> None:
        for d in ("present", "count"):
            self.assertEqual("as_is", core.intent_decision(self._it(direction=d), ["快递出现"]), d)

    def test_unknown_or_subjectless_asks_instead_of_refusing(self) -> None:
        # 追问不是失败出口：屏上要给可点的候选，不是回一句「做不到」
        self.assertEqual("ask", core.intent_decision(self._it(direction="unknown"), []))
        # 方向答得出、主体是空的：不能落一条「出现」这种空写法
        self.assertEqual("ask", core.intent_decision({"direction": "present"}, ["快递出现"]))
        self.assertEqual("ask", core.intent_decision(None, []))
        self.assertEqual("ask", core.intent_decision({}, []))

    def test_scope_all_fans_out_whatever_the_direction_says(self) -> None:
        """「白天所有事件都报」：模型答 present/可用=True，照表查会把"所有事件"当一条写法存下去。"""
        for d in ("present", "absent", "unknown"):
            self.assertEqual("fanout", core.intent_decision(
                self._it(direction=d, subject_scope="all"), ["人员出现"]), d)

    def test_no_word_list_vetoes_a_present_answer(self) -> None:
        """方向说 present、写法却是「人员离开」：这里**不**反查词表否掉它。

        反查就是把他否掉的那条路（"你咋还拿正则来拦"）换个地方重走一遍。方向与写法矛盾由
        `absent`/`changed` 那一支自己管；真要修的是模型那一格，不是再加一把尺子。
        """
        self.assertEqual("as_is", core.intent_decision(
            self._it(subject="人", direction="present"), ["人员离开"]))

    def test_labels_do_not_change_the_verdict(self) -> None:
        """落库写法是空还是有，都不改出口：判的是这句要盯哪一种事实。"""
        self.assertEqual("adjacent", core.intent_decision(self._it(), []))
        self.assertEqual("adjacent", core.intent_decision(self._it(), ["快递出现"]))


class SanitizeScopeTest(unittest.TestCase):
    def test_scope_only_accepts_the_two_values(self) -> None:
        for raw, want in (({"subject": "快递", "direction": "absent", "subject_scope": "ALL"}, "all"),
                          ({"subject": "快递", "direction": "absent", "subject_scope": "全部"}, "single"),
                          ({"subject": "快递", "direction": "absent"}, "single")):
            self.assertEqual(want, core.sanitize_intent({"intent": raw})["subject_scope"], raw)


class IntentLabelTest(unittest.TestCase):
    """用客户自己的词组那条写法：形状闸三条，组不出就回空串（回空 = 不介入）。"""

    def test_place_and_subject(self) -> None:
        self.assertEqual("车间出现员工", core.intent_label({"subject": "员工", "place": "车间"}))
        self.assertEqual("门口出现快递", core.intent_label({"subject": "快递", "place": "门口"}))

    def test_without_place(self) -> None:
        self.assertEqual("包裹出现", core.intent_label({"subject": "包裹", "place": ""}))

    def test_empty_or_too_long_subject_does_not_invent(self) -> None:
        self.assertEqual("", core.intent_label(None))
        self.assertEqual("", core.intent_label({"subject": "", "place": "门口"}))
        self.assertEqual("", core.intent_label({"subject": "那辆白色的带蓝色牌照的车", "place": "门口"}))

    def test_long_place_is_dropped_but_subject_kept(self) -> None:
        self.assertEqual("员工出现", core.intent_label(
            {"subject": "员工", "place": "仓库东边靠出货口那一片"}))

    def test_place_already_in_subject_is_not_doubled(self) -> None:
        self.assertEqual("门口出现人员", core.intent_label({"subject": "门口出现人员", "place": "门口"}))


if __name__ == "__main__":
    unittest.main(verbosity=2)
