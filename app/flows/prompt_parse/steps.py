# -*- coding: utf-8 -*-
"""拆解这一步的本体：进度逐行写事件表，草稿写 flow_prompt_docs，生效仍然只由人点。

为什么搬进 worker 而不是留在 HTTP 请求里
----------------------------------------
一次拆解实测 51~66 秒（18 轮模型 + 29 次工具调用）。放在请求里就是「浏览器干等一分钟、
中途断线或刷新就什么都没拿到、而钱已经花完」。搬进长任务运行时之后：接口只登记任务、
立刻回 task_id；执行由 worker 池按租约驱动；进度一行一行写 ``flow_task_events``（现成的
任务事件流就读这张表）；只有拆成功才落一行 pending 草稿 —— 关掉页面草稿也还在，回来
从「最近一次解析」接着勾、接着生效。

两道闸在这里一条没松：``prompt_agent`` 产出的草稿和以前同形状，落库走 ``prompt_docs``，
生效还是 ``prompt_parser.apply`` 那一套逐行再验；这一步自己一个字都不写
``flow_prompt_overrides`` / ``flow_params``。
"""
from __future__ import annotations

from typing import Any

from common.result import Result as StepResult
from flows.engine import Flow, step

STEP_NAME = "decompose"
# 进度行的事件状态名。不用 start/done：那两个在 SSE 帧里有「哪一步在跑」的既有含义，
# 一条拆解日志冒充步骤边界，前端的高亮就会跟着撒谎。
LINE_STATUS = "line"


def _iters_of(value: Any, default: int) -> int:
    """任务入参里的轮数上限；没给、给的不是数、给 0 都用默认值。"""
    try:
        n = int(value or 0)
    except (TypeError, ValueError):
        return default
    return n if n > 0 else default


@step(desc="拆解提示词：智能体逐格查清单、逐条过校验，进度一行行回写事件表")
async def decompose(ctx: dict) -> StepResult:
    """把 ``ctx`` 里那份提示词交给智能体，产物是一行 pending 草稿的 ``doc_id``。

    入参：``target_type``（被配置的那条流程，不是本工具流程 —— worker 会把
    ``flow_type`` 填成 ``prompt_parse``，所以这里不能读它）、``raw``、可选
    ``model`` / ``max_iters`` / ``updated_by``。
    """
    from common import prompt_agent as pagent
    from common import prompt_docs as pd
    from common import prompt_parser as pp
    from common import task_db, task_repo
    from flows import FLOW_REGISTRY

    target = str(ctx.get("target_type") or "tag_extract")
    raw = str(ctx.get("raw") or "")
    fid = str(ctx.get("flow_id") or "")

    mod, why = pp.parts_module(target)
    if mod is None:
        return StepResult.fail(why)
    flow_name = str((FLOW_REGISTRY.get(target) or {}).get("name") or target)

    async def on_event(line: dict[str, Any]) -> None:
        """一行进度 → 事件表一行。写库抖一下只丢这一行，不能把已花的钱带崩。"""
        if not fid:
            return
        data = {"line": str(line.get("text") or ""),
                "mark": str(line.get("kind") or ""),
                "secs": line.get("secs")}
        # 只带这三个数：读的人要的是「到这行为止花了多少」，其余字段是模型看的，不该进事件表。
        for k in ("used_in", "used_out", "used_cached"):
            if line.get(k) is not None:
                data[k] = line[k]
        await task_repo.append_events([{
            "task_id": fid, "step": STEP_NAME, "status": LINE_STATUS,
            "data": data,
            "created_at": task_db.utcnow(),
        }])

    out = await pagent.parse(
        target, raw, mod=mod, flow_name=flow_name,
        model=(str(ctx.get("model") or "") or None),
        max_iters=_iters_of(ctx.get("max_iters"), pagent.DEFAULT_MAX_ITERS),
        on_event=on_event)
    if not out.get("ok"):
        # 中断前花钱走到哪一步，进度行里已经逐行写清楚了；这里只给任务终态一句结论。
        return StepResult.fail(out.get("error") or "拆解没成")

    doc_id = await pd.create(target, raw, doc=out,
                             updated_by=str(ctx.get("updated_by") or "编排台"))
    # 草稿在这一刻才存在：前面那些进度行说的都是过程，这一行才回答「这次的钱换到了什么」。
    await on_event({"kind": "saved",
                    "text": f"草稿已落库：{len(out.get('edits') or [])} 格改动 / "
                            f"{len(out.get('params') or [])} 个变量 / "
                            f"{len(out.get('notes') or [])} 条说明，doc_id={doc_id}"})
    return StepResult.success({
        "target_type": target, "doc_id": doc_id, "state": "pending",
        "model": out.get("model"), "usage": out.get("usage"),
        "iters": out.get("iters"), "tool_calls": out.get("tool_calls"),
        "finished_reason": out.get("finished_reason"),
        "edit_count": len(out.get("edits") or []),
        "blocked_count": len(out.get("blocked") or []),
        "param_count": len(out.get("params") or []),
        "note_count": len(out.get("notes") or []),
        "unsourced": out.get("unsourced"),
        "needs_materialize": out.get("needs_materialize"),
        "raw_chars": out.get("raw_chars"), "system_chars": out.get("system_chars"),
        "finish_summary": out.get("finish_summary"),
    }, valuetype="json")


def build_flow() -> Flow:
    """一步就够：拆解本身是智能体在里面转，流程层只管登记、进度、终态。

    ``max_attempts=1`` 是刻意的：引擎重试这一步等于把整份上下文重发一遍模型，
    上一遍的钱白烧，而失败多半是「这份提示词落不进格子」这种重跑也不会变的事。
    """
    return Flow("提示词拆解").add(decompose, max_attempts=1)
