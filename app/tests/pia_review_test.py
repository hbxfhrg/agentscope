# -*- coding: utf-8 -*-
"""能力③ 纯函数层（``common/pia/review.py``）的单测。

跑法::

    cd app && ../.venv/Scripts/python.exe -m unittest tests.pia_review_test

这一层不调模型、不读库，所以每一条判据都能当场钉死：流程级测试（``pia_prereview_test``）
只能看到「一份报告长成了这样」，而这里要钉的是**为什么**长成这样 —— 风险建议的阶梯、
落点的判定顺序、名单条数从哪来、diff 认不认一次改动。这些规矩一旦散落到编排步里，
就只能靠跑真任务去反推，而那正是这一层存在的理由。

七块对着七件真会出的错写：

1. **三态归一**：认不出的写法留原文。把「基本成立」猜成「成立」等于放走一条没人核验的结论；
2. **落点顺序**：先看表单填没填、再看出处、最后才看结论。顺序颠倒会让一张空白表单拿到
   「未见异常」；
3. **档位由程序算**：模型自评的那两格（风险等级 / 置信度）压根不在输入里，红线一条就抬到
   高，「需人工」只到中；
4. **名单条数只从材料来**：从表单抄那个数，第一级比的就是同一个数填了两遍，永远相等；
5. **diff 按归一后的值比**：OA 整份重推时多一个空格不算变更，否则「什么都没改」会被读成
   「全都改了」，增量重审白做；
6. **风险视图只放指针**：正文在卡片清单里已经有一份，抄第二份迟早两处说不同的话；
7. **依据行的规矩**：出处成立才印位置、不命中不印动作、沿用上次结论要当场看得出来。
"""
import os
import sys
import unittest

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from common.pia import knowledge as pk          # noqa: E402
from common.pia import pipeline as pipe         # noqa: E402
from common.pia import review as pr             # noqa: E402


def _cite(*, found: bool = True, how: str = pipe.HOW_IN_SEGMENT,
          loc: str = "名单.xlsx · 第 2 行") -> dict:
    """一张核验过的出处。``loc`` 只在成立时有值（同 :func:`pia_pipeline.resolve_cite`）。"""
    return {"found": found, "how": how, "loc": loc if found else ""}


def _card(qno: str = "D1-1", *, status: str = pr.REVIEW_PASS,
          uphold: str = pr.UPHOLD_YES, cite: dict | None = None,
          redline: bool = False, reused: bool = False,
          position: str = "二、数据处理 · 第 1 栏", stated: str = "是") -> dict:
    card = {"qno": qno, "position": position, "stated": stated, "upheld": uphold,
            "cite": cite if cite is not None else _cite(), "status": status,
            "redline": redline, "reused": reused, "confidence": "高", "why": "",
            "reason": "材料第 2 行写了试点范围", "rule_ids": [], "case_ids": []}
    card["advice"] = pr.advice_of_card(card)
    return card


def _row(rid: str = "DR-1", *, hit: str = pipe.HIT_NO, grade: str = pk.GRADE_ADVICE,
         positions: tuple[str, ...] = ("二、数据处理 · 第 1 栏",)) -> dict:
    row = {"rid": rid, "label": "名单人数超线", "grade": grade, "hit": hit,
           "action": pk.ACTION_CONFLICT, "positions": list(positions),
           "confidence": "高", "source_ref": "个保法 第五十五条",
           "basis": ["名单 300 人 > 100"]}
    row["advice"] = pr.advice_of_hard(row)
    return row


def _seg(loc: str, text: str, type_: str = "text") -> dict:
    return {"loc": loc, "text": text, "type": type_}


class UpholdNormalizationTest(unittest.TestCase):
    """「成立 / 不成立 / 判不了」这三态的认法。"""

    def test_common_wordings_map_onto_three_states(self) -> None:
        for raw, want in (("支持", pr.UPHOLD_YES), ("一致", pr.UPHOLD_YES),
                          ("YES", pr.UPHOLD_YES), ("不支持", pr.UPHOLD_NO),
                          ("矛盾", pr.UPHOLD_NO), ("false", pr.UPHOLD_NO),
                          ("无法判断", pr.UPHOLD_UNKNOWN), ("未提及", pr.UPHOLD_UNKNOWN)):
            self.assertEqual(pr.norm_uphold(raw), want, raw)

    def test_unmappable_wording_is_kept_verbatim(self) -> None:
        """「基本成立」不能被猜成「成立」。

        猜过去的那一瞬，一条没人核验的结论就拿到了「未见异常」；留着原文则会在落点那一步
        变成「需人工」并写清为什么 —— 和 :func:`pia_pipeline.norm_satisfy` 同一条规矩。
        """
        self.assertEqual(pr.norm_uphold("基本成立"), "基本成立")
        self.assertEqual(pr.norm_uphold("  "), "")

    def test_not_is_not_read_as_a_prefix_of_no(self) -> None:
        self.assertEqual(pr.norm_uphold("不成立"), pr.UPHOLD_NO)
        self.assertEqual(pr.norm_uphold("成立"), pr.UPHOLD_YES)


class ReviewStatusTest(unittest.TestCase):
    """落点判定的**顺序**：表单 → 出处 → 结论。"""

    def test_unfilled_form_beats_a_supported_conclusion(self) -> None:
        """表单那一问空着时，模型答得再像是审了个不存在的东西。

        这一条排在最前面是有代价的（连出处都不核了），但让它流到「未见异常」等于给一张
        空白表单发合规通行证 —— 那个代价就是我们要防的事。
        """
        status, why = pr.review_status({"upheld": pr.UPHOLD_YES},
                                       cite=_cite(), uphold=pr.UPHOLD_YES, filled=False)
        self.assertEqual(status, pr.REVIEW_MANUAL)
        self.assertEqual(why, pr.NOT_FILLED_NOTE)

    def test_no_answer_is_the_model_not_replying(self) -> None:
        status, why = pr.review_status({}, cite=_cite(), uphold="", filled=True)
        self.assertEqual((status, why), (pr.REVIEW_MANUAL, "这一问模型没有回答"))

    def test_unverified_quote_cannot_set_the_conclusion(self) -> None:
        """出处不成立时按不成立的落点走：那句话可能是编的，照它判「有风险」会冤枉人。"""
        status, why = pr.review_status({"upheld": pr.UPHOLD_NO},
                                       cite=_cite(found=False, how=pipe.HOW_NOT_FOUND,
                                                  loc=""),
                                       uphold=pr.UPHOLD_NO, filled=True)
        self.assertEqual(status, pr.REVIEW_MANUAL)
        self.assertEqual(why, pipe.HOW_NOT_FOUND)

    def test_missing_reason_falls_back_to_a_plain_sentence(self) -> None:
        _, why = pr.review_status({"upheld": pr.UPHOLD_NO}, cite={"found": False},
                                  uphold=pr.UPHOLD_NO, filled=True)
        self.assertEqual(why, "出处不成立")

    def test_contradicted_answer_is_a_finding_not_a_failure(self) -> None:
        """「材料指向相反结论」是**有风险**，不是「AI 没干成活」。

        混成「需人工」的话，红线会淹在「材料没传全」的噪声里 —— 这两件事给合规人员的动作
        完全不同：前者要拦这一单，后者只要补材料。
        """
        status, why = pr.review_status({"upheld": pr.UPHOLD_NO}, cite=_cite(),
                                       uphold=pr.UPHOLD_NO, filled=True)
        self.assertEqual((status, why), (pr.REVIEW_RISK, ""))

    def test_supported_and_unknowable(self) -> None:
        self.assertEqual(pr.review_status({"upheld": pr.UPHOLD_YES}, cite=_cite(),
                                          uphold=pr.UPHOLD_YES, filled=True)[0],
                         pr.REVIEW_PASS)
        status, why = pr.review_status({"upheld": pr.UPHOLD_UNKNOWN}, cite=_cite(),
                                       uphold=pr.UPHOLD_UNKNOWN, filled=True)
        self.assertEqual((status, why), (pr.REVIEW_MANUAL, "材料判不了这一问"))

    def test_wording_outside_three_states_says_what_it_saw(self) -> None:
        """归不进三态时把那一句原话带出来：只回「需人工」，下一个人查不到为什么。"""
        status, why = pr.review_status({"upheld": "大概成立"}, cite=_cite(),
                                       uphold="大概成立", filled=True)
        self.assertEqual(status, pr.REVIEW_MANUAL)
        self.assertIn("归不进三态", why)
        self.assertIn("大概成立", why)


class AdviceLadderTest(unittest.TestCase):
    """档位由程序按固定阶梯算 —— 被审的那份材料不能给自己打分。"""

    def test_card_ladder(self) -> None:
        self.assertEqual(pr.advice_of_card(_card(status=pr.REVIEW_PASS)), "低")
        self.assertEqual(pr.advice_of_card(_card(status=pr.REVIEW_RISK)), "中")
        self.assertEqual(pr.advice_of_card(_card(status=pr.REVIEW_RISK,
                                                 redline=True)), "高")

    def test_manual_is_medium_not_high(self) -> None:
        """「判不了」说的是证据不够，不是查出了违规。

        抬成高会让「材料没传全」和「踩了红线」在报告上长得一模一样，而整单的建议档又是
        取最大值 —— 一处采集缺口就能把 58 问的单子抬成高风险。
        """
        self.assertEqual(pr.advice_of_card(_card(status=pr.REVIEW_MANUAL)), "中")

    def test_hard_ladder(self) -> None:
        self.assertEqual(pr.advice_of_hard(_row(hit=pipe.HIT_YES,
                                                grade=pk.GRADE_REDLINE)), "高")
        self.assertEqual(pr.advice_of_hard(_row(hit=pipe.HIT_YES,
                                                grade=pk.GRADE_ADVICE)), "中")
        self.assertEqual(pr.advice_of_hard(_row(hit=pipe.HIT_NO)), "低")

    def test_unknown_hard_rule_is_not_free(self) -> None:
        """程序判不了的确定性规则给「中」而不是「低」。

        方案对第一级的要求是零漏报，而漏报不只是「该报的没报」，还包括「没判出来却当它过了」。
        """
        self.assertEqual(pr.advice_of_hard(_row(hit=pipe.HIT_UNKNOWN)), "中")

    def test_overall_is_the_max_not_the_average(self) -> None:
        cards = [_card(f"D{i}") for i in range(4)] + [_card("D9", status=pr.REVIEW_RISK,
                                                            redline=True)]
        self.assertEqual(pr.overall_advice(cards, []), "高")
        self.assertEqual(pr.overall_advice([_card()], [_row(hit=pipe.HIT_UNKNOWN)]), "中")
        self.assertEqual(pr.overall_advice([_card()], [_row(hit=pipe.HIT_NO)]), "低")

    def test_overall_without_anything_is_low(self) -> None:
        self.assertEqual(pr.overall_advice([], []), "低")


class RosterCountTest(unittest.TestCase):
    """名单条数只从材料的表格行来。"""

    def test_rows_are_counted_and_the_header_is_not(self) -> None:
        doc = {"segments": [_seg("名单.xlsx · 「参与名单」表头", "姓名 ｜ 手机号", "table")]
                          + [_seg(f"名单.xlsx · 「参与名单」第 {i} 行", f"员工{i}", "table")
                             for i in range(2, 5)]
                          + [_seg("方案.txt · 第 1 行", "活动描述")]}
        got = pr.roster_from_doc(doc)
        self.assertEqual((got["count"], got["source"], got["why"]), (3, "名单.xlsx", ""))

    def test_truncated_material_gives_no_number(self) -> None:
        """截过的表数出来的是残表：拿它比人数会把「名单没传全」报成「人数不符」。"""
        doc = {"truncated": True,
               "segments": [_seg("名单.xlsx · 「参与名单」第 2 行", "员工1", "table")]}
        got = pr.roster_from_doc(doc)
        self.assertIsNone(got["count"])
        self.assertIn("截", got["why"])

    def test_no_table_gives_no_number(self) -> None:
        got = pr.roster_from_doc({"segments": [_seg("方案.txt · 第 1 行", "120 名员工")]})
        self.assertIsNone(got["count"])
        self.assertIn("没有表格行", got["why"])

    def test_two_tables_refuse_to_choose(self) -> None:
        """认不出哪一份是名单时不选一份「看起来像的」去比。

        凭感觉挑一份，规则引擎就会把一份看起来正常的错结论写进报告 —— 那正是
        :func:`pia_pipeline.gate_elements` 那段注释里说的「把幻觉变成结论的机器」。
        """
        doc = {"segments": [_seg("名单.xlsx · 「Sheet1」第 2 行", "员工1", "table"),
                            _seg("考勤.xlsx · 「Sheet1」第 2 行", "员工1", "table")]}
        got = pr.roster_from_doc(doc)
        self.assertIsNone(got["count"])
        self.assertIn("2 份材料", got["why"])
        self.assertIn("名单.xlsx", got["why"])


class DiffFactsTest(unittest.TestCase):
    """二次回传的字段 diff：重审范围由它定，所以它必须只认**真**变更。"""

    @staticmethod
    def _facts(*, form="OA-1", scenario="1", activity="新增人脸登录",
               q=None, doc=None, att=None) -> dict:
        return {"meta": {"form_id": form, "scenario": scenario, "activity_type": activity},
                "q": q if q is not None else {"D1-1": {"satisfy": "是", "reason": "甲"}},
                "doc": doc if doc is not None else {"roster_count": 120},
                "attachments": att if att is not None else ["方案.txt"]}

    def test_spacing_and_none_are_not_changes(self) -> None:
        """OA 整份重推时字段值常常没变，只是空格和 ``None``/``""`` 的写法不同。

        按原始对象比会把「什么都没改」判成「全都改了」，于是每一次二次回传都是全量重审 ——
        增量这一格等于白做，而且是悄悄白做：报告上只会多一句「重审 58 问」。
        """
        a = self._facts(q={"D1-1": {"satisfy": "是 ", "reason": None}})
        b = self._facts(q={"D1-1": {"satisfy": "是", "reason": ""}})
        self.assertEqual(pr.diff_facts(a, b)["changed"], [])

    def test_only_touched_questions_are_listed(self) -> None:
        """只有那一问的答复变了，重审范围就只有那一问。

        整组跟着重跑是最省事的写法，也是增量这一格白做的写法 —— 58 问里有 1 问整改，
        却为 8 问付一次模型的钱，报告上看不出差别，账单上看得出来。
        """
        a = self._facts(q={"D1-1": {"satisfy": "是", "reason": "甲"},
                           "D1-2": {"satisfy": "是", "reason": "乙"}})
        b = self._facts(q={"D1-1": {"satisfy": "否", "reason": "甲"},
                           "D1-2": {"satisfy": "是", "reason": "乙"}})
        got = pr.diff_facts(a, b)
        self.assertEqual(got["changed_qnos"], ["D1-1"])
        self.assertEqual(got["changed"], ["q.D1-1.satisfy"])

    def test_added_and_removed_questions_count(self) -> None:
        got = pr.diff_facts(self._facts(q={"D1-1": {"satisfy": "是"}}),
                            self._facts(q={"D1-2": {"satisfy": "是"}}))
        self.assertEqual(got["changed_qnos"], ["D1-1", "D1-2"])

    def test_attachment_list_is_order_insensitive(self) -> None:
        a = self._facts(att=["名单.xlsx", "方案.txt"])
        b = self._facts(att=["方案.txt", "名单.xlsx"])
        self.assertEqual(pr.diff_facts(a, b)["changed"], [])

    def test_element_change_is_not_a_material_change(self) -> None:
        """``doc.*``（抽出来的要素）变了不进 ``attachments_changed``。

        它影响的是第一级那些比字段的规则，而第一级每次都全跑；把它算成「材料变了」会让
        范围划分那一格误判成要逐问重审 —— 那是模型那一半的钱。
        """
        got = pr.diff_facts(self._facts(), self._facts(doc={"roster_count": 121}))
        self.assertEqual(got["changed"], ["doc.roster_count"])
        self.assertFalse(got["attachments_changed"])
        self.assertFalse(got["meta_changed"])

    def test_header_change_is_flagged_separately(self) -> None:
        """抬头（场景 / 活动类型）变了要单标一档：条文和案例的筛选范围跟着变了。"""
        got = pr.diff_facts(self._facts(), self._facts(activity="新增指纹登录"))
        self.assertTrue(got["meta_changed"])
        self.assertEqual(got["changed"], ["meta.activity_type"])

    def test_missing_side_is_tolerated(self) -> None:
        """首审没有基线时 ``before`` 是 ``None``：这不该炸，也不该回「没变更」。"""
        got = pr.diff_facts(None, self._facts())
        self.assertTrue(got["changed"])
        self.assertEqual(got["changed_qnos"], ["D1-1"])


class RiskViewTest(unittest.TestCase):
    """按表单位置收的那份高亮索引。"""

    def test_order_follows_the_form_not_the_risk(self) -> None:
        """这一格是给人对着表单逐格看的：按风险重排之后「第几栏」就和表单对不上了。"""
        cards = [_card("D1-1", position="一、活动描述 · 第 1 栏"),
                 _card("D1-2", position="二、数据处理 · 第 1 栏",
                       status=pr.REVIEW_RISK)]
        view = pr.risk_view(cards, [])
        self.assertEqual([v["position"] for v in view],
                         ["一、活动描述 · 第 1 栏", "二、数据处理 · 第 1 栏"])
        self.assertEqual(view[1]["risk"], 1)

    def test_missing_position_still_gets_a_slot(self) -> None:
        """问题项没写表单位置是常态：给一个看得见的落点，页面才不会一片空白。"""
        view = pr.risk_view([_card("D1-1", position="")], [])
        self.assertEqual(view[0]["position"], pr.NO_POSITION)

    def test_unhit_rules_leave_no_mark(self) -> None:
        view = pr.risk_view([], [_row(hit=pipe.HIT_NO)])
        self.assertEqual(view, [])

    def test_hit_rules_mark_their_positions_and_lift_the_slot(self) -> None:
        cards = [_card("D1-1", position="一、活动描述 · 第 1 栏")]
        rows = [_row("DR-1", hit=pipe.HIT_YES, grade=pk.GRADE_REDLINE,
                     positions=("一、活动描述 · 第 1 栏", "三、风险 · 第 2 栏"))]
        view = {v["position"]: v for v in pr.risk_view(cards, rows)}
        self.assertEqual(view["一、活动描述 · 第 1 栏"]["advice"], "高")
        self.assertEqual(view["一、活动描述 · 第 1 栏"]["conflicts"], 1)
        self.assertEqual(view["三、风险 · 第 2 栏"]["qnos"], [])
        self.assertEqual(view["三、风险 · 第 2 栏"]["rids"], ["DR-1"])

    def test_slot_carries_pointers_not_text(self) -> None:
        """只有编号和计数：正文在卡片清单里各有一份，抄第二处迟早两处说不同的话。"""
        slot = pr.risk_view([_card()], [_row()])[0]
        self.assertEqual(sorted(slot),
                         ["advice", "conflicts", "manual", "position", "qnos", "rids",
                          "risk"])
        self.assertNotIn("材料第 2 行写了试点范围", str(slot))

    def test_one_slot_per_question_having_the_same_position(self) -> None:
        view = pr.risk_view([_card("D1-1"), _card("D1-2", status=pr.REVIEW_MANUAL)], [])
        self.assertEqual(len(view), 1)
        self.assertEqual(view[0]["qnos"], ["D1-1", "D1-2"])
        self.assertEqual(view[0]["manual"], 1)


class SummarizeTest(unittest.TestCase):
    """那份账：分母一律是「该审的条数」，不是「模型答了几条」。"""

    def test_counts_and_rates(self) -> None:
        cards = [_card("D1-1"),
                 _card("D1-2", status=pr.REVIEW_RISK, uphold=pr.UPHOLD_NO),
                 _card("D2-1", status=pr.REVIEW_MANUAL,
                       cite=_cite(found=False, loc="")),
                 _card("D2-2", reused=True),
                 _card("D2-3", status=pr.REVIEW_MANUAL, cite={"found": False, "how": ""})]
        got = pr.summarize_review(cards, [_row("DR-1", hit=pipe.HIT_YES,
                                               grade=pk.GRADE_REDLINE),
                                          _row("DR-2", hit=pipe.HIT_UNKNOWN)])
        self.assertEqual((got["questions"], got["pass"], got["risk"], got["manual"]),
                         (5, 2, 1, 2))
        self.assertEqual((got["cite_ok"], got["cite_bad"]), (3, 2))
        self.assertEqual(got["cite_ok_rate"], 0.6)
        self.assertEqual((got["hard_rules"], got["conflicts"], got["hard_unknown"],
                          got["redline"], got["reused"]), (2, 1, 1, 1, 1))
        self.assertEqual(got["risk_qnos"], ["D1-2"])
        self.assertEqual(got["conflict_rids"], ["DR-1"])
        self.assertEqual(got["unknown_rids"], ["DR-2"])

    def test_cite_ok_is_counted_up_not_subtracted(self) -> None:
        """一张没跑过校验的卡（``cite`` 空）既不是成立也不是不成立：按减法会被算成成立。"""
        self.assertEqual(pr.summarize_review([_card(cite={})], [])["cite_ok"], 0)

    def test_empty_report_is_zero_not_a_crash(self) -> None:
        got = pr.summarize_review([], [])
        self.assertEqual((got["questions"], got["cite_ok_rate"]), (0, 0.0))


class RulesForUnitTest(unittest.TestCase):
    """每组只收本组相关的那几条条文。"""

    @staticmethod
    def _rule(rid: str, qnos: list[str] | None = None) -> dict:
        return {"rid": rid, "question_ids": qnos}

    def test_generic_rules_always_go(self) -> None:
        rules = [self._rule("SR-0"), self._rule("SR-1", ["D9-9"])]
        self.assertEqual([r["rid"] for r in pr.rules_for_unit(rules, ["D1-1"])], ["SR-0"])

    def test_only_rules_touching_this_unit(self) -> None:
        rules = [self._rule("SR-1", ["D1-1", "D1-2"]), self._rule("SR-2", ["D2-1"])]
        self.assertEqual([r["rid"] for r in pr.rules_for_unit(rules, ["D2-1"])], ["SR-2"])

    def test_no_rules_no_lines(self) -> None:
        self.assertEqual(pr.rules_for_unit([], ["D1-1"]), [])


class RenderLineTest(unittest.TestCase):
    """``basis`` 那两行：读起来像证据，就得真是证据。"""

    def test_position_is_printed_only_for_a_verified_quote(self) -> None:
        """出处不成立时印模型声称的位置 = 把一个没核验过的地址当成证据。"""
        line = pr.render_review_line(_card("D1-1", status=pr.REVIEW_MANUAL,
                                           cite={"found": False,
                                                 "how": pipe.HOW_NOT_FOUND,
                                                 "loc": "",
                                                 "claimed_loc": "名单.xlsx · 第 9 行"}))
        self.assertIn(pipe.HOW_NOT_FOUND, line)
        self.assertNotIn("第 9 行", line)

    def test_review_line_reads_as_one_line_per_question(self) -> None:
        line = pr.render_review_line(_card("D1-1", cite=_cite(loc="方案.txt · 第 2 行")))
        self.assertEqual(
            line, "D1-1｜已填「是」｜成立｜未见异常｜置信度高｜风险建议低"
                  "｜出处 方案.txt · 第 2 行")

    def test_reuse_is_visible_in_the_line(self) -> None:
        """增量重审的报告里，「这次查的」和「上次查的这次没变」是两个不同的动作。"""
        self.assertIn("沿用上次结论", pr.render_review_line(_card(reused=True)))
        self.assertNotIn("沿用上次结论", pr.render_review_line(_card()))

    def test_empty_form_row_is_shown_as_empty(self) -> None:
        self.assertIn("已填「（空）」", pr.render_review_line(_card(stated="")))

    def test_unhit_rule_does_not_advertise_its_action(self) -> None:
        """不命中却印「标硬冲突」，读的人以为真出了冲突。"""
        miss = pr.render_hard_line(_row(hit=pipe.HIT_NO))
        hit = pr.render_hard_line(_row(hit=pipe.HIT_YES, grade=pk.GRADE_REDLINE))
        self.assertNotIn("标硬冲突", miss)
        self.assertIn("标硬冲突", hit)
        self.assertIn("红线", hit)
        self.assertIn("置信度高", hit)
        self.assertIn("出处 个保法 第五十五条", hit)

    def test_unknown_rule_still_gets_a_line(self) -> None:
        """零漏报在报告上的体现不是「只列命中的」，而是「查过的每一条都有一行落点」。"""
        line = pr.render_hard_line(_row(hit=pipe.HIT_UNKNOWN))
        self.assertTrue(line.startswith("规则｜DR-1｜名单人数超线｜判不了"))


class DisclaimerTest(unittest.TestCase):
    """那一句免责是契约字段，不是页面文案：报告会被人转发。"""

    def test_disclaimer_is_a_constant_sentence(self) -> None:
        self.assertEqual(pr.DISCLAIMER, "预审建议，最终以人工审批结论为准")

    def test_levels_are_the_three_named_ones(self) -> None:
        self.assertEqual(pr.RISK_LEVELS, ("低", "中", "高"))
        self.assertEqual(sorted(pr.RISK_RANK, key=pr.RISK_RANK.get), ["低", "中", "高"])

    def test_the_unfilled_note_is_one_sentence_in_one_place(self) -> None:
        """同一件事在两处各写一句，早晚会一个说「无从审起」一个说「没法审」。"""
        self.assertIn("还没填", pr.NOT_FILLED_NOTE)


if __name__ == "__main__":
    unittest.main(verbosity=2)
