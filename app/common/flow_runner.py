"""流程同步调用器 —— 给「必须拿结果」的老接口用的兼容层。

实现已经改成和看板同一条路：**登记任务 → worker 池执行 → 轮询终态**，
本函数只等，不跑。所以：

* 调用方进程重启，任务照样在 worker 里跑完（结果在 DB 里）；
* 并发受 worker 池上限约束，不会被一波请求打爆模型；
* 看板（/api/flow/stream）与接口（/api/ai/*）跑的是同一张 flow_tasks 表，
  断点、进度、结果天然互通。

返回值仍是「引擎 ctx 形状」的 dict：各步骤输出按步骤名取，元信息
``_fid`` / ``_suspended`` / ``_suspend_step`` / ``_trace`` / ``_usage`` 见 flows/engine.py。
新代码请直接用 /api/ai/tasks（提交即返回 + 回调），别再走这个同步壳。
"""
from typing import Any
from uuid import uuid4

from common import (error_codes, flow_store, outward, result_refs, runtime, step_view,
                    task_db, task_repo)
from flows import get_flow


class FlowTimeout(RuntimeError):
    """同步等待超时：任务仍在跑，用返回的 task_id 继续查 / 等回调。"""

    def __init__(self, task_id: str, waited: float) -> None:
        super().__init__(f"任务 {task_id} 未在 {waited:.0f}s 内结束（仍在执行中）")
        self.task_id = task_id


class FlowFailed(RuntimeError):
    """任务落到 failed 终态。

    带上行上的用量：三遍回灌都没答上来的那一条，钱是三遍真花出去的，同步回执只回一句
    「解析不出来」的话，宏视对账就对不上这一条为什么有消耗。仍然是 RuntimeError 的子类，
    老调用方那句 ``except RuntimeError`` 的行为不变。

    也带上已经跑完的那几步的正文（``ctx``）：「这句做不到」那一屏要给可点的近似说法，
    而那一步是**带着失败出去**的 —— 只回一句错误文本的话，结构化那份没人读得到
    （11-30 宏视确认的那次接口变更）。没传就是空 dict，读侧按「没有就不给」处理。
    """

    def __init__(self, error: str, usage: dict, ctx: dict | None = None) -> None:
        super().__init__(error)
        self.usage = usage
        self.ctx = ctx or {}


async def run_flow(
    ftype: str,
    ctx: dict,
    fid: str | None = None,
    *,
    resume: bool = False,
    decision: str | None = None,
    wait_secs: float = 120.0,
    callback_url: str | None = None,
    session_id: str | None = None,
    dedupe_key: str | None = None,
    tenant_id: str | None = None,
) -> dict:
    """提交并等待流程到终态/挂起点，返回结果 ctx。

    resume=True 时按 ``fid``（= biz_key）找回那条挂起的任务，把 ``decision``
    注入 ctx["__decision__"] 后续跑；步骤失败仍抛 RuntimeError，保持老调用方的
    错误语义（``_strip_engine_prefix`` 那套不用改）。
    """
    get_flow(ftype)  # 未知流程直接 404（HTTPException，与原行为一致）
    await runtime.ensure_runtime()

    key = fid or f"{ftype}:{uuid4().hex[:10]}"
    row = None
    if resume:
        row = await task_repo.get_by_biz_key(ftype, key)
        if row is None:
            raise RuntimeError(f"没有可续跑的流程: {key}")
        extra = {k: ctx.get(k) for k in ("interface",) if ctx.get(k) is not None}
        row = await task_repo.requeue(row.task_id, decision=decision,
                                      input_extra=extra or None) or row
    else:
        inflight = await task_repo.get_by_biz_key(ftype, key)
        if inflight is not None and inflight.status in task_db.ACTIVE:
            row = inflight  # 同一条流程还在跑/挂起：直接接上，不重复起
        else:
            row, _ = await task_repo.submit(
                ftype, input=ctx, biz_key=key, callback_url=callback_url,
                session_id=session_id, dedupe_key=dedupe_key, tenant_id=tenant_id,
            )

    finished = await runtime.await_terminal(
        row.task_id, timeout=wait_secs, also_stop_on_awaiting=True
    )
    if finished is None:
        raise RuntimeError(f"流程任务丢失: {row.task_id}")
    if finished.status not in task_db.TERMINAL and finished.status != task_db.AWAITING:
        raise FlowTimeout(row.task_id, wait_secs)
    return await _to_ctx_dict(finished, key)


async def suspended_steps(task_id: str) -> dict[str, Any]:
    """挂起中任务的 ``{步骤名: 输出}``（公开入口）。

    业务口取回「等人」那一屏时要按同一份函数现算 ``note`` 与出路那几条
    （见 :func:`api.intent._note` / :func:`api.intent._guided_alternatives`）——
    那些函数吃的就是这个 ctx 形状，不该为了拿它去复制一遍拼装逻辑。
    """
    return await _suspended_steps(task_id)


async def _suspended_steps(task_id: str) -> dict[str, Any]:
    """挂起中的任务：把步骤表拼回 ctx 形状（``步骤名 -> 输出``），与终态读法一致。"""
    data = await flow_store.get_store().snapshot(task_id)
    return {k: step_view.unwrap(v)
            for k, v in data.items() if not flow_store.is_engine_internal(k)}


async def _to_ctx_dict(row: Any, key: str) -> dict:
    """任务行 → 引擎 ctx 形状（保持老调用方读法不变）。"""
    # 大正文在主表里只是引用，老调用方读的是 ctx["步骤名"]["字段"]，这里换回全文
    result = await result_refs.expand(row.result or {}, row.task_id)
    out: dict[str, Any] = dict(result.get("steps") or {})
    # 「这句做不到」现在记 succeeded（status 只说跑没跑成，业务结论由 code 说，见
    # ``error_codes.BUSINESS_CODES``），可它照样没有 ``result`` 正文 —— 那格只有
    # ``finish_succeeded`` 才写。所以这一刀判据不能停在 status 上，要跟着码走，
    # 否则同步接口读到的 ctx 是空的，11-30 那 1~3 个可点的近似说法就又没了。
    business = error_codes.is_business_conclusion(row.error)
    if not out and (row.status in (task_db.AWAITING, task_db.FAILED) or business):
        # 主表那格 ``result`` 只有 ``finish_succeeded`` 才写 —— 挂起和失败两种终态都只有
        # 步骤表里有正文。不补这一刀，``/api/ai/intent`` 在 clarify / pending_confirm 两态
        # 读到的就是空 ctx（回给调用方永远是「一份空配置 + 你希望设置为：全天」），而失败
        # 那一态读不到 ctx 就没有「这句做不到」那 1~3 个可点的近似说法（11-30 那一格）。
        out = await _suspended_steps(row.task_id)
    out["_fid"] = row.task_id
    out["_biz_key"] = key
    out["_status"] = row.status
    out["_trace"] = row.trace or []
    out["_background"] = result.get("background") or []
    out["_elapsed_ms"] = result.get("elapsed_ms")
    # 这一条任务真烧掉的 token 账（收尾时已落进 flow_tasks 那四列，和终态同一条 UPDATE，
    # 所以读到终态就读到账）。同步回执从这里取，省掉「跑完再回表查一次」的那一趟往返。
    out["_usage"] = outward.usage_of(row)
    out["_attempt"] = row.attempt
    if row.status == task_db.AWAITING:
        out["_suspended"] = True
        out["_suspend_step"] = row.suspend_step
        out["_suspend_index"] = row.suspend_index
        # 挂起原因/候选项存在那条 awaiting 事件里（DB 里没有单独的列）
        events = await task_repo.read_events(row.task_id, after=0, limit=1000)
        for e in reversed(events):
            if e.status == "awaiting":
                data = e.data or {}
                out["_suspend_reason"] = data.get("reason") or ""
                out["_suspend_reason_display"] = data.get("reason_display") or ""
                out["_suspend_options"] = data.get("options")
                break
        else:
            out["_suspend_reason"] = ""
            out["_suspend_reason_display"] = ""
            out["_suspend_options"] = None
    elif row.status == task_db.FAILED or (
            row.status == task_db.SUCCEEDED and business):
        # 业务结论（做不到 / 没听清）落的是 succeeded，但调用方要的那一格是「这句为什么没设上」
        # 加可点替代 —— 那条路一直是 FlowFailed 分支。这里按码判，不按 status 判：
        # status 说跑没跑成，code 说业务答不答应，两格各管一件事（12-08 定案）。
        raise FlowFailed(row.error or "流程执行失败", out["_usage"], out)
    return out
