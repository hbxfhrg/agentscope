# -*- coding: utf-8 -*-
"""S1 轴测线矩阵：subject_kind × observability → 该不该挂降级句 / 用哪个模板。

钉四条硬规则（业务稿 §话术）：
  贴对象（键是对象类型，不是句子里有没有某个中文词）
  不矛盾（照原词/开合/物品在场的可见状态一律不挂「是个过程，看不出来」）
  不跨域（direct → 不给 process/姿态模板）
  process 只在真派生出新字时挂（摔倒→倒地、被拿走→不在、剐蹭、被遮挡）
纯函数、不打模型；流程级落点在 intent_v2_flow_test。
"""
import os
import sys
import unittest

_APP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP not in sys.path:
    sys.path.insert(0, _APP)

from common import alarm_core as core  # noqa: E402


def _intent(base, direction, subject, clue="", openable=False):
    return {"subject": subject, "subject_base": base, "direction": direction,
            "openable": openable, "evidence": {"subject": subject, "direction": clue}}


class SubjectKindTest(unittest.TestCase):
    def test_base_maps_to_kind(self):
        cases = {"人": "person", "车": "vehicle", "车牌": "vehicle", "宠": "animal",
                 "包裹": "object", "火焰": "scene", "烟雾": "scene", "无": "unknown", "": "unknown"}
        for base, want in cases.items():
            self.assertEqual(want, core.subject_kind(_intent(base, "present", "X")), base)


class ObservabilityMatrixTest(unittest.TestCase):
    # (说明, intent, 客户原句, 落下的写法, 期望档)
    ROWS = [
        ("货物倒塌·照原词落状态", _intent("包裹", "changed", "货物", "倒塌了"), "货物倒塌了提醒", "货物倒塌", "direct"),
        ("消防栓·照原词落被挡住", _intent("无", "changed", "消防栓", "被东西挡住了"), "消防栓被东西挡住了提醒我", "消防栓被挡住", "direct"),
        ("消防栓·漂成同义词遮挡", _intent("无", "changed", "消防栓", "被东西挡住了"), "消防栓被东西挡住了提醒我", "消防栓被遮挡", "process"),
        ("卷帘门·开合状态", _intent("无", "changed", "卷帘门", "开启", openable=True), "卷帘门开启报警", "卷帘门开启", "direct"),
        ("老人摔倒·真两帧派生倒地", _intent("人", "changed", "老人", "摔倒"), "老人摔倒提醒我", "老人倒地", "process"),
        ("快递被拿走→不在", _intent("包裹", "absent", "快递", "被拿走"), "门口有快递被拿走提醒我", "快递不在", "process"),
        ("车被剐蹭", _intent("车", "changed", "车", "被剐蹭"), "车被剐蹭了通知我", "车辆被剐蹭", "process"),
        ("增氧机停→停止运转", _intent("无", "changed", "增氧机", "停了"), "增氧机停了告诉我", "增氧机停止运转", "process"),
        ("门口有人·可见在场", _intent("人", "present", "人", "出现"), "门口有人时提醒我", "人员出现", "inferred"),
        ("有车辆出现·在场直接看得见", _intent("车", "present", "车", "出现"), "有车开进来提醒我", "车辆出现", "direct"),
        ("陌生人出现·身份推", _intent("人", "present", "人", "出现"), "陌生人出现在门口", "人员出现", "inferred"),
    ]

    def test_observability_per_case(self):
        for label, it, text, landed, want in self.ROWS:
            self.assertEqual(want, core.observability(it, text, landed), label)

    def test_downgrade_only_on_process(self):
        """不矛盾 + 不跨域：direct/inferred 一律不给 change_downgrade；process 才给。"""
        for label, it, text, landed, want in self.ROWS:
            tid = core.note_template_id(it, text, landed)
            if want in ("direct", "inferred"):
                self.assertNotEqual("change_downgrade", tid, f"{label}: 可见状态/推断不该挂过程句")
            elif want == "process":
                self.assertEqual("change_downgrade", tid, f"{label}: 真降级应挂结果态那句")

    def test_kind_keyed_not_word_keyed(self):
        """贴对象：同样 direction=changed，物品在场 vs 人摔倒，走的模板不同（靠 kind/base，不靠句中词）。"""
        obj = core.note_template_id(_intent("包裹", "present", "货物", "在"), "货物在", "货物在场")
        per = core.note_template_id(_intent("人", "changed", "老人", "摔倒"), "老人摔倒", "老人倒地")
        self.assertEqual("", obj)                 # 物品在场 direct → 不挂
        self.assertEqual("change_downgrade", per)  # 人摔倒 process → 挂


class SayConfirmShapeTest(unittest.TestCase):
    """S2 正常确认气泡三段式（函数已落、接线待 localize）：口吻齐、无"最接近"、无"默认全天"。"""

    def test_zh_three_part_no_overclaim(self):
        d = {"focus_events": ["人员进入"], "mute_events": ["宠物出现"], "time_ranges": []}
        s = core.say_confirm(d, "")
        self.assertIn("根据您的描述", s)
        self.assertIn("人员进入", s)
        self.assertIn("确认并保存", s)
        self.assertNotIn("最接近", s)                 # 正常命中不硬说"最接近"
        self.assertNotIn("默认", s)                   # 默认全天交给时间格，不写进话术
        self.assertNotIn("提醒您", s)                 # 无承诺口气

    def test_en_same_tone(self):
        s = core.say_confirm({"focus_events": ["人员进入"]}, "en")
        self.assertIn("Based on what you described", s)
        self.assertIn("Confirm & save", s)
        self.assertNotIn("closest", s.lower())

    def test_empty_focus_falls_back_not_blank(self):
        # 纯勿扰/无 focus：气泡不能空，退回结构化回显（含"勿扰"/"设置为"）
        s = core.say_confirm({"focus_events": [], "mute_events": ["宠物出现"]}, "")
        self.assertTrue(s.strip(), "不能是空气泡")
        self.assertIn("勿扰", s)


class SayPendingTest(unittest.TestCase):
    """收口：确认屏只出**一条**三段式——降级=带差异说明，正常=say_confirm。"""

    def test_downgrade_shows_difference_line_not_normal(self):
        d = {"focus_events": ["老人倒地"], "change_said": "摔倒", "time_ranges": []}
        s = core.say_pending(d, "")
        self.assertIn("有些出入", s)          # 带差异说明那条
        self.assertIn("暂时按", s)
        self.assertNotIn("根据您的描述", s)   # 不再叠正常确认那条
        self.assertNotIn("提醒您", s)
        self.assertNotIn("一张画面看不出来", s)

    def test_normal_uses_say_confirm(self):
        d = {"focus_events": ["人员出现"], "time_ranges": []}   # 无 change_said
        s = core.say_pending(d, "")
        self.assertIn("根据您的描述", s)
        self.assertNotIn("有些出入", s)

    def test_single_three_part_not_two(self):
        # 降级只出一条三段式：带差异、且不叠正常那条（"根据您的描述"不出现）
        d = {"focus_events": ["增氧机停止运转"], "change_said": "停了", "time_ranges": []}
        s = core.say_pending(d, "")
        self.assertIn("有些出入", s)
        self.assertNotIn("根据您的描述", s)

    def test_direct_known_object_no_false_caveat(self):
        d = {"focus_events": ["货物倒塌"], "_subject_kind": "object", "_observability": "direct",
             "time_ranges": []}
        self.assertEqual("", core.caveat_for_draft(d, "", "货物倒塌了提醒", None))

    def test_inferred_new_object_covered_without_word_table(self):
        # 蜗牛不在 CAVEAT_EVENTS 名单；模型把它标进 inferred → 靠轴/模型给贴对象话术，不补词表行
        self.assertNotIn("蜗牛", core.caveat_events())
        d = {"focus_events": ["蜗牛出现"], "_subject_kind": "animal",
             "_observability": "inferred", "time_ranges": []}
        out = core.caveat_for_draft(d, "", "蜗牛爬过来提醒我", ["蜗牛出现"])
        self.assertIn("蜗牛", out)
        self.assertIn("可能看错", out)
        # 这条不该被记成词表债（是靠模型 inferred，不是中文名单命中）
        self.assertEqual(0, core.LEGACY_FALLBACKS.get("caveat_word_table_probe", 0))

    def test_known_kind_word_table_hit_counted_as_debt(self):
        before = core.LEGACY_FALLBACKS.get("caveat_word_table", 0)
        d = {"focus_events": ["人员聚集"], "_subject_kind": "person", "_observability": "inferred",
             "time_ranges": []}
        core.caveat_for_draft(d, "", "有人聚集提醒我", None)
        self.assertGreater(core.LEGACY_FALLBACKS.get("caveat_word_table", 0), before,
                           "已知对象仍因中文名单命中→应记一次可收的债")


class WordTableRatchetTest(unittest.TestCase):
    """棘轮：固定已知对象样本，统计仍靠中文名单挂话术的条数；只降不升。"""

    LIMIT = 4   # 基线（12-14 实测）：样本里 4 条已知对象仍靠 caveat_matched 命中挂话术——S4 后续要把它们改走轴、只降不升
    SAMPLES = [
        ("人员聚集", "person", "有人聚集提醒我"),
        ("深夜有人徘徊", "person", "深夜有人在门外徘徊提醒我"),
        ("多人出现", "person", "门口出现多人提醒我"),
        ("儿童独自", "person", "孩子一个人在客厅提醒我"),
    ]

    def test_word_table_reliance_does_not_grow(self):
        core.LEGACY_FALLBACKS["caveat_word_table"] = 0
        for label, kind, text in self.SAMPLES:
            d = {"focus_events": [label], "_subject_kind": kind, "_observability": "inferred",
                 "time_ranges": []}
            core.caveat_for_draft(d, "", text, None)
        total = core.LEGACY_FALLBACKS.get("caveat_word_table", 0)
        self.assertLessEqual(total, self.LIMIT,
                             "已知对象仍靠中文名单挂话术的条数上升了（%s>%d）：应改走 subject_kind 轴"
                             % (total, self.LIMIT))


class CapabilityBoundaryTest(unittest.TestCase):
    """P4：单双号类 SET 能力边界句 → 说清做不到 + 候选只作选项，不再「先按X列进规则」。"""

    def _fs(self):
        from flows.alarm_config import steps
        from flows.engine import FlowSuspend
        ext = {"supported": False, "intent_kind": "set", "focus_events": [], "mute_events": [],
               "nearest": ["车辆出现", "违停车辆出现"],
               "unsupported_reason": "摄像头读不了车牌尾号，也判不了日期单双号"}
        try:
            steps._capability_boundary({}, "cn", "按单双号轮流停车提醒我", ext)
        except FlowSuspend as fs:
            return fs
        self.fail("应挂起")

    def test_options_are_nearest_and_no_prefill(self):
        fs = self._fs()
        self.assertEqual(["车辆出现", "违停车辆出现"], list(fs.options))
        self.assertNotIn("列进", str(fs), "不能说已按X列进规则")
        self.assertNotIn("提醒您", str(fs))
        self.assertIn("读不了车牌", str(fs))   # 复用模型 reason 的结构化内容
        self.assertIn("挑一个", str(fs))

    def test_no_nearest_does_not_fire(self):
        from flows.alarm_config import steps
        steps._capability_boundary({}, "cn", "x", {"supported": False, "nearest": []})


if __name__ == "__main__":
    unittest.main()
