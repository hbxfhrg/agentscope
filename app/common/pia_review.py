# -*- coding: utf-8 -*-
"""能力③ 合规预审核的纯函数层：审查落点、风险建议阶梯、字段 diff、风险视图。

和 :mod:`common.pia_pipeline` 的分工
----------------------------------
那一层是三个能力共用的（事实卡片、出处闸、分组扇出、置信度）；这一层只有预审核用得上
——「表单上**已经填好**的那条成不成立」是它独有的问题：能力① 判要不要走评估，能力②
产出一份还没填的答案，都不问这一句。所以这里不搬共用件，只补它自己那几件。

两条规矩在这里定死，流程侧不再各判一遍
------------------------------------
**风险建议由程序算，不由模型自评。** 和置信度同一个理由（见
:func:`common.pia_pipeline.confidence_of_item`）：让被审的那份材料给自己打分，门槛就
没有门槛。模型只交「成立 / 不成立 / 判不了」和它依据的那句原句，档位由
:func:`advice_of_card` 按固定阶梯算出来。

**最终定级那一格根本不存在。** 方案写的是「风险等级最终由合规人员人工判定」，所以对外
只有 ``risk_advice``（建议）加一句 :data:`DISCLAIMER`，**没有** ``risk_level`` 让 AI 填
—— 留一个空字段在那儿，下一个人就会往里写值。

这一层不调大模型、不读库、不碰任务表，全是纯函数：增量重审的 diff 和报告上的档位必须
能在单测里逐条钉住，而不是跑一次真任务才知道算成了什么。
"""
from __future__ import annotations

from typing import Any

from common import pia_knowledge as pk
from common import pia_pipeline as pipe

#: 方案要求所有输出都带这一句。它是契约字段而不是页面文案：报告会被转发、被贴进评审
#: 记录，那句话跟着 payload 走才不会在转发路上丢掉。
DISCLAIMER = "预审建议，最终以人工审批结论为准"

#: 风险建议只有这三档，和置信度共用同一套字（低/中/高），但**不是同一件事**：
#: 置信度说「这条结论敢不敢直接用」，风险建议说「这一单要不要紧」。
RISK_LEVELS = ("低", "中", "高")
RISK_RANK = {"低": 0, "中": 1, "高": 2}

#: 表单已填的那条结论成不成立 —— 第二级语义审查的核心那一格。
UPHOLD_YES, UPHOLD_NO, UPHOLD_UNKNOWN = "成立", "不成立", "判不了"
UPHOLD_VALUES = (UPHOLD_YES, UPHOLD_NO, UPHOLD_UNKNOWN)

#: 认得出来的几种写法。认不出的**留原文**（和 :func:`common.pia_pipeline.norm_satisfy`
#: 同一条规矩）：把「基本成立」猜成「成立」等于让一份没核验过的结论过关。
_UPHOLD = {
    "成立": UPHOLD_YES, "是": UPHOLD_YES, "支持": UPHOLD_YES, "支撑": UPHOLD_YES,
    "相符": UPHOLD_YES, "一致": UPHOLD_YES, "yes": UPHOLD_YES, "true": UPHOLD_YES,
    "upheld": UPHOLD_YES,
    "不成立": UPHOLD_NO, "否": UPHOLD_NO, "不支持": UPHOLD_NO, "不支撑": UPHOLD_NO,
    "矛盾": UPHOLD_NO, "不一致": UPHOLD_NO, "no": UPHOLD_NO, "false": UPHOLD_NO,
    "判不了": UPHOLD_UNKNOWN, "无法判断": UPHOLD_UNKNOWN, "不确定": UPHOLD_UNKNOWN,
    "材料不足": UPHOLD_UNKNOWN, "未提及": UPHOLD_UNKNOWN, "unknown": UPHOLD_UNKNOWN,
}

#: 一张问题卡的落点。三态而不是两态：「材料支撑的是另一个结论」是一条**发现**，
#: 不是 AI 没干成活，把它和「出处不成立」混成同一个「需人工」会让红线消失在噪声里。
REVIEW_PASS, REVIEW_RISK, REVIEW_MANUAL = "未见异常", "有风险", "需人工"

#: 表单位置没写时那一格。问题项表的 ``position`` 是业务填的，空着是常态；风险视图仍要
#: 能高亮它，所以给一个看得见的落点而不是空字符串（空串在页面上就是一片没有标记的空白）。
NO_POSITION = "（问题项没写表单位置）"

#: 表单那一问没填时的那一句，流程侧也要用（没填的那几问压根不进扇出，省一次白花的调用）。
#: 写成常量而不是各说一遍：同一件事在两处各写一句，早晚会一个是「无从审起」一个是「没法审」。
NOT_FILLED_NOTE = "表单这一问还没填，无从审起（预审核审的是已填的那条）"


def _text(value: Any) -> str:
    return " ".join(str(value if value is not None else "").split())


def norm_uphold(value: Any) -> str:
    """「成立/不成立/判不了」归一；认不出的留原文，空值回空串。"""
    text = _text(value)
    if not text:
        return ""
    return _UPHOLD.get(text.lower(), _UPHOLD.get(text, text))


def review_status(item: dict[str, Any], *, cite: dict[str, Any], uphold: str,
                  filled: bool) -> tuple[str, str]:
    """一道问的落点 → ``(未见异常/有风险/需人工, 为什么)``。

    顺序是有讲究的：**先看表单填没填，再看出处，最后才看结论**。表单那一问空着时模型
    无论答什么都不是在审「已填的那条」，让它流到「未见异常」等于给一张空白表单发了合规
    通行证。出处不成立时结论本身也不作数 —— 那句话可能是编的，按它判「有风险」会冤枉人。
    """
    if not filled:
        return REVIEW_MANUAL, NOT_FILLED_NOTE
    if not item:
        return REVIEW_MANUAL, "这一问模型没有回答"
    if not cite.get("found"):
        return REVIEW_MANUAL, cite.get("how") or "出处不成立"
    if uphold == UPHOLD_NO:
        return REVIEW_RISK, ""
    if uphold != UPHOLD_YES:
        return REVIEW_MANUAL, ("材料判不了这一问" if uphold == UPHOLD_UNKNOWN else
                               f"结论归不进三态：模型回的是「{uphold or '（空）'}」，"
                               "不是「成立 / 不成立 / 判不了」里的说法")
    return REVIEW_PASS, ""


def advice_of_card(card: dict[str, Any]) -> str:
    """一张问题卡 → 风险建议档（程序定死）。

    ======  ==========================================
    高      判成「有风险」且引用到了红线条款
    中      判成「有风险」（建议级条款），或要人看
    低      未见异常
    ======  ==========================================

    「需人工」给中而不是高：判不了说的是**证据不够**，不是查出了违规。把它抬成高会让
    红线和「材料没传全」在报告上长得一样，而这两件事给合规人员的动作完全不同。
    """
    status = card.get("status")
    if status == REVIEW_PASS:
        return "低"
    if status == REVIEW_RISK:
        return "高" if card.get("redline") else "中"
    return "中"


def advice_of_hard(row: dict[str, Any]) -> str:
    """一条确定性规则 → 风险建议档。

    命中按分级走（红线→高、建议→中）；**判不了也给中**：方案要第一级「零漏报」，漏报
    不只是「该报的没报」，还包括「程序没判出来却当它过了」。不命中才是低。
    """
    hit = row.get("hit")
    if hit == pipe.HIT_YES:
        return "高" if row.get("grade") == pk.GRADE_REDLINE else "中"
    if hit == pipe.HIT_UNKNOWN:
        return "中"
    return "低"


def overall_advice(cards: list[dict[str, Any]],
                   hard_rows: list[dict[str, Any]]) -> str:
    """整单的建议档 = 各卡与各规则里最高的那一档。

    不用平均分、不用「三条以上才抬高」：一条红线就是 high，合规场景里少数服从多数会把
    唯一那条要命的结论稀释掉。``hard_rows`` 传的是**全部**确定性规则（含判不了的），
    不是只传命中的那几条 —— 判不了的那条也要能把整单抬到中。
    """
    ranks = ([RISK_RANK[advice_of_card(c)] for c in cards]
             + [RISK_RANK[advice_of_hard(r)] for r in hard_rows])
    if not ranks:
        return "低"
    top = max(ranks)
    return next(k for k, v in RISK_RANK.items() if v == top)


def roster_from_doc(doc: dict[str, Any]) -> dict[str, Any]:
    """材料里的表格行数 → 名单条数（确定性，一次模型都不打）。

    方案第一级那个例子是「表单填的人数与附件名单条数是否一致」。名单条数必须来自材料
    而不是表单，否则比的是同一个数填了两遍。表格行在 :mod:`common.pia_docs` 里已经带
    ``type=table`` 和「文件名 · 工作表 · 第 N 行」的位置，数它就是数名单。

    三种情形**不给数**（回 ``count=None`` 加一句为什么），让规则判不了 → 转人工：
    材料被截过（数出来的是残表）、一张表都没有、多份材料都带表（认不出哪份是名单）。
    凭感觉挑一份去比，会让规则引擎把一份看起来正常的错结论写进报告 —— 那正是
    :func:`common.pia_pipeline.gate_elements` 那段注释里说的「把幻觉变成结论的机器」。
    """
    if doc.get("truncated"):
        return {"count": None, "source": "",
                "why": "材料在解析阶段就按上限截过，表格行数不完整，这个数不能拿去比"}
    per: dict[str, int] = {}
    for seg in doc.get("segments") or []:
        if str(seg.get("type") or "") != "table":
            continue
        loc = _text(seg.get("loc"))
        if loc.endswith("表头"):
            continue                      # 表头不是名单里的人
        source = loc.split(" · ", 1)[0]
        per[source] = per.get(source, 0) + 1
    if not per:
        return {"count": None, "source": "", "why": "材料里没有表格行，数不出名单条数"}
    if len(per) > 1:
        return {"count": None, "source": "",
                "why": f"有 {len(per)} 份材料都带表格（{'、'.join(list(per)[:3])}），"
                       "认不出哪一份是名单，这个数不能拿去比"}
    source, count = next(iter(per.items()))
    return {"count": count, "source": source, "why": ""}


def diff_facts(before: dict[str, Any] | None,
               after: dict[str, Any] | None) -> dict[str, Any]:
    """两份事实卡片 → 字段 diff（二次回传只推变更字段，重审范围由它定）。

    比的是 :func:`common.pia_pipeline.fact_card` 那四个槽位，逐路径比归一后的字符串：
    多一个空格、``None`` 换成空串都不算变更 —— OA 重推一遍整份表单时字段值常常没变，
    按原始对象比会把「什么都没改」判成「全都改了」，增量重审就白做了。

    ``attachments_changed`` 只说附件清单变没变。材料**内容**变没变由流程侧比片段指纹
    （:func:`common.pia_pipeline.number_segments` 那份索引的 sha256）：文件名没变而内容
    换了是二次回传的常态，光比清单会把这一种漏掉。要素值（``doc.*``）变了不算材料变，
    它影响的是第一级那些比字段的规则，而第一级每次都全跑。
    """
    b, a = before or {}, after or {}
    changed: list[str] = []
    bm, am = b.get("meta") or {}, a.get("meta") or {}
    for k in sorted(set(bm) | set(am)):
        if _text(bm.get(k)) != _text(am.get(k)):
            changed.append(f"meta.{k}")

    bq, aq = b.get("q") or {}, a.get("q") or {}
    changed_qnos: list[str] = []
    for qno in sorted(set(bq) | set(aq)):
        bi, ai = bq.get(qno) or {}, aq.get(qno) or {}
        for part in ("satisfy", "reason"):
            if _text(bi.get(part)) != _text(ai.get(part)):
                changed.append(f"q.{qno}.{part}")
                if qno not in changed_qnos:
                    changed_qnos.append(qno)

    material_changed = False
    bd, ad = b.get("doc") or {}, a.get("doc") or {}
    for k in sorted(set(bd) | set(ad)):
        if _text(bd.get(k)) != _text(ad.get(k)):
            changed.append(f"doc.{k}")
    if sorted(_text(x) for x in (b.get("attachments") or [])) != sorted(
            _text(x) for x in (a.get("attachments") or [])):
        changed.append("attachments")
        material_changed = True

    return {"changed": changed, "changed_qnos": changed_qnos,
            "meta_changed": any(p.startswith("meta.") for p in changed),
            "attachments_changed": material_changed}


def risk_view(cards: list[dict[str, Any]],
              hard_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按表单位置收一份**高亮索引**：位置 + 指哪几张卡 + 该位置最高那一档。

    刻意只放编号和计数，不放依据正文：问题卡清单和硬冲突清单里已经各有一份完整的依据，
    这里再抄一遍就是同一件事存两处，改了一处另一处迟早说不同的话（能力② 收掉
    ``prefill``/``manual`` 两份投影就是为这个）。页面拿 ``qnos``/``rids`` 回清单里取正文。

    顺序跟着问题卡走（也就是表单顺序），不按风险重排：这一格是给人对着表单逐格看的，
    重排之后「第几栏」就和表单对不上了。
    """
    order: list[str] = []
    by: dict[str, dict[str, Any]] = {}

    def slot(position: str) -> dict[str, Any]:
        pos = _text(position) or NO_POSITION
        if pos not in by:
            by[pos] = {"position": pos, "qnos": [], "rids": [],
                       "risk": 0, "manual": 0, "conflicts": 0, "advice": "低"}
            order.append(pos)
        return by[pos]

    for c in cards:
        s = slot(c.get("position"))
        qno = _text(c.get("qno"))
        if qno and qno not in s["qnos"]:
            s["qnos"].append(qno)
        if c.get("status") == REVIEW_RISK:
            s["risk"] += 1
        elif c.get("status") == REVIEW_MANUAL:
            s["manual"] += 1
        if RISK_RANK[advice_of_card(c)] > RISK_RANK[s["advice"]]:
            s["advice"] = advice_of_card(c)
    for r in hard_rows:
        if r.get("hit") == pipe.HIT_NO:
            continue                      # 不命中的规则不该在表单上留一个标记
        for pos in r.get("positions") or [""]:
            s = slot(pos)
            rid = _text(r.get("rid"))
            if rid and rid not in s["rids"]:
                s["rids"].append(rid)
            if r.get("hit") == pipe.HIT_YES:
                s["conflicts"] += 1
            if RISK_RANK[advice_of_hard(r)] > RISK_RANK[s["advice"]]:
                s["advice"] = advice_of_hard(r)
    return [by[p] for p in order]


def summarize_review(cards: list[dict[str, Any]],
                     hard_rows: list[dict[str, Any]]) -> dict[str, Any]:
    """预审报告的账。分母一律用「该审的条数」，不用「模型答了几条」。

    出处成立率正着数（和 :func:`common.pia_pipeline.summarize_cards` 同一条规矩）：一张
    没跑过校验的卡既不是成立也不是不成立，按减法它会被算成成立。

    出处看的是 ``cite.found`` 而不是另存一个「出处成立」字段：那个布尔本来就是从
    ``cite.found`` 抄出来的，抄出来的一份和原件在卡片里并存，改了一处另一处迟早说不同的话。
    """
    total = len(cards)
    ok = [c for c in cards if (c.get("cite") or {}).get("found")]
    risk = [c for c in cards if c.get("status") == REVIEW_RISK]
    manual = [c for c in cards if c.get("status") == REVIEW_MANUAL]
    hit = [r for r in hard_rows if r.get("hit") == pipe.HIT_YES]
    unknown = [r for r in hard_rows if r.get("hit") == pipe.HIT_UNKNOWN]
    return {
        "questions": total,
        "pass": total - len(risk) - len(manual),
        "risk": len(risk),
        "manual": len(manual),
        "cite_ok": len(ok),
        "cite_bad": total - len(ok),
        "cite_ok_rate": round(len(ok) / total, 3) if total else 0.0,
        "hard_rules": len(hard_rows),
        "conflicts": len(hit),
        "hard_unknown": len(unknown),
        "redline": len([r for r in hit if r.get("grade") == pk.GRADE_REDLINE]),
        "reused": len([c for c in cards if c.get("reused")]),
        "risk_qnos": [c.get("qno") for c in risk],
        "manual_qnos": [c.get("qno") for c in manual],
        "conflict_rids": [r.get("rid") for r in hit],
        "unknown_rids": [r.get("rid") for r in unknown],
    }


def render_hard_line(row: dict[str, Any]) -> str:
    """一条确定性规则 → 一行可读依据（进 ``basis``，也进问题卡报告）。

    命中才印动作：不命中时印一句「标硬冲突」让人以为真出了冲突。判不了要写明是判不了，
    而不是省略这一行 —— 第一级「零漏报」在报告上的体现就是每条规则都有一行落点。
    """
    head = f"规则｜{_text(row.get('rid')) or '（无规则号）'}｜{_text(row.get('label'))}"
    head += f"｜{row.get('hit') or ''}"
    if row.get("grade"):
        head += f"｜{pk.labels('rule', 'grade', str(row['grade']))}"
    if row.get("hit") == pipe.HIT_YES and row.get("action"):
        head += f"｜{pk.labels('rule', 'action', str(row['action']))}"
    positions = [_text(p) for p in row.get("positions") or [] if _text(p)]
    if positions:
        head += f"｜位置 {'、'.join(positions)}"
    if row.get("confidence"):
        head += f"｜置信度{row['confidence']}"
    if row.get("source_ref"):
        head += f"｜出处 {_text(row['source_ref'])}"
    return head


def rules_for_unit(rules: list[dict[str, Any]], qnos: list[str]) -> list[dict[str, Any]]:
    """这一组问能引用的条文：``question_ids`` 留空的算通用，填了的只要和本组有交集就进。

    收窄到「本组相关」有两个理由，都不只是省 token：一是模型面对三条还是三十条条文时，
    乱挂编号的概率差一个量级；二是送出去的编号清单就是回来后的准入清单 —— 没送出去的
    编号被引用，程序当场就能记成「这条不算」。
    """
    want = {_text(q) for q in qnos if _text(q)}
    out: list[dict[str, Any]] = []
    for r in rules:
        linked = {_text(x) for x in pipe.as_list(r.get("question_ids")) if _text(x)}
        if not linked or want & linked:
            out.append(r)
    return out


def render_review_line(card: dict[str, Any]) -> str:
    """一张预审卡 → 一行可读依据（进 ``basis``）。

    和预填卡那一行（:func:`common.pia_pipeline.render_card_line`）分开写，不是因为懒得复用，
    而是因为两句话问的本来就不是同一件事：预填卡说的是「这一问该填什么」，预审卡说的是
    「表单上已经填的那条成不成立」。共用一个渲染，迟早有一种会被印成另一种的说法。

    出处成立才印位置（同一条规矩：没核验过的地址会被人当成证据）。沿用上次结论的那几张
    要当场看得出来 —— 增量重审的报告里，「这一条是这次查的」和「这一条是上次查的这次没变」
    对合规人员是两个不同的动作。
    """
    cite = card.get("cite") or {}
    head = (f"{_text(card.get('qno')) or '（无编号）'}"
            f"｜已填「{_text(card.get('stated')) or '（空）'}」"
            f"｜{_text(card.get('upheld')) or '（没判）'}"
            f"｜{card.get('status') or ''}")
    if card.get("confidence"):
        head += f"｜置信度{card['confidence']}"
    if card.get("advice"):
        head += f"｜风险建议{card['advice']}"
    if card.get("redline"):
        head += "｜红线"
    if card.get("reused"):
        head += "｜沿用上次结论"
    if cite.get("found") and cite.get("loc"):
        head += f"｜出处 {cite['loc']}"
    elif cite.get("how"):
        head += f"｜{cite['how']}"
    if card.get("why"):
        head += f"｜{card['why']}"
    return head