# -*- coding: utf-8 -*-
"""PIA 共用层（common/pia/pipeline.py）单测。

跑法::

    cd app && ../.venv/Scripts/python.exe -m unittest tests.pia_pipeline_test

这一层是三个能力共用的三件小事（事实卡片 / 逐条依据 / 置信度），所以它测的是「同源」
本身，不是某个流程的输出：

1. **事实卡片的形状和 FACT_PATHS 对得上**：条件式引用的路径必须真取得到值。这一条
   对不上时的表现是「这条判不了」，读起来像材料不足，实际是程序少造了一个键 ——
   所以这里拿契约表逐条比构造器的实际形状，而不是比文档。
2. **归一不猜**：认不出的结论留着原文，让它走「判不了 → 转人工」那条路；
   猜成「否」会让一个没依据的结论看起来有依据。
3. **依据一行一条、谁判的要写出来**：模型判的那几条必须带「（大模型判的）」和模型
   自己的理由，否则一份全是模型结论的报告读起来就像程序比出来的。
4. **置信度阶梯是定死的**：高/中/低三档各由「问了模型没有、判掉没有」决定，
   而「转人工」是另一件事（extra 里那四种拦截各说各的）。
"""
import os
import sys
import unittest

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from common.pia import knowledge as pk      # noqa: E402
from common.pia import pipeline as pipe     # noqa: E402


class FactCardShapeTest(unittest.TestCase):
    """构造器造出来的路径，必须就是契约表里声明的那些。"""

    def test_every_meta_key_has_a_declared_path(self) -> None:
        declared = {p for p, _ in pk.FACT_PATHS}
        for key in pipe.META_KEYS:
            self.assertIn(f"meta.{key}", declared,
                          f"构造器会写 meta.{key}，契约表却没登记 —— 业务照表写条件就取不到值")

    def test_paths_of_a_full_card(self) -> None:
        facts, notes = pipe.fact_card({
            "form_id": "OA-1", "scenario": "1", "activity_type": "新增人脸登录",
            "answers": [{"qno": "D1-1", "satisfy": "是", "reason": "因为……"}],
            "elements": {"roster_count": 12, "declared_count": None},
            "attachments": ["名单.xlsx"],
        })
        self.assertEqual(notes, [])
        got = set(pipe.paths_of(facts))
        self.assertEqual(got, {
            "meta.form_id", "meta.scenario", "meta.activity_type",
            "q.D1-1.satisfy", "q.D1-1.reason", "doc.roster_count", "attachments"})
        self.assertNotIn("doc.declared_count", got, "空值不算一个要素：否则条件会去比一个空串")

    def test_card_leaks_no_undeclared_path(self) -> None:
        facts, _ = pipe.fact_card({
            "form_id": "OA-1", "answers": {"D1-1": "是"},
            "elements": {"x": 1}, "attachments": "名单.xlsx；同意书.pdf"})
        self.assertEqual(pipe.check_facts_declared(facts), [])
        self.assertEqual(facts["q"]["D1-1"]["satisfy"], "是")
        self.assertEqual(len(facts["attachments"]), 2, "分号/中文分号都要切成两条")

    def test_q_answers_can_be_a_dict(self) -> None:
        """{"D1-1": "是"} 这种写法：OA 那边给的就是键值对，不是数组。"""
        facts, _ = pipe.fact_card({"answers": {"D1-1": "满足", "D1-2": "待确认"}})
        self.assertEqual(facts["q"]["D1-1"]["satisfy"], "是")
        self.assertEqual(facts["q"]["D1-2"]["satisfy"], "待确认", "认不出的一律留原文")


class InputToleranceTest(unittest.TestCase):
    """表单不规范是常态：收不上来要留痕，但不能因为一个键就停整单。"""

    def test_bad_json_is_reported_not_raised(self) -> None:
        facts, notes = pipe.fact_card("{不是 JSON")
        self.assertEqual(facts, {"meta": {}, "q": {}, "doc": {}, "attachments": []})
        self.assertTrue(any("不是合法 JSON" in n for n in notes), notes)

    def test_answer_without_qno_leaves_a_note(self) -> None:
        facts, notes = pipe.fact_card({"form_id": "OA-1",
                                       "answers": ["是", {"satisfy": "否"}]})
        self.assertEqual(facts["q"], {})
        self.assertEqual(len(notes), 2, "两条都收不上来，也都得留痕")

    def test_unreferenced_top_level_key_is_seen_not_ignored(self) -> None:
        _facts, notes = pipe.fact_card({"form_id": "OA-1", "applicant_phone": "13800000000"})
        self.assertTrue(any("applicant_phone" in n for n in notes),
                        "业务问「我填那栏你看了吗」，答案是看了用不上，而不是没看见")

    def test_inline_only_form(self) -> None:
        facts, notes = pipe.fact_card(None, form_id="OA-2", activity_type="工牌定位")
        self.assertEqual(facts["meta"], {"form_id": "OA-2", "activity_type": "工牌定位"})
        self.assertEqual(notes, [])

    def test_json_string_form_and_inline_merge(self) -> None:
        facts, _ = pipe.fact_card('{"scenario": "6"}', scenario="", form_id="OA-3")
        self.assertEqual(facts["meta"], {"scenario": "6", "form_id": "OA-3"},
                         "平铺的空值不许覆盖表单里已经填上的")


class SatisfyNormTest(unittest.TestCase):
    def test_known_spellings(self) -> None:
        for raw in ("满足", "符合", "yes", "TRUE", "是"):
            self.assertEqual(pipe.norm_satisfy(raw), "是", raw)
        for raw in ("不满足", "不符合", "no", "false", "否"):
            self.assertEqual(pipe.norm_satisfy(raw), "否", raw)
        for raw in ("不适用", "N/A", "na", "无", "/"):
            self.assertEqual(pipe.norm_satisfy(raw), "不适用", raw)

    def test_unknown_is_never_guessed_to_no(self) -> None:
        """「待确认」绝不能变成「否」：那会让「不涉及个人信息」看起来有依据。"""
        for raw in ("待确认", "见材料", "存疑", ""):
            self.assertNotEqual(pipe.norm_satisfy(raw), "否", raw)
        self.assertEqual(pipe.norm_satisfy("待确认"), "待确认")


class BasisLineTest(unittest.TestCase):
    """逐条依据：一行一条，谁判的写在行里。"""

    def test_rule_leaf_line(self) -> None:
        res = pk.evaluate_tree({"all": [
            {"f": "q.D1-1.satisfy", "op": "eq", "v": "是", "why": "这一问答了是"}]},
            {"q": {"D1-1": {"satisfy": "是"}}})
        self.assertEqual(pipe.render_basis(res["why"]),
                         ["q.D1-1.satisfy 等于「是」：实际「是」 → 命中 ｜ 这一问答了是"])

    def test_llm_leaf_shows_who_judged_it(self) -> None:
        tree = {"all": [{"f": "meta.scenario", "op": "llm",
                         "q": "是否属于场景 1", "why": "程序判不了"}]}
        pure = pk.evaluate_tree(tree, {"meta": {"scenario": "1"}})
        self.assertEqual(pipe.render_basis(pure["why"]),
                         ["meta.scenario 需要语义判断：实际「1」 → 判不了 ｜ 程序判不了"])

        judged = pk.evaluate_tree(tree, {"meta": {"scenario": "1"}},
                                  answers={"sc1#1": {"hit": True, "why": "活动含人脸采集"}},
                                  key_prefix="sc1")
        lines = pipe.render_basis(judged["why"])
        self.assertEqual(len(lines), 1)
        self.assertIn("→ 命中", lines[0])
        self.assertIn("（大模型判的）", lines[0])
        self.assertIn("｜ 模型：活动含人脸采集", lines[0])
        self.assertIn("程序判不了", lines[0], "业务那句「为什么要问这一句」不能被模型的话顶掉")

    def test_error_leaf_still_prints_a_line(self) -> None:
        res = pk.evaluate_tree({"all": [{"op": "eq"}]}, {"meta": {}})
        self.assertTrue(pipe.render_basis(res["why"])[0].startswith("结论："))

    def test_missing_field_line_says_which_field(self) -> None:
        res = pk.evaluate_tree({"all": [{"f": "doc.roster_count", "op": "gt", "v": 10}]},
                               {"meta": {"form_id": "OA-1"}})
        line = pipe.render_basis(res["why"])[0]
        self.assertIn("判不了", line)
        self.assertIn("doc.roster_count", line)


class ConfidenceLadderTest(unittest.TestCase):
    def test_three_rungs(self) -> None:
        self.assertEqual(pipe.confidence_of(True), "高")
        self.assertEqual(pipe.confidence_of(False), "高")
        self.assertEqual(pipe.confidence_of(None, pending=1, judged=1), "低")
        self.assertEqual(pipe.confidence_of(True, pending=2, judged=2), "中")
        self.assertEqual(pipe.confidence_of(True, pending=2, judged=1), "低")

    def test_missing_field_does_not_cap_the_ladder(self) -> None:
        """取不到值不进这一档：它已经通过 ok=None 把结论压成「低」了。"""
        self.assertEqual(pipe.confidence_of(True, pending=0, judged=0), "高")

    def test_every_level_has_a_note(self) -> None:
        for level in pipe.CONFIDENCE_LEVELS:
            self.assertTrue(pipe.CONFIDENCE_NOTE[level].strip(), level)

    def test_escalate_is_not_the_same_switch_as_confidence(self) -> None:
        self.assertTrue(pipe.should_escalate("低"))
        self.assertFalse(pipe.should_escalate("高"))
        # 置信度高照样要人看：示例口径那一类拦截跟判得准不准是两件事
        self.assertTrue(pipe.should_escalate("高", extra=["现在吃的还是示例"]))


class StampTest(unittest.TestCase):
    def test_versions_are_recorded_row_by_row(self) -> None:
        stamp = pipe.knowledge_stamp(
            [{"code": "1", "version": 3, "tree": {}}, {"code": "9", "version": 1}],
            [{"rid": "DR-01", "version": 7}],
            readiness={"ready": True, "demo_only": False,
                       "problems": [{"level": "warn", "msg": "一条一句"}]},
            fingerprint="abc123")
        self.assertEqual(stamp["versions"], {"1": 3, "9": 1, "DR-01": 7})
        self.assertEqual(stamp["fingerprint"], "abc123")
        self.assertNotIn("notice", stamp, "警告话只在一处（各能力自己的 notice 字段），"
                                         "同一份 payload 里不许有两份同一段话")

    def test_empty_readiness_defaults_to_not_demo(self) -> None:
        self.assertEqual(pipe.knowledge_stamp()["demo_only"], False)


class ThreeValueLabelTest(unittest.TestCase):
    def test_labels_cover_all_three(self) -> None:
        self.assertEqual([pipe.HIT_LABEL[k] for k in (True, False, None)],
                         ["命中", "不命中", "判不了"])
        self.assertEqual(pipe.HIT_LABEL.get("别的", pipe.HIT_UNKNOWN), "判不了")

    def test_satify_values_match_the_normaliser(self) -> None:
        """SATISFY_VALUES 是页面下拉的候选，归一函数必须只会产出这三个。"""
        for raw in ("是", "满足", "yes", "否", "不满足", "no", "不适用", "na"):
            self.assertIn(pipe.norm_satisfy(raw), pipe.SATISFY_VALUES, raw)


# ===========================================================================
# 出处校验闸与分组扇出（能力②③共用的那一半）
# ===========================================================================

Q1 = "本次活动拟采集会员姓名、手机号，共 80 人参加。"
Q2 = "现场发放伴手礼，需登记收货地址。"
Q4 = "数据处理环节：由供应商 A 完成短信下发。"
DUP = "参与人员均为公司正式员工"

DOC = {"segments": [
    {"loc": "方案.docx · 第1段", "text": Q1, "type": "text"},
    {"loc": "方案.docx · 第2段", "text": Q2, "type": "text"},
    {"loc": "名单.xlsx · 表1 第3行", "text": "序号 姓名 手机号\n1 [[姓名#1]] 138…",
     "type": "table"},
    {"loc": "方案.docx · 第3段", "text": Q4, "type": "text"},
    {"loc": "附件.pdf · 第1页", "text": DUP + "。", "type": "text"},
    {"loc": "附件.pdf · 第2页", "text": DUP + "，另有外包 5 人。", "type": "text"},
]}


def sent_index(size: int = len(DOC["segments"])) -> list[dict]:
    """编号正文实际送出去的那一段索引（截断后的形状，校验就按它做）。"""
    return pipe.render_material(pipe.number_segments(DOC),
                                max_chars=10 ** 6)["index"][:size]


class NumberedMaterialTest(unittest.TestCase):
    def test_numbers_are_continuous_and_carry_type(self) -> None:
        index = pipe.number_segments(DOC)
        self.assertEqual([s["no"] for s in index], [1, 2, 3, 4, 5, 6])
        self.assertEqual([s["type"] for s in index],
                         ["text", "text", "table", "text", "text", "text"])
        self.assertEqual(index[2]["loc"], "名单.xlsx · 表1 第3行")

    def test_missing_type_defaults_to_text(self) -> None:
        """``pia_docs`` 之外的手写片段表不保证带 type；缺了不许把校验炸掉。"""
        index = pipe.number_segments({"segments": [{"loc": "a", "text": "一句话"}]})
        self.assertEqual(index[0]["type"], "text")

    def test_truncated_material_keeps_the_index_in_sync(self) -> None:
        """编号正文和校验用的索引必须同源：截过之后两边指的同一片。"""
        got = pipe.render_material(pipe.number_segments(DOC), max_chars=120)
        self.assertTrue(got["truncated"])
        self.assertEqual(got["shown"], got["upto"])
        self.assertEqual(len(got["index"]), got["upto"],
                         "回给调用方的索引必须只到送出去的那一号")
        self.assertIn(f"从材料[{got['upto'] + 1}] 起没送进模型", got["text"])

    def test_out_of_range_quote_is_not_found_after_truncation(self) -> None:
        got = pipe.render_material(pipe.number_segments(DOC), max_chars=120)
        hit = pipe.resolve_cite({"no": 6, "quote": DUP + "，另有外包 5 人。"},
                                got["index"])
        self.assertFalse(hit["found"], "截掉的段不许靠全量表判成成立")
        self.assertEqual(hit["how"], pipe.HOW_OUT_OF_RANGE,
                         "越界比「材料里没有」更靠近根因：那句很可能根本没送给模型")
        self.assertEqual(hit["requested_no"], 6, "越界的那一号要留着，拿它对渲染的 upto")

    def test_empty_material_says_so(self) -> None:
        got = pipe.render_material([])
        self.assertEqual(got["upto"], 0)
        self.assertIn("没有收到任何可读材料", got["text"])


class ResolveCiteTest(unittest.TestCase):
    """九种落点。判据只有引文，编号只用来定位。"""

    def setUp(self) -> None:
        self.index = sent_index()

    def test_number_and_quote_in_the_same_segment(self) -> None:
        hit = pipe.resolve_cite({"no": 1, "quote": Q1}, self.index)
        self.assertEqual((hit["found"], hit["how"], hit["no"], hit["loc"]),
                         (True, pipe.HOW_IN_SEGMENT, 1, "方案.docx · 第1段"))

    def test_wrong_number_but_real_quote_still_counts(self) -> None:
        """抄错编号是手滑，不是材料不足 —— 判死会把出处成立率压成假象。"""
        hit = pipe.resolve_cite({"no": 4, "quote": Q2}, self.index)
        self.assertTrue(hit["found"])
        self.assertEqual(hit["how"], pipe.HOW_ELSEWHERE)
        self.assertEqual(hit["loc"], "方案.docx · 第2段", "位置以引文为准")

    def test_number_disambiguates_a_repeated_sentence(self) -> None:
        hit = pipe.resolve_cite({"no": 6, "quote": DUP}, self.index)
        self.assertEqual(hit["how"], pipe.HOW_IN_SEGMENT)
        self.assertEqual(len(hit["snippets"]), 2, "两处都有这句话，编号才定得下来")

    def test_quote_without_number(self) -> None:
        hit = pipe.resolve_cite({"quote": Q4}, self.index)
        self.assertEqual((hit["found"], hit["how"], hit["no"], hit["loc"]),
                         (True, pipe.HOW_FOUND, None, "方案.docx · 第3段"))

    def test_number_without_quote_is_not_evidence(self) -> None:
        """「见材料第 2 段」不是证据：那一行可能写着完全无关的一件事。"""
        hit = pipe.resolve_cite({"no": 2}, self.index)
        self.assertFalse(hit["found"])
        self.assertEqual(hit["how"], pipe.HOW_NO_QUOTE)
        self.assertEqual(hit["claimed_loc"], "方案.docx · 第2段")
        self.assertEqual(hit["loc"], "", "没核验过的位置不进 loc")

    def test_nothing_given(self) -> None:
        for cite in ({}, {"no": ""}, {"quote": "   "}, None, "材料里有"):
            hit = pipe.resolve_cite(cite, self.index)
            self.assertFalse(hit["found"], cite)

    def test_fabricated_quote(self) -> None:
        hit = pipe.resolve_cite({"no": 1, "quote": "本次活动共 500 人参加。"}, self.index)
        self.assertEqual((hit["found"], hit["how"]), (False, pipe.HOW_NOT_FOUND))
        self.assertEqual(hit["loc"], "")
        self.assertIn("找不到", hit["note"])

    def test_near_miss_is_reported_but_not_accepted(self) -> None:
        """方案要的是逐字：差一个数字算编造，但最像的位置要带出来给人看。"""
        hit = pipe.resolve_cite({"no": 1, "quote": Q1.replace("80 人", "800 人")},
                                self.index)
        self.assertFalse(hit["found"])
        self.assertEqual(hit["how"], pipe.HOW_NEAR)
        self.assertEqual(hit["snippets"][0]["loc"], "方案.docx · 第1段")

    def test_too_short_quote_is_not_the_same_as_absent(self) -> None:
        """「太短」和「没有」给业务的下一步不一样，所以不能都写成找不到。"""
        hit = pipe.resolve_cite({"quote": "会员信息"}, self.index)
        self.assertFalse(hit["found"])
        self.assertEqual(hit["how"], pipe.HOW_TOO_SHORT)
        self.assertNotEqual(hit["how"], pipe.HOW_NOT_FOUND)

    def test_out_of_range_number(self) -> None:
        hit = pipe.resolve_cite({"no": 99}, self.index)
        self.assertFalse(hit["found"])
        self.assertEqual(hit["how"], pipe.HOW_OUT_OF_RANGE)
        self.assertEqual(hit["requested_no"], 99, "越界的编号要留着：那是正文被截过的信号")

    def test_out_of_range_number_with_real_quote(self) -> None:
        hit = pipe.resolve_cite({"no": 99, "quote": Q2}, self.index)
        self.assertTrue(hit["found"], "话是真的就是真的，编号只是加速手段")
        self.assertEqual(hit["how"], pipe.HOW_RANGE_HIT)
        self.assertEqual(hit["loc"], "方案.docx · 第2段")

    def test_every_accepted_shape_has_a_confidence_rung(self) -> None:
        """成立的那些落点必须在阶梯里有名字，漏了会静默变成「低」。"""
        shapes = ({"no": 1, "quote": Q1}, {"no": 4, "quote": Q2},
                  {"quote": Q4}, {"no": 6, "quote": DUP},
                  {"no": 99, "quote": Q2})
        for cite in shapes:
            hit = pipe.resolve_cite(cite, self.index)
            self.assertTrue(hit["found"], cite)
            self.assertIn(hit["how"], pipe.CITE_LADDER,
                          f"{hit['how']} 判成了成立，却没给置信度档位")


class GateValueTest(unittest.TestCase):
    def setUp(self) -> None:
        self.index = sent_index()

    def test_only_verified_elements_reach_values(self) -> None:
        parsed = {"elements": [
            {"name": "参与人数", "value": "80 人", "cite": {"no": 1, "quote": Q1}},
            {"name": "第三方与供应商", "value": "供应商 A", "cite": {"no": 3}},
            {"name": "活动地点", "value": "广州",
             "cite": {"no": 2, "quote": "活动地点在广州举办"}},
        ]}
        gated = pipe.gate_elements(parsed, self.index)
        self.assertEqual(gated["values"], {"参与人数": "80 人"},
                         "出处不成立的要素不许进 doc —— 决策树会拿它比大小")
        self.assertEqual([c["status"] for c in gated["cards"]],
                         [pipe.CITE_OK, pipe.CITE_BAD, pipe.CITE_BAD])
        self.assertEqual(gated["counts"],
                         {"asked": 7, "got": 3, "usable": 1, "lost": 2})

    def test_element_outside_the_manifest_is_dropped_with_a_reason(self) -> None:
        gated = pipe.gate_elements({"elements": [{"name": "预算", "value": "5 万",
                                                  "cite": {"no": 1, "quote": Q1}}]},
                                   self.index, names=("参与人数",))
        self.assertEqual(gated["values"], {})
        self.assertEqual(len(gated["dropped"]), 1)
        self.assertIn("不在清单里", gated["dropped"][0])

    def test_value_present_but_quote_absent_is_not_usable(self) -> None:
        """引文空、编号对：取值照旧被拦，原因写「没有引用原句」而不是「取值为空」。"""
        gated = pipe.gate_elements(
            {"elements": [{"name": "人员构成", "value": "正式员工", "cite": {"no": 5}}]},
            self.index)
        card = gated["cards"][0]
        self.assertFalse(card["usable"])
        self.assertEqual(card["how"], pipe.HOW_NO_QUOTE)

    def test_empty_value_with_real_quote_says_value_is_empty(self) -> None:
        """话是真的但没填值：材料里写了这件事，只是这条要素空 —— 和编造要分开。"""
        gated = pipe.gate_elements(
            {"elements": [{"name": "参与人数", "value": "", "cite": {"no": 1, "quote": Q1}}]},
            self.index)
        self.assertEqual(gated["cards"][0]["how"], pipe.HOW_EMPTY)
        self.assertEqual(gated["values"], {})

    def test_a_bare_list_back_from_the_model_is_tolerated(self) -> None:
        """模型有时不回 {\"elements\": [...]} 而直接回一个数组：收得住，不抛。"""
        gated = pipe.gate_elements([{"name": "参与人数", "value": "80 人",
                                     "cite": {"no": 1, "quote": Q1}}], self.index)
        self.assertEqual(gated["values"], {"参与人数": "80 人"})

    def test_none_back_is_an_empty_gate(self) -> None:
        gated = pipe.gate_elements(None, self.index)
        self.assertEqual((gated["cards"], gated["dropped"]), ([], []))
        self.assertEqual(gated["counts"]["usable"], 0)


class SplitGroupsTest(unittest.TestCase):
    def test_a_twenty_question_group_becomes_8_8_4(self) -> None:
        groups = [{"group_key": "G1", "label": "主题组一", "count": 20,
                   "questions": [{"qno": f"D1-{i}"} for i in range(1, 21)]}]
        units = pipe.split_groups(groups)
        self.assertEqual([u["count"] for u in units], [8, 8, 4])
        self.assertEqual([u["part"] for u in units], [1, 2, 3])
        self.assertEqual([u["questions"][0]["qno"] for u in units],
                         ["D1-1", "D1-9", "D1-17"], "原顺序、不重排")
        self.assertEqual(units[1]["name"], "主题组一 · 第 2/3 段")

    def test_a_short_group_keeps_its_plain_name(self) -> None:
        units = pipe.split_groups([{"group_key": "G2", "label": "主题组二",
                                    "questions": [{"qno": "D2-1"}]}])
        self.assertEqual([(u["name"], u["parts"]) for u in units],
                         [("主题组二", 1)])

    def test_empty_group_produces_no_call(self) -> None:
        """为没有问题项的组打一次模型，只会回来一句「这一组没问题」。"""
        self.assertEqual(pipe.split_groups([{"group_key": "G9", "label": "空",
                                             "questions": []}]), [])

    def test_shape_is_stable_across_runs(self) -> None:
        """增量重审比的是扇出形状，切法必须每次一样。"""
        groups = [{"group_key": "G1", "label": "一",
                   "questions": [{"qno": str(i)} for i in range(19)]}]
        self.assertEqual([u["name"] for u in pipe.split_groups(groups)],
                         [u["name"] for u in pipe.split_groups(groups)])


class PromptBlockTest(unittest.TestCase):
    def test_prefill_block_has_no_answer_columns(self) -> None:
        """预填写时那两列正是 AI 要产出的东西，渲染里不该出现「表单已填」。"""
        text = pipe.questions_block([{"qno": "D1-1", "text": "是否采集人脸"}])
        self.assertIn("问题编号 D1-1｜是否采集人脸", text)
        self.assertNotIn("表单已填", text)

    def test_prereview_block_carries_what_the_human_filled(self) -> None:
        qs = [{"qno": "D1-1", "text": "是否采集人脸", "criteria": "含生物识别即算",
               "materials": ["方案.docx"]}]
        text = pipe.questions_block(qs, {"D1-1": {"satisfy": "是", "reason": "第2页写了"}})
        self.assertIn("判定口径：含生物识别即算", text)
        self.assertIn("业务指定的材料：方案.docx", text)
        self.assertIn("表单已填：是｜理由：第2页写了", text)

    def test_missing_question_text_is_visible(self) -> None:
        self.assertIn("（问题原文没写）", pipe.questions_block([{"qno": "D9-9"}]))
        self.assertEqual(pipe.questions_block([]), "（这一组没有问题项）")

    def test_rules_and_cases_blocks(self) -> None:
        rules = [{"rid": "R-1", "label": "单独同意", "text": "处理敏感信息须单独同意",
                  "source_ref": "个保法第29条"}]
        self.assertEqual(pipe.rules_block(rules),
                         "- [R-1] 单独同意：处理敏感信息须单独同意（出处：个保法第29条）")
        self.assertEqual(pipe.rules_block([]), "（没有检索到相关条文）")
        cases = [{"case_id": f"C{i}", "title": f"案例{i}", "verdict": "no_pia",
                  "reason": "x" * 300} for i in range(5)]
        body = pipe.cases_block(cases)
        self.assertEqual(body.count("- 案例"), 3, "few-shot 最多三条")
        self.assertNotIn("x" * 300, body, "理由只带前 200 字")
        self.assertIn("没有检索到相似历史案例", pipe.cases_block([]))

    def test_extract_user_lists_the_manifest(self) -> None:
        text = pipe.extract_user("材料[1]｜a｜b", ["参与人数", "人员构成"])
        self.assertIn("要抽的要素（只有这几个，一个都不许多造）：参与人数、人员构成", text)
        self.assertIn("材料[1]｜a｜b", text)


class FanOutTest(unittest.IsolatedAsyncioTestCase):
    async def test_results_come_back_in_input_order(self) -> None:
        import asyncio

        async def call(i, item):
            await asyncio.sleep(0.02 / item)
            return {"q": item}

        got = await pipe.fan_out([3, 1, 2], call)
        self.assertEqual([r["data"]["q"] for r in got], [3, 1, 2])
        self.assertEqual([r["index"] for r in got], [0, 1, 2])

    async def test_one_group_crash_does_not_take_the_task_down(self) -> None:
        async def call(i, item):
            if item == "bad":
                raise TimeoutError("网关超时")
            return item

        got = await pipe.fan_out(["ok", "bad", "ok"], call)
        self.assertEqual([r["ok"] for r in got], [True, False, True])
        self.assertIn("TimeoutError: 网关超时", got[1]["error"],
                      "「超时」和「回来的不是 JSON」给业务的动作不一样，得能分辨")

    async def test_concurrency_is_capped(self) -> None:
        import asyncio

        live = {"now": 0, "max": 0}

        async def call(i, item):
            live["now"] += 1
            live["max"] = max(live["max"], live["now"])
            await asyncio.sleep(0.01)
            live["now"] -= 1
            return i

        await pipe.fan_out(list(range(8)), call, concurrency=2)
        self.assertLessEqual(live["max"], 2, f"实际同时打出 {live['max']} 路")

    async def test_no_items_no_calls(self) -> None:
        async def call(i, item):
            raise AssertionError("空清单不该打出去")

        self.assertEqual(await pipe.fan_out([], call), [])


class CardStatusTest(unittest.TestCase):
    def test_only_the_clean_case_is_submittable(self) -> None:
        self.assertEqual(pipe.card_status({"reason": "第1段写了"},
                                          cite={"found": True}, satisfy="是"),
                         (pipe.ITEM_PREFILL, ""))

    def test_four_reasons_a_human_still_has_to_write(self) -> None:
        cases = [
            ({}, {"found": False, "how": pipe.HOW_NOT_FOUND}, "是", "这一问模型没有回答"),
            ({"reason": "r"}, {"found": False, "how": pipe.HOW_NEAR}, "是", pipe.HOW_NEAR),
            ({"reason": "r"}, {"found": True}, "", "填不进表单"),
            ({"reason": ""}, {"found": True}, "否", "光有结论的预填没人敢直接用"),
        ]
        for item, cite, satisfy, want in cases:
            status, why = pipe.card_status(item, cite=cite, satisfy=satisfy)
            self.assertEqual(status, pipe.ITEM_MANUAL, item)
            self.assertIn(want, why, f"{item} 的原因没写清楚：{why}")

    def test_conclusion_from_the_model_is_normalised_before_the_gate(self) -> None:
        """归一认不出的写法留原文（不猜成「否」），闸门按「在不在那三个里」拦。"""
        self.assertEqual(pipe.norm_satisfy("满足"), "是")
        self.assertEqual(pipe.norm_satisfy("基本满足"), "基本满足",
                         "猜成「否」会让一个没依据的结论看起来有依据")
        self.assertEqual(pipe.card_status({"reason": "r"}, cite={"found": True},
                                          satisfy=pipe.norm_satisfy("基本满足"))[0],
                         pipe.ITEM_MANUAL)
        self.assertEqual(pipe.card_status({"reason": "r"}, cite={"found": True},
                                          satisfy="")[0], pipe.ITEM_MANUAL)


class ItemConfidenceTest(unittest.TestCase):
    def test_ladder_is_program_side_only(self) -> None:
        self.assertEqual(pipe.confidence_of_item(cite_how=pipe.HOW_IN_SEGMENT,
                                                 has_answer=True, manual=False), "高")
        self.assertEqual(pipe.confidence_of_item(cite_how=pipe.HOW_ELSEWHERE,
                                                 has_answer=True, manual=False), "中")
        self.assertEqual(pipe.confidence_of_item(cite_how=pipe.HOW_NOT_FOUND,
                                                 has_answer=True, manual=True), "低")

    def test_an_unseen_how_lands_low_not_mid(self) -> None:
        """新增一档落点忘了配阶梯时，宁可读成「不敢直接用」。"""
        self.assertEqual(pipe.confidence_of_item(cite_how="新加的一档",
                                                 has_answer=True, manual=False), "低")

    def test_no_answer_is_low_even_with_a_real_quote(self) -> None:
        self.assertEqual(pipe.confidence_of_item(cite_how=pipe.HOW_IN_SEGMENT,
                                                 has_answer=False, manual=False), "低")


class SummarizeCardsTest(unittest.TestCase):
    def test_missing_answers_stay_in_the_denominator(self) -> None:
        cards = ([_card(i, prefill=True) for i in range(4)]
                 + [_card(i, prefill=False) for i in range(4, 8)])
        got = pipe.summarize_cards(cards)
        self.assertEqual((got["questions"], got["prefill"], got["manual"]), (8, 4, 4))
        self.assertEqual(got["manual_qnos"], ["D1-4", "D1-5", "D1-6", "D1-7"])

    def test_a_card_that_never_ran_the_gate_is_not_counted_ok(self) -> None:
        """漏了 cite_status 的卡按减法会被算成「出处成立」——那是 100% 的来路。"""
        got = pipe.summarize_cards([{"qno": "D1-1", "status": pipe.ITEM_MANUAL}])
        self.assertEqual((got["cite_ok"], got["cite_bad"], got["cite_ok_rate"]),
                         (0, 1, 0.0))
        self.assertEqual(pipe.summarize_cards([])["questions"], 0)


def _card(i: int, *, prefill: bool) -> dict:
    return {"qno": f"D1-{i}",
            "status": pipe.ITEM_PREFILL if prefill else pipe.ITEM_MANUAL,
            "cite_status": pipe.CITE_OK if i < 5 else pipe.CITE_BAD}


class RenderCardLineTest(unittest.TestCase):
    def test_accepted_cite_prints_the_location(self) -> None:
        line = pipe.render_card_line({
            "qno": "D1-1", "satisfy": "是", "status": pipe.ITEM_PREFILL,
            "confidence": "高",
            "cite": {"found": True, "loc": "方案.docx · 第1段",
                     "how": pipe.HOW_IN_SEGMENT}})
        self.assertEqual(line, "D1-1｜是｜可提交｜置信度高｜出处 方案.docx · 第1段")

    def test_rejected_cite_prints_the_reason_not_a_claimed_address(self) -> None:
        line = pipe.render_card_line({
            "qno": "D1-2", "satisfy": "否", "status": pipe.ITEM_MANUAL,
            "cite": {"found": False, "loc": "", "claimed_loc": "方案.docx · 第2段",
                     "how": pipe.HOW_NO_QUOTE}})
        self.assertNotIn("方案.docx", line, "没核验过的位置不许印成出处")
        self.assertIn(pipe.HOW_NO_QUOTE, line)

    def test_real_quote_with_a_wrong_number_says_so(self) -> None:
        """话是真的、段号是错的：人点开的位置和模型给的不是同一个，得写在行里。"""
        line = pipe.render_card_line({
            "qno": "D1-3", "satisfy": "是", "status": pipe.ITEM_PREFILL,
            "cite": {"found": True, "loc": "方案.docx · 第2段",
                     "how": pipe.HOW_ELSEWHERE}})
        self.assertIn("出处 方案.docx · 第2段", line)
        self.assertIn(pipe.HOW_ELSEWHERE, line)


if __name__ == "__main__":
    unittest.main(verbosity=2)
