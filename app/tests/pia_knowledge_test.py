# -*- coding: utf-8 -*-
"""PIA 知识底座（common/pia_knowledge.py + pia_seed.py）单测。

跑法（和仓库里其它测试一样，从 ``app/`` 目录起）::

    cd app && ../.venv/Scripts/python.exe -m unittest tests.pia_knowledge_test

库全部落在临时 SQLite，不碰开发库：这一层最不该由测试决定的两件事是「往共享库里写
业务口径」和「把示例推成生效」—— 前者只有客户能签字，后者只有点维护屏的人负责。

六块对着六件真会出的错写：

1. **版本治理不是装饰**：改一行必须落成新草稿版本，推生效必须把旧的挤成已退回，
   退回必须真能回到上一版的内容。做不到这三条，「改完悄悄生效」就没有拦它的东西；
2. **比较语法只有一份**：决策树（scenario.tree）和硬规则（rule.check）走同一个求值器，
   三值逻辑、字段缺失、跨字段比较、op=llm 的降级都得钉住 —— 判错方向是合规事故；
3. **导入是整批的还是半截的**：第 30 行少一列时前面 29 行不许已经躺在库里；
4. **只读列不许从 Excel 进来**：表格里填 status=active 就等于绕过推生效那道闸；
5. **空库要说人话**：readiness 必须能指出「问题项库还没导入」，而不是让流程拿着
   零条问题跑完再回一份空报告；
6. **示例永远是示例**：种子的每一行都要标 demo，一个编出来的业务判据都不许有。
"""
import os
import sys
import tempfile
import unittest
from unittest.async_case import IsolatedAsyncioTestCase

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from common import pia_knowledge as pk          # noqa: E402
from common import pia_seed                     # noqa: E402
from common import task_db                      # noqa: E402


def _url(tmpdir: str, name: str) -> str:
    return "sqlite+aiosqlite:///" + os.path.join(tmpdir, name).replace("\\", "/")


class _DbCase(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="pia_")
        await task_db.init_db(_url(self.tmp, "pia.db"))
        pk._cache.clear()
        pk._loaded_at = 0.0

    async def asyncTearDown(self) -> None:
        await task_db.dispose_db()
        pk._cache.clear()
        pk._loaded_at = 0.0

    async def refresh(self) -> None:
        await pk.load(force=True)


class TreeDslTest(unittest.TestCase):
    """比较语法：三值逻辑、字段缺失、跨字段、op=llm。

    这一组是纯函数，不碰库 —— 判对错靠的是「程序说命中」这件事本身，跟数据在哪无关。
    """

    FACTS = {
        "meta": {"scenario": "1", "activity_type": "营销活动"},
        "q": {"D1-1": {"satisfy": "是", "reason": "因为……"}},
        "doc": {"roster_count": 30, "declared_count": 28},
        "attachments": ["名单.xlsx", "境外酒店合同.pdf"],
    }

    def test_all_and_any_are_three_valued(self):
        hit = pk.evaluate_tree({"all": [
            {"f": "meta.scenario", "op": "eq", "v": "1"}]}, self.FACTS)
        self.assertTrue(hit["ok"])
        miss = pk.evaluate_tree({"all": [
            {"f": "meta.scenario", "op": "eq", "v": "9"}]}, self.FACTS)
        self.assertFalse(miss["ok"])
        # 一个确定 False 就压住一个判不了：结论不许悬在「待定」上
        both = pk.evaluate_tree({"any": [
            {"f": "meta.scenario", "op": "eq", "v": "9"},
            {"f": "不存在.字段", "op": "eq", "v": "x"}]}, {})
        self.assertIsNone(both["ok"])
        self.assertEqual(len(both["why"]), 2)   # 不短路：两条都得报出来

    def test_missing_field_is_unknown_not_false(self):
        """字段取不到 ≠ 条件不成立：合规场景里把「没查到」当「没有问题」是漏报。"""
        r = pk.evaluate_tree({"all": [
            {"f": "doc.没有这一项", "op": "nonempty"}]}, self.FACTS)
        self.assertIsNone(r["ok"])
        self.assertTrue(r["why"][0]["missing"])
        self.assertEqual(len(r["pending"]), 1)

    def test_cross_field_and_numeric_compare(self):
        same = pk.evaluate_tree({"all": [
            {"f": "doc.declared_count", "op": "eq", "v_from": "doc.roster_count"}]},
            self.FACTS)
        self.assertFalse(same["ok"])
        self.assertEqual(same["why"][0]["want"], "30")
        self.assertEqual(same["why"][0]["got"], "28")
        lt = pk.evaluate_tree({"all": [
            {"f": "doc.roster_count", "op": "lt", "v": 100}]}, self.FACTS)
        self.assertTrue(lt["ok"])
        # 「是」当 1 用是表单答案的常态，不认它等于每条件都判不了
        boolish = pk.evaluate_tree({"all": [
            {"f": "meta.hit", "op": "eq", "v": "是"}]}, {"meta": {"hit": True}})
        self.assertTrue(boolish["ok"])

    def test_text_ops_on_lists(self):
        r = pk.evaluate_tree({"all": [
            {"f": "attachments", "op": "contains", "v": "境外"}]}, self.FACTS)
        self.assertTrue(r["ok"])
        r2 = pk.evaluate_tree({"all": [
            {"f": "meta.scenario", "op": "in", "v": "1,6,8"}]}, self.FACTS)
        self.assertTrue(r2["ok"])
        r3 = pk.evaluate_tree({"all": [
            {"f": "meta.scenario", "op": "not_in", "v": ["1", "9"]}]}, self.FACTS)
        self.assertFalse(r3["ok"])

    def test_llm_leaf_hands_over_instead_of_guessing(self):
        """op=llm 是「程序到这儿为止」的边界，必须回 None 且把问题原样交给调用方。"""
        r = pk.evaluate_tree({"all": [
            {"f": "meta.activity_type", "op": "nonempty"},
            {"f": "meta.activity_type", "op": "llm", "q": "这属于场景 1 吗？"}]},
            self.FACTS)
        self.assertIsNone(r["ok"])
        self.assertEqual(len(r["pending"]), 1)
        self.assertEqual(r["pending"][0]["q"], "这属于场景 1 吗？")
        self.assertEqual(r["pending"][0]["mode"], "llm")

    def test_broken_shape_degrades_instead_of_raising(self):
        """跑任务中途一条式子写歪：退化成「判不了」，不许把栈抛给整单任务。"""
        r = pk.evaluate_tree({"all": [{"op": "eq"}]}, self.FACTS)
        self.assertIsNone(r["ok"])
        self.assertEqual(r["why"][0]["mode"], "error")

    def test_validate_rejects_the_shapes_that_silently_pass(self):
        for bad in (
            {"f": "a", "op": "regex", "v": "x"},          # 不认识的 op
            {"f": "a"},                                    # 缺 op 会抛 KeyError？不：op 必填
            {"f": "a", "op": "eq"},                        # 没给值
            {"all": []},                                   # 空组合等于恒真
            {"all": [{"f": "a", "op": "nonempty"}], "f": "b", "op": "eq", "v": 1},
            [{"f": "a", "op": "nonempty"}],                # 写成数组不是对象
        ):
            with self.assertRaises(pk.TreeError, msg=str(bad)):
                pk.validate_tree(bad)

    def test_describe_is_readable_enough_for_the_ui(self):
        lines = pk.describe_tree({"all": [
            {"f": "q.D1-1.satisfy", "op": "eq", "v": "是"},
            {"f": "attachments", "op": "nonempty"},
            {"any": [{"f": "meta.scenario", "op": "llm", "q": "属于场景 6 吗"}]}]})
        self.assertEqual(lines, [
            "q.D1-1.satisfy 等于 是",
            "attachments 非空",
            "或者 语义判断：属于场景 6 吗",
        ], "条件预览要给业务核对，前缀多了读的不是条件本身")
        cross = pk.describe_tree({"f": "doc.declared_count", "op": "eq",
                                  "v_from": "doc.roster_count"})
        self.assertEqual(cross, ["doc.declared_count 等于「doc.roster_count」的值"])


class VersionGovernanceTest(_DbCase):
    Q = {"qno": "1", "group_key": "G1", "group_label": "组一", "seq": 1,
         "text": "问题原文", "criteria": "口径", "demo": 0}

    async def test_draft_edits_collapse_and_promote_retires(self):
        await pk.put("question", self.Q, updated_by="甲")
        await pk.put("question", {**self.Q, "text": "第二次改"}, updated_by="甲")
        h = await pk.history("question", "1")
        self.assertEqual([int(r["version"]) for r in h], [1], "反复改草稿不该堆版本")
        self.assertEqual(h[0]["text"], "第二次改")
        self.assertEqual(h[0]["status"], pk.STATUS_DRAFT)

        await pk.promote("question", "1")
        await pk.put("question", {**self.Q, "text": "第三次改"}, updated_by="乙")
        h = await pk.history("question", "1")
        self.assertEqual([r["status"] for r in h], [pk.STATUS_DRAFT, pk.STATUS_ACTIVE])
        self.assertEqual([int(r["version"]) for r in h], [2, 1],
                         "已生效过的编号再改必须开新版本，生效那版不许被覆盖")

        out = await pk.promote("question", "1")
        self.assertEqual(out["retired_versions"], [1])
        active = await pk.active_of("question", "1")
        self.assertEqual((int(active["version"]), active["text"]), (2, "第三次改"))

    async def test_revert_goes_back_to_the_previous_content(self):
        await pk.put("question", self.Q)
        await pk.promote("question", "1")
        await pk.put("question", {**self.Q, "criteria": "改坏了"})
        await pk.promote("question", "1")
        out = await pk.revert("question", "1")
        self.assertEqual((int(out["version"]), out["criteria"]), (1, "口径"))
        self.assertEqual(out["reverted_from"], 2)
        h = await pk.history("question", "1")
        self.assertEqual([r["status"] for r in h], [pk.STATUS_RETIRED, pk.STATUS_ACTIVE])

    async def test_revert_and_promote_refuse_the_impossible(self):
        await pk.put("question", self.Q)
        with self.assertRaises(pk.KnowledgeError):
            await pk.revert("question", "1")          # 还没有生效行
        await pk.promote("question", "1")
        with self.assertRaises(pk.KnowledgeError):
            await pk.promote("question", "1")          # 没有待生效的草稿
        with self.assertRaises(pk.KnowledgeError):
            await pk.revert("question", "99")          # 库里没这个编号
        h = await pk.history("question", "1")
        self.assertEqual([r["status"] for r in h], [pk.STATUS_ACTIVE], "报错不许改状态")

    async def test_active_row_is_the_only_thing_flows_read(self):
        await pk.put("question", self.Q)
        self.assertEqual(await pk.questions_for(), [])
        await pk.promote("question", "1")
        got = await pk.questions_for()
        self.assertEqual([q["qno"] for q in got], ["1"])

    async def test_discard_only_touches_drafts(self):
        await pk.put("question", self.Q)
        await pk.promote("question", "1")
        await pk.put("question", {**self.Q, "text": "草稿"})
        v = (await pk.latest("question", "1"))["version"]
        with self.assertRaises(pk.KnowledgeError):
            await pk.discard("question", "1", 1)       # 生效中的删不掉
        await pk.discard("question", "1", int(v))
        self.assertEqual(len(await pk.history("question", "1")), 1)

    async def test_cases_have_no_versions_and_default_to_active(self):
        row = await pk.put("case", {"case_id": "C1", "title": "案例", "gold": 1})
        self.assertEqual(row["status"], pk.STATUS_ACTIVE)
        with self.assertRaises(pk.KnowledgeError):
            await pk.promote("case", "C1")
        again = await pk.put("case", {"case_id": "C1", "title": "改了标题"})
        self.assertEqual(again["title"], "改了标题")
        self.assertEqual(await pk.all_keys("case"), ["C1"], "案例一行就是案例一条")


class ValidationTest(_DbCase):
    async def test_required_and_readonly_columns(self):
        with self.assertRaises(pk.KnowledgeError):
            await pk.put("question", {"qno": "1", "group_key": "G1"})  # 少了 text
        # 只读列从外部传进来必须被丢掉，否则 Excel 里写 status=active 就绕过了推生效
        row = await pk.put("question", {"qno": "1", "group_key": "G1", "text": "问",
                                        "status": "active", "version": 9})
        self.assertEqual(row["status"], pk.STATUS_DRAFT)
        self.assertEqual(int(row["version"]), 1)

    async def test_length_caps_come_from_the_field_spec(self):
        spec = {f["key"]: f for f in pk.field_specs("question")}
        self.assertEqual(spec["qno"]["max_chars"], 16)
        self.assertTrue(spec["text"]["long_text"])
        with self.assertRaises(pk.KnowledgeError):
            await pk.put("question", {"qno": "1", "group_key": "G" * 33, "text": "问"})

    async def test_enums_are_checked_before_they_reach_a_prompt(self):
        with self.assertRaises(pk.KnowledgeError):
            await pk.put("rule", {"rid": "R1", "label": "L", "kind": "harder",
                                  "text": "正文"})
        with self.assertRaises(pk.KnowledgeError):
            await pk.put("case", {"case_id": "C1", "verdict": "maybe"})

    async def test_hard_rule_without_check_would_be_silent_so_it_is_refused(self):
        """标了 hard 却没 check 的规则，等于第一级审查少一条而页面上看不出来。"""
        with self.assertRaises(pk.KnowledgeError):
            await pk.put("rule", {"rid": "R1", "label": "L", "kind": pk.RULE_HARD,
                                  "text": "正文"})
        with self.assertRaises(pk.KnowledgeError):
            await pk.put("rule", {"rid": "R2", "label": "L", "kind": pk.RULE_SOFT,
                                  "check": {"f": "a", "op": "nonempty"}})
        with self.assertRaises(pk.KnowledgeError):
            await pk.put("rule", {"rid": "R3", "label": "L", "kind": pk.RULE_HARD,
                                  "text": "正文", "check": {"f": "a", "op": "nope"}})
        row = await pk.put("rule", {"rid": "R4", "label": "L", "kind": pk.RULE_HARD,
                                    "text": "正文", "check": {"f": "a", "op": "nonempty"}})
        self.assertEqual(row["check"], {"f": "a", "op": "nonempty"})

    async def test_partial_update_is_the_ui_edit_one_cell_path(self):
        await pk.put("question", {"qno": "1", "group_key": "G1", "text": "问",
                                 "criteria": "口径"})
        row = await pk.put("question", {"qno": "1", "criteria": "只改这一格"},
                           partial=True)
        self.assertEqual(row["text"], "问")
        self.assertEqual(row["criteria"], "只改这一格")


class ReadPathTest(_DbCase):
    async def _seed_questions(self):
        for i, (g, sc) in enumerate((("G1", ["1"]), ("G1", []), ("G2", ["6"])), 1):
            await pk.put("question", {"qno": str(i), "group_key": g,
                                      "group_label": "组" + g, "seq": i,
                                      "text": f"第{i}问", "scenarios": sc})
            await pk.promote("question", str(i))

    async def test_groups_and_order_come_from_data_not_code(self):
        await self._seed_questions()
        groups = await pk.groups_for()
        self.assertEqual([g["group_key"] for g in groups], ["G1", "G2"])
        self.assertEqual([g["count"] for g in groups], [2, 1])
        self.assertEqual([q["qno"] for q in groups[0]["questions"]], ["1", "2"])

    async def test_unbound_question_applies_to_every_scenario(self):
        """适用场景留空 = 通用。绑死要等冻结会，不绑就把所有场景都排除掉更糟。"""
        await self._seed_questions()
        self.assertEqual([q["qno"] for q in await pk.questions_for("1")], ["1", "2"])
        self.assertEqual([q["qno"] for q in await pk.questions_for("6")], ["2", "3"])

    async def test_rules_filter_by_scenario_and_kind(self):
        for rid, kind, sc in (("R1", pk.RULE_HARD, ["1"]), ("R2", pk.RULE_SOFT, [])):
            await pk.put("rule", {"rid": rid, "label": rid, "kind": kind,
                                  "scenarios": sc,
                                  "text": "正文",
                                  **({"check": {"f": "a", "op": "nonempty"}}
                                     if kind == pk.RULE_HARD else {})})
            await pk.promote("rule", rid)
        self.assertEqual([r["rid"] for r in await pk.rules_for("1")], ["R1", "R2"])
        self.assertEqual([r["rid"] for r in await pk.rules_for("1", pk.RULE_HARD)], ["R1"])
        # 没绑场景的规则任何场景都吃；但它救不回「这个场景一条硬规则都没有」这件事
        self.assertEqual([r["rid"] for r in await pk.rules_for("9")], ["R2"])
        self.assertEqual([r["rid"] for r in await pk.rules_for("9", pk.RULE_HARD)], [])

    async def test_first_phase_scenarios_only_take_enabled_choices(self):
        for code, kind, enabled in (("1", pk.KIND_FIXED, 1), ("6", pk.KIND_CHOICE, 0),
                                    ("8", pk.KIND_CHOICE, 1)):
            await pk.put("scenario", {"code": code, "label": code, "kind": kind,
                                      "enabled": enabled})
            await pk.promote("scenario", code)
        got = [s["code"] for s in await pk.scenarios_for_first_phase()]
        self.assertEqual(got, ["1", "8"], "择一场景没被确认放开就不许进首期")

    async def test_case_search_relaxes_once_then_stops(self):
        for cid, sc, at, gold in (("C1", "1", "促销", 1), ("C2", "1", "调研", 0),
                                  ("C3", "9", "促销", 1)):
            await pk.put("case", {"case_id": cid, "scenario": sc,
                                  "activity_type": at, "gold": gold,
                                  "verdict": "approved"})
        exact = await pk.search_cases("1", "促销")
        self.assertEqual([c["case_id"] for c in exact], ["C1"])
        relaxed = await pk.search_cases("1", "没人做过这种")
        self.assertEqual([c["case_id"] for c in relaxed], ["C1"],
                         "活动类型筛不到时放宽到只按场景，一次就到头")
        self.assertEqual([c["case_id"] for c in
                          await pk.search_cases("1", "调研", gold_only=False)], ["C2"])
        self.assertNotIn("C2", [c["case_id"] for c in await pk.search_cases("1", "调研")],
                         "无金标的案例默认不进 few-shot")


class ImportExportTest(_DbCase):
    async def test_batch_is_all_or_nothing(self):
        rows = [{"qno": str(i), "group_key": "G1", "text": f"第{i}问"} for i in range(1, 31)]
        rows.append({"qno": "31", "group_key": "G1"})       # 少了 text
        out = await pk.import_rows("question", rows)
        self.assertFalse(out["committed"])
        self.assertEqual(out["imported"], 0)
        self.assertEqual(out["errors"][0]["row"], 31)
        self.assertEqual(await pk.all_keys("question"), [], "半截导入不许留下任何行")
        out2 = await pk.import_rows("question", rows[:-1])
        self.assertEqual(out2["imported"], 30)
        # 报错的位置要指得下表格里的那一行：跳过空行之后「第几条」不等于「第几行」
        off = await pk.import_rows("question", rows,
                                   row_lines=list(range(4, 4 + len(rows))))
        self.assertEqual(off["errors"][0]["row"], 4 + len(rows) - 1)

    async def test_import_lands_as_draft_unless_told_otherwise(self):
        out = await pk.import_rows("question", [{"qno": "1", "group_key": "G1",
                                                 "text": "问"}])
        self.assertIn("草稿", out["message"])
        self.assertEqual(await pk.questions_for(), [])
        out2 = await pk.import_rows("question", [{"qno": "2", "group_key": "G1",
                                                  "text": "问"}], activate=True)
        self.assertEqual([q["qno"] for q in await pk.questions_for()], ["2"])
        self.assertEqual(out2["activated"], 1)

    async def test_excel_round_trip(self):
        await pk.import_rows("question", [
            {"qno": "1", "group_key": "G1", "group_label": "组一", "seq": 1,
             "text": "问一", "scenarios": ["1", "9"], "materials": ["方案"]},
            {"qno": "2", "group_key": "G1", "group_label": "组一", "seq": 2,
             "text": "问二", "scenarios": [], "materials": []},
        ])
        blob = await pk.export_excel("question")
        out = await pk.import_excel("question", blob, updated_by="导入")
        self.assertTrue(out["committed"], out)
        rows = {r["qno"]: r for r in await pk.rows_of("question")}
        self.assertEqual(rows["1"]["scenarios"], ["1", "9"])
        self.assertEqual(rows["2"]["text"], "问二")
        self.assertEqual(out["imported"], 2)

    async def test_excel_accepts_business_typing_and_rows_above_the_header(self):
        """业务手打「方案、名单」、在表头上面加说明行、尾部留空行 —— 都得认。"""
        import io as _io

        from openpyxl import Workbook

        wb = Workbook()
        ws = wb.active
        ws.append(["这一行是客户自己加的口径说明", None, None, None, None, None])
        ws.append(["问题编号", "主题组", "问题原文", "材料映射", "适用场景", "客户自己的备注列"])
        ws.append(["qno", "group_key", "text", "materials", "scenarios", "remark"])
        ws.append(["1", "G1", "问一", "方案、名单", "1,9", "不用管这列"])
        ws.append([None, None, None, None, None, None])      # 尾部空行
        buf = _io.BytesIO()
        wb.save(buf)
        out = await pk.import_excel("question", buf.getvalue())
        self.assertTrue(out["committed"], out["message"])
        self.assertIn("remark", out["ignored_columns"], "认不出的列要说明但别当错误")
        rows = await pk.rows_of("question")
        self.assertEqual(len(rows), 1, "空行和说明行不许变成数据行")
        row = rows[0]
        self.assertEqual(row["materials"], ["方案", "名单"])
        self.assertEqual(row["scenarios"], ["1", "9"])

    async def test_excel_error_points_at_the_spreadsheet_line(self):
        """报错的行号必须是表格里那一行：跳过空行之后「第几条」会指错地方。"""
        import io as _io

        from openpyxl import Workbook

        wb = Workbook()
        ws = wb.active
        ws.append(["问题编号", "主题组", "问题原文"])
        ws.append(["qno", "group_key", "text"])
        ws.append(["1", "G1", "问一"])
        ws.append([None, None, None])
        ws.append(["2", "G1", None])          # 少了 text，就在这一行
        buf = _io.BytesIO()
        wb.save(buf)
        out = await pk.import_excel("question", buf.getvalue())
        self.assertFalse(out["committed"])
        self.assertEqual(out["errors"][0]["row"], 5, "跳过空行后仍要指向表格里那一行")
        self.assertEqual(await pk.all_keys("question"), [])

    async def test_excel_without_the_key_row_is_refused_with_a_usable_message(self):
        import io as _io

        from openpyxl import Workbook

        wb = Workbook()
        wb.active.append(["随便", "填点", "别的"])
        buf = _io.BytesIO()
        wb.save(buf)
        with self.assertRaises(pk.KnowledgeError) as cm:
            await pk.import_excel("question", buf.getvalue())
        self.assertIn("qno", str(cm.exception))

    async def test_status_column_is_ignored_when_it_comes_from_a_sheet(self):
        import io as _io

        from openpyxl import Workbook

        wb = Workbook()
        ws = wb.active
        ws.append(["qno", "group_key", "text", "status"])
        ws.append(["1", "G1", "问", "active"])
        buf = _io.BytesIO()
        wb.save(buf)
        await pk.import_excel("question", buf.getvalue())
        self.assertEqual(await pk.questions_for(), [],
                         "Excel 里写 status=active 不许直接生效")


class ReadinessFingerprintTest(_DbCase):
    async def test_empty_library_says_which_table_is_missing(self):
        r = await pk.readiness()
        self.assertFalse(r["ready"])
        msgs = "".join(p["msg"] for p in r["problems"])
        self.assertIn("问题项库还没导入", msgs)
        self.assertIn("场景表没有生效行", msgs)

    async def test_demo_only_is_a_warning_not_a_stop(self):
        """示例口径要能跑链路，但「现在吃的还是示例」必须是报得出来的事实。"""
        await pk.put("question", {"qno": "1", "group_key": "G1", "text": "示例问",
                                  "demo": 1})
        await pk.promote("question", "1")
        await pk.put("scenario", {"code": "1", "label": "示例场景",
                                  "kind": pk.KIND_FIXED, "enabled": 1, "demo": 1})
        await pk.promote("scenario", "1")
        r = await pk.readiness()
        self.assertTrue(r["ready"], r["problems"])
        self.assertTrue(r["demo_only"])
        self.assertIn("结构示例", "".join(p["msg"] for p in r["problems"]))

    async def test_no_hard_rules_is_a_warning_about_the_first_level(self):
        await pk.put("question", {"qno": "1", "group_key": "G1", "text": "问"})
        await pk.promote("question", "1")
        await pk.put("scenario", {"code": "1", "label": "S", "kind": pk.KIND_FIXED,
                                  "enabled": 1})
        await pk.promote("scenario", "1")
        await pk.put("rule", {"rid": "R1", "label": "L", "kind": pk.RULE_SOFT,
                              "text": "正文"})
        await pk.promote("rule", "R1")
        r = await pk.readiness()
        self.assertTrue(r["ready"])
        self.assertTrue(any("第一级" in p["msg"] for p in r["problems"]), r["problems"])

    async def test_fingerprint_follows_what_is_active_and_ignores_drafts(self):
        await pk.put("question", {"qno": "1", "group_key": "G1", "text": "问"})
        cold = await pk.fingerprint()
        self.assertEqual(len(cold), pk.FINGERPRINT_HEX)
        await pk.promote("question", "1")
        on = await pk.fingerprint()
        self.assertNotEqual(on, cold)
        # 草稿版本再改也不动指纹：没生效的东西不该出现在留痕里
        await pk.put("question", {"qno": "1", "group_key": "G1", "text": "草稿在改"})
        self.assertEqual(await pk.fingerprint(), on)
        await pk.promote("question", "1")
        self.assertNotEqual(await pk.fingerprint(), on)
        # 冷启动（缓存是空的）也必须拿到真值，否则留痕会静默记成「什么都没吃」
        pk._cache.clear()
        pk._loaded_at = 0.0
        self.assertEqual(await pk.fingerprint(), await pk.fingerprint())

    async def test_board_counts_every_status(self):
        await pk.put("question", {"qno": "1", "group_key": "G1", "text": "问"})
        await pk.promote("question", "1")
        await pk.put("question", {"qno": "1", "group_key": "G1", "text": "改"})
        b = await pk.board()
        q = b["kinds"]["question"]
        self.assertEqual((q["draft"], q["active"], q["retired"], q["keys"]),
                         (1, 1, 0, 1))
        self.assertTrue(b["fingerprint"])
        self.assertIn("ready", b["readiness"])


class FeedbackTest(_DbCase):
    async def test_annotation_lands_and_stats_split_the_two_calibres(self):
        await pk.add_feedback(item="1", action="accept", ai_answer="满足",
                              human_answer="满足")
        await pk.add_feedback(item="1", action="override", ai_answer="满足",
                              human_answer="不满足", root_cause="rule")
        await pk.add_feedback(item="R1", action="reject", ai_answer="有风险",
                              root_cause="prompt")
        s = await pk.feedback_stats()
        self.assertEqual(s["total"], 3)
        self.assertEqual(s["by_action"]["accept"], 1)
        self.assertEqual(s["worst_items"][0]["item"], "1")
        self.assertEqual(s["worst_items"][0]["false_pos"], 1)
        self.assertEqual(s["root_causes"], {"rule": 1, "prompt": 1})
        self.assertIn("漏报", s["note"], "统计不出来的那一半必须明说")

    async def test_bad_enums_and_missing_item(self):
        for kw in ({"item": "1", "action": "maybe"},
                   {"item": "1", "action": "accept", "root_cause": "vibes"},
                   {"item": "", "action": "accept"}):
            with self.assertRaises(pk.KnowledgeError):
                await pk.add_feedback(**kw)


class SeedTest(_DbCase):
    async def test_seed_is_marked_demo_all_the_way_down(self):
        """种子里不许有任何编出来的判据：口径、材料映射必须空着。"""
        for group in (pia_seed.SCENARIOS, pia_seed.QUESTIONS, pia_seed.RULES,
                      pia_seed.CASES):
            for row in group:
                self.assertEqual(int(row.get("demo", 1)), 1, row)
        for q in pia_seed.QUESTIONS:
            self.assertEqual(q["criteria"], "", f"{q['qno']} 填了判定口径，那是编的")
            self.assertEqual(q["materials"], [], f"{q['qno']} 填了材料映射")
            self.assertIn("待", q["text"])
        self.assertTrue(all(q["source_ref"] == pia_seed.TODO_REF
                            for q in pia_seed.QUESTIONS))

    async def test_choice_scenarios_start_disabled(self):
        choice = [s for s in pia_seed.SCENARIOS if s["kind"] == pk.KIND_CHOICE]
        self.assertEqual(sorted(s["code"] for s in choice), ["15", "6", "8"])
        self.assertTrue(all(int(s["enabled"]) == 0 for s in choice),
                        "择一场景放开哪个要冻结会定，默认必须是不放开")

    async def test_seed_runs_twice_without_creating_versions(self):
        first = await pia_seed.seed(activate=True)
        fp1 = first["fingerprint"]
        self.assertTrue(first["demo_only"])
        second = await pia_seed.seed()
        self.assertEqual(second["created"]["question"], [], "已存在的编号要跳过")
        self.assertEqual(len(second["skipped"]["question"]), len(pia_seed.QUESTIONS))
        await self.refresh()
        self.assertEqual((await pk.readiness())["questions"], len(pia_seed.QUESTIONS))
        self.assertEqual(await pk.fingerprint(), fp1, "重复跑种子不许动生效内容")

    async def test_seeded_rules_and_trees_are_loadable_by_the_engine(self):
        """种子写的比较式必须能被同一个求值器跑：写歪了链路第一天就是断的。"""
        await pia_seed.seed(activate=True)
        await self.refresh()
        for r in await pk.rules_for("", pk.RULE_HARD):
            res = pk.evaluate_tree(r["check"], {"q": {"D1-1": {"satisfy": "是"}},
                                                "doc": {"roster_count": 5,
                                                        "declared_count": 5},
                                                "attachments": []})
            self.assertIsNotNone(res["ok"], r["rid"])
            self.assertTrue(res["why"])
        for s in await pk.rows_of("scenario", status=pk.STATUS_ACTIVE):
            self.assertTrue(pk.describe_tree(s["tree"]), s["code"])


class ContractTest(unittest.TestCase):
    """不用起库的三条契约：这几条一旦漂移，报错点会离改动点很远。"""

    def test_every_declared_field_is_a_real_column(self):
        """字段声明（校验/导入/界面/留痕共用那份）必须和表结构一列不差。

        多写一个 key 会让 :func:`pk._public` 去取一个不存在的属性，少写一列则导入
        模板里永远没有它 —— 两边都是等到有人在页面上点下去才发现。
        """
        for kind, spec in pk._SPECS.items():
            cols = {c.name for c in spec["row"].__table__.columns}
            keys = {f["key"] for f in spec["fields"]}
            self.assertTrue(keys <= cols,
                            f"{kind} 声明了表里没有的列：{sorted(keys - cols)}")
            self.assertEqual(cols - keys, {"created_at", "updated_at"},
                             f"{kind} 有列没进字段声明：{sorted(cols - keys)}")

    def test_hard_and_soft_are_the_two_levels_the_proposal_names(self):
        self.assertEqual(pk.RULE_KINDS, ("hard", "soft"))
        self.assertEqual(pk.ACTIONS, ("escalate", "conflict", "warn", "downgrade"))
        self.assertEqual(set(pk.GRADES), {"redline", "advice"},
                         "分级只到「红线/建议」，风险等级由人判")

    def test_scenarios_have_no_versionless_rows(self):
        """三张口径表的主键必须是「编号 + 版本」，否则一个编号存不下两版。"""
        for kind in pk.KINDS:
            spec = pk._SPECS[kind]
            pk_cols = [c.name for c in spec["row"].__table__.primary_key.columns]
            self.assertEqual(pk_cols, [spec["pk"], "version"], kind)
        case_pk = [c.name for c in
                   pk._SPECS["case"]["row"].__table__.primary_key.columns]
        self.assertEqual(case_pk, ["case_id"], "案例不是口径，一行就是一条历史")

    def test_fact_paths_are_declared_for_the_ui(self):
        paths = {p["path"] for p in pk.fact_paths()}
        self.assertIn("q.<问题编号>.satisfy", paths)
        self.assertIn("doc.<要素名>", paths)


if __name__ == "__main__":
    unittest.main()
