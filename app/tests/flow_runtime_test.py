# -*- coding: utf-8 -*-
# pylint: disable=protected-access
"""长任务运行时端到端测试（「DB 当真相」这套调度的正确性兜底）。

覆盖：提交 → worker 抢租约执行 → 进度事件可重放 → 挂起/续跑 → 失败退避 →
租约过期回收 → 取消 → 回调投递（HMAC 签名 / 失败退避 / 次数用尽不回滚任务）。

跑法（标准库 unittest，本环境没有 pytest-asyncio）::

    python app/tests/flow_runtime_test.py
    python -m unittest discover -s app/tests -t app -p "*_test.py"

用临时 SQLite，不碰开发库；回调注入假 client，不发真实网络请求。
"""
import asyncio
import hashlib
import hmac as hmac_mod
import json
import os
import sys
import tempfile
import unittest
from datetime import timedelta
from unittest.async_case import IsolatedAsyncioTestCase

from sqlalchemy import update

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

# 出站闸（common/outbound.py）默认不连「解析不了的主机名」，也不连内网与云元数据；这个文件
# 里的回调地址都是替身，列进白名单才不会被拦在真正投递之前（闸本身由 tests/outbound_test.py 钉）。
# 写成并集而不是 setdefault：全量跑时别的测线可能已经先写过这一格。
_hosts = {x.strip() for x in os.environ.get("OUTBOUND_ALLOW_HOSTS", "").split(",") if x.strip()}
os.environ["OUTBOUND_ALLOW_HOSTS"] = ",".join(sorted(_hosts | {"example.invalid", "hook.alarm"}))

from flows import FLOW_REGISTRY, Flow, FlowSuspend, StepResult, step  # noqa: E402
from common import callback as callback_mod  # noqa: E402
from common import flow_store, result_refs, runtime, task_db, task_repo  # noqa: E402
from common.task_db import FlowTaskRow, FlowTaskStepRow  # noqa: E402
from common.task_repo import LeaseLost  # noqa: E402
from common.worker import FlowWorkerPool  # noqa: E402


# ---------------------------------------------------------------------------
# 测试用流程：不依赖大模型，纯内存逻辑 + 可控挂起 / 失败 / 耗时
# ---------------------------------------------------------------------------
@step(desc="准备")
async def prepare(ctx: dict) -> StepResult:
    return StepResult.success({"n": (ctx.get("text") or "x") + "|prepare"},
                              valuetype="json")


@step(desc="加工", requires=["prepare"])
async def transform(ctx: dict) -> StepResult:
    return StepResult.success({"out": ctx["prepare"]["n"] + "|transform"},
                              valuetype="json")


@step(desc="收尾", requires=["transform"])
async def finalize(ctx: dict) -> StepResult:
    return StepResult.success({"done": ctx["transform"]["out"] + "|done"},
                              valuetype="json")


def _build_linear() -> Flow:
    return Flow("线性演示").add(prepare).add(transform).add(finalize)


@step(desc="检查是否需要澄清")
async def ask(ctx: dict) -> StepResult:
    if ctx.get("__decision__") is None:
        raise FlowSuspend("需要人工确认", options=["确认", "取消"])
    return StepResult.success({"answer": ctx["__decision__"]}, valuetype="json")


@step(desc="按决策收尾", requires=["ask"])
async def act(ctx: dict) -> StepResult:
    return StepResult.success({"acted_on": ctx["ask"]["answer"]}, valuetype="json")


def _build_suspend() -> Flow:
    return Flow("挂起演示").add(ask).add(act)


@step(desc="必然失败的步骤")
async def boom(ctx: dict) -> StepResult:
    return StepResult.fail("外部服务不可用")


def _build_failing() -> Flow:
    return Flow("失败演示").add(boom)


@step(desc="抛异常的步骤（模拟网络抖动/模型超时）")
async def crash(ctx: dict) -> StepResult:
    raise ConnectionError("连接被重置")


def _build_flaky() -> Flow:
    return Flow("异常演示").add(crash)


@step(desc="慢步骤")
async def slow(ctx: dict) -> StepResult:
    await asyncio.sleep(30)
    return StepResult.success("不该到达")


@step(desc="慢步骤的续集", requires=["slow"])
async def after_slow(ctx: dict) -> StepResult:
    return StepResult.success(ctx["slow"])


def _build_slow() -> Flow:
    return Flow("取消演示").add(slow).add(after_slow)


@step(desc="占住租约")
async def hold(ctx: dict) -> StepResult:
    return StepResult.success("held")


def _build_held() -> Flow:
    return Flow("租约演示").add(hold)


# 取消竞态夹具：第一步等测试放闸才返回，好把「用户取消」精确卡在首次落库之前。
# 每个用例自己 new 一个 Event（绑本用例的事件循环），跑完置回 None。
_GATE: asyncio.Event | None = None


@step(desc="等闸门开了才落库")
async def gated(ctx: dict) -> StepResult:
    if _GATE is not None:
        await _GATE.wait()
    return StepResult.success({"gated": True}, valuetype="json")


@step(desc="闸门后的慢步骤", requires=["gated"])
async def after_gate(ctx: dict) -> StepResult:
    await asyncio.sleep(30)
    return StepResult.success("不该到达")


def _build_gated() -> Flow:
    return Flow("取消竞态演示").add(gated).add(after_gate)


# 转写/大模型输出这类大正文：单步几十 KB，用来验证「一步一行 + 压缩 + 预览」这套
BIG_TEXT = "客厅里有人站在沙发旁边。" * 4000  # 约 15 万字节，正是线上单步正文的量级


@step(desc="转写全文")
async def transcribe(ctx: dict) -> StepResult:
    return StepResult.success({"text": BIG_TEXT}, valuetype="json")


@step(desc="摘要", requires=["transcribe"])
async def summarize(ctx: dict) -> StepResult:
    return StepResult.success({"chars": len(ctx["transcribe"]["text"])},
                              valuetype="json")


def _build_big() -> Flow:
    return Flow("大正文演示").add(transcribe).add(summarize)


DEMO_FLOWS = {
    "demo_linear": _build_linear,
    "demo_suspend": _build_suspend,
    "demo_failing": _build_failing,
    "demo_flaky": _build_flaky,
    "demo_slow": _build_slow,
    "demo_held": _build_held,
    "demo_gated": _build_gated,
    "demo_big": _build_big,
}


class FakeResponse:
    def __init__(self, status_code: int, text: str = "") -> None:
        self.status_code = status_code
        self.text = text


class FakeClient:
    """假 HTTP 客户端：记录请求，按脚本返回状态码（最后一次状态码会一直复用）。"""

    def __init__(self, codes=None) -> None:
        self.codes = list(codes or [200])
        self.calls: list[dict] = []
        self._used = 0

    async def post(self, url, content=None, headers=None, timeout=None):
        self._used += 1
        code = self.codes[min(self._used - 1, len(self.codes) - 1)]
        self.calls.append({"url": url, "body": content, "headers": dict(headers or {}),
                           "timeout": timeout})
        return FakeResponse(code, "server error" if code >= 400 else "ok")

    async def aclose(self) -> None:
        pass


async def _row(task_id: str) -> FlowTaskRow | None:
    return await task_repo.get(task_id)


async def _is_terminal(task_id: str):
    row = await _row(task_id)
    return row if row is not None and row.status in task_db.TERMINAL else None


async def _status_is(task_id: str, status: str):
    row = await _row(task_id)
    return row if row is not None and row.status == status else None


async def _pending_with_backoff(task_id: str):
    row = await _row(task_id)
    if row is None or row.status != task_db.PENDING or row.attempt < 1:
        return None
    return row if row.next_retry_at is not None else None


async def _running(task_id: str):
    row = await _row(task_id)
    return row if row is not None and row.status == task_db.RUNNING else None


class FlowRuntimeTest(IsolatedAsyncioTestCase):
    """每个用例只管一条状态迁移链，全部跑在临时 SQLite 上。"""

    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="flow_tasks_test_")
        db_path = os.path.join(self.tmpdir, "tasks.db").replace("\\", "/")
        os.environ["FLOW_DB_URL"] = f"sqlite+aiosqlite:///{db_path}"
        os.environ["FLOW_RETRY_BACKOFF"] = "2,2,2"       # 留足可观测的退避窗口
        os.environ["CALLBACK_RETRY_BACKOFF"] = "1,1"
        os.environ["CALLBACK_SIGN_SECRET"] = "test-secret"
        await task_db.init_db()
        flow_store.set_store(flow_store.DbStore(), "db")

        for key, build in DEMO_FLOWS.items():
            FLOW_REGISTRY[key] = {
                "key": key, "name": key, "description": "test fixture",
                "input": "text", "api": "", "build": build,
            }

        # lease 3s → 心跳间隔 1s，取消/租约丢失在一秒内可观测
        self.pool = self._new_pool("test-node", concurrency=2)
        await self.pool.start()
        self.dispatcher = callback_mod.CallbackDispatcher(max_attempts=2)
        self.fake = FakeClient([200])
        self.dispatcher._client = self.fake

    def _new_pool(self, node_id: str, concurrency: int = 1) -> FlowWorkerPool:
        return FlowWorkerPool(
            concurrency=concurrency, node_id=node_id, lease_secs=3,
            poll_secs=0.05, flush_secs=0.05,
        )

    async def asyncTearDown(self) -> None:
        await self.pool.stop(drain_secs=2)
        await task_db.dispose_db()
        for key in DEMO_FLOWS:
            FLOW_REGISTRY.pop(key, None)
        flow_store.set_store(None, "memory")
        os.environ.pop("FLOW_DB_URL", None)

    # ------------------------------------------------------------------ 工具
    async def wait_for(self, probe, timeout=8.0, what="condition"):
        """轮询直到 probe 返回真值，返回该行（等不到就带着原因断言失败）。"""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            got = await probe()
            if got:
                return got
            await asyncio.sleep(0.03)
        raise AssertionError(f"等待超时（{timeout}s）: {what}")

    # ------------------------------------------------------------------ 用例
    async def test_submit_runs_and_persists_result(self) -> None:
        """提交即返回：worker 异步跑完，结果与步骤缓存都落在 DB。"""
        row, created = await task_repo.submit(
            "demo_linear", input={"text": "hello"}, biz_key="biz-1",
        )
        self.assertTrue(created)
        self.assertEqual(row.status, task_db.PENDING, "提交只登记，不在请求里执行")

        done = await self.wait_for(lambda: _is_terminal(row.task_id),
                                   what="任务到终态")
        self.assertEqual(done.status, task_db.SUCCEEDED)
        self.assertEqual(
            done.result["steps"]["finalize"]["done"], "hello|prepare|transform|done"
        )
        self.assertIsNotNone(done.finished_at)
        self.assertIsNone(done.processing_node, "终态应释放租约持有者")
        self.assertIsNone(done.lease_expires_at)

        # 步骤结果一行一步 write-through 进步骤表：重启后已完成步骤能直接命中缓存
        summaries = {s["step"]: s for s in await task_repo.step_summaries(row.task_id)}
        self.assertIn("prepare", summaries)
        self.assertNotIn(row.task_id, flow_store.get_store()._buf,
                         "release 后本地缓冲应清空")

    async def test_step_rows_are_one_per_step_and_gzipped(self) -> None:
        """大正文进步骤表：一行一步、超阈值 gzip、写入时算好截断预览。"""
        row, _ = await task_repo.submit("demo_big", input={"text": "a"})
        await self.wait_for(lambda: _is_terminal(row.task_id), what="终态")

        from sqlalchemy import select as _select

        async with task_db.session() as s:
            recs = (
                await s.execute(
                    _select(FlowTaskStepRow).where(
                        FlowTaskStepRow.task_id == row.task_id
                    )
                )
            ).scalars().all()
        by_name = {r.step_name: r for r in recs}
        big = by_name["transcribe"]
        self.assertEqual(big.encoding, "gz", "超过 FLOW_STEP_GZIP_MIN 应压缩")
        self.assertGreater(big.raw_bytes, 100_000)
        self.assertLess(big.stored_bytes, big.raw_bytes // 4, "重复中文应压掉 4 倍以上")
        self.assertTrue(bool(big.truncated), "正文超预览上限必须标记截断")
        self.assertLessEqual(len(big.preview or ""), 4096,
                             "预览列本身要小到能随列表接口返回")

        # 全文按主键取，取回来和原值一致（压缩/序列化不能有损）
        full = await task_repo.step_full(row.task_id, "transcribe")
        self.assertEqual(full["data"]["text"], BIG_TEXT)
        self.assertIsNone(await task_repo.step_full(row.task_id, "不存在"))

    async def test_step_row_is_upserted_not_double_written(self) -> None:
        """同一步重复写：覆盖那一行（不产生第二行），且 created_at 不被挪走。

        改造前是「UPDATE 探一次 + 首写再 INSERT」两条语句，每步多一次往返；
        现在一条 upsert，冲突时只更新除主键与 created_at 之外的列。
        """
        row, _ = await task_repo.submit("demo_held", input={"text": "a"})
        done = await self.wait_for(lambda: _is_terminal(row.task_id), what="终态")

        from sqlalchemy import select as _select

        old = task_db.utcnow() - timedelta(days=365)
        async with task_db.session() as s:
            await s.execute(
                update(FlowTaskStepRow)
                .where(FlowTaskStepRow.task_id == done.task_id)
                .values(created_at=old)
            )
            await s.commit()

        store = flow_store.DbStore()
        await store._write_step(done.task_id, "hold",
                                {"ok": True, "data": "第一版", "valuetype": "text"})
        await store._write_step(done.task_id, "hold",
                                {"ok": True, "data": "第二版", "valuetype": "text"})

        async with task_db.session() as s:
            recs = (
                await s.execute(
                    _select(FlowTaskStepRow).where(
                        FlowTaskStepRow.task_id == done.task_id)
                )
            ).scalars().all()
        self.assertEqual(len(recs), 1, "一步一行：覆盖写不能变成第二行")
        self.assertEqual(recs[0].created_at, old, "重复写不该把首次写入时间改掉")
        self.assertEqual((await store._read_step(done.task_id, "hold"))["data"], "第二版")

    def test_upsert_stmt_per_dialect(self) -> None:
        """mysql / sqlite 各走自己的 upsert；不认识的方言退回两条语句。"""
        from sqlalchemy.dialects import mysql as mysql_dialect
        from sqlalchemy.dialects import sqlite as sqlite_dialect

        cols = {"task_id": "t", "step_name": "s", "data": b"x",
                "encoding": "json", "raw_bytes": 1, "stored_bytes": 1,
                "preview": "p", "truncated": 0, "valuetype": "text",
                "created_at": None, "updated_at": None}
        upd = {k: v for k, v in cols.items()
               if k not in ("task_id", "step_name", "created_at")}

        mine = flow_store._upsert_stmt("mysql", cols, upd)
        self.assertIn("ON DUPLICATE KEY UPDATE",
                      str(mine.compile(dialect=mysql_dialect.dialect())))
        self.assertNotIn("created_at =",
                         str(mine.compile(dialect=mysql_dialect.dialect())).split("DUPLICATE KEY UPDATE")[1])

        lite = flow_store._upsert_stmt("sqlite", cols, upd)
        sql = str(lite.compile(dialect=sqlite_dialect.dialect()))
        self.assertIn("ON CONFLICT", sql)
        self.assertIn("DO UPDATE", sql)
        self.assertIsNone(flow_store._upsert_stmt("other", cols, upd))

    async def test_trace_and_result_no_longer_carry_step_bodies(self) -> None:
        """trace 只留元信息、result 不再重复存 trace —— 主表行回到 KB 级。"""
        row, _ = await task_repo.submit("demo_big", input={"text": "a"})
        done = await self.wait_for(lambda: _is_terminal(row.task_id), what="终态")

        self.assertNotIn("trace", done.result, "result 里不该再存一份 trace")
        for item in done.trace:
            self.assertNotIn("data", item, "trace 条目不该带步骤正文")
            self.assertIn("step", item)
        self.assertLess(len(json.dumps(done.trace, ensure_ascii=False)), 4096,
                        "60KB 正文的任务，trace 快照仍应是 KB 级")
        # 步骤正文本身没丢：业务结果照样能读到全文
        self.assertEqual(done.result["steps"]["summarize"]["chars"], len(BIG_TEXT))

    async def test_large_body_becomes_ref_in_result_but_full_in_callback(self) -> None:
        """主表 result 里大正文只留引用；回调与 expand 仍给全文（对外契约不变）。"""
        row, _ = await task_repo.submit(
            "demo_big", input={"text": "a"},
            callback_url="https://example.invalid/hook",
        )
        done = await self.wait_for(lambda: _is_terminal(row.task_id), what="终态")

        steps = done.result["steps"]
        ref = steps["transcribe"]
        self.assertTrue(result_refs.is_ref(ref), "15 万字的转写正文该换成引用")
        self.assertEqual(ref[result_refs.REF_KEY], "transcribe")
        self.assertGreater(ref["data_bytes"], 100_000)
        self.assertNotIn("text", ref, "引用里不该还带着正文")
        # 小结果照旧内联，行为与改造前一致
        self.assertEqual(steps["summarize"]["chars"], len(BIG_TEXT))
        self.assertLess(len(json.dumps(done.result, ensure_ascii=False)), 8192,
                        "主表 result 列应回到 KB 级")

        # 回表展开：flow_runner 的老调用方读法不变
        got = await result_refs.expand(done.result, row.task_id)
        self.assertEqual(got["steps"]["transcribe"]["text"], BIG_TEXT)

        # 回调体对外仍是全文
        self.assertEqual(await self.dispatcher.tick(), 1)
        payload = json.loads(self.fake.calls[0]["body"].decode("utf-8"))
        self.assertEqual(payload["result"]["steps"]["transcribe"]["text"], BIG_TEXT)

    async def test_ref_marks_unavailable_after_step_rows_purged(self) -> None:
        """步骤行被保留策略清掉后，引用要显式标 unavailable，而不是静默给个空壳。"""
        row, _ = await task_repo.submit("demo_big", input={"text": "a"})
        done = await self.wait_for(lambda: _is_terminal(row.task_id), what="终态")
        self.assertTrue(result_refs.is_ref(done.result["steps"]["transcribe"]))

        self.assertEqual(await task_repo.delete_steps(row.task_id), 2)
        got = await result_refs.expand(done.result, row.task_id)
        self.assertTrue(got["steps"]["transcribe"]["unavailable"])

    async def test_result_ref_threshold_is_small_enough_to_stay_inline(self) -> None:
        """阈值判断按序列化后的字节数算，小结果一个字节都不动。"""
        small = {"n": 1, "text": "x" * 200}
        self.assertIs(result_refs.inline_or_ref("s", small), small)

        big = {"text": BIG_TEXT}
        ref = result_refs.inline_or_ref("s", big)
        self.assertTrue(result_refs.is_ref(ref))
        self.assertEqual(ref["data_bytes"],
                         len(json.dumps(big, ensure_ascii=False).encode("utf-8")))

        os.environ["FLOW_RESULT_INLINE_MAX"] = "0"  # 0 = 关掉引用化
        try:
            self.assertIs(result_refs.inline_or_ref("s", big), big)
        finally:
            os.environ.pop("FLOW_RESULT_INLINE_MAX", None)

    async def test_lease_lost_refuses_step_write(self) -> None:
        """租约易主后，僵尸 worker 不许再往步骤表写结果。"""
        row, _ = await task_repo.submit("demo_held", input={"text": "a"})
        await self.wait_for(lambda: _is_terminal(row.task_id), what="终态")

        stale = flow_store.DbStore()
        await stale.open(row.task_id, node_id="ghost-node")
        async with task_db.session() as s:
            await s.execute(
                update(FlowTaskRow)
                .where(FlowTaskRow.task_id == row.task_id)
                .values(status=task_db.RUNNING, processing_node="other-node")
            )
            await s.commit()
        with self.assertRaises(LeaseLost):
            await stale.put(row.task_id, "hijacked", {"x": 1})
        names = {s["step"] for s in await task_repo.step_summaries(row.task_id)}
        self.assertNotIn("hijacked", names, "写被拒绝时不应留下步骤行")
        await stale.release(row.task_id)

    async def test_progress_events_are_replayable_by_cursor(self) -> None:
        """事件表自增 id 即 SSE 游标：断线重连只补 id>cursor 的部分。"""
        row, _ = await task_repo.submit("demo_linear", input={"text": "a"})
        await self.wait_for(lambda: _is_terminal(row.task_id), what="终态")

        events = await task_repo.read_events(row.task_id, after=0)
        pairs = [(e.step, e.status) for e in events]
        self.assertIn(("prepare", "start"), pairs)
        self.assertIn(("finalize", "done"), pairs)
        ids = [e.id for e in events]
        self.assertEqual(ids, sorted(ids), "游标必须单调递增")
        self.assertEqual(len(set(ids)), len(ids))

        tail = await task_repo.read_events(row.task_id, after=ids[3])
        self.assertEqual([e.id for e in tail], ids[4:])

    async def test_dedupe_key_is_idempotent(self) -> None:
        """dedupe_key 唯一索引：同一事件重复提交只有一条任务。"""
        first, created = await task_repo.submit(
            "demo_linear", input={"text": "1"}, dedupe_key="event-42",
        )
        again, created_again = await task_repo.submit(
            "demo_linear", input={"text": "2"}, dedupe_key="event-42",
        )
        self.assertTrue(created)
        self.assertFalse(created_again, "dedupe_key 命中不该新建")
        self.assertEqual(first.task_id, again.task_id)
        self.assertEqual(again.input["text"], "1", "复用旧任务时保留首次入参")

    async def test_biz_key_reuses_inflight_task(self) -> None:
        """biz_key 非终态复用：同一条还在跑的业务键不再起第二个任务。"""
        running, created = await task_repo.submit(
            "demo_slow", input={"text": "r"}, biz_key="same-biz",
        )
        self.assertTrue(created)
        await self.wait_for(lambda: _running(running.task_id), what="进入 running")

        dup, dup_created = await task_repo.submit(
            "demo_slow", input={"text": "r2"}, biz_key="same-biz",
        )
        self.assertFalse(dup_created)
        self.assertEqual(dup.task_id, running.task_id)

        # 终态之后同 biz_key 允许再起一条（重跑语义）
        await task_repo.request_cancel(running.task_id)
        await self.wait_for(lambda: _is_terminal(running.task_id), what="取消收尾")
        third, third_created = await task_repo.submit(
            "demo_slow", input={"text": "r3"}, biz_key="same-biz",
        )
        self.assertTrue(third_created)
        self.assertNotEqual(third.task_id, running.task_id)
        await task_repo.request_cancel(third.task_id)

    async def test_suspend_releases_lease_and_resume_consumes_decision(self) -> None:
        """挂起转 awaiting、释放租约不占 worker；resume 带决策从断点续跑。"""
        row, _ = await task_repo.submit("demo_suspend", input={"text": "need"})
        suspended = await self.wait_for(
            lambda: _status_is(row.task_id, task_db.AWAITING), what="挂起为 awaiting",
        )
        self.assertEqual(suspended.suspend_step, "ask")
        self.assertEqual(suspended.suspend_index, 0)
        self.assertIsNone(suspended.processing_node, "挂起必须释放租约")
        self.assertIsNone(suspended.lease_expires_at)
        self.assertTrue(suspended.trace, "挂起时不能把已写的进度快照清空")

        events = await task_repo.read_events(row.task_id, after=0)
        reasons = [
            (e.data or {}).get("reason") for e in events if e.status == "awaiting"
        ]
        self.assertIn("需要人工确认", reasons)

        self.assertIsNotNone(await task_repo.requeue(row.task_id, decision="确认"))
        done = await self.wait_for(lambda: _is_terminal(row.task_id), what="续跑到终态")
        self.assertEqual(done.status, task_db.SUCCEEDED)
        self.assertEqual(done.result["steps"]["act"]["acted_on"], "确认")
        self.assertIsNone(await task_repo.take_decision(row.task_id),
                          "decision 是一次性的，重跑不能误读为已确认")

    async def test_failure_backs_off_then_terminal_failed(self) -> None:
        """步骤抛异常（抖动类）→ 退回 pending + 退避时间，次数用尽才判 failed 并 arm 回调。"""
        row, _ = await task_repo.submit(
            "demo_flaky", input={"text": "x"}, max_attempts=2,
            callback_url="https://example.invalid/hook",
        )
        backoff = await self.wait_for(
            lambda: _pending_with_backoff(row.task_id),
            what="第一次失败后退回 pending 并带退避时间",
        )
        self.assertEqual(backoff.attempt, 1)
        self.assertIsNone(backoff.processing_node)
        self.assertIn("连接被重置", backoff.error or "")

        done = await self.wait_for(lambda: _is_terminal(row.task_id),
                                   timeout=12, what="重试到终态")
        self.assertEqual(done.status, task_db.FAILED)
        self.assertEqual(done.attempt, 2)
        self.assertEqual(done.callback_status, task_db.CALLBACK_PENDING,
                         "失败终态同样要通知第三方")

    async def test_business_failure_is_not_retried(self) -> None:
        """步骤自己 return fail = 业务结论，直接判 failed，不进退避重跑。

        工牌/告警链路里「需求超出能力范围」就是这么表达的：重跑一次还是同样答复，
        退避表却让任务在 pending 上躺 30s+120s，同步接口只能回「还在跑」。
        """
        row, _ = await task_repo.submit("demo_failing", input={"text": "x"},
                                        max_attempts=3)
        done = await self.wait_for(lambda: _is_terminal(row.task_id),
                                   timeout=12, what="业务失败直达终态")
        self.assertEqual(done.status, task_db.FAILED)
        self.assertEqual(done.attempt, 1, "业务失败不该消耗重试次数")
        self.assertIn("外部服务不可用", done.error or "")

    async def test_lease_expiry_is_reclaimed_by_sweeper(self) -> None:
        """worker 崩溃（心跳停）→ sweeper 退回 pending 重跑；次数用尽则判 failed。"""
        row, _ = await task_repo.submit("demo_held", input={"text": "h"})
        await self.wait_for(lambda: _is_terminal(row.task_id), what="首次跑完")

        async def orphan(attempt: int, max_attempts: int) -> None:
            """把已完成的任务伪造成「仍在 running 但租约早过期」的孤儿。"""
            async with task_db.session() as s:
                await s.execute(
                    update(FlowTaskRow)
                    .where(FlowTaskRow.task_id == row.task_id)
                    .values(
                        status=task_db.RUNNING,
                        processing_node="dead-node",
                        lease_expires_at=task_db.utcnow() - timedelta(seconds=30),
                        attempt=attempt,
                        max_attempts=max_attempts,
                    )
                )
                await s.commit()

        await orphan(1, 3)
        stats = await task_repo.sweep_expired_leases()
        self.assertEqual(stats["requeued"], 1)
        orphan_row = await _row(row.task_id)
        self.assertEqual(orphan_row.status, task_db.PENDING)
        self.assertIsNone(orphan_row.processing_node)

        await self.wait_for(lambda: _is_terminal(row.task_id),
                            timeout=12, what="回收后重跑到终态")
        await orphan(3, 3)
        stats = await task_repo.sweep_expired_leases()
        self.assertEqual(stats["failed"], 1)
        self.assertEqual((await _row(row.task_id)).status, task_db.FAILED)

    async def test_cancel_stops_a_running_task(self) -> None:
        """取消：RUNNING 只置 canceling，worker 的心跳协程发现后强杀执行并落 canceled。"""
        row, _ = await task_repo.submit("demo_slow", input={"text": "s"})
        await self.wait_for(lambda: _running(row.task_id), what="进入 running")
        self.assertEqual(await task_repo.request_cancel(row.task_id),
                         task_db.CANCELING)

        done = await self.wait_for(lambda: _is_terminal(row.task_id),
                                   timeout=10, what="协作退出落终态")
        self.assertEqual(done.status, task_db.CANCELED)
        self.assertEqual(len(self.pool._live), 0, "取消后不应留下在跑协程")
        self.assertEqual(await task_repo.request_cancel(row.task_id),
                         task_db.CANCELED, "终态不可再取消")

    async def test_cancel_before_first_step_write_still_reaches_terminal(self) -> None:
        """取消落在首次落库之前：步骤照样写得进去，任务最终落 canceled。

        回归的是这条竞态：request_cancel 把 running 改成 canceling，而步骤落库的
        租约 CAS 只认 running → 抛 LeaseLost → worker 弃坑不写终态 → 永久卡在
        canceling，调用方轮询终态会一直等下去。
        """
        global _GATE
        _GATE = asyncio.Event()
        try:
            row, _ = await task_repo.submit("demo_gated", input={"text": "g"})
            await self.wait_for(lambda: _running(row.task_id), what="进入 running")
            self.assertEqual(await task_repo.request_cancel(row.task_id),
                             task_db.CANCELING)
            # 放闸：这一步的落库必然发生在 canceling 之后，正是线上撞到的次序
            _GATE.set()

            done = await self.wait_for(lambda: _is_terminal(row.task_id),
                                       timeout=10, what="取消后落终态")
            self.assertEqual(done.status, task_db.CANCELED)
            self.assertIsNone(done.processing_node)
            self.assertIsNotNone(done.finished_at)
            self.assertEqual(len(self.pool._live), 0, "取消后不应留下在跑协程")

            fresh = flow_store.DbStore()
            await fresh.open(row.task_id)
            stored = await fresh.get(row.task_id, "gated")
            self.assertEqual(stored["data"], {"gated": True},
                             "取消前跑完的那一步，正文不该丢")
            await fresh.release(row.task_id)
        finally:
            _GATE = None

    async def test_step_write_is_allowed_while_canceling(self) -> None:
        """步骤落库的租约 CAS 放行 canceling，与 heartbeat / save_progress 同口径。"""
        row, _ = await task_repo.submit("demo_held", input={"text": "h"})
        await self.wait_for(lambda: _is_terminal(row.task_id), what="先跑完")
        async with task_db.session() as s:
            await s.execute(
                update(FlowTaskRow)
                .where(FlowTaskRow.task_id == row.task_id)
                .values(status=task_db.CANCELING, processing_node="test-node")
            )
            await s.commit()

        store = flow_store.DbStore()
        await store.open(row.task_id, node_id="test-node")
        await store.put(row.task_id, "late", {"ok": True})   # 不该抛 LeaseLost
        await store.release(row.task_id)

        fresh = flow_store.DbStore()
        await fresh.open(row.task_id)
        self.assertEqual(await fresh.get(row.task_id, "late"), {"ok": True})
        await fresh.release(row.task_id)

    async def test_step_write_still_refused_after_lease_changed_hands(self) -> None:
        """真易主仍然拒写：放行 canceling 不等于把租约校验拆掉。"""
        row, _ = await task_repo.submit("demo_held", input={"text": "h"})
        await self.wait_for(lambda: _is_terminal(row.task_id), what="先跑完")
        async with task_db.session() as s:
            await s.execute(
                update(FlowTaskRow)
                .where(FlowTaskRow.task_id == row.task_id)
                .values(status=task_db.RUNNING, processing_node="other-node")
            )
            await s.commit()

        store = flow_store.DbStore()
        await store.open(row.task_id, node_id="test-node")
        with self.assertRaises(LeaseLost):
            await store.put(row.task_id, "late", {"ok": True})
        await store.release(row.task_id)

    async def test_sweeper_finalizes_an_abandoned_canceling_row(self) -> None:
        """worker 死了没落终态的 canceling：回收判 canceled，不退回重跑。

        退回 pending 等于把用户已经撤掉的任务又跑一遍，还会再烧一次模型调用。
        """
        row, _ = await task_repo.submit(
            "demo_held", input={"text": "h"},
            callback_url="https://example.invalid/hook",
        )
        await self.wait_for(lambda: _is_terminal(row.task_id), what="先跑完")
        async with task_db.session() as s:
            await s.execute(
                update(FlowTaskRow)
                .where(FlowTaskRow.task_id == row.task_id)
                .values(
                    status=task_db.CANCELING,
                    processing_node="dead-node",
                    lease_expires_at=task_db.utcnow() - timedelta(seconds=30),
                    finished_at=None,
                    callback_status=None,
                )
            )
            await s.commit()

        stats = await task_repo.sweep_expired_leases()
        self.assertEqual(stats["canceled"], 1)
        self.assertEqual(stats["requeued"], 0, "取消过的任务不许复活")
        done = await _row(row.task_id)
        self.assertEqual(done.status, task_db.CANCELED)
        self.assertIsNone(done.processing_node)
        self.assertIsNone(done.lease_expires_at)
        self.assertIsNotNone(done.finished_at)
        self.assertEqual(done.callback_status, task_db.CALLBACK_PENDING,
                         "兜底落的终态同样要通知第三方")

    async def test_callback_delivers_with_signature(self) -> None:
        """回调带 HMAC 签名头，接收方可用同一算法验签；成功后不重复投递。"""
        self.fake.codes = [200]
        row, _ = await task_repo.submit(
            "demo_linear", input={"text": "cb"},
            callback_url="https://example.invalid/hook",
        )
        await self.wait_for(lambda: _is_terminal(row.task_id), what="终态")
        self.assertEqual((await _row(row.task_id)).callback_status,
                         task_db.CALLBACK_PENDING)

        self.assertEqual(await self.dispatcher.tick(), 1)
        task = await _row(row.task_id)
        self.assertEqual(task.callback_status, task_db.CALLBACK_SUCCEEDED)
        self.assertEqual(task.callback_attempts, 1)

        call = self.fake.calls[0]
        body = call["body"].decode("utf-8")
        payload = json.loads(body)
        self.assertEqual(payload["task_id"], row.task_id)
        self.assertEqual(payload["status"], task_db.SUCCEEDED)
        self.assertEqual(payload["result"]["steps"]["finalize"]["done"],
                         "cb|prepare|transform|done")
        ts = call["headers"]["X-Task-Timestamp"]
        expected = hmac_mod.new(
            b"test-secret", f"{ts}.{body}".encode("utf-8"), hashlib.sha256
        ).hexdigest()
        self.assertEqual(call["headers"]["X-Task-Signature"], expected)
        self.assertEqual(call["headers"]["X-Task-Id"], row.task_id)
        # 对客稿 §7.3 列了这一行头，代码就得真发出去
        self.assertEqual(call["headers"]["User-Agent"], callback_mod.USER_AGENT)

        self.assertEqual(await self.dispatcher.tick(), 0, "已送达的不再投一次")

    async def test_a_claimed_callback_is_not_delivered_twice(self) -> None:
        """一行只能被一条径占住：第二个投递器读到的是 sending，不会再发一遍。

        多实例部署（生产申请清单里是 3 台 ECS）时，两台各跑一个投递器；上一版只按
        ``pending`` 过滤，同一行会被两边各读一次、各发一次，宏视收到两条一样的报警。
        """
        self.fake.codes = [200]
        row, _ = await task_repo.submit(
            "demo_linear", input={"text": "twice"},
            callback_url="https://example.invalid/hook",
        )
        await self.wait_for(lambda: _is_terminal(row.task_id), what="终态")

        mine = await task_repo.claim_callback_batch(5, lease_secs=60)
        self.assertEqual([t.task_id for t in mine], [row.task_id])
        self.assertEqual((await _row(row.task_id)).callback_status,
                         task_db.CALLBACK_SENDING)
        self.assertEqual(await task_repo.claim_callback_batch(5, lease_secs=60), [],
                         "同一行不许被两条投递径各占一次")

    async def test_a_dead_claim_expires_and_the_row_is_retried(self) -> None:
        """占住之后进程死了：租约到期这一行回到可抢，不会永久卡在 sending。"""
        self.fake.codes = [200]
        row, _ = await task_repo.submit(
            "demo_linear", input={"text": "dead"},
            callback_url="https://example.invalid/hook",
        )
        await self.wait_for(lambda: _is_terminal(row.task_id), what="终态")
        await task_repo.claim_callback_batch(5, lease_secs=600)

        # 租约没到 → 投递器这一轮什么都不做（也不会把已经占住的行重复发一遍）
        self.assertEqual(await self.dispatcher.tick(), 0)

        async with task_db.session() as s:
            await s.execute(
                update(FlowTaskRow)
                .where(FlowTaskRow.task_id == row.task_id)
                .values(callback_next_at=task_db.utcnow() - timedelta(seconds=1))
            )
            await s.commit()

        self.assertEqual(await self.dispatcher.tick(), 1, "过期租约要能被重抢")
        self.assertEqual((await _row(row.task_id)).callback_status,
                         task_db.CALLBACK_SUCCEEDED)

    async def test_poll_interval_follows_the_settings_center(self) -> None:
        """页面上「回调投递轮询间隔」那一格要对投递器有效。

        上一版这里读的是 ``os.getenv``：设置中心里写了值、进程也重启过，投递器还是按
        环境变量那份跑 —— 那一格等于没接上。显式传参（单测/特殊部署）仍然优先。
        """
        from common import settings

        await settings.set_many({"CALLBACK_POLL_INTERVAL": "7"})
        try:
            self.assertEqual(callback_mod.CallbackDispatcher().interval, 7.0)
            self.assertEqual(callback_mod.CallbackDispatcher(interval=1.5).interval, 1.5)
        finally:
            await settings.set_many({"CALLBACK_POLL_INTERVAL": ""})
        self.assertEqual(callback_mod.CallbackDispatcher().interval,
                         float(settings.SPEC["CALLBACK_POLL_INTERVAL"]["default"]))

    async def test_callback_reads_follow_the_task_tenant(self) -> None:
        """投递器每处理一行，先绑上「这一家」，再去读验签密钥与超时。

        「租户参数」那一页给宏视摆了「回调验签密钥」和「回调超时」两格，可投递器那条路
        上没人绑作用域：页面上写了这一家的密钥，实际签名用的还是平台那把 —— 对方照我们
        发过去的密钥验签，第一条就对不上，而且现场只会看到「验签失败」看不到取错层。
        超时那一格更隐蔽：投递器的 client 是起进程时建的，吃的是当时那份平台值。
        """
        from common import settings

        tid = "tn_cb_read"
        self.addCleanup(settings._tvals.clear)
        await settings.set_many_tenant(tid, {
            "CALLBACK_SIGN_SECRET": "tn-secret-9x", "CALLBACK_TIMEOUT": "37",
        })
        self.fake.codes = [200]
        row, _ = await task_repo.submit(
            "demo_linear", input={"text": "cb-tenant"},
            callback_url="https://example.invalid/hook", tenant_id=tid,
        )
        await self.wait_for(lambda: _is_terminal(row.task_id), what="终态")
        self.assertEqual(await self.dispatcher.tick(), 1)

        call = self.fake.calls[0]
        body = call["body"].decode("utf-8")
        ts = call["headers"]["X-Task-Timestamp"]
        expected = hmac_mod.new(
            b"tn-secret-9x", f"{ts}.{body}".encode("utf-8"), hashlib.sha256
        ).hexdigest()
        self.assertEqual(call["headers"]["X-Task-Signature"], expected,
                         "密钥取了 setUp 那把平台的：这一家自己配的那格没被读到")
        self.assertEqual(call["timeout"], 37, "「回调超时」那一格对投递器无效")

    async def test_the_self_test_vector_we_shipped_is_ours(self) -> None:
        """对客那份《回调验签密钥与方法》里的自测向量，必须是我们自己算法的产物。

        那组数（时间戳 1764489600 + 那段报文 → ``39ba422e…1a77e7``）是客户照着实现、
        照着自检的基准。它一旦和我们发的对不上，客户那边就是「按你们的文档做出来却验不过」
        —— 这种问题最难查，因为两边都以为是自己错。改密钥或改拼接方式，这条会当场红。
        """
        doc_key = "cb-3o1tp626rbhan6q35q9bzkop6nt9"
        doc_body = ('{"task_id":"selftest-0001","status":"succeeded","result":{"scene":'
                    '"商铺/门店","detected_events":["人员出现"],"suggest_alarm":true},'
                    '"error":null,"code":"SUCCESS"}')
        self.assertEqual(callback_mod.sign(doc_key, "1764489600", doc_body),
                         "39ba422e711310ca5c87be5b52d32c3995e7fe05452a6945e3b0667faa1a77e7")

    async def test_a_receiver_style_verifier_accepts_what_we_send(self) -> None:
        """用「接收方视角」的实现验我们自己发出去的一次投递：签得过、改一个字节就验不过。

        我方只有签名那一半，验收是对方做的 —— 所以这里照文档写一份独立实现（hex 解码 +
        定长比较 + 用收到的原始字节），拿真投递的报文过一遍。只断言「我们自己的 sign 等于
        我们自己算的」是套套逻辑，抓不出拼接顺序或编码错掉这类问题。
        """
        self.fake.codes = [200]
        row, _ = await task_repo.submit(
            "demo_linear", input={"text": "cbv"},
            callback_url="https://example.invalid/hook",
        )
        await self.wait_for(lambda: _is_terminal(row.task_id), what="终态")
        self.assertEqual(await self.dispatcher.tick(), 1)

        call = self.fake.calls[0]
        raw = call["body"]                      # 原始字节，不是 loads 再 dumps 的那份
        ts = call["headers"]["X-Task-Timestamp"]
        sig = call["headers"]["X-Task-Signature"]

        def receiver_verify(timestamp: str, signature: str, body: bytes) -> bool:
            mac = hmac_mod.new(b"test-secret",
                               timestamp.encode("utf-8") + b"." + body, hashlib.sha256)
            return hmac_mod.compare_digest(bytes.fromhex(signature), mac.digest())

        self.assertTrue(receiver_verify(ts, sig, raw), "接收方按文档验不过我们自己发的签名")
        self.assertFalse(receiver_verify(ts, sig, raw + b" "),
                         "多一个空格也判过 —— 那是拿重新序列化后的串在算")
        self.assertFalse(receiver_verify(str(int(ts) + 1), sig, raw))

    async def test_callback_failure_does_not_rollback_task(self) -> None:
        """回调次数用尽只把回调置 failed，任务状态与业务结果保持不动。"""
        self.fake.codes = [500]
        row, _ = await task_repo.submit(
            "demo_linear", input={"text": "cbf"},
            callback_url="https://example.invalid/hook",
        )
        await self.wait_for(lambda: _is_terminal(row.task_id), what="终态")

        await self.dispatcher.tick()
        mid = await _row(row.task_id)
        self.assertEqual(mid.status, task_db.SUCCEEDED)
        self.assertEqual(mid.callback_status, task_db.CALLBACK_PENDING, "首次失败要重投")
        self.assertIsNotNone(mid.callback_next_at)
        self.assertIn("HTTP 500", mid.callback_last_error or "")

        # 把退避时间拨到当下，省掉真实等待
        async with task_db.session() as s:
            await s.execute(
                update(FlowTaskRow)
                .where(FlowTaskRow.task_id == row.task_id)
                .values(callback_next_at=task_db.utcnow())
            )
            await s.commit()
        await self.dispatcher.tick()

        after = await _row(row.task_id)
        self.assertEqual(after.callback_status, task_db.CALLBACK_FAILED)
        self.assertEqual(after.callback_attempts, 2)
        self.assertEqual(after.status, task_db.SUCCEEDED, "投递失败不影响任务状态")
        self.assertEqual(after.result["steps"]["finalize"]["done"],
                         "cbf|prepare|transform|done")

    async def test_awaiting_survives_process_restart(self) -> None:
        """换进程（新 worker、空缓冲）后，挂起断点仍在 DB 里、可继续跑完。"""
        row, _ = await task_repo.submit("demo_suspend", input={"text": "x"})
        await self.wait_for(lambda: _status_is(row.task_id, task_db.AWAITING),
                            what="挂起")
        await self.pool.stop(drain_secs=2)
        flow_store.set_store(flow_store.DbStore(), "db")
        self.pool = self._new_pool("second-node")
        await self.pool.start()

        await task_repo.requeue(row.task_id, decision="稍后")
        done = await self.wait_for(lambda: _is_terminal(row.task_id),
                                   timeout=12, what="新 worker 续跑完")
        self.assertEqual(done.status, task_db.SUCCEEDED)
        self.assertEqual(done.result["steps"]["act"]["acted_on"], "稍后")

    async def test_many_tasks_under_contention(self) -> None:
        """并发抢活：N 条任务在 2 个 worker 下全部恰好执行一次、事件不丢。

        这是租约 CAS 的核心场景 —— 两个 worker 同时盯上同一条 pending，
        只能有一个抢到（SELECT 候选 + 带条件 UPDATE 校验 rowcount）。
        """
        n = 8
        ids = []
        for i in range(n):
            row, _ = await task_repo.submit("demo_linear", input={"text": f"t{i}"})
            ids.append(row.task_id)

        for tid in ids:
            done = await self.wait_for(lambda: _is_terminal(tid), timeout=20,
                                       what=f"任务 {tid} 跑完")
            self.assertEqual(done.status, task_db.SUCCEEDED)
            self.assertEqual(done.attempt, 1, "抢活 CAS 出问题会让任务重跑")
            self.assertEqual(
                done.result["steps"]["finalize"]["done"],
                f"{done.input['text']}|prepare|transform|done",
            )

        for tid in ids:
            events = await task_repo.read_events(tid, after=0)
            self.assertEqual(len(events), 6, f"任务 {tid} 的事件不该在并发下丢失")

    async def test_counts_and_sweeper_are_callable_when_idle(self) -> None:
        """运维出口：状态分布统计 + sweeper 空库不报错。"""
        self.assertEqual(await task_repo.sweep_expired_leases(),
                         {"requeued": 0, "failed": 0, "canceled": 0})
        self.assertEqual(await task_repo.count_by_status(), {})

        row, _ = await task_repo.submit("demo_linear", input={"text": "s"})
        await self.wait_for(lambda: _is_terminal(row.task_id), what="终态")
        self.assertEqual(await task_repo.count_by_status(), {task_db.SUCCEEDED: 1})

        n = await task_repo.purge_events(before_seconds=7 * 86400)
        self.assertEqual(n, 0, "刚写的事件不该被清掉")


class RuntimeLifecycleTest(IsolatedAsyncioTestCase):
    """start_runtime 幂等、可停机；FLOW_RUNTIME=off 时不拉任何后台协程。"""

    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="flow_runtime_life_")
        db_path = os.path.join(self.tmpdir, "r.db").replace("\\", "/")
        os.environ["FLOW_DB_URL"] = f"sqlite+aiosqlite:///{db_path}"

    async def asyncTearDown(self) -> None:
        await runtime.stop_runtime(drain_secs=1)
        await task_db.dispose_db()
        flow_store.set_store(None, "memory")
        os.environ.pop("FLOW_DB_URL", None)
        os.environ.pop("FLOW_RUNTIME", None)

    async def test_start_is_idempotent_and_reports_status(self) -> None:
        first = await runtime.start_runtime()
        second = await runtime.start_runtime()
        self.assertIs(first, second, "重复调用不应拉起第二套协程")
        st = first.status()
        self.assertEqual(st["store"], "db")
        self.assertGreaterEqual(st["concurrency"], 1)
        self.assertTrue(st["node_id"])
        await runtime.stop_runtime(drain_secs=1)
        self.assertIsNone(runtime.get_runtime())

    async def test_off_switch_skips_background_coroutines(self) -> None:
        os.environ["FLOW_RUNTIME"] = "off"
        self.assertIsNone(await runtime.start_runtime())
        self.assertIsNone(runtime.get_runtime())


if __name__ == "__main__":
    unittest.main(verbosity=2)
