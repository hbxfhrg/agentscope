# -*- coding: utf-8 -*-
"""回调那一行自检（``common/selfcheck.py`` 的 ``callback_delivery``）。

补的是这条静默路：投递失败**就地记账**——重试次数用光就把那行写成 ``failed``，原因留在
``callback_last_error``，然后没有任何人会再翻它。单条失败是正常业务（对方 500、地址写错、
出站闸把内网地址拦下），攒成一片就是「我们一直在推、对面一条没收到」，而每条报文照样合法、
接口照样回 200。这一行按 [[窗口 + 阈值 + 最小样本量]] 三件配齐：让它喊得出来，又不天天误报。
"""
import os
import shutil
import sys
import tempfile
import unittest
from unittest.async_case import IsolatedAsyncioTestCase

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from common import selfcheck, settings, task_db, task_repo  # noqa: E402
from common.task_db import (  # noqa: E402
    CALLBACK_FAILED, CALLBACK_PENDING, CALLBACK_SENDING, CALLBACK_SKIPPED,
    CALLBACK_SUCCEEDED, FlowTaskRow, session,
)


class SummarizeCallbacksTest(unittest.TestCase):
    """纯函数那一半：分母、比例、报不报。"""

    def test_denominator_is_settled_not_all(self) -> None:
        """还在排队/在投的不算失败分母：那是一条刚登记的任务，不是故障。"""
        got = selfcheck.summarize_callbacks(
            [CALLBACK_SUCCEEDED] * 8 + [CALLBACK_FAILED] * 2 + [CALLBACK_PENDING] * 5,
            rows_read=15, window_size=500, threshold=5)
        self.assertEqual((got["settled"], got["delivered"], got["failed"]), (10, 8, 2))
        self.assertEqual(got["in_flight"], 5)
        self.assertEqual(got["failed_pct"], 20.0)
        self.assertTrue(got["warn"], "10 条里 2 条投不出去，过线就该报")

    def test_small_sample_does_not_warn(self) -> None:
        """落定不足 10 条就别拿比例当结论 —— 否则一条失败 = 100%，天天报。"""
        got = selfcheck.summarize_callbacks([CALLBACK_SUCCEEDED, CALLBACK_FAILED],
                                            rows_read=2, window_size=500, threshold=5)
        self.assertFalse(got["warn"])
        self.assertFalse(got["meaningful"])
        self.assertEqual(got["failed_pct"], 50.0)

    def test_nothing_settled_is_not_a_zero_division(self) -> None:
        got = selfcheck.summarize_callbacks([CALLBACK_PENDING] * 3,
                                            rows_read=3, window_size=500, threshold=5)
        self.assertEqual((got["settled"], got["failed_pct"], got["warn"]), (0, 0.0, False))

    def test_sending_counts_as_in_flight(self) -> None:
        """12-03 加了抢占态 ``sending``：它算在投，不算失败。"""
        got = selfcheck.summarize_callbacks([CALLBACK_SENDING] * 4,
                                            rows_read=4, window_size=500, threshold=5)
        self.assertEqual(got["in_flight"], 4)
        self.assertEqual(got["settled"], 0)


class CallbackDeliveryDbTest(IsolatedAsyncioTestCase):
    """真从库里读那一半：筛掉没带回调地址的、按窗口取最近、两格热生效。"""

    async def asyncSetUp(self) -> None:
        self.db_dir = tempfile.mkdtemp(prefix="selfcheck_cb_")
        os.environ["FLOW_DB_URL"] = (
            f"sqlite+aiosqlite:///{os.path.join(self.db_dir, 'cb.db')}".replace("\\", "/"))
        await task_db.init_db()
        await settings.load(force=True)

    async def asyncTearDown(self) -> None:
        os.environ.pop("FLOW_DB_URL", None)
        shutil.rmtree(self.db_dir, ignore_errors=True)   # sqlite 会留 -wal/-shm，别按单文件删
        await task_db.dispose_db()
        settings.invalidate()

    async def put(self, n: int, status: str, *, url: str | None = "http://cb.example/x") -> None:
        for i in range(n):
            row, _ = await task_repo.submit("alarm_recognize", callback_url=url)
            async with session() as s:
                got = await s.get(FlowTaskRow, row.task_id)
                got.callback_status = status
                await s.commit()

    async def test_counts_come_from_the_rows(self) -> None:
        await self.put(7, CALLBACK_SUCCEEDED)
        await self.put(3, CALLBACK_FAILED)
        await self.put(2, CALLBACK_PENDING)
        got = await selfcheck.callback_delivery()
        self.assertEqual((got["settled"], got["delivered"], got["failed"]), (10, 7, 3))
        self.assertEqual(got["in_flight"], 2)
        self.assertEqual(got["failed_pct"], 30.0)
        self.assertTrue(got["warn"])

    async def test_tasks_without_a_callback_url_are_excluded(self) -> None:
        """没带回调地址 = skipped，不该把分母灌水（否则「失败率」永远是小数）。"""
        await self.put(5, CALLBACK_SUCCEEDED)
        await self.put(20, CALLBACK_SKIPPED, url=None)
        got = await selfcheck.callback_delivery()
        self.assertEqual(got["settled"], 5)
        self.assertEqual(got["rows_read"], 5, "skipped 那些行压根不进窗")

    async def test_window_and_threshold_are_hot(self) -> None:
        """两格填完立即生效：窗口调小就只看最近几条，报警线抬到 100% 就不该报。"""
        await self.put(8, CALLBACK_SUCCEEDED)
        await self.put(4, CALLBACK_FAILED)
        await settings.set_many({"SELFCHECK_CALLBACK_WINDOW": "10",
                                 "SELFCHECK_CALLBACK_WARN_PCT": "100"})
        got = await selfcheck.callback_delivery()
        self.assertEqual(got["window"], 10)
        self.assertLessEqual(got["rows_read"], 10)
        self.assertFalse(got["warn"], "线抬到 100% 还报就是这一格没跟上")

    async def test_window_cannot_be_switched_off_and_empty_table_is_quiet(self) -> None:
        """窗口最小 10 条，跟区域那格同一把尺子 —— 这一行不提供「填 0 关掉」。

        理由是这一格不是配额而是眼睛：允许关成 0，就出现「自检页永远显示没数据」这种
        看着像正常的空态。空表另说：一条带回调的任务都没有时，这一行该安静地报 0。
        """
        self.assertEqual(settings.SPEC["SELFCHECK_CALLBACK_WINDOW"]["min"],
                         settings.SPEC["SELFCHECK_REGION_WINDOW"]["min"])
        with self.assertRaises(settings.SpecError):
            await settings.set_many({"SELFCHECK_CALLBACK_WINDOW": "0"})
        got = await selfcheck.callback_delivery()
        self.assertEqual((got["settled"], got["warn"]), (0, False))
        self.assertFalse(got["meaningful"])

    async def test_limit_argument_overrides_the_setting(self) -> None:
        """自检函数得能被测线/脚本按小窗口调，跟 region_attribution 同一个用法。"""
        await self.put(4, CALLBACK_SUCCEEDED)
        got = await selfcheck.callback_delivery(limit=2)
        self.assertEqual(got["rows_read"], 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
