# -*- coding: utf-8 -*-
"""提示词配置接口：按流程、按节点、按段读写 prompt 的可调部分。

为什么单独一套接口而不是塞进 ``/api/flow/*``：那套接口改的是**代码**（节点方法、
按符号保存 .py），改坏了靠语法校验和重载兜；这套接口改的是**数据**（落
``flow_prompt_overrides`` 表），不动任何源文件，回滚就是删一行。两条路的风险和
生效时机完全不同，混在一个 URL 下很容易让人以为「改了提示词等于改了代码」。

段是流程自己声明的：接口只认 ``prompt_parts`` 这个约定模块 —— 里面有 ``nodes()``
（哪些节点可配）、``parts_of()``（每个节点哪几段）、``validate()``（这段怎么写才算
合法）、``preview()``（当前配置拼出来的真实 prompt）。没这个模块的流程返回
「未开放提示词配置」，不会假装能改。

校验放在写入这一步是有账可算的：一次标签提取任务要 13 次模型调用、十几分钟、几毛钱，
而这里拦的三类错（模板少占位符、值域漏「未提及」、同义词归到值域外）用一次字符串
检查就能判出来。等业务在跑完的任务里发现「加了取值却全被判非法」，代价是这个数量级。
"""
from __future__ import annotations

import asyncio
import hashlib

from fastapi import APIRouter, Depends, Query, Request

from common import flow_params as fpr
from common import prompt_docs as pd
from common import prompt_overrides as po
from common import prompt_parser as pparse
from common import runtime, task_repo
from common.result import fail_envelope, ok_envelope
from flows import FLOW_REGISTRY

# 编排台整片是超管面：租户管理员只该看到「自己用过哪些流程」，
# 提示词正文、参数、步骤源码、热重载都是整台机器的东西。
from ._auth import reject_tenant_admin

router = APIRouter()

# 拆解用的工具流程（flows/prompt_parse）：接口只登记任务，执行交给 worker 池。
PARSE_FLOW = "prompt_parse"


def _parts_module(type_: str):
    """流程的段落清单模块；返回 ``(模块或 None, 错误说明)``。

    「哪条流程算开了提示词配置」只在 :func:`common.prompt_parser.parts_module` 写了一次，
    这里只是把它接过来 —— 拆解层（worker 里的那一步）也调它，两边判据必须一致。
    """
    return pparse.parts_module(type_)


@router.get("/api/flow/config/flows", dependencies=[Depends(reject_tenant_admin)])
async def config_flows() -> dict:
    """哪些流程能配提示词，各有多少个可配节点（前端下拉用）。

    ``editable_text`` 单独回一个布尔：判据是「有没有能改的正文」，不是「有没有开段落
    清单」。文本质检这类流程清单是有的，但每一格都是模型档位（``scope == "runtime"``），
    正文还在代码里 —— 只报 configurable 的话，入口就会写成「提示词」，点进去第一屏告诉
    人家改不到正文，这种落差比不入口更糟。
    """
    await po.load()
    counts = po.counts_by_flow()
    out = []
    for key, meta in FLOW_REGISTRY.items():
        if meta.get("internal"):
            continue  # 工具流程（提示词拆解）自己不配提示词，摆在候选里只会让人选错
        mod, _why = _parts_module(key)
        row = {"key": key, "name": meta.get("name", key),
               "configurable": mod is not None,
               "editable_text": False,
               # 已改过的段数：入口那句「已改 N 段」用它，比「N 项」说得清要操心的量
               "overridden": counts.get(key, 0)}
        if mod is not None:
            try:
                row["nodes"] = len(mod.nodes())
                row["editable_text"] = _has_editable_text(mod)
            except Exception as exc:            # 清单读不出来也比整页 500 好
                row["error"] = str(exc)
        out.append(row)
    return ok_envelope({"flows": out}, valuetype="json")


def _has_editable_text(mod) -> bool:
    """这条流程有没有「能改的正文」（整份模板或分段都算，模型档位不算）。"""
    for n in mod.nodes():
        if any(p.get("scope") != "runtime" for p in mod.parts_of(n["node"])):
            return True
    return False


@router.get("/api/flow/config/models", dependencies=[Depends(reject_tenant_admin)])
async def config_models() -> dict:
    """模型下拉的候选：编排台那 23 个框和设置中心那 5 个框都吃这一份。

    为什么由后端给而不是前端写死一份模型名：清单是随时加减的，写死就会出现「后台
    登记了新模型、下拉里选不到」。停用的行也回（带 status），因为某个档位正指着它时
    剔掉会让那个框显示成空 —— 看起来像没配，实际是配了一个已停用的名字。
    """
    from common import models

    return ok_envelope({
        "items": await models.choices(),
        "purposes": [{"key": k, "label": v} for k, v in models.PURPOSE_LABEL.items()],
        "thinking_choices": [{"key": k, "label": v} for k, v in models.THINKING_LABEL.items()],
    }, valuetype="json")


@router.get("/api/flow/config/nodes", dependencies=[Depends(reject_tenant_admin)])
async def config_nodes(type: str = Query("tag_extract")) -> dict:
    """一个流程的全部可配节点与段落，带上默认文本、当前生效值、来源。

    只列不改：页面拿这份清单渲染「哪一段被改过」，改之前先看清左边是代码默认值、
    右边是自己写的那一版。
    """
    mod, why = _parts_module(type)
    if mod is None:
        return fail_envelope(why)
    # 三份读取各打一次开发库：实测每次 200~950 ms 墙上时间，其中 SQL 只占 40~90 ms，
    # 剩下的都是连接往返。串行下来就是「参数读取中…」那一秒，所以一起发出去，
    # 墙上时间取最慢的那一个。
    _, _, last_run = await asyncio.gather(po.load(), fpr.load(), _last_run(type))
    try:
        nodes = mod.nodes()
    except Exception as exc:
        return fail_envelope(f"节点清单读取失败: {exc}")
    items = []
    for n in nodes:
        try:
            parts = mod.parts_of(n["node"])
        except Exception as exc:
            parts = []
            n = {**n, "error": f"段落读取失败: {exc}"}
        items.append({**n, "parts": [
            {k: v for k, v in p.items() if k != "default"} | {
                # 默认正文只在单独取一段时回传，清单里给字数就够（整份能省 40 万字）
                "default_chars": p.get("default_chars", len(p.get("default", ""))),
                # 整份模板这三个键由流程自己声明，正文还在代码里的那几条流程一个也没写。
                # 总览那一屏对每条流程用同一套渲染（靠 whole 分「有整份正文」和「只有档
                # 位」），所以回参形状在这儿补齐默认值，不然换一条流程就是两种键集。
                "whole": bool(p.get("whole")),
                "slots": list(p.get("slots") or []),
                "detached": list(p.get("detached") or [])}
            for p in parts]})
    return ok_envelope({
        "type": type,
        "flow_name": FLOW_REGISTRY.get(type, {}).get("name", type),
        "nodes": items,
        # 档位回落链：每条流程层数不一样（标签提取多一个专属设置项），
        # 让流程自己报，页面就不会换一条流程说错话。
        "runtime_chain": _runtime_text(mod, "runtime_chain", as_list=True),
        # 换档的实测代价：只有测过的流程有这一句，没测过就空着，页面不显示
        "runtime_note": _runtime_text(mod, "runtime_note"),
        # 数据清单的自检结果：标签提取的维度/分组/标签是「一份数据生出一条流程」，
        # 所以它也得能回答「这份数据现在自己讲不讲得圆」（errors/warnings）。
        # 没声明 self_check() 的流程回空字典，页面按「没有这一层」处理。
        "self_check": _self_check(mod),
        "overrides": po.overrides_of(type),
        # 每格「谁在什么时候改的」：覆盖表本来就有这两列，界面上那枚「已改过」以前只说
        # 得出改过、说不出谁改的，出事只能挨个问。按 (节点, 段) 归堆，前端自己 join。
        "stamps": po.stamps_of(type),
        # 这条流程最近一次运行：给「我改完到底跑过没有」一个对得上的时间点。
        # 只有「最后一次改动晚于它」这一种判断有用，所以只回一行，不列历史任务。
        "last_run": last_run,
        # 提示词变量清单：模板段那里要说「这段能用的是 ids / dim_defs / dialogue，
        # 另外这条流程还有 品牌名」，那句话的名字和值都从这儿现给。写死一份的话，
        # 换一条流程（或加一个变量）页面就开始说假话。
        "params": _params_block(type, mod),
    }, valuetype="json")


def _params_block(type_: str, mod) -> dict:
    """参数页与提示词页共用的那份变量清单（一次算好，两处别各写一套说法）。"""
    hooks = _param_hooks(type_)
    usage = hooks["usage"] or {}
    return {
        "vars": [{"name": n, "value": fpr.prompt_values(type_).get(n, ""),
                  "refs": int(usage.get(n, 0))}
                 for n in fpr.prompt_names(type_)],
        "dangling": hooks["dangling"],
        "reserved": list(hooks["reserved"]),
        "max_value_chars": fpr.MAX_VALUE_CHARS,
    }


def _self_check(mod) -> dict:
    """调流程可选的 ``self_check()``；读不出来的时候别把整个清单接口带崩。"""
    check = getattr(mod, "self_check", None)
    if not callable(check):
        return {}
    try:
        return check()
    except Exception as exc:
        return {"ok": False, "errors": [f"自检本身没跑成：{exc}"], "warnings": []}


def _runtime_text(mod, name: str, as_list: bool = False):
    """调流程自己声明的 ``runtime_chain()`` / ``runtime_note()``；没声明就给空值。"""
    try:
        v = getattr(mod, name, lambda: [])()
    except Exception:
        return [] if as_list else ""
    if as_list:
        return [str(x) for x in (v or [])]
    return str(v or "")


@router.get("/api/flow/config/prompt", dependencies=[Depends(reject_tenant_admin)])
async def config_prompt_get(type: str, node: str, part: str) -> dict:
    """取一段：默认文本（代码里的）+ 生效文本（配置之后的）+ 来源。"""
    await po.load()
    mod, why = _parts_module(type)
    if mod is None:
        return fail_envelope(why)
    try:
        default = mod.default_text(node, part)
        rows = {p["key"]: p for p in mod.parts_of(node)}
    except KeyError:
        return fail_envelope(f"没有这个节点或段落：{node} / {part}")
    except po.PromptConfigError as exc:
        return fail_envelope(str(exc))
    row = rows.get(part, {})
    return ok_envelope({
        "type": type, "node": node, "part": part,
        "label": row.get("label", part),
        "kind": row.get("kind", "text"),
        "scope": row.get("scope", ""),
        "runtime": bool(row.get("runtime")),
        # 整份模板那一大框：页面靠 whole 决定渲染成大框还是小框，靠 slots 说「这些
        # 花括号是程序填的」，靠 detached 把已字面化的槽位挂在框上。
        "whole": bool(row.get("whole")),
        "slots": row.get("slots", []),
        "detached": row.get("detached", []),
        "placeholders": row.get("placeholders", []),
        # 可选占位符：页面要标出「这个可以整段不写」（总结模板里的 {dialogue} 靠它）
        "optional": row.get("optional", []),
        "choices": row.get("choices", []),
        "max_chars": row.get("max_chars", 4000),
        "hint": row.get("hint", ""),
        "shared": row.get("shared", True),
        "default": default,
        "effective": row.get("effective", default),
        "override": row.get("override"),
        "source": row.get("source", "default"),
        "inherited_from": row.get("inherited_from", ""),
        "inherited_text": row.get("inherited_text", ""),
        "overridden": bool(row.get("overridden")),
        # 这一格被改过的话：谁改的、什么时候改的（没改过回空）
        "changed_by": po.stamp_of(type, node, part),
        # 「留空 = 跟随哪一层」这句话只有流程自己知道，不让页面写死 TAG_LLM_MODEL
        "follow_label": row.get("follow_label", ""),
        "sha1": _sha(default),
        "effective_sha1": _sha(row.get("effective", default)),
    }, valuetype="json")


def _sha(text: str) -> str:
    import hashlib

    return hashlib.sha1((text or "").encode("utf-8")).hexdigest()[:12]


async def _last_run(type_: str) -> dict:
    """这条流程最近一次提交的任务（时间/状态），查不到或查失败回空字典。

    配置屏每次加载多打一次这一行查询（实测开发库 30ms，一个往返）。它失败不该把整份
    段清单带走 —— 那一屏没有「生效对照」照样能用，没有清单不能用。
    """
    try:
        row = await task_repo.latest_for_flow(type_)
    except Exception:
        return {}
    if row is None:
        return {}
    return {
        "task_id": row.task_id,
        "status": row.status,
        "created_at": row.created_at.replace(microsecond=0).isoformat(sep=" ")
        if row.created_at else "",
    }


@router.get("/api/flow/config/prompt/history", dependencies=[Depends(reject_tenant_admin)])
async def config_prompt_history(
    type: str, node: str | None = None, part: str | None = None, limit: int = 30,
) -> dict:
    """这一格最近若干次改动（含「恢复默认」那一次），新的在前。

    覆盖表只存现在这一版，改第二次就把第一次冲掉了；这一层读的是流水表，回答的是
    「上一版长什么样、谁哪天改的」。「回到那一版」不走新接口：把 ``new``（删除行取
    ``old``）原样 PUT 回去就是一次正常改动，校验、记账、生效全都走同一条路。
    """
    mod, why = _parts_module(type)
    if mod is None:
        return fail_envelope(why)
    rows = await po.history(type, node=node, part=part, limit=limit)
    for r in rows:
        # 回给页面的旧值不截断：要看的就是那一版到底写了什么
        r["revert_to"] = r["new"] if r["action"] == "set" else r["old"]
    return ok_envelope({"type": type, "node": node, "part": part,
                        "history": rows}, valuetype="json")


@router.put("/api/flow/config/prompt", dependencies=[Depends(reject_tenant_admin)])
async def config_prompt_put(request: Request) -> dict:
    """写一段覆盖。请求体：``{type, node, part, content, updated_by?}``。

    先过流程自己的校验（``validate``），不合法根本不落库；合法就规范化存起来
    （值域统一一行一个、同义词统一 ``写法=>规范值``），本进程立刻生效。
    """
    body = await request.json()
    if not isinstance(body, dict):
        return fail_envelope("请求体得是 JSON 对象")
    type_, node, part = body.get("type"), body.get("node"), body.get("part")
    content = body.get("content")
    if not all(isinstance(x, str) and x for x in (type_, node, part)):
        return fail_envelope("type / node / part 都得是非空字符串")
    if not isinstance(content, str):
        return fail_envelope("content 得是字符串（要把这段清空就传空串，"
                             "要回落默认值请调 DELETE）")
    mod, why = _parts_module(type_)
    if mod is None:
        return fail_envelope(why)
    # 「把整份模板里的某个槽位换成自己写的文字」是一次明说的改动：页面勾了 materialize
    # 才允许少写一个花括号，不勾就照旧拦（见 prompt_parts._validate_template）。
    materialize = bool(body.get("materialize"))
    try:
        clean = (mod.validate(node, part, content, materialize=True) if materialize
                 else mod.validate(node, part, content))
    except po.PromptConfigError as exc:
        return fail_envelope(f"这一段不能这么写：{exc}")
    except KeyError:
        return fail_envelope(f"没有这个节点或段落：{node} / {part}")
    except TypeError:
        return fail_envelope("这一段不接受「不再跟随公共段」这个选项")
    await po.set_one(type_, node, part, clean,
                     updated_by=str(body.get("updated_by") or "admin"))
    await po.load(force=True)
    rows = {p["key"]: p for p in mod.parts_of(node)}
    row = rows.get(part, {})
    return ok_envelope({
        "type": type_, "node": node, "part": part,
        "stored": clean, "stored_chars": len(clean),
        "effective": row.get("effective", clean),
        "source": row.get("source", "node"),
        "overridden": True,
        # 存完立刻回「这次有哪几个槽位脱钩了」，页面不用重新拉一次段清单
        "detached": row.get("detached", []),
        "effective_sha1": _sha(row.get("effective", clean)),
    }, valuetype="json")


@router.delete("/api/flow/config/prompt", dependencies=[Depends(reject_tenant_admin)])
async def config_prompt_delete(
    type: str, node: str, part: str | None = None,
    updated_by: str = "admin",
) -> dict:
    """回落：删掉某一段，或删掉这个节点的全部覆盖（``part`` 不传即整节点）。

    删完这一段回到「段级覆盖」（如果 ``extract.*`` 改过）或代码默认值 —— 和
    ``flow_settings`` 的「恢复默认」是同一个意思。删除本身也记一笔流水，删掉的那一版
    还能从 ``/prompt/history`` 里捞回来。
    """
    mod, why = _parts_module(type)
    if mod is None:
        return fail_envelope(why)
    n = await po.delete(type, node, part, updated_by=updated_by)
    await po.load(force=True)
    return ok_envelope({"type": type, "node": node, "part": part,
                        "deleted": n, "reset_to": "flow_or_default"},
                       valuetype="json")


# ---------------------------------------------------------------------------
# 整份提示词 → 大模型拆解 → 人确认生效
# ---------------------------------------------------------------------------
@router.post("/api/flow/config/prompt/parse", dependencies=[Depends(reject_tenant_admin)])
async def config_prompt_parse(request: Request) -> dict:
    """贴一份业务自己写的提示词，登记一次拆解任务，**立刻返回 task_id**。

    为什么不在这里等结果：一次拆解实测 51~66 秒（智能体在里面查清单、读现值、逐格过
    校验，18 轮模型 + 29 次工具调用）。放在 HTTP 请求里，浏览器刷新或代理超时就把已经
    花完的钱和那份草稿一起弄丢了；改成登记任务以后，进度一行一行写任务事件表，前端
    ``GET /api/ai/tasks/{task_id}/stream`` 随时能看、断了带游标重连还能接着看，草稿
    由 worker 落成 ``flow_prompt_docs`` 的一行 pending —— 关掉页面它也在。

    **这一步花钱，但不写生效表**：界面上逐条勾过、点了生效才落
    ``flow_prompt_overrides`` / ``flow_params``。拆失败（没落点、模型中断）不留草稿行,
    留一行什么都拆不出来的记录只会让清单变噪音；失败的原因在任务的事件流里逐行可读。

    请求体：``{type, raw, model?, max_iters?, updated_by?}``。返回 ``task_id``，
    其余（edits / blocked / params / notes / rendered）等终帧之后按 ``doc_id`` 从
    ``/api/flow/config/prompt/doc`` 取 —— 那份才是能生效的账。
    """
    body = await request.json()
    if not isinstance(body, dict):
        return fail_envelope("请求体得是 JSON 对象")
    type_ = str(body.get("type") or "tag_extract")
    raw = str(body.get("raw") or "").strip()
    mod, why = _parts_module(type_)
    if mod is None:
        return fail_envelope(why)
    # 能在三毫秒里判出来的事，不留给 worker 跑六十秒再说：这三条检查用的就是拆解层
    # 那一条（precheck），所以「接口拒了」和「worker 里失败」永远是同一句说法。
    early = pparse.precheck(raw, mod)
    if early:
        return fail_envelope(early)
    discover = FLOW_REGISTRY.get(PARSE_FLOW)
    if discover is None or not callable(discover.get("build")):
        return fail_envelope(f"拆解流程 {PARSE_FLOW} 没登记，先点「重扫流程目录」")

    await runtime.ensure_runtime()
    # 同一份原文贴在跑没跑完时重复提交，接上那一条而不是再付一遍钱。
    biz_key = f"{type_}:{hashlib.sha1(raw.encode('utf-8')).hexdigest()[:16]}"
    row, created = await task_repo.submit(
        PARSE_FLOW,
        input={"target_type": type_, "raw": raw,
               "model": str(body.get("model") or ""),
               "max_iters": body.get("max_iters") or 0,
               "updated_by": str(body.get("updated_by") or "编排台")},
        biz_key=biz_key,
        # 一次都不重跑：这一步失败多半是「这份提示词落不进格子」，重跑等于把整份
        # 上下文再烧一遍；引擎那层的 max_attempts 也钉在 1，两处得说的是同一件事。
        max_attempts=1,
        # 配置时的交互请求不该排在一波业务任务后面；比默认值 100 更靠前。
        priority=50,
    )
    return ok_envelope({
        "type": type_, "task_id": row.task_id, "status": row.status,
        "reused": not created,
        "stream": f"/api/ai/tasks/{row.task_id}/stream",
    }, valuetype="json")


@router.get("/api/flow/config/prompt/docs", dependencies=[Depends(reject_tenant_admin)])
async def config_prompt_docs(type: str = Query("tag_extract"),
                             limit: int = Query(12, ge=1, le=50)) -> dict:
    """这个流程最近的解析记录（只有元信息，不背正文）。"""
    rows = await pd.list_docs(type, limit=limit)
    return ok_envelope({"type": type, "docs": rows}, valuetype="list")


@router.get("/api/flow/config/prompt/doc", dependencies=[Depends(reject_tenant_admin)])
async def config_prompt_doc(type: str = Query("tag_extract"),
                            doc_id: str = Query(...)) -> dict:
    """整份草稿：原文、回填出来的文档、三堆明细、状态。"""
    row = await pd.get(type, doc_id)
    if row is None:
        return fail_envelope(f"没有这份草稿：{type} / {doc_id}")
    return ok_envelope(row, valuetype="json")


@router.get("/api/flow/config/prompt/doc/latest", dependencies=[Depends(reject_tenant_admin)])
async def config_prompt_doc_latest(type: str = Query("tag_extract"),
                                  state: str = Query("applied")) -> dict:
    """「最后一次输出给你的模板」：界面上默认要展示的那一版。"""
    row = await pd.latest(type, state=state)
    return ok_envelope({"type": type, "state": state, "doc": row}, valuetype="json")


@router.post("/api/flow/config/prompt/apply", dependencies=[Depends(reject_tenant_admin)])
async def config_prompt_apply(request: Request) -> dict:
    """把人勾中的那些行落进生效表。

    请求体：``{type, doc_id, include?, materialize?, overrides?}``。

    ``include`` 不传 = 生效全部「有出处」的改动；勾了哪几条就只落哪几条（没勾的在
    返回里叫 ``skipped``，界面上要能说出「你没勾的那 3 条没生效」）。
    ``materialize`` 是二次确认名单：草稿里那条改动要把公共块写成自己的文字，必须在这儿
    再点一次，不会因为「人在界面上点了生效」就顺带发生。
    ``overrides`` 是「人改解本」：``{"dim:1672::values": "自己重打的那版正文"}``，
    参数写 ``"param:品牌名"``。它只换掉喂给校验的那段文字 —— 校验、字面化确认、旧值账
    都和模型给的那版一模一样，改坏了照样进 ``failed`` 而不是存进去。
    """
    body = await request.json()
    if not isinstance(body, dict):
        return fail_envelope("请求体得是 JSON 对象")
    type_ = str(body.get("type") or "tag_extract")
    doc_id = str(body.get("doc_id") or "")
    ov = body.get("overrides")
    if ov is not None and (not isinstance(ov, dict)
                           or any(not isinstance(k, str) or not isinstance(v, str)
                                  for k, v in ov.items())):
        return fail_envelope("overrides 得是「格子名 → 文字」的 JSON 对象，值必须是字符串")
    mod, why = _parts_module(type_)
    if mod is None:
        return fail_envelope(why)
    doc = await pd.get(type_, doc_id)
    if doc is None:
        return fail_envelope(f"没有这份草稿：{type_} / {doc_id}")
    if doc["state"] != "pending":
        return fail_envelope(f"这份草稿已经是「{doc['state']}」状态，"
                             "同一版不能生效两次（要重来请重新解析）")
    include = body.get("include")
    out = await pparse.apply(type_, _as_dict(doc), mod=mod,
                             include=[str(x) for x in include] if isinstance(include, list) else None,
                             materialize=[str(x) for x in (body.get("materialize") or [])],
                             overrides=ov or None,
                             updated_by=str(body.get("updated_by") or "编排台"))
    kept = out["applied"] + out["applied_params"]
    await pd.promote(
        type_, doc_id, state="applied" if kept else "discarded",
        rendered=pparse.render_doc({**_as_dict(doc), "edits": out["applied"],
                                    "params": out["applied_params"]}),
        rollback=out["rollback"], edits=out["applied"],
        blocked=(doc.get("blocked") or []) + out["failed"],
        updated_by=str(body.get("updated_by") or "编排台"))
    return ok_envelope({"type": type_, "doc_id": doc_id,
                        "state": "applied" if kept else "discarded", **out},
                       valuetype="json")


@router.post("/api/flow/config/prompt/revert", dependencies=[Depends(reject_tenant_admin)])
async def config_prompt_revert(request: Request) -> dict:
    """退回一版已生效的解析：按它生效前抄的旧值逐项还原（旧值没有 = 删掉那一行）。"""
    body = await request.json()
    if not isinstance(body, dict):
        return fail_envelope("请求体得是 JSON 对象")
    type_ = str(body.get("type") or "tag_extract")
    doc_id = str(body.get("doc_id") or "")
    mod, why = _parts_module(type_)
    if mod is None:
        return fail_envelope(why)
    doc = await pd.get(type_, doc_id)
    if doc is None:
        return fail_envelope(f"没有这份草稿：{type_} / {doc_id}")
    if doc["state"] != "applied":
        return fail_envelope(f"这一版是「{doc['state']}」，没生效过就没有可退的东西")
    try:
        out = await pparse.revert(type_, _as_dict(doc), mod=mod,
                                  updated_by=str(body.get("updated_by") or "编排台"))
    except pparse.PromptParseError as exc:
        return fail_envelope(str(exc))
    await pd.promote(type_, doc_id, state="reverted", updated_by="编排台")
    return ok_envelope({"type": type_, "doc_id": doc_id, "state": "reverted", **out},
                       valuetype="json")


@router.delete("/api/flow/config/prompt/doc", dependencies=[Depends(reject_tenant_admin)])
async def config_prompt_doc_delete(type: str, doc_id: str) -> dict:
    """丢掉一份没生效过的草稿。生效过的是凭据，只能退回、不能抹。"""
    try:
        n = await pd.discard(type, doc_id)
    except pd.PromptDocError as exc:
        return fail_envelope(str(exc))
    return ok_envelope({"type": type, "doc_id": doc_id, "deleted": n}, valuetype="json")


def _as_dict(row: dict) -> dict:
    """草稿行里 JSON 那些键在 SQLite 上可能读回字符串；统一成 dict/list 再交给解析层。"""
    import json as _json

    out = dict(row)
    for key in ("edits", "blocked", "params", "notes", "usage", "rollback"):
        val = out.get(key)
        if isinstance(val, str):
            try:
                out[key] = _json.loads(val)
            except ValueError:
                out[key] = []
        out[key] = out[key] or ([] if key != "usage" else {})
    return out


@router.post("/api/flow/config/prompt/preview", dependencies=[Depends(reject_tenant_admin)])
async def config_prompt_preview(request: Request) -> dict:
    """按当前配置拼出真实 prompt，不打模型、不花钱。

    请求体：``{type, node, text?}``。``text`` 给一段对话正文（1.9 万字那种走 POST
    而不是 query）；不给就用内置的五行样例。返回里带字数构成，改一段能立刻看见
    「对话占了多少、维度定义占了多少」。
    """
    body = await request.json() if (await request.body()) else {}
    if not isinstance(body, dict):
        return fail_envelope("请求体得是 JSON 对象")
    raw = body.get("params")
    params = {str(k): "" if v is None else str(v)
              for k, v in raw.items()} if isinstance(raw, dict) else None
    return await _preview(str(body.get("type") or "tag_extract"),
                          str(body.get("node") or ""),
                          str(body.get("text") or ""), params)


@router.get("/api/flow/config/prompt/preview", dependencies=[Depends(reject_tenant_admin)])
async def config_prompt_preview_get(
    type: str = "tag_extract", node: str = "extract_base", text: str = "",
) -> dict:
    """GET 版预览：不带货架对话正文时用内置样例，方便直接开 URL 核对。"""
    return await _preview(type, node, text)


async def _preview(type_: str, node: str, text: str,
                   params: dict[str, str] | None = None) -> dict:
    """按当前配置拼出真实 prompt。

    ``params`` 是「还没保存的变量值」：参数页上要能看「品牌名换成 X，正文会变成什么
    样」，而那次预览不该先落库。走的是 worker 那条同一个入口（任务上下文里的覆盖值），
    所以预览填出来的和真跑一次填出来的不会有两种说法。
    """
    await po.load()
    await fpr.load()
    mod, why = _parts_module(type_)
    if mod is None:
        return fail_envelope(why)
    if not hasattr(mod, "preview"):
        return fail_envelope(f"流程 {type_} 未提供 preview()，拼不出预览")
    if not node:
        return fail_envelope("node 不能为空，比如 extract_base / summary_rival / dim:1672")
    # 预览用的变量覆盖走的是和 worker 同一个入口，所以「页面上看到的正文」和
    # 「下一次真跑出来的正文」不会有两套填法。
    token = fpr.set_request_params(params, type_, strict=False) if params else None
    try:
        data = mod.preview(node, text)
    except KeyError:
        return fail_envelope(f"没有这个节点：{node}")
    except po.PromptConfigError as exc:
        return fail_envelope(str(exc))
    except Exception as exc:
        # 配置写坏了导致拼不出来：这本身就是要告诉业务的信息，不该变成 500
        return fail_envelope(f"预览拼装失败：{type(exc).__name__}: {exc}")
    finally:
        if token is not None:
            fpr.reset_request_params(token)
    return ok_envelope({"type": type_, **data}, valuetype="json")


# ---------------------------------------------------------------------------
# 流程预设参数（提示词变量 / 入参默认值 / 运行参数别名）
# ---------------------------------------------------------------------------
#
# 这套接口改的还是**数据**，和上面提示词那套同一条路：落一行、5 秒内全进程生效、
# 回滚就是删那一行。它和提示词的分工是「正文 vs 值」—— 红线怎么说是提示词段的事，
# 「这句红线里的门店叫什么」才是参数页的事。混在一起的后果是每加一个业务常量就得
# 重抄一遍整段 prompt，而分段覆盖的缓存前缀也白留了。

def _param_hooks(type_: str):
    """参数页要问流程的那几件事；流程没声明就回空，接口照样能用（入参/别名两类不依赖段落清单）。

    每一项都包一层「读不出来当没有」：这几个钩子里任何一个抛异常（维度数据被改坏了、
    段落清单和覆盖表对不上），都只该让参数页少一栏信息，不该把整页打成 500。
    """
    mod, _why = _parts_module(type_)

    def _call(name: str, default):
        fn = getattr(mod, name, None) if mod else None
        if not callable(fn):
            return default
        try:
            return fn()
        except Exception:
            return default

    return {
        "mod": mod,
        "reserved": tuple(_call("reserved_placeholder_names", ())),
        "references": getattr(mod, "param_references", None) if mod else None,
        "usage": _call("param_usage_counts", {}),
        "dangling": _call("unresolved_refs", []),
        "slots": _call("param_slots", []),
    }


@router.get("/api/flow/config/params", dependencies=[Depends(reject_tenant_admin)])
async def config_params_get(type: str = Query("tag_extract")) -> dict:
    """一条流程的全部预设参数，外加页面要说清楚的那几句「现在是什么状况」。

    除了参数本身，返回里带几样判断依据，都由后端现算而不是让页面自己拼：

    * ``slots`` —— 正文里真正留了哪些空，每个空在哪几段、这一页建没建、现在填的是什么。
      参数页以它为主轴：业务先看「这条流程要我填什么」，再看已有的行，而不是先面对三栏
      空表格。没有段落清单的流程回空表，那一屏据此说一句「正文在代码里，没地方挖空」。
    * ``dangling`` —— 正文写了 ``{xxx}`` 但参数页没有这个变量。替换是空操作，模型会
      原样看见花括号，这种「结果照样出、只是少了一块」必须当场说出来。
    * ``unreferenced`` —— 定义了却没一段在用。删不删由业务定，但要知道删了不心疼。
    * 别名类的 ``resolved`` —— 值现取（设置中心那一层或节点档位回落链），本表永不存
      副本，所以页面上看到的就是下一次调用真会用的那个。
    """
    if type not in FLOW_REGISTRY:
        return fail_envelope(f"找不到流程: {type}")
    # 同 config_nodes：这两份读取各一个往返，没有先后依赖，一起发。
    await asyncio.gather(po.load(), fpr.load())
    hooks = _param_hooks(type)
    usage = hooks["usage"] or {}
    items = []
    for r in fpr.of(type):
        row = {**r, "refs": int(usage.get(r["name"], 0))}
        if r["kind"] == "alias":
            row["resolved"] = await fpr.resolve_alias(type, r["binds_to"])
        items.append(row)
    defined = [r["name"] for r in items if r["kind"] == "prompt"]
    in_slots = {s["name"] for s in hooks["slots"]}
    return ok_envelope({
        "type": type,
        "flow_name": FLOW_REGISTRY.get(type, {}).get("name", type),
        "params": items,
        "vars": defined,
        "slots": hooks["slots"],
        # 建了但一段正文都没用到：slots 里不会有它，页面要另外列出来（否则「1 个」这种
        # 计数和空位清单对不上，读的人以为漏了一条）。
        "orphans": [n for n in defined if n not in in_slots],
        "unreferenced": [n for n in defined if not usage.get(n)],
        "dangling": hooks["dangling"],
        # 页面把名字填进输入框时的候选、以及「这个名字能不能用」的判断依据
        "reserved": list(hooks["reserved"]),
        "input_fields": fpr.ctx_keys(type),
        "alias_targets": _alias_targets(type, hooks["mod"]),
        "kinds": [{"key": k, "label": _KIND_LABEL[k]} for k in fpr.KINDS],
        "max_value_chars": fpr.MAX_VALUE_CHARS,
        "max_name_chars": fpr.MAX_NAME_CHARS,
    }, valuetype="json")


_KIND_LABEL = {
    "prompt": "提示词变量",
    "input": "入参默认值",
    "alias": "运行参数别名（只读）",
}


def _alias_targets(type_: str, mod) -> list[dict]:
    """别名能指过去的那些层，连中文名一起给页面当下拉框。

    设置中心那边列出「非密钥」的键：密钥只写不读，别名指过去也只能回显一句「已配置」，
    放在候选里反而像在诱导把密钥抄进参数页。档位那侧按节点给，段级伪节点
    （``extract.*``）也在 —— 它就是「六个分组共用那一档」。
    """
    from common import settings

    out = [{"binds_to": f"settings:{k}", "label": f"设置中心 · {spec.get('label', k)}"}
           for k, spec in settings.SPEC.items()
           if spec.get("kind") not in ("secret", "passcode")]
    if mod is None:
        return out
    try:
        nodes = mod.nodes()
        rows = {n["node"]: n for n in nodes}
    except Exception:
        return out
    for n in nodes:
        try:
            parts = {p["key"]: p for p in mod.parts_of(n["node"])}
        except Exception:
            continue
        runtime = [k for k, p in parts.items() if p.get("runtime")]
        if not runtime:
            continue
        for key in ("model", "thinking"):
            if key in runtime:
                field = "模型" if key == "model" else "思考开关"
                out.append({"binds_to": f"runtime:{n['node']}.{key}",
                            "label": f"{rows[n['node']]['label']} · {field}"})
    return out


@router.put("/api/flow/config/params", dependencies=[Depends(reject_tenant_admin)])
async def config_params_put(request: Request) -> dict:
    """写一个参数。请求体：``{type, name, kind?, value?, label?, note?, binds_to?, updated_by?}``。

    三道校验都在落库前：名字合法（不许撞程序占位符）、值合法（长度、别名必须有指向）、
    别名指向真的存在。这里拒掉一句「为什么不行」，比让业务跑完一条任务发现 prompt 里
    还挂着个花括号便宜两个数量级。
    """
    body = await request.json()
    if not isinstance(body, dict):
        return fail_envelope("请求体得是 JSON 对象")
    type_ = body.get("type")
    name = body.get("name")
    if not isinstance(type_, str) or not type_:
        return fail_envelope("type 不能为空")
    if type_ not in FLOW_REGISTRY:
        return fail_envelope(f"找不到流程: {type_}")
    if not isinstance(name, str):
        return fail_envelope("name 得是字符串（提示词变量名 / 入参字段名 / 别名）")
    kind = str(body.get("kind") or "prompt")
    value = str(body.get("value") or "")
    binds_to = str(body.get("binds_to") or "")
    await fpr.load()
    hooks = _param_hooks(type_)
    err = fpr.name_error(name.strip(), hooks["reserved"])
    if err:
        return fail_envelope(err)
    err = fpr.value_error(kind, value, binds_to, hooks["reserved"])
    if err:
        return fail_envelope(err)
    if kind == "alias":
        bad = _alias_target_error(type_, binds_to, hooks["mod"])
        if bad:
            return fail_envelope(bad)
    row = await fpr.set_one(
        type_, name.strip(), kind=kind, value=value,
        label=str(body.get("label") or ""), note=str(body.get("note") or ""),
        binds_to=binds_to, updated_by=str(body.get("updated_by") or "编排台"))
    await fpr.load(force=True)
    out = {**row, "refs": int((_param_hooks(type_)["usage"] or {}).get(name.strip(), 0))}
    if kind == "alias":
        out["resolved"] = await fpr.resolve_alias(type_, binds_to)
    return ok_envelope(out, valuetype="json")


def _alias_target_error(type_: str, binds_to: str, mod) -> str:
    """别名指向真的存不存在：指错一处，参数页上就永远是一行读不出值的空位。"""
    from common import settings

    layer, _, rest = binds_to.partition(":")
    if layer == "settings":
        if rest not in settings.SPEC:
            return f"设置中心没有「{rest}」这一项"
        if settings.SPEC[rest].get("kind") in ("secret", "passcode"):
            return (f"「{settings.SPEC[rest].get('label', rest)}」是密钥类，只写不读，"
                    "别名指过去也拿不到值；它配没配，设置页上有")
        return ""
    node, _, field = rest.rpartition(".")
    if mod is None:
        return f"流程 {type_} 没有段落清单，读不到节点档位"
    try:
        known = {n["node"] for n in mod.nodes()}
    except Exception as exc:
        return f"节点清单读不出来：{exc}"
    if node not in known:
        return f"流程 {type_} 没有节点 {node}，别名指过去读不到值"
    try:
        parts = {p["key"] for p in mod.parts_of(node)}
    except Exception as exc:
        return f"节点 {node} 的段落读不出来：{exc}"
    if field not in parts:
        return f"节点 {node} 没有「{field}」这一档，可指 model 或 thinking"
    return ""


@router.delete("/api/flow/config/params", dependencies=[Depends(reject_tenant_admin)])
async def config_params_delete(type: str, name: str) -> dict:
    """删一个参数；还有正文在引用它就拒删，并把引用处列出来。

    删掉之后替换是空操作：prompt 里会原样留着 ``{品牌名}``，结果照样能返回、只是不再
    带那个值。这种「静默少一块」要等到有人对着成品正文数花括号才发现，所以在写侧拦住。
    """
    await fpr.load()
    if type not in FLOW_REGISTRY:
        return fail_envelope(f"找不到流程: {type}")
    hooks = _param_hooks(type)
    refs = hooks["references"]
    where = refs(name) if callable(refs) else []
    if where:
        places = "；".join(f"{w['node_label']}·{w['part_label']}" for w in where[:3])
        more = "……" if len(where) > 3 else ""
        return fail_envelope(
            f"「{name}」还被 {len(where)} 处正文引用，删了那些地方会留下没填的花括号："
            f"{places}{more}。先把那几段改完再来删。")
    gone = await fpr.delete(type, name)
    await fpr.load(force=True)
    return ok_envelope({"type": type, "name": name, "deleted": gone}, valuetype="json")


# ---------------------------------------------------------------------------
# 接口示例：一条流程有哪两种调法
# ---------------------------------------------------------------------------
#
# 这一屏要说的那句话是「调用方只需要传业务文本，其它都有默认值」，而这句话的真值分散在
# 三处：路由的请求体声明、参数页上配了预设值的入参字段、流程代码真读得到的 ctx 键。
# 所以这里三样都现读 —— 抄一份常量表进页面，加一个字段就少说一个，而这一屏存在的意义
# 正是让人照着粘就能调通。

TASK_ENTRY = ("POST", "/api/ai/tasks")


def _type_label(spec: dict) -> str:
    """JSON Schema 那份类型写法太杂（Optional 是 anyOf、dict 是 object），页面只要一个词。"""
    t = spec.get("type")
    if t:
        return t
    for alt in spec.get("anyOf") or spec.get("oneOf") or []:
        if alt.get("type") and alt["type"] != "null":
            return alt["type"]
    return "any"


def _operation(openapi: dict, method: str, path: str) -> dict:
    return ((openapi.get("paths") or {}).get(path) or {}).get(method.lower()) or {}


def _body_fields(openapi: dict, method: str, path: str) -> list[dict]:
    """一条 POST 路由的请求体字段：名字、类型、必填、默认值、接口自己写的那句说明。

    读的是 ``/openapi.json`` 那份 schema，也就是接口真正拿去校验的那一份。抄一份常量表
    进这里，加一个字段就少说一个 —— 而这一屏存在的意义正是让人照着粘就能调通。
    """
    ref = (((_operation(openapi, method, path).get("requestBody") or {})
            .get("content") or {}).get("application/json") or {}).get("schema") or {}
    name = (ref.get("$ref") or "").rsplit("/", 1)[-1]
    schema = (openapi.get("components", {}).get("schemas") or {}).get(name) or {}
    required = set(schema.get("required") or [])
    out = []
    for field, spec in (schema.get("properties") or {}).items():
        out.append({
            "name": field,
            "type": _type_label(spec),
            "required": field in required,
            "default": spec.get("default"),
            "desc": spec.get("description") or "",
        })
    return out


def _read_back(openapi: dict) -> list[dict]:
    """登记成任务之后怎么把结果拿回来：详情 / 步骤 / 单步全文 / 事件 / SSE，从路由表里挑。

    路径带 ``{task_id}`` 就原样给回页面，说明取接口 docstring 的第一行 —— 手写这几条等于
    给接口示例配一份会过期的副本。
    """
    out = []
    for path, ops in (openapi.get("paths") or {}).items():
        if not path.startswith("/api/ai/tasks/{task_id}") or "get" not in ops:
            continue
        first = ((ops["get"].get("description") or "").strip().splitlines() or [""])
        out.append({"method": "GET", "path": path, "summary": first[0]})
    return sorted(out, key=lambda x: (x["path"].count("/"), x["path"]))


def _placeholder(field: dict) -> str:
    """必填字段在例子里给一句「这里放什么」，用的是接口自己写的那句说明。

    截断只能落在完整的一段话上：接口的 desc 习惯把举例放进括号里（「整段销售对话文本
    （含「客户：」…最好）」），从中间掐掉会留一个没关上的引号，例子看着像写坏了。
    """
    hint = (field.get("desc") or field["name"]).strip()
    head = hint
    for bracket in ("（", "("):
        head = head.split(bracket, 1)[0].strip()
    hint = (head or hint)[:24]
    if "「" in hint and "」" not in hint:
        hint = hint.split("「", 1)[0].strip()
    return f"<{hint}>"


def _example(openapi: dict, method: str, path: str, *, flow_type: str,
             input_key: str, input_kind: str) -> dict:
    """一条调法的最小例子：只带必填字段，其余一律走默认值 / 参数页预设。

    ``type`` 和那句「接口只收业务文本」的取值字段在这里填实：前者是这条流程的 key，
    后者按流程声明吃什么（文本 / 文件）从 ctx 键里挑一个真名，页面不用猜。占位那句
    也跟着 ``input_kind`` 变 —— 工牌质检那种吃录音的流程写成「业务文本」，第一眼就是错的。
    """
    hint = ("本次要处理的文件（先上传，这里填它的 file_id）"
            if input_kind == "file" else "本次要处理的业务文本")
    fields = _body_fields(openapi, method, path)
    names = {f["name"] for f in fields}
    body: dict = {}
    for f in fields:
        if f["required"]:
            body[f["name"]] = flow_type if f["name"] == "type" else _placeholder(f)
    if input_key and input_key not in body:
        if input_key in names:
            body[input_key] = _placeholder({"name": input_key, "desc": hint})
        elif "type" in names:  # 任务那条路：字段收在 input 里
            body["input"] = {input_key: _placeholder(
                {"name": input_key, "desc": hint})}
    return body


@router.get("/api/flow/config/api", dependencies=[Depends(reject_tenant_admin)])
async def config_api(request: Request, type: str = Query("tag_extract")) -> dict:
    """一条流程的两种调法：直接调用接口，和登记进任务列表。

    ``direct`` 有没有，看流程自己声明的 ``FLOW_META["api"]``（没声明就是 null，这一屏只讲
    任务那一条路）；声明了却在 OpenAPI 里找不到那条路由时 ``resolved=false`` —— 那是
    「入口写了但调不通」，比不说明白更糟，所以如实报出来让页面当场标红。
    """
    if type not in FLOW_REGISTRY:
        return fail_envelope(f"找不到流程: {type}")
    await fpr.load()
    openapi = request.app.openapi()
    meta = FLOW_REGISTRY[type]
    rows = fpr.of(type)

    ctx_keys = fpr.ctx_keys(type)
    # 这条流程吃什么：text / file / none。它同时决定例子里那个字段叫什么、那句占位话怎么说
    input_kind = meta.get("input", "file")
    input_key = ""
    if input_kind != "none" and ctx_keys:
        input_key = "text" if "text" in ctx_keys else ctx_keys[0]

    direct = None
    entry = (meta.get("api") or "").strip()
    if entry:
        method, _, path = entry.partition(" ")
        method, path = method.strip().upper(), path.strip()
        found = bool(_operation(openapi, method, path))
        direct = {"method": method, "path": path, "resolved": found,
                  "fields": _body_fields(openapi, method, path),
                  "example": _example(openapi, method, path, flow_type=type,
                                      input_key=input_key, input_kind=input_kind)}

    task_method, task_path = TASK_ENTRY
    return ok_envelope({
        "type": type,
        "flow_name": meta.get("name", type),
        "input_kind": input_kind,
        "input_key": input_key,
        "direct": direct,
        "task": {"method": task_method, "path": task_path,
                 "resolved": bool(_operation(openapi, task_method, task_path)),
                 "fields": _body_fields(openapi, task_method, task_path),
                 "example": _example(openapi, task_method, task_path, flow_type=type,
                                     input_key=input_key, input_kind=input_kind)},
        "read_back": _read_back(openapi),
        # 参数页上配了预设值的入参字段：提交时不带 = 用这里的值，这是「只传文本」那句话的依据
        "preset_input": {r["name"]: (r.get("value") or "") for r in rows if r["kind"] == "input"},
        # 流程代码真读得到的 ctx 键，和上面那份的差集就是「传了也没人接」
        "input_fields": ctx_keys,
        # 提示词变量根本不走接口，走 params（本次覆盖预设值）；列出来是为了说清它们在哪配
        "prompt_vars": [r["name"] for r in rows if r["kind"] == "prompt"],
    }, valuetype="json")
