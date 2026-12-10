# -*- coding: utf-8 -*-
"""引擎的缓存口径：失败的步骤行不算命中，重跑只重跑失败那一个。

跑法::

    python app/tests/engine_cache_test.py

钉住的东西按「错了会怎样」排：

1. 失败信封被当缓存 —— ``store.has`` 只问名字在不在，而并行/后台的失败子步整份信封
   也落行。拿「行存在」当命中，重跑时那一步被跳过去，下游读到的是上一遍失败信封里的
   ``data``（一份没有结论的半成品），任务却报成功：钱没再花，结论也没再出。
2. 整组重烧 —— 组里一个子步失败，把已经出过结果的兄弟再喂一遍模型。结论不会变，
   账却多了一笔；扇出十几个标签的流程里这一笔是十几倍。
3. 成功缓存不许被这次改动碰坏 —— 全成功的组仍整组走缓存，一步都不重跑。
"""
import os
import sys
import unittest

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from common.result import Result as StepResult  # noqa: E402
from flows.engine import (Flow, FlowFailure, FlowSuspend, MockStore,  # noqa: E402
                          _cached_row, _unwrap, step)

_OK = {"ok": True, "valuetype": "json", "error": None, "data": {"n": 1}}
_BAD = {"ok": False, "valuetype": "json", "error": "三遍没答上",
        "data": {"usage": {"calls": 3}}}


class CachedRowTest(unittest.IsolatedAsyncioTestCase):
    """``_cached_row`` 是五个读取点共用的那一把尺子。"""

    async def test_a_failed_envelope_is_not_a_hit(self) -> None:
        store = MockStore()
        await store.put("t", "a", dict(_BAD))
        self.assertTrue(await store.has("t", "a"), "行确实在")
        self.assertIsNone(await _cached_row(store, "t", "a"))

    async def test_a_successful_envelope_is_a_hit(self) -> None:
        store = MockStore()
        await store.put("t", "a", dict(_OK))
        self.assertEqual(await _cached_row(store, "t", "a"), _OK)

    async def test_no_row_is_not_a_hit(self) -> None:
        self.assertIsNone(await _cached_row(MockStore(), "t", "a"))

    async def test_a_bare_value_is_still_a_hit(self) -> None:
        """老行里躺的可能是裸值（不是信封）：那没有 ok 可判，照旧算命中。"""
        store = MockStore()
        await store.put("t", "a", 7)
        self.assertEqual(await _cached_row(store, "t", "a"), 7)
        self.assertEqual(_unwrap(7), 7)

    async def test_unwrap_still_refuses_the_failed_envelope(self) -> None:
        self.assertIsNone(_unwrap(dict(_BAD)))
        self.assertEqual(_unwrap(dict(_OK)), {"n": 1})


def _group(calls: dict, fail: dict) -> Flow:
    """两个子步的并行组：甲第一遍注定失败，乙一次就成。"""

    @step(desc="甲")
    async def a(ctx: dict) -> StepResult:
        calls["a"] += 1
        if fail["a"]:
            return StepResult.fail("三遍没答上", valuetype="json",
                                   data={"usage": {"calls": 3}})
        return StepResult.success({"n": calls["a"]}, valuetype="json")

    @step(desc="乙")
    async def b(ctx: dict) -> StepResult:
        calls["b"] += 1
        return StepResult.success({"n": calls["b"]}, valuetype="json")

    return Flow("缓存口径").add_parallel([a, b], name="组")


class ParallelRerunTest(unittest.IsolatedAsyncioTestCase):
    async def test_only_the_failed_substep_runs_again(self) -> None:
        calls, fail = {"a": 0, "b": 0}, {"a": True}
        flow, store = _group(calls, fail), MockStore()
        with self.assertRaises(FlowFailure) as cm:
            await flow.run({}, store, "t1")
        self.assertFalse(cm.exception.retryable, "子步自己 return fail 是业务结论")
        self.assertEqual(calls, {"a": 1, "b": 1})

        fail["a"] = False
        r = await flow.run({}, store, "t1")
        self.assertEqual(calls, {"a": 2, "b": 1}, "乙已经出过结果，不该再喂一遍模型")
        self.assertEqual((r["a"], r["b"]), ({"n": 2}, {"n": 1}))
        self.assertEqual([t["status"] for t in r["_trace"] if t["step"] == "b"],
                         ["cached"])
        self.assertEqual([t["status"] for t in r["_trace"] if t["step"] == "a"],
                         ["ok"])

    async def test_the_failed_row_is_really_overwritten(self) -> None:
        """重跑落的是新信封：读侧再取这一步拿到的是结果，不是上一遍的账。"""
        calls, fail = {"a": 0, "b": 0}, {"a": True}
        flow, store = _group(calls, fail), MockStore()
        with self.assertRaises(FlowFailure):
            await flow.run({}, store, "t1")
        self.assertFalse((await store.get("t1", "a"))["ok"])
        fail["a"] = False
        await flow.run({}, store, "t1")
        row = await store.get("t1", "a")
        self.assertTrue(row["ok"])
        self.assertEqual(row["data"], {"n": 2})

    async def test_a_fully_successful_group_is_still_all_cached(self) -> None:
        calls, fail = {"a": 0, "b": 0}, {"a": False}
        flow, store = _group(calls, fail), MockStore()
        await flow.run({}, store, "t1")
        r = await flow.run({}, store, "t1")
        self.assertEqual(calls, {"a": 1, "b": 1}, "全成功的组一步都不该重跑")
        self.assertEqual([t["status"] for t in r["_trace"]],
                         ["cached", "cached", "cached"])

    async def test_an_empty_group_is_still_a_hit(self) -> None:
        """没有子步的组：命中判据不能写成「缓存字典非空」，否则它永远重跑。"""
        flow, store = Flow("空组").add_parallel([], name="组"), MockStore()
        r = await flow.run({}, store, "t1")
        self.assertEqual([t["status"] for t in r["_trace"]], ["cached"])
        r2 = await flow.run({}, store, "t1")
        self.assertEqual([t["status"] for t in r2["_trace"]], ["cached"])

    async def test_a_substep_that_raises_is_also_retried_for_real(self) -> None:
        """抛异常那一类同样落失败行（mark_failed 只写 __error，信封由 gather 分支落）。"""
        calls = {"n": 0}

        @step(desc="甲")
        async def a(ctx: dict) -> StepResult:
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("网关抖了一下")
            return StepResult.success({"n": calls["n"]}, valuetype="json")

        flow, store = Flow("异常重跑").add_parallel([a], name="组"), MockStore()
        with self.assertRaises(FlowFailure) as cm:
            await flow.run({}, store, "t1")
        self.assertTrue(cm.exception.retryable, "抛出来的异常交给任务层按退避表重投")
        r = await flow.run({}, store, "t1")
        self.assertEqual(calls["n"], 2)
        self.assertEqual(r["a"], {"n": 2})


class ResumeTest(unittest.IsolatedAsyncioTestCase):
    """断点续跑（``start`` 之前只恢复、不执行）读的是同一把尺子。"""

    async def test_a_failed_row_is_not_restored_as_none(self) -> None:
        calls, fail = {"a": 0, "b": 0}, {"a": True}
        store = MockStore()
        with self.assertRaises(FlowFailure):
            await _group(calls, fail).run({}, store, "t1")

        @step(desc="甲")
        async def a(ctx: dict) -> StepResult:
            return StepResult.success({"n": 1}, valuetype="json")

        @step(desc="丙", requires=["a"])
        async def c(ctx: dict) -> StepResult:
            return StepResult.success({"got": ctx.get("a", "缺")}, valuetype="json")

        # start=1 跳过并行组、只跑丙：失败那格不许被当成「缓存命中」塞进 ctx
        r = await Flow("续跑").add_parallel([a], name="组").add(c).run(
            {}, store, "t1", start=1)
        self.assertEqual(r["c"], {"got": "缺"})
        self.assertEqual(r["_trace"][0]["group"], [], "失败子步不报 cached")

    async def test_a_successful_row_is_restored(self) -> None:
        calls, fail = {"a": 0, "b": 0}, {"a": False}
        flow, store = _group(calls, fail), MockStore()
        await flow.run({}, store, "t1")
        r = await flow.run({}, store, "t1", start=1)
        self.assertEqual(calls, {"a": 1, "b": 1}, "续跑不重跑前序")
        self.assertEqual([t["step"] for t in r["_trace"][0]["group"]], ["a", "b"])

    async def test_a_failed_background_row_is_not_restored(self) -> None:
        @step(desc="后台甲")
        async def bg(ctx: dict) -> StepResult:
            return StepResult.fail("没答上", valuetype="json", data={"usage": {}})

        store = MockStore()
        await Flow("后台").add_background(bg, name="bg").run({}, store, "t1")
        self.assertFalse((await store.get("t1", "bg"))["ok"])
        r = await Flow("后台").add_background(bg, name="bg").run({}, store, "t1", start=1)
        self.assertNotIn("bg", r, "失败的后台行不该被当结果恢复")
        self.assertEqual(r["_trace"], [])


class SerialRerunTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_failed_serial_step_runs_again(self) -> None:
        """串行失败只落 ``__error`` 行、不落信封，本来就该重跑；钉住不回归。"""
        calls = {"n": 0}

        @step(desc="甲")
        async def a(ctx: dict) -> StepResult:
            calls["n"] += 1
            if calls["n"] == 1:
                return StepResult.fail("第一遍没答上")
            return StepResult.success({"n": calls["n"]}, valuetype="json")

        flow, store = Flow("串行").add(a), MockStore()
        with self.assertRaises(FlowFailure):
            await flow.run({}, store, "t1")
        r = await flow.run({}, store, "t1")
        self.assertEqual(calls["n"], 2)
        self.assertEqual(r["a"], {"n": 2})

    async def test_a_suspend_does_not_leave_a_cached_row(self) -> None:
        """挂起不是失败也不是成功：续跑时这一步要真跑，不能从缓存里捡一份。"""
        calls = {"n": 0}

        @step(desc="甲等确认")
        async def a(ctx: dict) -> StepResult:
            calls["n"] += 1
            if ctx.get("__decision__") is None:
                raise FlowSuspend("要不要继续？")
            return StepResult.success({"n": calls["n"]}, valuetype="json")

        flow, store = Flow("挂起").add(a), MockStore()
        r = await flow.run({}, store, "t1")
        self.assertTrue(r["_suspended"])
        self.assertEqual(await store.get("t1", "__suspend_index__"), 0)
        r2 = await flow.run({"__decision__": "继续"}, store, "t1", start=0)
        self.assertEqual(calls["n"], 2)
        self.assertEqual(r2["a"], {"n": 2})


class SuspendCarriesBreakpointTest(unittest.IsolatedAsyncioTestCase):
    """挂起那两格（问的是哪一格 + 那一刻的草稿）要随断点落库，另一条执行也读得回来。

    12-11 端到端照出来的：resume 是 worker 从任务行 input 重建 ctx 的**另一次执行**，
    上一版只把这两格写进挂起那次的内存 —— 于是答题那轮 kind 算成空（客户点的那条被当
    新需求放过），草稿退回挂起之前（逐条确认在第 1、2 问之间来回跳）。
    """

    async def test_a_rebuilt_ctx_reads_both_back(self) -> None:
        seen: dict = {}

        @step(desc="问一格")
        async def a(ctx: dict) -> StepResult:
            if ctx.get("__decision__") is None:
                raise FlowSuspend("这一格按哪个？", asked="ask_days",
                                  state={"slot_ok": ["events"]})
            seen["asked"] = ctx.get("_suspend_asked")
            seen["state"] = ctx.get("_suspend_state")
            return StepResult.success({"n": 1}, valuetype="json")

        flow, store = Flow("带断点").add(a), MockStore()
        self.assertTrue((await flow.run({}, store, "t9"))["_suspended"])
        await flow.run({"__decision__": "周末"}, store, "t9", start=0)
        self.assertEqual("ask_days", seen["asked"])
        self.assertEqual({"slot_ok": ["events"]}, seen["state"])

    async def test_a_later_suspend_does_not_reuse_the_older_draft(self) -> None:
        """第二个挂起点不带草稿时不许捡回上一问那份：客户会被塞回已经答过的格子。"""
        seen: dict = {}

        @step(desc="先问")
        async def a(ctx: dict) -> StepResult:
            if ctx.get("__decision__") is None:
                raise FlowSuspend("第一问", asked="k1", state={"n": 1})
            ctx.pop("__decision__", None)   # 和真实步骤一样：这点答案归我用完了
            return StepResult.success({"n": 1}, valuetype="json")

        @step(desc="再问")
        async def b(ctx: dict) -> StepResult:
            if ctx.get("__decision__") is None:
                raise FlowSuspend("第二问")
            seen["state"] = ctx.get("_suspend_state")
            return StepResult.success({"n": 2}, valuetype="json")

        flow, store = Flow("两问").add(a).add(b), MockStore()
        self.assertTrue((await flow.run({}, store, "t8"))["_suspended"])
        # 答第一问（断点在 a）→ 跑到 b 挂起，b 不带草稿
        self.assertTrue((await flow.run({"__decision__": "答一"}, store, "t8",
                                        start=0))["_suspended"])
        self.assertEqual("", (await store.get("t8", "__suspend_asked__")))
        # 答第二问（断点在 b）：a 那份草稿不能再回来
        await flow.run({"__decision__": "答二"}, store, "t8", start=1)
        self.assertIsNone(seen.get("state"), "第二问答完捡回了第一问那份草稿")


if __name__ == "__main__":
    unittest.main(verbosity=2)