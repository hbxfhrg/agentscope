# -*- coding: utf-8 -*-
"""设备报警识别流程的段落清单：视觉感知那一格正文 + 模型档位。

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

**这条流程是本仓唯一接「请求级档位」的**（``request_tier=True``）：宏视在报文里写
``model_tier=high/mid/low``，程序拿它去查设置中心的三档对照表。三档谁主谁备是客户的事，
代码里没有任何一处按档位分支降级或改判定。
"""
from common import alarm_core
from common import alarm_prompts as ap
from common.node_runtime import RuntimeNodes

FLOW_TYPE = "alarm_recognize"

_VL_MODEL_HINT = (
    "留空 = 先看本次请求带的 model_tier（high/mid/low → 设置中心三档对照表），"
    "再往下才是设置中心的「视觉理解模型」与 .env，最后是代码兜底 qwen3.8-flash。"
    "这里填的名字只影响本节点这一次调用，别的路径照旧。"
    "这一档不落「默认大模型」：那一层是文本模型名，发给视觉接口只会回「模型不存在」。")

_VL_THINKING_HINT = (
    "follow = 跟随设置中心「值守视觉调用开思考」（默认关）。这一档必须明确说关："
    "三档（qwen4-max / qwen3.7-plus / qwen3.8-flash）默认是开思考的，实测不传这个参数"
    "时它先想 17~28 个 token 才答题；以前钉死的那一档默认不开，所以「不发这个键」和"
    "「关」是同一件事，换到三档之后不是了。")

_cfg = RuntimeNodes(
    FLOW_TYPE,
    [{"node": "perceive_image", "label": "视觉感知",
      "desc": "报警抓图 → 场景、事件列表、归一化目标框；输出非法时把上次的错误回灌"
              "给模型重出现，最多三遍。一张图一次调用，是这条流程唯一花钱的地方。"}],
    kind="vl",
    model_key="DASHSCOPE_VL_MODEL",
    thinking_key="ALARM_VL_THINKING",
    flow_label="视觉感知这一步的公共档",
    flow_desc="只有一个模型节点，改这里和改节点那一格现在是一回事；"
              "先写在这里，将来流程加视觉节点（如区域复核）会自动跟着这一档。",
    applies_label="本流程的视觉感知调用",
    model_hint=_VL_MODEL_HINT,
    thinking_hint=_VL_THINKING_HINT,
    fallback_key="ALARM_VL_FALLBACK_MODEL",
    request_tier=True,
    # 正文一格都不留代码：感知 system、输出 Schema、用户消息、值守区域附加句、Schema
    # 回灌追加句，五格全在编排台上（段清单和默认文字在 ``common/alarm_prompts``）。
    # 这一结点同时被同步接口 /api/ai/recognize 走，所以改了它，宏视直接推图和看板提交
    # 两条路一起跟上 —— 这正是「改提示词不用发版」要的落点。
    text_parts=ap.TEXT_PARTS[FLOW_TYPE],
    body_preview=lambda node, sample: alarm_core.preview_body(FLOW_TYPE, node, sample),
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
body_specs = _cfg.body_specs
param_references = _cfg.param_references
reserved_placeholder_names = _cfg.reserved_placeholder_names
