# -*- coding: utf-8 -*-
"""文本质检的模型档位清单（只有运行参数，正文不分段）。

这条流程两步真打模型：``extract`` 抽结构化信息、``sensitive_check`` 判敏感词；
``compliance_check`` / ``sentiment_check`` 目前是模拟耗时，没有模型调用，所以
**不在这里列出来** —— 页面上摆一个能改、改了却没人读的档位，比不给改更糟。

正文（``EXTRACT_SYSTEM`` / ``SENSITIVE_SYSTEM`` 那两段说明文字）留在 steps.py 里，
要改走「节点相关方法」那页（改 .py + 重载），本模块只管「这一步打给哪个模型、
开不开思考」。
"""
from common.node_runtime import RuntimeNodes

FLOW_TYPE = "text_qc"

_cfg = RuntimeNodes(
    FLOW_TYPE,
    [{"node": "extract", "label": "大模型信息抽取",
      "desc": "从待质检文本里抽 participants / topics / summary；JSON 不合法或缺 "
              "summary 由引擎验收重试。这一步是全流程里输入最长的一次。"},
     {"node": "sensitive_check", "label": "敏感词检测",
      "desc": "判这段文本里有没有敏感内容，输出 sensitive / hits。"}],
    flow_label="两步模型调用的公共档",
    applies_label="两步模型调用",
    flow_desc="改这里一次管到 extract 与 sensitive_check；节点自己写过覆盖以节点为准。",
)

FLOW_LABEL = "文本质检"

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

# 调用点只用这一行：把节点名换成档位关键字。
llm_args = _cfg.llm_args
