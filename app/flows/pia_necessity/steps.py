# -*- coding: utf-8 -*-
"""审批必要性判断的四步实现。

形状见 ``__init__.py`` 的模块文档。这里补两句实现里真正咬人的地方：

**为什么分两趟跑同一个决策树**
``match_scenarios`` 先裸跑一趟（不带任何模型答案）拿「程序判不了的那几条」，
``judge_semantics`` 只问这几条，``assemble_verdict`` 再带着答案跑第二趟拿终值。
两趟之间靠 ``evaluate_tree`` 的编号对齐（同一棵树的第 N 个 ``op=llm`` 叶子），
而第二趟必须重新合一结构：模型只交叶子的是非，``all`` / ``any`` 的组合永远是树说的。
让模型顺手合结论，就会出现「三条判据都不成立但整体命中」——那种结果没人能核对。

**为什么语义兜底失败不算这一步失败**
没配 key、超时、回来的不是 JSON —— 这些都让这一步照样「成功」，回一份空答案加一句
原因。因为这条流程的下游本来就有正确的退化路径：判不了的叶子留在判不了 → 置信度落到
「低」→ 建议转人工。要是这里把任务判失败，OA 那边拿到的是一个报错单，反而看不到
「这一单需要人看」这个结论 —— 而那才是它想知道的事。

**输入的两条来路**
``form`` 传整个表单实例（对象或 JSON 字符串都收），或者把 ``form_id`` / ``scenario`` /
``activity_type`` / ``answers`` / ``elements`` / ``attachments`` 直接平铺在提交体里。
后者是给「OA 还没接上、先用 curl 验一条」这种场合留的，两种形状在
``common.pia.pipeline.fact_card`` 里汇成同一份事实卡片。
"""
import json

from flows.engine import Flow, StepResult, step
from common.pia import knowledge as pk
from common.pia import pii as pii
from common.pia import pipeline as pipe
from common.llm_client import model_json
from flows.pia_necessity import prompt_parts as pp

#: 平铺写法认的六个顶层键（与 ``fact_card`` 的 inline 参数同一份，两处必须一致）。
INLINE_KEYS = ("form_id", "scenario", "activity_type",
               "answers", "elements", "attachments")

#: 「要不要走 PIA」这一格的说法。不复用 ``pia_pipeline.HIT_LABEL``（命中/不命中）：
#: 那套词说的是**一条判据或一个场景**成不成立，而这一格问的是一件要不要做，
#: 客户读的是「是 / 否 / 判不了」，不是「命中」。
NEED_YES, NEED_NO, NEED_UNKNOWN = "是", "否", pipe.HIT_UNKNOWN

JUDGE_SYSTEM = (
    "你是个人信息保护影响评估（PIA）的判据助手。下面给你一份去标识后的事实卡片，"
    "以及若干条程序无法自动判定的判据。逐条回答该判据是否成立，只回答编号、成立与否、"
    "一句话理由。\n"
    "要求：\n"
    "1) 只判列出的每一条。不要合并、不要推断「本次活动是否需要做评估」——合结论由程序"
    "按决策树结构完成，你只交出每条判据的是非。\n"
    "2) hit 只能是 true（成立）、false（不成立）、null（卡片里的信息不足以判断）。"
    "拿不准就给 null，不要靠猜测补一个 true 或 false。\n"
    "3) why 用一句中文说明卡片里哪一处支撑了这个判断；卡片里没有支撑就写「材料不足」。\n"
    "4) 卡片里形如 [[姓名#1]]、[[证件号#2]] 的是去标识占位符，原样引用，不要还原或猜测"
    "真实身份。\n"
    "严格只输出一个 JSON 对象，不要任何解释文字、不要 Markdown 代码块：\n"
    "{\"answers\": [{\"key\": \"编号\", \"hit\": true|false|null, \"why\": \"一句话理由\"}]}"
)


def _judge_user(facts: dict, pend: list[dict]) -> str:
    """送模型那一段正文：卡片 + 待判据清单。

    编号原样带过去 —— 回填就靠它对齐。少了这一步，模型回「第 1 条成立」就得靠顺序猜，
    而模型漏答、合并、改序都是常事，一猜就张冠李戴。
    """
    lines = [f"事实卡片：\n{json.dumps(facts, ensure_ascii=False, indent=None)}",
             "", "待判定的判据（逐条回答，key 原样带回）："]
    for p in pend:
        line = f"- key={p['key']}｜{p['q']}"
        if p.get("got"):
            line += f"｜相关字段实际值：{p['got']}"
        lines.append(line)
    return "\n".join(lines)


def _coerce_hit(raw) -> bool | None:
    """模型给的 hit 归一成 True/False/None。

    认不出的写法一律按 None（判不了），不按 False：把「不确定」当成「不成立」会让
    一条本该转人工的判据悄悄变成「不命中」，而报告上看不出来。
    """
    if raw is None or isinstance(raw, bool):
        return raw
    text = str(raw).strip().lower()
    if text in ("true", "yes", "y", "是", "成立", "命中"):
        return True
    if text in ("false", "no", "n", "否", "不成立", "不命中"):
        return False
    return None


@step(desc="收单：OA 表单整成事实卡片（缺字段不报错，只留痕）")
async def build_fact_card(ctx: dict) -> StepResult:
    """两种来路汇成一份卡片。

    卡片形状对不对在这里就报一次（``undeclared``）：条件式引用了一个卡片里没有的路径，
    表现是「这条判不了」而不是「这里少一个字段」，等业务反馈「材料明明交了」再回头查
    就晚了。这一句是给开发看的，不进对外结论。
    """
    form = ctx.get("form")
    inline = {k: ctx[k] for k in INLINE_KEYS if ctx.get(k) not in (None, "")}
    facts, notes = pipe.fact_card(form, **inline)
    if not (facts["meta"] or facts["q"] or facts["doc"]):
        # 「少一个字段」是常态（收上来继续判），「一份都收不上来」才是事故：
        # 这时候继续往下跑只会得到「全部判不了」，读起来像材料不足，实际是没人传表单。
        return StepResult.fail(
            "没收到可用表单字段：form 传表单实例（对象或 JSON 字符串），"
            "或把 form_id / scenario / activity_type / answers 平铺在提交体里"
            + ("；".join(f"（{n}）" for n in notes)),
            valuetype="json")
    return StepResult.success({
        "facts": facts,
        "notes": notes,
        "undeclared": pipe.check_facts_declared(facts),
    }, valuetype="json")


def _eval(row: dict, facts: dict, answers: dict | None = None) -> dict:
    """跑一条场景的树。

    ``tree`` 为空单独兜：那是「这条场景还没写判据」（冻结会前 6/8/15 就是这个状态），
    不是条件式写歪。让 ``evaluate_tree`` 去比 ``None`` 会回一句 ``TypeError``，
    读的人以为是数据坏了。
    """
    if not row.get("tree"):
        return {"ok": None, "why": [], "pending": [], "judged": 0}
    return pk.evaluate_tree(row["tree"], facts, answers=answers,
                            key_prefix=f"sc{row.get('code') or ''}")


@step(desc="决策树规则判定：逐场景比条件，一次模型都不打", requires=["build_fact_card"])
async def match_scenarios(ctx: dict) -> StepResult:
    """纯规则那一趟。

    这里刻意不打模型：方案里「硬冲突零漏报」「结论可核对」靠的就是「规则能给的那部分
    必须由规则给」。判完先攒两样东西 —— 每个场景的三值结论 + 全部 ``op=llm`` 的待判据，
    后者才是下一步该问的内容。

    ``trees`` 是把判定用的树连同版本一起交给末步：知识底座缓存 5 秒过期，两步各查一次
    有可能吃到不同版本，那样报告里的版本号就不是真正判过的那一版。逐条依据留给末步现算
    （那趟才带模型答案），这里只留「纯规则能判到哪」。
    """
    await pk.load()
    ready = await pk.readiness()
    rows = await pk.scenarios_for_first_phase()
    facts = ctx["build_fact_card"]["facts"]

    scenarios: list[dict] = []
    pending: list[dict] = []
    trees: list[dict] = []
    for row in rows:
        code = str(row.get("code") or "")
        slim = {"code": code, "label": row.get("label") or "",
                "kind": row.get("kind") or "", "version": row.get("version"),
                "summary": row.get("summary") or "", "tree": row.get("tree")}
        res = _eval(slim, facts)
        for leaf in res["why"]:
            if leaf.get("mode") == "llm" and leaf.get("ok") is None:
                pending.append({"key": leaf["key"], "scenario": code,
                                "q": leaf.get("q") or "", "got": leaf.get("got") or ""})
        trees.append(slim)
        scenarios.append({
            "code": code, "label": slim["label"],
            "kind": pk.SCENARIO_KIND_LABEL.get(slim["kind"], slim["kind"]),
            "conclusion": pipe.HIT_LABEL.get(res["ok"], pipe.HIT_UNKNOWN),
            "llm_keys": [p["key"] for p in pending if p["scenario"] == code],
        })
    return StepResult.success({
        "scenarios": scenarios, "pending": pending, "trees": trees,
        "ready": ready,
        "counts": {"scenarios": len(rows), "llm_pending": len(pending),
                   "first_phase": [t["code"] for t in trees]},
    }, valuetype="json")


@step(desc="语义兜底：只把程序读不懂的那几条判据交给大模型",
      requires=["match_scenarios"])
async def judge_semantics(ctx: dict) -> StepResult:
    """一次调用批量判完；一条都没问成就零成本跳过。

    **遮罩发生在这一刻**：``match_scenarios`` 看的是明文（否则 ``meta.activity_type``
    变成 ``[[姓名#1]]`` 之后 ``op=contains`` 永远比不中），送模型的是 ``masked`` 那份。
    模型答完里的 ``why`` 再回填明文（``pii.unmask_answer``）—— 明文只活在本任务对象里，
    ``pii`` 那一格只报类型和条数。

    这一格只说「遮到了什么」，不说「还有什么没遮」：本机没装中文人名标注器，裸出现的
    ``员工张三`` 遮不住，而 ``pii.scan`` 用的正是遮罩那套识别器 —— 拿它扫遮完的正文永远
    扫出零条。自扫自的计数器会把已知漏遮面报成 0，读的人会以为全遮住了；补那一面的正确
    办法是把确定已知的取值传进 ``extras``（见 ``common/pia/pii`` 模块文档）。
    """
    matched = ctx["match_scenarios"]
    pend = matched["pending"]
    if not pend:
        return StepResult.success({
            "answers": {}, "asked": 0, "judged": 0,
            "skipped": "这一单没有需要语义判定的判据（全是规则比出来的）",
        }, valuetype="json")

    vault = pii.Vault()
    masked_facts = pii.mask_any(ctx["build_fact_card"]["facts"], vault)
    masked_pending = [{"key": p["key"], "q": pii.mask_text(p["q"], vault),
                       "got": pii.mask_text(p["got"], vault)} for p in pend]
    key_of = {p["key"]: p for p in masked_pending}
    sent = _judge_user(masked_facts, masked_pending)

    out = await model_json(JUDGE_SYSTEM, sent,
                           runtime=pp.llm_args("judge_semantics"), temperature=0.0,
                           require=("answers",))
    if not out["ok"]:
        # 判不了 ≠ 这一步失败：让空答案流下去，末步会把置信度压到「低」并建议转人工。
        return StepResult.success({
            "answers": {}, "asked": len(pend), "judged": 0,
            "error": out["error"], "pii": vault.report(),
            "unanswered": [p["key"] for p in pend],
            "usage": out.get("usage") or {},
        }, valuetype="json")

    answers: dict[str, dict] = {}
    dropped: list[str] = []
    for item in pipe.as_list(out["data"].get("answers")):
        if not isinstance(item, dict):
            dropped.append(f"一条回答不是对象（{str(item)[:40]}）")
            continue
        key = str(item.get("key") or "").strip()
        if key not in key_of:
            dropped.append(f"编号 {key or '（空）'} 不在待判清单里，这条没收")
            continue
        hit = _coerce_hit(item.get("hit"))
        why = str(item.get("why") or "").strip()
        answers[key] = {"hit": hit, "why": why}
    answers = pii.unmask_answer(answers, vault)          # 模型的理由换回明文
    judged = len([v for v in answers.values() if v["hit"] is not None])
    return StepResult.success({
        "answers": answers, "asked": len(pend), "judged": judged,
        "unanswered": [p["key"] for p in pend if p["key"] not in answers],
        "uncertain": [k for k, v in answers.items() if v["hit"] is None],
        "dropped": dropped, "pii": vault.report(),
        "usage": out.get("usage") or {},
    }, valuetype="json")


@step(desc="合结论：三值判定 + 置信度阶梯 + 逐条依据 + 知识留痕",
      requires=["build_fact_card", "match_scenarios", "judge_semantics"])
async def assemble_verdict(ctx: dict) -> StepResult:
    """第二趟：带模型答案重跑树，把结论、置信度、依据、留痕合成对外那一份。

    置信度由程序按固定阶梯算（``pia_pipeline.confidence_of``），不让模型自评；
    「要不要转人工」也不由置信度自己说，而是把该拦的几件事分开列（``escalate_reason``）：
    示例口径、知识底座没就绪、语义兜底没跑成、判不了的判据 —— 这四件是四种不同的处理，
    揉成一句「置信度低」就没人知道该去推哪一件。
    """
    card = ctx["build_fact_card"]
    matched = ctx["match_scenarios"]
    judged = ctx["judge_semantics"]
    facts, answers = card["facts"], judged["answers"]
    ready = matched["ready"]

    scenarios: list[dict] = []
    basis: list[str] = []
    hit_codes: list[str] = []
    unknown_codes: list[str] = []
    llm_total = llm_ok = 0
    for row in matched["trees"]:
        code = row["code"]
        res = _eval(row, facts, answers)
        leaves = [d for d in res["why"] if d.get("mode") == "llm"]
        llm_total += len(leaves)
        llm_ok += res["judged"]
        level = pipe.confidence_of(res["ok"], pending=len(leaves), judged=res["judged"])
        if res["ok"] is True:
            hit_codes.append(code)
        elif res["ok"] is None:
            unknown_codes.append(code)
        scenarios.append({"code": code, "label": row["label"],
                          "kind": pk.SCENARIO_KIND_LABEL.get(row["kind"], row["kind"]),
                          "conclusion": pipe.HIT_LABEL.get(res["ok"], pipe.HIT_UNKNOWN),
                          "confidence": level, "version": row["version"]})
        for line in pipe.render_basis(res["why"]):
            basis.append(f"场景 {code}｜{line}")
        if not res["why"]:
            basis.append(f"场景 {code}｜这条场景没写判据（决策树是空的），程序无从判起")

    if not matched["trees"]:
        need = NEED_UNKNOWN
    elif hit_codes:
        need = NEED_YES
    elif unknown_codes:
        need = NEED_UNKNOWN
    else:
        need = NEED_NO
    levels = [s["confidence"] for s in scenarios] or ["低"]
    confidence = ("低" if "低" in levels else "中" if "中" in levels else "高")

    reasons: list[str] = []
    if judged.get("error"):
        reasons.append(f"语义兜底没跑成（{judged['error']}），"
                       f"问出去的 {judged['asked']} 条判据全部按「判不了」处理")
    elif llm_total - llm_ok:
        # 只在兜底真跑过的时候报这一句：没跑成时上一句已经说了同样的几条，两处并列
        # 会把人引向「是不是有两批判据丢了」。
        reasons.append(f"{llm_total - llm_ok} 条判据程序判不了、大模型也没给出明确答案，"
                       "逐条列在依据里")
    if unknown_codes:
        reasons.append(f"这些场景程序判不了：{'、'.join(unknown_codes)}")
    if not ready.get("ready"):
        reasons.append("知识底座还没就绪：" +
                       "；".join(p["msg"] for p in ready["problems"] if p["level"] == "block"))
    if ready.get("demo_only"):
        reasons.append("现在生效的问题项全是结构示例，业务口径还没进来："
                       "这一份结论只能当链路验证看，不能拿去给客户")
    if not matched["trees"]:
        reasons.append("没有纳入首期的生效场景，决策树一条都没跑")

    # fingerprint 自己走 SELECT，不经缓存：冷启动也要拿到真值（见 pia_knowledge.fingerprint）
    fingerprint = await pk.fingerprint()
    stamp = pipe.knowledge_stamp(matched["trees"], readiness=ready,
                                 fingerprint=fingerprint)
    return StepResult.success({
        "form_id": (facts.get("meta") or {}).get("form_id", ""),
        "need_pia": need,
        "confidence": confidence,
        "confidence_note": pipe.CONFIDENCE_NOTE[confidence],
        "escalate": pipe.should_escalate(confidence, extra=reasons),
        "escalate_reason": "；".join(reasons),
        "hit_scenarios": hit_codes,
        "scenarios": scenarios,
        "basis": basis,
        "knowledge": stamp,
        "notice": [p["msg"] for p in ready.get("problems") or []],
        # —— 以下三格不进回调（见 ``__init__.py`` 的 output.fields），编排台「步骤全文」看得到
        "facts_notes": card["notes"],
        "undeclared_paths": card["undeclared"],
        "llm": {"asked": judged["asked"], "judged": judged["judged"],
                "unanswered": judged.get("unanswered") or [],
                "uncertain": judged.get("uncertain") or [],
                "dropped": judged.get("dropped") or [],
                "usage": judged.get("usage") or {},
                "pii": judged.get("pii") or {}},
    }, valuetype="json")


def build_flow() -> Flow:
    return (
        Flow("PIA 审批必要性判断")
        .add(build_fact_card)
        .add(match_scenarios)
        # 语义兜底问的是几条判据、不是几条材料，一次批量问完；模型档位可在编排台配
        .add(judge_semantics)
        .add(assemble_verdict)
    )
