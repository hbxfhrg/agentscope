"""流程看板 API：流程清单 / DAG 结构 / 运行 trace / SSE 实时进度。

这一层现在只做两件事：把看板的「运行」请求转成**任务登记**（执行交给 worker 池），
以及把任务的事件流转发成前端在用的 SSE 事件。URL 与事件结构保持原样，前端不用改。

历史上这里自己 new 了一个 ``MockStore`` 并在 SSE 生成器里直接 ``flow.run(...)``：
客户端一断线，执行就成孤儿；和接口侧（``common/flow_runner``）的另一份 store 之间
断点也互不相通。现在两边共用同一张 ``flow_tasks`` 表。
"""
import importlib
import json
from pathlib import Path

from fastapi import APIRouter, Query, Request
from fastapi.responses import StreamingResponse

from common import step_view, task_db, task_repo
from common.result import fail_envelope, ok_envelope
from flows import FLOW_REGISTRY, get_flow, list_flows

router = APIRouter()


def biz_key_of(type_: str, flow_id: str) -> str:
    """看板侧的业务键：同一流程实例（type + flow_id）复用同一条任务记录。"""
    return f"{type_}:{flow_id}"


@router.get("/api/flow/list")
async def flow_list() -> dict:
    """所有已注册流程清单（前端下拉）。"""
    return ok_envelope(list_flows(), valuetype="json")


@router.get("/api/flow/dag")
async def flow_dag(type: str = "badge_qc") -> dict:
    """指定流程的结构化 DAG。"""
    return ok_envelope(get_flow(type)().to_dag(), valuetype="json")


@router.get("/api/flow/trace")
async def flow_trace(type: str = "badge_qc", flow_id: str | None = None) -> dict:
    """指定流程最近一次运行的 trace（从任务表读，不再是进程内存）。"""
    if flow_id:
        row = await task_repo.get_by_biz_key(type, biz_key_of(type, flow_id))
    else:
        rows = await task_repo.list_tasks(type, limit=1)
        row = rows[0] if rows else None
    if row is None:
        return ok_envelope({"type": type, "flow_id": None, "trace": [],
                            "status": None, "task_id": None}, valuetype="json")
    result = row.result or {}
    smap = await step_view.summaries(row.task_id)
    return ok_envelope(
        {
            "type": type,
            "flow_id": (row.biz_key or "").split(":", 1)[-1],
            "task_id": row.task_id,
            "status": row.status,
            # trace 列是引擎快照（每步只有元信息），步骤正文在这里按预览补回前端
            "trace": step_view.decorate_trace(row.trace, smap),
            "background": step_view.decorate_items(result.get("background") or [], smap),
            "elapsed_ms": result.get("elapsed_ms"),
        },
        valuetype="json",
    )


@router.get("/api/flow/stream")
async def flow_stream(
    request: Request,
    type: str = "badge_qc",
    flow_id: str = "demo-001",
    file_id: str | None = None,
    text: str | None = None,
    resume: bool = False,
    decision: str | None = None,
    wait: bool = True,
):
    """SSE：提交（或续跑）流程并实时推送进度。

    事件 kinds 与旧版一致，前端按原逻辑渲染：
      open / progress(step,status,current,trace) / suspended(step,reason,options)
      / result(steps,trace,background,elapsed_ms) / error(message) / end
      新增 state(status,trace,current) —— 任务状态快照，重连时对齐用。

    执行不再发生在本请求里：这里只登记任务 + 订阅事件，所以关页面、断网、
    重启服务都不会打断流程；``wait=false`` 时更是直接返回 task_id 让调用方自行轮询。
    """
    get_flow(type)  # 未知流程直接 404
    key = biz_key_of(type, flow_id)
    ctx: dict = {"order_id": "A12345", "flow_id": flow_id, "flow_type": type}
    if file_id:
        ctx["file_id"] = file_id
    if text is not None:
        ctx["text"] = text

    # 续跑的流只看「这次新产生」的事件：从当前游标起订阅。
    # 若从 0 起，上一轮的 awaiting 会被重放成一条 suspended 帧，前端收到 end
    # 时以为自己还在等确认（它靠这帧保留「等待确认」面板），于是任务已经成功了
    # 按钮还亮着 —— 旧实现里续跑本来也只推新步骤，这里保持一致。
    resume_after = 0

    if resume:
        row = await task_repo.get_by_biz_key(type, key)
        if row is None:
            return fail_envelope(f"没有可续跑的任务: {key}")
        if row.status not in (task_db.AWAITING, task_db.FAILED, task_db.PENDING):
            return fail_envelope(f"任务 {row.task_id} 当前 {row.status}，不能续跑")
        resume_after = await task_repo.max_event_id(row.task_id)
        row = await task_repo.requeue(row.task_id, decision=decision) or row
        task_id = row.task_id
    else:
        # 已有同 biz_key 的活跃任务 = 复用，避免看板重复点「运行」起两遍
        existing = await task_repo.get_by_biz_key(type, key)
        if existing is not None and existing.status in task_db.ACTIVE and not resume:
            row = existing
        else:
            row, _ = await task_repo.submit(type, input=ctx, biz_key=key)
        task_id = row.task_id

    if not wait:
        return ok_envelope({"task_id": task_id, "status": row.status,
                            "flow_id": flow_id, "type": type}, valuetype="json")

    after = max(_last_event_id(request), resume_after)
    return StreamingResponse(
        _board_stream(task_id, after=after),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",  # 关掉 nginx 缓冲，确保实时
            "Connection": "keep-alive",
        },
    )


def _last_event_id(request: Request) -> int:
    """EventSource 重连会带 Last-Event-ID，从那条事件之后继续推。"""
    try:
        return max(0, int(request.headers.get("last-event-id") or 0))
    except ValueError:
        return 0


async def _board_stream(task_id: str, *, after: int = 0):
    from api.tasks import stream_task_events  # 函数级导入：避开 api 包的循环依赖

    yield f"data: {json.dumps({'kind': 'open', 'task_id': task_id}, ensure_ascii=False)}\n\n"
    async for frame in stream_task_events(task_id, after=after):
        yield frame


@router.post("/api/flow/save_code")
async def flow_save_code(payload: dict) -> dict:
    """把前端编辑过的某步骤函数源码写回 flows/<type>/steps.py 并热重载。

    请求体：{type, step, lineno, end, code}
      - lineno/end：该函数在文件中的起止行号（来自 DAG 节点，含装饰器行）
      - code：编辑后的完整函数源码（含装饰器）
    步骤：占用检查 → 语法校验 → 按行号替换 → reload 模块 → 更新 FLOW_REGISTRY
    """
    type_ = payload.get("type")
    lineno = payload.get("lineno")
    end = payload.get("end")
    code = payload.get("code")
    if not all(isinstance(x, (str, int)) for x in (type_, payload.get("step"), lineno, end)) \
            or not isinstance(code, str):
        return fail_envelope("参数缺失或类型错误")
    if type_ not in FLOW_REGISTRY:
        return fail_envelope(f"找不到流程: {type_}")

    # 正在跑的流程不能换实现：worker 手里的 build_flow 是旧函数，热重载后
    # 断点续跑会「前半段旧代码 + 后半段新代码」，结果不可复现。
    busy = [
        r for r in await task_repo.list_tasks(type_, limit=200)
        if r.status in task_db.ACTIVE
    ]
    if busy:
        return fail_envelope(
            f"该流程有 {len(busy)} 个任务在跑/挂起（{busy[0].task_id} 等），"
            "请等它们结束后再保存代码"
        )

    mod = importlib.import_module(f"flows.{type_}.steps")
    file = mod.__file__
    try:
        compile(code, file, "exec")
    except SyntaxError as e:
        return fail_envelope(f"语法错误（第 {e.lineno} 行）: {e.msg}")
    try:
        lines = Path(file).read_text(encoding="utf-8").split("\n")
        s = int(lineno) - 1
        e = int(end)
        if s < 0 or e > len(lines) or s >= e:
            return fail_envelope("行号越界，请刷新 DAG 后重试")
        lines[s:e] = code.split("\n")
        Path(file).write_text("\n".join(lines), encoding="utf-8")
    except Exception as e:
        return fail_envelope(f"写文件失败: {e}")
    try:
        reloaded = importlib.reload(mod)
        FLOW_REGISTRY[type_]["build"] = getattr(reloaded, "build_flow")
    except Exception as e:
        return fail_envelope(f"重载失败（文件已写入，需手动重启服务）: {e}")
    return ok_envelope({"ok": True, "file": file}, valuetype="json")
