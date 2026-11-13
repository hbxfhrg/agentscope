# -*- coding: utf-8 -*-
"""模型档位（运行参数）的公共解析层：这次调用打给哪个模型、开不开思考。

为什么从标签提取里抽出来：2026-10-28 之前只有 ``flows/tag_extract`` 有
``prompt_parts`` 这个模块，所以「按节点换档」这件事事实上只覆盖那一条流程。
其余流程（文本质检、工牌质检、AI 值守）的调用点连 ``model=`` 都不传，整条流程
只能一起跟着默认档走 —— 想把某一步换便宜档就得改代码、重启。档位链路本身跟
提示词分段没关系（同一张 ``flow_prompt_overrides`` 表、同一套「节点 > 段级 > 默认」
优先级），没有理由继续留在一个流程的私有模块里。

回落链（六层，页面上每一层都有名字，``model_from`` 就是那个名字）::

    本节点  >  公共段(<kind>.*)  >  流程专属设置项  >  设置中心·默认大模型  >  .env  >  代码兜底

第三层是可选的：标签提取传 ``model_key="TAG_LLM_MODEL"``，别的流程没有专属键，
留空就直接从公共段落到「默认大模型」那一层。**没表态的节点永远落到 ``.env``**
—— 这正是「不指定就都走 .env 里的默认大模型」这条规则的落点，所以这里刻意不
给公共段以外的层塞任何隐式默认值。

思考开关有个坑：``follow``（没表态）对不同流程意味着不同的事。标签提取跟着设置中心
``TAG_LLM_THINKING``（默认关，实测同一个分组 prompt 开思考 12 秒变 92~137 秒、贵
3.5 倍）；别的流程没有这个专属键，``follow`` 就是**压根不发 ``enable_thinking`` 这个
键**，保持这些调用今天的行为 —— 不在接线这一步顺手改业务结果，要改请在页面上写明 off。
"""
from __future__ import annotations

from typing import Any

from common import models
from common import prompt_overrides as po
from common import settings
from common.llm_client import (FALLBACK_MODEL, FALLBACK_VL_MODEL,
                               accepts_thinking_switch, default_model)

MODEL_PART = "model"
THINKING_PART = "thinking"

# 页面上「这一档是谁给的」的取值，和前端 FROM_LABEL 一一对应。
GIVEN_SOURCES = ("node", "flow")

_MODEL_NAME_RE = models.NAME_RE


def check_model_name(value: str, label: str = "本节点用哪个模型",
                     max_chars: int = models.MAX_NAME_CHARS) -> str:
    """模型名写法校验：空串是一次合法配置（= 跟随下面几层），不是「没填」。

    这里只拦「存进去要等跑一次任务才报 404 model not found」的那类写法：中文、空格、
    整句话粘进来了。真名对不对由网关判；``common/models`` 那份清单只给下拉候选和能力
    声明，不当写入闸门 —— 没登记的名字照样能填，否则换一个新模型要先去另一屏登记。
    """
    v = (value or "").strip()
    if not v:
        return ""
    if len(v) > max_chars:
        raise po.PromptConfigError(
            f"「{label}」{len(v)} 字，超过上限 {max_chars} 字；这里填模型名，不填说明")
    if not _MODEL_NAME_RE.match(v):
        raise po.PromptConfigError(
            f"「{label}」看起来不是模型名：{v!r}。只能是字母、数字和 . _ : / - ，"
            "比如 qwen3.8-flash；留空表示跟随下面几层")
    return v


# ---------------------------------------------------------------------------
# 一、纯回落逻辑：给「覆盖表已经读完」的结果补上下面几层
# ---------------------------------------------------------------------------

def model_layers(declared: str, declared_source: str,
                 flow_key: str = "", *, vl: bool = False) -> tuple[str, str]:
    """覆盖表没写模型名时往下落，返回 ``(能直接发出去的模型名, 来源标签)``。

    返回的一定是个名字，不留空串 —— 「这个模型认不认思考开关」要拿名字去判，拿空串
    判会认成「不认」，于是业务在页面上开了思考、程序却静默不发这个参数。

    来源必须一层一层报清楚：段级没配时下面还有两层设置中心（流程专属键、默认大模型），
    全报成「网关默认」等于把页面上那两行藏起来，业务只会觉得「设了没效果」。

    ``vl=True`` 是视觉档位（识别流程）走的另一条底：跳过「默认大模型」那一层。
    """
    if declared and declared_source in GIVEN_SOURCES:
        return declared.strip(), declared_source
    if flow_key:
        # 专属键的两个来源要分开报：`.env` 里写着 DASHSCOPE_VL_MODEL / TAG_LLM_MODEL 是
        # 常态（.env.example 就教人这么写），全说成「设置中心」等于把回落链上那一层
        # `.env` 藏起来，业务照着页面去设置中心找那一档，找不到反而以为没生效。
        raw, src = settings.raw_value(flow_key)
        v = (raw or "").strip()
        if v and src == "db":
            return v, "settings"
        if v and src == "env":
            return v, "env"
    if vl:
        # 视觉档位下面**没有**「默认大模型」这一层：那一层存的是能吃对话文本的模型名，
        # 发给 vl_completion 网关只会回「模型不存在」。上面那层流程专属键（识别流程就是
        # DASHSCOPE_VL_MODEL）已经把设置中心和 .env 都读过了，落到这里只剩代码兜底。
        return FALLBACK_VL_MODEL, "default"
    raw, src = settings.raw_value("DASHSCOPE_MODEL")
    name = (raw or "").strip()
    if name and src == "db":
        return name, "global"
    if name and src == "env":
        return name, "env"
    return default_model(), "default"


def thinking_layers(declared: bool | None, declared_source: str, model: str,
                    flow_key: str = "") -> tuple[bool | None, str]:
    """这次真把 ``enable_thinking`` 发给模型吗，以及这一档是谁给的。

    返回值取 ``None`` 表示「这个键别发」：要么这个模型族不认（qwen-max / qwen-plus
    收到它实测会拖到 210 秒并返回非法 JSON），要么这条流程没有专属键、业务也没表态。
    ``thinking_from`` 独立算，不受模型族影响 —— 账上要能看出「业务在页面上写了 on，
    但这个模型不认」这种组合，不然它和真开了看起来一模一样。
    """
    if declared_source in GIVEN_SOURCES and declared is not None:
        given_from = declared_source
    elif flow_key and _settings_declared(flow_key):
        given_from = "settings"
    else:
        given_from = "default"
    if not accepts_thinking_switch(model):
        return None, given_from
    if declared is not None:
        return bool(declared), given_from
    if flow_key:
        return bool(settings.get_bool(flow_key)), given_from
    return None, given_from


def _settings_declared(key: str) -> bool:
    """设置中心对这个键表了态吗（写空串/没这一行都算没表态）。"""
    raw, src = settings.raw_value(key)
    return src != "default" and (raw or "").strip() != ""


def resolve_runtime(*, declared_model: str = "", model_source: str = "",
                    declared_thinking: bool | None = None, thinking_source: str = "",
                    model_key: str = "", thinking_key: str = "",
                    vl: bool = False) -> dict[str, Any]:
    """把「覆盖表读出来的两段」补成一次调用的完整档位描述。

    ``model_from_key`` / ``thinking_from_key`` 在来源是「流程专属设置项」或「.env 的
    那个专属键」时非空：页面上那句「思考 关 · 来自 设置中心」必须说出**是哪个键**，
    否则标签提取的 ``TAG_LLM_THINKING`` 会被显示成「标签提取模型」那一档（两个键同名
    一族，看着像同一件事）。``model_from == "env"`` 有两种：专属键写在 .env（识别流程
    常态），或专属键两处都空、落到 ``DASHSCOPE_MODEL`` 的 .env —— 现读一次分清是哪个，
    否则回落链上明明写着 ``.env DASHSCOPE_VL_MODEL``，页面上却说成 DASHSCOPE_MODEL。
    """
    model, model_from = model_layers(declared_model, model_source, model_key, vl=vl)
    thinking, thinking_from = thinking_layers(
        declared_thinking, thinking_source, model, thinking_key)
    key = ""
    if model_from == "settings":
        key = model_key
    elif model_from == "env":
        if model_key and settings.raw_value(model_key)[1] == "env":
            key = model_key
        else:
            key = "DASHSCOPE_MODEL"
    return {"model": model, "model_from": model_from,
            "model_from_key": key,
            "thinking": thinking, "thinking_from": thinking_from,
            "thinking_from_key": thinking_key if thinking_from == "settings" else ""}


def llm_args(runtime: dict[str, Any]) -> dict[str, Any]:
    """解析结果 → 直接 splat 进 ``chat_completion`` / ``chat_with_retry`` 的关键字。"""
    return {"model": runtime["model"], "enable_thinking": runtime["thinking"]}


# ---------------------------------------------------------------------------
# 二、声明器：一条「只有运行参数、正文不开放分段」的流程
# ---------------------------------------------------------------------------
#
# 用法（flows/<type>/prompt_parts.py 里十来行）::
#
#     from common.node_runtime import RuntimeNodes
#     _cfg = RuntimeNodes(
#         "text_qc",
#         [{"node": "extract", "label": "大模型信息抽取", "desc": "…"},
#          {"node": "sensitive_check", "label": "敏感词检测", "desc": "…"}],
#     )
#     nodes = _cfg.nodes
#     parts_of = _cfg.parts_of
#     validate = _cfg.validate
#     preview = _cfg.preview
#     default_text = _cfg.default_text
#     resolved_runtime = _cfg.resolved_runtime
#
# 函数名必须凑齐这几个：``api/flow_config.py`` 只按约定名字找，凑不齐就在接口层报
# 「接口对不上」，而不是在页面上渲染出一半能改一半不能改的清单。

_DEFAULT_MODEL_HINT = (
    "留空 = 用设置中心的「默认大模型」（再往下才是 .env 与代码兜底）。"
    "这里填的名字只影响本节点这一次调用，别的路径照旧。")
_DEFAULT_THINKING_HINT = (
    "follow = 不发 enable_thinking 这个键，保持这一调用今天的行为。只有 qwen3.x "
    "这一代认这个参数；要「明确关思考」选 off，实测开思考慢 8~20 倍、贵 3.5 倍。")


class RuntimeNodes:
    """一条流程的模型档位节点清单（只含 ``model`` / ``thinking`` 两段）。"""

    def __init__(self, flow_type: str, items: list[dict], *, kind: str = "llm",
                 flow_label: str = "这条流程所有模型调用的公共档",
                 flow_desc: str = "改这里等于一次改到下面所有节点；节点自己写过覆盖以节点为准。",
                 applies_label: str = "本流程所有模型调用",
                 model_key: str = "", thinking_key: str = "",
                 model_hint: str = _DEFAULT_MODEL_HINT,
                 runtime_note: str = "",
                 thinking_hint: str = _DEFAULT_THINKING_HINT,
                 fallback_key: str = "") -> None:
        self.flow_type = flow_type
        self.kind = kind
        # kind="vl" 表示这条流程的模型调用走视觉接口（vl_completion）而不是对话接口。
        # 只有档位解析需要知道这件事：视觉那一档下面没有「默认大模型」，见 model_layers。
        self.vl = kind == "vl"
        self.model_key = model_key
        self.thinking_key = thinking_key
        # 备用档是另一根轴：主档**调用失败**时换谁再打一次，不是「主档留空时往下落谁」。
        # 所以它不进 runtime_chain（那条链讲的是主档怎么定），也只有声明了这个键的流程
        # 才会在 llm_args 里多拿到一个 fallback —— 别的流程调用点一个字都不用改。
        self.fallback_key = fallback_key
        self.applies_label = applies_label
        self._runtime_note = runtime_note
        self.flow_node = f"{kind}.*"
        self._flow_label = flow_label
        self._flow_desc = flow_desc
        self._items = list(items)
        self._by_node = {it["node"]: it for it in self._items}
        if self.flow_node in self._by_node:
            raise ValueError(f"节点名 {self.flow_node} 与段级伪节点撞名")
        self._specs = [
            {"key": MODEL_PART, "label": "本节点用哪个模型", "kind": "model",
             "scope": "runtime", "shared": True,
             # 上限必须和清单/设置项同一条：下拉候选就是从那份清单来的，这里窄一截的话，
             # 登记得进去的名字在页面上选得到、保存时却被拦。
             "max_chars": models.MAX_NAME_CHARS, "default": "",
             "hint": model_hint},
            {"key": THINKING_PART, "label": "本节点开不开思考", "kind": "enum",
             "scope": "runtime", "choices": ("follow", "off", "on"),
             "shared": True, "max_chars": 10, "default": "follow",
             "hint": thinking_hint},
        ]

    # ---- 清单 ------------------------------------------------------------

    def nodes(self) -> list[dict]:
        out = [{"node": self.flow_node, "kind": self.kind,
                "label": self._flow_label, "desc": self._flow_desc,
                "applies_label": self.applies_label}]
        for it in self._items:
            out.append({"node": it["node"], "kind": self.kind,
                        "label": f"{it['label']}（节点 {it['node']}）",
                        "desc": it.get("desc", ""),
                        "applies_label": self.applies_label})
        return out

    def node_kind(self, node: str) -> str:
        if node == self.flow_node or node in self._by_node:
            return self.kind
        raise KeyError(node)

    def runtime_chain(self) -> list[str]:
        """回落链的逐层名字，页面上那行「留空就是往下落一层」照着排。

        交给后端说是因为每条流程的层数不一样：标签提取多一个专属设置项
        ``TAG_LLM_MODEL``，别的流程从公共段直接落到「默认大模型」。前端写死一条链，
        换一条流程就说错话。返回的是纯文字层名，样式（等宽字体）由页面自己加。
        """
        steps = ["本节点", "公共段"]
        if self.model_key:
            steps.append(f"设置中心 {self.model_key}")
        if self.vl:
            return steps + [f".env {self.model_key}", f"代码兜底 {FALLBACK_VL_MODEL}"]
        steps += ["设置中心 DASHSCOPE_MODEL（默认大模型）", ".env",
                  f"代码兜底 {FALLBACK_MODEL}"]
        return steps

    def runtime_note(self) -> str:
        """这一档在本流程实测出来的代价，页面照着显示；没实测就留空。

        为什么要单独一句话：换档的说法是流程知识（标签提取实测过「强模型反而交回更少
        维度」），别让它变成前端写死的一段话，换一条流程就误导一次。
        """
        return self._runtime_note

    def spec_of(self, part: str) -> dict | None:
        for s in self._specs:
            if s["key"] == part:
                return s
        return None

    def chain_of(self, node: str, spec: dict) -> tuple[str, ...]:
        if not spec.get("shared", True) or node == self.flow_node:
            return ()
        return (self.flow_node,)

    # ---- 读：段落清单与生效值 --------------------------------------------

    def _given(self, node: str, spec: dict) -> tuple[str, str]:
        """覆盖表里这一段的生效文本 + 来源标签（node / flow / default）。

        ``po.resolve`` 回的是「哪一行给的」（节点名），页面和档位解析要的是「哪一层」，
        在这里换算一次 —— 否则 ``extract.*`` 会被当成一个节点名传到前端 FROM_LABEL 上。
        """
        text_, owner = po.resolve(self.flow_type, node, spec["key"], spec["default"],
                                  self.chain_of(node, spec))
        if owner == node:
            source = "node"
        elif owner == self.flow_node:
            source = "flow"
        else:
            source = "default"
        return text_, source

    def parts_of(self, node: str) -> list[dict]:
        self.node_kind(node)
        rows = []
        for spec in self._specs:
            effective, source = self._given(node, spec)
            stored = po.get(self.flow_type, node, spec["key"])
            inherited = (po.get(self.flow_type, self.flow_node, spec["key"])
                         if source == "flow" else None)
            rows.append({
                "key": spec["key"], "label": spec["label"], "kind": spec["kind"],
                "scope": spec["scope"], "runtime": True, "field": "",
                "shared": bool(spec.get("shared", True)),
                "placeholders": [], "optional": [],
                "choices": list(spec.get("choices", ())),
                "max_chars": spec.get("max_chars", 4000),
                "hint": spec["hint"],
                "default": spec["default"], "default_chars": len(spec["default"]),
                "override": stored,
                "inherited_from": self.flow_node if source == "flow" else "",
                "inherited_text": inherited if source == "flow" else "",
                "effective": effective, "source": source,
                "overridden": source != "default",
                # 留空/跟随到底落到哪儿，只有流程自己知道：不让页面写死 TAG_LLM_MODEL
                "follow_label": self.follow_label(spec["key"]),
            })
        return rows

    def follow_label(self, part: str) -> str:
        """「这一段留空 = 落到哪儿」的一句话说法（页面照着显示，不再自己拼）。

        两段落的落点不一样：模型名往下还有「专属设置项 → 默认大模型 → .env」，思考
        开关在没有专属键的流程里意味着**压根不发这个键**。混用一句会误导业务以为
        选了 follow 就等于关思考。
        """
        if part == MODEL_PART:
            return (f"跟随设置中心 {self.model_key}" if self.model_key
                    else "跟随设置中心 · 默认大模型")
        return (f"跟随设置中心 {self.thinking_key}" if self.thinking_key
                else "不发这个键（保持这一步原来的行为）")

    def default_text(self, node: str, part: str) -> str:
        self.node_kind(node)
        spec = self.spec_of(part)
        if spec is None:
            raise KeyError(f"{self.flow_type}:{node} 没有 {part} 段")
        return spec["default"]

    def node_model(self, node: str) -> str:
        """本节点/公共段配的模型名；空串 = 这两层都没表态。"""
        try:
            self.node_kind(node)
        except KeyError:
            return ""
        spec = self.spec_of(MODEL_PART)
        got, _ = self._given(node, spec)
        return (got or "").strip()

    def node_thinking(self, node: str) -> bool | None:
        """``None`` = follow，交给下面几层；这里刻意保三态，别把没表态压成 False。"""
        try:
            self.node_kind(node)
        except KeyError:
            return None
        spec = self.spec_of(THINKING_PART)
        got, _ = self._given(node, spec)
        v = (got or "").strip().lower()
        if v == "on":
            return True
        if v == "off":
            return False
        return None

    def _sources(self, node: str) -> dict[str, str]:
        try:
            return {r["key"]: r["source"] for r in self.parts_of(node)}
        except Exception:
            return {}

    def resolved_runtime(self, node: str) -> dict[str, Any]:
        """这个节点下一次调用会用哪一档（页面预览直接吃这个）。"""
        src = self._sources(node)
        return resolve_runtime(
            declared_model=self.node_model(node), model_source=src.get(MODEL_PART, ""),
            declared_thinking=self.node_thinking(node),
            thinking_source=src.get(THINKING_PART, ""),
            model_key=self.model_key, thinking_key=self.thinking_key, vl=self.vl)

    def llm_args(self, node: str) -> dict[str, Any]:
        """调用点用这一行：``await chat_completion(..., **cfg.llm_args("extract"))``。"""
        args = llm_args(self.resolved_runtime(node))
        if self.fallback_key:
            from common import settings

            args["fallback"] = settings.get_str(self.fallback_key).strip() or None
        return args

    # ---- 写：校验 ----------------------------------------------------------

    def validate(self, node: str, part: str, content: str) -> str:
        try:
            self.node_kind(node)
        except KeyError:
            raise po.PromptConfigError(f"没有这个节点：{node}") from None
        spec = self.spec_of(part)
        if spec is None:
            raise po.PromptConfigError(
                f"节点 {node} 没有「{part}」这一段，可改的是："
                + "、".join(s["key"] for s in self._specs))
        raw = (content or "").strip("\ufeff").strip()
        if spec["kind"] == "model":
            return check_model_name(raw, spec["label"], spec["max_chars"])
        choices = spec.get("choices", ())
        if raw not in choices:
            raise po.PromptConfigError(
                f"「{spec['label']}」只能写 {'、'.join(choices)} 里的一个，实为 {raw!r}")
        return raw

    # ---- 预览 --------------------------------------------------------------

    def preview(self, node: str, dialogue_text: str = "") -> dict[str, Any]:
        """这条流程的正文写在代码里、不开放分段，预览只报档位。"""
        try:
            self.node_kind(node)
        except KeyError:
            raise KeyError(node) from None
        return {
            "node": node, "kind": self.kind,
            "system": "", "user": "",
            "system_chars": 0, "user_chars": 0,
            "dialogue_chars": 0, "dim_defs_chars": 0,
            "sha1": "", "overridden": [],
            "runtime": self.resolved_runtime(node),
            "note": ("这个节点的提示词正文写在流程代码里、没有可改的分段；"
                     "这里只有模型档位。正文改动走「节点相关方法」那一页（改 .py + 重载）。"),
        }
