# -*- coding: utf-8 -*-
"""拆解搬进长任务运行时这一层的测试（flows/prompt_parse + 提交即回 task_id）。

跑法::

    python app/tests/prompt_parse_flow_test.py

三段各守一件事：

1. **接口只登记，不干活**：``/prompt/parse`` 立刻回 ``task_id``；能在三毫秒里判出来的
   拒绝（没正文、超字数、这条流程没有落点）当场回错，一条任务都不登记 —— 登记了就是
   白占一个 worker 坑。同一份原文在跑完之前重复提交接上同一条任务，不再付一遍钱。
2. **进度是真进了事件表**：智能体每吐一行，``flow_task_events`` 就多一行；拆失败时
   走过的行照样留着（那笔钱走到哪儿得说得出），但草稿一行都不留。
3. **换了这个动作没碰生效表**：整条链跑完 ``flow_prompt_overrides`` / ``flow_params``
   还是空的，生效依旧只由 ``/prompt/apply`` 那一头点。

模型一律用桩替（``prompt_agent.parse`` 打桩、``_run_agent`` 打雷），钱和随机性都不进
契约层；真实一次拆解在探针的 e2e 层（带 ``QC_PARSE_PROBE=1``）。
"""
import os
import sys
import tempfile
import unittest
from unittest import mock
from unittest.async_case import IsolatedAsyncioTestCase

import httpx

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from common import flow_params as fpr  # noqa: E402
from common import prompt_docs as pd  # noqa: E402
from common import prompt_overrides as po  # noqa: E402
from common import prompt_parser as pparse  # noqa: E402
from common import runtime, task_db, task_repo  # noqa: E402
from flows import FLOW_REGISTRY  # noqa: E402
from flows.prompt_parse import steps as parse_steps  # noqa: E402
from flows.tag_extract import prompt_parts as pp  # noqa: E402

RAW = """预算这一维判严一点：只认客户自己说出口的数，销售猜的不要算。
取值就留这三档：10万内、10-15万、未提及。
"""
DIM_VALUES = "10万内\n10-15万\n未提及"
EDIT_ROW = {"ref": "dim:1672::values", "node": "dim:1672", "part": "values",
            "label": "维度 1672：预算区间 · 值域", "content": DIM_VALUES,
            "quote": "取值就留这三档", "why": "按客户说的数分档", "chars": 15,
            "before": "", "after_sha1": "x", "before_sha1": "y", "changed": True}
DEFAULT_LINES = (("accept", "记下改动：维度 1672 · 值域 15 字"),
                 ("finish", "拆解结束"))


def _doc(**more):
    """一份「拆解层已经拆完」的草稿（形状与 ``prompt_agent.build_doc`` 一致）。"""
    out = {"ok": True, "edits": [dict(EDIT_ROW)], "blocked": [], "params": [],
           "notes": [], "unsourced": 0, "needs_materialize": 0,
           "model": "stub-flash", "usage": {"prompt": 900, "completion": 120, "calls": 3},
           "iters": 4, "tool_calls": 6, "finished_reason": "completed_by_finish_tool",
           "finish_summary": "落了 1 格", "raw_chars": len(RAW), "system_chars": 2500}
    out.update(more)
    return out


async def _no_model(*_a, **_kw):
    raise AssertionError("契约层不许打模型：这条链上每一步都该走在桩里")


def _stub_parse(result: dict | None = None, *, lines=DEFAULT_LINES, sink: list | None = None):
    """把智能体换成「吐这几行进度，然后回这份草稿」，并记下它被怎么调的。"""
    async def fake(flow_type, raw, *, mod, flow_name="", model=None,
                   max_iters=20, on_event=None):
        if sink is not None:
            sink.append({"flow_type": flow_type, "model": model,
                         "max_iters": max_iters, "flow_name": flow_name})
        for line in lines:
            # 一行进度 = (标记, 文字) 或 (标记, 文字, 额外字段)：真智能体在模型那一行
            # 上还带累计 token，事件表留不留得住要在这条桩上一起验。
            if on_event is not None:
                await on_event({"kind": line[0], "text": line[1], "secs": 1.5,
                                **(line[2] if len(line) > 2 else {})})
        out = dict(result if result is not None else _doc(**{}))
        if out.get("ok"):
            out["raw"] = raw
        return out
    return mock.patch("common.prompt_agent.parse", fake)


class _Base(IsolatedAsyncioTestCase):
    """临时 SQLite + 只挂业务路由；``worker=True`` 的子类才真起 worker 池。"""

    worker = False

    async def asyncSetUp(self) -> None:
        from common import settings as st

        self._saved = dict(po._vals)
        po._vals.clear()
        self._saved_params = dict(fpr._rows)
        fpr._rows.clear()
        pp._DIM_CACHE.clear()
        db_path = os.path.join(tempfile.mkdtemp(prefix="ppf_"), "ppf.db").replace("\\", "/")
        os.environ["FLOW_DB_URL"] = f"sqlite+aiosqlite:///{db_path}"
        os.environ["FLOW_RUNTIME"] = "on" if self.worker else "off"
        os.environ["FLOW_WORKER_CONCURRENCY"] = "1"
        os.environ["FLOW_POLL_INTERVAL"] = "0.05"
        os.environ["FLOW_LEASE_SECS"] = "10"
        # 兜底闸：谁绕过了上面的桩真去打模型，就在这里炸掉而不是悄悄花钱
        self._guard = mock.patch("common.prompt_agent._run_agent", _no_model)
        self._guard.start()
        self.rt = await runtime.start_runtime()
        await po.load(force=True)
        await fpr.load(force=True)
        await st.load(force=True)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self._app()), base_url="http://svc",
            timeout=30)
        self.addCleanup(self._cleanup)

    @staticmethod
    def _app():
        from fastapi import FastAPI

        from api import routers

        app = FastAPI()
        for r in routers:
            app.include_router(r)
        return app

    async def _cleanup(self) -> None:
        await self.client.aclose()
        self._guard.stop()
        if self.rt is not None:
            await runtime.stop_runtime(drain_secs=2)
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

    async def post_parse(self, **body):
        resp = await self.client.post("/api/flow/config/prompt/parse",
                                      json={"type": "tag_extract", "raw": RAW, **body})
        return resp.json()

    async def wait_terminal(self, task_id: str, timeout: float = 20.0):
        import asyncio

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        row = None
        while loop.time() < deadline:
            row = await task_repo.get(task_id)
            if row is not None and row.status in task_db.TERMINAL:
                return row
            await asyncio.sleep(0.05)
        self.fail(f"任务 {task_id} 没到终态（最后 {row.status if row else None}）")


class SubmitTest(_Base):
    """接口那一段：登记任务、不干活、该拒的当场拒。"""

    async def test_submit_returns_task_id_and_lands_nothing(self):
        body = await self.post_parse()
        self.assertTrue(body["ok"], body.get("error"))
        data = body["data"]
        self.assertEqual(data["status"], task_db.PENDING)
        self.assertFalse(data["reused"])
        self.assertEqual(data["stream"], f"/api/ai/tasks/{data['task_id']}/stream")
        row = await task_repo.get(data["task_id"])
        self.assertEqual(row.flow_type, "prompt_parse")
        self.assertEqual(row.input["target_type"], "tag_extract")
        self.assertEqual(row.input["raw"], RAW.strip(), "登记的是去掉首尾空白的那一份")
        # 一次都不重跑：这一步失败多半是重跑也不会变的事，重跑等于再烧一遍上下文
        self.assertEqual(row.max_attempts, 1)
        self.assertLess(row.priority, 100, "配置时的交互请求不该排在一波业务任务后面")
        self.assertEqual(await pd.list_docs("tag_extract"), [])
        self.assertEqual(po._vals, {}, "登记任务这一步不该碰生效表")

    async def test_task_waits_when_runtime_is_off(self):
        """FLOW_RUNTIME=off：任务照样登记（等运行时开回来再跑），接口不假装跑完了。"""
        body = await self.post_parse()
        row = await task_repo.get(body["data"]["task_id"])
        self.assertEqual(row.status, task_db.PENDING)

    async def test_refusals_cost_no_task(self):
        """三条不用打模型就能判出来的拒绝：一条任务都不登记。"""
        cases = (
            ({"raw": "   "}, "没有收到提示词正文"),
            ({"raw": "一" * (pparse.MAX_RAW_CHARS + 1)}, "超过"),
            ({"type": "text_qc", "raw": "预算判严一点"}, "没有可写的正文格子"),
            ({"type": "no_such_flow", "raw": RAW}, "找不到流程"),
        )
        for body, expect in cases:
            got = await self.post_parse(**body)
            self.assertFalse(got["ok"], f"{expect} 这条本该被拒：{got}")
            self.assertIn(expect, got["error"])
        self.assertEqual(await task_repo.list_tasks("prompt_parse"), [],
                         "被当场拒绝的提交不该留下任务行")

    async def test_same_raw_reuses_the_in_flight_task(self):
        """同一份原文贴两次（手抖/页面重试）接上同一条任务，不再付一遍钱。"""
        first = await self.post_parse()
        again = await self.post_parse()
        self.assertEqual(again["data"]["task_id"], first["data"]["task_id"])
        self.assertTrue(again["data"]["reused"])
        other = await self.post_parse(raw=RAW + "品牌名统一叫「海底捞」。")
        self.assertNotEqual(other["data"]["task_id"], first["data"]["task_id"])

    async def test_body_must_be_an_object(self):
        resp = await self.client.post("/api/flow/config/prompt/parse", json=["不是对象"])
        self.assertFalse(resp.json()["ok"])


class DecomposeStepTest(_Base):
    """步骤本体：进度进事件表、草稿进草稿表、生效表一个字不动。"""

    async def test_progress_lines_land_in_event_table(self):
        row, _ = await task_repo.submit("prompt_parse", input={"raw": RAW})
        with _stub_parse(_doc()):
            res = await parse_steps.decompose(
                {"flow_id": row.task_id, "target_type": "tag_extract", "raw": RAW})
        self.assertTrue(res.ok, res.error)
        events = [e for e in await task_repo.read_events(row.task_id, after=0)
                  if e.status == parse_steps.LINE_STATUS]
        self.assertEqual([e.data["mark"] for e in events], ["accept", "finish", "saved"])
        self.assertEqual({e.step for e in events}, {parse_steps.STEP_NAME})
        self.assertEqual(events[0].data["secs"], 1.5)
        self.assertIn("doc_id", events[-1].data["line"])
        docs = await pd.list_docs("tag_extract")
        self.assertEqual([d["doc_id"] for d in docs], [res.data["doc_id"]])
        self.assertEqual(docs[0]["state"], "pending")
        self.assertEqual(docs[0]["edit_count"], 1)
        self.assertEqual(res.data["edit_count"], 1)
        self.assertEqual(res.data["iters"], 4)
        self.assertEqual(res.data["state"], "pending")
        self.assertEqual(po._vals, {}, "拆解这一步一个字都不许进生效表")
        self.assertEqual(fpr.of("tag_extract"), [])

    async def test_the_token_bill_stays_on_the_line_that_paid_it(self):
        """进度行左边那列只是秒数，读的人还要知道「到这行为止烧了多少」。

        智能体在每一轮模型答完时把累计入/出/缓存命中挂在同一行上带出来；这一步只挑这三
        个数字进事件表，其余字段（清单命中数、工具名）是给模型看的，不该跟着进库。
        """
        row, _ = await task_repo.submit("prompt_parse", input={"raw": RAW})
        with _stub_parse(
                _doc(),
                lines=(("model", "第 1 轮模型答完：入 16873 / 出 121（缓存命中 0）",
                        {"call": 1, "used_in": 16873, "used_out": 121, "used_cached": 0}),
                       ("list", "查格子索引：命中 221 个", {"matched": 221}))):
            await parse_steps.decompose(
                {"flow_id": row.task_id, "target_type": "tag_extract", "raw": RAW})
        events = [e for e in await task_repo.read_events(row.task_id, after=0)
                  if e.status == parse_steps.LINE_STATUS]
        self.assertEqual(events[0].data["used_in"], 16873)
        self.assertEqual(events[0].data["used_out"], 121)
        self.assertEqual(events[0].data["used_cached"], 0)
        self.assertEqual(set(events[0].data), {"line", "mark", "secs",
                                              "used_in", "used_out", "used_cached"})
        self.assertNotIn("used_in", events[1].data, "没花钱的行不该冒充有账")
        self.assertNotIn("matched", events[0].data, "给模型看的字段不进事件表")

    async def test_failure_keeps_progress_but_leaves_no_draft(self):
        row, _ = await task_repo.submit("prompt_parse", input={"raw": RAW})
        with _stub_parse({"ok": False, "error": "拆解中断：读超时（已等 61 秒）",
                          "called": True},
                         lines=(("accept", "记下改动：维度 1672 · 值域 15 字"),)):
            res = await parse_steps.decompose(
                {"flow_id": row.task_id, "target_type": "tag_extract", "raw": RAW})
        self.assertFalse(res.ok)
        self.assertIn("读超时", res.error)
        marks = [e.data["mark"] for e in await task_repo.read_events(row.task_id, after=0)
                 if e.status == parse_steps.LINE_STATUS]
        self.assertEqual(marks, ["accept"], "中断前走过的行要留下：钱走到哪得看得见")
        self.assertEqual(await pd.list_docs("tag_extract"), [], "半途而废的不算草稿")

    async def test_step_without_a_task_id_still_produces_a_draft(self):
        """脚本里直接调这一步（没有 flow_id）：不写事件、不炸，草稿照样落。"""
        with _stub_parse(_doc()):
            res = await parse_steps.decompose({"target_type": "tag_extract", "raw": RAW})
        self.assertTrue(res.ok, res.error)
        self.assertEqual(len(await pd.list_docs("tag_extract")), 1)

    async def test_target_type_is_not_the_tool_flow(self):
        """worker 会把 ``flow_type`` 填成 prompt_parse；照它读的话就去拆「拆解流程」自己。"""
        sink: list = []
        row, _ = await task_repo.submit("prompt_parse", input={"raw": RAW})
        with _stub_parse(_doc(), sink=sink):
            await parse_steps.decompose({"flow_id": row.task_id, "raw": RAW,
                                         "flow_type": "prompt_parse"})
        self.assertEqual(sink[0]["flow_type"], "tag_extract")
        self.assertEqual(sink[0]["flow_name"], "标签提取与总结")

    async def test_unconfigured_flow_fails_before_any_money(self):
        res = await parse_steps.decompose({"raw": RAW, "target_type": "passenger_flow"})
        self.assertFalse(res.ok)
        self.assertIn("未开放提示词配置", res.error)

    async def test_max_iters_and_model_come_from_the_task_input(self):
        sink: list = []
        with _stub_parse(_doc(), sink=sink):
            await parse_steps.decompose({"raw": RAW, "target_type": "tag_extract",
                                         "max_iters": 7, "model": "qwen3.8-flash"})
            await parse_steps.decompose({"raw": RAW, "target_type": "tag_extract",
                                         "max_iters": "不是数"})
        from common import prompt_agent as pagent

        self.assertEqual(sink[0]["max_iters"], 7)
        self.assertEqual(sink[0]["model"], "qwen3.8-flash")
        self.assertEqual(sink[1]["max_iters"], pagent.DEFAULT_MAX_ITERS)
        self.assertIsNone(sink[1]["model"], "空串要换成 None，不然档位覆盖不了设置中心")


class WiringTest(_Base):
    """整条链：HTTP 登记 → worker 认领 → 进度进事件表 → 终态带回 doc_id。"""

    worker = True

    async def test_submitted_parse_runs_and_is_readable_as_a_task(self):
        with _stub_parse(_doc()):
            body = await self.post_parse()
            row = await self.wait_terminal(body["data"]["task_id"])
        self.assertEqual(row.status, task_db.SUCCEEDED, row.error)
        step = (await self.client.get(
            f"/api/ai/tasks/{row.task_id}/steps/{parse_steps.STEP_NAME}")).json()
        self.assertTrue(step["ok"], step)
        # 信封的 data 里还有一层 {task_id, step, data}：那一层才是这一步的产物
        doc_id = step["data"]["data"]["doc_id"]
        self.assertEqual(step["data"]["data"]["state"], "pending")

        docs = (await self.client.get("/api/flow/config/prompt/docs?type=tag_extract")).json()
        self.assertEqual([d["doc_id"] for d in docs["data"]["docs"]], [doc_id])
        doc = (await self.client.get(
            f"/api/flow/config/prompt/doc?type=tag_extract&doc_id={doc_id}")).json()
        self.assertEqual(doc["data"]["edits"][0]["ref"], "dim:1672::values")

        events = (await self.client.get(f"/api/ai/tasks/{row.task_id}/events")).json()
        marks = [e["data"]["mark"] for e in events["data"]["events"]
                 if e["status"] == parse_steps.LINE_STATUS]
        self.assertEqual(marks[:2], ["accept", "finish"])
        self.assertEqual(po._vals, {}, "跑完整条链也不该有一个字进生效表")

    async def test_a_failed_parse_reaches_terminal_failed_without_retry(self):
        """max_attempts=1：失败直达终态，不会把整份上下文再烧一遍模型。"""
        with _stub_parse({"ok": False, "error": "拆解中断：模型没答上", "called": True}):
            body = await self.post_parse()
            row = await self.wait_terminal(body["data"]["task_id"])
        self.assertEqual(row.status, task_db.FAILED)
        self.assertEqual(row.attempt, 1)
        self.assertIn("模型没答上", row.error or "")
        self.assertEqual(await pd.list_docs("tag_extract"), [])
        # 页面读的是任务详情那一层：钱走到哪一步得在这儿说得出，不能只在库里
        detail = (await self.client.get(f"/api/ai/tasks/{row.task_id}")).json()
        self.assertTrue(detail["ok"], detail)
        self.assertIn("模型没答上", str(detail["data"]))


class VisibilityTest(_Base):
    """工具流程藏的是「拿这段数据跑它」那个入口，不是它跑过的账。"""

    async def test_hidden_from_board_but_still_executable(self):
        self.assertIn("prompt_parse", FLOW_REGISTRY)
        self.assertTrue(FLOW_REGISTRY["prompt_parse"]["internal"])
        listed = (await self.client.get("/api/flow/list")).json()["data"]
        self.assertNotIn("prompt_parse", [f["key"] for f in listed])
        self.assertIn("tag_extract", [f["key"] for f in listed])
        conf = (await self.client.get("/api/flow/config/flows")).json()["data"]["flows"]
        self.assertNotIn("prompt_parse", [f["key"] for f in conf])
        # 通用任务接口照样能提交它（按 task_id 查、按类型筛的时候要说得清是谁）
        resp = await self.client.post("/api/ai/tasks", json={
            "type": "prompt_parse", "input": {"target_type": "tag_extract", "raw": RAW}})
        self.assertTrue(resp.json()["ok"], resp.json())
        self.assertEqual(resp.json()["data"]["flow_type"], "prompt_parse")


if __name__ == "__main__":
    unittest.main(verbosity=2)
