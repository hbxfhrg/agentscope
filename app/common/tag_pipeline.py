# -*- coding: utf-8 -*-
"""标签抽取与总结的通用骨架 —— 「接收文本 → 取维度 → 调模型 → 处理返回 JSON」这一圈。

为什么从 ``flows/tag_extract`` 里抽出来：那条流程跑通之后，「一次调用判一组、缺谁追问
谁、还不合格就带着账本交下一步补」这套编排跟别克、颜色、21 个维度其实没关系 ——
它只认三件事：**单位清单**（一组要哪些维度、一个标签读哪些维度）、**维度契约**
（``id`` / ``name`` / ``values`` / ``aliases`` / ``mode`` / ``max`` / ``spec`` / ``rule``）、
**生效提示词与档位从哪儿来**。剩下的「这一维的取值该怎么写」全部由流程注册进来的
handler 说话。2026-11-03 之前这段在流程目录里写了 1141 行，而文本质检和工牌质检各自
抄了一份 45 行的「模型→JSON→失败降级」，两边都没有值域校验、也没有总结一致性核对 ——
抄的是形式，不是骨架。

**特殊要求在骨架之后做，不改骨架**：颜色写成「其他(橙色)」、预算按 10/15/20 万分档、
竞品维度不许出现本品车型，这些都是流程在 ``rules`` / ``forbid`` 里注册的函数，通用层
按 ``rule`` 名字回调它们。想再加一条规矩，是再注册一个 handler，不是往这里加 ``if``。

刻意留在流程里的东西：提示词字面文本（含整份模板与分段覆盖）、维度和分组数据、
模型档位与思考开关的六层回落链、字数预算怎么算。通用层一律经回调读它们，所以
「校验器读的值域」和「prompt 里写的值域」还是同一个来源 —— 那份同源是业务方
「我明明加了取值，它非说不符合范围」的唯一解药，不能因为抽层就改成外部传参。

用法（流程的 ``rules.py`` 里二三十行声明 + 同名门面）::

    PIPELINE = tag_pipeline.Pipeline(
        missing=MISSING_VALUE, dim=pp.get_dim, ids_for=group_dim_ids,
        checklist_ids=checklist_ids, fallback_item=fallback_item,
        rules={"color": _canonical_color, "budget": _match_budget},
        forbid=_banned_rival, single_rules=("color", "budget"),
        build_prompt=build_group_prompt, build_summary_prompt=build_summary_prompt,
        prompt_kwargs=lambda turns: {"speakers_known": speakers_known(turns)},
        llm=_llm_for, prompt_audit=pp.prompt_audit,
        tag_of=pp.get_tag, node_of_tag=summary_node,
        attempts_key="TAG_LLM_ATTEMPTS", retry_key="TAG_TARGETED_RETRY",
    )
    out = await PIPELINE.run_extract_unit(group, turns, turns_text)
"""
from __future__ import annotations

import re
from typing import Any, Callable

from common import settings
from common.llm_client import _safe_json, chat_with_retry, merge_usage

# ---------------------------------------------------------------------------
# 一、维度契约：通用层认的字段名就这几个
# ---------------------------------------------------------------------------
# mode 只能是 single / multi / open：single 只留一个对象、multi 按 max 截、
# open 不校验值域（只看有没有内容）。rule 是流程注册的归一化 handler 名字，没写就按
# values 有没有决定闭不闭集。fallback 是核对表补齐时这一维自己的兜底值。

MULTI_CAP_DEFAULT = 3          # 多选维度没写 max 时的条数上限
# 一条取值除了主证据那一句，最多还能再带几句辅助证据。上限只写在这一处：提示词里那句
# 「最多 N 个」引用它现算，程序截编号也读它 —— 不然就是「页面上写 3 个、程序按 5 个收」
# 那种两份事实的老坑。
SUPPORTING_REFS_MAX = 3

# 模型爱把多选写成「价格,空间」「价格、空间」
JOIN_SPLIT = re.compile(r"[，,、;；\n]+")
# 开放式维度：顿号和分号才是清单分隔符，逗号是正常句子里的停顿
LOOSE_SPLIT = re.compile(r"[、;；\n]+")
COMMA_SPLIT = re.compile(r"[，,]+")
# 空值写法：模型给「无」等于没说，统一收成流程声明的未提及哨兵
EMPTYISH = ("无", "没有", "None", "null", "N/A", "-", "—")

# 一次调用的重试回灌语。写在这里而不是 prompt 模板里，因为模板是业务能改的正文，
# 这一句是程序自己的追问。
DEFAULT_RETRY_PROMPT = "上次输出不符合要求，这次严格只输出规定的 JSON 对象。"

# 模型爱给的外层包装键：提取项列表 / 总结句
ITEM_LIST_KEYS = ("items", "detailed_extraction", "results", "维度")
# 证据编号的两组键名：中文键是老 prompt 的写法，一起收，别让换语言变成丢证据
REF_KEYS = ("refs", "引用", "编号", "主证据")
SUPPORT_KEYS = ("supporting_refs", "辅助编号", "其余编号")
SUMMARY_VALUE_KEYS = ("value", "summary", "items", "标签")
SUMMARY_SHAPE_KEYS = ("value", "summary", "items", "remarks")


def is_closed(d: dict) -> bool:
    """有 ``values`` 清单才做值域校验；开放式只看有没有内容。"""
    return bool(d.get("values"))


# ---------------------------------------------------------------------------
# 二、取值归一：闭集命中 → 同义词 → 大小写 → 包含式对齐
# ---------------------------------------------------------------------------

def match_closed(d: dict, text: str, missing: str = "") -> tuple[str | None, str]:
    """一个取值 → 值域里的规范写法。对不上返回 ``(None, 理由)``。"""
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
    hits = [v for v in values if v != missing and (v in text or text in v)]
    if hits:
        v = max(hits, key=len)
        return v, f"从「{text}」对齐到取值「{v}」"
    for k, v in aliases.items():
        if k in text:
            return v, f"按同义词表把「{text}」里的「{k}」归到「{v}」"
    return None, f"「{text}」不在取值范围内（{'|'.join(values)}）"


def canonical_value(spec: "Pipeline", d: dict, text: str) -> tuple[str | None, str]:
    """单个取值 → 规范值。禁词、流程注册的 rule、通用闭集校验都收在这一个入口。

    分发顺序是刻意的：先给流程一次**否决**的机会（``forbid``，比如竞品维度里不许出现
    本品车型），再按 ``rule`` 找注册的 handler，最后才落到通用闭集校验。反过来写的话，
    禁词会被闭集那步「不在取值范围内」盖掉，业务看到的理由就说错了对象。
    """
    if not text:
        return None, "空值"
    ban = spec.forbid(d, text)
    if ban:
        return None, ban
    handler = spec.rules.get(d.get("rule") or "")
    if handler:
        return handler(d, text)
    if is_closed(d):
        return match_closed(d, text, spec.missing)
    # 开放式维度不校验值域，但「无」这种写法收成未提及
    if text in spec.emptyish:
        return spec.missing, ""
    return text, ""


def split_values(spec: "Pipeline", d: dict, value: Any) -> tuple[list[str], str]:
    """value 归一成待逐个校验的值串列表，返回 ``(值列表, 拆分说明)``。

    收 list（模型直接给了数组）、收 dict（多包了一层）、收逗号合并串。
    单值维度和注册成「单值语义」的 rule 不拆 —— 颜色写「黑,白」是错的，该整体判不合格
    回炉，而不是程序替它拆成两个颜色。
    开放式维度默认只认顿号/分号；逗号是正常汉语停顿，整句拆开会把客户的原话弄碎。
    唯一的例外是「整条值本来就违规」，那时拆一把只为救回合规的那几截。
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
    if d["mode"] == "single" or d.get("rule") in spec.single_rules:
        return [text], ""
    if d["mode"] == "open":
        parts = [p.strip() for p in LOOSE_SPLIT.split(text) if p.strip()]
        if len(parts) == 1 and COMMA_SPLIT.search(parts[0]):
            # 只在「整条会被判死」时才试一次按逗号拆：为的是救回没违规的那几截。
            # 不拆就整条丢；没有违规就整句留着 —— 判据是违不违规，不是字数。
            kept, _ = canonical_value(spec, d, parts[0])
            if kept is None:
                parts = [p.strip() for p in COMMA_SPLIT.split(parts[0]) if p.strip()]
                if len(parts) > 1:
                    return parts, (f"整条值违规（{d['name']}），按逗号拆开逐个校验，"
                                   f"救回合规的部分")
    else:
        parts = [p.strip() for p in JOIN_SPLIT.split(text) if p.strip()]
    if len(parts) > 1 and d["mode"] != "open":
        return parts, f"多选维度写成合并值「{text}」，程序按分隔符拆成 {len(parts)} 项"
    return parts, ""


def _numbers(raw: Any) -> list[int]:
    """whatever → 编号序列：单个数字、字符串「[284]」、混着标点的列表都收。"""
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        out: list[int] = []
        for x in raw:
            out.extend(_numbers(x))
        return out
    return [int(t) for t in re.findall(r"\d+", str(raw))]


def _first_key(item: dict, keys: tuple[str, ...]) -> Any:
    for k in keys:
        if item.get(k) is not None:
            return item.get(k)
    return None


def norm_ref_groups(
    item: dict, max_no: int
) -> tuple[list[int], list[int], list[int]]:
    """``refs`` 和 ``supporting_refs`` 分开收成两组合法编号，另给越界账。

    分开是因为这两组不是一回事：提示词要求 ``refs`` 只放「最能佐证这个取值的那一句」，
    那一个编号就是模型自己下的判断；``supporting_refs`` 只是补充。合成一个列表之后，
    「模型说就是这句」和「模型一口气把编号抄到底」这两种情况就没法区分了 —— 而程序挑
    主证据正好要区分它们。
    """
    def leg(raw: Any) -> tuple[list[int], list[int]]:
        ok: list[int] = []
        bad: list[int] = []
        for n in _numbers(raw):
            if 1 <= n <= max_no:
                if n not in ok:
                    ok.append(n)
            else:
                bad.append(n)
        return ok, bad

    primary, bad1 = leg(_first_key(item, REF_KEYS))
    extra, bad2 = leg(_first_key(item, SUPPORT_KEYS))
    return primary, extra, sorted(set(bad1 + bad2))


def norm_refs(item: dict, max_no: int) -> tuple[list[int], list[int]]:
    """refs → 合法编号列表（去重保序，主证据在前）；越界编号挑出来记账。"""
    primary, extra, bad = norm_ref_groups(item, max_no)
    seen: list[int] = []
    for n in primary + extra:
        if n not in seen:
            seen.append(n)
    return seen, bad


REMARK_NO = re.compile(r"\[(\d{1,4})\]")

# 说明里那种 ``[293]`` 是给程序挑证据用的（pick_evidence_no 第二级信号），不是给业务看的：
# 实测 336 句 remarks 里 80 句（23%）带它，而同一份结果里 ``evidence_ref`` 已经把这个编号
# 单独给了一份 —— 正文里再夹一次，业务读到的是「客户在[404]提到…」这种没人看得懂的话。
# 所以信号读完之后、写出去之前把标记删掉，只删 ``[纯数字]``，不动中文引号那些内容。
def strip_ref_marks(text: str) -> str:
    out = REMARK_NO.sub("", str(text or ""))
    out = re.sub(r"\s{2,}", " ", out)
    # 删完容易留下「说过  。」这种断口：标点前后的悬空空格一起收掉
    out = re.sub(r"\s+([，。；、])", r"\1", out)
    return re.sub(r"([，。；、])\s+", r"\1", out).strip()


# 说明写给业务的是一句结论，不是思考过程。实测 336 句 remarks 的字数分布是 p50=40、
# p90=71、最长 1,109 —— 尾部那几段是「……故判定为未提及」这种自问自答，业务读不动。
# 这一句是**只写进提示词的口径**，程序不按它截：上一版做过「超过 50 字就截到一句能说完
# 的话」，实测确实只截到 2 条，但业务读到的是半句被劈开的话，比长更莫名（2026-11-04 拍板
# 撤掉）。所以这里只留一个数给提示词现算，长话靠「挑重点 + 未提及别论证」那两句要求管。
REMARK_MAX_CHARS = 50


def pick_evidence_no(
    turns: list[dict], cited: list[int], primary: list[int],
    value: str = "", remarks: str = ""
) -> int | None:
    """从候选编号里挑出「业务只看这一句就够」的那一条。

    编号是模型照抄出现顺序给的（实测三条任务里升序占 21/21、22/23、24/25），所以列表第一
    个是「最早那句」，不是「最贴那句」。按信号强弱往下退：

    1. ``refs`` 里就一个编号 —— 那是模型按契约自己挑的主证据，程序不替它改；
    2. 说明里点了 ``[284]`` 且这个编号在候选里 —— 模型自己说依据是这句，实测对上率
       8/9、14/14、12/13，是最强的兜底信号；
    3. 正文里出现取值原词的 —— 客户嘴上就说了这个词，业务一眼对得上；多句命中先客户后
       员工、取最短（长句里那句往往是复述）；
    4. 客户说的第一句 —— 红线 B 只认客户；整组证据全是员工的话，才退到候选里的第一句。
    """
    if not cited:
        return None
    if len(primary) == 1 and primary[0] in cited:
        return primary[0]
    by_no = {t["no"]: t for t in turns}

    def text_of(no: int) -> str:
        return str((by_no.get(no) or {}).get("text") or "")

    def is_customer(no: int) -> bool:
        return (by_no.get(no) or {}).get("speaker") == "客户"

    for token in REMARK_NO.findall(str(remarks or "")):
        if int(token) in cited:
            return int(token)
    if value:
        hit = [n for n in cited if value in text_of(n)]
        if hit:
            pool = [n for n in hit if is_customer(n)] or hit
            return min(pool, key=lambda n: len(text_of(n)))
    cust = [n for n in cited if is_customer(n)]
    return (cust or cited)[0]


def backfill_quotes(turns: list[dict], refs: list[int], verbatim: str = "") -> str:
    """按编号回填原文，多句用 ; 分隔；模型自己复述了原文就照它给的收下。

    提取那一侧现在只传一个编号进来（证据只留最贴的那一句），多句拼接这条路是给总结、
    给「业务在页面上把契约改回多句」留的。我们更想要精确引用，但不该为了这一点把整条
    结果作废。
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


def coerce_items(parsed: Any) -> list[dict]:
    """模型返回 → 对象列表：``{items:[...]}``、裸数组、老 prompt 的外层键都收。"""
    if isinstance(parsed, dict):
        for key in ITEM_LIST_KEYS:
            v = parsed.get(key)
            if isinstance(v, list):
                return [i for i in v if isinstance(i, dict)]
        nested = [v for v in parsed.values() if isinstance(v, dict) and "value" in v]
        return nested if len(nested) > 1 else [parsed]
    if isinstance(parsed, list):
        return [i for i in parsed if isinstance(i, dict)]
    return []


def fix_note(raw: str, canon: str, why: str) -> str:
    """程序动过取值时给 remarks 补的一句话；没动过就留空。"""
    if not why:
        return ""
    if canon == raw:
        return why
    return f"程序按取值要求把「{raw}」写成「{canon}」"


# ---------------------------------------------------------------------------
# 三、逐个对象校验、就地修、按维度归堆定稿
# ---------------------------------------------------------------------------

def pick_items(
    spec: "Pipeline", raw_items: list[dict], unit: dict, turns: list[dict]
) -> tuple[dict[str, list[dict]], list[dict]]:
    """把原始对象逐个校验、就地修，按维度归堆；返回 ``(picked, notes)``。

    ``notes`` 是全程记账（``split`` / ``repair`` / ``drop`` / ``ref_out_of_range`` /
    ``ref_capped``），下一步的定向追问和最终 ``quality.repairs`` 都读它 —— 程序动过哪儿
    必须看得见。
    """
    unit_key = unit["key"]
    want = spec.ids_for(unit_key)
    notes: list[dict] = []
    picked: dict[str, list[dict]] = {d: [] for d in want}
    max_no = len(turns)
    for raw in raw_items:
        did = str(raw.get("id") or raw.get("编号") or "").strip()
        d = spec.dim_or_none(did)
        if d is None or spec.group_of(d) != unit_key:
            if did:
                notes.append({"id": did, "action": "drop", "why": "不是本组的维度编号"})
            continue
        values, split_note = split_values(spec, d, raw.get("value"))
        if split_note:
            notes.append({"id": did, "action": "split", "why": split_note})
        if not values:
            notes.append({"id": did, "action": "drop",
                          "why": f"取值缺失（{raw.get('value')!r}）"})
            continue
        primary, extra, bad_refs = norm_ref_groups(raw, max_no)
        if bad_refs:
            notes.append({"id": did, "action": "ref_out_of_range",
                          "why": f"引用编号越界 {bad_refs}（全文 {max_no} 句）"})
        cited = primary + [n for n in extra if n not in primary]
        cited = cited[: 1 + SUPPORTING_REFS_MAX]
        if len(primary) + len(extra) > len(cited):
            notes.append({"id": did, "action": "ref_capped",
                          "why": f"模型给了 {len(primary) + len(extra)} 个编号，"
                                 f"只留主证据 1 句 + 辅助 {SUPPORTING_REFS_MAX} 句"})
        verbatim = str(raw.get("original_utterances") or raw.get("原文") or "").strip()
        remarks = str(raw.get("remarks") or raw.get("说明") or "").strip()
        # 挑证据读的是模型原话（含 ``[编号]``），删标记要在挑完之后做。
        said = strip_ref_marks(remarks)
        for v in values:
            canon, why = canonical_value(spec, d, v)
            if canon is None:
                notes.append({"id": did, "action": "drop", "value": v, "why": why})
                continue
            fixed = fix_note(v, canon, why)
            if why:
                notes.append({"id": did, "action": "repair", "value": v,
                              "to": canon, "why": why})
            # 一句取值配一句证据：多选拆成几项，就各自去候选编号里挑证明自己那一个值的
            # 那句，而不是几项共用一堆原文 —— 业务读的是「这条取值从哪来」。
            real = canon if canon != spec.missing else ""
            no = pick_evidence_no(turns, cited, primary, real, remarks)
            picked[did].append({
                "id": did,
                "dimension": d["name"],
                "is_match": canon != spec.missing,
                "value": canon,
                "remarks": said or fixed,
                "original_utterances": backfill_quotes(turns, [no] if no else [], verbatim),
                "_refs": cited,
                "_primary": no,
            })
    return picked, notes


def finalize_items(
    spec: "Pipeline", picked: dict[str, list[dict]], unit: dict, notes: list[dict]
) -> tuple[list[dict], list[str]]:
    """按单值/上限/未提及去杂的规则定稿，返回 ``(items, 还缺的维度编号)``。"""
    items: list[dict] = []
    missing: list[str] = []
    for did in spec.ids_for(unit["key"]):
        d = spec.dim(did)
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
            # 同一个取值被写成两条是实测形态：模型会在第二轮里补一句「重复项检查，
            # 确保唯一性。已提取」，把同一条再交一遍。取值相同的只留证据多的那条，
            # 不然下游按维度读数的业务看到的是复读。
            kept: dict[str, dict] = {}
            dupes = 0
            for g in got:
                prev = kept.get(g["value"])
                if prev is not None:
                    dupes += 1
                    if len(g.get("_refs") or []) > len(prev.get("_refs") or []):
                        kept[g["value"]] = g
                    continue
                kept[g["value"]] = g
            if dupes:
                notes.append({"id": did, "action": "dedupe",
                              "why": f"同一取值重复 {dupes} 条，每个取值只留证据多的一条"})
            got = list(kept.values())
            cap = d.get("max") or MULTI_CAP_DEFAULT
            if len(got) > cap:
                notes.append({"id": did, "action": "trim",
                              "why": f"多选维度给了 {len(got)} 个，按上限留前 {cap} 个"})
            got = got[:cap]
            real = [g for g in got if g["value"] != spec.missing]
            if real and len(real) < len(got):
                notes.append({"id": did, "action": "drop",
                              "why": f"多选里混了「{spec.missing}」，只留有值的项"})
            got = real or got[:1]
        items.extend(got)
    return items, missing


def validate_group_shape(parsed: Any, ids: list[str]) -> bool:
    """组级粗校验：至少答了一个我们问的维度。细节交给逐项校验。"""
    got = {str(i.get("id") or "").strip() for i in coerce_items(parsed)}
    return bool(got & set(ids))


def validate_summary_shape(
    parsed: Any, keys: tuple[str, ...] = SUMMARY_SHAPE_KEYS
) -> bool:
    """总结级粗校验：能看出是个带取值字段的对象/数组。"""
    if isinstance(parsed, list):
        return bool(parsed) and all(isinstance(x, dict) for x in parsed)
    if isinstance(parsed, dict):
        return any(k in parsed for k in keys)
    return False


def retry_reason(notes: list[dict], missing: list[str],
                 limit: int = 8, fallback: str = "") -> str:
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
    return "；".join(uniq[:limit]) or (
        fallback or "上一轮没有覆盖到这些维度，或取值不在要求范围内。")


# ---------------------------------------------------------------------------
# 四、总结侧：只由已校验取值派生，派生完当场核对
# ---------------------------------------------------------------------------
# 这一段是「总结=通顺文本，只能由已校验取值派生」这条业务口径的代码形态：总结不许自己
# 回原文重判，输入只能是提取已经判完并补齐的取值；写完再拿这份取值核对一遍。remarks 是
# 模型自己的判断句，实测它会和取值打架（一条在「客户态度」里冒出「全程深度参与试驾」，
# 而「体验动作」那维的取值里根本没有试驾），旁白进了输入等于给总结开第二份真相。

def empty_summary_item(spec: "Pipeline", tag: dict) -> dict:
    """无信息可总结：约定 value 为空串、is_match=false。"""
    return {
        "id": tag.get("id") or "",
        "dimension": tag["name"],
        "is_match": False,
        "value": "",
        "remarks": f"相关维度均为「{spec.missing}」，无可总结内容",
        "original_utterances": "",
    }


def repair_summary(
    spec: "Pipeline", parsed: Any, tag: dict, turns: list[dict]
) -> tuple[dict, list[str]]:
    """一个总结标签 → 单个对象。返回 ``(item, 问题清单)``；问题清单非空时值得重试一次。"""
    cand = None
    if isinstance(parsed, dict):
        for key in SUMMARY_VALUE_KEYS:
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
        return empty_summary_item(spec, tag), ["返回结构不是 {value/summary} 对象，也收不到数组"]

    value = str(cand.get("value") or cand.get("summary") or "").strip()
    refs, bad = norm_refs(cand, len(turns))
    issues: list[str] = []
    if bad:
        issues.append(f"引用编号越界 {bad}")
    if not value:
        return empty_summary_item(spec, tag), issues or ["总结句为空"]
    if len(value) > spec.summary_max_chars:
        value = value[:spec.summary_max_chars].rstrip() + "…"
        issues.append(f"总结句超 {spec.summary_max_chars} 字，程序截到 {spec.summary_max_chars}")
    # 总结按业务口径就是一段通顺的话，不再强制要原文：给了编号照旧回填（覆盖过输出契约
    # 的流程、以后想要回来的路都留着），没给就留空 —— 空着不是一次不合格。以前这里记
    # 一条 issue，等于每个标签每次都白花一次重试。
    quote = backfill_quotes(turns, refs, str(cand.get("original_utterances") or ""))
    return {
        "id": tag.get("id") or "",
        "dimension": tag["name"],
        "is_match": True,
        "value": value,
        "remarks": strip_ref_marks(cand.get("remarks") or ""),
        "original_utterances": quote,
        "_refs": refs,
    }, issues


def facts_for_summary(spec: "Pipeline", tag: dict, items: list[dict]) -> str:
    """把相关维度的**已校验取值**列成总结唯一能读到的事实。

    这里只有取值：不放提取时写的 remarks，也不放证据编号。想把「24万5」这类细节写进
    总结，正确做法是给对应维度加一项取值，不是把旁白还给模型。
    """
    dims = set(spec.tag_dims(tag))
    lines = [f"- {i['id']} {i['dimension']}：{i['value']}"
             for i in items if i["id"] in dims]
    return "\n".join(lines) if lines else "- （该标签相关的维度全部未提及）"


def related_all_missing(spec: "Pipeline", tag: dict, items: list[dict]) -> bool:
    """相关维度是不是全未提及 —— 是的话没必要再花一次模型调用。"""
    dims = set(spec.tag_dims(tag))
    rel = [i for i in items if i["id"] in dims]
    if not rel:
        return True
    return all(i["value"] == spec.missing for i in rel)


# 紧贴取值词前面的这些字说明模型在说「不是它」，是在否定，不是在主张。
NEG_BEFORE = ("不", "没", "未", "非", "别", "勿", "弃", "排除", "无需", "而非", "而不是")
# 长取值摊成二字片段时，这几个片段是量词/占位词，撞上它们说明不了任何事。
GENERIC_BITS = {"以上", "以内", "以下", "其他", "未提", "具体"}


def watch_words(value: str, allowed: str) -> list[str]:
    """一个没被提取到的取值 → 值得在总结里盯住的词。

    两到三字长的整串判；更长的（「试乘试驾」「GL8陆尊燃油版」）摊成二字片段，因为模型
    写出来的是「试驾」而不是值域里那四个字。落在 ``allowed`` 里的词不算 —— 那是本次真
    提取到的取值或维度名，本来就允许出现。单字词（黑/白/灰）整条跳过，误伤面太大。
    """
    if len(value) < 2 or value in allowed:
        return []
    if len(value) <= 3:
        return [value]
    out = [value]
    for i in range(len(value) - 1):
        bit = value[i:i + 2]
        if bit in allowed or bit in GENERIC_BITS or not re.fullmatch(r"[一-龥]{2}", bit):
            continue
        out.append(bit)
    return out


def audit_summary(spec: "Pipeline", text: str, facts_text: str, items: list[dict]) -> list[str]:
    """总结句 vs 已校验取值，列出「清单里找不到出处的说法」。

    只做两条保守判据：阿拉伯数字、以及本次没被提取到的取值词。中文数字（「二十多万」）和
    同义改写（把「油耗」写成「燃油经济性」）都不判 —— 宁可漏报，也不能把一句正常的通顺话
    打回去重写。命中不等于这句话一定错，只等于「它的来源不在提取结论里」，交给那次定向
    重写去交代；重写后还不干净的，原样留着并把问题写进 ``quality.summaries.issues``。
    """
    if not text:
        return []
    ids = spec.checklist_ids()
    picked = {did: {i["value"] for i in items if str(i["id"]) == did} for did in ids}
    everywhere = facts_text + "；".join(
        v for vs in picked.values() for v in vs) + "".join(
        spec.dim(did)["name"] for did in ids)
    problems: list[str] = []
    allowed_nums = set(re.findall(r"\d+(?:\.\d+)?", everywhere))
    for num in dict.fromkeys(re.findall(r"\d+(?:\.\d+)?", text)):
        if num not in allowed_nums:
            problems.append(f"提到「{num}」，但提取到的取值里没有这个数字")
    for did in ids:
        d = spec.dim(did)
        got = picked[did]
        for v in d.get("values") or []:
            if v in (spec.missing, "") or v in got:
                continue
            for token in watch_words(v, everywhere):
                at = text.find(token)
                if at < 0:
                    continue
                if any(n in text[max(0, at - 6):at] for n in NEG_BEFORE):
                    continue
                problems.append(
                    f"提到「{token}」，但「{d['name']}」提取到的取值是"
                    f"「{'、'.join(sorted(got)) or spec.missing}」")
                break
    return problems


def count_checklist(items: list[dict], ids: list[str]) -> dict:
    """核对表统计：齐不齐、缺谁、有没有跑出一个没登记的 id。"""
    got = {str(i.get("id")) for i in items}
    return {
        "expected": len(ids),
        "present": len(got & set(ids)),
        "missing": [d for d in ids if d not in got],
        "extra": sorted(got - set(ids)),
    }


def usage_ledger(entries: list[dict]) -> dict:
    """把若干次调用的 ``usage`` 合成一份账，进 ``quality.tokens``。

    为什么按模型再分一份：页面现在能让不同节点用不同档（提取走 flash、总结走强一档），
    而这几档的单价差一个数量级 —— 混在一个总数里就没法算钱，也没法回答「这一刀省下多少」。

    ``cached_ratio`` 是这次真正按前缀命中的输入占比。取不到 ``cached_tokens`` 时它是
    None 而不是 0：网关没回这个字段和「回了 0、缓存一次没命中」是两件完全不同的事。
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


# ---------------------------------------------------------------------------
# 五、Pipeline：一次声明，三条骨架（提取单位 / 总结单位 / 核对表补齐）
# ---------------------------------------------------------------------------

class Pipeline:
    """一条标签流程的骨架声明。

    构造参数里没有一个是标签提取专属的业务名词 —— 值域怎么归位、哪个维度禁什么词、
    提示词长什么样、这一档打给哪个模型，全是流程传进来的函数或它自己的设置项键名。

    ``llm(node)`` 回三个字段：``model``（这次打给谁）、``thinking``（``enable_thinking``
    到底发不发）、``thinking_sent``（账上记哪一档）。分开发是因为后两个不是同一件事：
    「配了思考但这个模型族不认」在账上必须和真开了一模一样地区分出来，而那条六层回落
    链归 ``common.node_runtime``，每条流程自己算。
    """

    def __init__(
        self, *,
        # ---- 维度契约（必填）：生效定义只从流程的回调里读，值域同源靠这一点保住
        missing: str,
        dim: Callable[[str], dict],
        ids_for: Callable[[str], list[str]],
        checklist_ids: Callable[[], list[str]],
        fallback_item: Callable[[dict, str], dict],
        # ---- prompt 构造（必填）：字面文本永远在流程侧
        build_prompt: Callable[..., tuple[str, str]],
        build_summary_prompt: Callable[[dict, str, str], tuple[str, str]],
        # ---- 总结单位（必填）
        tag_of: Callable[[str], dict],
        node_of_tag: Callable[[dict], str],
        # ---- 档位与记账（必填）
        llm: Callable[[str], dict],
        # ---- 以下为可选项：默认值都是通用口径
        group_of: Callable[[dict], str] = lambda d: d.get("group") or "",
        dim_or_none: Callable[[str], dict | None] | None = None,
        rules: dict[str, Callable[[dict, str], tuple[str | None, str]]] | None = None,
        forbid: Callable[[dict, str], str | None] = lambda d, t: None,
        single_rules: tuple[str, ...] = (),
        emptyish: tuple[str, ...] = EMPTYISH,
        tag_dims: Callable[[dict], list[str]] = lambda t: list(t.get("dims") or []),
        prompt_kwargs: Callable[[list[dict]], dict] = lambda turns: {},
        prompt_audit: Callable[[str, str, str], dict] | None = None,
        call: Callable[..., Any] | None = None,
        attempts_key: str = "",
        retry_key: str = "",
        temperature: float = 0.1,
        retry_prompt: str = DEFAULT_RETRY_PROMPT,
        summary_max_chars: int = 600,
        rewrite_lead: str = "\n【上次的问题】",
        rewrite_tail: str = "\n这次按标签要求重写，仍然只输出那个 JSON 对象。\n",
    ) -> None:
        self.missing = missing
        self.dim = dim
        self.ids_for = ids_for
        self._checklist_ids = checklist_ids
        self.fallback_item = fallback_item
        self.build_prompt = build_prompt
        self.build_summary_prompt = build_summary_prompt
        self.tag_of = tag_of
        self.node_of_tag = node_of_tag
        self.llm = llm
        self.group_of = group_of
        self._dim_or_none = dim_or_none
        self.rules = dict(rules or {})
        self.forbid = forbid
        self.single_rules = tuple(single_rules)
        self.emptyish = tuple(emptyish)
        self.tag_dims = tag_dims
        self.prompt_kwargs = prompt_kwargs
        self.prompt_audit = prompt_audit
        self._call_hook = call
        self.attempts_key = attempts_key
        self.retry_key = retry_key
        self.temperature = temperature
        self.retry_prompt = retry_prompt
        self.summary_max_chars = summary_max_chars
        self.rewrite_lead = rewrite_lead
        self.rewrite_tail = rewrite_tail

    # ---- 读取：生效定义 ---------------------------------------------------

    def dim_or_none(self, did: str) -> dict | None:
        """按编号取生效维度；模型瞎写的编号（不在核对表里）返回 None，由调用方记账丢弃。"""
        if self._dim_or_none is not None:
            return self._dim_or_none(did)
        try:
            return self.dim(did)
        except (KeyError, StopIteration):
            return None

    def checklist_ids(self) -> list[str]:
        return self._checklist_ids()

    # ---- 一次调用：接口报错、JSON 不合法、粗校验不过都由 chat_with_retry 重跑 ---

    async def call_node(
        self, system: str, user: str, *, validate, attempts: int | None = None,
        node: str = "",
    ) -> dict:
        """统一走 ``chat_with_retry``：三类不合格都由它按次数重跑，token 逐遍入账。

        ``usage_out`` 传空桶进去，返回里的 ``usage`` 就是这一次调用（含重试的每遍）真
        花掉的 token —— 之前算成本靠「字数 × 系数」倒推，缓存命中只能信文档。

        流程给了 ``call`` 钩子就整个交给它：有的流程按节点算出的档位口径不一样
        （标签提取的思考开关在「没表态」时跟的是自己的 ``TAG_LLM_THINKING``），
        骨架不该替它决定发不发这个键。
        """
        if self._call_hook is not None:
            return await self._call_hook(
                system, user, validate=validate, attempts=attempts, node=node)
        runtime = self.llm(node)
        return await chat_with_retry(
            system, user,
            model=runtime.get("model"),
            temperature=self.temperature,
            max_retries=attempts or (
                settings.get_int(self.attempts_key) if self.attempts_key else 3),
            parse=_safe_json,
            validate=validate,
            retry_prompt=self.retry_prompt,
            enable_thinking=runtime.get("thinking"),
            usage_out={},
        )

    # ---- 骨架①：一个提取单位（一组维度） ---------------------------------

    async def run_extract_unit(
        self, unit: dict, turns: list[dict], text: str, *,
        attempts: int | None = None,
    ) -> dict:
        """整组一轮，缺谁追问谁，第二轮还不合格就带着账本交下一步补。

        返回 ``{"group", "items", "notes", "missing", "attempts", "prompt_chars",
        "model", "thinking", "usage", "prompt"}``。
        这一步不抛错、不返回失败 —— 缺的维度由核对表补未提及。把「必须完美」换成
        「必须齐全 + 全程记账」，才是这条流程能稳定把每一项都交回的原因。
        """
        key = unit["key"]
        node = unit.get("node") or f"extract_{key}"
        want = self.ids_for(key)
        extra = self.prompt_kwargs(turns)
        runtime = self.llm(node)
        notes: list[dict] = []
        usage: dict = {}
        prompt_chars = 0
        retry_done = False

        system, user = self.build_prompt(key, text, **extra)
        prompt_chars += len(system) + len(user)
        res = await self.call_node(system, user,
                                   validate=lambda p: validate_group_shape(p, want),
                                   attempts=attempts, node=node)
        merge_usage(usage, res.get("usage"))
        if res["ok"]:
            raw = coerce_items(res["result"])
        else:
            raw = []
            notes.append({"id": ",".join(want), "action": "model_failed",
                          "why": res.get("error") or "模型调用失败"})
        picked, notes1 = pick_items(self, raw, unit, turns)
        notes.extend(notes1)
        items, missing = finalize_items(self, picked, unit, notes)

        if missing and (settings.get_bool(self.retry_key) if self.retry_key else True):
            why = retry_reason(notes, missing)
            system2, user2 = self.build_prompt(key, text, only_ids=missing, why=why,
                                               **extra)
            prompt_chars += len(system2) + len(user2)
            retry_done = True
            res2 = await self.call_node(system2, user2,
                                        validate=lambda p: validate_group_shape(p, missing),
                                        attempts=1, node=node)
            merge_usage(usage, res2.get("usage"))
            if res2["ok"]:
                picked2, notes2 = pick_items(self, coerce_items(res2["result"]), unit, turns)
                notes.extend(notes2)
                for did in missing:
                    if picked2.get(did):
                        picked[did] = picked2[did]  # 定向那轮说了算
            else:
                notes.append({"id": ",".join(missing), "action": "retry_failed",
                              "why": res2.get("error") or "定向重试仍不合格"})
            items, missing = finalize_items(self, picked, unit, notes)

        for did in missing:
            notes.append({"id": did, "action": "missing",
                          "why": f"两轮都没拿到合格取值，核对表按「{self.missing}」补齐"})

        out = {
            "group": key,
            "items": items,
            "notes": notes,
            "missing": missing,
            "attempts": res["attempts"] + (1 if missing else 0),
            "prompt_chars": prompt_chars,
            # 服务端回了名字就以它为准：别名（qwen-max 这种）会展开成具体某一代
            "model": usage.get("model") or runtime.get("model"),
            "thinking": runtime.get("thinking_sent"),
            "usage": usage,
        }
        if self.prompt_audit:
            out["prompt"] = self.prompt_audit(system, user, node)
            if missing and retry_done:
                out["retry_prompt"] = self.prompt_audit(system2, user2, node)
        return out

    # ---- 骨架②：一个总结单位（一个标签） ---------------------------------

    async def run_summary_unit(
        self, unit: dict, items: list[dict], turns: list[dict], text: str, *,
        attempts: int | None = None,
    ) -> dict:
        """跑一个总结单位：跳过判据 → 只读已校验取值 → 调用 → 修 → 当场核对 → 一次重写。

        返回 ``{"key", "item", "issues", "attempts", "prompt_chars", "model", "thinking",
        "usage", "skipped", "prompt"}``。
        相关维度全未提及 → 直接给空标签、不花这次调用 —— 这种「跳过」在账上是
        ``usage.calls == 0``，和「调了但一个 token 没回」是两回事，所以照样带 ``usage``。
        """
        key = unit["key"]
        tag = self.tag_of(key)
        node = unit.get("node") or self.node_of_tag(tag)
        runtime = self.llm(node)
        usage: dict = {}
        if related_all_missing(self, tag, items):
            return {"key": key, "item": empty_summary_item(self, tag), "issues": [],
                    "attempts": 0, "prompt_chars": 0, "model": runtime.get("model"),
                    "thinking": runtime.get("thinking_sent"),
                    "usage": usage, "skipped": True}
        facts = facts_for_summary(self, tag, items)
        system, user = self.build_summary_prompt(tag, facts, text)
        audit = self.prompt_audit(system, user, node) if self.prompt_audit else {}
        res = await self.call_node(system, user, validate=validate_summary_shape,
                                   attempts=attempts, node=node)
        merge_usage(usage, res.get("usage"))
        calls = res["attempts"]
        if not res["ok"]:
            # 一轮里已经按 attempts 配置重试过，不再追加修补调用
            item, issues = empty_summary_item(self, tag), [f"模型调用失败：{res.get('error')}"]
        else:
            item, issues = repair_summary(self, res["result"], tag, turns)
            issues = issues + audit_summary(self, item["value"], facts, items)
            if issues:
                # 一次修补机会：把问题原话回灌，只补这一个标签
                system2 = system + self.rewrite_lead + "；".join(issues) + self.rewrite_tail
                res2 = await self.call_node(system2, user, validate=validate_summary_shape,
                                            attempts=1, node=node)
                merge_usage(usage, res2.get("usage"))
                calls += res2["attempts"]
                if res2["ok"]:
                    item2, issues2 = repair_summary(self, res2["result"], tag, turns)
                    issues2 = issues2 + audit_summary(self, item2["value"], facts, items)
                    if not issues2 or (item2["is_match"] and not item["is_match"]):
                        item, issues = item2, issues2
        return {"key": key, "item": item, "issues": issues,
                "attempts": calls, "prompt_chars": len(system) + len(user),
                "model": usage.get("model") or runtime.get("model"),
                "thinking": runtime.get("thinking_sent"),
                "usage": usage, "skipped": False, "prompt": audit}

    # ---- 骨架③：核对表补齐（结构上不可能少项） ---------------------------

    def checklist_merge(
        self, units_output: dict[str, dict]
    ) -> tuple[list[dict], list[dict], list[dict]]:
        """各单位结果按核对表逐项落位：有值用值，没值补一个兜底对象并记下为什么。

        返回 ``(items, 补齐记账, 全部修复账本)``。每条用这套骨架的流程都得有这一步，
        差别只有「谁给的兜底值」，那已经收在 ``fallback_item`` 回调里了。
        """
        grouped: dict[str, list[dict]] = {}
        notes: list[dict] = []
        for key, out in units_output.items():
            for item in out.get("items") or []:
                grouped.setdefault(item["id"], []).append(item)
            for n in out.get("notes") or []:
                notes.append({**n, "group": key})

        items: list[dict] = []
        filled: list[dict] = []
        for did in self.checklist_ids():
            d = self.dim(did)
            got = grouped.get(did)
            if got:
                items.extend(got)
                continue
            why = next((n["why"] for n in notes
                        if n.get("id") == did and n.get("action") in ("missing", "drop")),
                       f"组「{self.group_of(d)}」这一轮没给出该维度的取值")
            items.append(self.fallback_item(d, why))
            filled.append({"id": did, "dimension": d["name"], "why": why})
        return items, filled, notes
