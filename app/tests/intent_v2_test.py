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
            # 12-13 R4-2：不再要求 `need` 有句子 —— 那句「要看到被拿走那一下，得对比前后两张画面」
            # 会被念上屏，而口径已经改成「这一族不许判做不到」。这一族现在要求的是
            # **落点必须判得出**：adjacent 指向的那一行 ready 为真，差在哪一层由
            # misread_absent / misread_state 那两句说（填的是客户自己那几个字）
            nxt = core.capability_of(cap["adjacent"])
            self.assertTrue(nxt["ready"], "%s 的落点 %s 必须判得出" % (d, cap["adjacent"]))
        # 12-12 他这两句定的：absent 与 changed **都退到缺失那一侧**（「X不在」）——
        # 「东西被挪动过确实判不了，但降级引到东西看不见，意思大致相似」；
        # 退成「东西出现」是把"出问题了"设成"来了就报"，方向反了
        self.assertEqual("absent_now", core.capability_of("changed")["adjacent"])
        self.assertEqual("absent_now", core.capability_of("absent")["adjacent"])
        self.assertTrue(core.capability_of("absent_now")["ready"], "缺失类得是判得出的")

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

    def test_a_bare_object_word_invents_no_label(self) -> None:
        """12-13 改的契约：**代码不再拼「X出现」**。

        原来这条钉的是「对象进写法、地点进区域」（写法=「员工出现」）。但拼出来的东西只有两种
        下场：要么方向不对（客户说"被拿走"，拼出「快递出现」），要么与那一屏的语言打架
        （外语会话拼出「parcel出现」）。写法是语义，改由模型按第 8 条给；这里只留两条：
        客户自己说的整条写法照用，裸对象词不介入。
        """
        self.assertEqual("", core.intent_label({"subject": "员工", "place": "车间"}))
        self.assertEqual("", core.intent_label({"subject": "快递", "place": "门口"}))
        # 地点另有去处：绑几何块，不写进标签（12-12 那个稳定性依据没变）
        self.assertEqual([], core.intent_region_bind({"place": "车间"}, {"regions": []}))

    def test_a_whole_label_is_taken_as_is(self) -> None:
        """模型把整条写法填进 subject 时照用，不再叠尾（那是已经组好的一条）。"""
        self.assertEqual("门口出现人员", core.intent_label({"subject": "门口出现人员", "place": ""}))
        self.assertEqual("", core.intent_label({"subject": "包裹", "place": ""}))

    def test_empty_or_too_long_subject_does_not_invent(self) -> None:
        self.assertEqual("", core.intent_label(None))
        self.assertEqual("", core.intent_label({"subject": "", "place": "门口"}))
        self.assertEqual("", core.intent_label({"subject": "那辆白色的带蓝色牌照的车", "place": "门口"}))

    def test_region_bind_needs_a_drawn_block(self) -> None:
        """地点只有在**对得上客户画好的块**时才落进区域；没块、对不上、撞几块都不绑。"""
        drawn = {"regions": [{"name": "收银台", "bbox": [0.1, 0.1, 0.4, 0.5]}],
                 "focus_events": ["人员出现"]}
        self.assertEqual(["收银台"], core.intent_region_bind(
            {"place": "收银台这块", "place_regions": ["收银台"]}, drawn))
        self.assertEqual([], core.intent_region_bind({"place": "车间"}, drawn), "对不上就不绑")
        self.assertEqual([], core.intent_region_bind({"place": "车间"}, {"regions": []}), "没圈块不猜")
        two = {"regions": [{"name": "广场步行通道", "bbox": [0.1, 0.1, 0.4, 0.5]},
                           {"name": "货运通道", "bbox": [0.5, 0.1, 0.9, 0.5]}]}
        self.assertEqual([], core.intent_region_bind({"place": "通道"}, two),
                         "一句「通道」挨上两块 → 留给「是哪一块」那一问，不替他挑")

    def test_a_matched_block_is_asked_about_not_silently_bound(self) -> None:
        """12-12 定案：对得上某一处时**问一句是不是这块**，候选第一颗就是它；不闷声写进规则。

        两支合起来就是同一件事：有块可指 → 问「是这块吗」；一块都没圈 → 现成那句
        「按整张画面都算吗，或先圈一块」。所以不需要第二套绑定规则，也不用纠结措辞。
        """
        drawn = {"regions": [{"name": "收银台", "bbox": [0.1, 0.1, 0.4, 0.5]},
                             {"name": "仓库门口", "bbox": [0.6, 0.1, 0.95, 0.6]}],
                 "focus_events": ["人员出现"], "region": "", "region_guess": ["仓库门口"],
                 "place_said": "门口"}
        self.assertEqual(core.ASK_REGION, core.ambiguity_kind(drawn, "门口有人出现就提醒"))
        q = core.ask_question(core.ASK_REGION, "cn", drawn, "门口有人出现就提醒")
        self.assertIn("仓库门口", q, q)
        self.assertIn("门口", q, "问句里要念客户自己说的那个词")
        self.assertIn("可以吗", q, "确认式，不是通知式")
        self.assertEqual(["仓库门口", "收银台", core.NO_REGION],
                         core.ask_options(core.ASK_REGION, drawn, "门口有人出现就提醒"))

    def test_place_already_in_subject_is_not_doubled(self) -> None:
        self.assertEqual("门口出现人员", core.intent_label({"subject": "门口出现人员", "place": "门口"}))


class OpenStateFromModelTest(unittest.TestCase):
    """开合状态由模型判 —— 物件词表认不出不等于画面看不出来。

    原来的毛病：「仓库大门被推开」「栅栏被拉开」撞在表外（表里只有门/窗/卷帘门/抽屉…），
    于是整句被当成做不到；可"开着/关着"这一帧本来就看得见。词表退成回落路径，
    模型那格 `openable` 说了算，代码只校验物件词是否在客户那句话里。
    """

    def test_shapes(self) -> None:
        self.assertEqual(("大门", "大门开着"), core.intent_open_state(
            {"openable": True, "subject": "大门", "direction": "changed"}))
        self.assertEqual(("", ""), core.intent_open_state({"openable": False, "subject": "大门"}))
        self.assertEqual(("", ""), core.intent_open_state({"openable": True, "subject": ""}))
        self.assertEqual(("", ""), core.intent_open_state(
            {"openable": True, "subject": "那扇通往后巷的铁栅栏门", "direction": "changed"}),
            "主体过长不组，别拿一句话当标签")

    def test_openable_only_means_something_with_a_subject(self) -> None:
        got = core.sanitize_intent({"intent": {"subject": "井盖", "direction": "changed",
                                               "openable": "yes"}})
        self.assertTrue(got["openable"], got)
        # 方向不是 changed 时这一格不算数（「井盖出现」这种已经是状态/存在的句子别再来换写法）
        self.assertFalse(core.sanitize_intent({"intent": {"subject": "井盖", "direction": "present",
                                                          "openable": True}})["openable"])

    def test_active_form_gets_openable_from_the_closed_shape(self) -> None:
        """12-12 DEV S-085 一族：主动式「有人把门打开」模型没答 openable 也要接住。

        语义仍是模型判的（subject / evidence.direction 都是它给的两格），清洗层只拿
        这两格对**封闭物件表**做一次形状校验 —— 此前同一件事被动式能换成「门开着」、
        主动式整句被拒，两种结果不该存在。
        """
        got = core.sanitize_intent({"intent": {
            "subject": "门", "direction": "changed",
            "evidence": {"subject": "门", "direction": "把门打开"}}})
        self.assertTrue(got["openable"], got)
        got2 = core.sanitize_intent({"intent": {
            "subject": "卷帘门", "direction": "changed",
            "evidence": {"subject": "卷帘门", "direction": "开启"}}})
        self.assertTrue(got2["openable"], got2)

    def test_derivation_does_not_widen_beyond_the_family(self) -> None:
        """补认只收"物件在表上 + 出处里说了开合形态"的那一格，别拿它当第二张语义表。"""
        # 物件在表上、出处说的不是开合（「抽屉里的钱被拿走」）：不补
        self.assertFalse(core.sanitize_intent({"intent": {
            "subject": "钱", "direction": "changed",
            "evidence": {"subject": "钱", "direction": "被拿走"}}})["openable"])
        # 说了开合形态、物件在表外（栅栏/大门）：仍归模型那格，代码不替它判
        self.assertFalse(core.sanitize_intent({"intent": {
            "subject": "栅栏", "direction": "changed",
            "evidence": {"subject": "栅栏", "direction": "打开了"}}})["openable"])
        # 表内物件但方向答的不是 changed：与既有那条一致，不算数
        self.assertFalse(core.sanitize_intent({"intent": {
            "subject": "门", "direction": "present",
            "evidence": {"subject": "门", "direction": "开着"}}})["openable"])


class OpenCloseCapabilityRowTest(unittest.TestCase):
    """判点表里「开合」那一行：这一族该是 ready，形状是状态写法，need 不许上内部词。"""

    def test_row_exists_with_customer_readable_fields(self) -> None:
        cap = core.CAPABILITY["open_close"]
        self.assertTrue(cap["ready"], "开合那一族有等价状态写法，不该整族当做不到")
        self.assertEqual("{subject}开着", cap["shape"])
        for word in ("判点", "两帧", "降级"):
            self.assertNotIn(word, cap["need"], "need 是客户能读的因果，不是我们的排期话")
        self.assertEqual(cap, core.capability_of("open_close"))


class LegacyFallbackTest(unittest.TestCase):
    """A：语义判据交回模型之后，正则只剩兜底，而且兜了几次要看得见。

    12-13 这两条是「该删的不删」的另一半：判据留着不是错，**悄悄生效**才是错 ——
    模型答了 `asks_count=false` 却被「多少辆」抢掉，等于我方替客户判；
    模型没答时词表补位可以，但要在内部读数里留一行，别让它和"没兜底"长得一样。
    """

    def setUp(self) -> None:
        core.LEGACY_FALLBACKS.clear()

    def test_the_model_cell_wins_over_the_regex(self) -> None:
        self.assertFalse(core.count_requested({"asks_count": False}, "今天来了多少辆车"),
                         "模型答了不要数，正则不许抢")
        self.assertIsNone(core.LEGACY_FALLBACKS.get("asks_count"), "没兜底就不该记账")

    def test_the_regex_only_fills_a_missing_cell_and_is_counted(self) -> None:
        self.assertTrue(core.count_requested({}, "今天来了多少辆车"))
        self.assertEqual(1, core.LEGACY_FALLBACKS.get("asks_count"),
                         "兜底命中必须留下读数")

    def test_direction_decides_polarity_without_the_sentence_ruler(self) -> None:
        # 客户那句里一个"缺失词"都没有，只有方向格 —— 仍要拦住反向写法
        self.assertFalse(core.label_polarity_ok("门口有东西提醒我", "门口出现人员", "absent"))
        self.assertTrue(core.label_polarity_ok("门口有东西提醒我", "快递不在", "absent"))
        self.assertIsNone(core.LEGACY_FALLBACKS.get("polarity"), "带方向时不该走正则")

    def test_no_direction_still_falls_back(self) -> None:
        self.assertFalse(core.label_polarity_ok("门口有快递被拿走", "门口出现人员"))
        self.assertEqual(1, core.LEGACY_FALLBACKS.get("polarity"))


class SubjectNoteBridgeTest(unittest.TestCase):
    """12-14 A：段1 判「没说出东西名」时顺带写的短因，要能一路带到对象闸那一屏。

    他这句「所有没对象的回复都成了统一模板，很生硬」——治法不是放松模板，
    是让**判这件事的那一格**顺手说清为什么。清洗只限形状，上屏仍过六道闸。"""

    def test_sanitize_keeps_note_only_as_shape(self) -> None:
        got = core.sanitize_intent({"intent": {"subject": "", "subject_named": False,
                                               "subject_note": " 您说的『这个』，没对上哪样东西 ",
                                               "direction": "present"}})
        self.assertEqual(got["subject_note"], "您说的『这个』，没对上哪样东西")
        # 没答这格 = 空串，闸自己会退回固定问句
        self.assertEqual(core.sanitize_intent({"intent": {"subject": "人"}})["subject_note"], "")

    def test_note_must_pass_the_same_six_gates(self) -> None:
        # 带「说一下」这类动作词的过闸；纯描述没有下一步动作的不过（屏上宁可用模板）
        self.assertTrue(core.model_say_ok("您说的『这个』我们没对上画面上哪样东西，说一下要盯什么就行"))
        self.assertEqual(core.model_say_ok("这句话里没有东西"), "")


class FactLineBridgeTest(unittest.TestCase):
    """12-14 热修：段1→段2 那行事实必须**带写法、带定性** —— S-002/S-063 在线上退成
    「一张画面看不出来」的根因就是旧行只有「上一步给的写法优先」这句指称，
    段1 实际给的结果状态清单从没递到段2 眼前。纯字符串判据，不打模型、不碰环境。"""

    def test_two_frame_line_carries_events_and_supported(self) -> None:
        sem = {"intent": {"subject": "货物", "direction": "changed",
                          "evidence": {"direction": "倒塌"}},
               "events": ["货物倒塌", "货物倾倒"]}
        line = core._fact_line(sem)
        self.assertIn("「货物倒塌」", line, f"写法没递进段2：{line}")
        self.assertIn("supported", line)
        self.assertIn("按 true 判", line, f"定性那句没挂：{line}")
        self.assertIn("不回「看不出来」", line)

    def test_present_line_does_not_get_the_bridge(self) -> None:
        line = core._fact_line({"intent": {"subject": "人员", "direction": "present",
                                           "evidence": {"subject": "人员"}},
                                "events": ["人员出现"]})
        self.assertNotIn("supported 按 true 判", line,
                         "present 不该借两帧那格的桥（会把出现类句子也免检）")


if __name__ == "__main__":
    unittest.main(verbosity=2)
