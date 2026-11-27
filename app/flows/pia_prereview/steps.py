# -*- coding: utf-8 -*-
"""能力③ 合规预审核的编排步：两级审查 + 增量重审 → 预审报告。

七步一条主链（对应方案「预审」那一节的两条腿）
---------------------------------------------
``load_baseline`` 取上一条预审当基线（没有就是首次全量）→ ``read_material`` 收单、把附件
整成带位置的片段表 → ``plan_review`` 从数据现算扇出形状并把两级规则各挑一份 →
``diff_baseline`` 划出这次真正要重跑的那几问 → ``hard_check`` 第一级（规则引擎比字段，
一次模型都不打）→ ``semantic_review`` 第二级（每 8 问一次调用）→ ``assemble_report`` 汇总。

和 ``pia_prefill`` 最要紧的差别：审的对象不一样
----------------------------------------------
能力② 问的是「这一问该填什么」，这一条问的是「**表单上已经填的那条**材料支不支持」。
所以送进模型的除了材料还多了人已填的那两列（``pipe.questions_block`` 的第二个参数），
模型回来的核心那一格也不是结论而是 ``upheld``（成立 / 不成立 / 判不了）——「材料指向相反
结论」是一条**发现**，和「AI 没答上来」必须分开落，否则红线会淹在噪声里。

基线为什么只能是本流程自己的上一条
----------------------------------
``base_task_id`` 传 ``pia_prefill`` 的任务是不成立的：那份卡片回答的是「该填什么」，
拿它当「已填那条成不成立」的旧结论来复用，等于把另一个问题的答案贴到这一题上。
这一格在 :func:`load_baseline` 里当场拒掉，而不是静默当首次审查跑完 —— 静默降级会让
调用方以为复用了，实际多花了十倍的钱。

风险等级为什么不在模型那一格
--------------------------
对外只有 ``risk_advice``（低/中/高，由 :func:`common.pia.review.overall_advice` 按固定
阶梯算）和一句「预审建议，最终以人工审批结论为准」，**没有** ``risk_level`` 让 AI 填。
留一个空字段在那儿，下一个人就会往里写值，而方案把定级权明确留给了合规人员。
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

from common.pia import docs as pdocs
from common.pia import knowledge as pk
from common.pia import material as pimat
from common.pia import pipeline as pipe
from common.pia import pii as pii
from common.pia import review as pr
from common import step_view, task_db, task_repo
from common.llm_client import merge_usage, model_json
from flows.engine import Flow, StepResult, step

from . import prompt_parts as pp

#: 平铺写法认的六个顶层键（与 ``fact_card`` 的 inline 参数同一份，三能力必须一致）。
INLINE_KEYS = ("form_id", "scenario", "activity_type", "answers", "elements", "attachments")

#: 同时打出去几路。取值理由同 ``pia_prefill``：段数来自问题项表，不限并发会同时压满网关配额。
CONCURRENCY = 4

REVIEW_SYSTEM = (
    "你是个人信息保护影响评估（PIA）的合规预审员。下面给你一份去标识后的材料正文"
    "（每行形如「材料[12]｜位置｜正文」）、若干条**表单上已经填过**的问题（每问带着人已填"
    "的结论和理由），以及可引用的条文与同场景历史案例。你判的是「已填的那条结论材料撑不"
    "撑得住」，不是替业务重新填一遍表。\n"
    "要求：\n"
    "1) 只审列出的每一问，qno 原样带回。不要合并两问、不要自己补问；漏答的那几问由程序"
    "记成「需人工」，比硬凑一个答案有用。\n"
    "2) upheld 只能是「成立」「不成立」「判不了」三种之一，说的是**表单已填那条结论**在"
    "材料下站不站得住：材料支撑它=成立，材料指向相反=不成立，材料里看不出来=判不了。"
    "表单那一问没填结论的一律给「判不了」，不要先替业务想一个结论再去判它。\n"
    "3) reason 一到两句中文，说清材料里哪件事支撑了这个判法。不要把表单上那句理由复述"
    "一遍 —— 复述一遍读起来像核验过，实际一个字都没查。\n"
    "4) cite.quote 必须是材料正文里**逐字出现**的一句话（不超过 60 字，不要改写、不要拼接"
    "两段），no 是这句话所在行的编号。程序会拿 quote 逐字回材料里核验，对不上这一问作废。\n"
    "5) 记不清编号可以只给 quote、把 no 留空，程序自己查在哪个位置；但不许为了让编号看着对"
    "而编造 quote，也不许把 no 填成没送进正文的编号。\n"
    "6) rids 只能从本组给出的条文编号里挑，case_ids 只能从给出的案例编号里挑。程序会剔除"
    "不在清单里的编号，写一个没送出去的编号等于白写。\n"
    "7) 形如 [[姓名#1]]、[[证件号#2]] 的是去标识占位符，原样引用，不要还原或猜测真实身份。\n"
    "8) 历史案例只用来对齐「这类活动通常怎么判」，不是这一单的判据；判法仍然必须落在材料"
    "里那句话上。\n"
    "9) 不要输出风险等级、不要输出置信度：这两格由程序按固定阶梯算，最终定级权在合规人员。"
    "你多写的那两格会被程序丢掉，读起来却像 AI 已经给这一单定了级。\n"
    "严格只输出一个 JSON 对象，不要任何解释文字、不要 Markdown 代码块：\n"
    "{\"reviews\": [{\"qno\": \"问题编号\", \"upheld\": \"成立|不成立|判不了\", "
    "\"reason\": \"一到两句\", \"cite\": {\"no\": 12, \"quote\": \"原句\"}, "
    "\"rids\": [\"条文编号\"], \"case_ids\": [\"案例编号\"]}]}"
)


def _text(value: Any) -> str:
    return " ".join(str(value if value is not None else "").split())


def _digest(doc: dict[str, Any]) -> str:
    """片段表**内容**指纹 —— 「文件名没变、内容换了」就靠这一格看出来。

    只对 ``loc/text/type`` 三列求摘要：``pages``、``usage`` 这些记账字段每跑一次都变，
    把它们算进去会让每一次二次回传都读成「材料变了」，增量重审当场失效。
    """
    body = json.dumps([[s.get("loc"), s.get("text"), s.get("type")]
                       for s in (doc.get("segments") or [])],
                      ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]


def _no_baseline(why: str) -> dict[str, Any]:
    return {"asked": False, "usable": False, "why": why, "task_id": "",
            "facts": {}, "digest": "", "fingerprint": "", "scenario": "",
            "form_id": "", "card_qnos": []}


def _cite_view(cite: dict[str, Any]) -> dict[str, Any]:
    """出处卡里对外要的那几格（同 ``pia_prefill``：``snippets`` 是遮过罩的材料原文，不带走）。"""
    return {k: cite[k] for k in
            ("no", "quote", "found", "how", "loc", "requested_no", "claimed_loc", "note")
            if k in cite}


# ---------------------------------------------------------------------------
# 基线
# ---------------------------------------------------------------------------

@step(desc="取增量重审的基线：同一次表单的上一条预审，只搬比对要用的小字段")
async def load_baseline(ctx: dict) -> StepResult:
    """``base_task_id`` 可选：不传就是首次预审，全量跑。

    传了但用不了的一律**当场红**，不退化成全量重跑：基线的用途是省钱省时间，用不上时
    全量跑的结果本来就是对的，但调用方以为复用了、实际多付了十倍钱，这种错要让它响。
    四条拒收理由各说一句人话 —— 尤其「基线是预填写那条」这一句，得让看的人明白两个能力
    审的不是同一个问题。
    """
    base_id = _text(ctx.get("base_task_id"))
    if not base_id:
        return StepResult.success(
            _no_baseline("没传 base_task_id：这一单按首次预审全量审查"), valuetype="json")

    row = await task_repo.get(base_id)
    if row is None:
        return StepResult.fail(
            f"基线任务 {base_id} 不存在：base_task_id 要传上一条**合规预审核**任务的 "
            "task_id（整改后二次回传时带上），首次预审别传这一格", valuetype="json")
    if row.flow_type != pp.FLOW_TYPE:
        return StepResult.fail(
            f"基线任务 {base_id} 是 {row.flow_type} 的产物，不是本流程的：能复用的旧结论"
            "只有上一条预审报告。预填写那张卡回答的是「这一问该填什么」，"
            "预审要回答的是「已经填的那条成不成立」，两者不是一回事", valuetype="json")
    if row.status != task_db.SUCCEEDED:
        return StepResult.fail(
            f"基线任务 {base_id} 没跑成（当前 {row.status}）：上一次都没出结论，"
            "这一次没有可沿用的东西。要么重跑那一条，要么不传 base_task_id 按首次预审走",
            valuetype="json")

    # 跨租户复用基线 = 把 A 的审查结论贴到 B 的单子上，比多花一次钱严重得多。
    # 本任务的租户从任务行现读（提交时已按 key 落好），匿名调用两边都是空串，视为同一档。
    me = await task_repo.get(_text(ctx.get("flow_id")))
    mine = _text(getattr(me, "tenant_id", None))
    theirs = _text(getattr(row, "tenant_id", None))
    if theirs != mine:
        return StepResult.fail(
            f"基线任务 {base_id} 不属于本租户：只能复用同一次调用方自己的上一条预审结论",
            valuetype="json")

    mat = step_view.unwrap(await task_repo.step_full(base_id, "read_material")) or {}
    report = step_view.unwrap(await task_repo.step_full(base_id, "assemble_report")) or {}
    facts = mat.get("facts") or {}
    digest = _text(mat.get("material_digest")) or (
        _digest(mat["doc"]) if mat.get("doc") else "")
    # 「上一条答过这一问」只认**模型真答过**的那几张卡：程序补的需人工卡不带 cite（整组
    # 没审成、漏答、表单没填三种都是）。把它们也算成「答过」，增量重审就永远不让它们回来
    # —— 上次网关炸了的那几问，第二次回传还是没人问，报告却写着「增量重审」，读的人以为
    # 复查过了。真正新增的问题项走的也是这一条（它压根没在报告里出现过）。
    card_qnos = [_text(c.get("qno")) for c in (report.get("cards") or [])
                 if _text(c.get("qno")) and c.get("cite")]
    usable = bool(facts.get("q")) and bool(card_qnos) and bool(digest)
    # 问题卡的**正文**不在这里交出去：那是本任务步骤行里最大的一坨，交出去就是同一份材料
    # 在库里躺两遍。这里只交编号，真要沿用由 semantic_review 现读那一格。
    return StepResult.success({
        "asked": True, "usable": usable, "task_id": base_id,
        "facts": facts, "digest": digest, "card_qnos": card_qnos,
        "scenario": _text(report.get("scenario")),
        "fingerprint": _text((report.get("knowledge") or {}).get("fingerprint")),
        "form_id": _text((facts.get("meta") or {}).get("form_id")),
        "why": "" if usable else
               "基线任务的步骤正文读不全（多半已被保留策略清掉了），这一单按全量审查跑",
    }, valuetype="json")


# ---------------------------------------------------------------------------
# 收单 + 材料
# ---------------------------------------------------------------------------

@step(desc="收单 + 读材料：附件优先、没带就回看基线那份，名单条数顶掉表单自报的人数",
      requires=["load_baseline"])
async def read_material(ctx: dict) -> StepResult:
    """预审核的输入面和能力② 一样宽（表单 + 附件），只多一条：附件可以不传。

    二次回传只推变更字段，材料往往不再带一遍，所以「本次没附件」时回看基线那份。这不是
    偷懒：出处核验必须拿引文回**实际送出去的那份正文**里逐字比，基线的片段表就是那份正文。

    名单条数（``doc.roster_count``）在这一格里由材料现算，并且**顶掉**表单自报的那一个。
    方案第一级那个例子是「表单填的人数和名单条数对不对得上」，如果这个数也从表单抄，
    规则比的就是同一个数填了两遍，永远相等。材料里数不出来时把这一格从卡片上摘掉，
    让那条规则判不了 → 转人工，比拿表单的值自证自清白得多（见
    :func:`common.pia.review.roster_from_doc`）。
    """
    form = ctx.get("form")
    inline = {k: ctx[k] for k in INLINE_KEYS if ctx.get(k) not in (None, "")}
    stated = inline.pop("attachments", None)
    facts, notes = pipe.fact_card(form, **inline)
    if not facts["q"]:
        return StepResult.fail(
            "预审核审的是**已经填过**的那份表单：answers 一空，每一问都会落成「需人工」，"
            "报告读起来像模型不行，实际是没人填表。要抽一份没填的表请用 pia_prefill，"
            "只判要不要走评估请用 pia_necessity"
            + "；".join(f"（{n}）" for n in notes),
            valuetype="json")

    refs = pipe.as_list(stated) or list(facts.get("attachments") or [])
    if ctx.get("file_id"):
        refs.append(ctx["file_id"])
    base = ctx["load_baseline"]
    if base["asked"] and base["usable"]:
        # 认不出「这是同一次表单评估的第二版」就不许复用：把 A 单的审查结论贴到 B 单上，
        # 比多跑一遍贵得多。form_id 两边都得有 —— 缺一个就等于没证据。
        mine = _text((facts.get("meta") or {}).get("form_id"))
        if not mine or not base["form_id"] or mine != base["form_id"]:
            return StepResult.fail(
                f"基线任务 {base['task_id']} 审的表单实例是「{base['form_id'] or '（基线没记）'}」，"
                f"这一单传上来的是「{mine or '（没传）'}」：base_task_id 要和 form_id 成对出现、"
                "两边一致，才允许沿用上一条预审的结论",
                valuetype="json")
    runtime = pp.resolved_runtime("read_material")
    usage: dict[str, Any] = {}
    doc: Any = None
    items: list[dict[str, Any]] = []
    counts: dict[str, Any] = {}
    missing: list[str] = []
    err = ""
    from_ = ""

    if refs:
        try:
            loaded = await pimat.load(refs, model=runtime["model"], usage_out=usage)
        except pdocs.DocError as exc:
            err = str(exc)
        else:
            doc = loaded["doc"]
            counts = loaded["counts"]
            items = [{k: i[k] for k in ("name", "ok", "why", "bytes", "via") if k in i}
                     for i in loaded["items"]]
            missing = [f"{i['name']}：{i['why']}" for i in loaded["items"] if not i["ok"]]
            # 名字以真正读到的落点为准（同能力②）：事实卡片那一格要能看出格式。
            facts["attachments"] = [i["name"] for i in loaded["items"]]
            from_ = "本次提交附的材料"
    if doc is None and base["usable"]:
        doc = await _baseline_doc(base["task_id"])
        from_ = ("基线任务的同一份材料（本次没带附件）" if not err else
                 f"基线任务的同一份材料（本次附件读不到：{err[:80]}）")
    if doc is None:
        return StepResult.fail(
            (err or "这一单没有可审的材料原文") +
            "；attachments 传附件引用（file_id / 下载地址 / 本地路径 / 带 payload 的对象），"
            "或者传上一条预审的 base_task_id 复用那一份材料",
            valuetype="json")

    roster = pr.roster_from_doc(doc)
    declared = _text((facts.get("doc") or {}).get("roster_count"))
    if roster["count"] is None:
        (facts.get("doc") or {}).pop("roster_count", None)
        roster_note = roster["why"] + (
            f"（表单自报的 {declared} 已从事实卡片里摘掉：拿它跟自己比必然相等）" if declared else "")
    else:
        facts.setdefault("doc", {})["roster_count"] = roster["count"]
        roster_note = (f"名单实际 {roster['count']} 条（来自「{roster['source']}」），"
                       f"表单上写的是 {declared}" if declared and declared != _text(roster["count"])
                       else "")

    return StepResult.success({
        "facts": facts,
        "notes": notes,
        "undeclared": pipe.check_facts_declared(facts),
        "doc": doc,
        # 每条引用的落点，不含原文字节（理由同能力②：正文已经在 doc 里存过一遍了）
        "items": items,
        "counts": counts,
        "missing": missing,
        "usage": usage,
        "parsed_truncated": bool(doc.get("truncated")),
        "parse_warnings": list(doc.get("warnings") or [])[:5],
        "roster": {**roster, "declared": declared, "note": roster_note},
        "material_digest": _digest(doc),
        "material_from": from_,
    }, valuetype="json")


async def _baseline_doc(task_id: str) -> dict[str, Any] | None:
    """把基线那一步的片段表读回来，只在本次没带（或没读到）附件时才读。

    ``load_baseline`` 不顺手把 ``doc`` 交出来：那是上百 KB 的正文，本任务的步骤行里还有一份
    ``read_material``，再存一遍等于同一份材料在库里躺两遍。
    """
    row = step_view.unwrap(await task_repo.step_full(task_id, "read_material")) or {}
    return row.get("doc") or None


# ---------------------------------------------------------------------------
# 计划
# ---------------------------------------------------------------------------

@step(desc="读口径：问题项切段 + 两级规则各挑一份，扇出形状从数据现算",
      requires=["read_material"])
async def plan_review(ctx: dict) -> StepResult:
    """两级规则在这里分家：``hard`` 交给第一级比字段，``soft`` 跟着第二级进 prompt。

    问不出东西**且**一条规则都没有才算这一单没法审。只有硬规则没有问，第一级照样能出
    「人数对不对得上」这类结论；只有问没有硬规则，第二级也能跑，只是薄 —— 那两种情形
    由 ``readiness`` 的警告说清楚，不该在这里停单。
    """
    await pk.load()
    ready = await pk.readiness()
    facts = ctx["read_material"]["facts"]
    scenario = str((facts.get("meta") or {}).get("scenario") or "")
    units = pipe.split_groups(await pk.groups_for(scenario))
    hard = await pk.rules_for(scenario, pk.RULE_HARD)
    soft = await pk.rules_for(scenario, pk.RULE_SOFT)
    warnings = [p["msg"] for p in ready.get("problems") or []]
    if not units and not hard and not soft:
        blocked = "；".join(p["msg"] for p in ready.get("problems") or []
                            if p.get("level") == "block")
        return StepResult.fail(
            f"这一单审不出任何东西（场景 {scenario or '不限'} 下既没有生效问题项，"
            f"也没有生效审查规则）" + (f"：{blocked}" if blocked else ""),
            valuetype="json")
    return StepResult.success({
        "units": units,
        "scenario": scenario,
        "hard": hard,
        "soft": soft,
        "ready": ready,
        "warnings": warnings,
        "fingerprint": await pk.fingerprint(),
        "counts": {"groups": len(units), "questions": sum(u["count"] for u in units),
                   "hard": len(hard), "soft": len(soft)},
    }, valuetype="json")


# ---------------------------------------------------------------------------
# 增量范围
# ---------------------------------------------------------------------------

@step(desc="划重审范围：整改后的二次回传只重跑受影响的那几问",
      requires=["load_baseline", "read_material", "plan_review"])
async def diff_baseline(ctx: dict) -> StepResult:
    """能复用旧结论的条件是四件同时成立，缺一件就全量。

    基线可用、知识指纹相同、材料内容指纹相同、这一问的表单答复没变。前两件不成立时
    「条文换版了」会让旧结论指错条款；第三件不成立时旧结论的引文在新材料里根本不存在，
    出处核验会成片失败 —— 那比多跑几问更难看，所以宁可重跑。

    第一级**每次都全跑**，不参与这一格的范围划分：它一次模型都不打，省不下钱，而方案对
    它的要求是「零漏报」—— 表单上任何一处改动都可能让某条比字段的规则从不命中变成命中。
    """
    base, mat, plan = ctx["load_baseline"], ctx["read_material"], ctx["plan_review"]
    want = [str(q.get("qno") or "").strip()
            for u in plan["units"] for q in u["questions"] if _text(q.get("qno"))]
    diff = pr.diff_facts(base.get("facts"), mat["facts"])
    reasons: list[str] = []
    full = False

    if not base["asked"]:
        full, reasons = True, [base["why"]]
    elif not base["usable"]:
        full, reasons = True, [base["why"]]
    elif base["fingerprint"] != plan["fingerprint"]:
        full, reasons = True, ["知识底座的口径换版了（生效行或版本号与基线不同）："
                               "旧结论引的条文可能已经不是那一条，逐问全部重审"]
    elif base["digest"] != mat["material_digest"]:
        full, reasons = True, ["材料内容变了（文件名可以一样，正文不一样）："
                               "旧结论的引用在新材料里未必还在，逐问全部重审"]
    elif diff["meta_changed"]:
        full, reasons = True, ["表单抬头（场景 / 活动类型）变了：条文和历史案例的筛选范围"
                               "跟着变了，逐问全部重审"]

    if full:
        rerun, reused = list(want), []
    else:
        touched = set(diff["changed_qnos"])
        judged_before = set(base["card_qnos"])
        # 「这次要审但基线没答过」也要重跑：新增的问题项、上次整组失败的那几问都在这里回来。
        rerun = [q for q in want if q in touched or q not in judged_before]
        reused = [q for q in want if q not in set(rerun)]

    return StepResult.success({
        "mode": "全量审查" if full else "增量重审",
        "full": full,
        "baseline_task": base["task_id"],
        "rerun": rerun,
        "reused": reused,
        "changed": diff["changed"],
        "changed_qnos": diff["changed_qnos"],
        "attachments_changed": diff["attachments_changed"],
        "reasons": reasons,
    }, valuetype="json")


# ---------------------------------------------------------------------------
# 第一级：确定性检查
# ---------------------------------------------------------------------------

@step(desc="第一级确定性检查：规则引擎比字段，一次模型都不打",
      requires=["read_material", "plan_review"])
async def hard_check(ctx: dict) -> StepResult:
    """这一格吃的必须是**明文**事实卡片。

    和 ``pia_necessity.match_scenarios`` 同一个理由：假名化之后再比 ``op=contains``
    （「附件里有没有同意书」）永远比不中，而这一级压根不打模型，没有「PII 入模」这一步
    要防。真正需要遮的是第二级。

    每条规则都有一行落点，包括不命中的那些 —— 「零漏报」在报告上的体现不是「只列命中的」，
    而是「查过的每一条都写了查过、结果是什么」。``check`` 空着是「这条规则只写了语义口径、
    没写怎么比字段」（业务口径冻结会上的常态），算判不了而不是不命中。
    """
    plan, mat = ctx["plan_review"], ctx["read_material"]
    facts = mat["facts"]
    position_of = {str(q.get("qno") or "").strip(): _text(q.get("position"))
                   for u in plan["units"] for q in u["questions"]}

    rows: list[dict[str, Any]] = []
    for rule in plan["hard"]:
        rid = _text(rule.get("rid"))
        qnos = [_text(x) for x in pipe.as_list(rule.get("question_ids")) if _text(x)]
        positions: list[str] = []
        for qno in qnos:
            pos = position_of.get(qno, "")
            if pos and pos not in positions:
                positions.append(pos)
        row: dict[str, Any] = {
            "rid": rid, "label": _text(rule.get("label")),
            "grade": rule.get("grade") or "", "action": rule.get("action") or "",
            "qnos": qnos, "positions": positions,
            "source_ref": _text(rule.get("source_ref")),
            "version": rule.get("version"),
        }
        if not rule.get("check"):
            row.update({"hit": pipe.HIT_UNKNOWN, "confidence": "低",
                        "basis": ["这条规则没写确定性比较式（只有语义口径），第一级无从比起，"
                                  "该由第二级或人来判"]})
        else:
            res = pk.evaluate_tree(rule["check"], facts, key_prefix=rid)
            row.update({
                "hit": pipe.HIT_LABEL.get(res["ok"], pipe.HIT_UNKNOWN),
                "basis": pipe.render_basis(res["why"]),
                "confidence": pipe.confidence_of(res["ok"], pending=len(res["pending"]),
                                                 judged=res["judged"]),
            })
        row["advice"] = pr.advice_of_hard(row)
        rows.append(row)

    return StepResult.success({
        "rows": rows,
        "counts": {"rules": len(rows),
                   "hit": len([r for r in rows if r["hit"] == pipe.HIT_YES]),
                   "unknown": len([r for r in rows if r["hit"] == pipe.HIT_UNKNOWN]),
                   "redline": len([r for r in rows
                                   if r["hit"] == pipe.HIT_YES
                                   and r["grade"] == pk.GRADE_REDLINE])},
        # 第一级看的是明文，这一格只记「数出来的名单条数从哪来」，不带任何正文
        "roster": {k: mat["roster"][k] for k in ("count", "source", "why", "declared")},
    }, valuetype="json")


# ---------------------------------------------------------------------------
# 第二级：语义审查
# ---------------------------------------------------------------------------

def _review_user(material: str, unit: dict, rules: list[dict], cases: list[dict],
                 answers: dict[str, Any]) -> str:
    """一组的 user 段：**材料在前、问题在后**。

    理由和能力② 一样，而且这一条更吃这一口 —— 同一份任务里这 N 次调用的材料部分逐字节
    相同，公共前缀缓存按前缀命中，材料是正文的九成。
    """
    lines = [f"材料：\n{material}", "",
             f"本组主题：{unit['name']}（{unit['count']} 问，逐问审表单已填的那条）", "",
             pipe.questions_block(unit["questions"], answers)]
    lines += ["", "可引用的条文（rids 只能从这里挑）：", pipe.rules_block(rules)]
    if cases:
        lines += ["", "同场景历史案例（只作参考，不作判据）：", pipe.cases_block(cases)]
    return "\n".join(lines)


@step(desc="第二级语义审查：每 8 问一次调用，只跑受影响的那几问",
      requires=["read_material", "plan_review", "diff_baseline"])
async def semantic_review(ctx: dict) -> StepResult:
    """扇出 + 出处校验 + 复用旧卡在这一格里发生，因为它仨要用同一把遮罩和同一份编号索引。

    三样东西一起遮（同一个 vault）：材料正文、**人已填的那两列**、历史案例。第二样容易漏：
    表单理由是业务手写的，里面就写着员工姓名和证件号，不遮等于把明文送进模型；第三样是
    能力② 那边还没补的一处（这里先按规矩做）。

    复用的那几问不进 ``fan_out``：一次模型都不打，卡从基线报告里搬过来并标 ``reused``，
    报告上「这一条是这次查的 / 这一条是上次查的这次没变」当场可分。
    """
    plan, scope = ctx["plan_review"], ctx["diff_baseline"]
    facts = ctx["read_material"]["facts"]
    answers = facts.get("q") or {}
    units = plan["units"]
    want_rerun = set(scope["rerun"])
    # 组只留「这次要重审的那几问」：整组 8 问里只改了 1 问时，把另外 7 问再问一遍模型，
    # 增量省下的钱又吐回去了；而且那 7 问的新结论会盖掉本可沿用的旧卡，账就对不上了。
    # 表单压根没填的那几问也不进扇出：预审审的是「已填那条成不成立」，没填的直接落
    # 「需人工」，问一遍模型只会回来一句「判不了」，钱白花。
    todo = []
    for u in units:
        qs = [q for q in u["questions"]
              if str(q.get("qno") or "").strip() in want_rerun
              and _filled(answers, str(q.get("qno") or "").strip())]
        if not qs:
            continue
        name = u["name"]
        # 只在真的重审一小截时标出来：首审那份报告里写「本次重审 5/5 问」是句废话，
        # 还会让人以为这一单走了增量（而增量能不能复用是报告上最要紧的那件事之一）。
        if not scope["full"] and len(qs) < len(u["questions"]):
            name = f"{name}（本次重审 {len(qs)}/{len(u['questions'])} 问）"
        todo.append({**u, "questions": qs, "count": len(qs), "name": name})

    reused: dict[str, dict[str, Any]] = {}
    if scope["reused"] and scope["baseline_task"]:
        reused = await _reused_cards(scope["baseline_task"], set(scope["reused"]))

    usage: dict[str, Any] = {}
    new_by_qno: dict[str, dict[str, Any]] = {}
    groups: list[dict[str, Any]] = []
    dropped: list[str] = []
    answered = 0
    vault = pii.Vault()
    material: dict[str, Any] = {"segments": 0, "shown": 0, "truncated": False, "upto": 0}
    cases_sent: list[dict[str, Any]] = []
    grade_by_rid = {_text(r.get("rid")): r for r in plan["hard"] + plan["soft"]}

    if todo:
        index = pipe.number_segments(pii.mask_doc(ctx["read_material"]["doc"], vault))
        material = pipe.render_material(index)
        masked_answers = pii.mask_any(answers, vault)
        cases = await pk.search_cases(
            scenario=plan["scenario"],
            activity_type=str((facts.get("meta") or {}).get("activity_type") or ""))
        cases_sent = pii.mask_any(cases, vault)
        case_ids = [_text(c.get("case_id")) for c in cases_sent]

        async def call(i: int, unit: dict) -> dict[str, Any]:
            rules = pr.rules_for_unit(plan["soft"],
                                      [str(q.get("qno") or "") for q in unit["questions"]])
            out = await model_json(REVIEW_SYSTEM,
                                   _review_user(material["text"], unit, rules,
                                                cases_sent, masked_answers),
                                   runtime=pp.llm_args("semantic_review"), temperature=0.0,
                                   require=("reviews",))
            merge_usage(usage, out.get("usage"))
            if not out["ok"]:
                raise RuntimeError(out["error"] or "回来的正文里没有 reviews 那格")
            return {"raw": out["data"].get("reviews"), "rids": [_text(r["rid"]) for r in rules]}

        results = await pipe.fan_out(todo, call, concurrency=CONCURRENCY)
        for unit, res in zip(todo, results):
            allowed = set((res["data"] or {}).get("rids") or []) if res["ok"] else set()
            wanted = {str(q.get("qno") or "").strip(): q for q in unit["questions"]}
            got: dict[str, dict[str, Any]] = {}
            error = "" if res["ok"] else (res.get("error") or "")
            for item in pipe.as_list((res["data"] or {}).get("raw") if res["ok"] else []):
                if not isinstance(item, dict):
                    continue
                qno = str(item.get("qno") or "").strip()
                if qno not in wanted or qno in got:
                    continue              # 自造编号、重复回同一条，只认第一份
                got[qno] = item
            for qno, q in wanted.items():
                if qno in got:
                    new_by_qno[qno] = _make_card(
                        qno, q, got[qno], unit, material=material,
                        answers=answers, allowed_rids=allowed, case_ids=case_ids,
                        grade_by_rid=grade_by_rid, dropped=dropped)
                    answered += 1
                else:
                    new_by_qno[qno] = _manual_card(
                        qno, q, unit, answers,
                        why=f"这一组没审成（{error}）" if error else "这一问模型没有回答")
            groups.append({"key": unit["key"], "name": unit["name"],
                           "count": unit["count"], "ok": res["ok"],
                           "answered": len(got), "error": error})
        new_by_qno = pii.unmask_answer(new_by_qno, vault)

    # 合卡按本次的计划顺序，不按「跑完的顺序」：报告是照着表单逐格看的。
    cards: list[dict[str, Any]] = []
    for unit in units:
        for q in unit["questions"]:
            qno = str(q.get("qno") or "").strip()
            if not qno:
                continue
            if qno in new_by_qno:
                cards.append(new_by_qno[qno])
            elif qno in reused:
                cards.append(reused[qno])
            else:
                cards.append(_manual_card(
                    qno, q, unit, answers,
                    why=pr.NOT_FILLED_NOTE if not _filled(answers, qno)
                    else "这一问既没跑成，基线里也没有可沿用的结论"))

    return StepResult.success({
        "cards": cards,
        "groups": groups,
        "asked": len(scope["rerun"]),
        "answered": answered,
        "reused": len([c for c in cards if c.get("reused")]),
        "cases_used": len(cases_sent),
        "dropped": dropped,
        "usage": usage,
        "pii": vault.report(),
        "material": {"segments": material["segments"], "shown": material["shown"],
                     "truncated": material["truncated"]},
    }, valuetype="json")


async def _reused_cards(task_id: str, want: set[str]) -> dict[str, dict[str, Any]]:
    """从基线报告里挑出这次能沿用的那几张卡。

    只在 ``scope["reused"]`` 非空时才读那一格全文（上百 KB 的问题卡清单）。认不出的编号
    直接跳过 —— 少一张卡的表现是那一问变成「需人工」，多一张对不上号的卡的表现是
    报告上有一条来路不明的结论。
    """
    report = step_view.unwrap(await task_repo.step_full(task_id, "assemble_report")) or {}
    out: dict[str, dict[str, Any]] = {}
    for c in report.get("cards") or []:
        qno = _text(c.get("qno"))
        if qno in want and qno not in out:
            out[qno] = {**c, "reused": True}
    return out


def _filled(answers: dict[str, Any], qno: str) -> str:
    """表单上已填的那条结论（原文照抄，归一交给 :func:`common.pia.pipeline.norm_satisfy`）。"""
    return _text((answers.get(qno) or {}).get("satisfy"))


def _manual_card(qno: str, q: dict, unit: dict, answers: dict[str, Any], *,
                 why: str) -> dict[str, Any]:
    """一张「这一问没审成」的卡：形态和审过的完全一致，只是落点是需人工。

    报告上每一问都得有一行。缺了卡的那几问如果不补一张，读的人只能自己数「58 问怎么
    报告里只有 51 条」—— 那正是能力② 收掉「两份清单」时踩过的同一个坑。
    """
    card = {
        "qno": qno, "position": _text(q.get("position")),
        "group": unit["name"], "text": _text(q.get("text"))[:120],
        "stated": _filled(answers, qno), "upheld": pr.UPHOLD_UNKNOWN, "reason": "",
        "cite": {}, "rule_ids": [], "case_ids": [],
        "status": pr.REVIEW_MANUAL, "why": why, "redline": False,
        "confidence": "低", "reused": False,
    }
    card["advice"] = pr.advice_of_card(card)
    return card


def _make_card(qno: str, q: dict, item: dict[str, Any], unit: dict, *,
               material: dict[str, Any], answers: dict[str, Any],
               allowed_rids: set[str], case_ids: list[str],
               grade_by_rid: dict[str, dict[str, Any]],
               dropped: list[str]) -> dict[str, Any]:
    """模型答过的那一问 → 一张预审卡。

    ``rids`` / ``case_ids`` 先按**这一次送出去的清单**过滤再留档：模型很乐意顺手编一个
    看着像的条款号，而报告上的「引用条款」一旦有一个是编的，整份报告的可核对性就没了。
    被丢掉的那几条记进 ``dropped``（步骤正文里可读），不当没发生。
    """
    cite = _cite_view(pipe.resolve_cite(item.get("cite"), material["index"]))
    uphold = pr.norm_uphold(item.get("upheld") or item.get("uphold"))
    stated = _filled(answers, qno)
    status, why = pr.review_status(item, cite=cite, uphold=uphold, filled=bool(stated))
    rids = []
    for raw in pipe.as_list(item.get("rids") or item.get("rule_ids")):
        rid = _text(raw)
        if not rid:
            continue
        if rid in allowed_rids:
            if rid not in rids:
                rids.append(rid)
        else:
            dropped.append(f"{qno}｜引用的条文 {rid} 没送给模型，这条不计入依据")
    hits = []
    for raw in pipe.as_list(item.get("case_ids") or item.get("cases")):
        cid = _text(raw)
        if not cid:
            continue
        if cid in case_ids:
            if cid not in hits:
                hits.append(cid)
        else:
            dropped.append(f"{qno}｜引用的案例 {cid} 没送给模型，这条不计入依据")
    card = {
        "qno": qno, "position": _text(q.get("position")),
        "group": unit["name"], "text": _text(q.get("text"))[:120],
        "stated": stated, "upheld": uphold,
        "reason": _text(item.get("reason") or item.get("理由")),
        "cite": cite, "rule_ids": rids, "case_ids": hits,
        "status": status, "why": why,
        "redline": any((grade_by_rid.get(r) or {}).get("grade") == pk.GRADE_REDLINE
                       for r in rids),
        "confidence": pipe.confidence_of_item(cite_how=cite.get("how") or "",
                                              has_answer=True,
                                              manual=status == pr.REVIEW_MANUAL),
        "reused": False,
    }
    card["advice"] = pr.advice_of_card(card)
    return card


# ---------------------------------------------------------------------------
# 汇总
# ---------------------------------------------------------------------------

@step(desc="汇总：风险建议 + 两级清单 + 表单位置索引 + 那份账 + 知识留痕",
      requires=["load_baseline", "read_material", "plan_review", "diff_baseline",
                "hard_check", "semantic_review"])
async def assemble_report(ctx: dict) -> StepResult:
    """交出去的是**建议**，不是结论：``risk_advice`` 旁边永远跟着那一句免责。

    刻意没有 ``risk_level`` 那一格。定级权在合规人员（方案原话「人工可一键采纳/不采纳/
    改判」），留一个空字段等于请下一个人往里写值。

    问题卡只有一份（``cards``），「哪些要人看」由 ``status`` 筛，不再另发 ``risk`` /
    ``manual`` 两份清单 —— 同一件事存三处，改一处漏两处。``risk_view`` 不是第四份清单：
    它按表单位置收的是指针和计数，正文一律从 ``cards`` / ``hard_rules`` 里取。
    """
    plan, mat = ctx["plan_review"], ctx["read_material"]
    scope, hard = ctx["diff_baseline"], ctx["hard_check"]
    judged = ctx["semantic_review"]
    facts, cards, rows = mat["facts"], judged["cards"], hard["rows"]

    summary = pr.summarize_review(cards, rows)
    reasons: list[str] = []
    if summary["risk"]:
        reasons.append(f"{summary['risk']} 问已填的结论材料不支持："
                       f"{'、'.join(_text(q) for q in summary['risk_qnos'][:5])}")
    if summary["conflicts"]:
        # 只看红线会漏掉建议级：一条「表单人数和名单条数对不上」也是程序查出来的事实，
        # 方案对第一级的要求是零漏报 —— 漏报包括「命中了却没往人眼前放」。红线那条数
        # 单独带在后面，读的人一眼知道这一单里最要命的那几件占几条。
        reasons.append(f"{summary['conflicts']} 条确定性规则命中"
                       f"（其中红线 {summary['redline']} 条）："
                       f"{'、'.join(_text(r) for r in summary['conflict_rids'][:5])}")
    if summary["hard_unknown"]:
        reasons.append(f"{summary['hard_unknown']} 条确定性规则程序判不了："
                       f"{'、'.join(_text(r) for r in summary['unknown_rids'][:5])}，"
                       "比字段这件事要人核")
    if summary["manual"]:
        reasons.append(f"{summary['manual']} 问要人看，原因逐条写在依据里")
    if not plan["hard"]:
        reasons.append("这一单没有第一级可跑（生效规则里没有确定性那几条）："
                       "「零漏报」那条要求这次只能靠语义审查兜")
    if not plan["soft"]:
        reasons.append("这一单没有第二级条文可引（生效规则里没有语义级那几条）："
                       "报告里的引用条款会是空的")
    failed = [g for g in judged["groups"] if not g["ok"]]
    if failed:
        reasons.append(f"这 {len(failed)} 组没审成：" +
                       "；".join(f"{g['name']}（{g['error'][:60]}）" for g in failed[:3]))
    if judged["dropped"]:
        reasons.append(f"{len(judged['dropped'])} 处引用了没送给模型的条文/案例编号，"
                       "已按「这条不算」处理")
    if mat["roster"]["why"]:
        reasons.append(f"名单条数没能从材料里数出来（{mat['roster']['why']}）")
    if mat["material_from"].startswith("基线"):
        reasons.append(f"这一单审的是{mat['material_from']}：本次没送到能读的新附件，"
                       "报告上的出处都指向那一份")
    elif mat["missing"]:
        reasons.append("这些附件没读到内容：" + "；".join(mat["missing"][:3]))
    if mat["parsed_truncated"]:
        why = "；".join(mat["parse_warnings"] or [])
        reasons.append("材料在解析阶段就按字数上限截过，后面的内容根本没成段" +
                       (f"：{why}" if why else ""))
    if judged["material"]["truncated"]:
        reasons.append(f"材料正文超过上限，只送出 {judged['material']['shown']}/"
                       f"{judged['material']['segments']} 段，后面那几段模型根本没看到")
    if plan["ready"].get("demo_only"):
        reasons.append("现在生效的口径全是结构示例，业务口径还没进来："
                       "这一份预审只能当链路验证看，不能拿去给客户")

    stamp = pipe.knowledge_stamp(
        rules=plan["hard"] + plan["soft"],
        questions=[{"qno": q["qno"], "version": q.get("version")}
                   for u in plan["units"] for q in u["questions"]],
        readiness=plan["ready"], fingerprint=plan["fingerprint"])

    return StepResult.success({
        "form_id": (facts.get("meta") or {}).get("form_id", ""),
        "scenario": plan["scenario"],
        "risk_advice": pr.overall_advice(cards, rows),
        "disclaimer": pr.DISCLAIMER,
        "hard_rules": rows,
        "soft_rules": [{"rid": _text(r.get("rid")), "label": _text(r.get("label")),
                        "grade": r.get("grade") or "", "action": r.get("action") or "",
                        "source_ref": _text(r.get("source_ref")),
                        "version": r.get("version")} for r in plan["soft"]],
        "cards": cards,
        "risk_view": pr.risk_view(cards, rows),
        "summary": summary,
        "basis": [pr.render_hard_line(r) for r in rows] +
                 [pr.render_review_line(c) for c in cards],
        "escalate": bool(reasons),
        "escalate_reason": "；".join(reasons),
        "knowledge": stamp,
        "notice": plan["warnings"],
        "incremental": {
            "mode": scope["mode"],
            "baseline_task": scope["baseline_task"],
            "rerun": len(scope["rerun"]),
            "reused": len(scope["reused"]),
            "changed_qnos": scope["changed_qnos"],
            "reasons": scope["reasons"],
        },
        # —— 以下不进回调：编排台「步骤全文」看得到，客户拿的是上面那几格
        "facts_notes": mat["notes"],
        "undeclared_paths": mat["undeclared"],
        "material_from": mat["material_from"],
        "material_counts": mat["counts"],
        "material_sent": judged["material"],
        "roster": mat["roster"],
        "groups": judged["groups"],
        "dropped_refs": judged["dropped"],
        "llm": {"asked": judged["asked"], "answered": judged["answered"],
                "reused": judged["reused"], "cases_used": judged["cases_used"],
                "usage": judged.get("usage") or {},
                "read_usage": mat.get("usage") or {},
                "pii": judged.get("pii") or {}},
    }, valuetype="json")


def build_flow() -> Flow:
    return (
        Flow("PIA 合规预审核")
        .add(load_baseline)
        .add(read_material)
        .add(plan_review)
        .add(diff_baseline)
        # 第一级排在第二级前面（和方案的读法一致），但两者互不依赖：
        # 确定性检查不吃模型结果，模型那一趟也不看它判成什么。
        .add(hard_check)
        .add(semantic_review)
        .add(assemble_report)
    )
