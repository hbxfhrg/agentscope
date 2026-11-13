# -*- coding: utf-8 -*-
"""AI 值守配置流程的模型档位清单（只有运行参数，正文不分段）。

两个节点各自对一次模型：``understand`` 走 ``alarm_core.extract_intent``（能力边界
判断 + 结构化抽取，最多回灌重试三遍），``clarify_time`` 走 ``alarm_core.extract_time``
（从用户回答里抽时间段）。这两次调用的正文都在 ``common/alarm_core.py`` 里，和同步
接口 ``/api/ai/intent`` 共用 —— 所以档位是**按节点**传的：流程跑这一步时吃这里配的档，
同步接口不传、继续吃默认档，一条路换了档不会把另一条路一起带走。

``save`` / ``confirm_save`` 不对模型，不在清单里。
"""
from common.node_runtime import RuntimeNodes

FLOW_TYPE = "alarm_config"

_cfg = RuntimeNodes(
    FLOW_TYPE,
    [{"node": "understand", "label": "意图理解",
      "desc": "判这句话在不在能力边界内，并抽出场景/关注事件/勿扰事件/时间段；"
              "输出非法时程序会回灌提示重试，最多三遍。"},
     {"node": "clarify_time", "label": "时间条件澄清",
      "desc": "只在缺时间段时跑：把「晚上10点到早上8点」这种回答抽成 start / end。"
              "一句话的活儿，一般不值得走强一档。"}],
    flow_label="两步模型调用的公共档",
    applies_label="本流程两步模型调用",
    flow_desc="改这里一次管到 understand 与 clarify_time；节点自己写过覆盖以节点为准。"
              "同步接口 /api/ai/intent 跑的也是这条流程，所以这一档对它同样生效。",
    fallback_key="ALARM_FALLBACK_MODEL",
)

FLOW_LABEL = "AI 值守配置"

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
