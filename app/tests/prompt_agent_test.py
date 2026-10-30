# -*- coding: utf-8 -*-
"""agent 拆解层的测试：模型换成「按脚本调工具的假 agent」，闸和账都走真代码。

跑法::

    python app/tests/prompt_agent_test.py

要守的两件事和 ``prompt_parse_test`` 一样，只是拆法换了：

1. **草稿不是生效**：agent 把格子改成什么合法正文，``flow_prompt_overrides`` /
   ``flow_params`` 在人点生效之前都必须是空的；
2. **形状不能漂**：草稿的字段（edits/blocked/params/notes/unsourced/needs_materialize）
   就是 ``apply`` / ``revert`` / 确认界面读的那一套 —— 拆法在 agent 这层，界面与生效那两步
   不该知道。

真打一次模型放在探针的 e2e 层（要花钱），这里只验「工具面对不对、闸拦不拦、账记没记」。
"""
import os
import sys
import tempfile
from unittest import mock
from unittest.async_case import IsolatedAsyncioTestCase

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from common import flow_params as fpr  # noqa: E402
from common import prompt_agent as pa  # noqa: E402
from common import prompt_overrides as po  # noqa: E402
from common import prompt_parser as pparse  # noqa: E402
from flows.tag_extract import prompt_parts as pp  # noqa: E402

RAW = """预算这一维判严一点：只认客户自己说出口的数，销售猜的不要算。
取值就留这三档：10万内、10-15万、未提及。
把品牌名统一叫「海底捞」。
这一版的红线里不要提竞品车型，那条由我来写。
"""

DIM_VALUES = "10万内\n10-15万\n未提及"
GOOD_QUOTE = "取值就留这三档"
REF = "dim:1672::values"


def _script(*steps):
    """把 ``_run_agent`` 换成「照着脚本调会话上的工具」，等价于一个确定的模型。

    每一步是 ``(工具名, 参数)``；跑完自动 ``finish``。这样测的是工具面与三道闸，
    而不是模型的临场发挥。
    """
    async def fake(sess, *, model_name, bucket, **_kw):
        bucket.update({"prompt": 900, "completion": 120, "total": 1020,
                       "calls": len(steps) + 1, "model": model_name})
        await sess.emit("start", f"开始拆解：可写正文 {len(sess.writable())} 格",
                        slots=len(sess.writable()), model=model_name)
        for name, kwargs in steps:
            await getattr(sess, name)(**kwargs)
        await sess.finish("脚本收尾")
        if not sess.finished:
            # 空草稿的收尾闸会拦一次；脚本扮演的是「被拦下之后照做」的模型
            await sess.finish("脚本收尾（第二次）")
        return {"model_calls": len(steps) + 1, "iters": len(steps) + 1,
                "finished_reason": "completed", "final_text": "",
                "usage_via_spy": True}
    return mock.patch.object(pa, "_run_agent", fake)


class _Base(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from common import settings as st
        from common import task_db

        self._saved = dict(po._vals)
        po._vals.clear()
        self._saved_params = dict(fpr._rows)
        fpr._rows.clear()
        pp._DIM_CACHE.clear()
        db_path = os.path.join(tempfile.mkdtemp(prefix="pa_"), "pa.db")
        os.environ["FLOW_DB_URL"] = "sqlite+aiosqlite:///" + db_path.replace("\\", "/")
        os.environ["FLOW_RUNTIME"] = "off"
        await task_db.init_db()
        await po.load(force=True)
        await fpr.load(force=True)
        await st.load(force=True)
        self.addCleanup(self._cleanup, task_db)

    async def _cleanup(self, task_db):
        await task_db.dispose_db()
        po._vals.clear()
        po._vals.update(self._saved)
        fpr._rows.clear()
        fpr._rows.update(self._saved_params)
        pp._DIM_CACHE.clear()
        os.environ.pop("FLOW_DB_URL", None)
        os.environ.pop("FLOW_RUNTIME", None)
        await po.load(force=True)
        await fpr.load(force=True)

    async def parse(self, *steps, raw=RAW, on_event=None):
        with _script(*steps):
            return await pa.parse(pp.FLOW_TYPE, raw, mod=pp, flow_name="标签提取与总结",
                                  on_event=on_event)

    @staticmethod
    def scaffold() -> str:
        return next(p for p in pp.parts_of("extract_base")
                    if p["key"] == "user_scaffold")["effective"]


class ToolFaceTest(_Base):
    async def test_index_hides_model_tiers_and_read_gives_the_full_value(self):
        """清单只回正文格子；读格子回现值 + 规矩，模型才有能力写合法的 content。"""
        seen = []
        out = await self.parse(
            ("list_slots", {}),
            ("read_slot", {"ref": REF}),
            on_event=seen.append,
        )
        self.assertTrue(out["ok"], out)
        kinds = [l["kind"] for l in out["log"]]
        self.assertIn("list", kinds)
        self.assertIn("read", kinds)
        # 每一行都带「已等多少秒」，界面上的进度才不用自己掐表
        self.assertTrue(all("secs" in l for l in out["log"]))
        self.assertEqual([l for l in out["log"] if l["kind"] == "read"][0]["ref"], REF)

    async def test_keyword_narrows_the_index(self):
        """业务说「预算」，keyword 就该把带这个词的格子筛出来（含现值正文命中）。"""
        import json

        sess = pa._Session(pp.FLOW_TYPE, RAW, mod=pp)
        whole = json.loads(await sess.list_slots())
        hit = json.loads(await sess.list_slots(keyword="预算"))
        self.assertEqual(whole["matched"], whole["total_writable"])
        self.assertGreater(hit["matched"], 0)
        self.assertLess(hit["matched"], whole["matched"])
        self.assertEqual(hit["shown"] + hit["more"], hit["matched"])
        self.assertTrue(all(h["ref"] in sess.targets for h in hit["slots"]))

    async def test_reading_a_model_tier_is_refused_in_words_the_model_can_act_on(self):
        """档位格子读也要拒：拒的话得说清「换档是人在总览层点的」，而不是只回 error。"""
        runtime_ref = next(v["ref"] for v in pa._Session(
            pp.FLOW_TYPE, RAW, mod=pp).targets.values() if v["runtime"])
        sess = pa._Session(pp.FLOW_TYPE, RAW, mod=pp)
        res = await sess.read_slot(runtime_ref)
        self.assertTrue(res.startswith("被拦下："))
        self.assertIn("档位", res)
        res2 = await sess.read_slot("不存在的格子")
        self.assertIn("list_slots", res2)

    async def test_finish_is_recorded_as_an_explicit_stop(self):
        out = await self.parse(("list_slots", {}))
        self.assertTrue(out["finish_summary"])
        self.assertEqual([l["kind"] for l in out["log"]][-1], "finish")
        self.assertEqual(out["finished_reason"], "completed")

    async def test_empty_finish_is_refused_once_then_lets_go(self):
        """轮数用尽那次实测是「0 改动 0 说明」收的尾：空草稿必须先拦一次，第二次不陪它耗。"""
        sess = pa._Session(pp.FLOW_TYPE, RAW, mod=pp)
        first = await sess.finish("我拆完了")
        self.assertTrue(first.startswith("被拦下："))
        self.assertFalse(sess.finished)
        self.assertIn("0 格改动", first)
        second = await sess.finish("确实没有能落的")
        self.assertTrue(sess.finished)
        self.assertTrue(second.startswith("已收尾"))

    async def test_notes_alone_are_allowed_to_finish(self):
        """全是「落不进格子」的要求也是合法结论：不该被收尾闸逼着硬改格子。"""
        sess = pa._Session(pp.FLOW_TYPE, RAW, mod=pp)
        await sess.note_need(quote="这一版的红线里", need="红线那条由业务自己写")
        out = await sess.finish("只有一条说明")
        self.assertTrue(out.startswith("已收尾"))
        self.assertTrue(sess.finished)

    async def test_three_reads_without_a_submit_get_a_nudge(self):
        """只查不交等于白烧轮数：读了三格还没提交时，工具结果里要带这一句。"""
        import json

        sess = pa._Session(pp.FLOW_TYPE, RAW, mod=pp)
        for _ in range(3):
            body = json.loads(await sess.read_slot(ref=REF))
        self.assertIn("nudge", body)
        self.assertIn("propose_edit", body["nudge"])
        await sess.propose_edit(ref=REF, content=DIM_VALUES, quote=GOOD_QUOTE)
        body2 = json.loads(await sess.read_slot(ref=REF))
        self.assertNotIn("nudge", body2)


class GateTest(_Base):
    async def test_a_rejected_row_can_be_fixed_in_the_same_run(self):
        """这一层存在的理由：值域漏了「未提及」先被拦下，改一版再交就进了草稿。"""
        sess = pa._Session(pp.FLOW_TYPE, RAW, mod=pp)
        bad = await sess.propose_edit(ref=REF, content="10万内\n15-20万", quote=GOOD_QUOTE)
        self.assertTrue(bad.startswith("被拦下："))
        self.assertIn("未提及", bad)
        good = await sess.propose_edit(ref=REF, content=DIM_VALUES, quote=GOOD_QUOTE)
        self.assertTrue(good.startswith("已记下"), good)
        doc = sess.build_doc()
        self.assertEqual([e["ref"] for e in doc["edits"]], [REF])
        # 改对了的那格不该再挂在 blocked 上吓人
        self.assertEqual(doc["blocked"], [])

    async def test_unsourced_quote_gets_two_chances_then_is_kept_flagged(self):
        """出处闸：逐字找不到就退回；两次之后按「无出处」收下并标出来，不再陪它试。"""
        sess = pa._Session(pp.FLOW_TYPE, RAW, mod=pp)
        first = await sess.propose_edit(ref=REF, content=DIM_VALUES,
                                        quote="客户从来没说过的一句话")
        self.assertIn("逐字找不到", first)
        self.assertIn("1/2", first)
        second = await sess.propose_edit(ref=REF, content=DIM_VALUES,
                                         quote="另一句编出来的话")
        self.assertIn("2/2", second)
        third = await sess.propose_edit(ref=REF, content=DIM_VALUES,
                                        quote="还是编不出来的一句话")
        self.assertTrue(third.startswith("已记下"), third)
        self.assertIn("默认不勾", third)
        doc = sess.build_doc()
        self.assertTrue(doc["edits"][0]["unsourced"])
        self.assertEqual(doc["unsourced"], 1)

    async def test_editing_a_model_tier_is_blocked_not_silently_dropped(self):
        runtime_ref = next(v["ref"] for v in pa._Session(
            pp.FLOW_TYPE, RAW, mod=pp).targets.values() if v["runtime"])
        out = await self.parse(("propose_edit", {
            "ref": runtime_ref, "content": "qwen-max", "quote": GOOD_QUOTE}))
        self.assertEqual(out["edits"], [])
        self.assertIn("档位", out["blocked"][0]["error"])

    async def test_empty_change_is_rejected(self):
        """现值已经就是这个 = 空改动，钱不能花在这种行上。"""
        cur = next(v["current"] for v in pa._Session(
            pp.FLOW_TYPE, RAW, mod=pp).targets.values() if v["ref"] == REF)
        sess = pa._Session(pp.FLOW_TYPE, RAW, mod=pp)
        res = await sess.propose_edit(ref=REF, content=cur, quote=GOOD_QUOTE)
        self.assertIn("被拦下", res)
        self.assertIn("空改动", res)

    async def test_materialize_row_lands_flagged_for_the_human_tick(self):
        """丢占位符的那种行：进草稿但标 needs_materialize，生效仍要人单独勾。"""
        base = self.scaffold()
        out = await self.parse(("propose_edit", {
            "ref": "extract_base::user_scaffold",
            "content": base.replace("{dialogue}", "（对话正文贴在下面）"),
            "quote": "这一版的红线里"}))
        self.assertEqual(len(out["edits"]), 1)
        self.assertTrue(out["edits"][0]["needs_materialize"])
        self.assertEqual(out["needs_materialize"], 1)
        applied = await pparse.apply(pp.FLOW_TYPE, {**out, "raw": RAW}, mod=pp)
        self.assertEqual(applied["applied"], [])
        self.assertIn("字面化", applied["failed"][0]["error"])


class DraftContractTest(_Base):
    async def test_agent_draft_feeds_the_untouched_apply_and_revert(self):
        """草稿形状没漂：agent 逐格提交的这一份，``apply`` / ``revert`` 原样吃得下。"""
        out = await self.parse(
            ("list_slots", {}),
            ("read_slot", {"ref": REF}),
            ("propose_edit", {"ref": REF, "content": DIM_VALUES, "quote": GOOD_QUOTE,
                              "why": "只认客户说出口的数"}),
            ("propose_param", {"name": "品牌名", "value": "海底捞",
                               "quote": "把品牌名统一叫"}),
            ("note_need", {"quote": "这一版的红线里", "need": "红线那条由业务自己写"}),
        )
        self.assertEqual([e["ref"] for e in out["edits"]], [REF])
        self.assertEqual([p["name"] for p in out["params"]], ["品牌名"])
        self.assertEqual(len(out["notes"]), 1)
        self.assertEqual(po.counts_by_flow().get(pp.FLOW_TYPE, 0), 0)
        self.assertIsNone(fpr.get(pp.FLOW_TYPE, "品牌名"))
        self.assertIn("## 预设变量", out["rendered"])

        refs = ["dim:1672::values", "param:品牌名"]
        applied = await pparse.apply(pp.FLOW_TYPE, {**out, "raw": RAW}, mod=pp,
                                     include=refs)
        self.assertEqual(len(applied["applied"]), 1)
        self.assertEqual(len(applied["applied_params"]), 1)
        self.assertEqual(po.get(pp.FLOW_TYPE, "dim:1672", "values"), DIM_VALUES)
        self.assertEqual((fpr.get(pp.FLOW_TYPE, "品牌名") or {}).get("value"), "海底捞")
        back = await pparse.revert(pp.FLOW_TYPE, {**out, "rollback": applied["rollback"]},
                                   mod=pp)
        self.assertEqual(len(back["restored"]), 2)
        self.assertIsNone(po.get(pp.FLOW_TYPE, "dim:1672", "values"))
        self.assertIsNone(fpr.get(pp.FLOW_TYPE, "品牌名"))

    async def test_a_later_proposal_for_the_same_slot_replaces_the_first(self):
        out = await self.parse(
            ("propose_edit", {"ref": REF, "content": DIM_VALUES, "quote": GOOD_QUOTE}),
            ("propose_edit", {"ref": REF, "content": "10万内\n未提及", "quote": GOOD_QUOTE}),
        )
        self.assertEqual(len(out["edits"]), 1)
        self.assertEqual(out["edits"][0]["content"], "10万内\n未提及")
        self.assertIn("改口", [l for l in out["log"] if l["kind"] == "accept"][-1]["text"])

    async def test_usage_and_call_count_come_back_on_the_doc(self):
        """账要跟着草稿走：跑了几轮、花了多少 token，草稿行上就得有，界面上才编不出故事。"""
        out = await self.parse(("list_slots", {}))
        self.assertEqual(out["usage"]["prompt"], 900)
        self.assertEqual(out["attempts"], 2)
        self.assertEqual(out["agent"], "react")
        self.assertEqual(out["tool_calls"], 3)   # list_slots + 被拦的那次 finish + 收尾的 finish

    async def test_guards_before_the_model_cost_nothing(self):
        """空正文与超长正文都在打模型之前拒掉：called=False，界面不会说「钱白花了」。"""
        out = await pa.parse(pp.FLOW_TYPE, "   ", mod=pp)
        self.assertFalse(out["ok"])
        self.assertIn("没有收到提示词正文", out["error"])
        self.assertFalse(out["called"])
        long = "一" * (pa.MAX_RAW_CHARS + 1)
        out2 = await pa.parse(pp.FLOW_TYPE, long, mod=pp)
        self.assertFalse(out2["ok"])
        self.assertIn("超过", out2["error"])
        self.assertFalse(out2["called"])

    async def test_mid_run_failure_reports_partial_without_claiming_done(self):
        """循环中途炸了：不能当完整草稿交出去，但已过了闸的那几条要能说明走到哪。"""
        async def boom(sess, **_kw):
            await sess.propose_edit(ref=REF, content=DIM_VALUES, quote=GOOD_QUOTE)
            raise RuntimeError("模型断了")
        with mock.patch.object(pa, "_run_agent", boom):
            out = await pa.parse(pp.FLOW_TYPE, RAW, mod=pp, flow_name="标签提取")
        self.assertFalse(out["ok"])
        self.assertIn("模型断了", out["error"])
        self.assertIn("已等", out["error"])
        self.assertEqual(len(out["partial"]["edits"]), 1)
        self.assertTrue(out["called"])
        # 断了也算钱：真打过模型这件事由 called 说，界面据此措辞
        self.assertEqual(po.counts_by_flow().get(pp.FLOW_TYPE, 0), 0)

    async def test_missing_key_stops_before_the_loop(self):
        """没有 API key 是「没开始」而不是「跑坏了」：called 必须回 False。

        只换 ``_build_model``（真循环照旧），这样验的是这一层自己怎么处理装不上模型这件事。
        """
        def boom(*_a, **_kw):
            raise pa.PromptAgentError("DASHSCOPE_API_KEY 未设置（启动服务前请 set/export 该环境变量）")

        with mock.patch.object(pa, "_build_model", boom):
            out = await pa.parse(pp.FLOW_TYPE, RAW, mod=pp, flow_name="标签提取")
        self.assertFalse(out["ok"])
        self.assertFalse(out["called"])
        self.assertIn("DASHSCOPE_API_KEY", out["error"])
        self.assertEqual(po.counts_by_flow().get(pp.FLOW_TYPE, 0), 0)


if __name__ == "__main__":
    import unittest

    unittest.main(verbosity=2)
