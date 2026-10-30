# -*- coding: utf-8 -*-
"""整份模板 + 槽位：把「这条消息由哪几块、按什么顺序拼」交回业务自己写。

为什么要有这一层。分段覆盖那套把一个结点的正文切成 persona / red_lines /
output_shape / user_scaffold …，实测下来标签提取一条流程就有 36 个可配置结点、
206 个编辑框。改一个字确实只用点一个框，但代价是：

* 想新增一节内容（比如「核心执行逻辑」那种伪代码段）没有地方放，只能塞进某个已有
  框的尾巴上，或者回来改 ``rules.py`` 的拼装顺序 —— 每来一个需求就动一次代码；
* 读的人看不出这一框最终落在正文哪儿，得点「预览」才知道，而预览是只读的。

这一层把可编辑单位换成**整份模板**：一个结点一条消息一份模板，里面用 ``{槽位名}``
引用程序要填的内容。默认模板不是手写死的第二份事实，而是从流程声明的块清单推导
出来的（``derive``），所以「页面上那份默认模板」和「程序原来拼出来的正文」是同一件事
的两种写法，由单测逐字节钉住。没存过模板时仍走原来的逐段拼装，行为零变化。

花括号语义和现有模板段完全一致，没有另起一套语法：``{slot}`` 由 ``format_map`` 填，
业务预设变量 ``{品牌名}`` 先由 flow_params 定向替换，落单的花括号照旧要在写入时报错。
因此「把槽位展开成文字」这一步必须先转义（``escape``）——红线、输出契约这些块里本来就
写着字面 JSON，直接粘进模板会变成非法占位符。
"""
from __future__ import annotations

import re

# 程序槽位的形状：小写字母/数字/下划线，成对花括号。和 _PLACEHOLDER_RE 同一形状，
# 刻意不复用它 —— 那个还兼任「模板段里必填占位符」的计数，两处用途不同，合并以后
# 一边想收紧一边想放宽就会互相牵制。
SLOT_RE = re.compile(r"\{([a-z_][a-z0-9_]*)\}")


class _KeepLiteral(dict):
    """``format_map`` 用的映射：认不出的键原样留回 ``{键名}``，不抛 KeyError。

    运行时才发现引用悬空（另一个进程刚删了某个块）最坏的后果不该是任务失败 ——
    那一次调用已经付过钱了。宁可让模型看见一串带花括号的字，也别把跑了一半的流程炸掉。
    """

    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def slots_in(template: str) -> list[str]:
    """模板里出现过的槽位名，按出现顺序去重。"""
    return list(dict.fromkeys(SLOT_RE.findall(template or "")))


def derive(blocks: list[dict], *, sep: str = "\n\n", head: str = "", tail: str = "") -> str:
    """由块清单推导默认模板。

    块就是 ``{"slot": 名字, "conditional": bool}``；``sep`` 是这条消息统一的块间分隔符。
    ``conditional`` 块**不占分隔符** —— 它的值由取值方连分隔符一起给（不适用时是空串），
    所以写在模板里就紧贴前一块：``{a}{cond}{sep}{b}``。cond 为空时得到 ``{a}{sep}{b}``，
    非空时得到 ``{a}{sep}{cond}{sep}{b}`` —— 与「按顺序取值、跳过空块、用 sep 连接」的老
    拼装逐字节相同，两条路的等价性就是这么来的。

    ``tail`` 是给「末尾还带一个换行」那种消息用的（总结的 system 就是这样），
    不靠它就没法复现老拼装的字节。
    """
    out = head
    for i, b in enumerate(blocks):
        if b.get("conditional"):
            out += "{%s}" % b["slot"]
            continue
        if i:
            out += sep
        out += "{%s}" % b["slot"]
    return out + tail


def render(template: str, values: dict[str, str]) -> str:
    """按槽位填内容；``values`` 里每个值都已经是最终文本（变量填过、分隔符带好）。"""
    if not template:
        return ""
    return template.format_map(_KeepLiteral(values))


def dropped(template: str, default_template: str) -> list[str]:
    """默认模板里有、这份模板里没有的槽位 —— 也就是被「展开成文字」或删掉的那些。

    这一份清单是漂移账的本体：块一旦字面化，改公共段就不再管到它，页面必须说出来，
    否则业务改了红线而这条流程还在用旧文字，又是一次「以为没生效」。
    """
    return [s for s in slots_in(default_template) if s not in set(slots_in(template))]


def escape(text: str) -> str:
    """把一段普通文字转成可以安全放进模板里的字面内容（花括号翻倍）。"""
    return (text or "").replace("{", "{{").replace("}", "}}")
