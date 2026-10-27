# -*- coding: utf-8 -*-
# pylint: disable=protected-access
"""接口层端到端测试：提交即返回、任务查询、SSE 纯订阅、续跑/取消、看板兼容。

跑法::

    python app/tests/flow_api_test.py

只挂自定义业务路由（api/ 包自动发现），不启动整个 agentscope 应用，
这样测的是「接口 → 任务表 → worker」这条链，不受框架启动成本影响。
"""
import asyncio
import json
import os
import sys
import tempfile
import unittest
from unittest.async_case import IsolatedAsyncioTestCase

import httpx

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from common import runtime, task_db, task_repo  # noqa: E402
from flows import FLOW_REGISTRY  # noqa: E402
from tests.flow_runtime_test import BIG_TEXT, DEMO_FLOWS  # noqa: E402

API_KEY = "***"


def _build_app():
    from fastapi import FastAPI

    from api import routers

    app = FastAPI()
    for r in routers:
        app.include_router(r)
    return app


class FlowApiTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="flow_api_test_")
        db_path = os.path.join(self.tmpdir, "api.db").replace("\\", "/")
        os.environ["FLOW_DB_URL"] = f"sqlite+aiosqlite:///{db_path}"
        os.environ["API_KEY"] = API_KEY
        os.environ["FLOW_RETRY_BACKOFF"] = "1,1,1"
        os.environ["FLOW_WORKER_CONCURRENCY"] = "2"
        os.environ["FLOW_LEASE_SECS"] = "10"
        os.environ["FLOW_POLL_INTERVAL"] = "0.05"
        os.environ["FLOW_PROGRESS_FLUSH"] = "0.05"
        os.environ.pop("FLOW_RUNTIME", None)

        for key, build in DEMO_FLOWS.items():
            FLOW_REGISTRY[key] = {
                "key": key, "name": key, "description": "test fixture",
                "input": "text", "api": "", "build": build,
            }

        self.rt = await runtime.start_runtime()
        self.app = _build_app()
        transport = httpx.ASGITransport(app=self.app)
        self.client = httpx.AsyncClient(
            transport=transport, base_url="http://svc",
            headers={"X-API-Key": API_KEY}, timeout=30,
        )

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        await runtime.stop_runtime(drain_secs=2)
        for key in DEMO_FLOWS:
            FLOW_REGISTRY.pop(key, None)

    # ------------------------------------------------------------------ 工具
    async def wait_row(self, task_id: str, timeout: float = 15.0):
        row = None
        async for row in self._poll(task_id, timeout, lambda r: r.status in task_db.TERMINAL):
            pass
        if row is None or row.status not in task_db.TERMINAL:
            raise AssertionError(f"任务 {task_id} 未在 {timeout}s 内到终态")
        return row

    async def wait_status(self, task_id: str, *statuses: str,
                          timeout: float = 15.0):
        """等任务进入指定状态之一（RUNNING/AWAITING 这类中间态用）。"""
        want = set(statuses)
        row = None
        async for row in self._poll(task_id, timeout, lambda r: r.status in want):
            pass
        if row is None or row.status not in want:
            raise AssertionError(
                f"任务 {task_id} 未在 {timeout}s 内进入 {want}（停在 {row and row.status}）"
            )
        return row

    async def _poll(self, task_id: str, timeout: float, done):
        """把「 deadline 只算一次」收敛在这里 —— 之前每轮重新 +timeout 等于永不超时。"""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            row = await task_repo.get(task_id)
            yield row
            if row is not None and done(row):
                return
            if loop.time() >= deadline:
                return
            await asyncio.sleep(0.05)

    async def sse_frames(self, url: str, max_frames: int = 200,
                         timeout: float = 15.0) -> list[dict]:
        """读 SSE 直到 end / 读满 / 超时；返回解析出的 data 帧。

        一定要读到 ``end`` 再退出：httpx 的 ASGITransport 会等 app 侧生成器收尾，
        半路断开会把测试卡住（真实服务器有断开检测，不受影响）。
        """
        frames: list[dict] = []
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        async with self.client.stream("GET", url) as resp:
            # 注意不能在流里 aread()（会把正文吃掉），断言只比状态码
            self.assertEqual(resp.status_code, 200, resp.headers)
            buf = ""
            async for chunk in resp.aiter_text():
                buf += chunk
                while "\n\n" in buf:
                    raw, buf = buf.split("\n\n", 1)
                    data = [ln for ln in raw.split("\n") if ln.startswith("data: ")]
                    if not data:
                        continue  # 心跳注释帧（": ping ..."）
                    frames.append(json.loads(data[0][6:]))
                    if frames[-1].get("kind") == "end":
                        return frames
                if loop.time() > deadline or len(frames) >= max_frames:
                    return frames
        return frames

    # ------------------------------------------------------------------ 用例
    async def test_submit_returns_immediately(self) -> None:
        """POST /api/ai/tasks 不等执行：响应里就拿到 task_id，状态还是非终态。"""
        r = await self.client.post("/api/ai/tasks", json={
            "type": "demo_slow", "input": {"text": "s"}, "callback_url": None,
        })
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertTrue(body["ok"], body)
        data = body["data"]
        self.assertNotIn(data["status"], list(task_db.TERMINAL))
        self.assertIn("task_id", data)

        row = await task_repo.get(data["task_id"])
        self.assertEqual(row.flow_type, "demo_slow")
        await self.client.post(f"/api/ai/tasks/{data['task_id']}/cancel")

    async def test_task_completes_and_detail_exposes_steps(self) -> None:
        r = await self.client.post("/api/ai/tasks", json={
            "type": "demo_linear", "input": {"text": "hi"},
        })
        tid = r.json()["data"]["task_id"]
        done = await self.wait_row(tid)
        self.assertEqual(done.status, task_db.SUCCEEDED)

        detail = (await self.client.get(f"/api/ai/tasks/{tid}")).json()["data"]
        self.assertEqual(detail["status"], task_db.SUCCEEDED)
        self.assertEqual(detail["result"]["finalize"]["done"],
                         "hi|prepare|transform|done")
        self.assertIn("prepare", detail["payload_keys"])
        self.assertTrue(detail["trace"])

    async def test_large_step_body_is_previewed_in_api(self) -> None:
        """大正文任务：详情与看板只回预览，全文走 steps 端点，响应体积必须可控。"""
        r = await self.client.post("/api/ai/tasks", json={
            "type": "demo_big", "input": {"text": "a"},
        })
        tid = r.json()["data"]["task_id"]
        done = await self.wait_row(tid)
        self.assertEqual(done.status, task_db.SUCCEEDED)

        detail = (await self.client.get(f"/api/ai/tasks/{tid}")).json()["data"]
        size = len(json.dumps(detail, ensure_ascii=False))
        self.assertLess(size, 40_000, f"详情被单步 {len(BIG_TEXT)} 字正文撑爆：{size}B")
        self.assertTrue(detail["result"]["transcribe__truncated"],
                        "截断要显式告诉调用方，不能悄悄给半截")
        item = next(t for t in detail["trace"] if t["step"] == "transcribe")
        self.assertTrue(item["data_truncated"])
        self.assertGreater(item["data_bytes"], 100_000)
        self.assertNotIn("data", item,
                         "详情里 result 已经带预览了，trace 不能把同一份正文再发一遍")

        steps = (await self.client.get(f"/api/ai/tasks/{tid}/steps")).json()["data"]["steps"]
        self.assertEqual({s["step"] for s in steps}, {"transcribe", "summarize"})
        self.assertTrue(all(s["truncated"] or s["step"] == "summarize" for s in steps))

        full = (await self.client.get(
            f"/api/ai/tasks/{tid}/steps/transcribe")).json()["data"]
        self.assertEqual(full["data"]["text"], BIG_TEXT, "全文端点必须给回原样正文")
        self.assertEqual((await self.client.get(
            f"/api/ai/tasks/{tid}/steps/不存在")).status_code, 404)

    async def test_board_trace_still_shows_step_output(self) -> None:
        """前端没改：看板 trace 里每步仍要有 data（预览），详情面板不能空。"""
        await self.sse_frames("/api/flow/stream?type=demo_big&flow_id=b9&text=x")
        data = (await self.client.get(
            "/api/flow/trace?type=demo_big&flow_id=b9")).json()["data"]
        transcribe = next(t for t in data["trace"] if t["step"] == "transcribe")
        self.assertIsNotNone(transcribe.get("data"), "看板拿不到步骤输出就是回归")
        self.assertTrue(transcribe["data_truncated"])
        self.assertTrue(any(t["step"] == "summarize" and not t["data_truncated"]
                            for t in data["trace"]), "小结果应原样返回，不截断")

    async def test_wait_secs_gives_sync_semantics(self) -> None:
        """wait_secs>0 时同一个接口能等到终态，兼容必须同步拿结果的调用方。"""
        r = await self.client.post("/api/ai/tasks", json={
            "type": "demo_linear", "input": {"text": "sync"}, "wait_secs": 10,
        })
        data = r.json()["data"]
        self.assertEqual(data["status"], task_db.SUCCEEDED)
        self.assertEqual(data["result"]["finalize"]["done"],
                         "sync|prepare|transform|done")

    async def test_events_endpoint_uses_cursor(self) -> None:
        r = await self.client.post("/api/ai/tasks", json={
            "type": "demo_linear", "input": {"text": "ev"},
        })
        tid = r.json()["data"]["task_id"]
        await self.wait_row(tid)

        first = (await self.client.get(f"/api/ai/tasks/{tid}/events")).json()["data"]
        self.assertEqual(len(first["events"]), 6, first)
        cursor = first["events"][2]["id"]
        tail = (await self.client.get(
            f"/api/ai/tasks/{tid}/events?after={cursor}")).json()["data"]
        self.assertEqual([e["id"] for e in tail["events"]],
                         [e["id"] for e in first["events"][3:]])

    async def test_task_stream_is_pure_subscription(self) -> None:
        """SSE 只订阅不执行：先提交，再从流里看到 progress → result → end。"""
        r = await self.client.post("/api/ai/tasks", json={
            "type": "demo_linear", "input": {"text": "sse"},
        })
        tid = r.json()["data"]["task_id"]
        frames = await self.sse_frames(f"/api/ai/tasks/{tid}/stream")
        kinds = [f["kind"] for f in frames]
        self.assertIn("progress", kinds)
        self.assertEqual(kinds[-1], "end")
        self.assertEqual(kinds[-2], "result")
        result = frames[-2]
        self.assertTrue(result["ok"])
        self.assertEqual(result["steps"]["finalize"]["done"],
                         "sse|prepare|transform|done")
        # 帧带 id，前端重连可用 Last-Event-ID 续看
        progress = [f for f in frames if f["kind"] == "progress"]
        self.assertTrue(all("id" in f for f in progress))

    async def test_stream_reconnect_resumes_from_cursor(self) -> None:
        """断开重连只补游标之后的事件，不会重复推已经看过的步骤。"""
        r = await self.client.post("/api/ai/tasks", json={
            "type": "demo_linear", "input": {"text": "rc"}, "wait_secs": 10,
        })
        data = r.json()["data"]
        tid = data["task_id"]
        all_frames = await self.sse_frames(f"/api/ai/tasks/{tid}/stream")
        seen_ids = [f["id"] for f in all_frames if "id" in f]
        self.assertTrue(seen_ids)

        tail = await self.sse_frames(f"/api/ai/tasks/{tid}/stream?after={seen_ids[2]}")
        self.assertEqual([f["id"] for f in tail if "id" in f], seen_ids[3:])

    async def test_resume_awaiting_task_with_decision(self) -> None:
        """挂起的任务：查详情看到 awaiting，resume 带决策后跑完。"""
        r = await self.client.post("/api/ai/tasks", json={
            "type": "demo_suspend", "input": {"text": "need"},
        })
        tid = r.json()["data"]["task_id"]
        await self.wait_status(tid, task_db.AWAITING)

        detail = (await self.client.get(f"/api/ai/tasks/{tid}")).json()["data"]
        self.assertEqual(detail["suspend_step"], "ask")

        resumed = await self.client.post(
            f"/api/ai/tasks/{tid}/resume", json={"decision": "确认"})
        self.assertTrue(resumed.json()["ok"], resumed.text)
        done = await self.wait_row(tid)
        self.assertEqual(done.status, task_db.SUCCEEDED)
        self.assertEqual(done.result["steps"]["act"]["acted_on"], "确认")

    async def test_cancel_endpoint(self) -> None:
        r = await self.client.post("/api/ai/tasks", json={
            "type": "demo_slow", "input": {"text": "c"},
        })
        tid = r.json()["data"]["task_id"]
        # 等真正开跑（RUNNING）再取消，测的是「协作+强杀混合」那条路径，
        # 而不是 pending 直接置 canceled 的简单分支
        await self.wait_status(tid, task_db.RUNNING)
        c = await self.client.post(f"/api/ai/tasks/{tid}/cancel")
        self.assertIn(c.json()["data"]["status"],
                      (task_db.CANCELING, task_db.CANCELED))
        done = await self.wait_row(tid, timeout=20)
        self.assertEqual(done.status, task_db.CANCELED)

    async def test_unknown_flow_is_404(self) -> None:
        r = await self.client.post("/api/ai/tasks", json={"type": "no_such_flow"})
        self.assertEqual(r.status_code, 404)
        r2 = await self.client.get("/api/ai/tasks/deadbeef")
        self.assertEqual(r2.status_code, 404)

    async def test_requires_api_key(self) -> None:
        """配了 API_KEY 就必须带密钥（接口层的鉴权没被这轮改造弄丢）。"""
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="http://svc", timeout=10,
        ) as anon:
            r = await anon.get("/api/ai/runtime")
            self.assertEqual(r.status_code, 401)

    async def test_runtime_status_endpoint(self) -> None:
        data = (await self.client.get("/api/ai/runtime")).json()["data"]
        self.assertEqual(data["runtime"]["store"], "db")
        self.assertEqual(data["runtime"]["concurrency"], 2)
        self.assertIn("task_counts", data)

    # -------------------------------------------------------------- 看板兼容
    async def test_board_stream_contract_unchanged(self) -> None:
        """前端没改：/api/flow/stream 仍要给出 open/progress/result/end。"""
        frames = await self.sse_frames(
            "/api/flow/stream?type=demo_linear&flow_id=b1&text=board")
        kinds = [f["kind"] for f in frames]
        self.assertEqual(kinds[0], "open")
        self.assertIn("progress", kinds)
        self.assertEqual(kinds[-1], "end")
        self.assertEqual(kinds[-2], "result")
        progress = [f for f in frames if f["kind"] == "progress"]
        self.assertTrue(all("trace" in f and "current" in f for f in progress))
        self.assertTrue(frames[-2]["steps"])

    async def test_board_trace_reads_from_task_table(self) -> None:
        await self.sse_frames("/api/flow/stream?type=demo_linear&flow_id=b2&text=t")
        data = (await self.client.get(
            "/api/flow/trace?type=demo_linear&flow_id=b2")).json()["data"]
        self.assertEqual(data["flow_id"], "b2")
        self.assertEqual(data["status"], task_db.SUCCEEDED)
        self.assertTrue(any(s["step"] == "finalize" for s in data["trace"]))

    async def test_board_suspend_then_resume(self) -> None:
        """看板挂起 → suspended 帧 → 流结束 → 同 flow_id 续跑（走任务表，不靠内存 store）。"""
        frames = await self.sse_frames(
            "/api/flow/stream?type=demo_suspend&flow_id=b3&text=x", timeout=20)
        kinds = [f["kind"] for f in frames]
        self.assertIn("suspended", kinds)
        self.assertEqual(kinds[-1], "end")
        self.assertTrue(frames[-1]["awaiting"])
        suspended = [f for f in frames if f["kind"] == "suspended"][0]
        self.assertEqual(suspended["reason"], "需要人工确认")
        self.assertEqual(suspended["options"], ["确认", "取消"])

        resumed = await self.sse_frames(
            "/api/flow/stream?type=demo_suspend&flow_id=b3&resume=1&decision=确认",
            timeout=20)
        r_kinds = [f["kind"] for f in resumed]
        self.assertEqual(r_kinds[-1], "end")
        self.assertEqual(r_kinds[-2], "result")
        # 续跑的流不重放上一轮的 awaiting：否则前端收到 end 时还以为自己
        # 在等确认，任务明明成功了「确认放行」按钮却留在页面上
        self.assertNotIn("suspended", r_kinds, r_kinds)

    async def test_save_code_refused_while_running(self) -> None:
        """有在跑的任务时禁止热重载代码：否则断点续跑会「前半旧代码+后半新代码」。"""
        r = await self.client.post("/api/ai/tasks", json={
            "type": "demo_slow", "input": {"text": "busy"},
        })
        tid = r.json()["data"]["task_id"]
        # pending 也算「活跃」：此时重载，worker 抢活后用的就是新代码，
        # 断点/结果不可复现，所以一律拒绝
        resp = await self.client.post("/api/flow/save_code", json={
            "type": "demo_slow", "step": "slow", "lineno": 1, "end": 2,
            "code": "def slow(ctx): return 1",
        })
        body = resp.json()
        self.assertFalse(body["ok"])
        self.assertIn("在跑", body["error"])
        await self.client.post(f"/api/ai/tasks/{tid}/cancel")
        await self.wait_row(tid, timeout=20)


if __name__ == "__main__":
    unittest.main(verbosity=2)
