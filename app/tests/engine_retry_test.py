# -*- coding: utf-8 -*-
"""并行组的 ``retryable``：组里躺着一句确定性结论时，别再让队列重投。

跑法::

    python app/tests/engine_retry_test.py

钉住的东西：

1. 混合失败组白烧钱 —— 一个子步连不上（抛异常）+ 一个子步答不上（return fail），
   旧判据只看「组里有没有异常」，有就交给退避表重投三轮。连不上那个确实该再试，
   但答不上那句是业务结论，同一份输入再撞一遍还是同一句话，而每一遍撞都是真收费的
   —— 实测口径下那一步从 1 次变 3 次，多出来的 2 次全是重投带来的。
2. 判据只有一处 —— 「这句重投有没有可能变好」写在 :mod:`common.error_codes`，
   引擎不许再第二处写 ``if code == ...``。
3. 不该被这次改动碰坏的：纯异常的组照旧可重投；纯业务失败的组照旧直接落终态；
   带抖动码（``AI_PARSE_FAILED`` 那类）的业务失败混在异常里时仍然重投。
4. 12-03 补的额度判据：``PROVIDER_ERROR`` 里「账号欠费/额度用尽」那一路既不进步骤重试、
   也不交队列重投，而 503/429 这类瞬时故障照旧 —— 同一个码，两种原文，两种处理。
"""
import os
import sys
import unittest

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from common import error_codes as ec  # noqa: E402
from common.result import Result as StepResult  # noqa: E402
from flows.engine import Flow, FlowFailure, MockStore, step  # noqa: E402


def _fail(text: str) -> StepResult:
    """业务性失败：子步自己 return 的，钱已经花在三遍回灌里了。"""
    return StepResult.fail(text, valuetype="json", data={"usage": {"calls": 3}})


class GroupRetryableTest(unittest.IsolatedAsyncioTestCase):
    """``FlowFailure.retryable`` 决定任务表走「重投三轮」还是「当场落终态」。"""

    async def _run(self, flow: Flow) -> FlowFailure:
        with self.assertRaises(FlowFailure) as cm:
            await flow.run({}, MockStore(), "t1")
        return cm.exception

    async def test_a_group_of_only_exceptions_is_still_retryable(self) -> None:
        @step(desc="甲")
        async def a(ctx: dict):
            raise ConnectionResetError("网关连接被重置")

        @step(desc="乙")
        async def b(ctx: dict):
            raise TimeoutError("等满超时也没回")

        e = await self._run(Flow("纯异常").add_parallel([a, b], name="组"))
        self.assertTrue(e.retryable, "全是异常：换个时间再试有意义，不许改成 permanent")

    async def test_a_group_of_only_business_fails_is_permanent(self) -> None:
        """子步自己 return fail：这一条今天就是 permanent，本次改动不碰。"""
        @step(desc="甲")
        async def a(ctx: dict) -> StepResult:
            return _fail("当前暂不支持该需求")

        @step(desc="乙")
        async def b(ctx: dict) -> StepResult:
            return _fail(f"{ec.AI_PARSE_FAILED}: 连续 3 次没有得到合规的感知结果")

        e = await self._run(Flow("纯业务").add_parallel([a, b], name="组"))
        self.assertFalse(e.retryable)

    async def test_a_deterministic_conclusion_vetoes_the_retry(self) -> None:
        """混合组 + 没码的业务结论（超边界那类）：整组重投也不会变绿，落终态。"""
        @step(desc="甲")
        async def a(ctx: dict):
            raise ConnectionResetError("网关连接被重置")

        @step(desc="乙")
        async def b(ctx: dict) -> StepResult:
            return _fail("当前暂不支持该需求")

        e = await self._run(Flow("混合-确定性").add_parallel([a, b], name="组"))
        self.assertFalse(e.retryable, "乙那句重投一百遍也是这句：白烧三遍")
        self.assertIn("b: 当前暂不支持该需求", str(e),
                      "失败原因不许因为改了判据而丢掉（对外要的就是这句）")

    async def test_a_jitter_code_in_the_group_keeps_it_retryable(self) -> None:
        """``AI_PARSE_FAILED`` 是「这次模型答得不对」，跟连不上同一类，仍交给退避表。"""
        @step(desc="甲")
        async def a(ctx: dict):
            raise ConnectionResetError("网关连接被重置")

        @step(desc="乙")
        async def b(ctx: dict) -> StepResult:
            return _fail(f"{ec.AI_PARSE_FAILED}: 模型返回的不是 JSON")

        e = await self._run(Flow("混合-抖动码").add_parallel([a, b], name="组"))
        self.assertTrue(e.retryable)

    async def test_a_hard_code_in_the_group_vetoes_the_retry(self) -> None:
        """带码但码说「不重推」（``RESULT_INVALID`` / ``FIELD_MISSING``）同样否决。"""
        @step(desc="甲")
        async def a(ctx: dict):
            raise ec.classify_exc(TimeoutError("抖了一下"))  # MODEL_TIMEOUT：可重投

        @step(desc="乙")
        async def b(ctx: dict) -> StepResult:
            return _fail(f"{ec.RESULT_INVALID}: 值不在约定范围内")

        e = await self._run(Flow("混合-硬码").add_parallel([a, b], name="组"))
        self.assertFalse(e.retryable)

    async def test_a_successful_sibling_does_not_change_the_verdict(self) -> None:
        """组里有成功的兄弟步时，判据只看失败那几条，不能被成功步稀释。"""
        @step(desc="甲")
        async def a(ctx: dict) -> StepResult:
            return StepResult.success({"n": 1}, valuetype="json")

        @step(desc="乙")
        async def b(ctx: dict):
            raise ConnectionResetError("网关连接被重置")

        @step(desc="丙")
        async def c(ctx: dict) -> StepResult:
            return _fail("需求超出能力边界")

        e = await self._run(Flow("有成功步").add_parallel([a, b, c], name="组"))
        self.assertFalse(e.retryable)


class QuotaVetoTest(unittest.IsolatedAsyncioTestCase):
    """账号没额度：一次都不许多打 —— 钱是真烧，结果还是同一句。

    12-03 那条盘点对上的账：欠费期间一条报警要连打三遍才落终态（llm 层 3 遍 +
    引擎步骤重试 + 队列重投），客户等到的是同一句失败。这一类没有抖动成分。
    """

    async def test_a_serial_step_stops_retrying_on_arrears(self) -> None:
        calls: list[int] = []

        @step(desc="甲")
        async def a(ctx: dict):
            calls.append(1)
            raise ec.AlarmError(
                ec.PROVIDER_ERROR,
                '模型网关返回 HTTP 400: {"code":"Arrearage","message":"Account is in arrears"}',
            )

        with self.assertRaises(FlowFailure) as cm:
            await Flow("欠费").add(a, max_attempts=3).run({}, MockStore(), "t1")
        self.assertEqual(len(calls), 1, "额度类失败不许进步骤重试")
        self.assertFalse(cm.exception.retryable, "也别交给队列再重投三轮")

    async def test_a_jittery_provider_error_still_retries(self) -> None:
        """同一个码、另一种原文：503 是瞬时故障，照旧打满三次。"""
        calls: list[int] = []

        @step(desc="甲")
        async def a(ctx: dict):
            calls.append(1)
            raise ec.AlarmError(ec.PROVIDER_ERROR, "模型网关返回 HTTP 503: Service Unavailable")

        with self.assertRaises(FlowFailure) as cm:
            await Flow("抖动").add(a, max_attempts=3).run({}, MockStore(), "t1")
        self.assertEqual(len(calls), 3)
        self.assertTrue(cm.exception.retryable)

    async def test_a_group_with_an_arrears_sibling_is_permanent(self) -> None:
        """并行组里躺着一条欠费：整组重投也不会变绿。"""
        @step(desc="甲")
        async def a(ctx: dict):
            raise ConnectionResetError("网关连接被重置")

        @step(desc="乙")
        async def b(ctx: dict):
            raise ec.AlarmError(
                ec.PROVIDER_ERROR,
                '模型网关返回 HTTP 429: {"code":"Throttling.AllocationQuota",'
                '"message":"Free allocated quota exceeded"}',
            )

        with self.assertRaises(FlowFailure) as cm:
            await Flow("组-欠费").add_parallel([a, b], name="组").run({}, MockStore(), "t1")
        self.assertFalse(cm.exception.retryable)


class IsTransientTest(unittest.TestCase):
    """判据本身：码表里那一格是唯一的读处。"""

    def test_codes_that_may_flip_are_transient(self) -> None:
        for code in (ec.MODEL_CALL_FAILED, ec.MODEL_TIMEOUT, ec.IMAGE_UNAVAILABLE,
                     ec.AI_PARSE_FAILED, ec.PROVIDER_ERROR):
            self.assertTrue(ec.is_transient(f"{code}: 原因"), code)

    def test_codes_and_conclusions_that_wont_are_not(self) -> None:
        for text in (f"{ec.FIELD_MISSING}: 缺少必要字段 text",
                     f"{ec.RESULT_INVALID}: 不是 JSON 对象",
                     "当前暂不支持该需求",          # 业务结论本来就没码
                     "ConnectTimeoutError: 裸异常",  # 裸异常串没码 → 交给上面那一路判
                     None, ""):
            self.assertFalse(ec.is_transient(text), repr(text))

    def test_the_engine_prefix_does_not_hide_the_code(self) -> None:
        """任务表里存的是引擎那句原样，判据得认带前缀的形态。"""
        text = "步骤[乙]重试 1 次仍失败: RESULT_INVALID: 值不在约定范围内"
        self.assertFalse(ec.is_transient(text))
        self.assertTrue(ec.is_transient(
            "步骤[乙]重试 1 次仍失败: MODEL_TIMEOUT: 等满超时也没回"))

    def test_the_same_code_splits_by_what_the_gateway_said(self) -> None:
        """``PROVIDER_ERROR`` 一个码盖了两种相反的答案，只有原文分得开。"""
        busy = f"{ec.PROVIDER_ERROR}: 模型网关返回 HTTP 500: Internal Error"
        self.assertTrue(ec.is_transient(busy), "网关自己坏了：稍后再试有意义")
        for raw in ('{"code":"Arrearage","message":"Account is in arrears"}',
                    '{"error":{"code":"insufficient_quota"}}',
                    "Allocated quota exceeded, please increase your quota limit",
                    "阿里云返回：账户欠费，请先充值",
                    "额度不足，请提额后重试"):
            self.assertFalse(ec.is_transient(f"{ec.PROVIDER_ERROR}: {raw}"), raw)

    def test_429_alone_does_not_mean_out_of_quota(self) -> None:
        """429 这个数不能当判据：那一类多半是「刚才那一瞬间被限流」，重投就好。"""
        self.assertTrue(ec.is_transient(
            f"{ec.PROVIDER_ERROR}: 模型网关返回 HTTP 429: Requests throttling triggered"))

    def test_the_whitelist_agrees_with_the_fallback_hints(self) -> None:
        """漂移护栏：码表里说「不重推」的那几条，绝不能同时出现在可重投白名单里。

        ``FALLBACK_HINT`` 是给宏视侧看的兜底建议，``RETRY_MAY_HELP`` 是引擎自己用的判据。
        两份写在不同文件里，改一边忘另一边的话，对外说「不重推」、对内还在退避重投，
        烧的还是客户的调用费。这条断言把两者钉成一条。
        """
        not_repushed = {c for c, hint in ec.FALLBACK_HINT.items()
                        if hint.startswith("不重推")}
        self.assertEqual(set(ec.RETRY_MAY_HELP), set(ec.CODES) - not_repushed,
                         f"建议重推的码与判据不一致；「不重推」那几条是 {not_repushed}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
