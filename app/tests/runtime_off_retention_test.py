# -*- coding: utf-8 -*-
"""``FLOW_RUNTIME=off`` 那台机器上，保留窗的清理还得有人跑。

以前的形状是「关掉运行时 = 连 sweeper 一起不启动」：那种机器照样登记任务、照样往
``uploads/`` 传图，却没有任何一处删 —— 保留窗设置改了也不生效，因为压根没人在读它。
这一格把清理跟"谁来执行任务"拆开。

``get_runtime()`` 在 off 模式**故意**继续回 None：``api/recognize.py`` 与 ``api/tasks.py``
拿它判「这台有没有执行者」，把它变成非 None 会让接口改行为（测线第 2 条钉的就是这一句）。
"""
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock
from unittest.async_case import IsolatedAsyncioTestCase

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from common import retention, runtime, settings, task_db, task_repo, worker  # noqa: E402


class OfflineRetentionTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.db_dir = tempfile.mkdtemp(prefix="off_retention_db_")
        self._saved = {k: os.environ.get(k) for k in ("FLOW_DB_URL", "FLOW_RUNTIME")}
        os.environ["FLOW_DB_URL"] = (
            f"sqlite+aiosqlite:///{os.path.join(self.db_dir, 'off.db')}".replace("\\", "/"))
        os.environ["FLOW_RUNTIME"] = "off"
        await task_db.init_db()
        await settings.load(force=True)

    async def asyncTearDown(self) -> None:
        await runtime.stop_runtime(drain_secs=1)
        for key, saved in self._saved.items():
            if saved is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = saved
        shutil.rmtree(self.db_dir, ignore_errors=True)
        await task_db.dispose_db()
        settings.invalidate()

    async def test_off_mode_still_reports_no_runtime(self) -> None:
        """接口层那两处判「有没有执行者」靠的是这个 None，不能被清理那一拍顺带改掉。"""
        self.assertIsNone(await runtime.start_runtime())
        self.assertIsNone(runtime.get_runtime())

    async def test_off_mode_starts_retention_only(self) -> None:
        """清理这一样得活着，而且是以「不碰租约」的方式活着。"""
        await runtime.start_runtime()
        sw = runtime._offline_sweeper
        self.assertIsNotNone(sw, "off 模式下保留窗清理没人跑：库和盘只进不出")
        self.assertTrue(sw.retention_only)
        self.assertTrue(runtime.retention_running())

    async def test_off_mode_sweeper_skips_lease_sweep_but_purges(self) -> None:
        """真跑一轮：租约回收不许被叫到，保留清理必须被叫到。"""
        await runtime.start_runtime()
        os.environ["FLOW_EVENT_PURGE_EVERY"] = "1"   # 默认每 20 轮才清一次，等不起
        try:
            sw = worker.Sweeper(interval=0.01, retention_only=True)
            with mock.patch.object(task_repo, "sweep_expired_leases") as leases, \
                    mock.patch.object(retention, "apply",
                                      new=mock.AsyncMock(return_value={})) as purge:
                await sw.start()
                await _sleep_until(lambda: purge.await_count >= 1, 3.0)
                await sw.stop()
                self.assertGreaterEqual(purge.await_count, 1, "清理那一拍没跑")
                leases.assert_not_called()
        finally:
            os.environ.pop("FLOW_EVENT_PURGE_EVERY", None)

    async def test_stop_takes_the_offline_sweeper_with_it(self) -> None:
        """停机要把它一起停：留着就是「进程已停但协程还在删」这种查不出来的状态。"""
        await runtime.start_runtime()
        self.assertIsNotNone(runtime._offline_sweeper)
        await runtime.stop_runtime(drain_secs=1)
        self.assertIsNone(runtime._offline_sweeper)
        self.assertFalse(runtime.retention_running())

    async def test_start_is_idempotent_in_off_mode(self) -> None:
        """重复调用不能拉起第二把清理协程（同一份窗口删两遍，日志会看着像有人在乱删）。"""
        await runtime.start_runtime()
        first = runtime._offline_sweeper
        await runtime.start_runtime()
        self.assertIs(first, runtime._offline_sweeper)

    async def test_on_mode_sweeper_is_unchanged(self) -> None:
        """开运行时那一套逐字不变：一把 sweeper、带租约回收、retention_only 是 False。"""
        os.environ["FLOW_RUNTIME"] = "on"
        await settings.load(force=True)
        rt = await runtime.start_runtime()
        try:
            self.assertIsNotNone(rt)
            self.assertFalse(rt.sweeper.retention_only)
            self.assertTrue(runtime.retention_running())
            self.assertIsNone(runtime._offline_sweeper, "on 模式不该再起第二把清理协程")
        finally:
            await runtime.stop_runtime(drain_secs=1)


async def _sleep_until(pred, secs: float) -> None:
    import asyncio
    loop = asyncio.get_running_loop()
    deadline = loop.time() + secs
    while loop.time() < deadline:
        if pred():
            return
        await asyncio.sleep(0.02)


if __name__ == "__main__":
    unittest.main(verbosity=2)
