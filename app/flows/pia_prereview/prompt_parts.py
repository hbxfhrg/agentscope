# -*- coding: utf-8 -*-
"""合规预审核的模型档位清单（只有运行参数，正文不开放分段）。

两处真打模型的地方：

``semantic_review``
    第二级语义审查，一次任务打 N 次（每 8 问一次），是全流程最贵的一格。第一级确定性
    检查一次模型都不打 —— 它是规则引擎比字段，抬档抬不到它头上。
``read_material``
    只在附件是图片时被 :mod:`common.pia_docs` 拿去认字（OCR/视觉），文档类附件一次都不打。
    单独登记的理由同 ``pia_prefill``：能认字的档和能判合规的档往往不是同一族。

正文（那两段 system / user 提示词）留在 ``steps.py`` 里，要改走「节点相关方法」那页；
本模块只管「这一步打给哪个模型、开不开思考」。
"""
from common.node_runtime import RuntimeNodes

FLOW_TYPE = "pia_prereview"

_cfg = RuntimeNodes(
    FLOW_TYPE,
    [{"node": "read_material", "label": "材料认字（仅图片附件）",
      "desc": "附件是图片时用它认字；文档类附件走本地解析，一次都不打模型。"},
     {"node": "semantic_review", "label": "第二级语义审查（每 8 问一次）",
      "desc": "判表单已填的那条成不成立：结论、理由、材料支不支持。按主题组分段并行，"
              "一组失败只废这一组；增量重审时只跑受影响的那几问。"}],
    flow_label="本流程模型调用的公共档",
    applies_label="认字 / 语义审查两处",
    flow_desc="两处调用默认共用这一档，各自可以单独覆盖；语义审查一次任务打 N 次，"
              "在这里抬档等于在 N 次上抬。第一级确定性检查不吃档位（它不打模型）。",
    runtime_note="灰度期按「出处成立率」和「硬冲突判不了几条」决定要不要抬档，"
                 "而不是按模型报的置信度 —— 风险建议和置信度都由程序按固定阶梯算。",
)

FLOW_LABEL = "PIA 合规预审核"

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