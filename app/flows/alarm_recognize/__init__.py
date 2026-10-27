"""AI值守 - 设备报警识别流程（报警处理链路，文档 3.4 / 5.4）。

报警输入 -> 并行[视觉感知 | 时间窗检查] -> 规则匹配 -> 告警建议。
与 /api/ai/recognize 共用 common/alarm_core 核心。
"""
from .steps import build_flow

FLOW_META = {
    "name": "AI值守-设备报警识别",
    "description": "报警图片URL → 并行[视觉感知+时间窗] → 规则匹配 → 告警建议",
    "input": "text",
    "api": "POST /api/ai/recognize",
}

__all__ = ["build_flow", "FLOW_META"]
