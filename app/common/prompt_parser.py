# -*- coding: utf-8 -*-
"""这条流程「可配格子」这一层的规矩：清单投影、三道闸、生效与退回。

分工是三步，中间那一步不花钱也不改库：**解析**只产出一份草稿（回 diff），**生效**
才是人点过之后把改动落进 ``flow_prompt_overrides`` / ``flow_params``，**退回**按草稿
里记的旧值还原。运行时读的东西一直是覆盖表，所以「运行时用解析后的」不需要新代码。
「拆」本身（打模型那一步）在 ``prompt_agent``，这里只留它必须过的闸。

为什么要大模型来拆而不是给业务一张 221 行的表：一条流程真正可写的格子有 251 个
（221 个正文 + 30 个档位），业务说的是「预算那块判严一点、别再提车型」这种整句话，
把它对应到 ``dim:1672::values`` 这种名字是开发才做得的事。做这句翻译的活在
``prompt_agent``：按需用工具查清单、逐格提交、被拦下就当场改对。这一层留的是那份
翻译必须过的三道闸，加上生效与退回两步 —— 三道闸是硬的，谁提交的都一样过：

1. **出处**：每条改动必须逐字引用这份原文里出现过的一句话。引不出来的进 ``unsourced``，
   界面上单列一堆，默认不生效 —— 「模型觉得顺手」不等于「业务要求」。
2. **白名单**：只认 ``parts_of()`` 投影出来的 ref；档位类（模型、思考开关）一律拒，
   换档是人点的，不该藏在一次文本解析里顺带发生。落不进清单的要求写进 ``notes``，
   那些要动流程代码，本层不碰 ``.py``。
3. **同一套校验**：每条正文在解析时和生效时各过一次流程自己的 ``validate()``，和人在
   段清单里手打保存走的是同一个函数。模板丢了占位符、值域漏了「未提及」，解析出来的
   文字同样存不进去；需要「字面化」的那种行不会被自动勾上，必须人再明确一次。人在生效
   前把解本改写过（``overrides``）也只是换掉喂给校验的那段文字，不因为「这句是人打的」放水。
"""
from __future__ import annotations

import re
from typing import Any

SEP = "::"
MAX_EDITS = 60           # 一次改 60 个格子已经是整条流程的口径了，再多只可能是模型跑飞
MAX_RAW_CHARS = 20000
MAX_QUOTE_CHARS = 400

_WS_RE = re.compile(r"\s+")


class PromptParseError(ValueError):
    """草稿状态不对（生效过两次、退回没凭据）这类不可能发生却发生了的事。"""


# ---------------------------------------------------------------------------
# 目标清单：从流程自己的段落声明投影，绝不另写一份「有哪些格子」
# ---------------------------------------------------------------------------
def targets(mod) -> dict[str, dict[str, Any]]:
    """``ref -> 这一格的全部约束``，正文、上限、hint、现值、来源都在里面。

    这份投影同时是三样东西：喂给模型的清单、界面回 diff 的对照底、生效时取现值做
    旧值账的依据。写成一份是因为分开抄就会有「模型看到的清单和校验用的上限不一样」。
    """
    out: dict[str, dict[str, Any]] = {}
    for n in mod.nodes():
        node = n["node"]
        try:
            parts = mod.parts_of(node)
        except Exception:
            continue
        for p in parts:
            out[f"{node}{SEP}{p['key']}"] = {
                "ref": f"{node}{SEP}{p['key']}",
                "node": node, "part": p["key"],
                "node_label": n.get("label", node), "part_label": p.get("label", p["key"]),
                "kind": p.get("kind", "text"), "scope": p.get("scope", ""),
                "runtime": bool(p.get("runtime")), "whole": bool(p.get("whole")),
                "max_chars": p.get("max_chars", 4000), "hint": p.get("hint", ""),
                "must_keep": list(p.get("placeholders") or []),
                "optional": list(p.get("optional") or []),
                "current": p.get("effective") or "",
                "source": p.get("source", "default"),
                "applies_label": n.get("applies_label", ""),
            }
    return out


def parts_module(flow_type: str) -> tuple[Any | None, str]:
    """流程的段落清单模块，回 ``(模块或 None, 错误说明)``。

    接口层和拆解层都要拿它，所以「哪条流程算开了提示词配置」只留这一处说法：目录里
    有 ``prompt_parts``、并且它提供 ``nodes()``。写两份的话，将来加一条新流程，接口
    能配而拆解说不能配，这种分叉比报错更难查。
    """
    import importlib

    from flows import FLOW_REGISTRY, discover_flows

    discover_flows()
    if flow_type not in FLOW_REGISTRY:
        return None, f"找不到流程: {flow_type}"
    try:
        mod = importlib.import_module(f"flows.{flow_type}.prompt_parts")
    except ModuleNotFoundError:
        return None, f"流程 {flow_type} 未开放提示词配置（没有 prompt_parts 段落清单）"
    if not hasattr(mod, "nodes"):
        return None, f"流程 {flow_type} 的 prompt_parts 没有 nodes()，接口对不上"
    return mod, ""


def precheck(raw: str, mod) -> str:
    """打模型之前的三条硬检查，回错误说明；空串就是「可以花钱」。

    单独一函数是因为提交前也要判：解析已经搬进长任务运行时（HTTP 请求只登记任务），
    这些情况再交给 worker 就是「白占一个 worker 坑、跑几十秒、回一句本来三毫秒就能
    说出的话」。接口层和拆解层各调一次同一个函数，说法不会分叉。
    """
    raw = (raw or "").strip()
    if not raw:
        return "没有收到提示词正文"
    if len(raw) > MAX_RAW_CHARS:
        return (f"这份提示词 {len(raw)} 字，超过 {MAX_RAW_CHARS} 字；"
                "先把它拆成两次贴")
    if not [v for v in targets(mod).values() if not v["runtime"]]:
        return ("这条流程没有可写的正文格子（只有模型档位），解析没有落点")
    return ""


def _norm(text: str) -> str:
    """出处比对用的归一化：只抹空白，不碰文字本身。"""
    return _WS_RE.sub("", text or "")


# ---------------------------------------------------------------------------
# 逐条判定
# ---------------------------------------------------------------------------
def _check_row(mod, t: dict[str, dict[str, Any]], row: Any, raw_norm: str) -> dict[str, Any]:
    """一行改动 → 要么是能生效的 edit，要么是被拦下的 blocked。不抛异常。"""
    if not isinstance(row, dict):
        return {"_blocked": True, "ref": str(row)[:120], "error": "这一条不是 JSON 对象"}
    ref = str(row.get("ref") or "")
    base = {"ref": ref, "node": ref.split(SEP, 1)[0], "part": ref.split(SEP, 1)[-1],
            "content": row.get("content"),
            "quote": str(row.get("quote") or "")[:MAX_QUOTE_CHARS],
            "why": str(row.get("why") or "")[:200]}
    hit = t.get(ref)
    if hit is None:
        base["_blocked"] = True
        base["error"] = "清单里没有这个格子（名字得从清单里抄，不能自己拼）"
        return base
    base.update(label=f"{hit['node_label']} · {hit['part_label']}", scope=hit["scope"],
                part_label=hit["part_label"], node_label=hit["node_label"],
                whole=hit["whole"], max_chars=hit["max_chars"],
                before=hit["current"], before_sha1=_sha(hit["current"]),
                source_before=hit["source"])
    if hit["runtime"]:
        base["_blocked"] = True
        base["error"] = "模型档位不由解析改：换档要在总览层那一行由人点，不该藏进文本解析"
        return base
    if not isinstance(base["content"], str):
        base["_blocked"] = True
        base["error"] = "content 得是字符串"
        return base
    qn = _norm(base["quote"])
    base["unsourced"] = bool(not qn or qn not in raw_norm)
    try:
        base["content"] = clean = mod.validate(hit["node"], hit["part"], base["content"])
    except Exception as exc:
        msg = str(exc)
        # 模板少了槽位这一类，走 materialize 再验一次：过了就说明「只是要人勾一下」，
        # 不是这条改动本身不合法。认错误文本太脆（那句话会被改写），所以按能不能过
        # 第二次判，而不是去 match 「materialize」这个关键词。
        try:
            clean = mod.validate(hit["node"], hit["part"], base["content"],
                                 materialize=True)
        except Exception as exc2:
            base["_blocked"] = True
            base["error"] = msg if str(exc2) != msg else f"{msg}（勾字面化也过不去）"
            return base
        base["content"] = clean
        base["needs_materialize"] = True
        base["error"] = msg
    base["after_sha1"] = _sha(clean)
    base["chars"] = len(clean)
    base["changed"] = _sha(clean) != base["before_sha1"]
    if not base["changed"]:
        base["_blocked"] = True
        base["error"] = "这一格现在已经是这个内容，写它是空改动"
    return base


def _check_param(flow_type: str, row: Any, raw_norm: str,
                 reserved: tuple[str, ...]) -> dict[str, Any]:
    from common import flow_params as fpr

    if not isinstance(row, dict):
        return {"_blocked": True, "name": str(row)[:80], "error": "这一条不是 JSON 对象"}
    name = str(row.get("name") or "").strip()
    value = "" if row.get("value") is None else str(row.get("value"))
    base = {"kind": "param", "name": name, "value": value,
            "label": str(row.get("label") or "")[:64],
            "note": str(row.get("note") or "")[:255],
            "quote": str(row.get("quote") or "")[:MAX_QUOTE_CHARS]}
    base["unsourced"] = bool(not _norm(base["quote"]) or _norm(base["quote"]) not in raw_norm)
    err = fpr.name_error(name, reserved) or fpr.value_error("prompt", value, reserved=reserved)
    if err:
        base["_blocked"] = True
        base["error"] = err
        return base
    cur = fpr.get(flow_type, name)
    base["creates"] = cur is None
    base["before"] = "" if cur is None else (cur.get("value") or "")
    base["changed"] = base["before"] != value
    if not base["changed"]:
        base["_blocked"] = True
        base["error"] = f"变量「{name}」已经就是这个值"
    return base


# ---------------------------------------------------------------------------
# 拆解那一层（prompt_agent）要从这里读的东西
# ---------------------------------------------------------------------------
def _reserved(mod) -> tuple[str, ...]:
    fn = getattr(mod, "reserved_placeholder_names", None)
    try:
        return tuple(fn()) if callable(fn) else ()
    except Exception:
        return ()


async def _parse_model() -> str:
    """解析这一步吃哪一档：设置中心的 PROMPT_PARSE_MODEL，留空 = 默认大模型。

    不跟流程自己的档位混：换「标签提取模型」是为了省钱，换解析用的模型是为了拆得准，
    两件事凑在一档上，业务动一个设置项会同时改两处行为。
    """
    from common import llm_client, settings

    await settings.load()
    return settings.get_str("PROMPT_PARSE_MODEL") or llm_client.default_model()


async def _parse_timeout() -> float:
    """解析这一笔等多久：设置中心的 PROMPT_PARSE_TIMEOUT_SECS，读不到兜 300 秒。

    不复用「模型调用超时」（默认 120 秒）：那一档要兜住流程里成百上千次调用，调大它
    等于把所有流程的失败判定一起放宽。解析一笔是 3.8 万输入 token + 三千多思考 token，
    实测 186 秒才答完 —— 是这一层自己的量级，就该有自己的这一档。
    """
    from common import settings

    await settings.load()
    try:
        return float(settings.get_int("PROMPT_PARSE_TIMEOUT_SECS"))
    except Exception:
        return 300.0


# ---------------------------------------------------------------------------
# 给人看的那一份：把改动机械回填成整份文档
# ---------------------------------------------------------------------------
def render_doc(doc: dict[str, Any], flow_name: str = "") -> str:
    """不是让模型再写一篇，是把已确认的那些行按格子标题排成一份文档。

    「给人看的是最后一次输出给你的模板」——这一份和运行时生效的正文同出一源（都是
    ``flow_prompt_overrides`` 里那些行），所以它不会和真正喂给模型的东西分叉。
    """
    head = f"# {flow_name} · 最后一次解析出来的这一版\n"
    rows = [e for e in doc.get("edits") or [] if e.get("include", True)]
    body = []
    grouped: dict[str, list[dict[str, Any]]] = {}
    for e in rows:
        grouped.setdefault(e.get("node_label") or e.get("node") or "", []).append(e)
    for label, items in grouped.items():
        body.append(f"\n## {label}")
        for e in items:
            mark = "（模型自己加的，原文里没有出处）" if e.get("unsourced") else ""
            # 生效前人改过解本的，这一栏要跟着说清楚：这一份是「最后输出给你的那一版」，
            # 它写的必须就是库里现在的那段文字，出处是模型还是人都得对得上。
            if e.get("human_edited"):
                mark += "（这条的正文是生效前人改过的）"
            if e.get("materialized") and not e.get("human_edited"):
                mark += "（这块已写成自己的文字，不再跟随公共段）"
            body.append(f"\n### {e.get('part_label')}"
                        f"｜进 {e.get('scope') or 'field'}｜{e.get('chars', 0)} 字{mark}")
            body.append((e.get("content") or "").strip())
    params = [p for p in doc.get("params") or [] if p.get("include", True)]
    if params:
        body.append("\n## 预设变量")
        for p in params:
            body.append(f"- {p['name']} = {p['value']}")
    notes = doc.get("notes") or []
    if notes:
        body.append("\n## 这些要求落不进可配格子（要改流程代码，本工具没动）")
        for n in notes:
            body.append(f"- {n.get('need') or ''}"
                        + (f"　（原文：{n['quote']}）" if n.get("quote") else ""))
    if not rows and not params:
        body.append("\n（这一版没有落到任何格子上）")
    return head + "\n".join(body)


# ---------------------------------------------------------------------------
# 生效 / 退回（改库）
# ---------------------------------------------------------------------------
async def apply(flow_type: str, doc: dict[str, Any], *, mod,
                include: list[str] | None = None,
                materialize: list[str] | None = None,
                overrides: dict[str, str] | None = None,
                updated_by: str = "编排台") -> dict[str, Any]:
    """把人勾中的那些行落进覆盖表/参数表，并记下旧值供退回。

    每一行**再验一次**：解析到点生效之间，业务可能已经在段清单里手改过同一格、或者
    加了一个新变量。用草稿里那份校验结果直接写，等于拿两分钟前的判断给现在的库做主。

    ``overrides`` 是「人要改解本」那一件事：键是 ref（``dim:1672::values``）或参数
    （``param:品牌名``），值是人重打的那版文字。它只是把喂给校验的正文换掉，**不放水**
    —— 同一个 ``validate()``、同一套字面化二次确认；改出来的文字不合法照样进 ``failed``。
    """
    from common import flow_params as fpr
    from common import prompt_overrides as po

    include_set = set(include) if include is not None else None
    mat_set = set(materialize or [])
    ov = overrides or {}
    known = {e.get("ref") for e in doc.get("edits") or []} | {
        f"param:{p.get('name')}" for p in doc.get("params") or []}
    failed = [{"ref": k, "label": "界面上改过的那一条",
               "error": "这一版草稿里没有这一条，你改的文字没地方落"}
              for k in ov if k not in known]
    raw_norm = _norm(doc.get("raw") or "")
    t = targets(mod)
    planned, skipped = [], []
    for e in doc.get("edits") or []:
        if include_set is not None and e["ref"] not in include_set:
            skipped.append({"ref": e["ref"], "why": "没勾中"})
            continue
        handed = ov.get(e["ref"])
        r = _check_row(mod, t, {"ref": e["ref"],
                                "content": e["content"] if handed is None else handed,
                                "quote": e.get("quote") or " "}, raw_norm)
        if r.get("_blocked"):
            failed.append({**{k: e.get(k) for k in ("ref", "label", "quote")},
                           "error": r["error"]})
            continue
        # 字面化那道二次确认按「现在这一版文字少了哪个槽位」当场判，不吃草稿里那个标记：
        # 人要是把丢掉的占位符补回来了，就不该再逼他勾一次「不再跟随公共段」。
        if r.get("needs_materialize") and e["ref"] not in mat_set:
            failed.append({**{k: e.get(k) for k in ("ref", "label", "quote")},
                           "error": "这一条要把公共块写成自己的文字，得单独确认字面化"})
            continue
        r["materialized"] = e["ref"] in mat_set
        if isinstance(handed, str) and handed != (e.get("content") or ""):
            r["human_edited"] = True
        planned.append(r)
    planned_params = []
    for p in doc.get("params") or []:
        key = f"param:{p['name']}"
        if include_set is not None and key not in include_set:
            skipped.append({"ref": key, "why": "没勾中"})
            continue
        handed = ov.get(key)
        r = _check_param(flow_type, {**p, "value": p["value"] if handed is None else handed},
                         raw_norm, _reserved(mod))
        if r.get("_blocked"):
            failed.append({"ref": key, "label": f"变量 {p['name']}", "error": r["error"]})
            continue
        if isinstance(handed, str) and handed != (p.get("value") or ""):
            r["human_edited"] = True
        planned_params.append(r)

    rollback = _rollback_payload(flow_type, planned, planned_params)
    before = _fingerprints(mod, {r["node"] for r in planned})
    for r in planned:
        await po.set_one(flow_type, r["node"], r["part"], r["content"],
                         updated_by=updated_by)
    for p in planned_params:
        await fpr.set_one(flow_type, p["name"], kind="prompt", value=p["value"],
                          label=p.get("label") or "", note=p.get("note") or "",
                          updated_by=updated_by)
    await po.load(force=True)
    await fpr.load(force=True)
    after = _fingerprints(mod, {r["node"] for r in planned})
    return {"applied": planned, "applied_params": planned_params,
            "failed": failed, "skipped": skipped, "rollback": rollback,
            "fingerprints": _fp_diff(before, after)}


def _rollback_payload(flow_type: str, planned: list[dict[str, Any]],
                      params: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """落库前抄一份旧值。没写过覆盖 = None，退回时是「删掉这一行」而不是「写成空串」。"""
    from common import flow_params as fpr
    from common import prompt_overrides as po

    out: list[dict[str, Any]] = []
    for r in planned:
        out.append({"what": "row", "node": r["node"], "part": r["part"],
                    "new": r["content"], "prev": po.get(flow_type, r["node"], r["part"])})
    for p in params:
        cur = fpr.get(flow_type, p["name"])
        out.append({"what": "param", "name": p["name"], "new": p["value"],
                    "prev": None if cur is None else {
                        "kind": cur.get("kind"), "value": cur.get("value") or "",
                        "label": cur.get("label") or "", "note": cur.get("note") or "",
                        "binds_to": cur.get("binds_to") or ""}})
    return out


def _fingerprints(mod, nodes: set[str]) -> dict[str, str]:
    """动了哪几个节点、它们拼出来的 prompt 指纹怎么变 —— 本地拼装，不打模型。"""
    out: dict[str, str] = {}
    fn = getattr(mod, "preview", None)
    if not callable(fn):
        return out
    for node in sorted(nodes):
        try:
            pv = fn(node)
        except Exception:
            continue
        if isinstance(pv, dict) and pv.get("sha1"):
            out[node] = str(pv["sha1"])
    return out


def _fp_diff(before: dict[str, str], after: dict[str, str]) -> list[dict[str, Any]]:
    return [{"node": n, "before": before.get(n, ""), "after": after.get(n, ""),
             "changed": before.get(n) != after.get(n)}
            for n in sorted(set(before) | set(after))]


async def revert(flow_type: str, doc: dict[str, Any], *, mod,
                 updated_by: str = "编排台") -> dict[str, Any]:
    """按生效时记的旧值还原；顺手报出「这一格在生效后被人工改过」。"""
    from common import flow_params as fpr
    from common import prompt_overrides as po

    rb = doc.get("rollback") or []
    if not rb:
        raise PromptParseError("这一版没有旧值账，退不回生效前的状态")
    restored, overwritten = [], []
    for item in rb:
        if item.get("what") == "param":
            cur = fpr.get(flow_type, item["name"])
            now = "" if cur is None else (cur.get("value") or "")
            if now != (item.get("new") or ""):
                overwritten.append({"ref": f"param:{item['name']}",
                                    "note": f"生效时写的是「{item.get('new')}」，现在是「{now}」"})
            if item.get("prev") is None:
                await fpr.delete(flow_type, item["name"])
            else:
                pv = item["prev"]
                await fpr.set_one(flow_type, item["name"], kind=pv.get("kind") or "prompt",
                                  value=pv.get("value") or "", label=pv.get("label") or "",
                                  note=pv.get("note") or "", binds_to=pv.get("binds_to") or "",
                                  updated_by=updated_by)
            restored.append({"ref": f"param:{item['name']}"})
            continue
        now = po.get(flow_type, item["node"], item["part"])
        if now != (item.get("new") or ""):
            overwritten.append({"ref": f"{item['node']}{SEP}{item['part']}",
                                "note": "生效之后这一格又被人工改过，退回会覆盖那一次改动"})
        if item.get("prev") is None:
            await po.delete(flow_type, item["node"], item["part"])
        else:
            await po.set_one(flow_type, item["node"], item["part"], item["prev"],
                             updated_by=updated_by)
        restored.append({"ref": f"{item['node']}{SEP}{item['part']}"})
    await po.load(force=True)
    await fpr.load(force=True)
    return {"restored": restored, "overwritten": overwritten}


def _sha(text: str) -> str:
    import hashlib

    return hashlib.sha1((text or "").encode("utf-8")).hexdigest()[:12]
