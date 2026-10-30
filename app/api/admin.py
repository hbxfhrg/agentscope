"""后台管理接口：设置中心、概览、任务检索、回调重投、保留窗口清理。

挂载方式沿用 ``api/__init__.py`` 的自动发现 —— 本文件里的 ``router`` 会被自动包进
带 ``verify_api_key`` 的父路由，所以这些接口**先要过 API Key，再要过管理口令**。

管理口令为什么和 API Key 分开：API Key 是「服务对服务」的凭证，前端 ``api.js`` 里那个
值任何人都能从打包产物里翻出来；它挡得住外网乱调，挡不住拿到 key 的人改配置。所以
写类接口一律再要一个 ``X-Admin-Token``，由 ``/api/admin/login`` 用后台口令换发。

口令本身只存 PBKDF2 哈希（``flow_settings.ADMIN_PASSCODE``），不可回读；token 是无状态
HMAC（``admin.<过期时间戳>.<签名>``），签名密钥优先取 API_KEY，没配 API_KEY 才退到口令
哈希 —— 也就是说正常运行（配了 API_KEY）下改口令不会把已登录会话踢掉，改 API_KEY 才会；
没配 API_KEY 的开发模式下，改口令等于换钥匙，要重新登录。
"""
from __future__ import annotations

import time
from typing import Any, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, Field

from common import code_stamp, retention, runtime, settings, task_db, task_repo
from common.result import fail_envelope, ok_envelope

router = APIRouter()


# ---------------------------------------------------------------------------
# 请求模型
# ---------------------------------------------------------------------------
class LoginBody(BaseModel):
    passcode: str = Field(description="后台口令")


class SettingsBody(BaseModel):
    values: dict[str, Any] = Field(default_factory=dict,
                                   description="{配置键: 新值}；空串=恢复默认")


class ResetBody(BaseModel):
    keys: list[str] = Field(default_factory=list)


class PasscodeBody(BaseModel):
    old: Optional[str] = Field(default=None, description="已设过口令时必填")
    new: str = Field(min_length=6, description="新口令，至少 6 位")


class CleanupBody(BaseModel):
    dry_run: bool = Field(default=True, description="只算影响面，不真删")


# ---------------------------------------------------------------------------
# 管理口令这一层门
# ---------------------------------------------------------------------------
def _token_ok(token: str) -> bool:
    return settings.verify_token(token or "", settings.token_secret()) is not None


async def require_admin(
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
    admin_token: str | None = Query(default=None),
) -> None:
    """写类接口的第二道门。API Key 已经在父路由上验过了。"""
    if not _token_ok(x_admin_token or admin_token or ""):
        raise HTTPException(
            status_code=401,
            detail="需要后台登录（先 POST /api/admin/login 换取 X-Admin-Token）",
        )


@router.post("/api/admin/login")
async def login(body: LoginBody) -> dict:
    """口令换 token。首次使用（库里还没有口令）时不认任何口令，请先调 set_passcode。"""
    await settings.load()
    stored = settings.passcode_hash()
    if not stored:
        return fail_envelope(
            "后台口令尚未设置：请先到设置页设一个（POST /api/admin/passcode）")
    if not settings.verify_passcode(stored, body.passcode):
        raise HTTPException(status_code=401, detail="口令不正确")
    ttl = int(settings.get_int("SESSION_TTL_SECS"))
    exp = int(time.time()) + ttl
    return ok_envelope({
        "token": settings.sign_token(f"admin.{exp}", settings.token_secret()),
        "expires_at": exp,
        "ttl_secs": ttl,
    }, valuetype="json")


@router.get("/api/admin/session")
async def session_info() -> dict:
    """当前是否已登录、口令是否已设置 —— 前端据此决定停在登录页还是设置引导页。"""
    await settings.load()
    return ok_envelope({"passcode_set": bool(settings.passcode_hash())},
                       valuetype="json")


@router.post("/api/admin/passcode")
async def set_passcode(
    body: PasscodeBody,
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
) -> dict:
    """设置/修改后台口令。

    库里还没有口令时（首次引导）只靠 API Key 保护 —— 此时既没有口令可验，也不可能存在
    合法 token，硬要 require_admin 会死锁。设过之后，必须「带对原口令」或「已登录」
    二选一，否则拿到 API Key 的人就能把自己提上来。
    """
    await settings.load()
    stored = settings.passcode_hash()
    if stored and not settings.verify_passcode(stored, body.old or ""):
        if not _token_ok(x_admin_token or ""):
            return fail_envelope("原口令不正确（或未登录），拒绝修改")
    await settings.set_passcode(body.new, updated_by="admin")
    ttl = int(settings.get_int("SESSION_TTL_SECS"))
    exp = int(time.time()) + ttl
    # 设完顺手发个 token：省掉「设口令 → 又没登录 → 还要再登一次」的绕路
    return ok_envelope({
        "ok": True,
        "bootstrap": not stored,
        "token": settings.sign_token(f"admin.{exp}", settings.token_secret()),
        "expires_at": exp,
    }, valuetype="json")


# ---------------------------------------------------------------------------
# 设置中心
# ---------------------------------------------------------------------------
@router.get("/api/admin/settings")
async def list_settings() -> dict:
    """所有配置项：当前生效值、来源（db/env/default）、是否热生效。密钥只给掩码。"""
    await settings.load()
    items = settings.list_all()
    groups: dict[str, list] = {}
    for it in items:
        groups.setdefault(it["group"], []).append(it)
    pending_restart = [
        it["key"] for it in items
        if not it["hot"] and it["source"] == "db"
    ]
    return ok_envelope({
        "items": items,
        "groups": list(groups.keys()),
        "by_group": groups,
        "pending_restart": pending_restart,
        "dialect": task_db.dialect_name(),
    }, valuetype="json")


@router.put("/api/admin/settings", dependencies=[Depends(require_admin)])
async def update_settings(body: SettingsBody) -> dict:
    """批量改。任何一项校验不过就整批不写（避免改了一半、系统处在混合配置下）。"""
    try:
        written = await settings.set_many(
            {k: ("" if v is None else str(v)) for k, v in body.values.items()})
    except settings.SpecError as e:
        return fail_envelope(str(e))
    cold = [k for k in written if not settings.SPEC[k]["hot"]]
    return ok_envelope({
        "written": written,
        "needs_restart": cold,
        "note": ("这些项要重启进程才生效：" + "、".join(cold)) if cold else "全部热生效",
    }, valuetype="json")


@router.post("/api/admin/settings/reset", dependencies=[Depends(require_admin)])
async def reset_settings(body: ResetBody) -> dict:
    """删掉 DB 覆盖，让配置项回落到 env / 代码默认值。"""
    n = await settings.reset(body.keys)
    return ok_envelope({"reset": n, "keys": body.keys}, valuetype="json")


# ---------------------------------------------------------------------------
# 概览与运行时
# ---------------------------------------------------------------------------
@router.get("/api/admin/overview")
async def overview() -> dict:
    """一屏看清：任务分布、待人工确认、回调积压、存储占用、保留窗口影响面。"""
    counts = await task_repo.count_by_status()
    rt = runtime.get_runtime()
    stats = await retention.stats()
    plan = await retention.plan()
    awaiting, _ = await task_repo.search_tasks(status=task_db.AWAITING, limit=5)
    stuck, _ = await task_repo.search_tasks(status=task_db.RUNNING, limit=5)
    cb_failed, cb_total = 0, 0
    async with task_db.session() as s:
        from sqlalchemy import func, select

        cb_rows = (await s.execute(
            select(task_repo.FlowTaskRow.callback_status, func.count())
            .group_by(task_repo.FlowTaskRow.callback_status)
        )).all()
        cb_total = int(sum(int(n) for _, n in cb_rows))
        cb_failed = int(next((int(n) for st, n in cb_rows
                              if st == task_repo.CALLBACK_FAILED), 0))
    return ok_envelope({
        "task_counts": counts,
        "awaiting_sample": [
            {"task_id": r.task_id, "flow_type": r.flow_type,
             "biz_key": r.biz_key, "suspend_step": r.suspend_step} for r in awaiting
        ],
        "running_sample": [
            {"task_id": r.task_id, "flow_type": r.flow_type,
             "processing_node": r.processing_node,
             "lease_expires_at": r.lease_expires_at.isoformat(timespec="seconds")
             if r.lease_expires_at else None} for r in stuck
        ],
        "callbacks": {"total": cb_total, "failed": cb_failed},
        "runtime": rt.status() if rt else None,
        "storage": stats,
        "retention": {"windows": plan["windows"], "will_delete": {
            "events_rows": plan["events_rows"], "steps_rows": plan["steps_rows"],
            "tasks": plan["tasks"], "freed_bytes_est": plan["freed_bytes_est"],
            # 删任务会连带删掉的子表行数：不给的话页面只能显示 0，看着像「没影响」
            "task_steps": plan["task_steps"], "task_events": plan["task_events"]}},
    }, valuetype="json")


# ---------------------------------------------------------------------------
# 任务检索
# ---------------------------------------------------------------------------
@router.get("/api/admin/tasks")
async def admin_tasks(
    type: str | None = None,
    status: str | None = None,
    callback_status: str | None = None,
    keyword: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict:
    """后台列表：状态/类型/回调状态/关键词筛选 + 分页 + 总数。"""
    rows, total = await task_repo.search_tasks(
        flow_type=type, status=status, callback_status=callback_status,
        keyword=keyword, limit=limit, offset=offset)
    from api.tasks import _brief

    return ok_envelope({"total": total, "limit": min(max(1, limit), 200),
                        "offset": max(0, offset),
                        "items": [_brief(r) for r in rows]}, valuetype="json")


@router.post("/api/admin/tasks/{task_id}/replay_callback",
             dependencies=[Depends(require_admin)])
async def replay_callback(task_id: str) -> dict:
    """手动重投回调：把 outbox 清回 pending，投递器下一轮就会再发一次。"""
    out = await task_repo.reset_callback(task_id)
    if out is None:
        raise HTTPException(status_code=404, detail=f"任务不存在: {task_id}")
    if not out.get("ok"):
        return fail_envelope(out.get("reason") or "不可重投")
    return ok_envelope(out, valuetype="json")


# ---------------------------------------------------------------------------
# 保留窗口 / 清理
# ---------------------------------------------------------------------------
@router.post("/api/admin/cleanup", dependencies=[Depends(require_admin)])
async def cleanup(body: CleanupBody) -> dict:
    """按保留窗口清理。先 dry_run 看影响面，再真删。"""
    if body.dry_run:
        plan = await retention.plan()
        return ok_envelope({"dry_run": True, **plan}, valuetype="json")
    before = await retention.stats()
    deleted = await retention.apply()
    after = await retention.stats()
    return ok_envelope({
        "dry_run": False, "deleted": deleted,
        "before": before, "after": after,
        "note": "步骤正文清掉后，老任务的全文端点会返回 unavailable，不报错",
    }, valuetype="json")


@router.get("/api/admin/cleanup/plan")
async def cleanup_plan() -> dict:
    """只读的影响面预估，给「清理」页进来先亮个数用。"""
    await settings.load()
    return ok_envelope(await retention.plan(), valuetype="json")


# ---------------------------------------------------------------------------
# 自检：配置到底吃的是哪一份
# ---------------------------------------------------------------------------
@router.get("/api/admin/health")
async def health() -> dict:
    """把「读到的值」原样摊开，排查「页面上改了但行为没变」这类问题用。"""
    await settings.load(force=True)
    return ok_envelope({
        "settings_source": {k: settings.raw_value(k)[1] for k in sorted(settings.SPEC)},
        "override_rows": len(settings.current_overrides()),
        "runtime": runtime.get_runtime().status() if runtime.get_runtime() else None,
        "dialect": task_db.dialect_name(),
        "db": task_db._masked_url(task_db.db_url()),
        "passcode_set": bool(settings.passcode_hash()),
        "callback_max_attempts": settings.get_int("CALLBACK_MAX_ATTEMPTS"),
        # 入口在 Windows 上不开 reload，所以「改了 .py」不等于「服务在跑新代码」。
        # 指纹在这里出来，探针和排查的人一比就知道差的是哪一块（详见 common/code_stamp.py）。
        "code": code_stamp.loaded(),
    }, valuetype="json")
