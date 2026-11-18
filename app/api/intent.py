"""AI 值守 - 自然语言意图理解接口（用户配置链路入口，文档 3.3.2）。

架构：接口调流程 —— 本接口把用户输入登记成 alarm_config **任务**，由 worker 池
执行，接口只等结果（`common/flow_runner`）。看板跑的是同一张 flow_tasks 表，
所以「API 里挂起的配置」和「看板上待确认的流程」是同一份状态。

status 映射（文档 3.3.2.2 A/B/C + 保存）：
    clarify          任务挂起于 clarify_scope / clarify_time（事件、场景、区域、时间没说清）
                                          -> 返回问题 + 候选等回答
    pending_confirm  任务挂起于 confirm_save（配置完整）  -> 返回复述文案等确认
    saved            任务完成                            -> 返回最终配置
    unsupported      任务失败                            -> 返回引导文案
    running          同步等待超时，任务仍在跑            -> 返回 task_id 供轮询

``unsupported`` 里其实混着两回事，用 ``data.code`` 分：``null`` 是这句需求本身超出能力
边界（该引导），非 ``null`` 是这次调用真出事了（文档 §5.4.4.5 的七类之一，该按码兜底）。
加这一格而不是新加一个 status，是因为 APP 侧已经按这四个 status 画流程了，多一个值
等于让每条客户端都要重新分支。
会话状态不再放进程内存（原来是一个 dict，重启即丢、多实例不共享），
改为 session_id -> 任务行 直接查库。
"""
import time
import uuid
from typing import Optional

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from common import alarm_core as core
from common import error_codes as ec
from common import task_db, task_repo
from common.flow_runner import FlowTimeout, run_flow
from common.result import ok_envelope

from ._auth import tenant_id_of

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
async def ai_intent(request: Request, req: IntentRequest) -> dict:
    start = time.time()
    # 归属按请求携带的密钥记，body 里没有这个字段，也不许有
    who = tenant_id_of(request)
    sid = req.session_id or uuid.uuid4().hex[:12]
    sess = await task_repo.latest_by_session(sid, _CONFIG_FLOW, tenant_id=who)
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
            wait_secs=req.wait_secs, session_id=sid, tenant_id=who,
        )
    except FlowTimeout as e:
        return ok_envelope({
            "session_id": sid, "status": "running", "task_id": e.task_id,
            "reply": "正在理解你的告警需求，稍后可用 task_id 查询结果。",
            "config": core.draft_default(), "clarify": None, "confirm_text": None,
            "elapsed_ms": int((time.time() - start) * 1000),
        }, valuetype="json")
    except RuntimeError as e:
        # 「超出能力边界」那句是模型给的业务文案，不带码；带 CODE 前缀的是这次调用坏了
        code, reply = ec.split(_strip_engine_prefix(str(e)))
        return ok_envelope({
            "session_id": sid, "status": "unsupported", "code": code,
            "reply": reply,
            "config": core.draft_default(), "clarify": None, "confirm_text": None,
            "elapsed_ms": int((time.time() - start) * 1000),
        }, valuetype="json")

    elapsed = int((time.time() - start) * 1000)
    if result.get("_suspended"):
        step_name = result.get("_suspend_step")
        reason = result.get("_suspend_reason") or ""
        if step_name != "confirm_save":
            # 两处澄清（歧义、时间）都是「问一句、等一句回答」，报文形状同一份：
            # 按步骤名挑的话，加一类追问就要在这里多补一个 elif，前端也得多认一个名字。
            # 草稿取最后一步算出来的那份 —— 歧义那一问的点选/回答已经改过它了。
            draft = ((result.get("clarify_time") or {}).get("draft")
                     or (result.get("clarify_scope") or {}).get("draft")
                     or (result.get("understand") or {}).get("draft")
                     or core.draft_default())
            payload = {
                "status": "clarify", "reply": reason,
                "config": core.with_cross_day(draft),
                "clarify": {"question": reason,
                            "options": result.get("_suspend_options") or []},
                "confirm_text": None,
            }
        else:  # confirm_save
            cfg = (result.get("clarify_time") or {}).get("draft") or core.draft_default()
            text = core.confirm_text(cfg)
            payload = {
                "status": "pending_confirm", "reply": text,
                "config": core.with_cross_day(cfg),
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
        "config": core.with_cross_day(final.get("config")), "clarify": None,
        "confirm_text": final.get("confirm_text"),
        "elapsed_ms": elapsed,
    }, valuetype="json")
