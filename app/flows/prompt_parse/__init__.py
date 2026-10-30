# -*- coding: utf-8 -*-
"""提示词拆解（prompt_parse）：把「贴一份业务提示词 → 智能体逐格拆」挂到长任务运行时上。

这不是业务流程，是配置工具：``internal`` 标记让它不进编排台的流程卡片（卡片是
「拿这段数据跑这条流程」的入口，而这里的输入是一份提示词、产物是一行草稿）。
接口 ``POST /api/flow/config/prompt/parse`` 只登记任务、立刻回 ``task_id``，进度和
结果都走现成的任务事件流 ``GET /api/ai/tasks/{task_id}/stream``。
"""
from .steps import build_flow

FLOW_META = {
    "name": "提示词拆解（工具流程）",
    "description": (
        "业务写的整份提示词 → 智能体查清单/读现值/逐条过校验 → "
        "一行 pending 草稿；人在编排台逐条勾过点生效才落库"
    ),
    "input": "text",
    "internal": True,
    "api": "POST /api/flow/config/prompt/parse",
}

__all__ = ["build_flow", "FLOW_META"]
