# -*- coding: utf-8 -*-
"""能力①（flows/pia_necessity）的流程级测试。

跑法::

    cd app && ../.venv/Scripts/python.exe -m unittest tests.pia_necessity_test

知识底座落在临时 SQLite，场景/问题项由测试自己写进去（不跑示例种子：那份种子的场景
带的是「示例」文案，断言写在那上面等于把测试和演示数据绑死）。模型一律打桩 ——
这一层要判的是「规则和模型各管哪一段、结论对不对得上依据」，跟随机性和钱都没关系。

六块对着六件真会出的错写：

1. **规则能给的部分必须由规则给**：纯规则判得出的一趟模型都不打（桩被调用即炸）；
2. **模型只交叶子，结构还是树合**：模型说「成立」、同组一条规则比不过 → 场景不命中；
3. **编号跨场景不串**：两棵树的第一个语义判据都叫 ``#1``，靠 ``sc<场景号>`` 前缀分开；
4. **答不上来不许硬给结论**：``hit=null``、编号对不上、整次调用失败 —— 三种形态都只能
   走「判不了 → 置信度低 → 转人工」，不许悄悄变成「不命中」；
5. **遮罩的位置**：规则比明文、送模型那一次比假名，回来的理由再回填明文；遮不住的那一面
   （裸出现的姓名）承认它遮不住，也不拿同一套正则自扫一遍装作「全遮住了」；
6. **契约字段**：对外那几格由 ``FLOW_META["output"]["fields"]`` 声明，诊断字段留在
   步骤表里、不进声明。
"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock
from unittest.async_case import IsolatedAsyncioTestCase

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from common import pia_knowledge as pk            # noqa: E402
from common import task_db                        # noqa: E402
from flows.engine import FlowFailure, MockStore   # noqa: E402
from flows.pia_necessity import FLOW_META, build_flow            # noqa: E402
from flows.pia_necessity import prompt_parts as pp  # noqa: E402
from flows.pia_necessity import steps as st       # noqa: E402


async def _no_model(*_a, **_kw):
    raise AssertionError("这一趟不该打模型：判据全是规则能比的")


class _FlowCase(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="pia_flow_")
        await task_db.init_db("sqlite+aiosqlite:///"
                              + os.path.join(self.tmp, "flow.db").replace("\\", "/"))
        pk._cache.clear()
        pk._loaded_at = 0.0
        # 两条生效问题项：readiness 的 block 条件之一是「问题项库为空」，不补齐的话
        # 每个用例都多带一句「知识底座还没就绪」，把真正要断言的那句淹掉。
        for qno in ("D1-1", "D1-2"):
            await self._put("question", {"qno": qno, "group_key": "G1",
                                         "group_label": "主题组一", "seq": 1,
                                         "text": f"{qno} 的问题原文", "demo": 0})
        # 一条生效的 hard 规则：readiness 的另一句警告（「一条生效的审查规则都没有」）
        # 会混进每个用例的 notice，把「这次到底哪里没就绪」那一句盖掉。必要性判断本身
        # 不吃规则（那是能力③的活），这里补它纯粹是为了让 notice 只说真话。
        await self._put("rule", {"rid": "DR-1", "label": "名单人数超线", "kind": "hard",
                                 "check": {"f": "doc.roster_count", "op": "gt", "v": 100,
                                           "why": "名单超过 100 人"}, "demo": 0})
        self.patches: list[mock._patch] = []

    async def asyncTearDown(self) -> None:
        for p in self.patches:
            p.stop()
        await task_db.dispose_db()
        pk._cache.clear()
        pk._loaded_at = 0.0

    async def _put(self, kind: str, payload: dict) -> None:
        spec = pk.spec_of(kind)
        row = await pk.put(kind, payload, updated_by="测试", refresh=False)
        if spec["versioned"]:
            await pk.promote(kind, str(payload[spec["pk"]]), int(row["version"]),
                             updated_by="测试", refresh=False)
        await pk.load(force=True)

    async def _scenario(self, code: str, tree: dict, *, kind: str = "fixed") -> None:
        await self._put("scenario", {"code": code, "label": f"场景 {code}",
                                     "kind": kind, "enabled": 1, "tree": tree,
                                     "demo": 0})

    def _no_llm(self) -> None:
        p = mock.patch.object(st, "model_json", _no_model)
        p.start()
        self.patches.append(p)

    def _stub(self, answers: dict | None = None, *, ok: bool = True,
              error: str = "", raw: list | None = None) -> dict:
        """把 ``model_json`` 换成回这批答案的桩，并记下送出去的每一段正文。

        ``answers`` 收 ``{"sc1#1": True}`` 这种短形式，也收 ``{"sc1#1": {"hit": …}}``；
        ``raw`` 直接给模型回来的那个数组，用来演「漏答 + 乱编号 + 不是对象」那一堆形态。
        """
        seen: dict = {"calls": []}
        if raw is None:
            raw = []
            for key, val in (answers or {}).items():
                item = val if isinstance(val, dict) else {"hit": val}
                raw.append({"key": key, "hit": item.get("hit"),
                            "why": item.get("why", "桩给的理由")})

        async def fake(system, user, **kw):
            seen["calls"].append({"system": system, "user": user, "kw": kw})
            if not ok:
                return {"ok": False, "data": None, "error": error, "usage": {}}
            return {"ok": True, "data": {"answers": raw}, "error": "",
                    "usage": {"prompt": 900}}

        p = mock.patch.object(st, "model_json", fake)
        p.start()
        self.patches.append(p)
        return seen

    async def _run(self, **form) -> dict:
        return await build_flow().run(dict(form), MockStore(), "task-1")

    @staticmethod
    def _verdict(ctx: dict) -> dict:
        return ctx["assemble_verdict"]


class RuleOnlyTest(_FlowCase):
    async def test_rules_alone_reach_high_confidence(self) -> None:
        await self._scenario("1", {"all": [
            {"f": "meta.activity_type", "op": "nonempty", "why": "活动类型填得出来"},
            {"f": "meta.scenario", "op": "eq", "v": "1", "why": "走的是场景 1"},
        ]})
        self._no_llm()

        ctx = await self._run(form_id="OA-1", scenario="1", activity_type="新增人脸登录")
        v = self._verdict(ctx)
        self.assertEqual(v["need_pia"], "是")
        self.assertEqual(v["confidence"], "高")
        self.assertIn("没有一处依赖大模型", v["confidence_note"])
        self.assertEqual(v["hit_scenarios"], ["1"])
        self.assertFalse(v["escalate"], "纯规则判出来的高置信不该转人工")
        self.assertEqual(ctx["match_scenarios"]["counts"]["llm_pending"], 0)
        self.assertIn("没有需要语义判定", ctx["judge_semantics"]["skipped"])

    async def test_rule_miss_is_reported_as_no_not_unknown(self) -> None:
        await self._scenario("1", {"all": [
            {"f": "meta.scenario", "op": "eq", "v": "9", "why": "只有走场景 9 才命中"}]})
        self._no_llm()
        v = self._verdict(await self._run(form_id="OA-2", scenario="1"))
        self.assertEqual(v["need_pia"], "否")
        self.assertEqual(v["confidence"], "高")
        self.assertFalse(v["escalate"])
        self.assertIn("不命中", v["basis"][0])

    async def test_choice_scenario_disabled_is_not_evaluated(self) -> None:
        """择一适用没被确认放开（enabled=0）就不进首期 —— 方案里那句「首期只放开被确认的」。"""
        await self._scenario("1", {"all": [
            {"f": "meta.scenario", "op": "eq", "v": "1", "why": "场景 1"}]})
        await self._put("scenario", {"code": "6", "label": "场景 6", "kind": "choice",
                                     "enabled": 0, "demo": 0,
                                     "tree": {"all": [{"f": "meta.scenario", "op": "eq",
                                                       "v": "6", "why": "走的是场景 6"}]}})
        self._no_llm()
        v = self._verdict(await self._run(form_id="OA-3", scenario="1"))
        self.assertEqual([s["code"] for s in v["scenarios"]], ["1"],
                         "被关掉的择一场景连「不命中」都不该出现")


class SemanticFallbackTest(_FlowCase):
    async def test_llm_leaf_is_the_only_thing_asked(self) -> None:
        await self._scenario("1", {"all": [
            {"f": "meta.activity_type", "op": "nonempty", "why": "规则比得出"},
            {"f": "meta.scenario", "op": "llm", "q": "本次活动是否属于场景 1 的范围",
             "why": "程序判不了"},
        ]})
        seen = self._stub({"sc1#1": {"hit": True, "why": "卡片显示活动含人脸采集"}})
        v = self._verdict(await self._run(form_id="OA-4", scenario="1",
                                          activity_type="新增人脸登录"))

        self.assertEqual(v["scenarios"][0]["conclusion"], "命中")
        self.assertEqual(v["confidence"], "中", "混进模型判断就不给高")
        self.assertEqual(v["need_pia"], "是")
        self.assertEqual(len(seen["calls"]), 1, "几条待判据一次批量问完")
        self.assertIn("本次活动是否属于场景 1 的范围", seen["calls"][0]["user"])
        self.assertIn("sc1#1", seen["calls"][0]["user"], "编号必须原样带给模型")
        self.assertNotIn("规则比得出", seen["calls"][0]["user"],
                         "规则已经判掉的判据不该再问一遍模型")
        self.assertEqual(seen["calls"][0]["kw"]["temperature"], 0.0)
        line = [b for b in v["basis"] if "需要语义判断" in b][0]
        self.assertIn("→ 命中", line)
        self.assertIn("（大模型判的）", line)
        self.assertIn("｜ 模型：卡片显示活动含人脸采集", line)
        self.assertIn("程序判不了", line, "业务那句「为什么要问」必须留着")

    async def test_model_cannot_combine_the_tree_itself(self) -> None:
        """同组里规则比不过 → 模型说成立也没用。

        「三条判据都不成立但整体命中」那一类事故的反向保险：合结构永远在树这边，
        模型只交叶子的是非。
        """
        await self._scenario("1", {"all": [
            {"f": "meta.scenario", "op": "llm", "q": "是否属于场景 1", "why": "问模型"},
            {"f": "doc.roster_count", "op": "gt", "v": 100, "why": "名单要超过 100 人"},
        ]})
        self._stub({"sc1#1": True})
        v = self._verdict(await self._run(form_id="OA-5", scenario="1",
                                          elements={"roster_count": 12}))
        self.assertEqual(v["need_pia"], "否")
        self.assertEqual(v["scenarios"][0]["conclusion"], "不命中")
        self.assertEqual(v["confidence"], "中", "模型确实参与过，高不给")

    async def test_leaf_numbers_do_not_collide_across_scenarios(self) -> None:
        for code in ("1", "9"):
            await self._scenario(code, {"all": [
                {"f": "meta.scenario", "op": "llm",
                 "q": f"是否属于场景 {code}", "why": "问模型"}]})
        seen = self._stub({"sc1#1": {"hit": True, "why": "属于 1"},
                           "sc9#1": {"hit": False, "why": "不属于 9"}})
        v = self._verdict(await self._run(form_id="OA-6", scenario="1"))
        self.assertEqual(v["hit_scenarios"], ["1"])
        self.assertEqual([s["conclusion"] for s in v["scenarios"]], ["命中", "不命中"])
        self.assertEqual(len(v["scenarios"]), 2, "两棵树的第一个叶子都叫 #1，靠前缀分开")
        self.assertEqual(seen["calls"][0]["user"].count("sc1#1"), 1)

    async def test_any_branch_asks_anyway_so_the_basis_is_complete(self) -> None:
        """``any`` 里一条规则已经命中，另一条判据照样问模型。

        结论其实已经定了（``evaluate_tree`` 的 any 会直接给命中），这里仍然要问：
        漏掉的那条如果不写进依据，报告上就只剩「命中」两个字，看不出另一条判据
        是什么状态；而它一旦被判成不成立，依据里就得有那一行。
        """
        await self._scenario("1", {"any": [
            {"f": "meta.scenario", "op": "eq", "v": "1", "why": "走的是场景 1"},
            {"f": "meta.activity_type", "op": "llm", "q": "或者属于场景 1", "why": "问模型"},
        ]})
        self._stub({"sc1#1": False})
        v = self._verdict(await self._run(form_id="OA-7", scenario="1",
                                          activity_type="内部测试"))
        self.assertEqual(v["need_pia"], "是")
        self.assertEqual(v["confidence"], "中", "模型答了 False 也算参与过结论")
        self.assertEqual(v["llm"]["asked"], 1)
        self.assertTrue(any("不命中" in b and "需要语义判断" in b for b in v["basis"]))


class NoAnswerStaysUnknownTest(_FlowCase):
    async def test_null_answer_lands_on_low_and_escalates(self) -> None:
        await self._scenario("1", {"all": [
            {"f": "meta.scenario", "op": "llm", "q": "是否属于场景 1", "why": "问模型"}]})
        self._stub({"sc1#1": {"hit": None, "why": "材料不足"}})
        v = self._verdict(await self._run(form_id="OA-8", scenario="1"))
        self.assertEqual(v["need_pia"], "判不了")
        self.assertEqual(v["confidence"], "低")
        self.assertTrue(v["escalate"])
        self.assertIn("大模型也没给出明确答案", v["escalate_reason"])
        self.assertEqual(v["llm"]["uncertain"], ["sc1#1"])

    async def test_missing_and_malformed_answers_are_counted_not_invented(self) -> None:
        await self._scenario("1", {"all": [
            {"f": "meta.scenario", "op": "llm", "q": "判据甲", "why": "问模型"},
            {"f": "meta.activity_type", "op": "llm", "q": "判据乙", "why": "问模型"}]})
        self._stub(raw=[{"key": "sc1#1", "hit": True, "why": "属于"},
                        {"key": "3", "hit": True, "why": "模型自己编的编号"},
                        "这一条不是对象"])
        ctx = await self._run(form_id="OA-9", scenario="1", activity_type="人脸")
        v = self._verdict(ctx)
        judged = ctx["judge_semantics"]
        self.assertEqual(judged["unanswered"], ["sc1#2"])
        self.assertEqual(len(judged["dropped"]), 2, "乱编号一条 + 不是对象一条")
        self.assertEqual(v["need_pia"], "判不了", "漏答的那条不能被算成命中或不命中")
        self.assertEqual(v["confidence"], "低")

    async def test_whole_call_failure_degrades_without_failing_the_task(self) -> None:
        await self._scenario("1", {"all": [
            {"f": "meta.scenario", "op": "llm", "q": "是否属于场景 1", "why": "问模型"}]})
        self._stub(ok=False, error="调用失败: DASHSCOPE_API_KEY 未设置（等了 0 秒）")
        v = self._verdict(await self._run(form_id="OA-10", scenario="1"))
        self.assertEqual(v["need_pia"], "判不了")
        self.assertTrue(v["escalate"])
        self.assertIn("语义兜底没跑成", v["escalate_reason"])
        self.assertNotIn("大模型也没给出明确答案", v["escalate_reason"],
                         "同一批判据不能被列成两件事，读的人会去找第二批")
        self.assertEqual(v["llm"]["unanswered"], ["sc1#1"])


class MaskingTest(_FlowCase):
    async def test_rules_see_plaintext_model_sees_tokens(self) -> None:
        """遮罩发生在送模型那一刻：反过来 ``contains`` 就永远比不中。"""
        await self._scenario("1", {"all": [
            {"f": "meta.activity_type", "op": "contains", "v": "13800000000",
             "why": "活动类型里带了手机号"},
            {"f": "meta.scenario", "op": "llm", "q": "本活动的联系人是谁", "why": "问模型"}]})
        seen = self._stub({"sc1#1": {"hit": True, "why": "卡片里联系人是 [[姓名#1]]"}})
        v = self._verdict(await self._run(
            form_id="OA-11", scenario="1", activity_type="人脸登录 13800000000",
            answers=[{"qno": "D1-1", "satisfy": "是", "reason": "联系人：张三"}]))

        sent = seen["calls"][0]["user"]
        self.assertNotIn("13800000000", sent, "明文手机号没进模型")
        self.assertNotIn("张三", sent)
        self.assertIn("[[手机号#1]]", sent)
        self.assertIn("[[姓名#1]]", sent)
        pii = v["llm"]["pii"]
        self.assertGreaterEqual(pii["masked"], 2, "手机号 + 姓名")
        self.assertNotIn("张三", json.dumps(pii, ensure_ascii=False),
                         "那份账只报类型和条数，明文不许出现在 payload 里")
        self.assertIn("命中", v["basis"][0], "规则那一趟看的是明文")

    async def test_bare_name_is_not_masked_and_not_counted(self) -> None:
        """本机没有人名标注器：裸出现的 ``员工张三`` 遮不住，账上也扫不出来。

        这是 ``common/pia_pii`` 模块文档里写明的已知漏遮面（姓名靠「标签紧邻」认）。
        两面同时钉住：送出去的正文带着明文，而 ``report()`` 只说「遮到了什么」，所以对
        这一条它就是零。正因为 ``pii.scan`` 用的是遮罩那同一套识别器、扫遮完的正文永远
        回零条，这一层不给「漏遮计数」—— 加了等于把已知漏遮面报成 0，读的人会以为全
        遮住了。补那一面的正确办法是把确定已知的取值传进 ``extras``。
        """
        await self._scenario("1", {"all": [
            {"f": "meta.scenario", "op": "llm", "q": "本活动的联系人是谁", "why": "问模型"}]})
        seen = self._stub({"sc1#1": True})
        v = self._verdict(await self._run(
            form_id="OA-11b", scenario="1",
            answers=[{"qno": "D1-1", "satisfy": "是", "reason": "访谈了员工张三和李四"}]))
        sent = seen["calls"][0]["user"]
        self.assertIn("张三", sent, "这一处确实遮不住（已知面，不是回归）")
        self.assertEqual(v["llm"]["pii"]["masked"], 0, "没遮到的东西在账上就是零")
        self.assertNotIn("张三", json.dumps(v, ensure_ascii=False),
                         "明文只活在送模型那一次的入参里，不进结论与留痕")

    async def test_model_reason_is_restored_before_it_hits_the_report(self) -> None:
        await self._scenario("1", {"all": [
            {"f": "meta.scenario", "op": "llm", "q": "联系人是谁", "why": "问模型"}]})
        self._stub({"sc1#1": {"hit": True, "why": "联系人是 [[姓名#1]]"}})
        v = self._verdict(await self._run(
            form_id="OA-12", scenario="1",
            answers=[{"qno": "D1-1", "satisfy": "是", "reason": "联系人：张三"}]))
        line = [b for b in v["basis"] if "模型：" in b][0]
        self.assertIn("张三", line, "报告里要把占位符换回明文")
        self.assertNotIn("[[姓名", line)
        self.assertEqual(v["llm"]["pii"]["restored"], 1)


class ContractFieldTest(_FlowCase):
    async def test_outward_fields_are_exactly_what_flow_meta_declares(self) -> None:
        await self._scenario("1", {"all": [
            {"f": "meta.scenario", "op": "eq", "v": "1", "why": "走的是场景 1"}]})
        self._no_llm()
        v = self._verdict(await self._run(form_id="OA-13", scenario="1"))
        declared = set(FLOW_META["output"]["fields"])
        self.assertTrue(declared <= set(v), f"声明了但没产出：{declared - set(v)}")
        self.assertEqual(set(v) - declared,
                         {"facts_notes", "undeclared_paths", "llm"},
                         "多出来的只能是诊断字段，且必须显式登记在这里")

    async def test_stamp_records_which_knowledge_version_judged_this(self) -> None:
        await self._scenario("1", {"all": [
            {"f": "meta.scenario", "op": "eq", "v": "1", "why": "走的是场景 1"}]})
        self._no_llm()
        v = self._verdict(await self._run(form_id="OA-14", scenario="1"))
        self.assertEqual(v["knowledge"]["versions"], {"1": 1})
        self.assertEqual(len(v["knowledge"]["fingerprint"]), pk.FINGERPRINT_HEX)
        self.assertFalse(v["knowledge"]["demo_only"], "测试写进去的问题项不是示例")
        self.assertEqual(v["notice"], [], "readiness 没问题时不许凭空造一句")

    async def test_demo_only_knowledge_is_flagged_in_the_report(self) -> None:
        """示例口径必须在结论里看得见 —— 否则跑出来的东西看着像真判过。"""
        await self._put("question", {"qno": "D9-9", "group_key": "G9", "seq": 1,
                                     "text": "示例问题原文", "demo": 1})
        for qno in ("D1-1", "D1-2"):      # 删掉非示例那两问，凑出「全是示例」
            await pk.remove("question", qno)   # remove 自带 _refresh：生效中的行只能整条删
        await self._scenario("1", {"all": [
            {"f": "meta.scenario", "op": "eq", "v": "1", "why": "走的是场景 1"}]})
        self._no_llm()
        v = self._verdict(await self._run(form_id="OA-15", scenario="1"))
        self.assertTrue(v["knowledge"]["demo_only"])
        self.assertTrue(v["escalate"], "示例口径必须转人工，哪怕规则判得很干净")
        self.assertIn("结构示例", v["escalate_reason"])


class FormFailureTest(_FlowCase):
    async def test_missing_form_stops_at_the_first_step(self) -> None:
        self._no_llm()
        with self.assertRaises(FlowFailure) as got:
            await self._run(form_id="")
        self.assertIn("没收到可用表单字段", str(got.exception))

    async def test_bad_json_form_stops_at_the_first_step(self) -> None:
        """「表单少一个键」是常态，「表单是一个坏 JSON」是事故 —— 后者必须停单。"""
        self._no_llm()
        with self.assertRaises(FlowFailure) as got:
            await self._run(form="{不是 JSON")
        self.assertIn("不是合法 JSON", str(got.exception))

    async def test_empty_knowledge_base_still_returns_a_verdict(self) -> None:
        """没有生效场景时不许炸，也不许说「不需要评估」—— 那是判不了。"""
        for qno in ("D1-1", "D1-2"):
            await pk.remove("question", qno)
        self._no_llm()
        v = self._verdict(await self._run(form_id="OA-16", scenario="1"))
        self.assertEqual(v["need_pia"], "判不了")
        self.assertEqual(v["hit_scenarios"], [])
        self.assertTrue(v["escalate"])
        self.assertIn("没有纳入首期的生效场景", v["escalate_reason"])
        self.assertTrue(any("问题项库还没导入" in n for n in v["notice"]), v["notice"])


class PromptPartsWiringTest(_FlowCase):
    async def test_runtime_only_node_list(self) -> None:
        self.assertEqual([n["node"] for n in pp.nodes()], ["llm.*", "judge_semantics"])
        args = pp.llm_args("judge_semantics")
        self.assertEqual(set(args), {"model", "enable_thinking"},
                         "送模型的运行时关键字只能由档位层给")

    async def test_flow_meta_declares_no_direct_api(self) -> None:
        # 「接口示例」那一屏按 OpenAPI 路径核入口，带 query 的声明永远核不过
        self.assertNotIn("api", FLOW_META)
        self.assertEqual(FLOW_META["input"], "json")


if __name__ == "__main__":
    unittest.main(verbosity=2)
