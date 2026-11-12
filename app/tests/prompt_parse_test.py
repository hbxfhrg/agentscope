# -*- coding: utf-8 -*-
"""「贴一份提示词 → 大模型拆成格子 → 人确认才生效」这一层的测试。

跑法::

    python app/tests/prompt_parse_test.py

这一层守的是两件相反的风险，用例全围绕它们：

1. **解析这一步不许顺手改库**：智能体一轮能提到 221 个格子中的任意几个，所以在人点
   「生效」之前，生效表必须一个字都没动 —— 哪怕草稿里全是合法行；
2. **生效这一步不许偷懒**：草稿里那条校验结果是两分钟前的，生效时要拿流程现在的
   ``validate()`` 再过一遍；要字面化的必须单独再确认一次，不能因为「人点了生效」
   就顺带发生。

模型一律用桩替：``_replay`` 把智能体的那一轮循环换成「照着这份 JSON 逐条走工具面」，
钱和随机性都不进契约层；真实一次解析放在探针的 e2e 层。过闸、草稿形状、生效与退回
都是生产代码 —— 桩掉的只有「谁在什么时候调用 propose_edit」。

「拆解怎么跑起来」（提交即回 task_id、进度进事件表、worker 认领）在
``prompt_parse_flow_test.py``；这里只测草稿落成之后那一半：界面读到的键名、
勾一条生效一条、逐行再验、回滚记账。
"""
import os
import sys
import tempfile
import unittest
from unittest import mock
from unittest.async_case import IsolatedAsyncioTestCase

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from common import flow_params as fpr  # noqa: E402
from common import prompt_agent as pa  # noqa: E402
from common import prompt_docs as pd  # noqa: E402
from common import prompt_overrides as po  # noqa: E402
from common import prompt_parser as pparse  # noqa: E402
from flows.prompt_parse import steps as parse_steps  # noqa: E402
from flows.tag_extract import prompt_parts as pp  # noqa: E402

RAW = """预算这一维判严一点：只认客户自己说出口的数，销售猜的不要算。
取值就留这三档：10万内、10-15万、未提及。
把品牌名统一叫「海底捞」。
这一版的红线里不要提竞品车型，那条由我来写。
"""

DIM_VALUES = "10万内\n10-15万\n未提及"


def _replay(result):
    """把智能体的那一轮循环换成「照着这份 JSON 逐条走工具面」。

    收到的还是同样的 ref、同样的正文、同样的出处，过的也是同样的三道闸；换掉的只有
    「什么时候调这些工具」。空草稿那次收尾会被闸拦下，所以这里扮演的模型在被拦下之后
    照做 —— 第二次 ``finish`` 才放行，和生产环境里模型的第二次调用一模一样。
    """
    async def fake(sess, *, model_name, bucket, **_kw):
        bucket.update({"prompt": 300, "completion": 40, "total": 340,
                       "cached": 120, "calls": 1, "model": model_name})
        await sess.emit("start", f"开始拆解：可写正文 {len(sess.writable())} 格",
                        slots=len(sess.writable()), model=model_name)
        for row in result.get("edits") or []:
            await sess.propose_edit(str(row.get("ref") or ""),
                                    row.get("content") or "",
                                    str(row.get("quote") or ""),
                                    str(row.get("why") or ""))
        for row in result.get("params") or []:
            await sess.propose_param(str(row.get("name") or ""),
                                     row.get("value") or "",
                                     str(row.get("quote") or ""),
                                     str(row.get("label") or ""),
                                     str(row.get("note") or ""))
        for row in result.get("notes") or []:
            await sess.note_need(str(row.get("quote") or ""),
                                 str(row.get("need") or ""))
        await sess.finish("脚本收尾")
        if not sess.finished:
            await sess.finish("脚本收尾（被拦下之后照做）")
        return {"model_calls": 1, "iters": 1, "finished_reason": "completed",
                "final_text": "", "usage_via_spy": True}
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
        db_path = os.path.join(tempfile.mkdtemp(prefix="pp_"), "pp.db")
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

    async def parse(self, result, raw=RAW):
        with _replay(result):
            return await pa.parse(pp.FLOW_TYPE, raw, mod=pp, flow_name="标签提取与总结")

    @staticmethod
    def scaffold() -> str:
        """提取步那份「用户消息整段」现值 —— 字面化用例要从它身上摘掉一个槽位。"""
        return next(p for p in pp.parts_of("extract_base")
                    if p["key"] == "user_scaffold")["effective"]


class ParserTest(_Base):
    async def test_parse_touches_nothing_in_the_live_table(self):
        """解析只产草稿：哪怕每条正文都合法，生效表也必须还是空的。"""
        res = {"edits": [{"ref": "dim:1672::values", "content": DIM_VALUES,
                          "quote": "取值就留这三档", "why": "按客户说的数分档"}],
               "params": [{"name": "品牌名", "value": "海底捞", "quote": "把品牌名统一叫"}],
               "notes": []}
        out = await self.parse(res)
        self.assertTrue(out["ok"], out)
        self.assertEqual(len(out["edits"]), 1)
        self.assertEqual(po.counts_by_flow().get(pp.FLOW_TYPE, 0), 0)
        self.assertIsNone(po.get(pp.FLOW_TYPE, "dim:1672", "values"))
        self.assertIsNone(fpr.get(pp.FLOW_TYPE, "品牌名"))
        # 出处是逐字比对的：这句确实在原文里，不该被标成模型自己加的
        self.assertFalse(out["edits"][0]["unsourced"])

    async def test_unknown_and_runtime_refs_are_blocked(self):
        """清单里没有的、档位类的都进 blocked，一条都不留在校验通过的堆里。

        同一格重复提交在这一层不是「拦下」：智能体重打一次就是改口，后一版覆盖前一版，
        那条规矩在 ``prompt_agent_test`` 里钉着。
        """
        res = {"edits": [
            {"ref": "dim:9999::values", "content": DIM_VALUES, "quote": "取值就留这三档"},
            {"ref": "extract.*::model", "content": "qwen-max", "quote": "这一版的红线里"},
        ], "params": [], "notes": []}
        out = await self.parse(res)
        errors = " / ".join(b.get("error", "") for b in out["blocked"])
        self.assertEqual(out["edits"], [])
        self.assertEqual(len(out["blocked"]), 2)
        self.assertIn("清单里没有这个格子", errors)
        self.assertIn("档位", errors)

    async def test_value_domain_missing_default_is_blocked(self):
        """值域漏了「未提及」——流程自己的校验说不行，解析出来的文字同样不行。"""
        res = {"edits": [{"ref": "dim:1672::values", "content": "10万内\n15-20万",
                          "quote": "取值就留这三档"}], "params": [], "notes": []}
        out = await self.parse(res)
        self.assertEqual(out["edits"], [])
        self.assertIn("未提及", out["blocked"][0]["error"])

    async def test_template_dropping_a_slot_needs_second_confirm(self):
        """整份模板少写一个槽位 = 要字面化：算「能生效但得再勾一次」，不是硬拦。

        工具面没有 ``materialize`` 这个参数 —— 丢槽位是校验当场看出来的，模型想申报也没用，
        人那一勾只能在生效时发生。
        """
        base = self.scaffold()
        res = {"edits": [{"ref": "extract_base::user_scaffold",
                          "content": base.replace("{dialogue}", "（对话正文贴在下面）"),
                          "quote": "这一版的红线里"}],
               "params": [], "notes": []}
        out = await self.parse(res)
        self.assertEqual(len(out["edits"]), 1)
        self.assertTrue(out["edits"][0]["needs_materialize"])
        self.assertEqual(out["needs_materialize"], 1)

    async def test_apply_writes_only_checked_rows_and_records_rollback(self):
        res = {"edits": [
            {"ref": "dim:1672::values", "content": DIM_VALUES, "quote": "取值就留这三档"},
            {"ref": "dim:1669::values", "content": "君越\n君威\n未提及", "quote": "预算这一维判严一点"},
        ], "params": [], "notes": []}
        out = await self.parse(res)
        refs = [e["ref"] for e in out["edits"]]
        applied = await pparse.apply(pp.FLOW_TYPE, {**out, "raw": RAW}, mod=pp,
                                     include=refs[:1])
        self.assertEqual(len(applied["applied"]), 1)
        self.assertEqual(applied["skipped"][0]["ref"], refs[1])
        self.assertEqual(po.get(pp.FLOW_TYPE, "dim:1672", "values"), DIM_VALUES)
        self.assertIsNone(po.get(pp.FLOW_TYPE, "dim:1669", "values"))
        # 旧值账：这一格生效前没写过覆盖，所以 prev 是 None（退回 = 删掉这行）
        rb = applied["rollback"][0]
        self.assertEqual([rb["node"], rb["part"], rb["prev"]], ["dim:1672", "values", None])
        # 生效动的不止这一段：整步拼出来的 prompt 指纹要报得出变了
        self.assertTrue(any(f["changed"] for f in applied["fingerprints"]),
                        applied["fingerprints"])

    async def test_apply_refuses_materialize_rows_without_second_confirm(self):
        base = self.scaffold()
        res = {"edits": [{"ref": "extract_base::user_scaffold",
                          "content": base.replace("{dialogue}", "（对话正文贴在下面）"),
                          "quote": "这一版的红线里"}], "params": [], "notes": []}
        out = await self.parse(res)
        bad = await pparse.apply(pp.FLOW_TYPE, {**out, "raw": RAW}, mod=pp)
        self.assertEqual(bad["applied"], [])
        self.assertIn("字面化", bad["failed"][0]["error"])
        self.assertIsNone(po.get(pp.FLOW_TYPE, "extract_base", "user_scaffold"))
        good = await pparse.apply(pp.FLOW_TYPE, {**out, "raw": RAW}, mod=pp,
                                  materialize=["extract_base::user_scaffold"])
        self.assertEqual(len(good["applied"]), 1)
        self.assertTrue(good["applied"][0]["materialized"])

    async def test_a_human_rewrite_lands_instead_of_the_models_text(self):
        """「需要时一并把解本改掉」：落库的是人重打的那版，旧值账也按那一版记。"""
        out = await self.parse({"edits": [{"ref": "dim:1672::values", "content": DIM_VALUES,
                                           "quote": "取值就留这三档"}],
                                "params": [], "notes": []})
        # 界面上没动过文字、只是把同一版又发了一遍：不该算「人改过」
        same = await pparse.apply(pp.FLOW_TYPE, {**out, "raw": RAW}, mod=pp,
                                  overrides={"dim:1672::values": DIM_VALUES})
        self.assertFalse(same["applied"][0].get("human_edited"))
        rewritten = "10万内\n10-15万\n20-30万\n未提及"
        want = pp.validate("dim:1672", "values", rewritten)
        applied = await pparse.apply(pp.FLOW_TYPE, {**out, "raw": RAW}, mod=pp,
                                     overrides={"dim:1672::values": rewritten})
        self.assertEqual(po.get(pp.FLOW_TYPE, "dim:1672", "values"), want)
        self.assertEqual(applied["applied"][0]["content"], want)
        self.assertTrue(applied["applied"][0]["human_edited"])
        # 退回凭据记的是「这次真写进去的那版」，记成模型给的那版就退不干净
        self.assertEqual(applied["rollback"][0]["new"], want)
        # 这一份是业务平时看的那一屏：正文和「这条是人改的」都得跟过来
        doc = pparse.render_doc({**out, "edits": applied["applied"], "params": []})
        self.assertIn("20-30万", doc)
        self.assertIn("生效前人改过", doc)

    async def test_a_human_rewrite_that_breaks_a_rule_is_refused(self):
        """人打的那版不合法照样存不进去：这一层放水的是校验，不该因为「是业务自己打的」放行。"""
        out = await self.parse({"edits": [{"ref": "dim:1672::values", "content": DIM_VALUES,
                                           "quote": "取值就留这三档"}],
                                "params": [], "notes": []})
        applied = await pparse.apply(pp.FLOW_TYPE, {**out, "raw": RAW}, mod=pp,
                                     overrides={"dim:1672::values": "10万内\n15-20万"})
        self.assertEqual(applied["applied"], [])
        self.assertIn("未提及", applied["failed"][0]["error"])
        self.assertIsNone(po.get(pp.FLOW_TYPE, "dim:1672", "values"))

    async def test_a_rewrite_that_puts_the_slot_back_needs_no_second_confirm(self):
        """人把丢掉的占位符写回来了：这一条已经不是「字面化」，不该再逼业务勾那一句。"""
        ref = "extract_base::user_scaffold"
        base = self.scaffold()
        out = await self.parse({"edits": [{"ref": ref,
                                           "content": base.replace("{dialogue}", "（对话）"),
                                           "quote": "这一版的红线里"}],
                                "params": [], "notes": []})
        self.assertTrue(out["edits"][0]["needs_materialize"])
        rewritten = base + "\n（这一格的话由我重打过，槽位一个没丢）"
        applied = await pparse.apply(pp.FLOW_TYPE, {**out, "raw": RAW}, mod=pp,
                                     overrides={ref: rewritten})
        self.assertEqual(len(applied["applied"]), 1)
        self.assertTrue(applied["applied"][0]["human_edited"])
        self.assertFalse(applied["applied"][0].get("materialized"))
        self.assertEqual(po.get(pp.FLOW_TYPE, "extract_base", "user_scaffold"),
                         pp.validate("extract_base", "user_scaffold", rewritten))

    async def test_a_param_rewrite_lands_and_a_stray_one_is_reported(self):
        """变量也能改解本；改了草稿里没有的那一条要说「没地方落」，不能静默吞掉。"""
        out = await self.parse({"edits": [],
                                "params": [{"name": "品牌名", "value": "海底捞",
                                            "quote": "把品牌名统一叫"}], "notes": []})
        applied = await pparse.apply(pp.FLOW_TYPE, {**out, "raw": RAW}, mod=pp,
                                     overrides={"param:品牌名": "海底捞火锅",
                                                "dim:1669::values": "这一版里根本没这条"})
        self.assertEqual(fpr.get(pp.FLOW_TYPE, "品牌名")["value"], "海底捞火锅")
        self.assertTrue(applied["applied_params"][0]["human_edited"])
        self.assertEqual(applied["failed"][0]["ref"], "dim:1669::values")
        self.assertIn("没地方落", applied["failed"][0]["error"])

    async def test_revert_restores_bytes_and_reports_hand_edits(self):
        res = {"edits": [{"ref": "dim:1672::values", "content": DIM_VALUES,
                          "quote": "取值就留这三档"}], "params": [], "notes": []}
        out = await self.parse(res)
        applied = await pparse.apply(pp.FLOW_TYPE, {**out, "raw": RAW}, mod=pp)
        # 生效后有人在这个格子上又手打了一版
        await po.set_one(pp.FLOW_TYPE, "dim:1672", "values", "10万内\n未提及")
        back = await pparse.revert(pp.FLOW_TYPE, {**out, "raw": RAW,
                                                  "rollback": applied["rollback"]}, mod=pp)
        self.assertEqual(back["restored"][0]["ref"], "dim:1672::values")
        self.assertIn("又被人工改过", back["overwritten"][0]["note"])
        self.assertIsNone(po.get(pp.FLOW_TYPE, "dim:1672", "values"))

    async def test_params_create_then_revert_deletes(self):
        res = {"edits": [], "params": [{"name": "品牌名", "value": "海底捞",
                                        "quote": "把品牌名统一叫", "label": "门店品牌"}],
               "notes": []}
        out = await self.parse(res)
        applied = await pparse.apply(pp.FLOW_TYPE, {**out, "raw": RAW}, mod=pp)
        self.assertEqual(applied["applied_params"][0]["creates"], True)
        self.assertEqual(fpr.get(pp.FLOW_TYPE, "品牌名")["value"], "海底捞")
        await pparse.revert(pp.FLOW_TYPE, {**out, "raw": RAW,
                                           "rollback": applied["rollback"]}, mod=pp)
        self.assertIsNone(fpr.get(pp.FLOW_TYPE, "品牌名"))

    async def test_bad_param_names_are_blocked(self):
        res = {"edits": [], "params": [
            {"name": "dialogue", "value": "x", "quote": "预算这一维判严一点"},
            {"name": "品牌名", "value": "海底捞\n" * 900, "quote": "把品牌名统一叫"},
        ], "notes": []}
        out = await self.parse(res)
        self.assertEqual(out["params"], [])
        errors = " / ".join(b["error"] for b in out["blocked"])
        self.assertIn("占位符", errors)
        self.assertIn("超过上限", errors)

    async def test_notes_never_write_anything(self):
        """「这件事要改流程代码」那一堆只是给人看的说明，本层一个字都不落。"""
        res = {"edits": [], "params": [],
               "notes": [{"quote": "这一版的红线里不要提竞品车型",
                          "need": "竞品禁词在 rules.repair_items 里，要改 .py"}]}
        out = await self.parse(res)
        self.assertEqual(out["edits"], [])
        self.assertEqual(len(out["notes"]), 1)
        self.assertEqual(po.counts_by_flow().get(pp.FLOW_TYPE, 0), 0)

    async def test_edits_are_capped_per_parse(self):
        """一次改满 N 格以上只可能是模型跑飞；超出的行报「没落地」而不是静默丢。"""
        refs = [k for k, v in pparse.targets(pp).items()
                if k.endswith("::values") and not v["runtime"]]
        self.assertGreaterEqual(len(refs), 3)
        res = {"edits": [{"ref": r, "content": f"10万内\n10-15万\n未提及\n档位{i}",
                          "quote": "取值就留这三档"} for i, r in enumerate(refs[:3])],
               "params": [], "notes": []}
        with mock.patch.object(pa, "MAX_EDITS", 2):
            out = await self.parse(res)
        self.assertEqual(len(out["edits"]), 2)
        self.assertTrue(any("一次最多改 2 个格子" in b.get("error", "")
                            for b in out["blocked"]))

    async def test_rendered_doc_shows_what_a_human_would_read(self):
        res = {"edits": [{"ref": "dim:1672::values", "content": DIM_VALUES,
                          "quote": "取值就留这三档"}],
               "params": [{"name": "品牌名", "value": "海底捞", "quote": "把品牌名统一叫"}],
               "notes": [{"quote": "这一版的红线里", "need": "竞品禁词要改 rules.py"}]}
        out = await self.parse(res)
        doc = out["rendered"]
        self.assertIn("最后一次解析出来的这一版", doc)
        self.assertIn("1672", doc)
        self.assertIn(DIM_VALUES, doc)
        self.assertIn("品牌名 = 海底捞", doc)
        self.assertIn("竞品禁词要改 rules.py", doc)

    async def test_flow_without_text_slots_refuses_before_the_model(self):
        from flows.text_qc import prompt_parts as tq

        out = await pa.parse("text_qc", RAW, mod=tq, flow_name="文本质检")
        self.assertFalse(out["ok"])
        self.assertIn("没有可写的正文格子", out["error"])
        self.assertFalse(out["called"])   # 模型根本没打过，这一趟一分钱没花


class DocStoreTest(_Base):
    async def test_pending_row_round_trips_and_list_omits_bodies(self):
        doc = {"edits": [{"ref": "a::b", "content": "x"}], "blocked": [], "params": [],
               "notes": [], "usage": {"prompt": 1}, "rendered": "# 这一版", "model": "m"}
        doc_id = await pd.create(pp.FLOW_TYPE, RAW, doc=doc)
        row = await pd.get(pp.FLOW_TYPE, doc_id)
        self.assertEqual([row["state"], row["edit_count"], row["blocked_count"]],
                         ["pending", 1, 0])
        self.assertEqual(row["raw"], RAW)
        rows = await pd.list_docs(pp.FLOW_TYPE)
        self.assertEqual(len(rows), 1)
        self.assertNotIn("raw", rows[0])       # 清单不背几万字
        self.assertNotIn("edits", rows[0])
        latest = await pd.latest(pp.FLOW_TYPE, state="pending")
        self.assertEqual(latest["doc_id"], doc_id)

    async def test_applied_doc_cannot_be_deleted_or_applied_twice(self):
        doc_id = await pd.create(pp.FLOW_TYPE, RAW, doc={"edits": [], "blocked": [],
                                                        "params": [], "notes": []})
        await pd.promote(pp.FLOW_TYPE, doc_id, state="applied", rollback=[])
        with self.assertRaises(pd.PromptDocError):
            await pd.discard(pp.FLOW_TYPE, doc_id)
        row = await pd.get(pp.FLOW_TYPE, doc_id)
        self.assertEqual(row["state"], "applied")
        self.assertIsNone(await pd.latest(pp.FLOW_TYPE, state="reverted"))

    async def test_discard_removes_a_pending_draft(self):
        doc_id = await pd.create(pp.FLOW_TYPE, RAW, doc={"edits": []})
        self.assertEqual(await pd.discard(pp.FLOW_TYPE, doc_id), 1)
        self.assertIsNone(await pd.get(pp.FLOW_TYPE, doc_id))


class ApiTest(_Base):
    """接口层：草稿落成之后那一半 —— 列表、生效、回滚都走真 HTTP。"""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        from httpx import ASGITransport, AsyncClient

        from fastapi import FastAPI

        from api import routers

        app = FastAPI()
        for r in routers:
            app.include_router(r)
        self.client = AsyncClient(transport=ASGITransport(app=app),
                                  base_url="http://svc", timeout=30)
        self.addCleanup(self.client.aclose)

    async def post(self, url, body):
        resp = await self.client.post(url, json=body)
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    async def get(self, url):
        resp = await self.client.get(url)
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    async def decompose(self, result, raw=RAW):
        """真跑一遍拆解那一步并把草稿落库，回那一步的产物。

        这里不起 worker，直接调 ``decompose``，模型那一轮换成 ``_replay``：precheck、
        三道闸、草稿落库、逐行再验、生效与回滚都还是生产代码，只有「工具什么时候被调」
        是桩。
        """
        with _replay(result):
            return await parse_steps.decompose({"target_type": pp.FLOW_TYPE,
                                                "raw": raw})

    async def test_parse_apply_revert_round_trip_over_http(self):
        res = {"edits": [{"ref": "dim:1672::values", "content": DIM_VALUES,
                          "quote": "取值就留这三档"}],
               "params": [], "notes": []}
        step = await self.decompose(res)
        self.assertTrue(step.ok, step.error)
        doc_id = step.data["doc_id"]
        self.assertIsNone(po.get(pp.FLOW_TYPE, "dim:1672", "values"))

        listed = (await self.get(f"/api/flow/config/prompt/docs"
                                 f"?type={pp.FLOW_TYPE}"))["data"]["docs"]
        self.assertEqual([d["doc_id"] for d in listed], [doc_id])
        self.assertEqual(listed[0]["edit_count"], 1)
        self.assertEqual(listed[0]["state"], "pending")

        applied = (await self.post("/api/flow/config/prompt/apply",
                                   {"type": pp.FLOW_TYPE, "doc_id": doc_id}))["data"]
        self.assertEqual(len(applied["applied"]), 1)
        self.assertEqual(po.get(pp.FLOW_TYPE, "dim:1672", "values"), DIM_VALUES)
        self.assertEqual((await self.get(f"/api/flow/config/prompt/doc"
                                         f"?type={pp.FLOW_TYPE}&doc_id={doc_id}"))
                         ["data"]["state"], "applied")
        latest = (await self.get(f"/api/flow/config/prompt/doc/latest"
                                 f"?type={pp.FLOW_TYPE}"))["data"]
        self.assertEqual(latest["doc"]["doc_id"], doc_id)
        self.assertIn("1672", latest["doc"]["rendered"])

        # 同一版不能生效第二次
        again = await self.post("/api/flow/config/prompt/apply",
                                {"type": pp.FLOW_TYPE, "doc_id": doc_id})
        self.assertFalse(again["ok"])
        self.assertIn("不能生效两次", again["error"])

        back = (await self.post("/api/flow/config/prompt/revert",
                                {"type": pp.FLOW_TYPE, "doc_id": doc_id}))["data"]
        self.assertEqual(len(back["restored"]), 1)
        self.assertIsNone(po.get(pp.FLOW_TYPE, "dim:1672", "values"))

    async def test_the_submit_endpoint_hands_back_a_task_not_a_draft(self):
        """解析接口只登记：回 task_id，草稿表还是空的，一个字节都不在请求里跑。"""
        out = await self.post("/api/flow/config/prompt/parse",
                              {"type": pp.FLOW_TYPE, "raw": RAW})
        self.assertTrue(out["ok"], out.get("error"))
        self.assertEqual(set(out["data"]), {"type", "task_id", "status", "reused",
                                           "stream"})
        self.assertEqual(await pd.list_docs(pp.FLOW_TYPE), [],
                         "登记任务这一步不该已经有草稿")

    async def test_unknown_doc_and_empty_raw_are_reported(self):
        self.assertFalse((await self.post("/api/flow/config/prompt/apply",
                                          {"type": pp.FLOW_TYPE,
                                           "doc_id": "nope"}))["ok"])
        out = await self.post("/api/flow/config/prompt/parse",
                              {"type": pp.FLOW_TYPE, "raw": "  "})
        self.assertFalse(out["ok"])
        self.assertIn("没有收到提示词正文", out["error"])
        self.assertNotIn("钱", out["error"])   # 没落点的拒绝不许谎称花了钱

    async def test_flow_without_parts_module_says_so(self):
        # 举例的流程必须真的没有 prompt_parts：alarm_recognize 补上档位清单后已经不满足
        # 这个前提（它走的是「只有模型档位、没有正文格子」那条分支，上面另有一条测它）。
        out = await self.post("/api/flow/config/prompt/parse",
                              {"type": "asr_transcribe", "raw": RAW})
        self.assertFalse(out["ok"])
        self.assertIn("未开放提示词配置", out["error"])
        self.assertNotIn("钱", out["error"])

    async def test_an_override_typed_on_the_screen_lands_and_shows_in_the_doc(self):
        """界面上重打的那版走 HTTP 落库：库里、回执、给人看的模板三处必须是同一版文字。"""
        res = {"edits": [{"ref": "dim:1672::values", "content": DIM_VALUES,
                          "quote": "取值就留这三档"}], "params": [], "notes": []}
        doc_id = (await self.decompose(res)).data["doc_id"]
        rewritten = "10万内\n10-15万\n未提及\n只认客户说出口的数"
        applied = (await self.post("/api/flow/config/prompt/apply",
                                   {"type": pp.FLOW_TYPE, "doc_id": doc_id,
                                    "overrides": {"dim:1672::values": rewritten}}))["data"]
        want = pp.validate("dim:1672", "values", rewritten)
        self.assertEqual(po.get(pp.FLOW_TYPE, "dim:1672", "values"), want)
        self.assertTrue(applied["applied"][0]["human_edited"])
        row = (await self.get(f"/api/flow/config/prompt/doc"
                              f"?type={pp.FLOW_TYPE}&doc_id={doc_id}"))["data"]
        self.assertIn("只认客户说出口的数", row["rendered"])
        self.assertIn("生效前人改过", row["rendered"])

        # 形状不对的 overrides 当场拒，而且是在「这份草稿能不能生效」之前拒：
        # 传了个数字进来，静默 str() 成一个格子正文是最坏的结果。
        bad = await self.post("/api/flow/config/prompt/apply",
                              {"type": pp.FLOW_TYPE, "doc_id": doc_id,
                               "overrides": {"dim:1669::values": 123}})
        self.assertFalse(bad["ok"])
        self.assertIn("overrides", bad["error"])

    async def test_the_field_names_the_new_screen_reads_are_all_there(self):
        """这一屏没法用浏览器走查（进 /web 要后台口令），所以把界面读到的键名钉在这里。

        前端按名字取值，回参少一个键就是页面上多一处 undefined —— 那种错在契约层
        一秒就能抓住，在页面上要等人点开才发现。
        """
        res = {"edits": [{"ref": "dim:1672::values", "content": DIM_VALUES,
                          "quote": "取值就留这三档", "why": "按客户说的数分档"},
                         {"ref": "dim:9999::values", "content": DIM_VALUES,
                          "quote": "取值就留这三档"},
                         {"ref": "extract.*::model", "content": "qwen-max",
                          "quote": "这一版的红线里"}],
               "params": [{"name": "品牌名", "value": "海底捞", "label": "门店品牌",
                           "quote": "把品牌名统一叫"}],
               "notes": [{"quote": "这一版的红线里", "need": "竞品禁词要改 rules.py"}]}
        step = await self.decompose(res)
        self.assertTrue(step.ok, step.error)
        # 任务那一步只回这些：进度逐行进事件表，正文都在草稿里
        for key in ("target_type", "doc_id", "state", "model", "usage", "iters",
                    "tool_calls", "edit_count", "blocked_count", "param_count",
                    "note_count", "unsourced", "needs_materialize", "raw_chars",
                    "finish_summary"):
            self.assertIn(key, step.data)

        # 草稿那一行才是确认屏读的全部字段（屏面上没有一处再读解析回执，任务只给 doc_id）
        doc_id = step.data["doc_id"]
        out = (await self.get(f"/api/flow/config/prompt/doc"
                              f"?type={pp.FLOW_TYPE}&doc_id={doc_id}"))["data"]
        for key in ("flow_type", "doc_id", "state", "raw", "rendered", "model",
                    "usage", "edits", "blocked", "params", "notes", "error",
                    "edit_count", "blocked_count", "updated_by", "created_at",
                    "applied_at", "rollback"):
            self.assertIn(key, out)
        self.assertEqual(len(out["blocked"]), 2)  # 未知格子 + 模型档位
        self.assertEqual(out["notes"][0]["need"], "竞品禁词要改 rules.py")
        for key in ("ref", "label", "scope", "part_label", "node_label", "whole",
                    "max_chars", "before", "before_sha1", "after_sha1", "chars",
                    "changed", "unsourced", "quote", "why", "source_before"):
            self.assertIn(key, out["edits"][0])
        for key in ("name", "value", "label", "note", "quote", "unsourced",
                    "creates", "before", "changed"):
            self.assertIn(key, out["params"][0])
        self.assertIn("ref", out["blocked"][0])
        self.assertIn("error", out["blocked"][0])

        # 时间必须是字符串：页面拿它算「几分钟前」，喂进 Date 的得是 ISO 文本
        listed = (await self.get(f"/api/flow/config/prompt/docs"
                                 f"?type={pp.FLOW_TYPE}"))["data"]["docs"][0]
        for key in ("doc_id", "state", "model", "edit_count", "blocked_count",
                    "error", "updated_by", "created_at", "applied_at"):
            self.assertIn(key, listed)
        self.assertIsInstance(listed["created_at"], str)
        self.assertIsNone(listed["applied_at"])

        await self.post("/api/flow/config/prompt/apply",
                        {"type": pp.FLOW_TYPE, "doc_id": doc_id})
        row = (await self.get(f"/api/flow/config/prompt/doc"
                              f"?type={pp.FLOW_TYPE}&doc_id={doc_id}"))["data"]
        for key in ("state", "raw", "rendered", "edits", "blocked", "params",
                    "notes", "usage", "rollback", "applied_at", "updated_by"):
            self.assertIn(key, row)
        self.assertEqual(row["state"], "applied")
        self.assertIsInstance(row["applied_at"], str)
        # 生效之后 edits 收窄成真正落的那几条：界面上才敢说「这 1 条生效了」
        self.assertEqual([e["ref"] for e in row["edits"]], ["dim:1672::values"])
        self.assertIn("品牌名 = 海底捞", row["rendered"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
