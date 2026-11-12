# -*- coding: utf-8 -*-
"""标签提取的提示词段落清单 —— 页面上能改什么、改完算不算数，全看这一个文件。

拆成流程之后，「让模型少犯格式错」的手段从 prompt 挪到了代码：红线照样写，但
值域、条数、同义词这些由 ``repair_items`` 判定。所以**业务侧改配置必须同时改到
两遍**才算数 —— 只改了 prompt，校验器还按旧值域判，模型给出的新值会被程序判成
非法并丢掉，看起来就是「我明明加了，它非说不符合取值范围」。这一层存在的意义就是
不让业务改第二遍：段落与字段都只有一个来源，prompt 渲染和校验器读的是同一份。

三段分工：

* **整份模板段**（``system_template`` / ``user_scaffold``）：一框 = 模型收到的一条消息
  的全部正文，节与节的顺序、小标题、加一节都在这一框里改。框里那些 ``{persona}``
  ``{dim_defs}`` 是程序填内容的槽位，名字由下面的块清单声明，写了不认识的存不进去。
  默认模板不是手写的一份副本，而是从 ``SYSTEM_MESSAGES`` 那份块清单机械推导出来的：
  **没存过任何一个字时，拼装结果和改造前逐字节相同**（由单测和探针钉住）。
* **文本段**（角色 / 红线 / 输出契约 / 追问模板 / 标签说明）：整段替换，没写的段继续
  用代码默认值；``extract.*`` 这种段级覆盖一次改到所有提取分组。整份模板里把某个槽位
  换成自己写的文字（保存时要勾一次确认）之后，那几块就不再跟随这些公共段。
* **结构化段**（值域 / 条数上限 / 单多选 / 同义词 / 颜色档 / 兜底值）：按字段解析，
  存的是文本、读出来是数据，和 ``dimensions.py`` 的代码默认值合并成「生效维度」。

节点命名沿用引擎里的步骤名（``extract_base``、``summary_rival``），维度用
``dim:1672``，段级用 ``extract.*``；编排台点哪个节点就改哪个节点，不用记别名。
"""
from __future__ import annotations

import hashlib
import re
from typing import Any

from common import flow_params as fpr
from common import models as md
from common import prompt_overrides as po
from common import prompt_template as pt
from common.tag_pipeline import REMARK_MAX_CHARS, SUPPORTING_REFS_MAX

from .dimensions import (
    DIMENSIONS,
    GROUPS,
    MISSING_VALUE,
    SUMMARY_TAGS,
    checklist_ids,
    dim,
    group_dim_ids,
    has_dim,
    is_closed,
    self_check,
    summary_node,
)

FLOW_TYPE = "tag_extract"

# 兼容旧引用（scripts/ab_tag_extract.py 与单测按这张表点名）：步骤名的真正来源是
# 每条标签自己的 ``fn`` 字段，这里只是把它倒过来列一份，流程内部不再读这张表。
SUMMARY_STEP_NAMES = {t["key"]: t["fn"] for t in SUMMARY_TAGS}

# ---------------------------------------------------------------------------
# 一、默认文本（原 rules.py 里的字面量搬到这里，成为唯一来源）
# ---------------------------------------------------------------------------

EXTRACT_PERSONA = (
    "你是绝对客观的文本分析机器，任务是从销售对话里按给定维度提取信息。"
    "不预演、不联想、不用常识补全，只输出规定结构的 JSON。"
)

RED_LINES = (
    "【红线】以下三条是硬性要求，违反任何一条等于这次输出作废：\n"
    "A. 严禁逻辑映射：置换≠贷款、问价格≠有预算、问某颜色≠意向该颜色、"
    "只说「上公户/上公司牌」≠公司审批。有歧义、或要你补一步推理才得出的，一律填「未提及」。\n"
    "B. 只认客户：证据必须来自标「客户」的句子。员工的话只当背景；"
    "员工陈述「客户看过/试过的动作」可以采信，员工的推销话术不得当成客户的意向。\n"
    "C. 照取值要求原样输出：取值必须落在该维度写明的范围内；"
    "多选维度每个值单独一个对象，严禁写成「价格,空间」这种合并值；"
    "单值维度只给一个对象；没提到就 value 填「未提及」、is_match 填 true、refs 填 []。"
)

UNMARKED_SPEAKERS = "【注意】本文未标注说话人，把提问的一方当作客户。"

OUTPUT_SHAPE = (
    "只输出一个 JSON 对象，不要代码块、不要解释、不要思维链：\n"
    '{"items": [{"id": "维度编号", "value": "取值", "is_match": true, '
    '"remarks": "一句话结论", "refs": [最能佐证的一句编号], '
    '"supporting_refs": [其余编号]}]}\n'
    "refs 里填对话每行开头的 [数字]，照抄编号即可，不要复述原文 —— 原文由程序回填。\n"
    "remarks 只挑重点，一句话讲清「判成什么、凭哪一点」，"
    f"不超过 {REMARK_MAX_CHARS} 字。"
    "不要复述对话（原文另有字段给）、不要写推演过程、这句话里不要夹 [编号]，"
    "证据一律走 refs。\n"
    "取值是「未提及」时 remarks 就直说没提到，不要论证为什么没提到 —— "
    "没提到就是没提到，不需要拿别的句子来证明。\n"
    f"refs 只放一个编号：从这些句子里挑最直接证明这个取值的那一句，业务看的就是这一句。"
    f"确实还要别的句子撑着，把编号写进 supporting_refs（最多 {SUPPORTING_REFS_MAX} 个），"
    "不需要就不写这个字段。\n"
    "没有证据就 refs 填 []。"
)

EXTRACT_USER_SCAFFOLD = (
    # 对话放最前面是刻意的：各分组的 system 段与这段对话完全相同，模型侧的隐式
    # 缓存按公共前缀命中（实测对话占单次输入 87~93%）。放在末尾 = 每次都是新前缀，
    # 那 1.2 万 token 就老老实实付每一组一遍原价。
    "【销售对话】\n{dialogue}\n\n"
    "要提取的维度编号：{ids}\n\n"
    "【维度定义】\n{dim_defs}\n"
)

RETRY_HINT = (
    "【上一次输出不合格】\n{why}\n"
    "这次只输出上面「要提取的维度编号」那几项，逐项按取值要求改对。\n"
)

SUMMARY_PERSONA = (
    "你是销售对话的总结助手。根据给定的「已提取维度取值」写出这个标签的总结句。"
)

SUMMARY_REQUIREMENTS = (
    "要求：2~4 句、连贯；只能说下面清单里出现过的取值和数字 —— 清单里没有的具体金额、"
    "车型、颜色、动作、品牌，一个字都不要补。相关维度全是「未提及」时 value 给空字符串、"
    "is_match 给 false，不要编。总结句是给业务读的通顺文字：不要标证据编号、不要贴对话原话，"
    "依据看 detailed_extraction 那一份结果。"
)

SUMMARY_OUTPUT_SHAPE = (
    "只输出一个 JSON 对象："
    '{"value": "总结句", "remarks": "一句话说明"}，不要代码块和多余文字。\n'
    f"remarks 只挑重点，不超过 {REMARK_MAX_CHARS} 字，说清这个标签判成了什么 "
    "—— 不要复述总结句、不要写推演过程。\n"
    "相关维度全是「未提及」时 remarks 就直说没提到，不要论证为什么没提到 —— "
    "没提到就是没提到，不需要引原话来证明一件事没发生。"
)

SUMMARY_USER_SCAFFOLD = (
    # 默认不带对话原文。每个总结调用各带一份 1.5 万字，实测是整条链路一半的输入 token，
    # 而 {facts} 只有已校验的取值 —— 七次调用加起来实测 498 字。带回去就在页面上把
    # {dialogue} 写回这一段（占位符声明成可选就是留给这个的）。
    # 取值以外的东西不进这份清单：提取时写的 remarks 是模型的判断句，实测会和取值打架
    # （一条冒出「全程深度参与试驾」，而体验动作那维的取值里没试驾），给它开第二条入口
    # 就等于把业务置疑的「总结和提取对不上」重新引回来。
    "标签名称：{name}\n"
    "这个标签要讲什么：{desc}\n\n"
    "【已提取维度取值】\n{facts}\n"
)

# ---------------------------------------------------------------------------
# 一·五、整份模板：一条 system 消息由哪几块、按什么顺序拼
# ---------------------------------------------------------------------------
# 这份清单是**唯一**的顺序事实。原来 rules.py 里那段 blocks 列表既是顺序又是拼装逻辑，
# 现在把它提到这里，同一份声明喂两条路：
#
# * 没人存过整份模板 → 按顺序取值、跳过空块、用 sep 连接（和改造前逐字节相同）；
# * 存过 → 把 ``{槽位}`` 渲染成模板，块文本作为槽位值填进去，业务想加一节、调顺序、
#   删掉一块都在页面上做，不用回来改代码。
#
# ``conditional`` 的块（无说话人提示、缺项追问）不占模板里的分隔符：它的值由取值方
# 连着分隔符一起给（不适用时是空串），所以空的时候得到 ``{a}\n\n{b}``、非空时得到
# ``{a}\n\n{cond}\n\n{b}``，与「跳过空块再 join」完全一致。
SYSTEM_TEMPLATE_KEY = "system_template"

SYSTEM_MESSAGES: dict[str, dict] = {
    "extract": {
        "sep": "\n\n", "tail": "",
        "blocks": [
            {"slot": "persona", "part": "persona"},
            {"slot": "red_lines", "part": "red_lines"},
            {"slot": "unmarked_speakers", "part": "unmarked_speakers",
             "conditional": True},
            {"slot": "output_shape", "part": "output_shape"},
        ],
    },
    "summary": {
        "sep": "\n", "tail": "\n",
        "blocks": [
            {"slot": "persona", "part": "persona"},
            {"slot": "requirements", "part": "requirements"},
            {"slot": "output_shape", "part": "output_shape"},
        ],
    },
}


def _msg(node: str) -> dict:
    return SYSTEM_MESSAGES[node_kind(node)]


def system_slots(kind: str) -> list[str]:
    return [b["slot"] for b in SYSTEM_MESSAGES[kind]["blocks"]]


def system_default_template(node: str) -> str:
    """默认整份模板：从块清单机械推导，不手写。手写的那份和拼装对不上时，
    页面上显示的和真打进模型的就成了两件事。"""
    m = _msg(node)
    return pt.derive(m["blocks"], sep=m["sep"], tail=m["tail"])


def system_texts(node: str, *, skip: tuple[str, ...] = ()) -> list[str]:
    """按声明顺序取每块的生效文本（变量已填）。

    ``skip`` 是这次用不上的**槽位名**：无说话人提示只在转写认不出「客户：/员工：」时
    出现，而这件事只有调用方知道，所以由调用方点名。被 skip 的块当空块处理。
    """
    return ["" if b["slot"] in skip else text(node, b["part"], default_text(node, b["part"]))
            for b in _msg(node)["blocks"]]


def system_slot_values(node: str, *, skip: tuple[str, ...] = ()) -> dict[str, str]:
    """整份模板的槽位取值。条件块把分隔符带在值里，普通块的文本是裸文本。"""
    m = _msg(node)
    out: dict[str, str] = {}
    for b, val in zip(m["blocks"], system_texts(node, skip=skip)):
        out[b["slot"]] = ((m["sep"] + val) if val else "") if b.get("conditional") else val
    return out


def assemble_system(node: str, *, skip: tuple[str, ...] = ()) -> str:
    """逐段拼装那条路：跳过空块、用分隔符连接、补上尾部 —— 改造前的行为。"""
    m = _msg(node)
    return m["sep"].join(v for v in system_texts(node, skip=skip) if v) + m["tail"]


def effective_system_template(node: str) -> str | None:
    """这条流程给这个结点存过整份模板吗；没存过回 None = 走逐段拼装。

    空串在本层是一次真实覆盖，但模板段不允许清空（清空了程序不知道往哪儿填），
    所以「存过」和「有内容」在这里是同一件事，不必为空的模板设计第二种行为。
    """
    kind = node_kind(node)
    spec = spec_of(kind, SYSTEM_TEMPLATE_KEY)
    got, src = po.resolve(FLOW_TYPE, node, SYSTEM_TEMPLATE_KEY, "",
                          chain_of(kind, node, spec or {}))
    return got if src != "default" else None


# ---------------------------------------------------------------------------
# 二、段落规格表：key 就是表里的 part 列
# ---------------------------------------------------------------------------
# kind: text=整段文本 / template=带占位符的模板 / lines=一行一个值 /
#       int=一个整数 / enum=几个候选里挑一个 / pairs=「写法=>规范值」一行一对
EXTRACT_PARTS: list[dict] = [
    {"key": SYSTEM_TEMPLATE_KEY, "label": "系统消息（整份）", "kind": "template",
     "scope": "system", "whole": True, "shared": True, "max_chars": 12000, "default": "",
     "placeholders": ("persona", "red_lines", "unmarked_speakers", "output_shape"),
     "optional": ("unmarked_speakers",),
     "hint": "这一框就是模型收到的 system 全文。{persona} {red_lines} {output_shape} 是程序"
             "填的块：加一节、调顺序都在这一框里做；要把某一块换成自己写的文字，删掉那个"
             "槽位、保存时勾一次确认，之后这一块就不再跟随公共段。没存过任何一个字时，"
             "程序按下面几块的原顺序拼，和改造前逐字节相同。"},
    {"key": "persona", "label": "角色设定", "kind": "text", "scope": "system",
     "default": EXTRACT_PERSONA, "max_chars": 1200,
     "hint": "只讲身份和「不许脑补」，业务规则写在红线和维度定义里，别放这儿。"},
    {"key": "red_lines", "label": "三条红线", "kind": "text", "scope": "system",
     "default": RED_LINES, "max_chars": 3000,
     "hint": f"{len(GROUPS)} 个分组共用这一段：改一次全组生效。里面的 A/B/C 三条和程序校验"
             "是两回事，删掉不影响校验器判定，只是不再告诉模型。"},
    {"key": "output_shape", "label": "输出契约", "kind": "text", "scope": "system",
     "default": OUTPUT_SHAPE, "max_chars": 2000,
     "hint": "改字段名要同步改 rules.py 的读取逻辑，这里只改给模型看的说明文字。"},
    {"key": "user_scaffold", "label": "用户消息（整份）", "kind": "template", "scope": "user",
     "whole": True, "id_slot": "dim_defs",
     "default": EXTRACT_USER_SCAFFOLD, "placeholders": ("ids", "dim_defs", "dialogue"),
     "optional": ("retry_hint",), "max_chars": 6000,
     "hint": f"这一框就是模型收到的 user 全文，三个占位符默认都要留且各出现一次："
             f"{{{{dialogue}}}} 对话、{{{{ids}}}} 本组要提取的维度编号、"
             f"{{{{dim_defs}}}} 程序按维度数据现拼的定义段（值域和校验器读同一份，"
             "所以改值域还是去「维度」那一栏）。"
             f"确实要把定义段改成自己的说法：保存时勾上「不再跟随公共段」，"
             "但这个结点管的那些维度编号得一个不少地写在正文里 —— "
             "少一个当场拒，因为那一维从此不存在，而模型照样返回、校验器照样过。\n"
             f"默认把 {{dialogue}} 放在最前面："
             f"{len(GROUPS)} 组的 system 段和这段对话完全相同，公共前缀越长，模型侧的隐式"
             "缓存越可能命中（实测对话占单次输入 87~93%）。挪回后面等于付 "
             f"{len(GROUPS)} 份原价。\n"
             "还可以写 {retry_hint}：那是上一轮不合格时追加的追问。不写就照旧出现在末尾，"
             "写了就按你放的位置插进去，程序不再重复追加。"},
    {"key": "retry_hint", "label": "缺项追问模板", "kind": "template", "scope": "user",
     "default": RETRY_HINT, "placeholders": ("why",), "max_chars": 1500,
     "hint": "第一轮缺项或取值不合格时追加的一段，{why} 里是程序记下的不合格原因。"},
    {"key": "unmarked_speakers", "label": "无说话人提示", "kind": "text", "scope": "system",
     "default": UNMARKED_SPEAKERS, "max_chars": 500,
     "hint": "只在转写里认不出「客户：/员工：」时才拼进 system，其余情况这段不出现。"},
    {"key": "model", "label": "本节点用哪个模型", "kind": "model", "scope": "runtime",
     "shared": True, "max_chars": md.MAX_NAME_CHARS, "default": "",
     "hint": "留空 = 用设置中心的 TAG_LLM_MODEL。实测同一份分组 prompt：qwen3.8-flash"
             " 关思考 20/21 维约 0.07 元，qwen-max 只交回 11/21 维（撞 8,192 输出上限）"
             "—— 那一次是 21 维清单，维度增减后这两个数只用来比模型、不用来看现在齐不齐。"
             f"公共段改一次管 {len(GROUPS)} 组，本节点写过覆盖以本节点为准。"},
    {"key": "thinking", "label": "本节点开不开思考", "kind": "enum", "scope": "runtime",
     "choices": ("follow", "off", "on"), "shared": True, "max_chars": 10, "default": "follow",
     "hint": "follow = 跟设置中心的 TAG_LLM_THINKING（默认关）。只有 qwen3.x 认这个参数；"
             "开思考实测多换回 1 个维度、贵 3.5 倍、单次 12 秒变 92~248 秒，"
             "超时会自动兜到 240 秒。"},
]

SUMMARY_PARTS: list[dict] = [
    {"key": SYSTEM_TEMPLATE_KEY, "label": "系统消息（整份）", "kind": "template",
     "scope": "system", "whole": True, "shared": True, "max_chars": 8000, "default": "",
     "placeholders": ("persona", "requirements", "output_shape"),
     "optional": (),
     "hint": "总结的 system 全文。{persona} {requirements} {output_shape} 三个槽位都由程序填："
             "想加一节、调顺序，在这框里直接改；想把某一块换成自己写的文字，删掉那个槽位、"
             "保存时勾一次确认，之后这一块就不再跟随公共段（每次任务的 quality 里留一行账）。"
             f"提取分组那一侧的整份模板在「{len(GROUPS)} 个提取分组的公共段」里，两边互不影响。"},
    {"key": "persona", "label": "角色设定", "kind": "text", "scope": "system",
     "default": SUMMARY_PERSONA, "max_chars": 1200,
     "hint": f"{len(SUMMARY_TAGS)} 个标签共用；输入已经是校验过的 "
             f"{len(checklist_ids())} 项取值，不是重读原文。"},
    {"key": "requirements", "label": "总结要求", "kind": "text", "scope": "system",
     "default": SUMMARY_REQUIREMENTS, "max_chars": 1500,
     "hint": "句数、要不要带依据、全未提及怎么给，都在这段。"},
    {"key": "output_shape", "label": "输出契约", "kind": "text", "scope": "system",
     "default": SUMMARY_OUTPUT_SHAPE, "max_chars": 2000,
     "hint": "字段名和 rules.repair_summary 读的那几个 key 对应。"},
    {"key": "user_scaffold", "label": "用户消息（整份）", "kind": "template", "scope": "user",
     "whole": True, "id_slot": "facts",
     "default": SUMMARY_USER_SCAFFOLD,
     "placeholders": ("name", "desc", "facts", "dialogue"),
     "optional": ("dialogue",), "max_chars": 6000,
     "hint": f"默认不写 {{dialogue}}：{len(SUMMARY_TAGS)} 个总结调用各带一份 1.5 万字对话，"
             f"实测占整条链路一半的输入 token，而它们判的是已校验的 "
             f"{len(checklist_ids())} 项取值。想让模型再核对一遍原文就把 {{dialogue}} 写回来"
             "（连同上面那行小标题），这一次改动会同时反映到计费上。\n"
             "{facts} 每行只有「编号 维度：取值」这一件事，证据编号和提取时的说明都不再进"
             "这一份 —— 说明是模型的判断句，实测会和取值自相矛盾，给它开第二条入口就等于把"
             "「总结和提取对不上」重新引回来。程序还会拿总结句去比对这份清单，说出清单里没有"
             "的数字或取值词就当场退回重写一次。想改这一口径去「总结要求」「输出契约」两段。\n"
             "{facts} 是程序按已校验的取值现填的：要换成自己写的文字，保存时勾一次确认，"
             "但这个标签涉及的维度编号得一个不少地留在正文里，少一个当场拒。"},
    {"key": "desc", "label": "这个标签讲什么", "kind": "text", "scope": "user",
     "default": "", "max_chars": 800, "shared": False,
     "hint": "每个标签各写各的，不参与段级继承。"},
    {"key": "model", "label": "本节点用哪个模型", "kind": "model", "scope": "runtime",
     "shared": True, "max_chars": md.MAX_NAME_CHARS, "default": "",
     "hint": "留空 = 用设置中心的 TAG_LLM_MODEL。总结是「把已判好的取值串成话」，"
             f"比提取更吃表述质量，可以让 {len(SUMMARY_TAGS)} 个标签走强一档、"
             f"{len(GROUPS)} 组提取留便宜档。"},
    {"key": "thinking", "label": "本节点开不开思考", "kind": "enum", "scope": "runtime",
     "choices": ("follow", "off", "on"), "shared": True, "max_chars": 10, "default": "follow",
     "hint": "follow = 跟设置中心的 TAG_LLM_THINKING（默认关）。只有 qwen3.x 认这个参数。"},
]

# 维度级结构化段：part 名 → dimensions.py 里的字段名
DIM_PARTS: list[dict] = [
    {"key": "spec", "label": "提取规则原文", "field": "spec", "kind": "text",
     "shared": False, "max_chars": 6000, "placeholders": ("值域",),
     "hint": "业务文档「维度值说明」那一整段，逐字照抄即可，程序不改写。"
             "正文里那串合法取值写 ``{值域}``，由「值域」那一格现场填进来（用 | 分隔）："
             "两处各抄一遍，改值域时就会只剩一半是新的。"},
    {"key": "mode", "label": "单值/多值", "field": "mode", "kind": "enum",
     "choices": ("single", "multi", "open"), "shared": False, "max_chars": 20,
     "hint": "single=只留 1 个对象；multi=闭集可多选、按条数上限裁；open=不校验值域、"
             "只按顿号分条。改了这里，校验器判「多给/超上限」的口径跟着变。"},
    {"key": "cap", "label": "条数上限", "field": "max", "kind": "int",
     "shared": False, "max_chars": 10,
     "hint": "只对多值生效，1~10；模型给超了程序按上限裁掉并记进 quality。"},
    {"key": "values", "label": "值域", "field": "values", "kind": "lines",
     "shared": False, "max_chars": 2000,
     "hint": "一行一个，也接受「A|B|C」写法。闭集维度必须包含「未提及」"
             "（声明了兜底值的除外），否则模型没提到时无处可填 —— "
             "这条不一致时 ``build_flow()`` 直接报错，不会等到跑任务才发现。"},
    {"key": "colors", "label": "可直接给的颜色", "field": "colors", "kind": "lines",
     "shared": False, "max_chars": 500,
     "hint": "只有「按颜色规则处理」的维度有这一段：这里列的颜色原样返回，"
             "其余必须写成「其他(颜色名)」。"},
    {"key": "aliases", "label": "同义词表", "field": "aliases", "kind": "pairs",
     "shared": False, "max_chars": 2000,
     "hint": "一行一对，写成「客户说法=>规范值」；规范值必须在值域里，"
             "不然归一完照样判不合格。"},
    {"key": "fallback", "label": "兜底值", "field": "fallback", "kind": "text",
     "shared": False, "max_chars": 40,
     "hint": "核对表补齐这一项时填什么；留空就是「未提及」。"},
]

PART_BY_KIND = {"extract": EXTRACT_PARTS, "summary": SUMMARY_PARTS, "dim": DIM_PARTS}

# 运行参数段留空时落到哪一层（给页面照着说，不在前端写死设置项名）
_FOLLOW_LABEL = {"model": "跟随设置中心 · 标签提取模型 TAG_LLM_MODEL",
                 "thinking": "跟随设置中心 · 标签提取思考模式 TAG_LLM_THINKING"}

# 维度结构化段在表里的 node 前缀，和步骤名区分开
DIM_NODE_PREFIX = "dim:"


def _specs(kind: str) -> list[dict]:
    return PART_BY_KIND[kind]


def spec_of(kind: str, part: str) -> dict | None:
    for s in _specs(kind):
        if s["key"] == part:
            return s
    return None


# ---------------------------------------------------------------------------
# 三、节点清单：给接口和页面列「哪些节点、哪些段可改」
# ---------------------------------------------------------------------------

def _extract_node(group: dict) -> str:
    return f"extract_{group['key']}"


def _summary_node(tag: dict) -> str:
    return summary_node(tag)


# 节点名清单每次现算，不在 import 时冻结成 frozenset：页面「能不能认得某个节点」
# 应该跟着数据走。冻结的话，新加的一个分组要等进程重启才在编排台里出现，而
# ``nodes()`` 已经把它列出来了 —— 列得出、点进去报「不认识这个节点」。
def _extract_nodes() -> frozenset[str]:
    return frozenset({_extract_node(g) for g in GROUPS} | {"extract.*"})


def _summary_nodes() -> frozenset[str]:
    return frozenset({_summary_node(t) for t in SUMMARY_TAGS} | {"summary.*"})


def _dim_nodes() -> frozenset[str]:
    return frozenset(DIM_NODE_PREFIX + d["id"] for d in DIMENSIONS)


def known_nodes() -> frozenset[str]:
    """当前数据下所有可配置节点名（自检和接口都从这里问，不另列一份清单）。"""
    return _extract_nodes() | _summary_nodes() | _dim_nodes()


def node_kind(node: str) -> str:
    """节点名 → 段规格的种类；认不出来就抛 ``KeyError``。

    这里刻意按白名单认而不是按前缀猜：``extract_nothere`` 这种写错的节点名要是能
    通过，页面保存时会成功、跑任务时却永远读不到 —— 报错点离写错点十万八千里。
    """
    if node in _dim_nodes():
        return "dim"
    if node in _extract_nodes():
        return "extract"
    if node in _summary_nodes():
        return "summary"
    raise KeyError(node)


def chain_of(kind: str, node: str, spec: dict) -> tuple[str, ...]:
    """段级继承链：只有声明 shared 的段才回落「<kind>.*」。"""
    if not spec.get("shared", True) or node.endswith(".*"):
        return ()
    return (f"{kind}.*",)


def dim_is_applicable(d: dict, spec: dict) -> bool:
    """这个维度该不该露出这一段。值域只对闭集维度有意义，颜色档只对颜色规则有意义。

    条数上限和兜底值一律露出：把单值改成多选之后要能马上设上限，不然改一处还得回来
    加一段。
    """
    key = spec["key"]
    if key == "values":
        return is_closed(d)
    if key == "colors":
        return d.get("rule") == "color"
    return True


def nodes() -> list[dict]:
    """全部可配置节点，按「段级 → 各分组 → 各标签 → 各维度」排。

    每一层的**个数**都从数据现算（``len(GROUPS)`` 这种），不写「六个」「七个」——
    加一个分组或标签时，页面上一句「改这里等于一次改到六组」要是还写着六，业务就会
    按六组的后果去评估一次七组的改动。

    ``applies_label`` 是给页面说的话：一段公共改动到底管多少下游，只有流程自己知道。
    前端以前靠 ``node.startsWith("extract")`` 猜「六个提取分组 / 七个总结标签」，别的
    流程接进来就会猜错，所以把这句话交回数据里。
    """
    extract_label = f"{len(GROUPS)} 个提取分组"
    summary_label = f"{len(SUMMARY_TAGS)} 个总结标签"
    out: list[dict] = [
        {"node": "extract.*", "kind": "extract", "label": f"{extract_label}的公共段",
         "desc": f"改这里等于一次改到 {len(GROUPS)} 组；分组自己有覆盖时以分组为准。",
         "applies_label": extract_label},
        {"node": "summary.*", "kind": "summary", "label": f"{summary_label}的公共段",
         "desc": "整份 system / 整份 user 两框，加上角色 / 要求 / 输出契约；标签说明是各标签自己的。",
         "applies_label": summary_label},
    ]
    for g in GROUPS:
        out.append({
            "node": _extract_node(g), "kind": "extract",
            "label": f"提取分组：{g['label']}", "desc": g["desc"],
            "dims": group_dim_ids(g["key"]),
            "applies_label": extract_label,
        })
    for t in SUMMARY_TAGS:
        out.append({
            "node": _summary_node(t), "kind": "summary",
            "label": f"总结标签：{t['name']}", "desc": t["desc"],
            "dims": t["dims"],
            "applies_label": summary_label,
        })
    for did in checklist_ids():
        d = dim(did)
        out.append({
            "node": DIM_NODE_PREFIX + did, "kind": "dim",
            "label": f"维度 {did}：{d['name']}", "desc": d.get("note", ""),
            "dims": [did],
            "applies_label": "本维度",
        })
    return out


def parts_of(node: str) -> list[dict]:
    """一个节点有哪些段，各自带默认文本、是否已被覆盖、来源。"""
    kind = node_kind(node)
    if kind == "dim":
        d = default_dim(_dim_id(node))
        rows = []
        for s in _specs("dim"):
            if not dim_is_applicable(d, s):
                continue
            rows.append(_part_row(node, kind, s, default_text(node, s["key"], d)))
        return rows
    rows = []
    for s in _specs(kind):
        if kind == "summary" and s["key"] == "desc":
            if node.endswith(".*"):
                continue          # 标签说明各写各的，没有公共段
            rows.append(_part_row(node, kind, s, _tag_by_node(node)["desc"]))
        else:
            # 默认值一律问 default_text：整份模板那段是推导出来的，直接读表里那个空串
            # 会把页面上的「原文」显示成空白，业务一看以为这条流程没正文。
            rows.append(_part_row(node, kind, s, default_text(node, s["key"])))
    return rows


def _part_row(node: str, kind: str, spec: dict, default: str) -> dict:
    stored = po.get(FLOW_TYPE, node, spec["key"])
    up = spec.get("shared", True) and not node.endswith(".*")
    inherited = po.get(FLOW_TYPE, f"{kind}.*", spec["key"]) if up else None
    source = "node" if stored is not None else ("flow" if inherited is not None else "default")
    effective = raw_text(node, spec["key"], default)
    return {
        "key": spec["key"],
        "label": spec["label"],
        "kind": spec["kind"],
        "scope": spec.get("scope", "field"),
        # 整份模板：这一框就是那条消息的全部正文，槽位是程序要往里填的内容。页面按这个
        # 标记把它渲染成大框，别的段还是小框。
        "whole": bool(spec.get("whole")),
        "slots": list(spec.get("placeholders", ())) + list(spec.get("optional", ())),
        # 默认模板里有、这份模板里没有的槽位 = 已被展开成文字（或删掉）。字面化以后
        # 改公共段不再管到这一块，这个账必须摆在框上，不然就是又一次「以为生效了」。
        "detached": (pt.dropped(effective, default) if spec.get("whole") else []),
        # 运行参数（模型名、思考开关）不进 prompt 正文，页面上要单独一栏，
        # 指纹里也不该把它算成「改过提示词」
        "runtime": spec.get("scope") == "runtime",
        # 「留空 / 跟随」到底落到哪一层，只有流程自己知道：别让页面写死 TAG_LLM_MODEL，
        # 别的流程没有这个专属设置项，跟着抄就成了假话。
        "follow_label": _FOLLOW_LABEL.get(spec["key"], ""),
        "field": spec.get("field", ""),
        "shared": bool(spec.get("shared", True)),
        "placeholders": list(spec.get("placeholders", ())),
        "optional": list(spec.get("optional", ())),
        "choices": list(spec.get("choices", ())),
        "max_chars": spec.get("max_chars", 4000),
        "hint": spec.get("hint", ""),
        "default": default,
        "default_chars": len(default),
        "override": stored,
        "inherited_from": f"{kind}.*" if stored is None and inherited is not None else "",
        "inherited_text": inherited if source == "flow" else "",
        "effective": effective,
        "source": source,
        "overridden": stored is not None or inherited is not None,
    }


# ---------------------------------------------------------------------------
# 四、读：默认文本 / 生效文本 / 生效维度
# ---------------------------------------------------------------------------

_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")


def _dim_id(node: str) -> str:
    did = node[len(DIM_NODE_PREFIX):]
    if not has_dim(did):
        raise KeyError(node)
    return did


def _tag_by_node(node: str) -> dict:
    for t in SUMMARY_TAGS:
        if _summary_node(t) == node:
            return t
    raise KeyError(node)


def default_text(node: str, part: str, d: dict | None = None) -> str:
    """代码默认值（不查覆盖）—— 页面上的「原文」和 diff 左边用它。"""
    kind = node_kind(node)
    spec = spec_of(kind, part)
    if spec is None:
        raise KeyError(f"{node}/{part}")
    if kind == "dim":
        d = d or default_dim(_dim_id(node))
        field = spec["field"]
        if field == "values":
            return "\n".join(d.get("values") or [])
        if field == "colors":
            return "\n".join(d.get("colors") or [])
        if field == "aliases":
            return "\n".join(f"{k}=>{v}" for k, v in (d.get("aliases") or {}).items())
        if field == "max":
            return "" if d.get("max") is None else str(d["max"])
        return str(d.get(field) or "")
    if kind == "summary" and part == "desc":
        return _tag_by_node(node)["desc"]
    if part == SYSTEM_TEMPLATE_KEY:
        # 整份模板的默认值是推导出来的，不是表里那个空串：表里手写一份默认模板，就等于
        # 把块顺序抄了第二遍，改一处漏一处。
        return system_default_template(node)
    return spec["default"]


def raw_text(node: str, part: str, default: str) -> str:
    """生效**原文**：节点 > 段级 > 代码默认。变量还没填。

    页面上的「当前生效」用这一份 —— 编辑框里要看得见 ``{品牌名}`` 本身，不然改完
    变量值以后，每段都显示成已填充，谁也不知道正文里到底引用了什么。
    """
    kind = node_kind(node)
    spec = spec_of(kind, part)
    chain = chain_of(kind, node, spec or {})
    got, _ = po.resolve(FLOW_TYPE, node, part, default, chain)
    return got


def substitute(got: str, params: dict[str, str]) -> str:
    """把 ``{变量名}`` 换成预设值；只碰这份清单里有的名字。

    为什么不用 ``str.format``：角色设定和输出契约那几段的正文里就写着字面 JSON
    （``{"id": "维度编号", ...}``），整段 ``format`` 会把它们当占位符炸掉。定向替换
    只处理「业务在参数页上定义过的名字」，其余花括号一律原样留着 —— 于是变量在
    文本段、模板段、结构化段里都能用，而一段都没配变量时，这条替换是个空操作，
    拼出来的 prompt 和改造前逐字节相同。

    替换发生在 ``format`` 之前，所以模板段里未转义的 ``{{品牌名}}`` 会变成
    ``{{海底捞}}`` 再被 ``format`` 落成 ``{海底捞}``；想输出字面变量名本来就该写
    两个花括号，这里不为这种写法做例外。
    """
    if not got or not params:
        return got
    for name, value in params.items():
        got = got.replace("{" + name + "}", "" if value is None else str(value))
    return got


def merged_params(override: dict[str, Any] | None = None) -> dict[str, str]:
    """这次渲染要用的变量值：预设打底，本次任务的覆盖赢。

    覆盖有两个入口，取的是同一个源头：``override`` 参数给预览和单测显式传，
    :func:`common.flow_params.effective_prompt_values` 里那份给跑任务的链路（worker
    在任务上下文里设好，十几处取值不用一层层传参）。两个都给时显式参数赢 —— 页面点
    「预览」看的就是那一刻的预设，不该被上一条任务的残留影响。
    """
    out = fpr.effective_prompt_values(FLOW_TYPE)
    for k, v in (override or {}).items():
        out[str(k)] = "" if v is None else str(v)
    return out


def text(node: str, part: str, default: str,
         *, params: dict[str, str] | None = None) -> str:
    """生效文本，变量已按预设值填好。调用方已经把默认值算好传进来，避免二次查表。"""
    return substitute(raw_text(node, part, default),
                      merged_params() if params is None else params)


class _LiteralMissing(dict):
    """``format_map`` 用的映射：认不出的键原样留回 ``{键名}``，不抛 KeyError。

    用 ``format`` 的话，模板里剩一个没定义的 ``{品牌名}`` 会把整条任务在半路炸掉 ——
    而那一次已经付过的模型调用全作废。保存模板时 ``_validate_template`` 已经拦过一道，
    这里是第二道：真到了运行时才发现引用悬空（比如另一个进程刚删了这个变量），
    宁可让模型看见一串带花括号的字，也不要任务失败。
    """

    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def render(node: str, part: str, default: str,
           *, params: dict[str, str] | None = None, **values: str) -> str:
    """模板段取出生效文本、填变量、再填程序占位符；文本段只填变量后原样返回。

    顺序是有讲究的：先 ``substitute`` 把 ``{品牌名}`` 消化掉，剩下没被消化的花括号
    才轮到 ``format_map``。填不上的键原样留回 ``{键名}``（见 ``_LiteralMissing``），
    于是一条引用悬空的模板最坏也只是让模型看见那几个字，不会把已经跑了一半的任务炸
    在半路 —— 那次模型钱已经付了，作废比难看更贵。
    """
    got = substitute(raw_text(node, part, default),
                     merged_params() if params is None else params)
    if not got:
        return ""
    spec = spec_of(node_kind(node), part) or {}
    if spec.get("kind") != "template":
        return got
    return got.format_map(_LiteralMissing(values))


# ---- 生效维度：代码默认 + 结构化段覆盖，按缓存版本号复用合并结果 --------------

_DIM_CACHE: dict[str, tuple[int, dict]] = {}

# 维度规则原文里的值域槽位。业务文档在「维度值说明」正文中又把合法取值抄了一遍
# （「取值限制在[10万内|10-15万|…]范围内」），那是第二份事实：人改「值域」那一格、
# 模型改这段正文，各改一半就分家，落库以后谁也不知道该信哪一份。所以代码默认值里
# 这一串写成 {值域}，取值时由生效 values 现填 —— 和 {品牌名} 是同一套写法，只是填的
# 源头是这一维自己的值域格，不是参数页。
VALUES_SLOT = "{值域}"


def fill_values_slot(spec_text: str, values: list[str]) -> str:
    """只把 ``{值域}`` 换成生效值域（``|`` 分隔，与文档原来那份写法一致），其余原样留着。

    不整段 ``format``：正文里全是「- 10万内：客户明确提及…」这种带冒号的人话，
    一次 ``format`` 要么炸在半路（那次模型钱已经付了），要么把没抄对的花括号吞成 KeyError。
    """
    if VALUES_SLOT not in spec_text:
        return spec_text
    return spec_text.replace(VALUES_SLOT, "|".join(values or []))



def parse_field(spec: dict, raw: str) -> Any:
    """把一段覆盖文本按段规格解析成 dimensions.py 里的字段值。"""
    kind = spec["kind"]
    if kind in ("text", "template"):
        return raw
    if kind == "lines":
        parts = re.split(r"[\n|]+", raw)
        seen: list[str] = []
        for p in parts:
            p = p.strip().strip("[]").strip()
            if p and p not in seen:
                seen.append(p)
        return seen
    if kind == "int":
        return int(re.sub(r"[^\d]", "", raw) or 0)
    if kind == "enum":
        return raw.strip()
    if kind == "pairs":
        out: dict[str, str] = {}
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            k, _, v = line.partition("=>")
            if not v:
                k, _, v = line.partition("=")
            if k.strip() and v.strip():
                out[k.strip()] = v.strip()
        return out
    return raw


def default_dim(did: str) -> dict:
    """代码默认维度（页面 diff 的左边、校验器的基准都从这里取）。"""
    return dim(did)


def get_dim(did: str) -> dict:
    """生效维度 = 代码默认值 + 该维度的结构化段覆盖。

    返回的是浅拷贝字典，不会污染 ``dimensions.DIMENSIONS``；同一段覆盖在 5 秒缓存周期内
    把每个维度都渲染一遍也只合并一次。缓存键带上「生效变量值的指纹」和参数表版本号：
    值域里的 ``{品牌名}`` 是被填过的，同一进程里两条任务可以带不同的覆盖值，只看段落
    覆盖的版本号就会让后跑的那条读到前一条的值域 —— 而校验器读值域、prompt 读值域必须
    是同一份，这正是这一层当初要消灭的「改一遍算两次」。
    """
    params = merged_params()
    ver = (po.bump_version(), fpr.bump_version(), fpr.params_digest(FLOW_TYPE))
    cached = _DIM_CACHE.get(did)
    if cached and cached[0] == ver:
        return cached[1]
    d = dict(dim(did))
    node = DIM_NODE_PREFIX + did
    for spec in _specs("dim"):
        raw = po.get(FLOW_TYPE, node, spec["key"])
        if raw is None:
            continue
        field = spec["field"]
        if raw == "":
            d.pop(field, None)
            continue
        d[field] = parse_field(spec, substitute(raw, params))
    if d.get("spec"):
        d["spec"] = fill_values_slot(str(d["spec"]), d.get("values") or [])
    _DIM_CACHE[did] = (ver, d)
    return d


def get_tag(key: str) -> dict:
    """生效总结标签：desc 段可覆盖，其余（关联维度、id）跟代码走。"""
    tag = next(t for t in SUMMARY_TAGS if t["key"] == key)
    node = _summary_node(tag)
    raw = po.get(FLOW_TYPE, node, "desc")
    if raw is None:
        return tag
    return {**tag, "desc": substitute(raw, merged_params())}


# ---- 运行参数：模型与思考开关 -------------------------------------------------
# 这两段走同一套「节点 > 段级 > 默认」优先级，也在 flow_prompt_overrides 表里，
# 但它们不进 prompt 正文，所以不参与 sha1 指纹、不算「这一组是按哪版提示词跑的」。
# 回落留给调用方：返回空串 / None 意思是「这一层没表态，去看设置中心」。

def runtime_chain() -> list[str]:
    """这条流程的档位回落链，逐层名字给页面照着排（见 ``node_runtime.RuntimeNodes``）。

    标签提取比别的流程多一层：设置中心有一个只归它的「标签提取模型」。
    """
    return ["本节点", "公共段", "设置中心 TAG_LLM_MODEL",
            "设置中心 DASHSCOPE_MODEL（默认大模型）", ".env", "代码兜底 qwen-max"]


def runtime_note() -> str:
    """换档的实测代价只有这条流程测过，所以由流程自己说，不写进前端。

    维度数写在括号里（那是那一次测量的清单规模），维度增减后这句话仍然只是「比模型」
    的依据，不会被读成「现在应该齐到几项」。
    """
    return ("实测（2026-10-27 那份 21 维清单）：同一份分组 prompt，qwen3.8-flash 关思考"
            "交回 20/21 维约 0.07 元，qwen-max 只交回 11/21 维（撞 8,192 输出上限）。")


def self_check_warnings() -> list[str]:
    """维度清单里那些「不影响跑、但影响读」的提醒（原话，直接进 quality 和接口）。"""
    return self_check()["warnings"]


def node_model(node: str) -> str:
    """本节点配的模型名；空串 = 没配，由调用方回落设置中心 ``TAG_LLM_MODEL``。"""
    try:
        kind = node_kind(node)
    except KeyError:
        return ""
    spec = spec_of(kind, "model")
    if spec is None:
        return ""
    got, _ = po.resolve(FLOW_TYPE, node, "model", spec["default"],
                        chain_of(kind, node, spec))
    return (got or "").strip()


def node_thinking(node: str) -> bool | None:
    """本节点开不开思考。``None`` = follow，交给设置中心 ``TAG_LLM_THINKING``。

    用三态而不是布尔，是因为 ``chat_completion`` 本来就把 ``enable_thinking=None``
    解释成「这个键别发给模型」。把「没表态」压成 False 会让上一代模型（qwen-max）
    收到一个它不认的参数 —— 实测那样单次调用会拖到 210 秒并返回非法 JSON。
    """
    try:
        kind = node_kind(node)
    except KeyError:
        return None
    spec = spec_of(kind, "thinking")
    if spec is None:
        return None
    got, _ = po.resolve(FLOW_TYPE, node, "thinking", spec["default"],
                        chain_of(kind, node, spec))
    v = (got or "").strip().lower()
    if v == "on":
        return True
    if v == "off":
        return False
    return None


# ---------------------------------------------------------------------------
# 五、写：契约校验，坏了根本进不了库
# ---------------------------------------------------------------------------

def validate(node: str, part: str, content: str, *,
             materialize: bool = False) -> str:
    """校验并规范化一次覆盖，返回要落库的文本；不合法抛 ``PromptConfigError``。

    这里拦的是「存进去之后要到跑一次真实任务才发现」的那类错误：模板少占位符、
    值域漏了「未提及」、同义词归到值域外的值。真跑一次要把每个分组和每个标签各打一遍
    模型、几毛钱和十几分钟，而这几条用一次字符串检查就能挡住。

    ``materialize`` 只对整份模板那两框有意义：它表示「我知道自己删掉了一个槽位，这一块
    以后不再跟随公共段」。不带这个字，删槽位就是拦；带了才放行，并且当场检查维度编号
    有没有一起消失（``_check_ids_kept``）。
    """
    try:
        kind = node_kind(node)
    except KeyError:
        hint = "，维度要写成 dim:<核对表里的编号>" if node.startswith(DIM_NODE_PREFIX) else ""
        raise po.PromptConfigError(f"没有这个节点：{node}{hint}") from None
    spec = spec_of(kind, part)
    if spec is None:
        raise po.PromptConfigError(
            f"节点 {node} 没有「{part}」这一段，可改的是："
            + "、".join(s["key"] for s in _specs(kind)))
    if kind == "summary" and part == "desc" and node.endswith(".*"):
        raise po.PromptConfigError("「这个标签讲什么」是每个标签各一份，没有公共值")

    raw = (content or "").strip("\ufeff")
    if spec["kind"] == "template":
        clean = _validate_template(spec, raw, materialize=materialize)
        if spec.get("whole"):
            _check_ids_kept(node, spec, clean)
        return clean
    if spec["kind"] == "text":
        return _validate_text(spec, raw)
    if spec["kind"] == "lines":
        return _validate_lines(spec, raw, node)
    if spec["kind"] == "int":
        return _validate_int(spec, raw)
    if spec["kind"] == "enum":
        return _validate_enum(spec, raw)
    if spec["kind"] == "model":
        return _validate_model(spec, raw)
    if spec["kind"] == "pairs":
        return _validate_pairs(spec, raw, node)
    return raw


def _validate_text(spec: dict, raw: str) -> str:
    if not raw:
        return ""
    if len(raw) > spec.get("max_chars", 4000):
        raise po.PromptConfigError(
            f"「{spec['label']}」{len(raw)} 字，超过上限 {spec['max_chars']} 字；"
            "prompt 越长遵循度越差，这也是当初拆流程的原因，别把它写回去")
    # 文本段不过 format，所以字面花括号是允许的（输出契约里那段 JSON 就是）；但形状
    # 像变量的那一种要拦：{门店名} 拼错一个字，替换就是空操作，模型原样看见花括号，
    # 结果照样返回、只是少那块值 —— 这种「静默少一块」比当场报错难查得多。
    # 只拦「整对花括号里是一个合法变量名」的形状，{"id": "维度编号"} 这类带引号空格的
    # JSON 例子不在形状内，不会被误伤。
    vars_ = set(fpr.prompt_names(FLOW_TYPE))
    unknown = sorted(set(fpr.VAR_REF_RE.findall(raw)) - vars_
                     - set(spec.get("placeholders", ())) - set(spec.get("optional", ())))
    for name in unknown:
        raise po.PromptConfigError(
            f"「{spec['label']}」里写了 {{{name}}}，但参数页上没有这个变量。"
            "要么先在「参数」页签建它，要么把这两个花括号去掉 —— "
            "留着的话模型收到的就是字面的 {" + name + "}，而不是它的值。")
    return raw


def _validate_template(spec: dict, raw: str, *, materialize: bool = False) -> str:
    if not raw:
        raise po.PromptConfigError(
            f"「{spec['label']}」是模板段，不能清空 —— 清空了程序不知道往哪儿填"
            "维度定义和对话正文")
    if len(raw) > spec.get("max_chars", 3000):
        raise po.PromptConfigError(
            f"「{spec['label']}」{len(raw)} 字，超过上限 {spec['max_chars']} 字")
    need = set(spec.get("placeholders", ()))
    optional = set(spec.get("optional", ()))
    must = need - optional
    # 流程级变量也算「认识」，但它们**不是**必须项：need 只列程序占位符，变量进 need
    # 就等于要求每段模板都引用它，那是反过来的。
    vars_ = set(fpr.prompt_names(FLOW_TYPE))
    got = _PLACEHOLDER_RE.findall(raw)
    # 缺几个就一次说完：分几次保存才把一处改对，人会在第三遍以为是自己没保存上。
    dropped = [name for name in sorted(must) if not got.count(name)]
    if dropped and not (spec.get("whole") and materialize):
        raise po.PromptConfigError(
            f"「{spec['label']}」里必须保留 {'、'.join(dropped)}：程序要往里填内容。"
            + ("确实要把某一块写成自己的文字，就在保存时勾上「这一段不再跟随公共段」"
               "（materialize）—— 勾了以后那几块的内容由你负责，页面上把它们记成"
               "「已字面化」，每次任务的 quality 里也留一行账"
               if spec.get("whole") else ""))
    for name in sorted(must):
        if got.count(name) > 1:
            raise po.PromptConfigError(
                f"占位符 {name} 在这段里出现了 {got.count(name)} 次，只能出现一次")
    # 中文变量名不在 _PLACEHOLDER_RE 的形状里，单独扫一遍，否则写了个没定义的
    # {品牌名} 只会落到最后那句「落单的花括号」，业务看不出是名字打错了。
    unknown = sorted(set(fpr.VAR_REF_RE.findall(raw)) - need - optional - vars_)
    for name in unknown:
        raise po.PromptConfigError(
            f"不认识占位符 {name}，这段能用的程序占位符是："
            + "、".join(sorted(need | optional))
            + ("；流程变量有：" + "、".join(sorted(vars_)) if vars_ else
               "；这条流程还没有流程变量，可以在「参数」页签建一个"))
    for name in optional & set(got):
        if got.count(name) > 1:
            raise po.PromptConfigError(
                f"占位符 {name} 在这段里出现了 {got.count(name)} 次，只能出现一次")
    # 试渲染按真实顺序走一遍：先填变量、再走 format。少这一步的话，「模板里写了个
    # 没转义的花括号」这种错要等到跑任务时才炸，而那时已经付过一次模型钱。
    probe = substitute(raw, {n: "" for n in vars_})
    try:
        probe.format(**{k: "" for k in need | optional})
    except (IndexError, KeyError, ValueError) as exc:
        raise po.PromptConfigError(
            f"模板里有落单的花括号，要输出字面花括号请写成两个：{exc}") from None
    return raw


def _node_dim_ids(node: str) -> list[str]:
    """这个结点的正文本来该点到哪些维度编号。

    段级结点（``extract.*`` / ``summary.*``）背的是这一类的**全部**结点：把
    ``{dim_defs}`` 展开成固定文字写进公共段，等于替每个分组各自定义了一遍维度，少一个
    编号就是那一组少一维的定义 —— 而模型照样返回、校验器照样过，只有人去比对结果时才
    发现某几维从来是空的。所以公共段的字面化要按最宽的口径拦。
    """
    kind = node_kind(node)
    if node.endswith(".*"):
        if kind == "extract":
            return [d for g in GROUPS for d in group_dim_ids(g["key"])]
        return [d for t in SUMMARY_TAGS for d in t["dims"]]
    if kind == "extract":
        return group_dim_ids(node[len("extract_"):])
    return _tag_by_node(node)["dims"]


def _check_ids_kept(node: str, spec: dict, raw: str) -> None:
    """整份模板不再引用「带维度编号的那个槽位」时，编号必须一个不少地留在正文里。

    槽位还在，编号就是程序按维度数据现填的，改值域去改维度那一栏；槽位被展开成文字，
    这份文字就自己成了定义段 —— 这时候删掉的不是排版，是某一维的存在。
    """
    slot = spec.get("id_slot")
    if not slot or ("{" + slot + "}") in raw:
        return
    gone = [d for d in _node_dim_ids(node) if d not in raw]
    if gone:
        raise po.PromptConfigError(
            f"「{spec['label']}」里没有 {{{slot}}} 了，等于把维度定义抄成了固定文字，"
            f"但这 {'、'.join(gone)} 共 {len(gone)} 个编号没在正文里出现。"
            f"要么把 {{{slot}}} 写回来（程序按维度数据现填，值域改了这里跟着变），"
            "要么把缺的那几维补进正文 —— 少一维时模型照样返回，校验器也照样过，"
            "只有人去翻结果才发现那一维从来没值。")


def detached_slots(node: str) -> list[dict]:
    """这个结点上哪些槽位已被展开成固定文字 —— 字面化之后不再跟随公共段。

    和 ``unresolved_refs()`` 是同一类账：都不是「能不能跑」，而是「跑出来的还是不是
    你以为的那份」。少一个花括号当场能看见，少一处联动要等下一次改公共段才发现，
    所以每次任务的 quality 里留一行，改坏了能反查是哪一结点脱钩了。
    """
    out: list[dict] = []
    for p in parts_of(node):
        if p.get("whole") and p.get("detached"):
            out.append({"node": node, "part": p["key"], "label": p["label"],
                        "slots": list(p["detached"]), "source": p.get("source", "")})
    return out


def _validate_lines(spec: dict, raw: str, node: str) -> str:
    if not raw:
        raise po.PromptConfigError(f"「{spec['label']}」不能清空：留空等于这个维度没有取值范围")
    items = parse_field(spec, raw)
    if len(items) > 60:
        raise po.PromptConfigError(f"「{spec['label']}」{len(items)} 项，太多；一行一个，控制在 60 项内")
    for it in items:
        if len(it) > 40:
            raise po.PromptConfigError(f"取值「{it[:20]}…」超过 40 字，值域里放的是词不是句子")
    if spec["field"] == "values":
        d = get_dim(_dim_id(node))
        if MISSING_VALUE not in items and not d.get("fallback"):
            raise po.PromptConfigError(
                "值域里必须有「未提及」：客户没说到这一项时模型无处可填，"
                "程序也判不了「缺项」还是「合法值」。声明了兜底值的维度才允许省略。")
    return "\n".join(items)


def _validate_int(spec: dict, raw: str) -> str:
    if not raw:
        return ""
    n = parse_field(spec, raw)
    lo, hi = (1, 10) if spec["field"] == "max" else (0, 10 ** 6)
    if not lo <= n <= hi:
        raise po.PromptConfigError(f"「{spec['label']}」应在 {lo}~{hi} 之间，实为 {n}")
    return str(n)


def _validate_enum(spec: dict, raw: str) -> str:
    if not raw:
        return ""
    v = raw.strip()
    if v not in spec.get("choices", ()):
        raise po.PromptConfigError(
            f"「{spec['label']}」只能是：{'、'.join(spec['choices'])}")
    return v


def _validate_model(spec: dict, raw: str) -> str:
    """模型名段：空串是一次有效配置（= 跟随设置中心），不是「没填」。

    写法校验和另外三条流程共用 :func:`common.node_runtime.check_model_name` ——
    同一张表、同一种值，判两遍就容易哪天判得不一样。
    """
    from common import node_runtime as nr

    return nr.check_model_name(raw, spec["label"], spec.get("max_chars", md.MAX_NAME_CHARS))


def _validate_pairs(spec: dict, raw: str, node: str) -> str:
    if not raw:
        return ""
    pairs = parse_field(spec, raw)
    if not pairs:
        raise po.PromptConfigError("同义词表一行一对，写成「客户说法=>规范值」")
    values = get_dim(_dim_id(node)).get("values") or []
    for k, v in pairs.items():
        if values and v not in values:
            raise po.PromptConfigError(
                f"「{k}」归到的「{v}」不在值域里，归一之后照样判非法 —— "
                f"先把「{v}」加进值域，或者让它指向已有的值")
        if len(k) > 40:
            raise po.PromptConfigError(f"同义词「{k[:20]}…」超过 40 字")
    return "\n".join(f"{k}=>{v}" for k, v in pairs.items())


# ---------------------------------------------------------------------------
# 六、指纹：这次结果是按哪一版提示词跑出来的
# ---------------------------------------------------------------------------

def sha1(text_: str) -> str:
    return hashlib.sha1(text_.encode("utf-8")).hexdigest()[:12]


def overridden_parts(node: str) -> list[dict]:
    """这个节点实际生效的覆盖来自哪儿（节点自己 / 段级 / 维度结构化段）。"""
    out: list[dict] = []
    try:
        kind = node_kind(node)
    except KeyError:
        return out
    for spec in _specs(kind):
        # 模型 / 思考开关不改变 prompt 正文，算进指纹反而让人以为提示词被改了
        if spec.get("scope") == "runtime":
            continue
        if kind == "summary" and spec["key"] == "desc" and node.endswith(".*"):
            continue
        stored = po.get(FLOW_TYPE, node, spec["key"])
        src = node
        if stored is None:
            if not spec.get("shared", True) or node.endswith(".*"):
                continue
            stored = po.get(FLOW_TYPE, f"{kind}.*", spec["key"])
            src = f"{kind}.*"
            if stored is None:
                continue
        out.append({"part": spec["key"], "label": spec["label"], "from": src,
                    "chars": len(stored)})
    if kind == "extract":
        for did in group_dim_ids(node[len("extract_"):]):
            for spec in _specs("dim"):
                raw = po.get(FLOW_TYPE, DIM_NODE_PREFIX + did, spec["key"])
                if raw is not None:
                    out.append({"part": f"{spec['key']}({did})",
                                "label": f"{dim(did)['name']}·{spec['label']}",
                                "from": DIM_NODE_PREFIX + did, "chars": len(raw)})
    return out


# ---------------------------------------------------------------------------
# 四点五、流程变量：谁在引用它、哪些名字被程序占着
# ---------------------------------------------------------------------------

def param_references(name: str) -> list[dict]:
    """哪些段里写着 ``{name}`` —— 删变量前的反查，也是参数页上的「引用 N 处」。

    吃的是**生效原文**（节点 > 段级 > 代码默认），不是存储层里那一份：被覆盖掉的旧
    段已经不参与渲染，拿它算引用会把「早就不用了」报成「还在用」，业务就删不掉这个
    变量了。
    """
    tok = "{" + name + "}"
    out: list[dict] = []
    for n in nodes():
        node = n["node"]
        try:
            parts = parts_of(node)
        except Exception:
            continue
        for p in parts:
            # 只看进正文的段：模型名、思考开关那两段存在同一张覆盖表里，但它们是运行
            # 参数、没被 substitute 处理过，把它们算成「引用了这个变量」就拦住了删除。
            if p.get("runtime"):
                continue
            if tok in (p.get("effective") or ""):
                out.append({"node": node, "node_label": n["label"],
                            "part": p["key"], "part_label": p["label"]})
    return out


def reserved_placeholder_names() -> tuple[str, ...]:
    """程序要往里填内容的占位符名，业务变量不许占用（写侧校验用）。

    从段规格里现读，不另列一份清单：加一个模板段、给它多一个占位符时，这里自动跟上。
    """
    got: set[str] = set()
    for specs in PART_BY_KIND.values():
        for s in specs:
            got.update(s.get("placeholders", ()))
            got.update(s.get("optional", ()))
    return tuple(sorted(got))


def param_usage_counts() -> dict[str, int]:
    """每个已定义变量被几处段引用（参数页一屏显示，逐个反查太慢就一次扫完）。"""
    texts = [p.get("effective") or "" for n in nodes() for p in parts_of(n["node"])
             if not p.get("runtime")]
    return {name: sum(1 for t in texts if "{" + name + "}" in t)
            for name in fpr.prompt_names(FLOW_TYPE)}


def unresolved_refs() -> list[dict]:
    """正文里写了 ``{xxx}``，但参数页上没有这个变量 —— 只报警，不拦保存。

    为什么不拦：文本段的正文里本来就允许出现像 ``{未提及}`` 这种不是变量的写法（那是
    给人看的例子），拦了就把正常内容判成错误。但业务真打错一个变量名时，替换是空操作、
    prompt 里会原样留着那个花括号，模型看到的就是 ``{品牌名}`` 这五个字 —— 所以必须
    在参数页上说出来，而不是等跑完一条任务才发现。
    """
    known = set(fpr.prompt_names(FLOW_TYPE)) | set(reserved_placeholder_names())
    out: list[dict] = []
    for n in nodes():
        node = n["node"]
        try:
            parts = parts_of(node)
        except Exception:
            continue
        for p in parts:
            if p.get("runtime"):
                continue
            for name in sorted(set(fpr.VAR_REF_RE.findall(p.get("effective") or ""))
                               - known):
                out.append({"node": node, "node_label": n["label"],
                            "part": p["key"], "part_label": p["label"], "name": name})
    return out


def param_slots() -> list[dict]:
    """正文里出现的每一个 ``{空}``：在哪几段、参数页上建没建、现在填的是什么。

    参数那一屏以前只报「已定义的变量被几处引用」，于是没建过任何变量的业务看到的是三栏
    「0 个」，看不出这一页跟自己有什么关系。这里把方向反过来：先扫正文真正留了哪些空，
    再回头看每个空建没建 —— 空位在正文里，这个事实不该由参数表那一侧说了算。

    程序自己填的那批占位符（``{对话}`` ``{值域}`` 那些）不进清单：列出来会让人以为填了
    就能改模型看到的内容，而它们运行时会由程序覆盖回去。
    """
    reserved = set(reserved_placeholder_names())
    values = fpr.prompt_values(FLOW_TYPE)
    where: dict[str, list[dict]] = {}
    for n in nodes():
        node = n["node"]
        try:
            parts = parts_of(node)
        except Exception:
            continue
        for p in parts:
            if p.get("runtime"):
                continue
            for name in sorted(set(fpr.VAR_REF_RE.findall(p.get("effective") or ""))):
                if name in reserved:
                    continue
                place = {"node": node, "node_label": n["label"],
                         "part": p["key"], "part_label": p["label"]}
                at = where.setdefault(name, [])
                if place not in at:
                    at.append(place)
    return [{"name": name, "defined": name in values, "value": values.get(name, ""),
             "refs": locs} for name, locs in where.items()]


def detached_refs() -> list[dict]:
    """整条流程当前的字面化账（quality 里那一行用它，和 ``unresolved_refs()`` 对称）。"""
    return [d for n in nodes() for d in detached_slots(n["node"])]


def prompt_audit(system: str, user: str, node: str) -> dict:
    """一次调用的指纹：正文哈希 + 被改过的段。跑完在 quality 里能直接看到。"""
    return {"node": node, "sha1": sha1(system + "\u0000" + user),
            "chars": len(system) + len(user),
            "overridden": overridden_parts(node)}


# ---------------------------------------------------------------------------
# 七、预览：不花模型钱，把当前配置拼成真实 prompt 给人看
# ---------------------------------------------------------------------------

SAMPLE_DIALOGUE = """
客户：我想看看GL8，预算大概二十多万吧。
员工：我们有GL8陆尊和全新GL8陆尊，您是要燃油的还是新能源的？
客户：我在考虑插混，另外也看了腾势D9，那个便宜些。
员工：插混我们现在没有现车，增程的倒是有。
客户：增程也行，我就是想知道油耗高不高，空间够不够坐第三排。
""".strip()


def preview(node: str, dialogue_text: str = "") -> dict:
    """按当前生效配置拼出这个节点的 prompt，返回正文与字数构成。

    ``extract.*`` / ``summary.*`` 是段级节点、本身不对应一次调用，取第一个分组
    （或第一个标签）当代表预览，并在返回里说明这一点；维度节点预览「只问这一维」
    的定向形态 —— 页面改值域时最想看的就是它到底渲染成什么。
    """
    from . import rules  # 延迟导入：rules 反过来要用本模块取段，顶层互相 import 会成环

    kind = node_kind(node)
    dialogue = (dialogue_text or "").strip() or SAMPLE_DIALOGUE
    turns = rules.split_turns(dialogue)
    rep = ""
    # only_ids / group_key 在 summary 那条路上根本不会被赋值，但下面算 dim_defs 时
    # 两个都要用到 —— 段级 summary.* 修好以后第一次走到这儿撞的就是这个未赋值。
    only_ids: list[str] | None = None
    if kind == "dim":
        d = get_dim(_dim_id(node))
        group_key = d["group"]
        node = _extract_node(next(g for g in GROUPS if g["key"] == group_key))
        only_ids = [d["id"]]
    elif node.endswith(".*"):
        only_ids = None
        rep = ("取第一个分组当代表" if kind == "extract" else "取第一个标签当代表")
        node = _extract_node(GROUPS[0]) if kind == "extract" else _summary_node(SUMMARY_TAGS[0])
        # group_key 非空 = 「按分组拼提取 prompt」。段级 summary.* 代表的是标签不是分组，
        # 这里要是照抄上面那行给它塞进 GROUPS[0]，预览会把总结拼成一次维度提取，
        # 页面上看到的正文和真打进模型的完全是两回事（探针替我抓到了这一次）。
        group_key = GROUPS[0]["key"] if kind == "extract" else ""
    elif kind == "extract":
        only_ids = None
        group_key = node[len("extract_"):]
    else:
        group_key = ""
    block, stats = rules.render_turns_within_budget(turns, rules.dialogue_budget())
    out: dict[str, Any] = {"node": node, "kind": kind, "representative": rep,
                           "dialogue_source": "sample" if not dialogue_text else "given",
                           "trim": stats}
    if kind == "summary" and not group_key:
        tag = get_tag(_tag_by_key(node)["key"])
        facts = "\n".join(f"- {did} {get_dim(did)['name']}：（已提取取值）"
                          for did in tag["dims"])
        system, user = rules.build_summary_prompt(tag, facts, block)
    else:
        system, user = rules.build_group_prompt(group_key, block, only_ids=only_ids)
    out.update({
        "system": system, "user": user,
        "system_chars": len(system), "user_chars": len(user),
        "dim_defs_chars": len(rules.defs_text(group_key, only_ids)),
        "dialogue_chars": len(block),
        "sha1": sha1(system + "\u0000" + user),
        "overridden": overridden_parts(node),
        # 字面化的槽位：预览里那一句「这块以后不再跟随公共段」靠它，页面把红字挂在
        # 对应的框上，而不是等人自己去比对两份正文。
        "detached": detached_slots(node),
        # 正文指纹里没有的那两样：这一节点下一次真会用哪个模型、思考发不发。
        # 预览说「全部用代码默认值」时，业务最需要知道的恰恰是这个。
        "runtime": rules.resolved_runtime(node),
    })
    return out


def _tag_by_key(node: str) -> dict:
    return _tag_by_node(node)
