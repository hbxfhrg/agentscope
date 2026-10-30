# -*- coding: utf-8 -*-
"""标签提取的规则层 —— 把「模型必须守住的规矩」挪到程序里来保证。

原来是一份 3.1 万字的 prompt 让模型一次输出 21 个维度 + 7 个总结标签，红线写在
prompt 里靠模型自觉，于是频繁少维度、值域漂移、逗号合并多值。拆成流程之后分工是：

* prompt 只负责「读懂这段对话、给出取值」；
* 齐全性由 ``steps.py`` 的核对表补齐（结构上不可能少维度）；
* 格式由本文件的 ``repair_items`` 校验 + 就地修（值域、同义词、颜色写法、多值拆分、
  单值去重、竞品禁词），改不动的记账、交给定向重试；
* 证据由 ``backfill_quotes`` 按编号从原文回填，模型只给编号，不复述原文。

对外：切句编号（``split_turns`` / ``render_turns_within_budget``）、构造 prompt
（``build_group_prompt`` / ``build_summary_prompt``）、修与验（``repair_items`` /
``repair_summary``）、调用编排（``extract_group`` / ``summarize_tag``）。

prompt 的字面文本不在本文件里 —— 角色、红线、输出契约、整份模板、追问模板，以及每个
维度的值域和条数上限，全部经 ``prompt_parts`` 取「生效文本」：没配置时代码默认值原样
拼出来，页面改过哪一段就换哪一段。校验器读的也是同一份生效值，所以业务方加一个取值
不必两头改（两头改正是「我明明加了，它非说不符合取值范围」的来源）。
"""
from __future__ import annotations

import re
from typing import Any

from common import node_runtime as nr
from common import prompt_template as pt
from common import settings
from common.llm_client import (
    _safe_json,
    chat_with_retry,
    merge_usage,
)

from . import prompt_parts as pp
from .dimensions import (
    GROUPS,
    MISSING_VALUE,
    SUMMARY_TAGS,
    allowed_text,
    checklist_ids,
    group_dim_ids,
    is_closed,
    summary_node,
)

# 兼容旧引用（单测和 scripts/ab_tag_extract.py 直接点这几个名字）：字面文本已经搬进
# prompt_parts，步骤名的来源是标签自己的 ``fn``，这里只留名字，不留第二份内容。
SUMMARY_STEP_NAMES = pp.SUMMARY_STEP_NAMES
RED_LINES = pp.RED_LINES
OUTPUT_SHAPE = pp.OUTPUT_SHAPE

# ---------------------------------------------------------------------------
# 一、把对话切成带编号的句条：模型只回编号，原文由程序回填
# ---------------------------------------------------------------------------

# 说话人标签：数据里是「员工：」「客户：」，别的转写系统可能写作销售/顾问/坐席
_SPEAKERS = ("客户", "顾客", "车主", "员工", "销售", "顾问", "坐席", "客服")
_CUSTOMER_WORDS = frozenset({"客户", "顾客", "车主"})
_TURN_RE = re.compile(
    r"(" + "|".join(_SPEAKERS) + r")\s*[：:]\s*(?=\S)"
)


def split_turns(text: str) -> list[dict]:
    """整段对话 → ``[{"no": 1, "speaker": "客户", "text": "..."}]``。

    编号是「程序能核对证据」的基础：模型说证据在第 12 句，程序就去看第 12 句原文，
    不让它复述（复述会漂），引用越界也一眼可见。

    转写文本里说话人标签常常紧挨着上一句的句号（「…一样了。员工：因为…」），
    所以按标签出现的位置直接切，不要求前面是空白。认不出两个以上标签时退化成
    按行编号 —— 引用机制照样成立，只是分不出谁的发言，prompt 里会告诉模型这一点。
    """
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return []
    marks = list(_TURN_RE.finditer(text))
    turns: list[dict] = []
    if len(marks) >= 2:
        head = text[:marks[0].start()].strip()
        if head:  # 标签之前的前言（时间戳、工单号之类），照样编号保留
            turns.append({"no": 1, "speaker": "未知", "text": head})
        for i, m in enumerate(marks):
            end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
            body = text[m.end():end].strip()
            if body:
                turns.append({"no": len(turns) + 1, "speaker": m.group(1), "text": body})
    else:
        for line in text.split("\n"):
            line = line.strip()
            if line:
                turns.append({"no": len(turns) + 1, "speaker": "未知", "text": line})
    return turns


def is_customer(turn: dict) -> bool:
    """这一句是不是客户方说的 —— 红线「询问≠意向」的判断全靠分清谁在说话。"""
    return turn["speaker"] in _CUSTOMER_WORDS


def speakers_known(turns: list[dict]) -> bool:
    return any(t["speaker"] != "未知" for t in turns)


def turns_block(
    turns: list[dict], *, per_turn_cap: int = 240, staff_only_adjacent: bool = False
) -> tuple[str, dict]:
    """句条 → 给模型看的文本，附裁剪统计。

    两档裁剪都保留原编号（模型引用的是编号，裁掉几句不影响其余编号解析）：

    1. ``per_turn_cap`` 截断单句 —— 员工连珠炮的复述最占字数，先削这个；
    2. ``staff_only_adjacent`` 只留客户发言和紧贴客户的员工发言 —— 绝大多数维度
       只认客户的话，员工自说自话是主要噪声源，字数实在放不下就先删它。
    """
    if not turns:
        return "", {"kept": 0, "dropped": 0, "truncated": 0, "mode": "empty"}
    keep = list(turns)
    if staff_only_adjacent:
        wanted: set[int] = set()
        for i, t in enumerate(turns):
            if is_customer(t) or t["speaker"] == "未知":
                wanted.add(i)
                wanted.update(x for x in (i - 1, i + 1) if 0 <= x < len(turns))
        keep = [t for i, t in enumerate(turns) if i in wanted]
    lines: list[str] = []
    truncated = 0
    for t in keep:
        body = t["text"]
        if per_turn_cap and len(body) > per_turn_cap:
            body = body[:per_turn_cap] + "…"
            truncated += 1
        tag = "客户" if is_customer(t) else t["speaker"]
        lines.append(f"[{t['no']}] {tag}：{body}")
    mode = "customer_adjacent" if staff_only_adjacent else "all"
    return "\n".join(lines), {
        "kept": len(keep),
        "dropped": len(turns) - len(keep),
        "truncated": truncated,
        "mode": f"{mode}@{per_turn_cap}",
    }


def render_turns_within_budget(turns: list[dict], budget: int) -> tuple[str, dict]:
    """在 ``budget`` 字符内把对话渲染出来：先截单句，再砍员工自说自话。

    降级顺序是刻意的 —— 先削字数最多的冗余复述，最后才舍得删整句，
    保证「客户说过什么」永远比「员工说过什么」保留得更完整。
    裁剪会写进 stats，最终进 quality，让下游知道这段对话是被裁过的。
    """
    for cap in (240, 120, 60):
        block, stats = turns_block(turns, per_turn_cap=cap)
        if len(block) <= budget:
            return block, stats
    block, stats = turns_block(turns, per_turn_cap=60, staff_only_adjacent=True)
    if len(block) <= budget:
        return block, stats
    block, stats = turns_block(turns, per_turn_cap=40, staff_only_adjacent=True)
    if len(block) <= budget:
        return block, stats
    # 真放不下：整行丢尾巴（丢之前问到的比之后问到的重要）
    lines = block.split("\n")
    acc: list[str] = []
    used = 0
    for ln in lines:
        if acc and used + len(ln) + 1 > budget:
            break
        acc.append(ln)
        used += len(ln) + 1
    return "\n".join(acc), {**stats, "kept": len(acc),
                            "dropped": stats["dropped"] + (len(lines) - len(acc)),
                            "mode": stats["mode"] + "+cut_tail"}


# ---------------------------------------------------------------------------
# 二、prompt 拼装：文本一律经 prompt_parts 取「生效段」，这里只负责拼
# ---------------------------------------------------------------------------

def _cap_text(d: dict) -> str:
    """一句话讲清这一维允许几个对象，写进 prompt 也用作校验上限。"""
    if d["mode"] == "single":
        return "只允许 1 个对象（多个值里挑最贴合客户主要表达的那个）"
    return f"最多 {d.get('max') or 3} 个对象，每个取值单独一个对象"


def dim_block(d: dict) -> str:
    """一个维度进 prompt 的那一段：原文规则 + 一行取值要求 + 一行条数要求。

    三段都是从「生效维度」生成的 —— 页面改了值域或条数上限，这里和校验器同一步跟上，
    不存在「prompt 说了、程序不认」或者反过来。
    """
    return (
        f"### 维度 {d['id']}（{d['name']}）\n"
        f"{str(d['spec']).strip()}\n"
        f"取值要求：{allowed_text(d)}\n"
        f"条数要求：{_cap_text(d)}\n"
    )


def defs_text(group_key: str, only_ids: list[str] | None = None) -> str:
    return "\n".join(dim_block(pp.get_dim(d)) for d in (only_ids or group_dim_ids(group_key)))


def skeleton_chars() -> int:
    """system 那段固定文本（角色 + 红线 + 输出契约）的字数。"""
    probe_system, _ = build_group_prompt(GROUPS[0]["key"], "")
    return len(probe_system)


def dialogue_budget() -> int:
    """对话能占多少字：总预算 − 固定红线 − 最长那组的维度定义。

    按最坏的一组算，所以任何一组的 prompt 都不会因为「这组定义写得长」而超预算。
    """
    budget = settings.get_int("TAG_PROMPT_CHAR_BUDGET")
    worst = max(len(defs_text(g["key"])) for g in GROUPS)
    return max(500, budget - skeleton_chars() - worst - 200)


def load_dialogue(text: str) -> dict:
    """一次切句 + 渲染，返回 ``{"turns", "turns_text", "stats", "speakers_known"}``。

    每个并行子步各自调用它：切句是纯正则、毫秒级，比把 1.9 万字的对话再复制进
    每一步的结果里划算 —— 步骤正文是按行存库的。
    """
    turns = split_turns(text)
    block, stats = render_turns_within_budget(turns, dialogue_budget())
    return {"turns": turns, "turns_text": block, "stats": stats,
            "speakers_known": speakers_known(turns)}


def build_group_prompt(
    group_key: str,
    turns_text: str,
    *,
    only_ids: list[str] | None = None,
    why: str = "",
    speakers_known: bool = True,
) -> tuple[str, str]:
    """一组（2~5 个）维度的提取 prompt，按段拼装。

    ``only_ids`` + ``why`` 用于定向重试：第一次整组都要，第二次只追问不合格的那几个，
    并把「为什么不合格」原话回灌 —— 比整组重跑省一半字数，也不会把上轮已经判对的
    东西搅黄。

    每一段都走 ``prompt_parts``：节点自己改过用节点的，没改过用 ``extract.*`` 段级的，
    都没有就用代码默认值。所以「所有提取分组统一换一版红线」是一次写入，而「只把 need 这
    组的输出契约改严一点」是另一次写入，两者互不干扰。

    system 有两条路：**存过整份模板**就按模板渲染（顺序、加节、删块都由业务说了算），
    一条都没存就走原来的逐段拼装。两条路共用同一份块清单（``prompt_parts.SYSTEM_MESSAGES``），
    没存过模板时输出与改造前逐字节相同 —— 这一点由单测拿 13 个结点的指纹钉住。

    流程变量不在这里传：``pp.text`` / ``pp.render`` 读的是任务上下文里那份生效值，和
    校验器读值域走的是同一个来源 —— 一次任务的十几个 prompt 若靠参数一层层往下传，
    漏传一处就出现「正文写了新品牌名、校验还按旧值域判」。
    """
    node = f"extract_{group_key}"
    ids = only_ids or group_dim_ids(group_key)
    # 认得出说话人时，「无说话人提示」这一节不进正文 —— 老代码是「不往 blocks 里加」，
    # 模板那条路是「这个槽位取空值」，两种写法都只影响这一节。
    skip = ("unmarked_speakers",) if speakers_known else ()
    tpl = pp.effective_system_template(node)
    if tpl:
        system = pt.render(tpl, pp.system_slot_values(node, skip=skip))
    else:
        system = pp.assemble_system(node, skip=skip)
    hint = ""
    if why:
        hint = "\n" + pp.render(node, "retry_hint", pp.RETRY_HINT, why=why)
    scaffold = pp.raw_text(node, "user_scaffold", pp.EXTRACT_USER_SCAFFOLD)
    user = pp.render(
        node, "user_scaffold", pp.EXTRACT_USER_SCAFFOLD,
        ids=", ".join(ids), dim_defs=defs_text(group_key, only_ids),
        dialogue=turns_text, retry_hint=hint,
    )
    # 提问模板里没写 {retry_hint} 这个槽位时，追问照旧追加在末尾 —— 那是改造前的行为。
    # 写了就按他放的位置插进去，不再追加，否则同一段追问会出现两遍。
    if hint and "{retry_hint}" not in scaffold:
        user += hint
    return system, user


# ---------------------------------------------------------------------------
# 三、修与验：模型输出的「不对」由程序就地改对，改不对的记账
# ---------------------------------------------------------------------------

# 模型爱把多选写成「价格,空间」「价格、空间」
_JOIN_SPLIT = re.compile(r"[，,、;；\n]+")
# 开放式维度：顿号和分号才是清单分隔符，逗号是正常句子里的停顿
_LOOSE_SPLIT = re.compile(r"[、;；\n]+")
_COMMA_SPLIT = re.compile(r"[，,]+")
# 预算写法里的阿拉伯数字：「20多万」「15万左右」「25万」
_BUDGET_NUM = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)\s*(多|几)?\s*万\s*(左右|以内|以下|以上|来)?")
# 文档「提取标准」里逐条写过的汉字说法：八九万→10万内、十来万→10-15万、十七八万→15-20万。
# 只收它写过的这几条，不去猜「二十来万」这种文档没列的表达：认不出就判不合格，
# 交给定向重试去问，比程序自己猜一档更可控。
_BUDGET_CN = {"八九万": 9.0, "十来万": 12.0, "十七八万": 18.0}
# 1720 的合法外部颜色写法：其他(橙色)；容忍写成「其它（橙色）」
_OTHER_COLOR = re.compile(r"^其[他它]\s*[（(](.+?)[)）]$")
# 文档点名的反面写法：把模板占位符原样抄了出来
_PLACEHOLDER_COLOR = re.compile(r"^其[他它]\s*[（(]\s*(具体颜色|颜色名|颜色名称)\s*[)）]$")
_EMPTYISH = ("无", "没有", "None", "null", "N/A", "-", "—")
_BRAND_BAN = ("别克",)


def own_model_names() -> set[str]:
    """本品车型清单（1669 值域去掉「未提及」）—— 1683 的禁词表由它反查。

    不在代码里另写一份别克车型：业务方改车型清单（页面上改 1669 的值域），竞品禁词
    自动跟上 —— 读的是生效值域，不是代码默认值域。
    """
    vals = pp.get_dim("1669").get("values") or []
    return {v for v in vals if v != MISSING_VALUE}


def _match_closed(d: dict, text: str) -> tuple[str | None, str]:
    """一个取值 → 闭集值域里的规范写法。对不上返回 (None, 理由)。"""
    values = d["values"]
    if text in values:
        return text, ""
    aliases = d.get("aliases") or {}
    hit = aliases.get(text)
    if hit:
        return hit, f"同义词归一：{text}→{hit}"
    lowered = {v.lower(): v for v in values}
    if text.lower() in lowered:
        v = lowered[text.lower()]
        return v, f"大小写对齐：{text}→{v}"
    # 「预算大概15-20万」「看下君越这款车」这类夹带：取能互相包住的最长值
    hits = [v for v in values if v != MISSING_VALUE and (v in text or text in v)]
    if hits:
        v = max(hits, key=len)
        return v, f"从「{text}」对齐到取值「{v}」"
    for k, v in aliases.items():
        if k in text:
            return v, f"按同义词表把「{text}」里的「{k}」归到「{v}」"
    return None, f"「{text}」不在取值范围内（{'|'.join(values)}）"


def _canonical_color(d: dict, text: str) -> tuple[str | None, str]:
    """1720 专用：黑/白/灰直给，其余必须写成「其他(颜色名)」，占位符算不合格。"""
    m = _PLACEHOLDER_COLOR.match(text)
    if m:
        return None, "照抄了模板占位符「其他(具体颜色)」，没给出真实颜色"
    m = _OTHER_COLOR.match(text)
    if m:
        inner = m.group(1)
        for c in d.get("colors") or []:
            if c in inner:
                return c, f"「{text}」里其实是{c}色，归到「{c}」"
        return f"其他({inner})", ""
    for c in d.get("colors") or []:
        if text == c:
            return c, ""
    if text == MISSING_VALUE:
        return MISSING_VALUE, ""
    if len(text) <= 8 and not _JOIN_SPLIT.search(text):
        return f"其他({text})", f"「{text}」不是黑白灰，按规则写成「其他({text})」"
    return None, f"「{text}」看不出是哪个颜色，也不符合「其他(颜色名)」写法"


def _banned_rival(text: str) -> str | None:
    """1683（对比车型）混进本品车型 —— 文档明确禁止，返回拦截理由。"""
    for brand in _BRAND_BAN:
        if brand in text:
            return f"竞品维度里出现本品品牌「{brand}」"
    for name in own_model_names():
        if name and name in text:
            return f"竞品维度里出现本品车型「{name}」"
    return None


def _budget_bucket(d: dict, n: float) -> tuple[str | None, str]:
    """按这一维当前生效的值域归位（不做任何金额换算或推测）。

    档位边界（10/15/20 万）是文档「提取标准」里写死的四条，值域却是业务可改的一段：
    页面上把「20万以上」这一档删掉、换成「20-30万」时，按边界算出来的档名已经不在取值
    范围里了。这时候要判不合格、把「值域和分档规则要对齐」说清楚，而不是悄悄落回一个
    模型没被告知的值 —— 那正是「程序给的答案 prompt 里根本没提」那类脏结果的来源。
    """
    if n < 10:
        name = "10万内"
    elif n < 15:
        name = "10-15万"
    elif n < 20:
        name = "15-20万"
    else:
        name = "20万以上"
    values = d.get("values") or []
    if values and name not in values:
        return None, (f"按文档的分档边界算出来该归到「{name}」，但这一档已经不在当前值域"
                      f"（{'|'.join(values)}）里 —— 改了值域要同步改分档规则，别只改一头")
    return name, ""


def _match_budget(d: dict, text: str) -> tuple[str | None, str]:
    """预算区间（``rule="budget"``）：先走值域/同义词，再按数字归位。

    模型爱写「20多万」「十七八万」「预算大概15万左右」，这些都是文档「提取标准」里
    逐条列过的说法 —— 归位用的就是那几条边界，所以是照文档办事，不是推理。
    文档没覆盖的写法（比如只写了个「25 万」又没说档位）照样落到对应档，因为档就是数字范围；
    真认不出数字的，一律交回不合格，让定向重试去问。
    """
    hit, why = _match_closed(d, text)
    if hit is not None:
        return hit, why
    for cn, num in _BUDGET_CN.items():        # 「十七八万」这类文档写过的汉字档
        if cn in text:
            bucket, miss = _budget_bucket(d, num)
            if bucket is None:
                return None, miss
            return bucket, f"按文档的分档边界把「{text}」里的「{cn}」归到「{bucket}」"
    m = _BUDGET_NUM.search(text)
    if not m:
        return None, f"「{text}」既不在取值里，也读不出明确的万位数字"
    n = float(m.group(1))
    if m.group(2):                      # 20多万：够不到下一档也算过了 20
        n += 0.5
    tail = m.group(3) or ""
    if tail in ("左右", "以内", "以下"):   # 「20万以内」按文档属于 15-20万档
        n -= 0.01
    bucket, miss = _budget_bucket(d, n)
    if bucket is None:
        return None, miss
    return bucket, f"按文档的分档边界把「{text}」归到「{bucket}」"


def _canonical_value(d: dict, text: str) -> tuple[str | None, str]:
    """单个取值 → 规范值。禁词、闭集、颜色、预算归位都收在这一个入口。"""
    if not text:
        return None, "空值"
    if d["id"] == "1683":
        ban = _banned_rival(text)
        if ban:
            return None, ban
    rule = d.get("rule")
    if rule == "color":
        return _canonical_color(d, text)
    if rule == "budget":
        return _match_budget(d, text)
    if is_closed(d):
        return _match_closed(d, text)
    # 开放式（1683 竞品、1727 顾虑点）不校验值域，但「无」这种写法收成未提及
    if text in _EMPTYISH:
        return MISSING_VALUE, ""
    return text, ""


def _split_values(d: dict, value: Any) -> tuple[list[str], str]:
    """value 归一成待逐个校验的值串列表，返回 ``(值列表, 拆分说明)``。

    收 list（模型直接给了数组）、收 dict（多包了一层）、收逗号合并串。
    单值维度和颜色维度不拆 —— 颜色写「黑,白」是错的，该整体判不合格回炉，
    而不是程序替它拆成两个颜色。
    开放式维度（竞品、顾虑点）默认只认顿号/分号；逗号是正常汉语停顿，整句拆开会把
    客户的原话弄碎。唯一的例外是「整条值本来就违规」，那时拆一把只为救回合规的那几截。
    """
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()], ""
    if isinstance(value, dict):
        value = value.get("value") or value.get("维度值") or ""
    if not isinstance(value, str):
        value = str(value)
    text = value.strip()
    if not text:
        return [], "空值"
    if d["mode"] == "single" or d.get("rule") in ("color", "budget"):
        return [text], ""
    if d["mode"] == "open":
        parts = [p.strip() for p in _LOOSE_SPLIT.split(text) if p.strip()]
        if len(parts) == 1 and _COMMA_SPLIT.search(parts[0]):
            # 只在「整条会被判死」时才试一次按逗号拆：为的是救回没违规的那几截。
            # 「腾势D9，别克GL8」不拆就整条丢；「价格贵，交付还要等」没有违规，
            # 拆了反而是我们把客户一句完整的话弄碎。判据是违不违规，不是字数。
            kept, _ = _canonical_value(d, parts[0])
            if kept is None:
                parts = [p.strip() for p in _COMMA_SPLIT.split(parts[0]) if p.strip()]
                if len(parts) > 1:
                    return parts, f"整条值违规（{d['name']}），按逗号拆开逐个校验，救回合规的部分"
    else:
        parts = [p.strip() for p in _JOIN_SPLIT.split(text) if p.strip()]
    if len(parts) > 1 and d["mode"] != "open":
        return parts, f"多选维度写成合并值「{text}」，程序按分隔符拆成 {len(parts)} 项"
    return parts, ""


def _norm_refs(item: dict, max_no: int) -> tuple[list[int], list[int]]:
    """refs → 合法编号列表（去重保序）；越界编号挑出来记账。"""
    raw = item.get("refs")
    if raw is None:
        raw = item.get("引用") or item.get("编号") or []
    if isinstance(raw, (str, int)):
        raw = [raw]
    ok: list[int] = []
    bad: list[int] = []
    for x in raw or []:
        for token in re.findall(r"\d+", str(x)):
            n = int(token)
            if 1 <= n <= max_no:
                if n not in ok:
                    ok.append(n)
            else:
                bad.append(n)
    return ok, sorted(set(bad))


def backfill_quotes(turns: list[dict], refs: list[int], verbatim: str = "") -> str:
    """按编号回填原文，多句用 ; 分隔（文档对 original_utterances 的要求）。

    模型没给编号但自己复述了原文时，照它给的收下 —— 我们更想要精确引用，
    但不该为了这一点把整条结果作废。
    """
    by_no = {t["no"]: t for t in turns}
    parts = []
    for n in refs:
        t = by_no.get(n)
        if t:
            parts.append(t["text"] if t["speaker"] == "未知"
                         else f"{t['speaker']}：{t['text']}")
    if parts:
        return ";".join(parts)
    return (verbatim or "").strip()


def _coerce_items(parsed: Any) -> list[dict]:
    """模型返回 → 对象列表：{items:[...]}、裸数组、老 prompt 的 detailed_extraction 都收。"""
    if isinstance(parsed, dict):
        for key in ("items", "detailed_extraction", "results", "维度"):
            v = parsed.get(key)
            if isinstance(v, list):
                return [i for i in v if isinstance(i, dict)]
        nested = [v for v in parsed.values() if isinstance(v, dict) and "value" in v]
        return nested if len(nested) > 1 else [parsed]
    if isinstance(parsed, list):
        return [i for i in parsed if isinstance(i, dict)]
    return []


def _fix_note(raw: str, canon: str, why: str) -> str:
    """程序动过取值时给 remarks 补的一句话；没动过就留空。"""
    if not why:
        return ""
    if canon == raw:
        return why
    return f"程序按取值要求把「{raw}」写成「{canon}」"


def _dim_or_none(did: str) -> dict | None:
    """按编号取生效维度；模型瞎写的编号（不在核对表里）返回 None，由调用方记账丢弃。"""
    try:
        return pp.get_dim(did)
    except KeyError:
        return None


def _pick(
    raw_items: list[dict], group_key: str, turns: list[dict]
) -> tuple[dict[str, list[dict]], list[dict]]:
    """把原始对象逐个校验、就地修，按维度归堆；返回 ``(picked, notes)``。"""
    want = group_dim_ids(group_key)
    notes: list[dict] = []
    picked: dict[str, list[dict]] = {d: [] for d in want}
    max_no = len(turns)
    for raw in raw_items:
        did = str(raw.get("id") or raw.get("编号") or "").strip()
        d = _dim_or_none(did)
        if d is None or d["group"] != group_key:
            if did:
                notes.append({"id": did, "action": "drop", "why": "不是本组的维度编号"})
            continue
        values, split_note = _split_values(d, raw.get("value"))
        if split_note:
            notes.append({"id": did, "action": "split", "why": split_note})
        if not values:
            notes.append({"id": did, "action": "drop",
                          "why": f"取值缺失（{raw.get('value')!r}）"})
            continue
        refs, bad_refs = _norm_refs(raw, max_no)
        if bad_refs:
            notes.append({"id": did, "action": "ref_out_of_range",
                          "why": f"引用编号越界 {bad_refs}（全文 {max_no} 句）"})
        verbatim = str(raw.get("original_utterances") or raw.get("原文") or "").strip()
        remarks = str(raw.get("remarks") or raw.get("说明") or "").strip()
        quote = backfill_quotes(turns, refs, verbatim)
        for v in values:
            canon, why = _canonical_value(d, v)
            if canon is None:
                notes.append({"id": did, "action": "drop", "value": v, "why": why})
                continue
            fixed = _fix_note(v, canon, why)
            if why:
                notes.append({"id": did, "action": "repair", "value": v,
                              "to": canon, "why": why})
            picked[did].append({
                "id": did,
                "dimension": d["name"],
                "is_match": canon != MISSING_VALUE,
                "value": canon,
                "remarks": remarks or fixed,
                "original_utterances": quote,
                "_refs": refs,
            })
    return picked, notes


def _finalize(
    picked: dict[str, list[dict]], group_key: str, notes: list[dict]
) -> tuple[list[dict], list[str]]:
    """按单值/上限/「未提及」去杂的规则定稿，返回 ``(items, 还缺的维度编号)``。"""
    items: list[dict] = []
    missing: list[str] = []
    for did in group_dim_ids(group_key):
        d = pp.get_dim(did)
        got = picked.get(did) or []
        if not got:
            missing.append(did)
            continue
        if d["mode"] == "single":
            if len(got) > 1:
                notes.append({"id": did, "action": "dedupe",
                              "why": f"单值维度给了 {len(got)} 个，留「{got[0]['value']}」"})
            got = got[:1]
        else:
            cap = d.get("max") or 3
            if len(got) > cap:
                notes.append({"id": did, "action": "trim",
                              "why": f"多选维度给了 {len(got)} 个，按上限留前 {cap} 个"})
            got = got[:cap]
            real = [g for g in got if g["value"] != MISSING_VALUE]
            if real and len(real) < len(got):
                notes.append({"id": did, "action": "drop",
                              "why": "多选里混了「未提及」，只留有值的项"})
            got = real or got[:1]
        items.extend(got)
    return items, missing


def repair_items(
    parsed: Any, group_key: str, turns: list[dict]
) -> tuple[list[dict], list[dict], list[str]]:
    """模型返回 → ``(合规对象列表, 修复账本, 仍缺的维度编号)``。

    缺项不在这一步补「未提及」—— 补是核对表那一步的事，这里只负责说清「缺谁、为什么」，
    好让定向重试只追问那几个。
    """
    picked, notes = _pick(_coerce_items(parsed), group_key, turns)
    items, missing = _finalize(picked, group_key, notes)
    return items, notes, missing


def _empty_summary(tag: dict) -> dict:
    """无信息可总结：文档要求 value 为空串、is_match=false。"""
    return {
        "id": tag.get("id") or "",
        "dimension": tag["name"],
        "is_match": False,
        "value": "",
        "remarks": "相关维度均为「未提及」，无可总结内容",
        "original_utterances": "",
    }


def repair_summary(
    parsed: Any, tag: dict, turns: list[dict]
) -> tuple[dict, list[str]]:
    """一个总结标签 → 单个对象。返回 ``(item, 问题清单)``；问题清单非空时值得重试一次。"""
    cand = None
    if isinstance(parsed, dict):
        for key in ("value", "summary", "items", "标签"):
            v = parsed.get(key)
            if isinstance(v, list) and v and isinstance(v[0], dict):
                cand = v[0]
                break
            if isinstance(v, str):
                cand = {"value": v, "remarks": parsed.get("remarks") or "",
                        "refs": parsed.get("refs") or [],
                        "original_utterances": parsed.get("original_utterances") or ""}
                break
        if cand is None and isinstance(parsed.get("value"), (str, int, float)):
            cand = parsed
    elif isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
        cand = parsed[0]
    if cand is None:
        return _empty_summary(tag), ["返回结构不是 {value/summary} 对象，也收不到数组"]

    value = str(cand.get("value") or cand.get("summary") or "").strip()
    refs, bad = _norm_refs(cand, len(turns))
    issues: list[str] = []
    if bad:
        issues.append(f"引用编号越界 {bad}")
    if not value:
        return _empty_summary(tag), issues or ["总结句为空"]
    if len(value) > 600:
        value = value[:600].rstrip() + "…"
        issues.append("总结句超 600 字，程序截到 600")
    quote = backfill_quotes(turns, refs,
                           str(cand.get("original_utterances") or ""))
    if not quote:
        issues.append("既没给证据编号，也没复述原文，证据栏空着")
    return {
        "id": tag.get("id") or "",
        "dimension": tag["name"],
        "is_match": True,
        "value": value,
        "remarks": str(cand.get("remarks") or "").strip(),
        "original_utterances": quote,
        "_refs": refs,
    }, issues


def facts_for_summary(tag: dict, items: list[dict]) -> str:
    """把相关维度的取值 + 证据编号拼成给总结 prompt 的事实清单。"""
    src = [i for i in items if i["id"] in set(tag["dims"])]
    lines = []
    for i in src:
        refs = ",".join(f"[{n}]" for n in (i.get("_refs") or []))
        lines.append(
            f"- {i['id']} {i['dimension']}：{i['value']}"
            + (f"（依据 {refs}）" if refs else "")
            + (f"；说明：{i['remarks']}" if i.get("remarks") else "")
        )
    return "\n".join(lines) if lines else "- （该标签相关的维度全部未提及）"


def related_all_missing(tag: dict, items: list[dict]) -> bool:
    """相关维度是不是全「未提及」—— 是的话没必要再花一次模型调用。"""
    rel = [i for i in items if i["id"] in set(tag["dims"])]
    if not rel:
        return True
    return all(i["value"] == MISSING_VALUE for i in rel)


def build_summary_prompt(tag: dict, facts_text: str, turns_text: str) -> tuple[str, str]:
    """总结标签的 prompt：输入是「已校验的维度取值」，不再让模型回原文重判。

    顺序是刻意的 —— 每个维度先各自判完并补齐，总结只负责把它们串成话。
    原来少维度就是因为让模型在同一次输出里既抽取又总结。

    ``tag`` 传生效标签（``prompt_parts.get_tag``），所以「这个标签要讲什么」在页面上
    改完，下一次调用就用新说法；提问模板里那个 ``{dialogue}`` 也可以被删掉 —— 每个
    总结调用各带一份 1.5 万字对话是实测整条链路一半的输入量，而编号已经随取值列在
    ``{facts}`` 里了，删掉不影响证据回填（原文由程序按编号补）。
    """
    node = summary_node(tag)
    tpl = pp.effective_system_template(node)
    if tpl:
        system = pt.render(tpl, pp.system_slot_values(node))
    else:
        system = pp.assemble_system(node)
    user = pp.render(
        node, "user_scaffold", pp.SUMMARY_USER_SCAFFOLD,
        name=tag["name"], desc=tag["desc"], facts=facts_text, dialogue=turns_text,
    )
    return system, user


def validate_group_shape(parsed: Any, ids: list[str]) -> bool:
    """组级粗校验：至少答了一个我们问的维度。细节交给 ``repair_items``。"""
    got = {str(i.get("id") or "").strip() for i in _coerce_items(parsed)}
    return bool(got & set(ids))


def validate_summary_shape(parsed: Any) -> bool:
    """总结级粗校验：能看出是个带取值字段的对象/数组。"""
    if isinstance(parsed, list):
        return bool(parsed) and all(isinstance(x, dict) for x in parsed)
    if isinstance(parsed, dict):
        return any(k in parsed for k in ("value", "summary", "items", "remarks"))
    return False


# ---------------------------------------------------------------------------
# 四、调用编排：一次整组，不合格再定向追问一轮
# ---------------------------------------------------------------------------

def _row_source(node: str, key: str) -> str:
    """覆盖表里这一段是「哪一层」给的：node / flow / default（读不到就当作没配）。

    段落行的 source 只有这三种，而 ``po.resolve`` 回的是节点名 —— 换算在这份清单里
    已经做过一次，这里直接复用，页面和账上才是同一个口径。
    """
    try:
        rows = {r["key"]: r for r in pp.parts_of(node)}
    except Exception:            # 维度节点没有运行参数段：回落下面几层
        return ""
    return (rows.get(key) or {}).get("source") or ""


def _node_model(node: str) -> str:
    """本节点实际用的模型名：**节点 > 段级 > 设置中心 > ``DASHSCOPE_MODEL`` > .env > 兜底**。

    链路本体在 :mod:`common.node_runtime`（所有流程共用一份），这里只补标签提取
    自己的那一层专属设置项 ``TAG_LLM_MODEL``。返回的一定是个能直接发出去的名字，
    不留空串 —— 「这个模型认不认思考开关」要拿名字去判，拿空串判会认成「不认」，
    于是业务在页面上开了思考、程序却静默不发这个参数。

    账上展示时优先用服务端在 ``usage.model`` 里回的名字：别名（qwen-max 这种）会展开成
    具体某一代，写展开后的才不含糊。
    """
    return nr.model_layers(pp.node_model(node), _row_source(node, "model"),
                           "TAG_LLM_MODEL")[0]


def _thinking_sent(node: str, model: str) -> bool | None:
    """这次真把 ``enable_thinking`` 发给模型了吗；None = 压根没碰这个键。

    节点写「不表态」时跟的是设置中心，而设置中心那个开关只有认这个参数的模型族才吃
    （判定在 ``chat_completion`` 里）。账上要记实际发出去的，不然「配了思考却没生效」
    这种组合在 quality 里看起来和真开了一模一样。链路本体在公共层，这里只喂
    标签提取自己的 ``TAG_LLM_THINKING``。
    """
    return nr.thinking_layers(pp.node_thinking(node), _row_source(node, "thinking"),
                              model, "TAG_LLM_THINKING")[0]


def resolved_runtime(node: str) -> dict:
    """这个节点**下一次调用**会用哪一档：模型名 + 实际发出去的思考开关 + 谁说了算。

    预览接口用它回答「我在这儿存的模型到底用没用上」。正文指纹里刻意不含这两段
    （换档不改一个字，混进去就把真正改过的提示词段淹了），所以页面上只能在这儿说。
    档位来源直接复用清单里那两行运行参数：跟页面上看到的同一个口径，不另算一份 ——
    六层回落（本节点 / 公共段 / 设置中心·标签提取模型 / 设置中心·默认大模型 /
    ``.env`` / 代码兜底）的算法在 :mod:`common.node_runtime`，四条流程共用同一份。
    """
    return nr.resolve_runtime(
        declared_model=pp.node_model(node), model_source=_row_source(node, "model"),
        declared_thinking=pp.node_thinking(node),
        thinking_source=_row_source(node, "thinking"),
        model_key="TAG_LLM_MODEL", thinking_key="TAG_LLM_THINKING")


async def _call(
    system: str, user: str, *, validate, attempts: int | None, node: str = ""
) -> dict:
    """统一走 chat_with_retry：接口报错、JSON 不合法、粗校验不过都由它按次数重跑。

    模型和思考开关按**节点**取：本节点配过用本节点的，没配过用段级（``extract.*``）的，
    还没有才落设置中心（``TAG_LLM_MODEL`` / ``TAG_LLM_THINKING``）。这样「所有提取分组
    留便宜档、所有总结标签走强一档」是两次写入，「只把 money 这组换成 flash」是一次。

    思考模式只有 qwen3.x 这一代吃这个参数（判定在 ``chat_completion`` 里），而且这条
    流程跑在后台、客户看不到中间过程，所以默认关。

    ``usage_out`` 传空桶进去，返回里的 ``usage`` 就是这一次调用（含重试的每遍）真花掉
    的 token —— 之前算成本靠「字数 × 系数」倒推，缓存命中没有只能信文档。
    """
    model = _node_model(node)
    thinking = pp.node_thinking(node)
    if thinking is None:
        thinking = settings.get_bool("TAG_LLM_THINKING")
    return await chat_with_retry(
        system, user,
        model=model,
        temperature=0.1,
        max_retries=attempts or settings.get_int("TAG_LLM_ATTEMPTS"),
        parse=_safe_json,
        validate=validate,
        retry_prompt="上次输出不符合要求，这次严格只输出规定的 JSON 对象。",
        enable_thinking=thinking,
        usage_out={},
    )


def _retry_reason(notes: list[dict], missing: list[str]) -> str:
    """把上一轮的问题写成模型听得懂的一句话，用于定向重试的追问。"""
    parts = []
    for n in notes:
        if n.get("action") in ("drop", "model_failed", "retry_failed"):
            parts.append(f"维度 {n.get('id')}：{n.get('why')}")
    if missing:
        parts.append(f"这些维度一个对象都没给：{', '.join(missing)}")
    seen, uniq = set(), []
    for p in parts:
        if p not in seen:
            seen.add(p)
            uniq.append(p)
    return "；".join(uniq[:8]) or "上一轮没有覆盖到这些维度，或取值不在要求范围内。"


async def extract_group(
    group_key: str, turns: list[dict], turns_text: str, *, attempts: int | None = None
) -> dict:
    """跑一组维度的提取：整组一轮，缺谁追问谁，第二轮还不合格就带着账本交下一步补。

    返回 ``{"group", "items", "notes", "missing", "attempts", "prompt_chars", "model",
    "thinking", "usage"}``。
    这一步不抛错、不返回 fail —— 缺的维度由核对表补「未提及」。把「必须完美」换成
    「必须齐全 + 全程记账」，才是这条流程能稳定把每一项都交回的原因。
    """
    node = f"extract_{group_key}"
    want = group_dim_ids(group_key)
    known = speakers_known(turns)
    notes: list[dict] = []
    raw: list[dict] = []
    prompt_chars = 0
    retry_done = False
    usage: dict = {}

    system, user = build_group_prompt(group_key, turns_text, speakers_known=known)
    prompt_chars += len(system) + len(user)
    res = await _call(system, user,
                      validate=lambda p: validate_group_shape(p, want),
                      attempts=attempts, node=node)
    merge_usage(usage, res.get("usage"))
    if res["ok"]:
        raw = _coerce_items(res["result"])
    else:
        notes.append({"id": ",".join(want), "action": "model_failed",
                      "why": res.get("error") or "模型调用失败"})
    picked, notes1 = _pick(raw, group_key, turns)
    notes.extend(notes1)
    items, missing = _finalize(picked, group_key, notes)

    if missing and settings.get_bool("TAG_TARGETED_RETRY"):
        why = _retry_reason(notes, missing)
        system2, user2 = build_group_prompt(
            group_key, turns_text, only_ids=missing, why=why, speakers_known=known)
        prompt_chars += len(system2) + len(user2)
        retry_done = True
        res2 = await _call(system2, user2,
                           validate=lambda p: validate_group_shape(p, missing),
                           attempts=1, node=node)
        merge_usage(usage, res2.get("usage"))
        if res2["ok"]:
            picked2, notes2 = _pick(_coerce_items(res2["result"]), group_key, turns)
            notes.extend(notes2)
            for did in missing:
                if picked2.get(did):
                    picked[did] = picked2[did]  # 定向那轮说了算
        else:
            notes.append({"id": ",".join(missing), "action": "retry_failed",
                          "why": res2.get("error") or "定向重试仍不合格"})
        items, missing = _finalize(picked, group_key, notes)

    for did in missing:
        notes.append({"id": did, "action": "missing",
                      "why": "两轮都没拿到合格取值，核对表按「未提及」补齐"})

    return {
        "group": group_key,
        "items": items,
        "notes": notes,
        "missing": missing,
        "attempts": res["attempts"] + (1 if missing else 0),
        "prompt_chars": prompt_chars,
        # 服务端回了名字就以它为准：别名展开成哪一代，账上要说实话
        "model": usage.get("model") or _node_model(node),
        # 判定用的是发出去那个名字，不是服务端展开后的名字 —— 参数就是按它决定发不发的
        "thinking": _thinking_sent(node, _node_model(node)),
        "usage": usage,
        # 这一组是按哪一版提示词跑出来的：正文哈希 + 实际生效的覆盖来自哪
        "prompt": pp.prompt_audit(system, user, node),
        **({"retry_prompt": pp.prompt_audit(system2, user2, node)}
           if missing and retry_done else {}),
    }


async def summarize_tag(
    tag_key: str, items: list[dict], turns: list[dict], turns_text: str,
    *, attempts: int | None = None,
) -> dict:
    """跑一个总结标签，返回 ``{"key", "item", "issues", "attempts", "prompt_chars",
    "model", "thinking", "usage"}``。

    相关维度全「未提及」时直接给空标签，不花这次模型调用 —— 这种「跳过」在账上是
    ``usage.calls == 0``，和「调了但一个 token 没回」是两回事，所以照样带 ``usage`` 键。
    """
    tag = pp.get_tag(tag_key)
    node = summary_node(tag)
    usage: dict = {}
    if related_all_missing(tag, items):
        return {"key": tag_key, "item": _empty_summary(tag), "issues": [],
                "attempts": 0, "prompt_chars": 0, "model": _node_model(node),
                "thinking": _thinking_sent(node, _node_model(node)),
                "usage": usage, "skipped": True}
    facts = facts_for_summary(tag, items)
    system, user = build_summary_prompt(tag, facts, turns_text)
    audit = pp.prompt_audit(system, user, node)
    res = await _call(system, user, validate=validate_summary_shape,
                      attempts=attempts, node=node)
    merge_usage(usage, res.get("usage"))
    calls = res["attempts"]
    if not res["ok"]:
        # 一轮里已经按 TAG_LLM_ATTEMPTS 重试过，不再追加修补调用
        item, issues = _empty_summary(tag), [f"模型调用失败：{res.get('error')}"]
    else:
        item, issues = repair_summary(res["result"], tag, turns)
        if issues:
            # 一次修补机会：把问题原话回灌，只补这个标签
            system2 = system + "\n【上次的问题】" + "；".join(issues) + \
                "\n这次按标签要求重写，仍然只输出那个 JSON 对象。\n"
            res2 = await _call(system2, user, validate=validate_summary_shape,
                               attempts=1, node=node)
            merge_usage(usage, res2.get("usage"))
            calls += res2["attempts"]
            if res2["ok"]:
                item2, issues2 = repair_summary(res2["result"], tag, turns)
                if not issues2 or (item2["is_match"] and not item["is_match"]):
                    item, issues = item2, issues2
    return {"key": tag_key, "item": item, "issues": issues,
            "attempts": calls, "prompt_chars": len(system) + len(user),
            "model": usage.get("model") or _node_model(node),
            "thinking": _thinking_sent(node, _node_model(node)),
            "usage": usage, "skipped": False, "prompt": audit}


def usage_ledger(entries: list[dict]) -> dict:
    """把若干次调用的 ``usage`` 合成一份账，进 ``quality.tokens``。

    为什么按模型再分一份：页面现在能让不同节点用不同档（提取走 flash、总结走强一档），
    而这几档的单价差一个数量级 —— 混在一个总数里就没法算钱，也没法回答「这一刀省下多少」。

    ``cached_ratio`` 是这次真正按前缀命中的输入占比。「对话段前置」那一次改动的效果
    就看这一个数，不用等月底对账单。取不到 ``cached_tokens`` 时它是 None 而不是 0：
    网关没回这个字段和「回了 0、缓存一次没命中」是两件完全不同的事。
    """
    total: dict = {"prompt": 0, "completion": 0, "total": 0, "cached": 0,
                   "reasoning": 0, "calls": 0}
    by_model: dict[str, dict] = {}
    has_cached_field = False
    for e in entries:
        usage = e.get("usage") or {}
        if not usage:
            continue
        merge_usage(total, {k: v for k, v in usage.items() if k != "model"})
        if "cached" in usage:
            has_cached_field = True
        name = usage.get("model") or e.get("model") or "（未知模型）"
        # 桶从空开始：网关没回 cached_tokens 时，这一档就不该出现 cached 这个数，
        # 免得读的人把「没统计到」看成「一次没命中」
        bucket = by_model.setdefault(name, {})
        merge_usage(bucket, {k: v for k, v in usage.items() if k != "model"})
    prompt = total.get("prompt") or 0
    return {
        **total,
        "cached_seen": has_cached_field,
        "cached_ratio": (round(total.get("cached", 0) / prompt, 3)
                         if has_cached_field and prompt else None),
        "by_model": by_model,
    }


def count_checklist(items: list[dict]) -> dict:
    """核对表统计：齐不齐、缺谁、有没有跑出一个没登记的 id。"""
    got = {str(i.get("id")) for i in items}
    ids = checklist_ids()
    return {
        "expected": len(ids),
        "present": len(got & set(ids)),
        "missing": [d for d in ids if d not in got],
        "extra": sorted(got - set(ids)),
    }
