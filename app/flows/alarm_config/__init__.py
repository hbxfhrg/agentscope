"""AI值守 —— 自然语言配置告警流程（用户配置链路，文档 3.3.2）。

文本输入 → 意图理解(能力边界) → 歧义澄清(事件/场景/区域说不清则挂起) →
时间澄清(缺则挂起等用户回答) → 保存配置。
与 /api/ai/intent 共用 common/alarm_core 核心，规则单一来源。
"""
from .steps import build_flow

FLOW_META = {
    "name": "AI值守-自然语言配置告警",
    "description": "自然语言 → 意图理解 → 澄清(挂起等确认) → 保存结构化告警配置",
    "input": "text",
    "input_hint": "一句话说明想要的告警规则，例如「晚上 10 点后有人翻围墙就报警」…",
    "api": "POST /api/ai/intent",
}

__all__ = ["build_flow", "FLOW_META"]
