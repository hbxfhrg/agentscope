# -*- coding: utf-8 -*-
"""能力② 表单预填写的编排步：材料 → 要素 → 逐项扇出 → 出处闸门 → 预填清单。

五步一条主链（对应方案「编排层」那五步）
----------------------------------------
``read_material`` 收单并把附件整成带位置的片段表 → ``plan_questions`` 从数据现算扇出形状
（每 8 问一段）→ ``extract_elements`` 一次调用抽完活动要素 → ``answer_questions`` 分段并行
判定 + 逐条出处校验 → ``assemble_form`` 汇总成「能直接落进表单的那一份 + 要人写的那一份」。
计划排在抽取前面：问不出东西的单子不该先付一次整份材料的钱。

闸门在哪、模型在哪
------------------
模型只干两件事：抄取值、判结论。**成不成立一律由程序判**（
:func:`common.pia.pipeline.gate_elements` / :func:`~common.pia.pipeline.card_status`），
判据是「引文逐字命中本次送出去的那份正文」。所以这里没有「模型置信度」那一格 ——
模型自己报 0.9 不改变任何处理，见 :func:`common.pia.pipeline.confidence_of_item`。

为什么用 :func:`common.pia.pipeline.fan_out` 而不是引擎的 ``add_parallel``
-------------------------------------------------------------------------
引擎的并行扇出在**建流程时**摊平成步骤行，而这一条的分组来自数据库里的问题项表：业务导入
58 问、重新分组，都不该要求重启服务。代价是进度条只有「这一整步在做」的粒度，组内的成败
写在步骤正文里（``groups``），编排台「步骤全文」逐组可读。

遮罩的位置
----------
和 ``pia_necessity`` 同一条规矩：**每个打模型的步骤现遮一份**，vault 只活在本次步骤对象里，
不落库、不进指纹。抽取和逐项判定各遮各的、各校验各的，两边互不引用 —— 逐项判定**不吃**抽取
抽出来的那些值，因为那些已经回填成明文，为了少打几次模型把明文再送一遍，破的是「PII 不入模」
那条规矩。
"""
from __future__ import annotations

from typing import Any

from common.pia import docs as pdocs
from common.pia import knowledge as pk
from common.pia import material as pimat
from common.pia import pipeline as pipe
from common.pia import pii as pii
from common.llm_client import merge_usage, model_json
from flows.engine import Flow, StepResult, step

from . import prompt_parts as pp

#: 平铺写法认的六个顶层键（与 ``fact_card`` 的 inline 参数同一份，两处必须一致）。
#: ``file_id`` 不在这里：它是平台上传口的便捷字段，收在 :func:`read_material` 里，
#: 走的是「附件引用」那一条路而不是「表单字段」那一条。
INLINE_KEYS = ("form_id", "scenario", "activity_type", "answers", "elements", "attachments")

#: 同时打出去几路。58 问切 8 段就是 8 次调用，不限并发会同时压满网关的配额；
#: 4 路是「一段失败重跑不会拖满全场」和「总耗时」之间折中的取值，实测要调就改这一格。
CONCURRENCY = 4

ANSWER_SYSTEM = (
    "你是个人信息保护影响评估（PIA）的表单填写助手。下面给你一份带编号的材料正文"
    "（每行形如「材料[12]｜位置｜正文」）、若干条问题项，以及同场景的历史案例。逐问回答"
    "结论、理由和它依据的那句话。\n"
    "要求：\n"
    "1) 只答列出的每一问，qno 原样带回。不要合并两问、不要自己补问；漏答的那几问由程序"
    "记成「需人工」，比硬凑一个答案有用。\n"
    "2) satisfy 只能是「是」「否」「不适用」三种之一。材料不足以定这三者之一时整条不输出"
    "—— 不要写「可能」「待定」「基本满足」这类说法，程序认不出就等于没答。\n"
    "3) reason 一到两句中文，说清这个结论依据的是材料里的哪件事，不要复述问题原文。\n"
    "4) cite.quote 必须是材料正文里**逐字出现**的一句话（不超过 60 字，不要改写、不要拼接"
    "两段），no 是这句话所在行的编号。程序会拿 quote 逐字回材料里核验，对不上这一问作废。\n"
    "5) 记不清编号可以只给 quote、把 no 留空，程序自己查在哪个位置；但不许为了让编号看着对"
    "而编造 quote，也不许把 no 填成没送进正文的编号。\n"
    "6) 形如 [[姓名#1]]、[[证件号#2]] 的是去标识占位符，原样引用，不要还原或猜测真实身份。\n"
    "7) 历史案例只用来对齐「这类活动通常怎么判」，不是这一单的判据；结论仍然必须落在材料"
    "里那句话上。\n"
    "严格只输出一个 JSON 对象，不要任何解释文字、不要 Markdown 代码块：\n"
    "{\"answers\": [{\"qno\": \"问题编号\", \"satisfy\": \"是|否|不适用\", "
    "\"reason\": \"一到两句\", \"cite\": {\"no\": 12, \"quote\": \"原句\"}}]}"
)


def _answer_user(material: str, unit: dict, cases: list[dict]) -> str:
    """一组问的 user 段。

    **材料在前、问题在后**：同一份任务里这 N 次调用的前缀逐字节相同，公共前缀缓存就吃
    这一口 —— 材料是正文的九成，问题只有几百字。顺序反过来等于每次都重送一遍材料。
    """
    lines = [f"材料：\n{material}", "",
             f"本组主题：{unit['name']}（{unit['count']} 问，逐问回答）", "",
             pipe.questions_block(unit["questions"])]
    if cases:
        lines += ["", "同场景历史案例（只作参考，不作判据）：", pipe.cases_block(cases)]
    return "\n".join(lines)


@step(desc="收单 + 读材料：附件整成带位置的片段表（一份读不到不废整单）")
async def read_material(ctx: dict) -> StepResult:
    """表单和材料一起来，缺一样就当场红。

    这一条和 ``pia_necessity`` 最大的形状差别在输入面：必要性判断提单时只有表单，预填写
    必须看到材料。所以「附件为空」在这里是事故而不是常态 —— 让它流下去只会得到一份
    「58 问全部需人工」的空结果，读起来像模型不行，实际是没人传文件。

    附件在这一条里收的是**引用**（上传件的 ``file_id``、下载地址、本地路径、带内容的对象、
    只有文件名），怎么变成字节见 :mod:`common.pia.material`。事实卡片那一格仍然只放文件名：
    业务写的条件是「附件里有没有同意书」（``op=contains``），把整条引用塞进去会让那一格
    读起来像坏了。
    """
    form = ctx.get("form")
    inline = {k: ctx[k] for k in INLINE_KEYS if ctx.get(k) not in (None, "")}
    stated = inline.pop("attachments", None)
    facts, notes = pipe.fact_card(form, **inline)
    refs = pipe.as_list(stated) or list(facts.get("attachments") or [])
    if ctx.get("file_id"):
        refs.append(ctx["file_id"])
    if not refs:
        return StepResult.fail(
            "预填写需要看到材料原文：attachments 传附件引用（file_id / 下载地址 / "
            "本地路径 / 带 payload 的对象都行），一份都没传时无从抽起",
            valuetype="json")

    runtime = pp.resolved_runtime("read_material")
    usage: dict[str, Any] = {}
    try:
        loaded = await pimat.load(refs, model=runtime["model"], usage_out=usage)
    except pdocs.DocError as exc:
        return StepResult.fail(str(exc), valuetype="json")

    doc = loaded["doc"]
    # 名字以真正读到的落点为准：顶层 file_id 传进来的是那串 32 位编号，磁盘上那份叫
    # 「aaa….txt」。事实卡片这一格要能看出格式，一串十六进制在页面上跟报错代码没区别。
    facts["attachments"] = [i["name"] for i in loaded["items"]]
    missing = [f"{i['name']}：{i['why']}" for i in loaded["items"] if not i["ok"]]
    return StepResult.success({
        "facts": facts,
        "notes": notes,
        "undeclared": pipe.check_facts_declared(facts),
        "doc": doc,
        # 每条引用的落点。**不含原文字节**：``pimat`` 那条路上带着 ``item.payload``，
        # 原样落到步骤行就是把一份材料在库里存了两份（正文已经进 ``doc`` 了）。
        "items": [{k: i[k] for k in ("name", "ok", "why", "bytes", "via") if k in i}
                  for i in loaded["items"]],
        "counts": loaded["counts"],
        "missing": missing,
        "usage": usage,
        # 解析阶段（pia_docs 每份/合并后的字数上限）就截过一次，和送模型时截是两件事：
        # 前者连片段都没造出来，后者是造出来了但没送。
        "parsed_truncated": bool(doc.get("truncated")),
        "parse_warnings": list(doc.get("warnings") or [])[:5],
    }, valuetype="json")


@step(desc="要素抽取：一次调用抽完活动要素，每条都过出处闸",
      requires=["read_material"])
async def extract_elements(ctx: dict) -> StepResult:
    """七个活动要素（时间/地点/人数/构成/处理环节/供应商/信息类型）。

    抽回来的值只有**出处逐字对上本次送出的正文**才进 ``values``；出处不成立的那条照样
    进 ``cards`` 并写明原因 —— 业务要看的是「哪几件材料里真写了、哪几件 AI 抄岔了」，
    不是「七格里有三格不知为什么是空的」。
    """
    material_in = ctx["read_material"]
    doc = material_in["doc"]
    vault = pii.Vault()
    index = pipe.number_segments(pii.mask_doc(doc, vault))
    material = pipe.render_material(index)
    names = list(pipe.ELEMENT_DEFAULTS)
    if not material["upto"]:
        return StepResult.success({
            "values": {}, "cards": [], "dropped": [], "skipped": "材料正文没读到一句话",
            "counts": {"asked": len(names), "got": 0, "usable": 0, "lost": 0},
            "usage": {}, "pii": vault.report(), "material": _material_note(material),
        }, valuetype="json")

    runtime = pp.resolved_runtime("extract_elements")
    out = await model_json(pipe.EXTRACT_SYSTEM, pipe.extract_user(material["text"], names),
                           runtime=pp.llm_args("extract_elements"), temperature=0.0,
                           require=("elements",))
    if not out["ok"]:
        # 抽不到要素不拦流程：逐项判定还照样能问，只是表单上那几格空着由人填。
        return StepResult.success({
            "values": {}, "cards": [], "dropped": [], "error": out["error"],
            "counts": {"asked": len(names), "got": 0, "usable": 0, "lost": 0},
            "usage": out.get("usage") or {}, "pii": vault.report(),
            "material": _material_note(material),
        }, valuetype="json")

    gated = pipe.gate_elements(out["data"], material["index"], names=names)
    return StepResult.success({
        "values": pii.unmask_answer(gated["values"], vault),
        "cards": pii.unmask_answer(gated["cards"], vault),
        "dropped": gated["dropped"],
        "counts": gated["counts"],
        "usage": out.get("usage") or {},
        "pii": vault.report(),
        "material": _material_note(material),
    }, valuetype="json")


def _material_note(material: dict[str, Any]) -> dict[str, Any]:
    """这一趟实际送出去多少正文、截没截 —— 两份材料账合并前的原始形状。"""
    return {"segments": material["segments"], "shown": material["shown"],
            "truncated": material["truncated"], "upto": material["upto"]}


@step(desc="读问题项并按主题组切段：扇出形状从数据现算，加问不用重启",
      requires=["read_material"])
async def plan_questions(ctx: dict) -> StepResult:
    """问题项是数据，所以这里不写死「58 问」。

    ``scenario`` 传了就把问题项收窄到那个场景（``scenarios`` 留空的算通用，任何场景都吃），
    没传就是全部生效问题项 —— 首期只放开一个场景时两者通常等价，但让调用方选，别让这一层猜。

    这一排在建流程链上**排在抽取前面**：计划不要钱，抽取要钱。问出零问的单子如果先抽一遍
    要素，等于为一个必然为空的产物付一次整份材料的调用。
    """
    await pk.load()
    ready = await pk.readiness()
    facts = ctx["read_material"]["facts"]
    scenario = str((facts.get("meta") or {}).get("scenario") or "")
    groups = await pk.groups_for(scenario)
    units = pipe.split_groups(groups)
    warnings = [p["msg"] for p in ready.get("problems") or []]
    if not units:
        blocked = "；".join(p["msg"] for p in ready.get("problems") or []
                            if p.get("level") == "block")
        return StepResult.fail(
            f"这一单问不出任何东西（场景 {scenario or '不限'} 下没有生效问题项）" +
            (f"：{blocked}" if blocked else
             "：问题项都在，只是全被那道场景筛掉了，检查一下场景编号填得对不对"),
            valuetype="json")
    return StepResult.success({
        "units": units,
        "scenario": scenario,
        "ready": ready,
        "warnings": warnings,
        "counts": {"groups": len(units), "questions": sum(u["count"] for u in units),
                   "themes": len(groups)},
    }, valuetype="json")


@step(desc="逐项并行判定：每 8 问一次调用，一组失败只废这一组",
      requires=["plan_questions"])
async def answer_questions(ctx: dict) -> StepResult:
    """扇出 + 校验在这一格里发生，因为它俩必须用同一份遮罩和同一份编号索引。

    每组回来的答案先按 ``qno`` 对回该问（对不上的一律不收，防止模型自造编号），再过
    :func:`common.pia.pipeline.card_status` 那道闸。漏答、编号对不上、出处不成立三种形态
    都会变成「需人工 + 那一句原因」，不会静默变成「这一条没值」。

    这一步不吃 ``extract_elements`` 的结果：抽出来的要素带的是**明文**（回填之后），而这里的
    每次调用都得送假名。为了少打几次模型而把明文再送一遍，代价是那条「PII 不入模」的规矩。
    """
    plan = ctx["plan_questions"]
    units = plan["units"]

    doc = ctx["read_material"]["doc"]
    vault = pii.Vault()
    index = pipe.number_segments(pii.mask_doc(doc, vault))
    material = pipe.render_material(index)
    facts = ctx["read_material"]["facts"]
    cases = await pk.search_cases(scenario=plan["scenario"],
                                  activity_type=str(
                                      (facts.get("meta") or {}).get("activity_type") or ""))
    usage: dict[str, Any] = {}

    async def call(i: int, unit: dict) -> dict[str, Any]:
        out = await model_json(ANSWER_SYSTEM,
                               _answer_user(material["text"], unit, cases),
                               runtime=pp.llm_args("answer_questions"), temperature=0.0,
                               require=("answers",))
        # 先记账再判成败：「回来的不是 JSON」那一趟钱已经花了，只在失败时丢掉 usage 会让
        # 灰度期的成本账看着比实际便宜。
        merge_usage(usage, out.get("usage"))
        if not out["ok"]:
            raise RuntimeError(out["error"] or "回来的正文里没有 answers 那格")
        # 各组的桶是同一把尺子（prompt/completion/cached/calls…），直接累加；模型名以
        # 最后一次的为准，这一段所有组用的都是同一个档位。
        return {"raw": out["data"].get("answers")}

    results = await pipe.fan_out(units, call, concurrency=CONCURRENCY)

    cards: list[dict[str, Any]] = []
    groups: list[dict[str, Any]] = []
    answered = 0
    for unit, res in zip(units, results):
        wanted = {str(q.get("qno") or "").strip(): q for q in unit["questions"]}
        got: dict[str, dict[str, Any]] = {}
        error = "" if res["ok"] else (res.get("error") or "")
        for item in pipe.as_list(res["data"].get("raw") if res["ok"] else []):
            if not isinstance(item, dict):
                continue
            qno = str(item.get("qno") or "").strip()
            if qno not in wanted or qno in got:
                continue                     # 自造编号、重复回同一条，一律只认第一份
            got[qno] = item
        for qno, q in wanted.items():
            cards.append(_make_card(qno, q, got.get(qno) or {}, unit,
                                    material=material, group_error=error))
        answered += len(got)
        groups.append({"key": unit["key"], "name": unit["name"],
                       "count": unit["count"], "ok": res["ok"],
                       "answered": len(got), "error": error})

    return StepResult.success({
        "cards": pii.unmask_answer(cards, vault),
        "groups": groups,
        "asked": sum(u["count"] for u in units),
        "answered": answered,
        "cases_used": len(cases),
        "usage": usage,
        "pii": vault.report(),
        "material": _material_note(material),
    }, valuetype="json")


def _cite_view(cite: dict[str, Any]) -> dict[str, Any]:
    """出处卡里对外要的那几格。

    ``resolve_cite`` 还会带 ``snippets`` —— 每处最多 120 字的**材料原文**。校验的时候靠它
    挑位置，之后没用了：这些片段是遮过罩送进模型的，而这一坨答案回填明文之后要发回 OA，
    等于把材料原文（带姓名）再传一遍。OA 手里本来就有那份材料。
    """
    return {k: cite[k] for k in
            ("no", "quote", "found", "how", "loc", "requested_no", "claimed_loc", "note")
            if k in cite}


def _make_card(qno: str, q: dict, item: dict[str, Any], unit: dict, *,
               material: dict[str, Any], group_error: str) -> dict[str, Any]:
    """一问的落点：模型答的那三格过闸，没答的那几问也照样出一张卡。"""
    cite = _cite_view(pipe.resolve_cite(item.get("cite"), material["index"])) if item else {}
    satisfy = pipe.norm_satisfy(item.get("satisfy")) if item else ""
    status, why = pipe.card_status(item, cite=cite, satisfy=satisfy)
    if group_error and not item:
        why = f"这一组没判成（{group_error}）"
    manual = status == pipe.ITEM_MANUAL
    return {
        "qno": qno,
        "text": str(q.get("text") or "")[:120],
        "group": unit["name"],
        "satisfy": satisfy,
        "reason": str(item.get("reason") or item.get("理由") or "").strip(),
        "cite": cite,
        "status": status,
        "why": why,
        "cite_status": pipe.CITE_OK if cite.get("found") else pipe.CITE_BAD,
        "confidence": pipe.confidence_of_item(cite_how=cite.get("how") or "",
                                              has_answer=bool(item), manual=manual),
    }


@step(desc="汇总：预填清单 + 问题卡清单 + 那份账 + 知识留痕",
      requires=["read_material", "extract_elements", "plan_questions",
                "answer_questions"])
async def assemble_form(ctx: dict) -> StepResult:
    """把「能直接落进表单的那一份」和「要人写的那一份」分开交出去。

    AI 不许直接提交：这一格的产物是**预填**，提交人确认后由 OA 那边落库（方案里那句
    「AI 预填 + 人工确认」）。所以 ``questions`` 里一问一行、每行都带着结论、理由、出处和
    置信度，人一眼能看出哪几格可以照抄、哪几格必须自己写；「哪些要人写」是
    ``status=="需人工"`` 那几行，不再单独造一份 ``manual`` 清单 —— 两处存同一件事迟早对不上。
    """
    material_in = ctx["read_material"]
    extracted = ctx["extract_elements"]
    plan = ctx["plan_questions"]
    judged = ctx["answer_questions"]
    facts = material_in["facts"]
    cards = judged["cards"]
    summary = pipe.summarize_cards(cards)

    reasons: list[str] = []
    failed = [g for g in judged["groups"] if not g["ok"]]
    if failed:
        reasons.append(f"这 {len(failed)} 组没判成：" +
                       "；".join(f"{g['name']}（{g['error'][:60]}）" for g in failed[:3]))
    if summary["manual"] and not failed:
        reasons.append(f"{summary['manual']} 问要人写，原因逐条写在依据里")
    lost = int(extracted["counts"].get("lost") or 0)
    if lost:
        reasons.append(f"{lost} 个要素的值没通过出处核验，表单上那几格留空由人填")
    if material_in["missing"]:
        reasons.append("这些附件没读到内容：" + "；".join(material_in["missing"][:3]))
    if material_in.get("parsed_truncated"):
        why = "；".join(material_in.get("parse_warnings") or [])
        reasons.append("材料在解析阶段就按字数上限截过，后面的内容根本没成段" +
                       (f"：{why}" if why else ""))
    mat = judged.get("material") or {}
    if mat.get("truncated"):
        reasons.append(f"材料正文超过上限，只送出 {mat['shown']}/{mat['segments']} 段，"
                       "后面那几段模型根本没看到")
    if plan.get("ready", {}).get("demo_only"):
        reasons.append("现在生效的问题项全是结构示例，业务口径还没进来："
                       "这份预填只能当链路验证看，不能拿去给客户")

    fingerprint = await pk.fingerprint()
    # 留痕记的是「实际问过的那几问」的版本，不是库里当前生效的全部问题项：被场景筛掉的
    # 那些这一单没吃，写进留痕等于把没用上的口径也算成自己的依据。
    stamp = pipe.knowledge_stamp(
        questions=[{"qno": q["qno"], "version": q.get("version")}
                   for u in plan["units"] for q in u["questions"]],
        readiness=plan["ready"], fingerprint=fingerprint)
    basis = [pipe.render_card_line(c) for c in cards]
    basis += [pipe.render_element_line(c) for c in extracted["cards"]]

    return StepResult.success({
        "form_id": (facts.get("meta") or {}).get("form_id", ""),
        "scenario": plan["scenario"],
        "elements": extracted["values"],
        "questions": cards,
        "summary": summary,
        "basis": basis,
        "escalate": bool(reasons),
        "escalate_reason": "；".join(reasons),
        "knowledge": stamp,
        "notice": plan["warnings"],
        # —— 以下不进回调：编排台「步骤全文」看得到，客户拿的是上面那几格
        "facts_notes": material_in["notes"],
        "undeclared_paths": material_in["undeclared"],
        "material_counts": material_in["counts"],
        "material_sent": mat,
        "element_dropped": extracted["dropped"],
        "element_error": extracted.get("error", ""),
        "element_counts": extracted["counts"],
        "groups": judged["groups"],
        "llm": {"asked": judged["asked"], "answered": judged["answered"],
                "cases_used": judged.get("cases_used", 0),
                "usage": judged.get("usage") or {},
                "extract_usage": extracted.get("usage") or {},
                "read_usage": material_in.get("usage") or {},
                # 两处各自遮的账：抽取一趟、逐项判定一趟，vault 不共用（见模块文档）
                "pii": {"extract": extracted.get("pii") or {},
                        "answer": judged.get("pii") or {}}},
    }, valuetype="json")


def build_flow() -> Flow:
    return (
        Flow("PIA 表单预填写")
        .add(read_material)
        # 计划排在抽取前面：计划不要钱，抽取要钱。问出零问的单子先抽一遍要素，
        # 等于为一个必然为空的产物付一次整份材料的调用。
        .add(plan_questions)
        .add(extract_elements)
        # 扇出在这一格内部（组数来自问题项表，建流程时不知道有几组）
        .add(answer_questions)
        .add(assemble_form)
    )
