# -*- coding: utf-8 -*-
"""三个能力共用的骨架：事实卡片、逐条依据、置信度，以及出处校验闸与分组扇出。

这一层只管「把外面给的东西整成条件式吃得下的形状」，不含任何业务口径
--------------------------------------------------------------------
:mod:`common.pia_knowledge` 里那份 ``FACT_PATHS`` 是**业务写的条件**和**程序造的事实
卡片**之间唯一的对照表。它对不上会发生什么：条件永远取不到值 → 三值逻辑给 None →
每个场景都「判不了」→ 全部转人工。而报告上读起来像是「材料不足」，没人往形状上想。
所以本模块的构造器只认四个键（``meta`` / ``q`` / ``doc`` / ``attachments``），
``tests/pia_pipeline_test.py`` 拿 ``FACT_PATHS`` 逐条比这五个键的实际形状，改一边就红。

三件共用的事，都在这里，理由是它们必须同源
------------------------------------------
**事实卡片**（:func:`fact_card`）—— 能力① 拿它判场景，能力②③ 拿它当「已填的结论」，
两条路各自拼一份的话，「表单里选了是、预审核却看不到」这种矛盾就会自己长出来。

**逐条依据**（:func:`render_basis`）—— 方案的硬要求是「每个结论都能列出它来自哪几条
判据」。渲染只有一处实现，页面、回调体、MCP 工具回的就是同一段话。

**置信度**（:func:`confidence_of`）—— 它是「这一单要不要人看」的唯一开关，必须由程序
按固定阶梯算出来，不能让模型自评（模型说自己 0.9，人只会照着信）。阶梯见函数文档。

刻意不做的事
------------
不在这里调大模型、不读库、不碰任务表：那是各流程的编排步。这里全是纯函数，
所以 :func:`fact_card` 拿到一堆没规没矩的表单字段时**不抛**，只回 notes ——
一次评估里几十问，不能因为表单多给了一个没人读的键就把整单打回去。
"""
from __future__ import annotations

import asyncio
from typing import Any

from common import pia_docs as pdocs
from common import pia_knowledge as pk

#: 事实卡片的五个槽位。``doc`` / ``q`` 的下一层键由数据决定，``meta`` 是这三条。
META_KEYS = ("form_id", "scenario", "activity_type")

#: 「是 / 否 / 不适用」的常见写法。表单、Excel、人工回填三种来路的拼法不一样，
#: 而条件式里的 ``op=eq`` 比的是归一后的字符串 —— 不归一，「满足」和「是」就是两个值。
_SATISFY = {
    "是": "是", "否": "否", "不适用": "不适用",
    "满足": "是", "符合": "是", "yes": "是", "y": "是", "true": "是",
    "不满足": "否", "不符合": "否", "no": "否", "n": "否", "false": "否",
    "na": "不适用", "n/a": "不适用", "无": "不适用", "/": "不适用",
}
SATISFY_VALUES = ("是", "否", "不适用")

CONFIDENCE_LEVELS = ("高", "中", "低")
CONFIDENCE_NOTE = {
    "高": "全部判据由规则引擎当场比出，没有一处依赖大模型",
    "中": "有判据程序读不懂，交给大模型判定后才得出结论",
    "低": "至少一条判据既比不出来也没被判掉，建议人工看这一单",
}

#: 三值结论对外怎么写。内部是 True/False/None，对外是这三个字 —— 客户读的报告里
#: 不该出现 ``None``，也不该出现 ``unknown`` 这种没人翻译过的英文。
HIT_YES, HIT_NO, HIT_UNKNOWN = "命中", "不命中", "判不了"
HIT_LABEL = {True: HIT_YES, False: HIT_NO, None: HIT_UNKNOWN}


def _clean(value: Any) -> str:
    return " ".join(str(value if value is not None else "").split())


def norm_satisfy(value: Any) -> str:
    """结论归一：认不出的一律回原文（不猜成「否」）。

    为什么不猜：把「待确认」当成「否」会让「不涉及个人信息」这种要命的结论看起来有
    依据。归一不了就留着原文，条件式比不中 → 判不了 → 转人工，这条路径是对的。
    """
    text = _clean(value)
    if not text:
        return ""
    return _SATISFY.get(text.lower(), _SATISFY.get(text, text))


def as_dict(raw: Any, *, label: str) -> dict[str, Any]:
    """参数可能是对象，也可能是编排台默认值栏里那个 JSON 字符串。

    解析不了不抛异常，回空 dict + 一句 note（见 :func:`fact_card` 的 notes）：这条链
    上「表单少一个键」是常态，「表单是一个坏 JSON」是事故，两种都得让人看见，但只有
    后者值得停单 —— 停不停由调用方判，这里只负责说清楚。
    """
    if raw is None or raw == "":
        return {}
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str):
        import json

        try:
            got = json.loads(raw)
        except ValueError:
            return {"__error__": f"{label} 不是合法 JSON（{raw[:60]}…）"}
        if isinstance(got, dict):
            return got
        return {"__error__": f"{label} 解出来是 {type(got).__name__}，要的是对象"}
    return {"__error__": f"{label} 是 {type(raw).__name__}，要的是对象或 JSON 字符串"}


def as_list(raw: Any) -> list[Any]:
    if raw is None or raw == "":
        return []
    if isinstance(raw, (list, tuple, set)):
        return list(raw)
    if isinstance(raw, str):
        import json

        try:
            got = json.loads(raw)
        except ValueError:
            return [p for p in raw.replace("；", ";").replace("，", ",").replace(
                ",", ",").replace(";", ";").replace("\n", ";").split(";") if p.strip()]
        return got if isinstance(got, list) else [got]
    return [raw]


def fact_card(payload: Any = None, **inline: Any) -> tuple[dict[str, Any], list[str]]:
    """OA 表单那坨 → ``(事实卡片, notes)``。

    收的形状（缺哪个就用哪个的空值，都不报错）::

        {"form_id": "OA-2026-0001", "scenario": "1", "activity_type": "新增人脸登录",
         "answers": [{"qno": "D1-1", "satisfy": "是", "reason": "…"}, …],   # 或 {"D1-1": "是"}
         "elements": {"roster_count": 12, "declared_count": 12},
         "attachments": ["名单.xlsx", "同意书.pdf"]}

    ``notes`` 是这一单里程序**看见了但用不上**的东西：解析不了的键、没有编号的回答、
    表单里多出来没人引用的顶层键。它们必须留痕 —— 冻结会上业务问「我填的那一栏你看了
    吗」，答案是「看了，用不上，原因在这」，而不是「没看见」。
    """
    body: dict[str, Any] = {}
    notes: list[str] = []
    if payload is not None:
        parsed = as_dict(payload, label="表单实例")
        if "__error__" in parsed:
            # 坏 JSON 就只能当空卡片用：条件式一律取不到值 → 全判不了 → 转人工
            return {"meta": {}, "q": {}, "doc": {}, "attachments": []}, [parsed["__error__"]]
        body = parsed
    merged = dict(body)
    merged.update({k: v for k, v in inline.items()
                   if k not in merged or merged[k] in (None, "")})

    meta = {k: _clean(merged.get(k)) for k in META_KEYS if _clean(merged.get(k))}

    q: dict[str, dict[str, str]] = {}
    answers = merged.get("answers")
    if isinstance(answers, dict):
        answers = [{"qno": k, "satisfy": v} for k, v in answers.items()]
    for i, raw in enumerate(as_list(answers)):
        if not isinstance(raw, dict):
            notes.append(f"第 {i + 1} 条回答不是对象（{raw!r}），没收进来")
            continue
        qno = _clean(raw.get("qno") or raw.get("编号") or raw.get("id"))
        if not qno:
            notes.append(f"第 {i + 1} 条回答没有问题编号，条件式引用不到它")
            continue
        satisfy = norm_satisfy(raw.get("satisfy") if "satisfy" in raw else raw.get("结论"))
        item = {"satisfy": satisfy, "reason": _clean(raw.get("reason") or raw.get("理由"))}
        if not satisfy:
            item["satisfy"] = _clean(raw.get("satisfy") or raw.get("结论"))
        q[qno] = item

    doc_raw = as_dict(merged.get("elements"), label="材料要素")
    if "__error__" in doc_raw:
        notes.append(doc_raw["__error__"])
        doc_raw = {}
    doc = {k: v for k, v in doc_raw.items() if v not in (None, "")}
    attachments = [_clean(a) for a in as_list(merged.get("attachments")) if _clean(a)]

    used = {"answers", "elements", "attachments", "form_id", "scenario", "activity_type"}
    extra = sorted(k for k in merged if k not in used)
    if extra:
        notes.append("表单里这些顶层键没有任何条件式引用：" + "、".join(extra[:20]))

    return ({"meta": meta, "q": q, "doc": doc, "attachments": attachments}), notes


def paths_of(facts: dict[str, Any]) -> list[str]:
    """这份卡片能被条件式引到的路径，摊平成 ``FACT_PATHS`` 那种写法。

    给两件事用：校验（:func:`check_facts_declared`）和留痕（页面上让人看清「这次能判
    的字段就这几个」）。
    """
    out = [f"meta.{k}" for k in (facts.get("meta") or {})]
    for qno, item in (facts.get("q") or {}).items():
        for part in ("satisfy", "reason"):
            if _clean((item or {}).get(part)):
                out.append(f"q.{qno}.{part}")
    out += [f"doc.{k}" for k in (facts.get("doc") or {})]
    if facts.get("attachments"):
        out.append("attachments")
    return out


def check_facts_declared(facts: dict[str, Any]) -> list[str]:
    """卡片里出现了 ``FACT_PATHS`` 没声明的路径 → 回那几条。

    这条检查是给**开发**看的，不是给业务看的：卡片多出一个没声明的键，说明要么构造器
    漂了，要么契约表漏登记，两种都会让「业务写了条件、程序取不到值」变成静默失效。
    """
    declared = {p for p, _ in pk.FACT_PATHS}
    loose = []
    for path in paths_of(facts):
        if path in declared:
            continue
        if path.startswith("q.") and path.rsplit(".", 1)[-1] in ("satisfy", "reason"):
            continue                     # q.<编号>.* 是带通配的那一条
        if path.startswith("doc."):
            continue                     # doc.<要素名> 同上
        loose.append(path)
    return sorted(set(loose))


def render_basis(detail: list[dict[str, Any]], *, with_value: bool = True) -> list[str]:
    """``evaluate_tree`` 那份 ``why`` → 一行一条的人话。

    每个叶子一条、不合并、不排序：方案要的是「逐条依据」，把三条压成一句「部分命中」
    等于把可核对性扔了 —— 而可核对恰恰是这套东西在合规场景里唯一卖得动的东西。

    ``op=llm`` 那一行的后半句是两句话：``why`` 是业务在「原文出处」列写的「为什么要问
    这一句」，``note`` 是大模型答完留下的「我凭什么这么答」。两条都要印出来，且标明
    这一条是模型判的（``judged_by``）—— 读的人要能一眼看出这条结论不是程序比出来的。
    """
    lines: list[str] = []
    for item in detail or []:
        mode = item.get("mode")
        if mode == "error":
            lines.append(f"结论：{item.get('why') or '条件式执行出错'}（这一条判不了）")
            continue
        op_label = pk.OP_LABEL.get(str(item.get("op") or ""), str(item.get("op") or ""))
        head = f"{item.get('f') or '?'} {op_label}"
        want = _clean(item.get("want"))
        if want and item.get("op") not in ("empty", "nonempty"):
            head += f"「{want}」"
        got = _clean(item.get("got"))
        if with_value and got:
            head += f"：实际「{got}」"
        head += f" → {HIT_LABEL.get(item.get('ok'), HIT_UNKNOWN)}"
        if item.get("judged_by"):
            head += f"（{item['judged_by']}判的）"
        why = _clean(item.get("why"))
        note = _clean(item.get("note"))
        if why:
            head += f" ｜ {why}"
        if note:
            head += f" ｜ 模型：{note}"
        lines.append(head)
    return lines


def confidence_of(ok: bool | None, *, pending: int = 0, judged: int = 0) -> str:
    """置信度阶梯（程序定死，不让模型自评）。

    ======  ==============================
    高      纯规则比出结论，一处都没问模型
    中      问了模型，且每条待定判据都拿到了明确答案
    低      判不了，或还有待定判据没被判掉
    ======  ==============================

    「取不到值的字段」不进这一档的判据，这不是漏：三值逻辑已经把结论撑住了 —— ``all``
    里有一条比不出，整条就是「判不了」；``any`` 里已经有一条命中，比不出的那几条就不影响
    结论。而**影响**结论的形态 :func:`common.pia_knowledge.evaluate_tree` 一律回
    ``ok=None``，这里照样落到「低」。缺哪些字段仍然逐条进依据清单，人看得见。

    「中」不给更高的原因：这一档的结论里混进了大模型的语义判断，而方案里那句
    「最终以人工评审为准」说的就是这种场合。要不要停下来问人由 :func:`should_escalate`
    判，不由置信度自己说。
    """
    if ok is None:
        return "低"
    if pending:
        return "中" if judged >= pending else "低"
    return "高"


def should_escalate(confidence: str, *, extra: Any = None) -> bool:
    """低置信 → 建议转人工。``extra`` 是流程自己发现的其它必须人看的情形（如知识底座
    现在全是结构示例）；它为空时只跟着置信度走。"""
    return confidence == "低" or bool(extra)


def knowledge_stamp(scenarios: list[dict[str, Any]] | None = None,
                    rules: list[dict[str, Any]] | None = None,
                    *, questions: list[dict[str, Any]] | None = None,
                    readiness: dict[str, Any] | None = None,
                    fingerprint: str = "") -> dict[str, Any]:
    """这一单吃了哪一版知识 —— 方案里「全链路留痕」那一格。

    记的是「行 + 版本」而不只是指纹：指纹能证明配置**变过**，说不出**是哪一条**变了。
    真出争议时要能回答「DR-01 当时是第 3 版」，所以每条各留一个版本号，整份指纹只算一次。

    三张表分开传（而不是合成一个列表）是因为它们各自的编号在不同空间里：场景是 ``1/6/8``、
    规则是 ``DR-01``、问题项是 ``D1-1``。混传看不出差别，但调用方少写一个关键字参数就会
    把问题项算进场景那一格。能力① 吃的是场景，能力②③ 吃的还有问题项与规则。

    ``readiness`` 里那句「现在吃的还是示例」不在这里搬：同一份 payload 里两处印同一段话
    迟早对不上，那些警告话由各能力放到自己的 ``notice`` 字段（一处一份，来源相同）。
    """
    versions: dict[str, int] = {}
    for row in (list(scenarios or []) + list(rules or []) + list(questions or [])):
        key = str(row.get("code") or row.get("rid") or row.get("qno") or "")
        if key:
            versions[key] = int(row.get("version") or 0)
    ready = readiness or {}
    return {
        "versions": versions,
        "fingerprint": fingerprint or "",
        "demo_only": bool(ready.get("demo_only")),
        "ready": ready.get("ready", True),
    }


# ===========================================================================
# 能力②③共用的编排骨架：材料编号 → 分组扇出 → 出处校验闸 → 汇总
# ===========================================================================
#
# 方案的硬要求是「每条预填/审查结论都带证据出处，且引用必须逐字命中原文」。这句话
# 落到工程上只有两件事要办：**模型抄得动出处**，**程序查得回来**。
#
# 抄得动 —— :func:`number_segments` 把 :mod:`common.pia_docs` 那份带位置标记的片段表
# 收成「材料[12]｜位置｜正文」的编号正文。位置串本身长这样「名单.xlsx · 表1 第3行」，
# 让模型原样抄回来不是不行，但它会开始只抄文件名、或者多打两个空格 —— 于是每条都得
# 再做一次模糊匹配才认得出来。编号是个短整数，抄错的成本低一个数量级，程序反查是 O(1)。
#
# 查得回来 —— :func:`resolve_cite` 以**引文逐字**为准，编号只是加速手段。不能反过来：
# 只信「模型说这句话在第 12 段」，那等于让模型自己声明证据成立，而校验恰恰是为了不信
# 它这一句。所以四道形态都验在引文上（见函数文档）。
#
# 这一层仍然不碰大模型、不读库、不碰任务表：:func:`fan_out` 收到的是各流程自己的那次
# 调用，它只管并发、顺序，和「一组炸了不许带走别的组」。

#: 一次调用带几问。方案写的是「每 6–8 问一组」，这里取上限；超上限的组按原顺序切段。
GROUP_SIZE_MAX = 8

#: 编号正文送模型时的字符上限（不是片段数上限）：一份 20 页的方案能切出几千段，
#: 段段带正文会撞模型的上下文长度，而那种失败的形态是「回来的 JSON 少了两问」。
MATERIAL_MAX_CHARS = 60_000

#: 出处状态。对外只有两个终态 —— 「勉强算过」不是终态。
CITE_OK, CITE_BAD = "出处成立", "出处不成立"

#: 一道问的落点：AI 填好了（仍需提交人确认），还是要人来写。
ITEM_PREFILL, ITEM_MANUAL = "可提交", "需人工"

# ``how`` 的几种落点给人的是两种不同的下一步，所以分开写：「近似」是模型抄岔了（最像的
# 位置就在旁边，人一眼能看出它想引哪句）；「没有」是材料里真没写过这句。
HOW_IN_SEGMENT = "逐字命中，且在所引编号那一段里"
HOW_ELSEWHERE = "逐字命中，但不在所引那一段里（真位置以引文为准）"
HOW_NEAR = "只有近似段，没有逐字命中（按出处不成立处理）"
HOW_WIDE = "同一句在多处出现，编号只用来定位，出处仍按引文逐字核验"
HOW_FOUND = "引文逐字命中（模型没给编号，位置按引文查回来）"
HOW_RANGE_HIT = "引文逐字命中，但所引编号不在本次送出的材料里（位置按引文查回来）"
HOW_NO_QUOTE = "没有引用原句"
HOW_NO_CITE = "没有给出材料编号"
HOW_EMPTY = "取值为空"
#: 「没有」和「太短」在报告上是两件事：前者要补材料或认这条判不了，后者只要让模型多抄
#: 半句话。都写成「找不到」的话，业务看到的下一步是一样的，实际完全不一样。
HOW_NOT_FOUND = "材料里逐字找不到这句引用"
HOW_TOO_SHORT = "引用的原句太短，判不了逐字（出处不成立）"

#: 要素名默认清单。真正的清单是数据（问题项的 ``materials`` 列写了映射），流程侧现算，
#: 这里只给「没人指定要抽哪些」时的那一份。
ELEMENT_DEFAULTS = ("活动时间", "活动地点", "参与人数", "人员构成",
                    "数据处理环节", "第三方与供应商", "涉及的个人信息类型")


def number_segments(doc: dict[str, Any]) -> list[dict[str, Any]]:
    """``pia_docs`` 的片段表 → 带编号的索引 ``[{no, loc, text, type}]``，编号从 1 起。

    顺序就是送进模型的顺序，所以**同一份任务里只编一次**：编号正文和校验用的索引必须
    同源，否则「材料[12]」在两边指的不是同一片，校验会把对的判成错。同源这件事由
    :func:`render_material` 一次给全（它把截过的索引一起回），不靠调用方记得传同一份。
    """
    return [{"no": i, "loc": _clean(s.get("loc")), "text": str(s.get("text") or ""),
             "type": str(s.get("type") or "text")}
            for i, s in enumerate(doc.get("segments") or [], start=1)]


def render_material(index: list[dict[str, Any]], *,
                    max_chars: int = MATERIAL_MAX_CHARS) -> dict[str, Any]:
    """索引 → 编号正文 + 「这次实际送到第几号」那一句。

    ``upto`` 必须回给调用方：模型会引用根本没送出去的编号，光靠 prompt 里写一句
    「共 N 段」不够（那是合并前的段数，截过就不等了）。截断本身也要记账 —— 材料被截掉
    一多半和「材料里真没写」在报告上是两件事。
    """
    lines: list[str] = []
    total = 0
    upto = 0
    for seg in index:
        line = f"材料[{seg['no']}]｜{seg['loc']}｜{seg['text']}"
        if max_chars and total + len(line) > max_chars:
            lines.append(f"……（材料正文超过 {max_chars} 字，从材料[{seg['no']}] 起没送进模型）")
            break
        lines.append(line)
        total += len(line)
        upto = int(seg["no"])
    if not lines:
        lines.append("（这一次没有收到任何可读材料）")
    return {"text": "\n".join(lines), "upto": upto, "segments": len(index),
            "shown": upto, "truncated": upto < len(index),
            "index": index[:upto]}


#: 编号越界单列一档：模型开始引用没送出去的编号，是正文被截过的信号。它不参与结论
#: （结论按引文判），但要能被看见 —— 「AI 说材料里没有」和「材料根本没送给它」是两件事。
# 编号越界分三种形态，都不参与「成立与否」的判定（判定只看引文），但都要能被看见：
# 模型开始引用没送出去的编号，是正文被截过的信号 —— 「AI 说材料里没有」和「材料根本没
# 送给它」是给业务的两个不同动作。HOW_RANGE_HIT 是引文是真的（成立，位置按引文查回来）；
# HOW_OUT_OF_RANGE 是没引文或引文也对不上（不成立）。越界的那一号一律记在
# ``requested_no`` 里，读的人拿它去对 ``render_material`` 的 ``upto`` 就知道截在哪儿。
HOW_OUT_OF_RANGE = "所引编号不在本次送出的材料里"


def resolve_cite(cite: Any, index: list[dict[str, Any]], *,
                 limit: int = 3) -> dict[str, Any]:
    """模型的回执 ``{"no": 12, "quote": "…"}`` → 出处核验。

    ======  ==========  ==================================================
    编号     引文         落点
    ======  ==========  ==================================================
    对得上   在那段里     成立（最强：话和位置同时对上）
    对得上   在别段里     成立，位置以引文为准（模型抄错编号是常见手滑）
    对得上   多处都有     成立，编号能把范围收到那一段
    没给     命中某段     成立，位置取引文查回来的那处
    越界     命中某段     成立，位置取引文查回来（编号指向没送出去的那段）
    给了     没引         不成立 —— 「见材料第 12 段」不是证据
    没给     没引         不成立
    任意     只有近似段   不成立，把最像的位置带出来给人看
    任意     短到判不了   不成立，和「材料里真没有」分开写
    ======  ==========  ==================================================

    回来的 ``loc`` **只在成立时有值**，模型声称的那个位置另放在 ``claimed_loc``：出处不
    成立时还印一个位置，读的人会把一个没核验过的地址当成证据。

    为什么不设「编号对 + 没引文 = 成立」：那一档等于允许模型用一句「见第 12 段」把任何
    结论含混过去，而人点开第 12 段可能看到完全无关的一行。方案要求「引用逐字命中原文」，
    判据就必须落在话上。

    为什么反过来「引文命中但编号错」还算成立：编号只是定位加速，话是真的就是真的。把它
    判死会让出处成立率被大量抄错编号的回答压下去，而那种失分让人以为材料不足 —— 实际
    是模型手滑，两者该给业务的动作完全不同（前者要补材料，后者只要点开设在哪一段）。
    """
    body = cite if isinstance(cite, dict) else {}
    raw_no = body.get("no")
    quote = _clean(body.get("quote"))
    no = int(raw_no) if str(raw_no or "").strip().isdigit() else None
    seg = next((s for s in index if s["no"] == no), None) if no else None
    out: dict[str, Any] = {"no": int(no) if seg else None, "quote": quote,
                           "found": False, "how": "", "loc": "", "snippets": []}
    if no and seg is None:
        # 越界这件事先记进 requested_no，三种形态都带着（见上面那段注释）
        out["requested_no"] = no
    if seg is not None:
        out["claimed_loc"] = seg["loc"]
    if not quote:
        out["how"] = (HOW_OUT_OF_RANGE if no and seg is None
                      else (HOW_NO_QUOTE if no else HOW_NO_CITE))
        return out

    hit = pdocs.locate({"segments": index}, quote, limit=limit)
    out["snippets"] = hit.get("hits") or []
    if not hit.get("found"):
        # 越界优先：编号指向没送出去的段时，「材料里没有这句」很可能根本不是事实
        out["how"] = (HOW_OUT_OF_RANGE if no and seg is None else
                      {"近似": HOW_NEAR, "太短": HOW_TOO_SHORT}.get(
                          hit.get("how") or "", HOW_NOT_FOUND))
        if hit.get("note"):
            out["note"] = hit["note"]
        return out
    out["found"] = True
    first = _clean((out["snippets"] or [{}])[0].get("loc"))
    if seg is None:
        out["loc"] = first
        out["how"] = HOW_RANGE_HIT if no else (HOW_FOUND if first else "引文命中但没查到位置")
    elif pdocs.norm(quote) in pdocs.norm(seg["text"]):
        out["how"] = HOW_IN_SEGMENT
        out["loc"] = seg["loc"]
    elif len(out["snippets"]) > 1:
        out["how"] = HOW_WIDE
        out["loc"] = first
    else:
        out["how"] = HOW_ELSEWHERE
        out["loc"] = first
    if hit.get("note"):
        out["note"] = hit["note"]
    return out


def gate_value(*, name: str, value: str, cite: Any,
               index: list[dict[str, Any]]) -> dict[str, Any]:
    """一条「取值 + 出处」过闸 → 统一形状的记录。

    抽取的要素和逐项的结论共用这一道闸：两者都是「AI 说材料里有这句话」，没有理由两套
    口径。取值为空和出处不成立各说各话，因为下一步不一样：前者是材料里没写，后者是
    写了但 AI 没抄准。

    ``index`` 是 :func:`render_material` 回的那份（只到 ``upto``），不是全量片段表 ——
    校验的范围必须等于送出去的范围，否则模型引用一段没送出去的正文、却被全量表判成
    「出处成立」，等于给它开了一张凭空的结婚证。
    """
    got = resolve_cite(cite, index)
    how = got["how"] or (HOW_EMPTY if not got["found"] else "")
    usable = bool(got["found"]) and bool(value)
    if got["found"] and not value:
        how = HOW_EMPTY
    return {"name": name, "value": value, "cite": got, "loc": got["loc"],
            "quote": got["quote"], "how": how, "snippets": got["snippets"],
            "status": CITE_OK if usable else CITE_BAD, "usable": usable}


def gate_elements(parsed: Any, index: list[dict[str, Any]], *,
                  names: list[str] | None = None) -> dict[str, Any]:
    """抽取回来的要素过闸 → ``{"values", "cards", "dropped", "counts"}``。

    ``values`` 就是要塞进事实卡片 ``doc`` 那一格的东西，而**只有出处成立的要素才有值**。
    这一句是整条链路的命门：能力① 的决策树拿 ``doc.参与人数 > 100`` 比大小，如果这个数
    是模型凭感觉填的，规则引擎就成了一台把幻觉变成结论的机器 —— 而且报告上看着完全正常。
    """
    allowed = [_clean(n) for n in (names or ELEMENT_DEFAULTS)]
    cards: list[dict[str, Any]] = []
    values: dict[str, Any] = {}
    dropped: list[str] = []
    root = parsed if isinstance(parsed, dict) else {}
    for item in as_list(root.get("elements") or parsed):
        if not isinstance(item, dict):
            dropped.append(f"一条要素不是对象（{str(item)[:40]}）")
            continue
        name = _clean(item.get("name"))
        if name not in allowed:
            dropped.append(f"要素名「{name or '（空）'}」不在清单里，这条没收")
            continue
        card = gate_value(name=name, value=_clean(item.get("value")),
                          cite=item.get("cite"), index=index)
        cards.append(card)
        if card["usable"]:
            values[name] = card["value"]
    return {"values": values, "cards": cards, "dropped": dropped,
            "counts": {"asked": len(allowed), "got": len(cards),
                       "usable": len(values),
                       "lost": len(cards) - len(values)}}


#: 要素抽取的 system 段。这一格管的是「抄得动」：材料已经带编号，所以要求模型把编号
#: 和原句一起交回来，而**找不到就不许造一条**。后半句比前半句重要 —— 一个凭感觉填的
#: 「参与人数：80 人」会顺着 ``doc.参与人数`` 走进决策树，最后变成一份看不出问题的报告。
EXTRACT_SYSTEM = (
    "你是个人信息保护影响评估（PIA）的材料抽取助手。下面给你一份带编号的材料正文"
    "（每行形如「材料[12]｜位置｜正文」）和一份要素清单。从材料里找出每个要素的取值，"
    "并把它依据的那句话一起交回来。\n"
    "要求：\n"
    "1) 只抽清单里列出的要素，清单外的一个都不许多造；材料里确实没写的要素整条不输出，"
    "不要写「未提及」，也不要按常识补一个值。\n"
    "2) value 用材料里的说法，不超过 40 字；材料里同一件事有几处写法时取最完整的那一处。\n"
    "3) quote 必须是材料正文里**逐字出现**的一句话（不超过 60 字，不要改写、不要拼接两段），"
    "no 是这句话所在行的编号。程序会拿 quote 回材料里逐字核验，对不上这条就不成立。\n"
    "4) 记不清编号可以只给 quote、把 no 留空，程序会自己查在哪个位置；但**不许为了让编号"
    "看着对而编造 quote**，也不许把 no 填成没送进正文的编号。\n"
    "5) 形如 [[姓名#1]]、[[证件号#2]] 的是去标识占位符，原样抄回，不要还原或猜测真实身份。\n"
    "严格只输出一个 JSON 对象，不要任何解释文字、不要 Markdown 代码块：\n"
    "{\"elements\": [{\"name\": \"要素名\", \"value\": \"取值\", "
    "\"cite\": {\"no\": 12, \"quote\": \"原句\"}}]}"
)


def extract_user(material: str, names: list[str]) -> str:
    """要素抽取的 user 段：要抽哪几个 + 编号正文。"""
    return (f"要抽的要素（只有这几个，一个都不许多造）：{'、'.join(names)}\n\n"
            f"材料：\n{material}")


def split_groups(groups: list[dict[str, Any]], *,
                 size: int = GROUP_SIZE_MAX) -> list[dict[str, Any]]:
    """``groups_for`` 的主题组 → 每份不超过 ``size`` 问的扇出单元。

    业务按主题分组，但主题有 20 问一组：一次调用带 20 问，回来漏 3 问是常态，而漏掉的
    那 3 问既不能算「已预填」也不能算「判不了」。这里按上限切段并留 ``part``/``parts``，
    页面和依据都写得出「主题组二 · 第 2/3 段」。切法稳定（原顺序、不重排），所以同一份
    问题项两次跑出来的扇出形状一致 —— 增量重审要比的就是这个形状。

    没有问题项的组直接不产生扇出单元：为它打一次模型只会回来一句「这一组没问题」，
    还会让 ``parts`` 的编号在两次运行之间错位。
    """
    out: list[dict[str, Any]] = []
    for g in groups:
        qs = list(g.get("questions") or [])
        if not qs:
            continue
        chunks = [qs[i:i + max(1, size)] for i in range(0, len(qs), max(1, size))]
        for i, part in enumerate(chunks, start=1):
            out.append({"key": _clean(g.get("group_key") or g.get("key")),
                        "label": _clean(g.get("label") or g.get("group_key")),
                        "questions": part, "part": i, "parts": len(chunks),
                        "count": len(part),
                        "name": _clean(g.get("label") or g.get("group_key")) +
                                 (f" · 第 {i}/{len(chunks)} 段" if len(chunks) > 1 else "")})
    return out


def questions_block(questions: list[dict[str, Any]],
                    answers: dict[str, Any] | None = None) -> str:
    """这一组的问题原文（+ 预审核时人已经填的那两列）拼成一段。

    预填写时 ``answers`` 是空的 —— 那两列正是 AI 要产出的东西；预审核时它是人已填的
    结论，AI 判的是「这条结论成不成立、材料支不支持」。两种来路共用一个渲染，差别
    只在数据：分成两份渲染迟早长歪，而长歪的表现是「预审看到的和表单上的不是同一份」。
    """
    lines: list[str] = []
    filled = answers or {}
    for q in questions:
        qno = _clean(q.get("qno"))
        lines.append(f"- 问题编号 {qno}｜{_clean(q.get('text')) or '（问题原文没写）'}")
        if q.get("criteria"):
            lines.append(f"    判定口径：{_clean(q['criteria'])}")
        mapped = "、".join(_clean(m) for m in as_list(q.get("materials")) if _clean(m))
        if mapped:
            lines.append(f"    业务指定的材料：{mapped}")
        got = filled.get(qno) or {}
        if isinstance(got, dict) and (got.get("satisfy") or got.get("reason")):
            lines.append(f"    表单已填：{_clean(got.get('satisfy')) or '（空）'}"
                         f"｜理由：{_clean(got.get('reason')) or '（空）'}")
    return "\n".join(lines) or "（这一组没有问题项）"


def rules_block(rules: list[dict[str, Any]]) -> str:
    """相关条文段：规则名 + 正文 + 原文出处，逐条一行。"""
    lines = [f"- [{_clean(r.get('rid'))}] {_clean(r.get('label'))}：{_clean(r.get('text'))}"
             + (f"（出处：{_clean(r['source_ref'])}）" if r.get("source_ref") else "")
             for r in rules]
    return "\n".join(lines) or "（没有检索到相关条文）"


def cases_block(cases: list[dict[str, Any]]) -> str:
    """few-shot 段：同场景历史案例的要素与结论，最多 3 条。

    刻意不把案例结论写成「正确答案」的口气：案例是参考不是判据。真按案例结论预填，
    出错时就分不清这条是材料支撑的还是案例带出来的。
    """
    lines: list[str] = []
    for c in cases[:3]:
        verdict = pk.labels("case", "verdict", _clean(c.get("verdict")))
        lines.append(f"- 案例 {_clean(c.get('case_id'))}｜{_clean(c.get('title'))}"
                     f"｜活动类型：{_clean(c.get('activity_type')) or '—'}"
                     f"｜历史结论：{verdict or '—'}")
        if c.get("reason"):
            lines.append(f"    当时理由：{_clean(c['reason'])[:200]}")
    return "\n".join(lines) or "（没有检索到相似历史案例，这一组只按材料和条文判）"


async def fan_out(items: list[Any], call: Any, *, concurrency: int = 4) -> list[dict[str, Any]]:
    """分组并行：每组跑一次 ``call(i, item)``，按输入顺序回来，一组炸了不带走别的组。

    ``call`` 是各流程自己的那次模型调用 —— 这一层不认识大模型，只办三件事：限并发
    （几十问 × 多附件，不限会同时打出去十几路请求）、保住顺序（并行组回来的是完成
    顺序，进度条和「第几组」会串行）、以及失败隔离（一组的异常如果直接往外抛，整个
    任务红掉，而那 6 问本来只是这一组没答上来）。

    返回 ``[{index, ok, data, error}]``；``error`` 里带异常类型名，因为「超时」和
    「回来的不是 JSON」给业务的动作不一样。
    """
    if not items:
        return []
    sem = asyncio.Semaphore(max(1, int(concurrency)))

    async def one(i: int, it: Any) -> dict[str, Any]:
        async with sem:
            try:
                return {"index": i, "ok": True, "data": await call(i, it)}
            except Exception as exc:                        # noqa: BLE001
                return {"index": i, "ok": False, "data": None,
                        "error": f"{type(exc).__name__}: {exc}"}

    return list(await asyncio.gather(*(one(i, it) for i, it in enumerate(items))))


def card_status(item: dict[str, Any], *, cite: dict[str, Any],
                satisfy: str) -> tuple[str, str]:
    """一道问的落点 → ``(可提交/需人工, 为什么)``。

    能让提交人少写一遍的只有一种：这一问有回答、出处成立、结论归得进「是 / 否 / 不适用」、
    理由不是空的。其余四种各回一句原因 —— 「降级」不许是无形的，否则页面上只有一片空白，
    业务只知道这格 AI 没填，不知道它为什么没填。

    ``satisfy`` 传的是 :func:`norm_satisfy` 之后的值，而那里认不出来的写法**留原文**（不猜
    成「否」），所以这一格查的是「在不在那三个里」而不是「空不空」：「基本满足」非空，
    话也可能是真的、位置也是对的，只有那一格填不进表单。
    """
    if not item:
        return ITEM_MANUAL, "这一问模型没有回答"
    if not cite.get("found"):
        return ITEM_MANUAL, cite.get("how") or "出处不成立"
    if satisfy not in SATISFY_VALUES:
        return ITEM_MANUAL, "结论不是「是 / 否 / 不适用」里的说法，填不进表单"
    if not _clean(item.get("reason") or item.get("理由")):
        return ITEM_MANUAL, "没有理由阐述：光有结论的预填没人敢直接用"
    return ITEM_PREFILL, ""


#: 出处落点 → 置信度。只有这五档算「成立」，其余一律「低」—— 包括没人见过的落点。
#: 写成字典而不是 ``if how in (...)`` 是因为：新增一档时漏在这里的后果是那一档悄悄
#: 变成「中」，而按字典查、查不到就是「低」，新落点会先以「不敢直接用」的形态暴露出来。
CITE_LADDER = {HOW_IN_SEGMENT: "高", HOW_WIDE: "高",
               HOW_FOUND: "中", HOW_ELSEWHERE: "中", HOW_RANGE_HIT: "中"}


def confidence_of_item(*, cite_how: str, has_answer: bool,
                       manual: bool) -> str:
    """一道的置信度（程序按固定阶梯算，模型自评的那个数不参与）。

    高 = 话和位置同时对上（``HOW_IN_SEGMENT``）或引文在多处出现而编号能定到其中一处；
    中 = 引文是真的但编号抄错、没给、或指向了没送出去的段（位置靠程序查回来的，人复核
    成本略高）；低 = 出处不成立或这一问要人写。

    为什么不看模型自己报的 0.9：方案里那一列置信度是给「敢不敢直接用」定门槛的，让
    被评估的对象给自己打分，门槛就没有门槛了。
    """
    if manual or not has_answer:
        return "低"
    return CITE_LADDER.get(cite_how, "低")


def summarize_cards(cards: list[dict[str, Any]]) -> dict[str, Any]:
    """问题卡清单的账：几问可提交、几问要人写、出处成立率。

    分母用「该问的问数」而不是「模型答了几问」：漏答的那几问如果不进分母，这一格读起来
    就是 100% 成立，而实际是 58 问里 AI 只碰了 40 问 —— 那正是灰度期要盯的那个数。
    成立的那一侧按 ``CITE_OK`` 正着数（不是「总数减去不成立」）：一张没跑过校验的卡既
    不是成立也不是不成立，按减法它会被算成成立。
    """
    total = len(cards)
    manual = [c for c in cards if c.get("status") != ITEM_PREFILL]
    ok = [c for c in cards if c.get("cite_status") == CITE_OK]
    return {
        "questions": total,
        "prefill": total - len(manual),
        "manual": len(manual),
        "cite_ok": len(ok),
        "cite_bad": total - len(ok),
        "cite_ok_rate": round(len(ok) / total, 3) if total else 0.0,
        "manual_qnos": [c.get("qno") for c in manual],
    }


def render_element_line(card: dict[str, Any]) -> str:
    """一张要素卡（:func:`gate_value` 的结果）→ 一行可读依据。

    和问题卡同一套规矩：**出处成立才印位置**，且只在落点不是「最强那一档」时才补一句
    原因。两处各拼一遍迟早一处印明文位置、另一处印没核验过的位置，而读的人分不出来。
    """
    cite = card.get("cite") or {}
    line = (f"要素｜{card.get('name') or '（没名字）'}｜"
            f"{_clean(card.get('value')) or '（空）'}｜{card.get('status') or ''}")
    how = _clean(card.get("how"))
    if cite.get("found") and card.get("loc"):
        line += f"｜出处 {card['loc']}"
        if how and how not in (HOW_IN_SEGMENT, HOW_FOUND):
            line += f"｜{how}"
    elif how:
        line += f"｜{how}"
    return line


def render_card_line(card: dict[str, Any]) -> str:
    """一张问题卡 → 一行可读依据（进 ``basis``，也进预审报告的问题卡清单）。

    出处成立才写「出处 <位置>」：不成立时把模型声称的那个位置印出来，读的人会把一个没
    核验过的地址当成证据。不成立时印的是原因（``how``）；成立但编号对不上也印原因，因为
    「话是真的、段号是错的」这件事人得知道 —— 点开的位置和模型给的不是同一个。
    """
    cite = card.get("cite") or {}
    head = (f"{card.get('qno') or '（无编号）'}｜{_clean(card.get('satisfy')) or '（没结论）'}"
            f"｜{card.get('status') or ''}")
    if card.get("confidence"):
        head += f"｜置信度{card['confidence']}"
    if cite.get("found") and cite.get("loc"):
        head += f"｜出处 {cite['loc']}"
        if cite.get("how") and cite["how"] not in (HOW_IN_SEGMENT, HOW_FOUND):
            head += f"｜{cite['how']}"
    elif cite.get("how"):
        head += f"｜{cite['how']}"
    elif card.get("cite_status"):
        head += f"｜{card['cite_status']}"
    if card.get("why"):
        head += f"｜{card['why']}"
    return head


