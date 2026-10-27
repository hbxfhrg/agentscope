"""AI 值守 - 自然语言意图理解接口（用户配置链路入口，文档 3.3.2）。

架构：接口调流程 —— 本接口把用户输入登记成 alarm_config **任务**，由 worker 池
执行，接口只等结果（`common/flow_runner`）。看板跑的是同一张 flow_tasks 表，
所以「API 里挂起的配置」和「看板上待确认的流程」是同一份状态。

status 映射（文档 3.3.2.2 A/B/C + 保存）：
    clarify          任务挂起于 clarify_time（缺时间等）  -> 返回问题等回答
    pending_confirm  任务挂起于 confirm_save（配置完整）  -> 返回复述文案等确认
    saved            任务完成                            -> 返回最终配置
    unsupported      任务失败（能力边界外/无法理解）      -> 返回引导文案
    running          同步等待超时，任务仍在跑            -> 返回 task_id 供轮询
会话状态不再放进程内存（原来是一个 dict，重启即丢、多实例不共享），
改为 session_id -> 任务行 直接查库。
"""
import time
import uuid
from typing import Optional

from fastapi import APIRouter
from pydantic import BaseModel, Field

from common import alarm_core as core
from common import task_db, task_repo
from common.flow_runner import FlowTimeout, run_flow
from common.result import ok_envelope

router = APIRouter()

_CONFIG_FLOW = "alarm_config"


class IntentRequest(BaseModel):
    message: str = Field(description="用户自然语言输入")
    session_id: Optional[str] = None
    action: Optional[str] = Field(default=None, description="confirm=确认保存")
    wait_secs: float = Field(default=60, ge=1, le=120,
                             description="同步等待秒数，超时返回 running + task_id")


def _strip_engine_prefix(msg: str) -> str:
    """引擎失败信息形如 "步骤[understand]重试 1 次仍失败: <业务原因>"，取业务原因。"""
    return msg.split("仍失败: ", 1)[1] if "仍失败: " in msg else msg


@router.post("/api/ai/intent")
async def ai_intent(req: IntentRequest) -> dict:
    start = time.time()
    sid = req.session_id or uuid.uuid4().hex[:12]
    sess = await task_repo.latest_by_session(sid, _CONFIG_FLOW)
    resume = sess is not None and sess.status == task_db.AWAITING
    key = sess.biz_key if sess is not None else f"intent:{sid}"

    is_confirm = req.action == "confirm" or req.message.strip() in core.CONFIRM_WORDS
    decision = req.message if resume else None
    if resume and is_confirm:
        decision = "确认"

    try:
        result = await run_flow(
            _CONFIG_FLOW, {"text": req.message}, key,
            resume=resume, decision=decision,
            wait_secs=req.wait_secs, session_id=sid,
        )
    except FlowTimeout as e:
        return ok_envelope({
            "session_id": sid, "status": "running", "task_id": e.task_id,
            "reply": "正在理解你的告警需求，稍后可用 task_id 查询结果。",
            "config": core.draft_default(), "clarify": None, "confirm_text": None,
            "elapsed_ms": int((time.time() - start) * 1000),
        }, valuetype="json")
    except RuntimeError as e:
        return ok_envelope({
            "session_id": sid, "status": "unsupported",
            "reply": _strip_engine_prefix(str(e)),
            "config": core.draft_default(), "clarify": None, "confirm_text": None,
            "elapsed_ms": int((time.time() - start) * 1000),
        }, valuetype="json")

    elapsed = int((time.time() - start) * 1000)
    if result.get("_suspended"):
        step_name = result.get("_suspend_step")
        reason = result.get("_suspend_reason") or ""
        if step_name == "clarify_time":
            payload = {
                "status": "clarify", "reply": reason,
                "config": (result.get("understand") or {}).get("draft")
                          or core.draft_default(),
                "clarify": {"question": reason, "options": result.get("_suspend_options") or []},
                "confirm_text": None,
            }
        else:  # confirm_save
            cfg = (result.get("clarify_time") or {}).get("draft") or core.draft_default()
            text = core.confirm_text(cfg)
            payload = {
                "status": "pending_confirm", "reply": text, "config": cfg,
                "clarify": None, "confirm_text": text,
            }
        return ok_envelope({
            "session_id": sid, "task_id": result.get("_fid"),
            "elapsed_ms": elapsed, **payload,
        }, valuetype="json")

    final = result.get("confirm_save") or {}
    return ok_envelope({
        "session_id": sid, "task_id": result.get("_fid"), "status": "saved",
        "reply": "已保存你的告警配置。",
        "config": final.get("config"), "clarify": None,
        "confirm_text": final.get("confirm_text"),
        "elapsed_ms": elapsed,
    }, valuetype="json")
