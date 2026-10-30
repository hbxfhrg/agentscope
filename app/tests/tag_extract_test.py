# -*- coding: utf-8 -*-
"""标签提取流程测试：把「模型会犯的错」逐个演一遍。

跑法::

    python app/tests/tag_extract_test.py
    python -m unittest tests.tag_extract_test   （在 app/ 目录下）

分三块：

1. **纯规则**（不起流程、不打模型）：切句编号、字数裁剪、逐项修复 —— 这块是拆流程
   的全部理由：原来靠 prompt 里的红线求模型自律，现在由代码判定；
2. **调用编排**（假 ``chat_with_retry``）：整组一轮 + 缺项定向追问一轮，追问只问缺的那几个；
3. **整条流程**（内存 store + 假模型）：模型全答对、模型全失败、模型返回不是 JSON
   三种结局，最终都必须给出 21 个维度对象，并把缺与补记进 quality。

刻意不测「模型答得准不准」—— 那是第 4 层实测对照的事（scripts/verify_flow.py）。
"""
import json
import os
import re
import sys
import unittest
from unittest import mock
from unittest.async_case import IsolatedAsyncioTestCase

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from common import llm_client as ll  # noqa: E402
from flows.engine import FlowFailure, MockStore  # noqa: E402
from flows.tag_extract import rules  # noqa: E402
from flows.tag_extract.dimensions import (  # noqa: E402
    DIMENSIONS, GROUPS, SUMMARY_TAGS, checklist_ids, counts, group_dim_ids,
    require_consistent, self_check, summary_node,
)
from flows.tag_extract.steps import build_flow  # noqa: E402

DIALOG = """
客户：我想看看GL8，预算大概二十多万吧。
员工：我们有GL8陆尊和全新GL8陆尊，您是要燃油的还是新能源的？
客户：我在考虑插混，另外也看了腾势D9，那个便宜些。
员工：插混我们现在没有现车，增程的倒是有。
客户：增程也行，我就是想知道油耗高不高，空间够不够坐第三排。
员工：您要是喜欢这个颜色，黑色现车就有，白色要等。
客户：红色有吗？我先回去和老婆商量一下，下个月应该能定。
""".strip()


def _turns(text: str = DIALOG) -> list[dict]:
    return rules.split_turns(text)


def _repair(payload, group_key: str, text: str = DIALOG):
    return rules.repair_items(payload, group_key, _turns(text))


def _item(did: str, value, refs=(1,)):
    return {"id": did, "value": value, "is_match": True, "remarks": "", "refs": list(refs)}


# ---------------------------------------------------------------------------
# 1. 纯规则
# ---------------------------------------------------------------------------

class SplitTurnsTest(unittest.TestCase):
    def test_inline_markers_still_split(self):
        """转写里「。员工：」紧挨着上一句，不能因为不在行首就漏切。"""
        turns = rules.split_turns("客户：要多少钱？员工：八万八。客户：那我来一台。")
        self.assertEqual([t["speaker"] for t in turns], ["客户", "员工", "客户"])
        self.assertEqual([t["no"] for t in turns], [1, 2, 3])
        self.assertTrue(rules.is_customer(turns[0]))
        self.assertFalse(rules.is_customer(turns[1]))

    def test_no_marker_falls_back_to_lines(self):
        turns = rules.split_turns("第一行\n第二行\n\n第三行")
        self.assertEqual(len(turns), 3)
        self.assertFalse(rules.speakers_known(turns))

    def test_preamble_before_first_marker_is_kept(self):
        turns = rules.split_turns("2026-10-01 门店录音\n客户：看看GL8\n员工：好的")
        self.assertEqual(turns[0]["speaker"], "未知")
        self.assertEqual(turns[0]["text"], "2026-10-01 门店录音")
        self.assertEqual(len(turns), 3)


class QuoteBackfillTest(unittest.TestCase):
    def test_refs_filled_verbatim_from_source(self):
        turns = _turns()
        q = rules.backfill_quotes(turns, [1, 3])
        self.assertIn("我想看看GL8", q)
        self.assertIn("腾势D9", q)
        self.assertIn(";", q)          # 文档要求多句用 ; 分隔

    def test_out_of_range_refs_are_dropped_not_fabricated(self):
        turns = _turns()
        self.assertEqual(rules.backfill_quotes(turns, [99]), "")
        # 有合法编号时，越界的那个不会把整条证据带崩
        self.assertIn("GL8", rules.backfill_quotes(turns, [1, 999]))

    def test_verbatim_accepted_when_no_refs(self):
        self.assertEqual(rules.backfill_quotes(_turns(), [], "客户原话"), "客户原话")


class BudgetTrimTest(unittest.TestCase):
    def test_small_dialogue_is_not_touched(self):
        turns = _turns()
        block, stats = rules.render_turns_within_budget(turns, 20000)
        self.assertEqual(stats["dropped"], 0)
        self.assertEqual(stats["truncated"], 0)
        self.assertIn("[7] 客户：", block)

    def test_tight_budget_drops_staff_noise_before_customer_words(self):
        """预算放不下时先删员工自说自话，客户的话要留住。"""
        text = "客户：我要GL8。\n" + "\n".join(
            f"员工：{'推销话术' * 20}{i}" for i in range(30)) + "\n客户：预算十五万。"
        turns = rules.split_turns(text)
        block, stats = rules.render_turns_within_budget(turns, 400)
        self.assertLessEqual(len(block), 400)
        self.assertGreater(stats["dropped"], 0)
        self.assertIn("我要GL8", block)
        self.assertIn("预算十五万", block)

    def test_numbering_survives_trimming(self):
        """裁掉几句不影响其余编号 —— 模型引用的编号仍然解析得到。"""
        turns = _turns()
        block, stats = rules.render_turns_within_budget(turns, 160)
        self.assertGreater(stats["dropped"], 0)         # 确实裁掉了整句
        nos = [int(n) for n in re.findall(r"\[(\d+)\]", block)]
        self.assertGreater(len(nos), 1)
        self.assertEqual(nos, sorted(set(nos)))         # 保留原编号，不重新排成 1..n
        for no in nos:                                  # 编号仍然指回原来那一句
            self.assertIn(turns[no - 1]["text"][:4], block)


class RepairItemsTest(unittest.TestCase):
    def test_missing_dimension_is_reported_not_invented(self):
        """缺的就说缺，交给核对表补 —— 修复这一步不许自己编「未提及」凑数。"""
        items, notes, missing = _repair({"items": [_item("1672", "20万以上")]}, "money")
        self.assertEqual([i["id"] for i in items], ["1672"])
        self.assertEqual(missing, ["1723", "1724", "1725"])
        self.assertFalse(any(i["value"] == "未提及" for i in items))
        self.assertEqual(notes, [])          # 没违规也没动过值，账本就该是空的

    def test_comma_merged_multi_value_is_split(self):
        """1721 写成「价格,空间」是文档点名的错法，程序拆成两个对象。"""
        items, notes, missing = _repair(
            {"items": [_item("1721", "价格,空间"), _item("1722", "预算资金"),
                       _item("1730", "积极")]}, "need")
        self.assertEqual([i["value"] for i in items if i["id"] == "1721"], ["价格", "空间"])
        self.assertEqual(missing, [])
        self.assertIn("split", [n["action"] for n in notes])

    def test_illegal_enum_value_is_rejected(self):
        """文档明令「严禁返回列表外的值（舒适、豪华）」。"""
        items, notes, missing = _repair(
            {"items": [_item("1721", "舒适"), _item("1722", "预算资金"),
                       _item("1730", "积极")]}, "need")
        self.assertEqual([i["id"] for i in items if i["id"] == "1721"], [])
        self.assertIn("1721", missing)
        self.assertTrue(any(n["action"] == "drop" and "不在取值范围" in n["why"] for n in notes))

    def test_single_value_dimension_keeps_only_one_object(self):
        items, notes, _ = _repair(
            {"items": [_item("1672", "20万以上"), _item("1672", "15-20万"),
                       _item("1723", "贷款"), _item("1724", "有置换"),
                       _item("1725", "零息")]}, "money")
        got = [i for i in items if i["id"] == "1672"]
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["value"], "20万以上")
        self.assertIn("dedupe", [n["action"] for n in notes])

    def test_multi_value_over_cap_is_trimmed(self):
        items, notes, _ = _repair(
            {"items": [_item("1721", "价格"), _item("1721", "空间"),
                       _item("1721", "配置"), _item("1721", "安全"),
                       _item("1721", "油耗"),
                       _item("1722", "预算资金"), _item("1730", "积极")]}, "need")
        self.assertLessEqual(len([i for i in items if i["id"] == "1721"]), 3)
        self.assertIn("trim", [n["action"] for n in notes])

    def test_color_dimension_rules(self):
        """1720：非黑白灰必须写成「其他(颜色名)」；照抄占位符算不合格。"""
        cases = {
            "黑": "黑", "其他(橙色)": "其他(橙色)", "橙色": "其他(橙色)",
            "其它（黑色）": "黑", "其他(具体颜色)": None,
        }
        for raw, want in cases.items():
            items, notes, missing = _repair(
                {"items": [_item("1720", raw), _item("1669", "GL8陆尊燃油版"),
                           _item("1718", "高配"), _item("1719", "插混")]}, "intent")
            got = [i for i in items if i["id"] == "1720"]
            if want is None:
                self.assertEqual(got, [], raw)
                self.assertIn("1720", missing)
            else:
                self.assertEqual(got[0]["value"], want, raw)

    def test_our_own_models_are_not_competitors(self):
        """1683 里混进本品车型要拦；逗号连的清单要先拆再拦，别连累真竞品。"""
        items, notes, _ = _repair(
            {"items": [_item("1683", "腾势D9,别克GL8"), _item("1727", "觉得贵")]}, "rival")
        self.assertEqual([i["value"] for i in items if i["id"] == "1683"], ["腾势D9"])
        self.assertTrue(any(n["action"] == "drop" and "本品" in n["why"] for n in notes))

    def test_open_sentence_is_not_split_into_pieces(self):
        """顾虑点是一句完整评价，逗号是正常停顿 —— 拆成三段就把原文弄坏了。"""
        items, notes, _ = _repair(
            {"items": [_item("1683", "腾势D9"),
                       _item("1727", "价格比虹桥那边贵，交付还要等，售后我也不放心")]}, "rival")
        got = [i["value"] for i in items if i["id"] == "1727"]
        self.assertEqual(len(got), 1)
        self.assertIn("售后我也不放心", got[0])

    def test_documented_synonyms_are_normalised(self):
        cases = {("money", "1723", "分期", "贷款"),
                 ("intent", "1718", "顶配", "高配"),
                 ("intent", "1719", "增程式", "增程"),
                 ("base", "1685", "老婆", "家人"),
                 ("action", "1687", "试驾", "试乘试驾"),
                 ("action", "1728", "马上", "2周以内")}
        for group, did, raw, want in cases:
            payload = {"items": [_item(did, raw)] + [
                _item(other, "未提及") for other in group_dim_ids(group) if other != did]}
            items, _, _ = _repair(payload, group)
            got = [i["value"] for i in items if i["id"] == did]
            self.assertEqual(got, [want], f"{did} {raw}")

    def test_budget_phrases_follow_the_documents_own_bands(self):
        """「20多万 / 十七八万 / 15万左右」都是文档逐条写过的说法，按它的档归位。"""
        cases = {"20多万": "20万以上", "十七八万": "15-20万", "十来万": "10-15万",
                 "预算大概15-20万": "15-20万", "不限预算": "20万以上", "25万": "20万以上"}
        for raw, want in cases.items():
            payload = {"items": [_item("1672", raw)] + [
                _item(d, "未提及") for d in group_dim_ids("money") if d != "1672"]}
            items, _, _ = _repair(payload, "money", f"客户：{raw}。")
            self.assertEqual([i["value"] for i in items if i["id"] == "1672"], [want], raw)

    def test_attitude_dimension_never_becomes_未提及(self):
        """1730 值域只有三档，缺项时兜底是「无法判定」，不是「未提及」。"""
        items, _, missing = _repair({"items": [_item("1730", "")]}, "need")
        self.assertIn("1730", missing)          # 这里先报缺，交给核对表兜底
        from flows.tag_extract.dimensions import dim, fallback_item
        filled = fallback_item(dim("1730"), "补齐")
        self.assertEqual(filled["value"], "无法判定")
        self.assertTrue(filled["is_match"])

    def test_out_of_range_ref_is_booked(self):
        _, notes, _ = _repair({"items": [_item("1672", "20万以上", refs=[1, 88])]}, "money")
        self.assertIn("ref_out_of_range", [n["action"] for n in notes])

    def test_old_prompt_envelope_is_still_accepted(self):
        """模型照旧 prompt 输出 detailed_extraction 时也收得下。"""
        items, _, _ = _repair(
            {"detailed_extraction": [_item("1672", "20万以上")]}, "money")
        self.assertEqual([i["id"] for i in items], ["1672"])

    def test_foreign_group_id_is_dropped(self):
        _, notes, _ = _repair({"items": [_item("1721", "价格")]}, "money")
        self.assertTrue(any(n["action"] == "drop" and "不是本组" in n["why"] for n in notes))

    def test_every_item_has_the_documented_fields(self):
        items, _, _ = _repair({"items": [_item("1672", "20万以上")]}, "money")
        for it in items:
            self.assertEqual(
                set(it) - {"_refs"},
                {"id", "dimension", "is_match", "value", "remarks", "original_utterances"})


class SummaryRepairTest(unittest.TestCase):
    def setUp(self):
        self.tag = next(t for t in SUMMARY_TAGS if t["key"] == "竞品对比")
        self.turns = _turns()

    def test_good_summary(self):
        item, issues = rules.repair_summary(
            {"value": "客户在比腾势D9（依据[3]）", "remarks": "有竞品", "refs": [3]},
            self.tag, self.turns)
        self.assertTrue(item["is_match"])
        self.assertEqual(item["id"], "1690")
        self.assertIn("腾势D9", item["original_utterances"])
        self.assertEqual(issues, [])

    def test_empty_value_becomes_is_match_false(self):
        item, issues = rules.repair_summary({"value": "  "}, self.tag, self.turns)
        self.assertFalse(item["is_match"])
        self.assertEqual(item["value"], "")
        self.assertTrue(issues)

    def test_over_long_summary_is_cut_and_booked(self):
        item, issues = rules.repair_summary(
            {"value": "长" * 800, "refs": []}, self.tag, self.turns)
        self.assertLessEqual(len(item["value"]), 601)
        self.assertIn("超 600 字", issues[0])

    def test_unrecognisable_shape_returns_empty_with_reason(self):
        item, issues = rules.repair_summary("一段纯文本", self.tag, self.turns)
        self.assertFalse(item["is_match"])
        self.assertTrue(issues)

    def test_no_fact_tag_is_skipped_without_calling_model(self):
        tag = next(t for t in SUMMARY_TAGS if t["key"] == "预算与购车方式")
        items = [{"id": d, "value": "未提及", "_refs": []} for d in tag["dims"]]
        self.assertTrue(rules.related_all_missing(tag, items))


class PromptShapeTest(unittest.TestCase):
    def test_group_prompt_carries_red_lines_and_only_its_own_dims(self):
        system, user = rules.build_group_prompt("need", "[1] 客户：贵")
        self.assertIn("严禁逻辑映射", system)
        self.assertIn("只输出一个 JSON 对象", system)
        for did in group_dim_ids("need"):
            self.assertIn(f"### 维度 {did}", user)
        self.assertNotIn("### 维度 1669", user)      # 别组的不许混进来

    def test_retry_prompt_asks_only_for_missing_dims(self):
        system, user = rules.build_group_prompt(
            "need", "[1] 客户：贵", only_ids=["1730"], why="1730 值域漂移")
        self.assertIn("### 维度 1730", user)
        self.assertNotIn("### 维度 1721", user)
        self.assertIn("【上一次输出不合格】", user)
        self.assertIn("1730 值域漂移", user)

    def test_red_lines_cover_the_three_doc_bans(self):
        """红线 A/B/C 里必须留有：不推理、只认客户、不许合并多值。"""
        joined = rules.RED_LINES
        self.assertIn("置换≠贷款", joined)
        self.assertIn("只认客户", joined)
        self.assertIn("严禁写成「价格,空间」", joined)

    def test_summary_without_dialogue_still_gets_evidence_backfilled(self):
        """总结不带原文，证据却照样回填得出来。

        模型抄的是 ``{facts}`` 每行末尾那个编号，句子由程序按编号从原文取 —— 所以
        「让模型再读一遍 1.5 万字」对结论没有任何贡献，只贡献账单。这一条钉的就是
        把总结模板里的 {dialogue} 删掉这件事安不安全。
        """
        tag = next(t for t in SUMMARY_TAGS if t["key"] == "核心需求")
        turns = rules.split_turns(DIALOG)
        block = rules.turns_block(turns)[0]
        facts = "- 1721 关注点：价格（依据 [3]）"
        _system, user = rules.build_summary_prompt(tag, facts, block)
        self.assertIn("依据 [3]", user)
        self.assertNotIn("腾势D9", user)          # 原文一句都没送给模型
        item, issues = rules.repair_summary({"value": "客户最在意价格[3]", "refs": [3],
                                             "remarks": ""}, tag, turns)
        self.assertEqual(issues, [])
        self.assertIn("腾势D9", item["original_utterances"])   # 程序按编号回填了第 3 句

    def test_dialogue_is_the_common_prefix_of_the_six_groups(self):
        """六个分组的 user 段共享同一段对话前缀：隐式缓存按公共前缀命中。

        顺序一旦挪回末尾，前缀就变成「编号 + 各组的维度定义」，每组都不一样 —— 实测
        占单次输入 87~93% 的那部分要付六遍原价。
        """
        prepared = rules.load_dialogue(DIALOG)
        heads = {rules.build_group_prompt(g["key"], prepared["turns_text"])[1][:120]
                 for g in GROUPS}
        self.assertEqual(len(heads), 1, "六组的 user 段开头必须逐字相同，否则前缀白写")
        self.assertTrue(next(iter(heads)).startswith("【销售对话】"))

    def test_dimensions_data_is_self_consistent(self):
        """这份数据自己得讲得圆：个数、分组、值域、兜底互相不打架。

        以前是一条一条写死的等式（``len(DIMENSIONS) == 21``），加一维就得回来改断言；
        现在个数从数据取，真正的保证来自 ``self_check()`` —— 它把「改了数据会静默丢
        维度」那几类都收成一个错误清单。
        """
        n = counts()
        self.assertEqual(len(DIMENSIONS), n["dimensions"])
        self.assertEqual(checklist_ids(), [d["id"] for d in DIMENSIONS])
        self.assertEqual(len(set(checklist_ids())), n["dimensions"], "维度 id 不能重复")
        self.assertEqual(sum(len(group_dim_ids(g["key"])) for g in GROUPS),
                         n["dimensions"], "每一维都得归进某个组，不然核对表只能补未提及")
        self.assertEqual(len(SUMMARY_TAGS), n["summary_tags"])
        report = self_check()
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["warnings"], [],
                         "有维度没被任何总结标签引用 —— 确认了再加一条 dims")
        for d in DIMENSIONS:
            if d["mode"] == "single":
                self.assertNotIn("max", d)
            self.assertTrue(d["spec"].strip(), d["id"])
            if rules.is_closed(d):
                # 闭集维度必须有合法兜底：绝大多数是「未提及」，
                # 态度那一维只有三档，兜底是它自己值域里的「无法判定」。
                self.assertTrue(d["values"], d["id"])
                self.assertIn(d.get("fallback") or "未提及", d["values"], d["id"])

    def test_adding_a_group_or_tag_grows_the_flow_by_itself(self):
        """加一个分组 / 一个总结标签 = 只改数据：流程自己多一个并行子步，核对表跟着长。

        这条是冲着「并行结点是不是写死的方法」来的。做法是临时往三份列表里各加一条
        （``steps.py`` / ``prompt_parts.py`` 拿的是同一批列表对象），重建流程看结构，
        再把数据还原。加完之后：并行组里多一个子步、汇合那两步的依赖里也带上它 ——
        依赖是 ``build_flow()`` 现场生成的，不是 import 时抄的一份。
        """
        n = counts()
        base = build_flow().steps_info()
        fake_dim = {"id": "9001", "name": "临时维度", "group": "tempgroup",
                    "mode": "single", "values": ["未提及"], "spec": "只是测试用的占位规则"}
        fake_group = {"key": "tempgroup", "label": "临时分组", "desc": "测扇出用的组"}
        fake_tag = {"key": "临时标签", "name": "临时标签", "fn": "tempcheck", "id": None,
                    "dims": ["9001"], "desc": "测扇出用的标签"}
        try:
            DIMENSIONS.append(fake_dim)
            GROUPS.append(fake_group)
            SUMMARY_TAGS.append(fake_tag)
            grown = build_flow().steps_info()
            names = [s["name"] for s in grown]
            self.assertEqual(len(grown), len(base) + 2, "分组和标签各带出一个并行子步")
            self.assertIn("extract_tempgroup", names)
            self.assertIn("summary_tempcheck", names)
            self.assertEqual(counts()["dimensions"], n["dimensions"] + 1)
            self.assertEqual(checklist_ids()[-1], "9001", "核对表就是这份列表的顺序")
            # 并行组的中文名字上的个数也是现算的
            par = [s for s in grown if s["kind"] == "parallel"]
            self.assertIn(f"{n['dimensions'] + 1} 个维度分 {n['groups'] + 1} 组",
                          par[0]["name"])
            self.assertIn(f"{n['summary_tags'] + 1} 个标签", par[1]["name"])
            # 汇合两步的依赖必须也认这个新伙伴，否则它还没跑完就已经按「没值」补空
            flow = build_flow()
            merge_requires = flow.find_step("merge_extraction")._flow_step["requires"]
            self.assertIn("extract_tempgroup", merge_requires)
            assemble_requires = flow.find_step("assemble_result")._flow_step["requires"]
            self.assertIn("summary_tempcheck", assemble_requires)
        finally:
            DIMENSIONS.remove(fake_dim)
            GROUPS.remove(fake_group)
            SUMMARY_TAGS.remove(fake_tag)
            self.assertEqual(counts(), n, "还原没做干净会污染后面的用例")
        self.assertEqual([s["name"] for s in build_flow().steps_info()],
                         [s["name"] for s in base])


class SelfCheckTest(unittest.TestCase):
    """自检要拦住的情形 —— 每一种都是「跑起来不报错、结果里静静少一块」的那种。

    写法是临时改一条数据、断言 ``self_check()`` 报了哪一条，再把那一条改回去。
    """

    def dim(self, did: str) -> dict:
        return next(x for x in DIMENSIONS if x["id"] == did)

    def patch(self, target: dict, **fields):
        """临时改几个字段，用例结束原样还回去（改前没有这个键，还完也没有）。

        注意存的是**改之前**的值：把 ``fields`` 里那个新值存下来再「还原」，等于用
        清理动作把补丁又打了一遍 —— 这条用例自己过，但后面的用例跑在脏数据上。
        """
        saved = {k: (target.get(k), k in target) for k in fields}
        target.update(fields)

        def restore():
            for k, (old, existed) in saved.items():
                if existed:
                    target[k] = old
                else:
                    target.pop(k, None)
        self.addCleanup(restore)

    def test_group_typo_is_an_error_not_a_silent_未提及(self):
        """group 拼错：这一维不会被任何一次提取读到，却照样出现在核对表上（永远是空）。"""
        self.patch(self.dim("1672"), group="no_such_group")
        report = self_check()
        self.assertFalse(report["ok"])
        self.assertTrue([e for e in report["errors"] if "1672" in e and "group" in e],
                        report["errors"])

    def test_empty_group_is_an_error(self):
        """空分组会为它发一次不问问题的模型调用。"""
        fake = {"key": "emptyg", "label": "空组", "desc": "没有维度的一组"}
        GROUPS.append(fake)
        self.addCleanup(GROUPS.remove, fake)
        report = self_check()
        self.assertTrue([e for e in report["errors"] if "emptyg" in e], report["errors"])

    def test_tag_referencing_unknown_dim_is_an_error(self):
        tag = SUMMARY_TAGS[0]
        self.patch(tag, dims=list(tag["dims"]) + ["9999"])
        report = self_check()
        self.assertTrue([e for e in report["errors"] if "9999" in e], report["errors"])

    def test_fallback_outside_the_domain_is_an_error(self):
        """兜底值不在值域里：程序自己补齐的那一行会被自己的校验判非法。"""
        self.patch(self.dim("1672"), fallback="十四万以内")
        report = self_check()
        self.assertTrue([e for e in report["errors"] if "1672" in e and "兜底" in e],
                        report["errors"])

    def test_alias_pointing_outside_the_domain_is_an_error(self):
        d = self.dim("1672")
        self.patch(d, aliases={**(d.get("aliases") or {}), "随便多少": "十四万以内"})
        report = self_check()
        self.assertTrue([e for e in report["errors"] if "同义词" in e], report["errors"])

    def test_two_tags_sharing_a_step_name_is_an_error(self):
        """步骤名撞车：引擎按步骤名落库，后一个会把前一个的结果盖掉。"""
        self.patch(SUMMARY_TAGS[1], fn=SUMMARY_TAGS[0]["fn"])
        report = self_check()
        self.assertTrue([e for e in report["errors"] if "共用步骤名" in e], report["errors"])

    def test_unreferenced_dimension_is_a_warning_not_an_error(self):
        """没被任何标签引用：维度照样抽、照样交回，只是进不了总结 —— 提醒，不拦路。"""
        did = DIMENSIONS[-1]["id"]
        saved = {t["key"]: list(t["dims"]) for t in SUMMARY_TAGS}
        for t in SUMMARY_TAGS:
            t["dims"] = [x for x in t["dims"] if x != did]

        def restore():
            for t in SUMMARY_TAGS:
                t["dims"] = saved[t["key"]]
        self.addCleanup(restore)
        report = self_check()
        self.assertTrue(report["ok"], report["errors"])
        self.assertTrue([w for w in report["warnings"] if did in w], report["warnings"])

    def test_build_flow_refuses_an_inconsistent_list(self):
        """不一致时 ``build_flow()`` 直接抛 —— 启动、rescan、提交任务三条路都在这儿红。"""
        tag = SUMMARY_TAGS[0]
        saved = list(tag["dims"])
        tag["dims"] = ["不存在的编号"]
        self.addCleanup(tag.__setitem__, "dims", saved)
        with self.assertRaises(ValueError) as cm:
            build_flow()
        self.assertIn("不一致", str(cm.exception))
        tag["dims"] = saved
        # 改回来就好了：这一层不是「跑一次试试」，是当场判定
        self.assertTrue(require_consistent()["ok"])


# ---------------------------------------------------------------------------
# 2~3. 假模型：调用编排与整条流程
# ---------------------------------------------------------------------------

class FakeModel:
    """按 prompt 里出现的维度编号造返回，用 plan 指定「这一维答成什么样」。

    plan 值可以是字符串（直接当 value）、None（这一维不给）、
    或 ``{"value": ..., "refs": [...]}``。总结用 summary 计划。
    """

    def __init__(self, plan=None, summary=None, broken=False):
        self.plan = plan or {}
        self.summary = summary if summary is not None else "客户主要看 GL8（依据[1]）"
        self.broken = broken
        self.calls: list[dict] = []

    async def __call__(self, system, user, **kw):
        parse = kw.get("parse")
        validate = kw.get("validate")
        attempts = kw.get("max_retries", 1)
        self.calls.append({"user": user, "system": system, "retry": "【上一次输出不合格】" in user,
                           "model": kw.get("model"),
                           "thinking": kw.get("enable_thinking"),
                           "usage_out": kw.get("usage_out")})
        # 真客户端会往这个桶里记 token；假模型照样记，流程侧的账才不是空转出来的
        if isinstance(kw.get("usage_out"), dict):
            ll.add_usage(kw["usage_out"], {
                "model": kw.get("model") or "qwen-max",
                "usage": {"prompt_tokens": 1200, "completion_tokens": 60,
                          "total_tokens": 1260,
                          "prompt_tokens_details": {"cached_tokens": 1100}}})
        if self.broken:
            return {"ok": False, "error": "模型没理我", "attempts": attempts,
                    "usage": kw.get("usage_out") or {}}
        raw = ("不是 JSON" if self.broken == "json" else self._answer(user))
        try:
            data = parse(raw)
        except Exception as exc:
            self.calls[-1]["parse_error"] = str(exc)
            return {"ok": False, "error": str(exc), "attempts": attempts,
                    "usage": kw.get("usage_out") or {}}
        if validate and not validate(data):
            return {"ok": False, "error": "校验不过", "attempts": attempts,
                    "usage": kw.get("usage_out") or {}}
        return {"ok": True, "result": data, "attempts": 1,
                "usage": kw.get("usage_out") or {}}

    def _answer(self, user: str) -> str:
        if "标签名称：" in user:
            return json.dumps({"value": self.summary, "remarks": "", "refs": [1]},
                              ensure_ascii=False)
        ids = [m for m in rules.re.findall(r"### 维度 (\d{4})", user)]
        items = []
        for did in ids:
            if did in self.plan and self.plan[did] is None:
                continue
            spec = self.plan.get(did, {"value": "未提及", "refs": []})
            if isinstance(spec, str):
                spec = {"value": spec, "refs": [1]}
            items.append({"id": did, "value": spec["value"], "is_match": True,
                          "remarks": spec.get("remarks", ""),
                          "refs": spec.get("refs", [])})
        return json.dumps({"items": items}, ensure_ascii=False)


class OrchestrationTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._real = rules.chat_with_retry
        rules.chat_with_retry = self.fake = FakeModel()

    async def asyncTearDown(self):
        rules.chat_with_retry = self._real

    async def test_group_call_then_targeted_retry_only_for_missing(self):
        self.fake.plan = {"1721": None, "1722": "预算资金", "1730": "积极"}
        prepared = rules.load_dialogue(DIALOG)
        out = await rules.extract_group("need", prepared["turns"], prepared["turns_text"])
        values = {i["id"]: i["value"] for i in out["items"]}
        self.assertNotIn("1721", values)          # 补「未提及」是核对表那一步的事
        self.assertEqual(out["missing"], ["1721"])
        self.assertEqual(len(self.fake.calls), 2)
        self.assertTrue(self.fake.calls[1]["retry"])
        self.assertIn("### 维度 1721", self.fake.calls[1]["user"])
        self.assertNotIn("### 维度 1730", self.fake.calls[1]["user"])  # 已经判对的不再问
        self.assertIn("missing", [n["action"] for n in out["notes"]])

    async def test_every_attempt_is_billed_into_the_group(self):
        """定向追问那一遍也在这组的账上：重试不便宜，报表得说实话。"""
        self.fake.plan = {"1730": "说不好"}          # 值域外的写法 → 缺项 → 追问一轮
        prepared = rules.load_dialogue(DIALOG)
        out = await rules.extract_group("need", prepared["turns"], prepared["turns_text"])
        self.assertEqual(len(self.fake.calls), 2)
        self.assertEqual(out["usage"]["calls"], 2)
        self.assertEqual(out["usage"]["prompt"], 2400)
        self.assertEqual(out["usage"]["cached"], 2200)
        self.assertIn("thinking", out)

    async def test_model_name_follows_the_chain_down_to_the_client(self):
        """节点没配过模型时落回设置中心，设置中心留空时落回 DASHSCOPE_MODEL。"""
        prepared = rules.load_dialogue(DIALOG)
        with mock.patch.dict(os.environ, {"DASHSCOPE_MODEL": "qwen3.8-flash"}):
            await rules.extract_group("rival", prepared["turns"], prepared["turns_text"])
        self.assertEqual(self.fake.calls[0]["model"], "qwen3.8-flash")
        # 后台流程、客户看不到中间过程：默认不发思考，除非节点或设置中心表态
        self.assertIs(self.fake.calls[0]["thinking"], False)
        self.assertEqual(self.fake.calls[0]["usage_out"]["model"], "qwen3.8-flash")

    async def test_all_group_dims_answered_skips_retry(self):
        prepared = rules.load_dialogue(DIALOG)
        out = await rules.extract_group("rival", prepared["turns"], prepared["turns_text"])
        self.assertEqual(len(self.fake.calls), 1)
        self.assertEqual(out["missing"], [])
        self.assertEqual(len(out["items"]), 2)

    async def test_summary_skipped_when_no_fact(self):
        tag = next(t for t in SUMMARY_TAGS if t["key"] == "预算与购车方式")
        items = [{"id": d, "dimension": d, "value": "未提及", "_refs": [], "is_match": True,
                  "remarks": "", "original_utterances": ""} for d in tag["dims"]]
        prepared = rules.load_dialogue(DIALOG)
        out = await rules.summarize_tag(tag["key"], items, prepared["turns"],
                                        prepared["turns_text"])
        self.assertEqual(out["attempts"], 0)
        self.assertTrue(out["skipped"])
        self.assertFalse(out["item"]["is_match"])
        self.assertEqual(self.fake.calls, [])


class FlowEndToEndTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._real = rules.chat_with_retry
        self.flow = build_flow()
        self.store = MockStore()

    async def asyncTearDown(self):
        rules.chat_with_retry = self._real

    async def _run(self, plan=None, broken=False, summary=None, text=DIALOG):
        rules.chat_with_retry = self.fake = FakeModel(plan=plan, broken=broken,
                                                      summary=summary)
        return await self.flow.run({"text": text}, self.store, f"fid-{id(self)}")

    async def test_dag_fans_out_one_node_per_group_and_per_tag(self):
        names = [s["name"] for s in self.flow.steps_info()]
        for g in GROUPS:
            self.assertIn(f"extract_{g['key']}", names)
        for t in SUMMARY_TAGS:
            self.assertIn(summary_node(t), names)
        self.assertIn("merge_extraction", names)
        self.assertIn("assemble_result", names)

    async def test_every_dimension_is_delivered_even_when_model_refuses(self):
        """模型全失败也必须交出核对表上的每一项：这就是拆流程换来的确定性。"""
        out = await self._run(broken=True)
        res = out["assemble_result"]
        ids = [i["id"] for i in res["detailed_extraction"]]
        self.assertEqual(sorted(ids), sorted(checklist_ids()))
        self.assertEqual(len(res["quality"]["fallbacks"]), len(checklist_ids()))
        self.assertEqual({f["id"] for f in res["quality"]["fallbacks"]}, set(checklist_ids()))
        vals = {i["id"]: i["value"] for i in res["detailed_extraction"]}
        self.assertEqual(vals["1730"], "无法判定")   # 态度维度用自己值域里的兜底档
        self.assertEqual(vals["1672"], "未提及")
        acts = res["quality"]["repair_actions"]
        self.assertGreaterEqual(acts.get("model_failed", 0), len(GROUPS))
        self.assertEqual(res["meta"]["extract_groups"], len(GROUPS))
        self.assertGreaterEqual(res["meta"]["model_calls"], len(GROUPS))

    async def test_quality_carries_the_real_token_ledger(self):
        """整条链路的钱记在 quality.tokens：真数、缓存命中、按模型分摊。"""
        out = await self._run(plan={"1721": "价格"})   # 让至少一个总结不是「全未提及」，账才测得到
        res = out["assemble_result"]
        tok = res["quality"]["tokens"]
        calls = len(self.fake.calls)
        self.assertGreaterEqual(calls, len(GROUPS))
        self.assertEqual(tok["calls"], calls)
        self.assertEqual(tok["prompt"], 1200 * calls)
        self.assertEqual(tok["cached"], 1100 * calls)
        self.assertTrue(tok["cached_seen"])
        self.assertEqual(tok["cached_ratio"], round(1100 / 1200, 3))
        self.assertEqual(sum(v["calls"] for v in tok["by_model"].values()), calls)
        # 每一组/每个标签自己的账也要能单独看：换档值不值，得能按节点算。
        # 追问答过一轮的那组自然是两遍的钱 —— 这正是「按字数倒推」看不见的那部分。
        for g in res["quality"]["groups"].values():
            self.assertGreaterEqual(g["tokens"]["calls"], 1)
            self.assertEqual(g["tokens"]["prompt"], 1200 * g["tokens"]["calls"])
        st = res["quality"]["summaries"]["tokens"]
        self.assertEqual(set(st), {t["name"] for t in SUMMARY_TAGS})   # 七个都有账位
        self.assertEqual(st["核心需求标签"]["prompt"], 1200)
        # 相关维度全「未提及」的标签根本不打电话：空账，而不是「花了钱没结果」。
        # skipped_for_no_fact 里存的是步骤名（跟节点键 summary_<步骤> 对齐），
        # 账是按标签名记的，所以这里先把它翻译回来。
        name_by_step = {rules.SUMMARY_STEP_NAMES[t["key"]]: t["name"] for t in SUMMARY_TAGS}
        skipped = {name_by_step[s] for s in res["quality"]["summaries"]["skipped_for_no_fact"]}
        self.assertTrue(skipped, "默认这份 plan 只有 1721 有事实，应该有标签被跳过")
        for tag in SUMMARY_TAGS:
            ledger = st[tag["name"]]
            if tag["name"] in skipped:
                self.assertEqual(ledger, {}, tag["name"])
            else:
                self.assertGreaterEqual(ledger["calls"], 1, tag["name"])

    async def test_illegal_format_is_repaired_or_booked(self):
        plan = {"1672": "20多万", "1683": "腾势D9,别克GL8", "1721": "价格,空间",
                "1685": "老婆", "1718": "顶配", "1730": "说不好"}
        out = await self._run(plan=plan)
        res = out["assemble_result"]
        got = {i["id"]: i["value"] for i in res["detailed_extraction"]}
        self.assertEqual(got["1672"], "20万以上")
        self.assertEqual(got["1685"], "家人")
        self.assertEqual(got["1718"], "高配")
        self.assertEqual(got["1730"], "无法判定")
        vals1683 = [i["value"] for i in res["detailed_extraction"] if i["id"] == "1683"]
        self.assertEqual(vals1683, ["腾势D9"])
        acts = res["quality"]["repair_actions"]
        self.assertGreaterEqual(acts.get("split", 0), 1)
        self.assertGreaterEqual(acts.get("repair", 0), 1)
        # 1730 没有「说不好」这一档：值只能是兜底档，原话留在 remarks 里记账
        self.assertNotIn("说不好", [i["value"] for i in res["detailed_extraction"]])
        remarks1730 = [i["remarks"] for i in res["detailed_extraction"] if i["id"] == "1730"]
        self.assertIn("说不好", json.dumps(remarks1730, ensure_ascii=False))

    async def test_output_shape_matches_the_document(self):
        out = await self._run()
        res = out["assemble_result"]
        self.assertEqual(set(res), {"detailed_extraction", "summary_tags", "quality", "meta"})
        for it in res["detailed_extraction"]:
            self.assertEqual(set(it), {"id", "dimension", "is_match", "value",
                                       "remarks", "original_utterances"})
        self.assertEqual(len(res["summary_tags"]), 7)
        for name, arr in res["summary_tags"].items():
            self.assertTrue(name.endswith("标签"), name)
            self.assertEqual(len(arr), 1)
            self.assertEqual(set(arr[0]), {"id", "dimension", "is_match", "value",
                                           "remarks", "original_utterances"})

    async def test_non_json_output_falls_back_not_crashes(self):
        class BrokenJson(FakeModel):
            def _answer(self, user):
                return "我这次不想输出 JSON"

        rules.chat_with_retry = BrokenJson()
        out = await self.flow.run({"text": DIALOG}, self.store, "fid-nonjson")
        ids = [i["id"] for i in out["assemble_result"]["detailed_extraction"]]
        self.assertEqual(sorted(ids), sorted(checklist_ids()))

    async def test_empty_dialogue_is_a_business_failure(self):
        with self.assertRaises(FlowFailure) as cm:
            await self._run(text="   ")
        self.assertFalse(cm.exception.retryable)   # 空文本重跑一百次也是空
        self.assertIn("对话文本为空", str(cm.exception))

    async def test_over_length_dialogue_is_rejected(self):
        os.environ["TAG_INPUT_MAX_CHARS"] = "50"
        try:
            with self.assertRaises(FlowFailure) as cm:
                await self._run(text="客户：" + "很长" * 60)
            self.assertIn("超过单次上限", str(cm.exception))
        finally:
            os.environ.pop("TAG_INPUT_MAX_CHARS", None)

    async def test_resume_reuses_finished_steps(self):
        """步骤按注册名缓存：重跑同 fid 时，六组和七个标签都不该再打模型。"""
        fid = "fid-cache"
        rules.chat_with_retry = FakeModel()
        await self.flow.run({"text": DIALOG}, self.store, fid)
        first = len(self.flow._steps)  # noqa: F841（只为说明结构已建好）
        fake2 = FakeModel()
        rules.chat_with_retry = fake2
        out = await self.flow.run({"text": DIALOG}, self.store, fid)
        self.assertEqual(fake2.calls, [])
        self.assertEqual(sorted(i["id"] for i in out["assemble_result"]["detailed_extraction"]),
                         sorted(checklist_ids()))


class SettingsKeysTest(unittest.TestCase):
    """配置项在不在册、能不能改、改了会不会有人读。"""

    def test_tag_keys_are_registered(self):
        from common import settings
        for key in ("TAG_LLM_MODEL", "TAG_LLM_ATTEMPTS", "TAG_TARGETED_RETRY",
                    "TAG_INPUT_MAX_CHARS", "TAG_PROMPT_CHAR_BUDGET"):
            self.assertIn(key, settings.SPEC, key)
            self.assertIn(key, settings.WRITABLE, key)
        self.assertEqual(settings.get_int("TAG_LLM_ATTEMPTS"), 2)
        self.assertTrue(settings.get_bool("TAG_TARGETED_RETRY"))

    def test_group_label_is_known_to_the_page(self):
        """设置页按 group 分组渲染，组名没在 GROUP_HINT 里登记就没有一句解释。"""
        import pathlib
        root = pathlib.Path(_APP_ROOT).resolve().parent      # 前端在仓库根的 web/，与 app/ 同级
        src = root / "web" / "src" / "pages" / "SettingsPage.jsx"
        self.assertTrue(src.exists(), src)
        self.assertIn("标签提取", src.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
