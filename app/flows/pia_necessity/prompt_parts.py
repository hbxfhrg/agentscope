# -*- coding: utf-8 -*-
"""审批必要性判断的模型档位清单（只有运行参数，正文不开放分段）。

这条流程只有一步真打模型：``judge_semantics`` 把决策树里 ``op=llm`` 的那几条判据送去
判。``match_scenarios`` 是纯规则，不在这张表里 —— 页面上摆一个能改、改了没人读的档位，
比不给改更糟（``flows/text_qc/prompt_parts.py`` 里同样的取舍，理由一样）。

正文（那两句 system / user 提示词）留在 ``steps.py`` 里，要改走「节点相关方法」那页；
本模块只管「这一步打给哪个模型、开不开思考」。
"""
from common.node_runtime import RuntimeNodes

FLOW_TYPE = "pia_necessity"

_cfg = RuntimeNodes(
    FLOW_TYPE,
    [{"node": "judge_semantics", "label": "语义兜底判定",
      "desc": "只判决策树里标了 op=llm 的那几条（通常 0~3 条），一次调用批量判完。"
              "判不了的那条会让本单置信度落到「低」并建议转人工，不会硬给结论。"}],
    flow_label="本流程模型调用的公共档",
    applies_label="语义兜底那一次调用",
    flow_desc="这条流程只有一处模型调用，公共档和节点档目前是一回事；分开登记是为了"
              "以后加第二处（比如场景描述的自动补全）时不用再改页面。",
    runtime_note="实测一次判定送出去的是几十字的事实卡片 + 几条待判据，属于最便宜的那一档"
                 "调用；默认档（设置中心「默认大模型」）就够用，没必要为它单独抬档。",
)

FLOW_LABEL = "PIA 审批必要性判断"

nodes = _cfg.nodes
node_kind = _cfg.node_kind
spec_of = _cfg.spec_of
chain_of = _cfg.chain_of
parts_of = _cfg.parts_of
default_text = _cfg.default_text
validate = _cfg.validate
preview = _cfg.preview
node_model = _cfg.node_model
node_thinking = _cfg.node_thinking
resolved_runtime = _cfg.resolved_runtime
runtime_chain = _cfg.runtime_chain
runtime_note = _cfg.runtime_note

llm_args = _cfg.llm_args
