# -*- coding: utf-8 -*-
"""任务终态那一格说的是什么：跑没跑成 vs 业务答不答应（12-08 定案）。

判据只有一句话：``status`` 说**这次执行有没有跑成**，``code`` 说**业务上答不答应**。
这两格在回调体里是同时发出去的，所以「这句做不到」记成 ``failed`` 会让接收方按故障兜底
去重推一条我们自己在 ``FALLBACK_HINT`` 里写着「不重推」的结果；看板和验收稿的失败率也会
被这类正常答复灌满（台上两天 4224 轮里 582 记 failed，逐条看全是业务结论）。

跑法::

    python app/tests/business_status_test.py
"""
import os
import sys
import tempfile
import unittest
from unittest.async_case import IsolatedAsyncioTestCase

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from common import callback as cb            # noqa: E402
from common import error_codes as ec         # noqa: E402
from common import settings, task_db, task_repo  # noqa: E402

API_KEY = "qk-test-business-status"


class _Base(IsolatedAsyncioTestCase):
    """只要一张临时 sqlite：不起 worker，手工把行推到终态。"""

    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="bizstatus_test_")
        self._saved = {k: os.environ.get(k)
                       for k in ("FLOW_DB_URL", "API_KEY", "FLOW_RUNTIME")}
        os.environ["FLOW_DB_URL"] = (
            f"sqlite+aiosqlite:///{os.path.join(self.tmpdir, 'db.db')}".replace("\\", "/"))
        os.environ["API_KEY"] = API_KEY
        os.environ["FLOW_RUNTIME"] = "off"
        await task_db.init_db()
        await settings.load(force=True)

    async def asyncTearDown(self) -> None:
        await task_db.dispose_db()
        for key, saved in self._saved.items():
            if saved is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = saved

    async def drive(self, error: str, *, permanent: bool = True) -> str:
        row, _ = await task_repo.submit("alarm_config", input={"text": "{}"},
                                        biz_key="bk-1", callback_url=None)
        claimed = await task_repo.claim_next("node-a", 60)
        self.assertIsNotNone(claimed)
        return await task_repo.finish_failed(row.task_id, "node-a", error,
                                             permanent=permanent)


class BusinessConclusionTest(_Base):
    async def test_not_supported_lands_as_succeeded_with_its_code(self) -> None:
        """「这句做不到」= 跑成了 + 业务码：行记 succeeded，码和那句人话都还在。"""
        err = "NOT_SUPPORTED: 这句「门口有人经过」单张画面看不出来，改成「人员出现」就能设"
        self.assertEqual(await self.drive(err), task_repo.SUCCEEDED)
        row = await task_repo.get_by_biz_key("alarm_config", "bk-1")
        self.assertEqual(row.error, err, "原因原文要留着，事后才查得出这句为什么没设上")
        code, detail = ec.split_for_outward(row.error)
        self.assertEqual(code, ec.NOT_SUPPORTED)
        self.assertIn("人员出现", detail or "")

    async def test_engine_wrapped_reason_still_reads_as_business(self) -> None:
        """库里那一列实际是引擎包装过的整句，码在中间 —— 判据得跟着取到。"""
        wrapped = ("步骤[understand]重试 1 次仍失败: NOT_SUPPORTED: 这句做不到")
        self.assertEqual(await self.drive(wrapped), task_repo.SUCCEEDED)

    async def test_need_more_info_is_a_conclusion_too(self) -> None:
        self.assertEqual(await self.drive("NEED_MORE_INFO: 还没听清要盯哪一类"),
                         task_repo.SUCCEEDED)

    async def test_real_faults_stay_failed(self) -> None:
        """默认不许往「成功」漂：入参错、结果不合约定、模型答得不像话、裸字符串，都还是 failed。"""
        for err in ("FIELD_MISSING: 入参 time_ranges 超了 3 段",
                    "RESULT_INVALID: 回的不是约定的形状",
                    "AI_PARSE_FAILED: 模型三次都没答出 JSON",
                    "boom"):
            with self.subTest(error=err):
                self.assertEqual(await self.drive(err), task_repo.FAILED)

    async def test_transient_failure_still_requeues(self) -> None:
        """可重试那一类不受这次改动影响：退回 pending，不是落终态。"""
        got = await self.drive("MODEL_TIMEOUT: 网关 120 秒没回", permanent=False)
        self.assertEqual(got, task_repo.PENDING)


class OutwardPayloadTest(_Base):
    async def test_callback_body_does_not_contradict_itself(self) -> None:
        """回调体里 status 与 code 同时发：不能一边说跑成功了、一边叫对方按故障重推。"""
        await self.drive("NOT_SUPPORTED: 这句做不到")
        row = await task_repo.get_by_biz_key("alarm_config", "bk-1")
        payload = cb.build_payload(row)
        self.assertEqual(payload["status"], task_repo.SUCCEEDED, payload)
        self.assertEqual(payload["code"], ec.NOT_SUPPORTED, payload)
        self.assertIn("做不到", payload["error"] or "", payload)

    async def test_the_two_lists_do_not_disagree(self) -> None:
        """两张名单必须互斥，且每个业务码都落 succeeded —— 判据写在名单里，不在 if 里。

        这条不是自证：``BUSINESS_CODES`` 与 ``RETRY_MAY_HELP`` 是两处独立维护的名单，
        新加一个码时最容易出的错是「对外写着不重推、库里却按故障记账」或者反过来
        「值得重推的码被当成业务结论落成功」。互斥断言拦前者，逐条落库断言拦后者。
        """
        self.assertFalse(ec.BUSINESS_CODES & ec.RETRY_MAY_HELP,
                         "一个码不能既『重投可能变好』又是『业务结论』")
        for code in sorted(ec.BUSINESS_CODES):
            with self.subTest(code=code):
                self.assertEqual(await self.drive(f"{code}: 逐条验一遍"),
                                 task_repo.SUCCEEDED)
        for code in sorted(ec.RETRY_MAY_HELP - {ec.RATE_LIMITED}):
            with self.subTest(transient=code):
                self.assertEqual(await self.drive(f"{code}: 逐条验一遍"),
                                 task_repo.FAILED)


if __name__ == "__main__":
    unittest.main(verbosity=2)
