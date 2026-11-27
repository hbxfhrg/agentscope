# -*- coding: utf-8 -*-
"""审批必要性判断（pia_necessity）：OA 表单 → 是否需要走 PIA + 命中场景 + 逐条依据。

三个能力里的第一颗，也是唯一一颗**不需要读材料**的：提单那一刻只有表单，所以它的
输入面就是那张事实卡片（:func:`common.pia.pipeline.fact_card`），输出是「要不要走
评估」这个二元结论外加「哪几条场景命中」。

四步一条主链
-----------
``build_fact_card`` 收单整形 → ``match_scenarios`` 跑决策树（纯规则，不打模型）→
``judge_semantics`` 只把程序读不懂的那几条交给大模型 → ``assemble_verdict`` 合结论。
中间没有任何一步把整棵树一股脑丢给模型：方案里「决策树规则引擎 + LLM 语义兜底」说的
就是这个分工 —— 规则能给的那部分必须由规则给，否则置信度永远上不去，而人对一个
「全是模型说的」结论做不了判断。

遮罩的位置
---------
**规则判定看明文，只有送模型那一次看假名**（``judge_semantics`` 里现遮）。顺序反过来
会静默判错：``meta.activity_type`` 里那句业务叫法一旦变成 ``[[姓名#1]]``，
``op=contains`` 的条件式永远比不中，而报告上看起来像「这个活动不满足条件」。
"""
from .steps import build_flow

FLOW_META = {
    "name": "PIA 审批必要性判断",
    "description": "OA 表单 → 事实卡片 → 决策树规则判定 → 语义兜底 → 是否需走 PIA + 命中场景 + 逐条依据",
    "input": "json",
    # 本项目对客只做 AI 值守，PIA 三条不接：标 internal 把看板入口撤下，流程本体、
    # worker、/mcp 那三个工具照旧能用，历史任务照旧在任务表里计账（隐藏的是入口）。
    "internal": True,
    # 这里刻意不声明 "api"：编排台「接口示例」那一屏是按 OpenAPI 的**路径**去核声明的
    # 入口在不在，写 ``POST /api/ai/tasks?type=pia_necessity`` 会带着 query 一起查，
    # 永远核不过、页面上标成「入口写了但调不通」。对外专属入口（/api/pia/*）建好之后
    # 再由那一格声明，任务面那条路本来就一直在显示。
    # 对外只给结论那一格。``match_scenarios`` / ``judge_semantics`` 的中间形状、token
    # 账、假名化记账照样落进步骤表，编排台「步骤全文」看得到，不跟着回调发出去。
    "output": {
        "node": "assemble_verdict",
        "fields": ["form_id", "need_pia", "confidence", "confidence_note", "escalate",
                   "escalate_reason", "hit_scenarios", "scenarios", "basis",
                   "knowledge", "notice"],
    },
}

__all__ = ["build_flow", "FLOW_META"]
