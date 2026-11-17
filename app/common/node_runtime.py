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

**声明了 ``request_tier`` 的流程多一层「本次请求带的档位」**，插在公共段和专属设置项
之间：宏视在报警请求里写 ``model_tier=high/mid/low`` 时，这一层把词换成对照表里的模型名。
它在本节点/公共段**之下**是刻意的 —— 编排台那一格是运维当场点名「这一调就发它」的手段，
排障时要能压住客户的选择；它又在钉死档 ``DASHSCOPE_VL_MODEL`` **之上**，因为那条链路用
哪一档是客户定的，我们这边把「没传档位时吃什么」留给配置。

思考开关有个坑：``follow``（没表态）对不同流程意味着不同的事。标签提取跟着设置中心
``TAG_LLM_THINKING``（默认关，实测同一个分组 prompt 开思考 12 秒变 92~137 秒、贵
3.5 倍）；别的流程没有这个专属键，``follow`` 就是**压根不发 ``enable_thinking`` 这个
键**，保持这些调用今天的行为 —— 不在接线这一步顺手改业务结果，要改请在页面上写明 off。
"""
from __future__ import annotations

import re
from typing import Any

from common import flow_params as fpr
from common import models
from common import prompt_overrides as po
from common import prompt_template as pt
from common import settings
from common.llm_client import (FALLBACK_MODEL, FALLBACK_VL_MODEL,
                               accepts_thinking_switch, default_model)

MODEL_PART = "model"
THINKING_PART = "thinking"

# 页面上「这一档是谁给的」的取值，和前端 FROM_LABEL 一一对应。
GIVEN_SOURCES = ("node", "flow")

_MODEL_NAME_RE = models.NAME_RE

# 宏视在报警请求里带的档位词 → 设置中心对照表里的那个键。
# 这里只有「词 → 键」这一件事，不含任何角色判断：三档谁跑实时链路、谁只做复核是客户
# 自己的选择（11-16 定的口径），表里三个名字默认值一样也不代表我们排了优先级。
TIER_KEYS = {"high": "TIER_HIGH_MODEL", "mid": "TIER_MID_MODEL", "low": "TIER_LOW_MODEL"}
TIER_CHOICES = tuple(TIER_KEYS)


def norm_tier(value: Any) -> str:
    """请求里的档位词归一（去空白、小写）；不是这三个词就回空串 = 这次没带档位。"""
    v = str(value or "").strip().lower()
    return v if v in TIER_KEYS else ""


def tier_model(tier: str) -> str:
    """档位词 → 设置中心那格配的模型名；不是这三个词才回空串（= 这次没带档位）。

    三格的默认名写在 SPEC 里，所以「这一格被清空」回的是默认名而不是空串 —— 客户点了
    高档，掉回高档该吃的名字，比往下掉进钉死档好：后者等于把客户点名的档静默换掉。
    """
    key = TIER_KEYS.get(norm_tier(tier))
    return settings.get_str(key).strip() if key else ""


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

def model_layers(declared: str, declared_source: str, flow_key: str = "",
                 *, vl: bool = False,
                 request_model: str = "") -> tuple[str, str]:
    """覆盖表没写模型名时往下落，返回 ``(能直接发出去的模型名, 来源标签)``。

    返回的一定是个名字，不留空串 —— 「这个模型认不认思考开关」要拿名字去判，拿空串
    判会认成「不认」，于是业务在页面上开了思考、程序却静默不发这个参数。

    来源必须一层一层报清楚：段级没配时下面还有两层设置中心（流程专属键、默认大模型），
    全报成「网关默认」等于把页面上那两行藏起来，业务只会觉得「设了没效果」。

    ``vl=True`` 是视觉档位（识别流程）走的另一条底：跳过「默认大模型」那一层。

    ``request_model`` 是本次请求带的档位换出来的名字（:func:`tier_model`）。空串 = 这条
    流程不接档位、或这次没带、或对照表是空的，三种情形都不影响下面的回落。
    """
    if declared and declared_source in GIVEN_SOURCES:
        return declared.strip(), declared_source
    if request_model:
        return request_model, "request"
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
                    vl: bool = False, tier: str = "") -> dict[str, Any]:
    """把「覆盖表读出来的两段」补成一次调用的完整档位描述。

    ``model_from_key`` / ``thinking_from_key`` 在来源是「流程专属设置项」或「.env 的
    那个专属键」时非空：页面上那句「思考 关 · 来自 设置中心」必须说出**是哪个键**，
    否则标签提取的 ``TAG_LLM_THINKING`` 会被显示成「标签提取模型」那一档（两个键同名
    一族，看着像同一件事）。``model_from == "env"`` 有两种：专属键写在 .env（识别流程
    常态），或专属键两处都空、落到 ``DASHSCOPE_MODEL`` 的 .env —— 现读一次分清是哪个，
    否则回落链上明明写着 ``.env DASHSCOPE_VL_MODEL``，页面上却说成 DASHSCOPE_MODEL。

    ``tier`` 是本次请求带的档位词（high/mid/low）；只有声明 ``request_tier`` 的流程会传，
    别的流程传了也只是多算一次字典查表。来源标成 ``request`` 并把对照表的键一起回，
    页面上才说得出「这一调用的是高档，因为设置中心 TIER_HIGH_MODEL 写着它」。
    """
    request_model = tier_model(tier) if tier else ""
    model, model_from = model_layers(declared_model, model_source, model_key,
                                     vl=vl, request_model=request_model)
    thinking, thinking_from = thinking_layers(
        declared_thinking, thinking_source, model, thinking_key)
    key = ""
    if model_from == "settings":
        key = model_key
    elif model_from == "request":
        key = TIER_KEYS.get(norm_tier(tier), "")
    elif model_from == "env":
        if model_key and settings.raw_value(model_key)[1] == "env":
            key = model_key
        else:
            key = "DASHSCOPE_MODEL"
    return {"model": model, "model_from": model_from,
            "model_from_key": key, "tier": norm_tier(tier),
            "thinking": thinking, "thinking_from": thinking_from,
            "thinking_from_key": thinking_key if thinking_from == "settings" else ""}


def llm_args(runtime: dict[str, Any]) -> dict[str, Any]:
    """解析结果 → 直接 splat 进 ``chat_completion`` / ``chat_with_retry`` 的关键字。"""
    return {"model": runtime["model"], "enable_thinking": runtime["thinking"]}


def _sha1(system: str, user: str) -> str:
    """一次调用的正文指纹：``sha1(system + NUL + user)`` 前 12 位，和标签提取同一算法。

    两条链路共用一把尺，「哪一版提示词跑出来的」才不会被算成两种数字。
    """
    import hashlib

    return hashlib.sha1((system + "\x00" + user).encode("utf-8")).hexdigest()[:12]


# ---------------------------------------------------------------------------
# 二、声明器：一条流程的「有哪些格子」
# ---------------------------------------------------------------------------
#
# 用法一（只有运行参数、正文不开放分段）::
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
# 用法二（正文也分段 —— AI 值守两条链路）：多传 ``text_parts``，形状是
# ``{节点名: [段规格]}``，段规格由这条流程自己的正文模块给出（``common/alarm_prompts``），
# 外加一个 ``body_preview(node, 样例文本) -> (system, user)``：预览要拼的是真正文，
# 只有流程自己知道往槽位里填什么。
#
# 函数名必须凑齐上面那几个：``api/flow_config.py`` 只按约定名字找，凑不齐就在接口层报
# 「接口对不上」，而不是在页面上渲染出一半能改一半不能改的清单。
#
# 为什么正文段也塞进这一个声明器，而不是另写一份 ``BodyNodes``：一次调用同时有「正文
# 怎么改」和「打哪个模型」两件事，两套清单意味着接口、页面、拆解层都要问两遍「这条流程
# 有几个结点」，而这两处答案早晚会分叉。

_DEFAULT_MODEL_HINT = (
    "留空 = 用设置中心的「默认大模型」（再往下才是 .env 与代码兜底）。"
    "这里填的名字只影响本节点这一次调用，别的路径照旧。")
_DEFAULT_THINKING_HINT = (
    "follow = 不发 enable_thinking 这个键，保持这一调用今天的行为。只有 qwen3.x "
    "这一代认这个参数；要「明确关思考」选 off，实测开思考慢 8~20 倍、贵 3.5 倍。")

#: 正文里的一处程序槽位（``{scenes}``）。形状和标签提取那份一致；业务预设变量
#: ``{门店名}`` 是另一对花括号、另一套校验（见 ``flow_params.VAR_REF_RE``）。
_SLOT_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")


def validate_body(flow_type: str, spec: dict[str, Any], content: str) -> str:
    """正文段的写入校验：长度、必填槽位、未知变量、落单花括号（当场试渲染一遍）。

    这里拦的都是「存进去要等跑一次真实调用才看出来」的错：少一个 ``{scenes}`` 等于这条
    流程从此不吃设置中心的清单，多一个没定义的 ``{门店名}`` 等于模型看见一串花括号。真跑
    一次要等网关回话、花几毛钱，而这几条用一次字符串检查就能挡住。

    **槽位不许展开成文字**，也没有「勾一下字面化」的出口 —— 和标签提取整份模板那两框
    不一样。那里的字面化是「我知道自己不跟随公共段了」，同一份事实少一处联动；这两条链路
    的 ``{scenes}``/``{events}`` 填的是宏视定义的能力边界（文档 3.3.2.1），抄进正文等于
    这条流程和清单各说各话，而清单是会改的。要换取值范围请改设置中心，那里才是一个地方说话。
    """
    raw = (content or "").strip("\ufeff")
    label = spec["label"]
    if not raw:
        if spec.get("whole"):
            raise po.PromptConfigError(
                f"「{label}」是那条消息的整份正文，不能清空 —— 清空了这一次调用就没有 system 了")
        return ""
    if len(raw) > spec.get("max_chars", 4000):
        raise po.PromptConfigError(
            f"「{label}」{len(raw)} 字，超过上限 {spec['max_chars']} 字；"
            "正文越长遵循度越差，要加内容请先想清楚哪一句可以删")
    need = set(spec.get("placeholders", ()))
    optional = set(spec.get("optional", ()))
    vars_ = set(fpr.prompt_names(flow_type))
    if spec["kind"] != "template":
        # 文本段不过 format，字面花括号是合法的（输出契约里那段 JSON 例子就是）；但形状
        # 像「打了个不存在的变量」那种要拦：拼错一个字替换就是空操作，模型原样看见花括号，
        # 结果照样返回、只是少那块内容 —— 这种静默比当场报错难查。
        unknown = sorted(set(fpr.VAR_REF_RE.findall(raw)) - vars_ - need - optional)
        for name in unknown:
            raise po.PromptConfigError(
                f"「{label}」里写了 {{{name}}}，但参数页上没有这个变量。"
                "要么先在「参数」页签建它，要么把这两个花括号去掉 —— "
                f"留着的话模型收到的就是字面的 {{{name}}}，而不是它的值。")
        return raw
    got = _SLOT_RE.findall(raw)
    missing = sorted((need - optional) - set(got))
    if missing:
        raise po.PromptConfigError(
            f"「{label}」里必须保留 {'、'.join(missing)}：程序要往里填设置中心的那几份清单。"
            "把它展开成固定文字，这条流程以后就不再跟着清单走了 —— 要改取值范围请改设置中心"
            "（ALARM_SCENES / ALARM_EVENTS / ALARM_UNSUPPORTED）")
    for name in sorted(need | optional):
        if got.count(name) > 1:
            raise po.PromptConfigError(
                f"占位符 {name} 在这段里出现了 {got.count(name)} 次，只能出现一次")
    unknown = sorted(set(fpr.VAR_REF_RE.findall(raw)) - need - optional - vars_)
    for name in unknown:
        raise po.PromptConfigError(
            f"不认识占位符 {name}，这段能用的程序占位符是："
            + "、".join(sorted(need | optional))
            + ("；流程变量有：" + "、".join(sorted(vars_)) if vars_ else
               "；这条流程还没有流程变量，可以在「参数」页签建一个"))
    # 试渲染按真实顺序走一遍：先填变量、再走 format。少这一步，「模板里写了个没转义的
    # 花括号」要等到跑任务时才炸，那时已经付过一次模型钱。
    probe = raw
    for name in vars_:
        probe = probe.replace("{" + name + "}", "")
    try:
        probe.format(**{k: "" for k in need | optional})
    except (IndexError, KeyError, ValueError) as exc:
        raise po.PromptConfigError(
            f"模板里有落单的花括号，要输出字面花括号请写成两个：{exc}") from None
    return raw


class RuntimeNodes:
    """一条流程的段落清单：模型档位（每个结点都有）+ 正文段（声明了才给）。"""

    def __init__(self, flow_type: str, items: list[dict], *, kind: str = "llm",
                 flow_label: str = "这条流程所有模型调用的公共档",
                 flow_desc: str = "改这里等于一次改到下面所有节点；节点自己写过覆盖以节点为准。",
                 applies_label: str = "本流程所有模型调用",
                 model_key: str = "", thinking_key: str = "",
                 model_hint: str = _DEFAULT_MODEL_HINT,
                 runtime_note: str = "",
                 thinking_hint: str = _DEFAULT_THINKING_HINT,
                 fallback_key: str = "",
                 request_tier: bool = False,
                 text_parts: dict[str, list[dict]] | None = None,
                 body_preview=None) -> None:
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
        # 这条流程接不接「调用方在请求里点名的档位」（model_tier=high/mid/low）。
        # 只有宏视那条链路接：档位是它在接口报文里写的词，不是页面上能配的东西，
        # 所以它只进回落链和运行时解析，不进覆盖表的校验。
        self.request_tier = request_tier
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
        # 正文段挂在结点名下，档位挂不挂公共段是另一件事：一个结点的正文就是它这一次
        # 调用的那条消息，两段正文（意图理解 / 时间澄清）本来就不同一句话，没有
        # 「改一处管两步」的公共档。声明错了要在 import 当场炸，不该留到页面渲染一半。
        self._text = {n: list(rows) for n, rows in (text_parts or {}).items()}
        orphan = sorted(set(self._text) - set(self._by_node))
        if orphan:
            raise ValueError(f"正文段声明在没有这个结点上：{'、'.join(orphan)}")
        for n, rows in self._text.items():
            keys = [r["key"] for r in rows]
            dup = sorted({k for k in keys if keys.count(k) > 1})
            clash = sorted(set(keys) & {s["key"] for s in self._specs})
            bad = sorted({r["kind"] for r in rows} - {"text", "template"})
            if dup or clash or bad:
                raise ValueError(
                    f"结点 {n} 的正文段声明有问题："
                    + (f"段名重复 {dup}；" if dup else "")
                    + (f"和档位段撞名 {clash}；" if clash else "")
                    + (f"认不出的段类型 {bad}；" if bad else ""))
        self._body_preview = body_preview

    # ---- 清单 ------------------------------------------------------------

    def body_specs(self, node: str) -> list[dict]:
        """这个结点的正文段清单（没声明就空，页面按这个决定给不给正文那一栏）。"""
        return self._text.get(node, [])

    def body_spec(self, node: str, part: str) -> dict | None:
        for sp in self._text.get(node, ()):
            if sp["key"] == part:
                return sp
        return None

    def reserved_placeholder_names(self) -> tuple[str, ...]:
        """程序要往里填内容的槽位名 —— 参数页不许用这些名字建变量。

        变量和槽位用的是同一对花括号，撞名的后果是「业务建了个叫 scenes 的变量，正文里
        {scenes} 先被变量吃掉，设置中心那份清单从此进不了提示词」，而且每一遍都跑得通、
        看不出少了东西。
        """
        out: list[str] = []
        for rows in self._text.values():
            for sp in rows:
                out.extend(sp.get("placeholders", ()))
                out.extend(sp.get("optional", ()))
        return tuple(dict.fromkeys(out))

    def param_references(self, name: str) -> list[dict]:
        """哪些正文段里写着 ``{name}`` —— 删变量前的反查，也是参数页上的「引用 N 处」。

        吃生效原文而不是代码默认：被覆盖掉的旧文字已经不参与渲染，拿它算引用会把
        「早就不用了」报成「还在用」，业务就删不掉这个变量了。档位两段不算引用 ——
        它们是运行参数，从来没被变量替换过。
        """
        tok = "{" + name + "}"
        out: list[dict] = []
        labels = {n["node"]: n["label"] for n in self.nodes()}
        for node in self._text:
            for sp in self.body_specs(node):
                if tok in self._body_effective(node, sp):
                    out.append({"node": node, "node_label": labels.get(node, node),
                                "part": sp["key"], "part_label": sp["label"]})
        return out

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
        if self.request_tier:
            steps.append("本次请求的 model_tier（high/mid/low → 设置中心三档对照表）")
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

    def _body_effective(self, node: str, spec: dict) -> str:
        """这一格现在生效的**原文**（变量和槽位都还没填）：节点 > 代码默认。"""
        stored = po.get(self.flow_type, node, spec["key"])
        return spec["default"] if stored is None else stored

    def _body_row(self, node: str, spec: dict) -> dict[str, Any]:
        """正文段那一行的形状 —— 和标签提取 ``_part_row`` 同一套键，页面只认这一套。"""
        default = spec["default"]
        stored = po.get(self.flow_type, node, spec["key"])
        effective = self._body_effective(node, spec)
        return {
            "key": spec["key"], "label": spec["label"], "kind": spec["kind"],
            "scope": spec.get("scope", "system"),
            # 整份正文：这一框就是那条消息的全部文字，槽位是程序要往里填的内容；
            # 页面按这个标记渲染成大框，别的段还是小框。
            "whole": bool(spec.get("whole")),
            "slots": list(spec.get("placeholders", ())) + list(spec.get("optional", ())),
            # 默认正文里有、这份正文里没有的槽位 = 已被展开成固定文字。校验拦住了这种
            # 写法，这里仍然算：手工往覆盖表里塞一行绕过校验时，页面上要说得出来。
            "detached": (pt.dropped(effective, default)
                         if spec.get("whole") and spec["kind"] == "template" else []),
            "runtime": False, "field": "", "follow_label": "",
            "shared": bool(spec.get("shared", False)),
            "placeholders": list(spec.get("placeholders", ())),
            "optional": list(spec.get("optional", ())),
            "choices": [],
            "max_chars": spec.get("max_chars", 4000),
            "hint": spec.get("hint", ""),
            "default": default, "default_chars": len(default),
            "override": stored,
            "inherited_from": "", "inherited_text": "",
            "effective": effective,
            "source": "node" if stored is not None else "default",
            "overridden": stored is not None,
        }

    def parts_of(self, node: str) -> list[dict]:
        self.node_kind(node)
        rows = [self._body_row(node, spec) for spec in self._text.get(node, ())]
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
            if self.request_tier:
                # 这一层是请求报文里的词，页面上改不了，但它是留空之后真正的第一落点，
                # 不说的话业务会以为「没填就吃 DASHSCOPE_VL_MODEL」，而客户带档位时根本不是。
                return "跟随本次请求带的 model_tier（没带才落到下面的档）"
            return (f"跟随设置中心 {self.model_key}" if self.model_key
                    else "跟随设置中心 · 默认大模型")
        return (f"跟随设置中心 {self.thinking_key}" if self.thinking_key
                else "不发这个键（保持这一步原来的行为）")

    def default_text(self, node: str, part: str) -> str:
        self.node_kind(node)
        body = self.body_spec(node, part)
        if body is not None:
            return body["default"]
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

    def resolved_runtime(self, node: str, *, tier: str = "") -> dict[str, Any]:
        """这个节点下一次调用会用哪一档（页面预览直接吃这个）。

        ``tier`` 是**某一次请求**带的档位词：页面预览不传（那屏说的是「不带档位时吃什么」），
        调用点传（那一次真花的是客户点名的那一档）。
        """
        src = self._sources(node)
        return resolve_runtime(
            declared_model=self.node_model(node), model_source=src.get(MODEL_PART, ""),
            declared_thinking=self.node_thinking(node),
            thinking_source=src.get(THINKING_PART, ""),
            model_key=self.model_key, thinking_key=self.thinking_key,
            vl=self.vl, tier=tier if self.request_tier else "")

    def llm_args(self, node: str, *, tier: str = "") -> dict[str, Any]:
        """调用点用这一行：``await chat_completion(..., **cfg.llm_args("extract"))``。"""
        args = llm_args(self.resolved_runtime(node, tier=tier))
        if self.fallback_key:
            from common import settings

            args["fallback"] = settings.get_str(self.fallback_key).strip() or None
        return args

    # ---- 写：校验 ----------------------------------------------------------

    def validate(self, node: str, part: str, content: str, *,
                 materialize: bool = False) -> str:
        """一次覆盖 → 要落库的文本；不合法抛 ``PromptConfigError``。

        ``materialize`` 在这一层**不起作用**：这两条链路的槽位填的是宏视定义的能力边界
        清单，展开成固定文字等于和设置中心分家，所以不给「勾一下就行」的出口（理由写在
        :func:`validate_body`）。留着这个形参是因为接口和拆解层都按
        ``validate(node, part, content, materialize=…)`` 调用，签名不该按流程分叉。
        """
        try:
            self.node_kind(node)
        except KeyError:
            raise po.PromptConfigError(f"没有这个节点：{node}") from None
        body = self.body_spec(node, part)
        if body is not None:
            return validate_body(self.flow_type, body, content)
        spec = self.spec_of(part)
        if spec is None:
            raise po.PromptConfigError(
                f"节点 {node} 没有「{part}」这一段，可改的是："
                + "、".join(s["key"] for s in self.body_specs(node) + self._specs))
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
        """这个结点下一次调用会发出去的两条消息。

        声明了正文段的流程才有正文可拼，拼这件事交给 ``body_preview`` —— 只有流程自己知道
        往 ``{scenes}``、``{draft}`` 里填什么。没声明的仍回原来那份「这里只有档位」，
        那句话对文本质检、工牌质检这些流程到今天还是事实。
        """
        try:
            self.node_kind(node)
        except KeyError:
            raise KeyError(node) from None
        bodies = [r for r in self.parts_of(node) if not r["runtime"]]
        if bodies and callable(self._body_preview):
            system, user = self._body_preview(node, dialogue_text)
            return {
                "node": node, "kind": self.kind,
                "system": system, "user": user,
                "system_chars": len(system), "user_chars": len(user),
                "dialogue_chars": len(dialogue_text or ""), "dim_defs_chars": 0,
                "sha1": _sha1(system, user),
                "overridden": [{"part": r["key"], "label": r["label"],
                                "from": node, "chars": len(r["override"] or "")}
                               for r in bodies if r["overridden"]],
                "detached": [{"node": node, "part": r["key"], "label": r["label"],
                              "slots": list(r["detached"]), "source": r["source"]}
                             for r in bodies if r.get("whole") and r.get("detached")],
                "runtime": self.resolved_runtime(node),
                "note": ("预览按当前生效正文拼出这一次调用的两条消息；图片本身、"
                         "区域裁剪这些数据不在文字里。样例文本进的是用户消息那个槽位。"),
            }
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
