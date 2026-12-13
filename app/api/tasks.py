"""任务接口：长任务的「提交即返回 → 查询 → 订阅进度 → 取消/续跑」。

为什么要有这一层
----------------
流程任务动辄几十秒（视觉模型 + 多步 LLM），把执行放在 HTTP 请求里有三宗罪：
请求超时即任务丢失、客户端断线即执行成孤儿、并发一波就把模型 QPS 打爆。
这里把接口语义改成「登记 + 回执」：

    POST /api/ai/tasks   ->  写一行 flow_tasks(pending) 立刻返回 task_id
    worker 池             ->  抢租约执行，进度写 events 表
    GET  .../stream       ->  纯订阅（SSE），断了重连按游标补，不参与执行

回调（callback_url）走 outbox 投递，见 common/callback.py。
"""
import asyncio
import json
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from common import error_codes as ec
from common import outward, result_refs, runtime, step_view, task_db, task_repo
# 信封走 error_codes 那一份，不是 common.result 那一份：后者是步骤结果内部用的，
# 故意不多出 `code` 键（多了会把 engine 的「这是不是信封」判据拉长）。任务口现在写进
# 对客文档了，判据就得和意图/识别那两个口一样 —— 客户端只读 `code`，不用先猜形状。
from common.error_codes import fail_envelope, ok_envelope

from ._auth import reject_tenant_admin, tenant_id_of, tenant_of
from . import _rate as rate

router = APIRouter()


class TaskSubmit(BaseModel):
    """提交入参。``input`` 直接作为流程 ctx 的初始值。"""

    type: str = Field(description="流程 key（/api/flow/list 里的 key）")
    input: dict[str, Any] = Field(default_factory=dict)
    text: Optional[str] = Field(default=None, description="便捷字段：等价于 input.text")
    file_id: Optional[str] = Field(default=None, description="便捷字段：等价于 input.file_id")
    biz_key: Optional[str] = Field(default=None, description="业务键（非终态复用同一任务）")
    dedupe_key: Optional[str] = Field(default=None, description="幂等键（数据库级去重）")
    session_id: Optional[str] = None
    user_id: Optional[str] = None
    callback_url: Optional[str] = Field(
        default=None, description="终态回调地址；不填则不发回调"
    )
    max_attempts: int = Field(default=3, ge=1, le=10)
    priority: int = Field(default=100, ge=0, le=999)
    wait_secs: float = Field(
        default=0, ge=0, le=120,
        description=">0 时同步等到这个秒数（给仍需同步语义的调用方）",
    )


class TaskResume(BaseModel):
    decision: Optional[str] = Field(default=None, description="人工决策，如 确认/驳回")


def _flow_or_404(type_: str) -> None:
    from flows import FLOW_REGISTRY

    if type_ not in FLOW_REGISTRY:
        raise HTTPException(status_code=404, detail=f"未知流程: {type_}")


def _brief(row) -> dict:
    """任务概要（列表/详情通用，避免把 payload 整份 JSON 甩给前端）。"""
    return {
        "task_id": row.task_id,
        "flow_type": row.flow_type,
        "biz_key": row.biz_key,
        "session_id": row.session_id,
        "user_id": row.user_id,
        # 谁调的：密钥解析出来的那一家（NULL = 后台自己跑的 / 历史上没记的）。
        # 名字不在这里查，由列表接口按缓存一次性补上，免得每行打一次库。
        "tenant_id": row.tenant_id,
        "status": row.status,
        "attempt": row.attempt,
        "max_attempts": row.max_attempts,
        "priority": row.priority,
        "suspend_step": row.suspend_step,
        "error": row.error,
        "callback_status": row.callback_status,
        "callback_code": row.callback_code,
        # 这一次任务真打上来的模型账（四格，见 task_repo._usage_updates）。
        # 汇总口（门户/后台租户列表的「消耗」）是这四列的 SUM，这里给单行是为了让那个
        # 总数能被一条条对回去 —— 所以键名和 ``tenant._usage_view`` 用同一套，前端一个
        # 格式化函数吃两边，不出现「同一个数两种拼法」。对客那一格（识别接口的 ``usage``）
        # 也走 :func:`outward.usage_of`，键名只有这一处定义。
        # 全 0 有两种意思：这一条没打模型，或它是记账列落地之前的历史行。
        "usage": outward.usage_of(row),
        "created_at": _iso(row.created_at),
        "started_at": _iso(row.started_at),
        "finished_at": _iso(row.finished_at),
        "elapsed_ms": _elapsed(row),
    }


def _iso(v) -> str | None:
    return v.isoformat(timespec="seconds") + "Z" if v else None


def _elapsed(row) -> int | None:
    result = row.result or {}
    if result.get("elapsed_ms") is not None:
        return int(result["elapsed_ms"])
    if row.started_at and row.finished_at:
        return int((row.finished_at - row.started_at).total_seconds() * 1000)
    return None


def _payload_from_input(body: TaskSubmit) -> dict:
    ctx = dict(body.input or {})
    if body.text is not None:
        ctx["text"] = body.text
    if body.file_id:
        ctx["file_id"] = body.file_id
    return ctx


async def _owned(request: Request, task_id: str):
    """按 task_id 取任务行；带租户密钥时只取自己那一条。

    不是自己的那一条回 **404** 而不是 403：403 等于替别人确认「这个 ID 确实存在」，
    任务号是 uuid4 十六进制，本来不该有任何可猜性反馈。
    """
    row = await task_repo.get(task_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"任务不存在: {task_id}")
    rec = tenant_of(request)
    if rec is not None and row.tenant_id != rec["tenant_id"]:
        raise HTTPException(status_code=404, detail=f"任务不存在: {task_id}")
    return row


@router.post("/api/ai/tasks")
async def submit_task(request: Request, body: TaskSubmit) -> dict:
    """登记一个流程任务并立刻返回（不在本请求里执行）。"""
    _flow_or_404(body.type)
    await runtime.ensure_runtime()

    row, created = await task_repo.submit(
        body.type,
        input=_payload_from_input(body),
        biz_key=body.biz_key,
        dedupe_key=body.dedupe_key,
        session_id=body.session_id,
        user_id=body.user_id,
        # 归属只认鉴权解析出来的那一家；body 里的 user_id 是调用方自己填的业务用户，
        # 两者都存，但账单只按 tenant_id 归。
        tenant_id=tenant_id_of(request),
        callback_url=body.callback_url,
        max_attempts=body.max_attempts,
        priority=body.priority,
    )
    data: dict[str, Any] = {**_brief(row), "reused": not created}
    if body.wait_secs > 0:
        done = await runtime.await_terminal(row.task_id, timeout=body.wait_secs)
        if done is not None:
            data = {**await _detail(done), "reused": not created}
    return ok_envelope(_for_caller(request, data), valuetype="json")


@router.get("/api/ai/tasks")
async def list_tasks(
    request: Request,
    type: str | None = Query(default=None, alias="type"),
    status: str | None = None,
    limit: int = Query(default=50, le=500),
    offset: int = Query(default=0, ge=0, le=1_000_000),
) -> dict:
    # 限流 + 一页最多 500 行：这一格以前是 le=1_000_000，一把钥匙一个请求就能把整张任务表
    # 拉成 JSON（每行带 input/result，10 万条任务是几百 MB），而这两条读口当时一个桶都不在。
    # 门户翻页面用不到这个量级，真要对账走 offset 分页。
    blocked = rate.guard(request, "config")
    if blocked is not None:
        return blocked
    rec = tenant_of(request)
    if rec is None:
        rows = await task_repo.list_tasks(type, status, limit=limit, offset=offset)
        counts = await task_repo.count_by_status()
        total = len(rows)
    else:
        # 租户密钥：只看自己家的任务，状态计数也只数自己家的。
        # total 用 search_tasks 回的那一份（这一家一共多少条），不是本页行数 —— 门户的
        # 分页器要它，用行数的话翻到第二页就以为「到底了」。
        rows, total = await task_repo.search_tasks(flow_type=type, status=status,
                                                   tenant_id=rec["tenant_id"],
                                                   limit=limit, offset=offset)
        counts = await task_repo.count_by_status(tenant_id=rec["tenant_id"])
    return ok_envelope(
        {"total": total, "items": [_brief(r) for r in rows],
         "counts": counts},
        valuetype="json",
    )


@router.get("/api/ai/tasks/{task_id}")
async def get_task(request: Request, task_id: str) -> dict:
    row = await _owned(request, task_id)
    return ok_envelope(_for_caller(request, await _detail(row)), valuetype="json")


@router.get("/api/ai/tasks/{task_id}/result")
async def get_task_result(request: Request, task_id: str) -> dict:
    """业务结果：只给流程声明要的那几块，诊断与中间步骤不跟着发出去。

    和 ``GET /api/ai/tasks/{id}`` 的分工：那份是任务档案（状态、trace、每步预览），给
    看板排障；这一份是调用方取走的成品，和回调体里的 ``result`` 同一份算法（见
    :mod:`common.outward`），两边不会漂。没在 FLOW_META 声明 output 的流程，这里给的
    还是全部步骤正文。
    """
    row = await _owned(request, task_id)
    body = {
        "task_id": row.task_id,
        "flow_type": row.flow_type,
        "status": row.status,
        "result": await outward.public_result(row),
    }
    if row.status == task_db.SUCCEEDED and not body["result"]:
        # 跑成了却是空的，只可能是这一步的正文没在了（保留策略清掉、或那次跑的代码
        # 里还没这个节点）。不写这一句，调用方只能把空结果当成「业务上没提取到」。
        body["note"] = ("这一步的正文已不在步骤表里（多半被保留策略清掉了），"
                        "要结果请重新提交一条任务")
    return ok_envelope(body, valuetype="json")


@router.get("/api/ai/tasks/{task_id}/steps")
async def list_task_steps(request: Request, task_id: str) -> dict:
    """步骤概览（名称、类型、字节数、预览）。正文不在这份响应里。"""
    await _owned(request, task_id)
    return ok_envelope({"steps": await task_repo.step_summaries(task_id)},
                       valuetype="json")


@router.get("/api/ai/tasks/{task_id}/steps/{step_name}")
async def get_task_step(request: Request, task_id: str, step_name: str) -> dict:
    """单步全文（解压 + 反序列化）。看板点「展开」时才打这个。"""
    await _owned(request, task_id)
    value = await task_repo.step_full(task_id, step_name)
    if value is None:
        raise HTTPException(status_code=404, detail=f"步骤不存在: {step_name}")
    # 步骤表存的是 StepResult.to_dict()，对外和预览一样只给 data 那层
    value = step_view.unwrap(value)
    return ok_envelope({"task_id": task_id, "step": step_name, "data": value},
                       valuetype="json")


async def _pending_view(row) -> dict:
    """挂起那一屏要显示的东西，给「等不到回包、只能靠轮取」的调用方。

    为什么要有这一格：接口一在 ``wait_secs`` 到点时回的是 ``running`` + 任务号，而线上
    真实轮次 P50=39 秒、P90=70 秒、16% 超过 60 秒（12-07 量过 400 条）。调用方拿着任务号
    轮询时，这一屏的字原先只在流程内部事件里，业务口取不到 —— 于是页面上永远转圈，
    「等人确认」这件事在接口上是不可见的（12-07 他拍：先修前端）。

    出处与 :mod:`common.flow_runner` 读挂起原因那一段**同一份**（那条 awaiting 事件），
    两处各写一份迟早漂。``config`` 取挂起那一步缓存的草稿：续上话要靠它，
    而且它就是接口一本来会回的那一份（同一只 :func:`common.alarm_core.outward_config`）。
    """
    from common import alarm_core as core

    out = {"step": row.suspend_step or "", "question": "", "question_display": "",
           "options": []}
    for e in reversed(await task_repo.read_events(row.task_id, after=0, limit=1000)):
        if e.status != "awaiting":
            continue
        data = e.data or {}
        out["question"] = str(data.get("reason") or "")
        out["question_display"] = str(data.get("reason_display") or "")
        out["options"] = list(data.get("options") or [])
        break
    draft: dict = {}
    for step in ("clarify_time", "clarify_scope", "understand"):
        raw = await task_repo.step_full(row.task_id, step)
        data = step_view.unwrap(raw) if raw is not None else None
        candidate = data.get("draft") if isinstance(data, dict) else None
        if isinstance(candidate, dict) and candidate:
            draft = candidate
            out["config"] = core.outward_config(draft)
            break
    # note 与出路那两条：走**出口同一份函数**现算，不在这里另写一遍措辞。
    # 不补这两样，「超时后自动接回那一屏」就比正常回包少东西 —— 客户看到的是同一个问题，
    # 却有一屏不给解释、不给可换的说法（12-08 客户照出来的正是这个缺口）。
    from common import flow_runner
    from . import intent as intent_api

    inp = row.input or {}
    lang = core.lang_of(str(inp.get("lang") or ""))
    result = await flow_runner.suspended_steps(row.task_id)
    packed = intent_api._note(result, lang, [], draft, str(inp.get("text") or ""))
    if packed.get("note"):
        out["note"] = packed["note"]
    if packed.get("note_display"):
        out["note_display"] = packed["note_display"]
    # 按格归位那一份也要带上：H5 的 ①②③④ 每格读的是 `note_slots.<格>`，不读整句 note
    # （12-11 他这句「中间不要出现事件的那个提醒呀，每屏不是该自己要提醒的东西」）。
    # 只补 note 不补这一格，超时接回的那一屏就比正常回包少一句解释（12-13 台上照出来的）。
    for key in ("note_slots", "note_slots_display"):
        if packed.get(key):
            out[key] = packed[key]
    ga = intent_api._guided_alternatives(result, lang)
    if ga:
        out["alternatives"] = ga
    return out


async def _detail(row) -> dict:
    """任务详情：正文一律换成预览（见 :mod:`common.step_view`）。"""
    result = row.result or {}
    smap = await step_view.summaries(row.task_id)
    return {
        **_brief(row),
        "input": row.input or {},
        "result": step_view.result_view(smap) or result_refs.fallback_steps(result.get("steps")),
        # trace/background 不再重复带预览：正文在这份响应里已经有 result 一处了
        "background": step_view.decorate_items(result.get("background") or [], smap,
                                                with_data=False),
        "trace": step_view.decorate_trace(row.trace, smap, with_data=False),
        "payload_keys": sorted(smap.keys()),
        # 「等人」那一屏只有挂起时才有，别在别的状态上多给一格空对象
        **({"pending": await _pending_view(row)} if row.status == task_db.AWAITING else {}),
    }


#: 详情里属于「编排台看的那几格」：原始入参全文、按步骤名组织的结果、后台项、trace 装饰、
#: 步骤键清单。租户凭证（``qk-`` 钥匙或门户会话）读任务档案时不给这几格。
_INTERNAL_DETAIL_KEYS = ("input", "result", "background", "trace", "payload_keys")


def _for_caller(request: Request, data: dict) -> dict:
    """按调用方裁任务档案：超管看全份，租户那一侧只留状态与账。

    为什么按「谁在读」裁、而不是给对客单开一条口：状态、耗时、回调投递结果本来就是同一份
    行数据，开两条口迟早漂成两种答案。要裁的其实只有 ``result`` 那一格 —— 它是按**我方流程
    的步骤名**组织的（``extract``、``qc_score``…），写进对客文档等于把「改一个节点名」变成
    破坏兼容；成品请用 ``/api/ai/tasks/{id}/result``，那份按 FLOW_META 声明走、和回调体同一
    份算法。``input`` 是他们自己发来的正文的回显，``trace``/``payload_keys`` 是排障用的，
    同样不在契约里。
    """
    if tenant_of(request) is None:
        return data
    return {k: v for k, v in data.items() if k not in _INTERNAL_DETAIL_KEYS}


@router.get("/api/ai/tasks/{task_id}/events")
async def get_events(request: Request, task_id: str,
                     after: int = Query(default=0, ge=0, le=1_000_000_000),
                     limit: int = Query(default=200, le=1000)) -> dict:
    """游标式事件拉取（不用 SSE 的调用方走这个）。"""
    # 与列表那条同一道闸：一页最多 1000 条，且计入「配置类」每分钟额度。事件行的 data
    # 里带整份步骤结果（一条报警任务 17 步、10 万字节），上限放到一百万就是让人一把拉爆内存。
    blocked = rate.guard(request, "config")
    if blocked is not None:
        return blocked
    await _owned(request, task_id)
    rows = await task_repo.read_events(task_id, after=after, limit=limit)
    return ok_envelope(
        {
            "cursor": rows[-1].id if rows else after,
            "events": [
                {"id": e.id, "step": e.step, "status": e.status,
                 "created_at": _iso(e.created_at), "data": e.data}
                for e in rows
            ],
        },
        valuetype="json",
    )


@router.post("/api/ai/tasks/{task_id}/resume")
async def resume_task(request: Request, task_id: str, body: TaskResume) -> dict:
    """续跑：挂起(awaiting)或失败(failed)的任务重新排队，并注入人工决策。"""
    row = await _owned(request, task_id)
    if row.status not in (task_db.AWAITING, task_db.FAILED, task_db.PENDING):
        # 明写 PROVIDER_ERROR：这句没有码前缀的话 split_for_outward 回 None，
        # 「code 恒在」就变成「code 恒有这个键但值可能是 null」，客户端还得再判一次空。
        return fail_envelope(f"{ec.PROVIDER_ERROR}: 当前状态 {row.status} 不可续跑（只有挂起/失败的任务可以）")
    await runtime.ensure_runtime()
    requeued = await task_repo.requeue(task_id, decision=body.decision)
    return ok_envelope(_brief(requeued or row), valuetype="json")


@router.post("/api/ai/tasks/{task_id}/cancel")
async def cancel_task(request: Request, task_id: str) -> dict:
    await _owned(request, task_id)
    status = await task_repo.request_cancel(task_id)
    if status is None:
        raise HTTPException(status_code=404, detail=f"任务不存在: {task_id}")
    return ok_envelope({"task_id": task_id, "status": status}, valuetype="json")


# ---------------------------------------------------------------------------
# SSE 订阅（纯订阅：不参与执行，断开不影响任务）
# ---------------------------------------------------------------------------

def _sse(event: dict, event_id: int | None = None) -> str:
    head = f"id: {event_id}\n" if event_id else ""
    return head + f"data: {json.dumps(event, ensure_ascii=False)}\n\n"


async def stream_task_events(
    task_id: str,
    *,
    after: int = 0,
    poll: float = 0.4,
    heartbeat_secs: float = 15.0,
    max_secs: float = 1800.0,
):
    """把任务的事件流翻译成看板在用的 SSE 事件（progress/suspended/result/error/end）。

    与旧实现的区别：这里**不启动流程**，只读事件表。执行者是 worker 池，所以
    客户端断开、页面刷新、甚至服务重启都不会影响任务本身 —— 重连时带上
    ``Last-Event-ID``（或 after 参数）就能从断点继续看。

    为了不动前端代码，progress/suspended 帧里仍然附带 ``trace`` 与 ``current``
    （取自本轮读到的 trace 快照，比事件本身「旧」最多一个轮询周期）。
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max_secs
    cursor = int(after)
    idle = 0.0
    last_state: tuple = ()

    smap: dict[str, dict] = {}
    done_seen = -1  # 已落地的步骤数：预览只在它变化时回查，避免每个 tick 多打一次库

    while loop.time() < deadline:
        row = await task_repo.get(task_id)
        if row is None:
            yield _sse({"kind": "error", "task_id": task_id,
                        "message": f"任务不存在: {task_id}"})
            return
        raw_trace = list(row.trace or [])
        done_now = sum(1 for t in raw_trace
                       if t.get("status") in ("ok", "failed", "cached"))
        if done_now != done_seen:
            done_seen = done_now
            smap = await step_view.summaries(task_id)
        trace = step_view.decorate_trace(raw_trace, smap)
        current = _current_step(trace)
        rows = await task_repo.read_events(task_id, after=cursor, limit=200)
        for e in rows:
            cursor = e.id
            frame: dict[str, Any] = {
                "kind": _kind_of(e.status), "id": e.id, "step": e.step,
                "status": e.status, "task_id": task_id,
                "current": e.step if e.status in ("start", "retry") else current,
                "trace": trace,
            }
            if isinstance(e.data, dict):
                frame.update(e.data)
            yield _sse(frame, e.id)

        if row.status in task_db.TERMINAL:
            yield _sse(await _terminal_event(row))
            break

        if row.status == task_db.AWAITING:
            # 挂起：在人工决策之前这条时间线不会再有新事件，关掉流而不是空转
            # 几小时占着连接（生产上反向代理也会先把这种空闲连接掐掉）。
            # 前端的 EventSource 在收到 end 时若本轮见过 suspended，会保留
            # 「等待确认」状态；点「确认」时另开一条流续跑。
            yield _sse({"kind": "end", "task_id": task_id, "status": row.status,
                        "cursor": cursor, "awaiting": True})
            return

        state = (row.status, len(trace), current)
        if state != last_state:  # 只在状态真的变化时发，避免每轮推一份全量 trace
            last_state = state
            yield _sse({"kind": "state", "status": row.status, "task_id": task_id,
                        "trace": trace, "current": current})

        idle = 0.0 if rows else idle + poll
        if idle >= heartbeat_secs:
            yield f": ping {int(loop.time())}\n\n"
        await asyncio.sleep(poll)
    else:
        yield _sse({"kind": "error", "task_id": task_id,
                    "message": "订阅超时，任务仍在继续执行"})
        return

    # 只有「任务到终态」才会走到这里（break 出来的）
    yield _sse({"kind": "end", "task_id": task_id, "cursor": cursor})


def _kind_of(status: str) -> str:
    return {
        "start": "progress",
        "done": "progress",
        "retry": "progress",
        "awaiting": "suspended",
    }.get(status, "progress")


def _current_step(trace: list) -> str | None:
    """从 trace 末尾猜「当前在跑哪一步」，给前端高亮用。"""
    for item in reversed(trace or []):
        if item.get("status") in ("ok", "failed", "cached"):
            return None
        if item.get("step"):
            return item.get("step")
    return None


async def _terminal_event(row) -> dict:
    result = row.result or {}
    if row.status == task_db.SUCCEEDED:
        smap = await step_view.summaries(row.task_id)
        steps = step_view.result_view(smap) or result_refs.fallback_steps(result.get("steps"))
        return {
            "kind": "result",
            "ok": True,
            "status": row.status,
            "task_id": row.task_id,
            "extracted": steps.get("extract"),
            "qc": steps.get("qc_score"),
            "saved": steps.get("save_report"),
            "steps": steps,
            # result 里不再重复存 trace，trace 取主表列（每步只带元信息）；
            # 预览只在 steps 一处出现，trace/background 只报字节数与是否截断
            "trace": step_view.decorate_trace(row.trace, smap, with_data=False),
            "background": step_view.decorate_items(result.get("background") or [], smap,
                                                   with_data=False),
            "elapsed_ms": result.get("elapsed_ms"),
        }
    return {
        "kind": "error",
        "ok": False,
        "status": row.status,
        "task_id": row.task_id,
        "message": row.error or f"任务未成功：{row.status}",
    }


@router.get("/api/ai/tasks/{task_id}/stream")
async def task_stream(
    request: Request,
    task_id: str,
    after: int = Query(default=-1, description="事件游标；-1=自动取 Last-Event-ID"),
):
    await _owned(request, task_id)
    if after < 0:
        header = request.headers.get("last-event-id")
        try:
            after = int(header) if header else 0
        except ValueError:
            after = 0
    return StreamingResponse(
        stream_task_events(task_id, after=after),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@router.get("/api/ai/runtime", dependencies=[Depends(reject_tenant_admin)])
async def runtime_status() -> dict:
    """运行时自描述：worker 数、在跑任务、回调投递计数、当前 store 后端。

    ``qk-`` 钥匙早在 ``_INTERNAL_PATHS`` 那一条就被挡了（这格回的是内网主机名与并发数），
    但**租户登录会话**没经过那道判定 —— 11-26 渗透报告把它算作后台面外泄的一格，补上
    :func:`reject_tenant_admin` 后两边口径一致：门户看门户的（``/api/admin/overview`` 按家筛），
    这台机器的运行时只给超管与运维。
    """
    rt = runtime.get_runtime()
    counts = await task_repo.count_by_status()
    return ok_envelope(
        {"runtime": rt.status() if rt else None, "task_counts": counts},
        valuetype="json",
    )
