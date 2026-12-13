# -*- coding: utf-8 -*-
"""AI 值守配置流程的段落清单：两步调用的正文 + 模型档位。

两个节点各自对一次模型：``understand`` 走 ``alarm_core.extract_intent``（能力边界
判断 + 结构化抽取，最多回灌重试三遍），``clarify_time`` 走 ``alarm_core.extract_time``
（从用户回答里抽时间段）。这两次调用的正文都在 ``common/alarm_core.py`` 里，和同步
接口 ``/api/ai/intent`` 共用 —— 所以档位是**按节点**传的：流程跑这一步时吃这里配的档，
同步接口不传、继续吃默认档，一条路换了档不会把另一条路一起带走。

``save`` / ``confirm_save`` 不对模型，不在清单里。
"""
from common import alarm_core
from common import alarm_prompts as ap
from common.node_runtime import RuntimeNodes

FLOW_TYPE = "alarm_config"

_cfg = RuntimeNodes(
    FLOW_TYPE,
    [{"node": "semantic", "label": "语义归一",
      "desc": "B-2 拆出来的第一段：只答\"客户这句说的是什么事实\"——对象、方向、地点、出处。"
              "它不答时段/区域/勿扰，也不挑事件标签的写法；它的结果由程序一行带进下一步，"
              "所以方向只有一个出处。这一段拿不到时下一段照跑，只是会多问一句。"},
     {"node": "understand", "label": "意图理解",
      "desc": "判这句话在不在能力边界内，并抽出场景/关注事件/勿扰事件/时间段；"
              "输出非法时程序会回灌提示重试，最多三遍。"
              "下面三个「追问」格是事件/场景/区域说不准时问用户的那句：它既发给用户，"
              "也原样进 {pending} 给模型，所以归在这个节点，不另开一个不对模型说话的节点。"},
     {"node": "clarify_time", "label": "时间条件澄清",
      "desc": "只在缺时间段时跑：把「晚上10点到早上8点」这种回答抽成 start / end。"
              "一句话的活儿，一般不值得走强一档。"}],
    flow_label="两步模型调用的公共档",
    applies_label="本流程两步模型调用",
    flow_desc="改这里一次管到 understand 与 clarify_time；节点自己写过覆盖以节点为准。"
              "同步接口 /api/ai/intent 跑的也是这条流程，所以这一档对它同样生效。",
    fallback_key="ALARM_FALLBACK_MODEL",
    # 思考这一格 12-08 才接上：识别链路早就显式关了（ALARM_VL_THINKING 默认关），配置链路
    # 没有专属键，于是这一路压根不发 enable_thinking 那个键 —— qwen3.8-flash 的默认是**开**，
    # 台上实测一句「周六周日全天…别管猫狗和车辆」先想 5,134 个 token、60.9 秒。
    thinking_key="ALARM_LLM_THINKING",
    # 正文按结点分格（意图理解三格、时间澄清一格），没有公共档：这两句话本来就说的是
    # 两件事，做成「改一处管两步」只会让业务以为它们联动。
    # 同步接口 /api/ai/intent 跑的也是这条流程，所以台上改的这句话，宏视的看板对话
    # 和流程任务一起吃到。
    text_parts=ap.TEXT_PARTS[FLOW_TYPE],
    body_preview=lambda node, sample: alarm_core.preview_body(FLOW_TYPE, node, sample),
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
body_specs = _cfg.body_specs
param_references = _cfg.param_references
reserved_placeholder_names = _cfg.reserved_placeholder_names
