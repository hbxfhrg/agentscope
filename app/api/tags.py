"""POST /api/ai/tags —— 标签提取与总结（业务流程 ``tag_extract`` 的专用入口）。

和 ``/api/ai/intent`` 的区别只在默认姿态：这条流程要跑 6 组维度 + 7 个总结共 13 次
模型调用，动辄一两分钟，把执行塞进 HTTP 请求里等于让调用方挂着一个必然超时的连接。
所以这里默认「提交即返回」（``wait_secs=0``），拿 task_id 去 ``/api/ai/tasks/{id}``
轮询或挂回调；确实想一次拿到结果，把 ``wait_secs`` 调大即可，超时不报错、
照样返回 task_id。

返回信封（``ok_envelope``）里的 ``data``：
    status   queued / running / done / failed
    task_id  任务号，任何时候都有
    tags     done 时的最终结果：detailed_extraction(21 项) + summary_tags(7 项)。
             只给这两块 —— 生效提示词指纹、每组每标签的 token 与模型档、程序改动记账
             那些诊断（``quality``）留在任务步骤表里，编排台的「步骤全文」看得到
             （见 :mod:`common.outward`）
    result_url / tags_url  直接可取的地址
"""
from typing import Optional

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from common import outward, runtime, task_repo
from common.flow_runner import FlowTimeout, run_flow
from common.result import ok_envelope
from flows import get_flow

from ._auth import tenant_id_of

router = APIRouter()

_FLOW_KEY = "tag_extract"


class TagsRequest(BaseModel):
    text: str = Field(description="整段销售对话文本（含「客户：」「员工：」这类说话人标签最好）")
    wait_secs: float = Field(default=0.0, ge=0, le=300,
                             description="同步等待秒数；0 = 提交即返回，超时也返回 task_id")
    biz_key: Optional[str] = Field(default=None, description="业务键：同一条对话重复提交会接上同一个任务")
    dedupe_key: Optional[str] = Field(default=None, description="幂等键（数据库级去重）")
    session_id: Optional[str] = None
    callback_url: Optional[str] = Field(default=None, description="跑完回调这个地址（HMAC 签名）")
    params: Optional[dict[str, str]] = Field(
        default=None,
        description="本次覆盖的流程预设变量（如 {\"品牌名\": \"腾势D9\"}）；没传的键用参数页上的预设值",
    )


def _queued(row, note: str = "") -> dict:
    return ok_envelope({
        "status": "queued",
        "task_id": row.task_id,
        "reply": note or "任务已登记，worker 会按顺序执行；用 task_id 查询结果或等回调。",
        "result_url": f"/api/ai/tasks/{row.task_id}",
        "tags_url": f"/api/ai/tasks/{row.task_id}/result",
    }, valuetype="json")


def _input_of(req: TagsRequest) -> dict:
    """任务入参。没传 ``params`` 就不带这个键 —— 传了空字典 worker 也会当成「没覆盖」
    （预设照用），但那样任务行里会多一个永远为空的字段，查历史时看不出「这次到底传没传」。"""
    ctx: dict = {"text": req.text}
    if req.params:
        ctx["params"] = req.params
    return ctx


@router.post("/api/ai/tags")
async def ai_tags(request: Request, req: TagsRequest) -> dict:
    get_flow(_FLOW_KEY)  # 流程没注册直接 404，和 /api/flow/dag 的行为一致
    await runtime.ensure_runtime()
    # 归属按请求携带的密钥记，body 里没有这个字段，也不许有
    who = tenant_id_of(request)

    if req.wait_secs <= 0:
        key = req.biz_key or f"tags:{req.dedupe_key or ''}".rstrip(":")
        row, _ = await task_repo.submit(
            _FLOW_KEY, input=_input_of(req), biz_key=key or None,
            dedupe_key=req.dedupe_key, session_id=req.session_id,
            callback_url=req.callback_url, tenant_id=who,
        )
        return _queued(row)

    try:
        result = await run_flow(
            _FLOW_KEY, _input_of(req), req.biz_key,
            wait_secs=req.wait_secs, callback_url=req.callback_url,
            session_id=req.session_id, dedupe_key=req.dedupe_key, tenant_id=who,
        )
    except FlowTimeout as e:
        return ok_envelope({
            "status": "running", "task_id": e.task_id,
            "reply": f"已等 {int(req.wait_secs)} 秒还没跑完（13 次模型调用），"
                     "任务仍在执行，用 task_id 继续查。",
            "result_url": f"/api/ai/tasks/{e.task_id}",
        }, valuetype="json")
    except RuntimeError as e:
        return ok_envelope({
            "status": "failed", "task_id": None,
            "reply": _strip_engine_prefix(str(e)),
        }, valuetype="json")

    final = result.get("assemble_result") or {}
    # 「这一步跑了什么」和「客户该收到什么」是两件事：reply 那句要报补齐了几项、生成了
    # 几个标签，得读 quality；quality 本身不进 tags —— 由流程的 output 声明挑字段。
    quality = final.get("quality") or {}
    filled = quality.get("checklist", {}).get("filled_missing") or []
    tags = outward.from_ctx(_FLOW_KEY, result)
    return ok_envelope({
        "status": "done",
        "task_id": result.get("_fid"),
        "reply": (f"21 个维度全部落位（其中 {len(filled)} 项按「未提及」补齐），"
                  f"7 个总结标签生成 {quality.get('summaries', {}).get('generated', 0)} 个。"
                  if tags else "流程跑完但没有结果，请看任务详情。"),
        "tags": tags,
        "elapsed_ms": result.get("_elapsed_ms"),
    }, valuetype="json")


def _strip_engine_prefix(msg: str) -> str:
    """引擎失败信息形如 "步骤[receive_dialogue]重试 1 次仍失败: <业务原因>"，取业务原因。"""
    return msg.split("仍失败: ", 1)[1] if "仍失败: " in msg else msg
