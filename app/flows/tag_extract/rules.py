# -*- coding: utf-8 -*-
"""标签提取的规则层 —— 本流程的业务口径 + 通用骨架的接线处。

原来是一份 3.1 万字的 prompt 让模型一次输出 21 个维度 + 7 个总结标签，红线写在
prompt 里靠模型自觉，于是频繁少维度、值域漂移、逗号合并多值。拆成流程之后分工是：

* prompt 只负责「读懂这段对话、给出取值」；
* 齐全性由 ``steps.py`` 的核对表补齐（结构上不可能少维度）；
* 格式由 ``repair_items`` 校验 + 就地修，改不动的记账、交给定向重试；
* 证据由 ``pick_evidence_no`` 从编号里挑出最贴的那一句、再由 ``backfill_quotes`` 回填，
  模型只给编号，不复述原文；一条取值只配一句原文。

2026-11-03 把「跟别克无关的那一半」升进了 :mod:`common.tag_pipeline`：闭集命中与同义词
归一、多值拆分、单值去重、按编号回填证据、整组一轮再定向追问、总结只由已校验取值派生并
当场核对 —— 那是所有标签流程共有的一圈。这个文件剩三样：
**切句与字数预算**（对话怎么进 prompt）、**prompt 拼装**（生效文本经 ``prompt_parts`` 取）、
**三条业务规矩**（1720 的颜色写法、预算按文档的四条边界分档、1683 竞品禁本品车型），
它们以 ``rule`` 名字注册进文件末尾的 ``PIPELINE``，骨架按名字回调。

prompt 的字面文本不在本文件里 —— 角色、红线、输出契约、整份模板、追问模板，以及每个
维度的值域和条数上限，全部经 ``prompt_parts`` 取「生效文本」：没配置时代码默认值原样
拼出来，页面改过哪一段就换哪一段。校验器读的也是同一份生效值（骨架的 ``dim`` 回调就是
``pp.get_dim``），所以业务方加一个取值不必两头改 —— 两头改正是「我明明加了，它非说不
符合取值范围」的来源，也是这份同源不能因为抽公共层就改成外部传值的原因。
"""
from __future__ import annotations

import re
from typing import Any

from common import node_runtime as nr
from common import prompt_template as pt
from common import settings
from common import tag_pipeline as tp
from common.llm_client import (
    _safe_json,
    chat_with_retry,
)

from . import prompt_parts as pp
from .dimensions import (
    GROUPS,
    MISSING_VALUE,
    allowed_text,
    checklist_ids,
    fallback_item,
    group_dim_ids,
    # is_closed 在这里只是转出：单测直接点 rules.is_closed，判据本体在骨架里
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
# 三、修与验：通用的那部分在 common.tag_pipeline，这里只留业务口径的 handler
# ---------------------------------------------------------------------------
# 值域命中、同义词归一、大小写对齐、多值拆分、按编号回填证据、单值去重、多选截断 ——
# 这些跟别克没关系，跟「这一维的取值该怎么写」才有关系，全部搬进公共骨架。
# 留在这一个文件里的是三条业务规矩：颜色写法（1720）、预算分档（文档写死的四条边界）、
# 竞品维度不许出现本品车型（1683）。它们以 ``rule`` 名字注册进 ``PIPELINE``，骨架按名字
# 回调 —— 「先跑通用方法、特殊要求在后面处理」就是这个注册动作。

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
_BRAND_BAN = ("别克",)


def own_model_names() -> set[str]:
    """本品车型清单（1669 值域去掉「未提及」）—— 1683 的禁词表由它反查。

    不在代码里另写一份别克车型：业务方改车型清单（页面上改 1669 的值域），竞品禁词
    自动跟上 —— 读的是生效值域，不是代码默认值域。
    """
    vals = pp.get_dim("1669").get("values") or []
    return {v for v in vals if v != MISSING_VALUE}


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
    if len(text) <= 8 and not tp.JOIN_SPLIT.search(text):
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
    hit, why = tp.match_closed(d, text, MISSING_VALUE)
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
    """单个取值 → 规范值。分发顺序（先否决、再 rule、最后闭集）在公共骨架里。

    骨架声明 ``PIPELINE`` 在文件末尾（它要引用 prompt 构造、档位解析、调用编排这些
    后定义的函数），这里按当前模块属性取它，不在 import 时抓引用。
    """
    return tp.canonical_value(PIPELINE, d, text)


def _split_values(d: dict, value: Any) -> tuple[list[str], str]:
    """value 归一成待逐个校验的值串列表，返回 ``(值列表, 拆分说明)``。"""
    return tp.split_values(PIPELINE, d, value)


def _norm_refs(item: dict, max_no: int) -> tuple[list[int], list[int]]:
    """refs → 合法编号列表（去重保序）；越界编号挑出来记账。"""
    return tp.norm_refs(item, max_no)


def _norm_ref_groups(item: dict, max_no: int) -> tuple[list[int], list[int], list[int]]:
    """refs / supporting_refs 分开收成两组合法编号，第三个返回值是越界账。"""
    return tp.norm_ref_groups(item, max_no)


def pick_evidence_no(
    turns: list[dict], cited: list[int], primary: list[int],
    value: str = "", remarks: str = ""
) -> int | None:
    """候选编号里挑出业务只看这一句就够的那一条；挑不出返回 None。"""
    return tp.pick_evidence_no(turns, cited, primary, value, remarks)


def backfill_quotes(turns: list[dict], refs: list[int], verbatim: str = "") -> str:
    """按编号回填原文，多句用 ; 分隔（文档对 original_utterances 的要求）。

    提取那一侧现在只传一个编号：一条取值配一句最贴的原文。多句那条路是给总结和
    「业务把输出契约改回多句」留的。
    """
    return tp.backfill_quotes(turns, refs, verbatim)


def _coerce_items(parsed: Any) -> list[dict]:
    """模型返回 → 对象列表：{items:[...]}、裸数组、老 prompt 的外层键都收。"""
    return tp.coerce_items(parsed)


def _fix_note(raw: str, canon: str, why: str) -> str:
    """程序动过取值时给 remarks 补的一句话；没动过就留空。"""
    return tp.fix_note(raw, canon, why)


def _dim_or_none(did: str) -> dict | None:
    """按编号取生效维度；模型瞎写的编号（不在核对表里）返回 None，由调用方记账丢弃。"""
    return PIPELINE.dim_or_none(did)


def _group_unit(group_key: str) -> dict:
    return next(g for g in GROUPS if g["key"] == group_key)


def _pick(
    raw_items: list[dict], group_key: str, turns: list[dict]
) -> tuple[dict[str, list[dict]], list[dict]]:
    """把原始对象逐个校验、就地修，按维度归堆；返回 ``(picked, notes)``。"""
    return tp.pick_items(PIPELINE, raw_items, _group_unit(group_key), turns)


def _finalize(
    picked: dict[str, list[dict]], group_key: str, notes: list[dict]
) -> tuple[list[dict], list[str]]:
    """按单值/上限/「未提及」去杂的规则定稿，返回 ``(items, 还缺的维度编号)``。"""
    return tp.finalize_items(PIPELINE, picked, _group_unit(group_key), notes)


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


def repair_summary(
    parsed: Any, tag: dict, turns: list[dict]
) -> tuple[dict, list[str]]:
    """一个总结标签 → 单个对象。返回 ``(item, 问题清单)``；问题清单非空时值得重试一次。"""
    return tp.repair_summary(PIPELINE, parsed, tag, turns)


def facts_for_summary(tag: dict, items: list[dict]) -> str:
    """相关维度的**已校验取值** → 总结唯一能读到的事实（不放 remarks，也不放编号）。"""
    return tp.facts_for_summary(PIPELINE, tag, items)


def audit_summary(text: str, facts_text: str, items: list[dict]) -> list[str]:
    """总结句 vs 已校验取值，列出「清单里找不到出处的说法」。"""
    return tp.audit_summary(PIPELINE, text, facts_text, items)


def related_all_missing(tag: dict, items: list[dict]) -> bool:
    """相关维度是不是全「未提及」—— 是的话没必要再花一次模型调用。"""
    return tp.related_all_missing(PIPELINE, tag, items)


def build_summary_prompt(tag: dict, facts_text: str, turns_text: str) -> tuple[str, str]:
    """总结标签的 prompt：输入是「已校验的维度取值」，不再让模型回原文重判。

    顺序是刻意的 —— 每个维度先各自判完并补齐，总结只负责把它们串成话。
    原来少维度就是因为让模型在同一次输出里既抽取又总结。

    ``tag`` 传生效标签（``prompt_parts.get_tag``），所以「这个标签要讲什么」在页面上
    改完，下一次调用就用新说法；提问模板里那个 ``{dialogue}`` 也可以被删掉 —— 每个
    总结调用各带一份 1.5 万字对话是实测整条链路一半的输入量，而 ``{facts}`` 只有已校验
    的取值（实测七个标签合计 498 字，同一份对话改前带 remarks 是 2,991 字），删掉原文不改变任何结论，只改变账单。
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


validate_group_shape = tp.validate_group_shape


validate_summary_shape = tp.validate_summary_shape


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


def _llm_for(node: str) -> dict:
    """这一次调用打给谁、``enable_thinking`` 发不发、账上记哪一档。

    三个字段分开是必要的：「页面上配了思考但这个模型族不认这个键」在账上必须和真开了
    区分得开。回落链（本节点 > 段级 > 设置中心 ``TAG_LLM_MODEL`` > 默认大模型 > ``.env``
    > 兜底）的本体在 :mod:`common.node_runtime`，这里只喂标签提取自己的两个专属键。
    """
    model = _node_model(node)
    thinking = pp.node_thinking(node)
    if thinking is None:
        thinking = settings.get_bool("TAG_LLM_THINKING")
    return {"model": model, "thinking": thinking,
            "thinking_sent": _thinking_sent(node, model)}


async def _call(
    system: str, user: str, *, validate, attempts: int | None, node: str = ""
) -> dict:
    """统一走 chat_with_retry：接口报错、JSON 不合法、粗校验不过都由它按次数重跑。

    模型和思考开关按**节点**取：本节点配过用本节点的，没配过用段级（``extract.*``）的，
    还没有才落设置中心（``TAG_LLM_MODEL`` / ``TAG_LLM_THINKING``）。这样「所有提取分组
    留便宜档、所有总结标签走强一档」是两次写入，「只把 money 这组换成 flash」是一次。

    思考模式只有 qwen3.x 这一代吃这个参数（判定在 ``chat_completion`` 里），而且这条
    流程跑在后台、客户看不到中间过程，所以默认关。

    ``usage_out`` 传空桶进去，返回里的 ``usage`` 就是这一次调用（含重试的每一遍）真花掉
    的 token —— 之前算成本靠「字数 × 系数」倒推，缓存命中没有只能信文档。
    """
    runtime = _llm_for(node)
    return await chat_with_retry(
        system, user,
        model=runtime["model"],
        temperature=0.1,
        max_retries=attempts or settings.get_int("TAG_LLM_ATTEMPTS"),
        parse=_safe_json,
        validate=validate,
        retry_prompt="上次输出不符合要求，这次严格只输出规定的 JSON 对象。",
        enable_thinking=runtime["thinking"],
        usage_out={},
    )


async def extract_group(
    group_key: str, turns: list[dict], turns_text: str, *, attempts: int | None = None
) -> dict:
    """跑一组维度的提取，返回 ``{"group", "items", "notes", "missing", "attempts",
    "prompt_chars", "model", "thinking", "usage", "prompt"}``。

    骨架是 ``PIPELINE.run_extract_unit``：整组一轮、缺谁追问谁、第二轮还不合格就带着
    账本交下一步补。这一步不抛错、不返回 fail —— 缺的维度由核对表补「未提及」。
    """
    return await PIPELINE.run_extract_unit(
        _group_unit(group_key), turns, turns_text, attempts=attempts)


async def summarize_tag(
    tag_key: str, items: list[dict], turns: list[dict], turns_text: str,
    *, attempts: int | None = None,
) -> dict:
    """跑一个总结标签，返回 ``{"key", "item", "issues", "attempts", "prompt_chars",
    "model", "thinking", "usage", "skipped", "prompt"}``。

    骨架是 ``PIPELINE.run_summary_unit``：相关维度全「未提及」直接跳过、只读已校验取值、
    写完当场核对、不干净给一次重写机会。
    """
    return await PIPELINE.run_summary_unit(
        {"key": tag_key}, items, turns, turns_text, attempts=attempts)


def checklist_merge(by_step: dict[str, dict]) -> tuple[list[dict], list[dict], list[dict]]:
    """核对表补齐：返回 ``(逐项落位的取值, 补了谁的账, 整组修复账本)``。

    「哪几组参与合并」留在步骤里（那是分组数据），怎么落位、缺了给什么兜底值、
    为什么缺 —— 通用骨架知道，兜底值和生效值域由这条流程经 ``PIPELINE`` 的回调供给。
    """
    return PIPELINE.checklist_merge(by_step)


def usage_ledger(entries: list[dict]) -> dict:
    """若干次调用的 token 合账；``cached_ratio`` 那个「没统计到 ≠ 一次没命中」在公共层。"""
    return tp.usage_ledger(entries)


def count_checklist(items: list[dict]) -> dict:
    """核对表统计：齐不齐、缺谁、有没有跑出一个没登记的 id。"""
    return tp.count_checklist(items, checklist_ids())


# ---------------------------------------------------------------------------
# 六、骨架声明：通用层不知道别克、不知道颜色、不知道这 21 个维度
# ---------------------------------------------------------------------------
# 这一个对象就是「标签抽取的结构」在本流程的落点：值域读哪一份、prompt 谁拼、特殊规矩
# 是哪几个 handler、模型档位怎么算，全部在这里一次讲完。业务独有的三条规矩（颜色写法、
# 预算分档、竞品禁本品）以 ``rule`` 名字注册进去，骨架按名字回调 —— 「先跑通用方法、
# 特殊要求在它之后做」就是这个注册动作，不是往公共层加 if。
#
# ``llm`` / ``call`` 传 lambda 而不是函数名是有意的：骨架每次调用都回读本模块的当前
# 属性，所以单测打桩 ``rules._call = fake`` 打得动，「节点相关方法」那页改过的实现也
# 当场生效。直接传函数名等于在 import 时抓了一份引用，桩就白打了。


PIPELINE = tp.Pipeline(
    missing=MISSING_VALUE,
    dim=pp.get_dim,
    ids_for=group_dim_ids,
    checklist_ids=checklist_ids,
    fallback_item=fallback_item,
    rules={"color": _canonical_color, "budget": _match_budget},
    forbid=lambda d, t: _banned_rival(t) if d["id"] == "1683" else None,
    single_rules=("color", "budget"),
    build_prompt=build_group_prompt,
    build_summary_prompt=build_summary_prompt,
    prompt_kwargs=lambda turns: {"speakers_known": speakers_known(turns)},
    tag_of=pp.get_tag,
    node_of_tag=summary_node,
    llm=lambda node: _llm_for(node),
    call=lambda system, user, **kw: _call(system, user, **kw),
    prompt_audit=pp.prompt_audit,
    attempts_key="TAG_LLM_ATTEMPTS",
    retry_key="TAG_TARGETED_RETRY",
)
