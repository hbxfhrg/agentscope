# -*- coding: utf-8 -*-
"""工牌质检的模型档位清单（只有运行参数，正文不分段）。

这条流程一步真打模型：``extract`` 把 ASR 转写抽成 participants / topics / summary。
前面的 ``asr``（转写）和 ``load_order``（查工单）目前是模拟数据，后面的合规/情绪
检查也是模拟耗时，都不在这儿列 —— 页面上只摆真会被读到的档位。
"""
from common.node_runtime import RuntimeNodes

FLOW_TYPE = "badge_qc"

_cfg = RuntimeNodes(
    FLOW_TYPE,
    [{"node": "extract", "label": "大模型信息抽取",
      "desc": "把工牌录音的 ASR 转写抽成结构化字段；返回非法 JSON 或缺 summary "
              "都由引擎验收重试。转写越长的一次调用越吃这一档。"}],
    flow_label="本流程模型调用的公共档",
    applies_label="本流程唯一一次模型调用",
    flow_desc="这条流程只有 extract 一步打模型，公共档与节点档现在是一回事；"
              "以后加第二步模型调用时，改公共段一次管全部。",
)

FLOW_LABEL = "工牌质检"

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
