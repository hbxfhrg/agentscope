"""客流单确认流程（passenger_flow）：接收客流单 → 员工确认 → 放行通知。

演示 Flow 引擎的「挂起 / 人工确认 / 断点续跑」能力：第二步 confirm 在
没有人工决策时会主动挂起（FlowSuspend），前端弹出确认按钮；员工点击
确认/驳回后，引擎从断点续跑。
"""
from .steps import build_flow

FLOW_META = {
    "name": "客流单确认",
    "description": "接收客流单 → 员工确认放行 → 通知门禁",
    "input": "none",
}

__all__ = ["build_flow", "FLOW_META"]
