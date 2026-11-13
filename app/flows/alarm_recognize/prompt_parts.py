# -*- coding: utf-8 -*-
"""设备报警识别流程的模型档位清单（只有运行参数，正文不分段）。

一个节点对一次模型：``perceive_image`` 走 ``alarm_core.perceive`` →
``llm_client.vl_completion``（视觉理解接口，报警抓图 → 场景/事件/目标框），输出
不合约定时程序把上一次的错误回灌给模型重试，最多三遍。正文在那两个函数里，
和同步接口 ``/api/ai/recognize`` 共用同一条流程 —— 这条流程和配置流程不同，
同步调用也真的在跑 ``alarm_recognize``（见 ``api/recognize.py``），所以这里配的档
对「宏视直接推图」和「看板提交任务」两条路同时生效。

``receive_alarm`` / ``check_time_window`` / ``match_rules`` 不对模型，不在清单里。
「模拟实际操作」那条内部通道（``perception_stand_in``）根本不调模型，这一档对它无效。

视觉档和文本档是两层不同的东西：文本调用落「默认大模型」（``DASHSCOPE_MODEL``），
视觉调用落「视觉理解模型」（``DASHSCOPE_VL_MODEL``）。把 ``kind`` 写成 ``vl`` 就是
让公共层知道这一步发的是视觉接口 —— 否则节点留空时会把 ``qwen3.8-flash`` 这种文本
模型名发给视觉网关，网关只回一句「模型不存在」，钱没花、图也没认出来。
"""
from common.node_runtime import RuntimeNodes

FLOW_TYPE = "alarm_recognize"

_VL_MODEL_HINT = (
    "留空 = 用设置中心的「视觉理解模型」（本流程专属档，再往下才是 .env 与代码兜底 "
    "qwen-vl-max）。这里填的名字只影响本节点这一次调用，别的路径照旧。"
    "这一档不落「默认大模型」：那一层是文本模型名，发给视觉接口只会回「模型不存在」。")

_VL_THINKING_HINT = (
    "follow = 不发 enable_thinking 这个键，保持这一调用今天的行为。只有 qwen3 这一代"
    "视觉模型（qwen3-vl-*）认这个参数，qwen-vl-max 这一代默认不开思考、塞进去也没用；"
    "要「明确关思考」选 off。")

_cfg = RuntimeNodes(
    FLOW_TYPE,
    [{"node": "perceive_image", "label": "视觉感知",
      "desc": "报警抓图 → 场景、事件列表、归一化目标框；输出非法时把上次的错误回灌"
              "给模型重出现，最多三遍。一张图一次调用，是这条流程唯一花钱的地方。"}],
    kind="vl",
    model_key="DASHSCOPE_VL_MODEL",
    flow_label="视觉感知这一步的公共档",
    flow_desc="只有一个模型节点，改这里和改节点那一格现在是一回事；"
              "先写在这里，将来流程加视觉节点（如区域复核）会自动跟着这一档。",
    applies_label="本流程的视觉感知调用",
    model_hint=_VL_MODEL_HINT,
    thinking_hint=_VL_THINKING_HINT,
    fallback_key="ALARM_VL_FALLBACK_MODEL",
)

FLOW_LABEL = "设备报警识别"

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
