# -*- coding: utf-8 -*-
"""租户自助门户的接口：这一家是谁、调了哪些方法、消耗多少、任务到哪一步。

为什么要另开一个前缀，而不是让门户直接用 ``/api/ai/tasks``
----------------------------------------------------------
``/api/ai/tasks/{id}`` 那份是**任务档案** —— 状态、trace、每步预览，给后台排障用的，
字段是按「我们自己人看得懂」排的。门户要的是**合同面**：一条任务给一条结论，不给中间
步骤正文。结果直接复用 :func:`common.outward.public_result`，和回调体里那份是同一个
算法，两边不会漂（见 :mod:`common.outward` 为什么把 quality/token/指纹收在后台）。

隔离是怎么保证的
----------------
- ``tenant_id`` 只从 ``request.state.tenant`` 来：门户上那是「你们那家的登录账号登进来之后
  所属的那一家」（会话行里的 ``tenant_id``，见 ``api/_auth.py``），机器调用则是请求携带的
  ``qk-`` 密钥认出的那一家。这一层每个查询都把它钉成过滤条件，页面上没有任何参数能改成
  「看别人」。
- 越权的 ``task_id`` 回 **404** 而不是 403：403 等于替别人确认「这个 ID 确实存在」，
  任务 ID 是 uuid，猜到就撞上一句能区分存在与否的话，等于送一个探测oracle。
- 走全局 ``API_KEY`` 的请求在这一层是 **403**，并说明原因。「这一家有多少量」这个
  问题对后台自己的钥匙没有答案，给一份看着像答案的空表比拒掉更容易误判。

为什么门户看不到中间步骤
------------------------
步骤正文里有生效提示词指纹、每组每标签的 token 与模型档、原始对话整段回显（实测单步
55,773 字）。那些是排障和算钱的依据，属于后台；客户核的是自己那份取值。要查中间过程，
由后台在运维中心开同一任务的档案（``#/ops``），门户这一侧不提供入口。
"""
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Query, Request

from common import task_db, task_repo, tenants
from common.result import fail_envelope, ok_envelope
from flows import FLOW_REGISTRY

router = APIRouter()


def _require_tenant(request: Request) -> dict:
    rec = getattr(request.state, "tenant", None)
    if rec is None:
        raise HTTPException(
            status_code=403,
            detail="这一屏要「这一家」的身份：门户请用你们自己的登录名和密码进来"
                   "（POST /api/admin/login），机器调用才带 X-API-Key: qk-…；"
                   "后台自己的 API_KEY 没有「哪家」这个概念，任务档案请到运维中心看。",
        )
    return rec


def _business_error(msg: str | None) -> str | None:
    """把引擎那句「步骤[x]重试 N 次仍失败: …」收成业务原因（同直调接口的口径）。

    步骤名是我们自己编排台里的东西，跟着错误一起发给客户，客户只会照抄那句来问「x 是
    什么」——而且这一步的提示词长什么样也就顺带暴露了。
    """
    if not msg:
        return None
    return msg.split("仍失败: ", 1)[1] if "仍失败: " in msg else msg


def _flow_label(flow_type: str) -> str:
    meta = FLOW_REGISTRY.get(flow_type) or {}
    return meta.get("name") or flow_type


def _usage_view(usage: dict) -> dict:
    """账目格子 + 「调的哪个方法」那一列的名字。"""
    from api.tasks import _iso

    flows = [{"flow_type": k, "name": _flow_label(k), "tasks": n}
             for k, n in sorted(usage["flows"].items(), key=lambda kv: -kv[1])]
    return {
        "tasks": usage["tasks"],
        "succeeded": usage["succeeded"],
        "failed": usage["failed"],
        # 一条任务都没跑完时是 None，页面显示「尚无终态」；显示成 0% 会被读成全失败
        "success_rate": usage["success_rate"],
        "duration_ms": usage["duration_ms"],
        "step_rows": usage["step_rows"],
        "step_raw_bytes": usage["step_raw_bytes"],
        "step_stored_bytes": usage["step_stored_bytes"],
        "tokens_prompt": usage["tokens_prompt"],
        "tokens_completion": usage["tokens_completion"],
        "tokens_cached": usage["tokens_cached"],
        "llm_calls": usage["llm_calls"],
        "flows": flows,
        "last_created_at": _iso(usage["last_created_at"]),
    }


def _bounds(created_from: Optional[str], created_to: Optional[str]) -> dict[str, Any]:
    """裸日期 → UTC naive 区间（左闭右开）。口径和后台任务列表共用同一条函数。"""
    from api.admin import _range_from_dates

    return _range_from_dates(created_from, created_to)


# ---------------------------------------------------------------------------
# 我是谁 + 我的账
# ---------------------------------------------------------------------------
@router.get("/api/tenant/me")
async def tenant_me(request: Request) -> dict:
    """门户进来第一屏要的那一份：身份 + 全部时间的账 + 这把钥匙的形态。

    明文密钥不在这里 —— 库裡只有 SHA-256，连后台都读不回来；页面上给的是 ``key_hint``
    前缀，够认领「这是我那把」，不够调用。
    """
    rec = _require_tenant(request)
    from api.tasks import _iso

    # 谁在看这一屏：门户改成账号密码进来之后，页头顶上要能说得出登录名（客户拿它去对
    # 「我们这边是谁在用」）。走 ``qk-`` 密钥的机器调用没有名字，那一格留空。
    session = getattr(request.state, "admin_session", None) or {}
    usage = await tenants.usage_for(rec["tenant_id"])
    return ok_envelope({
        "tenant_id": rec["tenant_id"],
        "name": rec["name"],
        "status": rec["status"],
        "login_name": session.get("username", ""),
        "key_hint": rec["key_hint"],
        "contact": rec["contact"],
        "note": rec["note"],
        "created_at": _iso(rec["created_at"]),
        "last_used_at": _iso(rec["last_used_at"]),
        "usage": _usage_view(usage),
        "usage_means": ("「消耗」给的是条数、成功率、执行耗时合计、模型调用次数与输入/输出"
                        "token（含缓存命中的那部分）、步骤正文的字节数。钱还没进这一屏："
                        "token 换成本要一张价目表，今天没有，就不在这里编一个数"),
    }, valuetype="json")


@router.get("/api/tenant/usage")
async def tenant_usage(
    request: Request,
    created_from: str | None = Query(default=None, description="起始日期 YYYY-MM-DD（含当天）"),
    created_to: str | None = Query(default=None, description="截止日期 YYYY-MM-DD（含当天）"),
) -> dict:
    """按时间段的账。区间不填就是全部。

    按天统计没做：门户这一屏要说的是「这家这个月调了多少、成了多少、慢不慢」，逐日曲线
    要的是运营口径（哪家在爬坡），那是后台的报表，不是客户自查看板。
    """
    rec = _require_tenant(request)
    try:
        bounds = _bounds(created_from, created_to)
    except ValueError as exc:
        return fail_envelope(f"日期读不出来：{exc}")
    usage = await tenants.usage_for(rec["tenant_id"], **bounds)
    return ok_envelope({
        "range": {k: (v.isoformat(timespec="seconds") + "Z") if v else None
                  for k, v in bounds.items()},
        "usage": _usage_view(usage),
    }, valuetype="json")


# ---------------------------------------------------------------------------
# 我的任务
# ---------------------------------------------------------------------------
def _task_brief(row) -> dict:
    from api.tasks import _elapsed, _iso

    return {
        "task_id": row.task_id,
        "flow_type": row.flow_type,
        "flow_name": _flow_label(row.flow_type),
        "biz_key": row.biz_key,
        "status": row.status,
        "created_at": _iso(row.created_at),
        "finished_at": _iso(row.finished_at),
        "elapsed_ms": _elapsed(row),
        "error": _business_error(row.error),
        "callback_status": row.callback_status,
    }


@router.get("/api/tenant/tasks")
async def tenant_tasks(
    request: Request,
    type: str | None = Query(default=None, description="流程类型，即调的哪个方法"),
    status: str | None = None,
    created_from: str | None = Query(default=None, description="起始日期 YYYY-MM-DD"),
    created_to: str | None = Query(default=None, description="截止日期 YYYY-MM-DD"),
    limit: int = Query(default=50, le=1_000_000),
    offset: int = Query(default=0, ge=0, le=1_000_000),
) -> dict:
    """这一家的任务列表（后台档案那份在 ``/api/admin/tasks``）。

    这里没有 ``keyword``：搜的是自己的 task_id/biz_key，量级是「一家几千条」，门户上要
    搜索的场景是「我手上这个 ID 跑到哪了」，那个直接开详情更快。真要给，得先确认加上
    LIKE 之后 ``ix_tenant_created`` 还能不能守住扫描行数。
    """
    rec = _require_tenant(request)
    try:
        bounds = _bounds(created_from, created_to)
    except ValueError as exc:
        return fail_envelope(f"日期读不出来：{exc}")
    rows, total = await task_repo.search_tasks(
        flow_type=type, status=status, tenant_id=rec["tenant_id"],
        limit=limit, offset=offset, **bounds)
    counts = await task_repo.count_by_status(tenant_id=rec["tenant_id"])
    return ok_envelope({
        "total": total, "limit": min(max(1, limit), 200), "offset": max(0, offset),
        "items": [_task_brief(r) for r in rows],
        # 键名和 /api/ai/tasks 那份保持一致：门户和后台的列表是同一件事的两面，字段不该两套话
        "counts": counts,
    }, valuetype="json")


@router.get("/api/tenant/tasks/{task_id}")
async def tenant_task(request: Request, task_id: str) -> dict:
    """一条任务的结论。正文只有 ``result``（流程声明的那几个字段），没有步骤。"""
    rec = _require_tenant(request)
    row = await task_repo.get(task_id)
    if row is None or row.tenant_id != rec["tenant_id"]:
        raise HTTPException(status_code=404, detail=f"任务不存在: {task_id}")
    from common import outward

    result = await outward.public_result(row)
    body = {**_task_brief(row), "result": result}
    if row.status == task_db.SUCCEEDED and not result:
        # 跑成了却是空的，只可能是这一步的正文没在了（保留策略清掉、或那次跑的代码里
        # 还没这个节点）。不写这一句，调用方只能把空结果当成「业务上没提取到」。
        body["note"] = ("这一步的正文已不在步骤表里（多半被保留策略清掉了），"
                       "要结果请重新提交一条任务")
    return ok_envelope(body, valuetype="json")
