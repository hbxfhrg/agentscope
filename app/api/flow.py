"""流程运行 / 可视化 API：按 type 选择流程，SSE 实时推送运行进度。"""
import asyncio
import json

from fastapi import APIRouter
from fastapi.responses import StreamingResponse

from common.result import ok_envelope, fail_envelope
from flows import MockStore, list_flows, get_flow

router = APIRouter()

# 演示用内存存储；生产换成 Redis（复用 agent_service 的 RedisStorage）
_store = MockStore()
_last_traces: dict[str, list] = {}  # fid -> 最近一次运行的 trace（供可视化查询）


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
    """指定流程最近一次运行 trace（可指定 flow_id，缺省取该类型最新）。"""
    prefix = type + ":"
    if flow_id:
        key = prefix + flow_id
        if key in _last_traces:
            return ok_envelope(
                {"type": type, "flow_id": flow_id, "trace": _last_traces[key]},
                valuetype="json",
            )
    for k in reversed(list(_last_traces)):
        if k.startswith(prefix):
            return ok_envelope(
                {"type": type, "flow_id": k[len(prefix):], "trace": _last_traces[k]},
                valuetype="json",
            )
    return ok_envelope({"type": type, "flow_id": None, "trace": []}, valuetype="json")


def _sse(d: dict) -> str:
    return f"data: {json.dumps(d, ensure_ascii=False)}\n\n"


@router.get("/api/flow/stream")
async def flow_stream(
    type: str = "badge_qc", flow_id: str = "demo-001", file_id: str | None = None
):
    """SSE：触发流程并实时推送进度（运行到哪一步）。

    前端用 EventSource 订阅（同源 GET，无需轮询、无自定义头）。事件 kinds：
      open     —— 已订阅，流程即将开始
      progress —— 每步 start/done：{step,status,current,trace}
      result   —— 成功收尾：{ok,extracted,qc,saved,trace,background,elapsed_ms}
      error    —— 失败：{message}
      end      —— 流结束（前端据此关闭 EventSource）
    """
    flow = get_flow(type)()
    fid = f"{type}:{flow_id}"  # type 前缀隔离不同流程的存储/断点
    ctx: dict = {"order_id": "A12345", "flow_id": flow_id, "flow_type": type}
    if file_id:
        ctx["file_id"] = file_id

    queue: asyncio.Queue = asyncio.Queue()

    def on_progress(step: str, status: str, trace: list) -> None:
        # 同步回调（run 是 async，put_nowait 在事件循环内安全）
        queue.put_nowait({
            "kind": "progress",
            "step": step,
            "status": status,
            "current": step if status == "start" else None,
            "trace": [dict(t) for t in trace],  # 快照，避免后续修改串扰
        })

    async def run_and_feed() -> None:
        try:
            result = await flow.run(ctx, _store, fid, on_progress=on_progress)
            _last_traces[fid] = result.get("_trace") or []
            queue.put_nowait({
                "kind": "result",
                "ok": True,
                "extracted": result.get("extract"),
                "qc": result.get("qc_score"),
                "saved": result.get("save_report"),
                "trace": result.get("_trace"),
                "background": result.get("_background"),
                "elapsed_ms": result.get("_elapsed_ms"),
            })
        except RuntimeError as e:
            queue.put_nowait({"kind": "error", "message": str(e)})
        finally:
            queue.put_nowait({"kind": "end"})

    async def event_gen():
        task = asyncio.create_task(run_and_feed())
        yield _sse({"kind": "open"})
        while True:
            item = await queue.get()
            yield _sse(item)
            if item.get("kind") == "end":
                break
        await task  # 确保后台运行任务已收尾

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",  # 关掉 nginx 缓冲，确保实时
            "Connection": "keep-alive",
        },
    )
