"""客流单确认 —— 模拟步骤（演示挂起 / 人工确认 / 断点续跑）。

真实接入时把 mock 换成真实 HTTP/DB 调用即可，引擎不用动。
"""
import asyncio

from flows.engine import Flow, StepResult, step, FlowSuspend


@step(desc="接收客流单：登记来访信息")
async def receive(ctx: dict) -> StepResult:
    await asyncio.sleep(0.15)
    return StepResult.success(
        {"visitor": "张三", "reason": "客户洽谈", "plate": "沪A12345"},
        valuetype="json",
    )


@step(desc="员工确认：是否放行（需人工在看板点击确认）", requires=["receive"])
async def confirm(ctx: dict) -> StepResult:
    # 没有人工决策 → 主动挂起，等待前端确认后从断点续跑
    decision = ctx.get("__decision__")
    if decision is None:
        raise FlowSuspend("等待员工确认：是否放行该访客？")
    if decision == "reject":
        return StepResult.fail(
            f"已驳回访客进入：{ctx.get('receive', {}).get('visitor')}", valuetype="json"
        )
    return StepResult.success({"approved": True, "by": "员工"}, valuetype="json")


@step(desc="放行通知：短信 / 门禁放行", requires=["confirm"])
async def notify(ctx: dict) -> StepResult:
    await asyncio.sleep(0.15)
    return StepResult.success({"notified": True}, valuetype="json")


def build_flow() -> Flow:
    return (
        Flow("客流单确认")
        .add(receive)
        .add(confirm)
        .add(notify)
    )
