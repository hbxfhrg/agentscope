"""AI值守 - 设备报警识别流程（报警处理链路，文档 3.4 / 5.4）。

报警输入 -> 并行[视觉感知 | 时间窗检查] -> 规则匹配 -> 告警建议。
与 /api/ai/recognize 共用 common/alarm_core 核心。

``output`` 是对外契约：直调回执、回调体、按 event_id 查询三个出口都只发这些字段
（见 common/outward.py）。判据是纪要技术接口段约定的「事件类型、坐标、置信度、时间、
标签」加上 docx §5.4.4.2/3 的关注/勿扰命中，以及 §5.4.1 那句「最终匹配判断由宏视做」
所需的依据。**不在里面的是 model**：哪一档模型认出来的属于记账与排障，留在步骤正文里，
编排台「步骤全文」和报表照样看得到，但不跟着发给宏视。
"""
from .steps import build_flow

FLOW_META = {
    "name": "AI值守-设备报警识别",
    "description": "报警图片URL → 并行[视觉感知+时间窗] → 规则匹配 → 告警建议",
    "input": "text",
    "api": "POST /api/ai/recognize",
    "output": {
        "node": "match_rules",
        "fields": [
            "event_id", "device_id", "captured_at",
            "scene", "has_valuable_target", "detected_events", "dropped_events",
            "focus_hit", "mute_hit", "targets",
            "summary", "rationale", "business_reason",
            "time_in_range", "suggest_alarm",
            "image_width", "image_height",
        ],
    },
}

__all__ = ["build_flow", "FLOW_META"]
