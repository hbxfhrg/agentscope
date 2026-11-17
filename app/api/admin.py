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

from common import code_stamp, models, retention, runtime, settings, task_db, task_repo, tenants
from common.result import fail_envelope, ok_envelope

router = APIRouter()

#: ``/api/admin/tasks?tenant=`` 的保留值：查「后台/未登记」那一档（tenant_id 为 NULL）。
#: 租户 ID 一律是 ``tn_`` + 16 位十六进制，撞不上这个词，所以不用另开一个参数。
_UNASSIGNED = "unassigned"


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


class TenantCreateBody(BaseModel):
    name: str = Field(min_length=1, max_length=64, description="租户名（调用方公司/项目）")
    contact: str = Field(default="", max_length=128, description="对接人")
    note: str = Field(default="", max_length=255, description="备注")


class TenantPatchBody(BaseModel):
    """没带的字段保持原样；传空串是「清空」，是明确意图。"""
    name: Optional[str] = Field(default=None, max_length=64)
    contact: Optional[str] = Field(default=None, max_length=128)
    note: Optional[str] = Field(default=None, max_length=255)
    status: Optional[str] = Field(default=None,
                                  description="enabled=启用 / disabled=停用（钥匙立刻认不出）")


class ModelCreateBody(BaseModel):
    name: str = Field(min_length=1, max_length=64,
                      description="发给网关的模型名，登记后不可改（它就是主键）")
    label: str = Field(default="", max_length=64, description="中文名，下拉里显示")
    purpose: str = Field(default="text", description="text=文本 / vision=视觉")
    thinking: str = Field(default="auto",
                          description="认不认 enable_thinking：auto=按模型族判 / on=认 / off=不认")
    note: str = Field(default="", max_length=255, description="备注（实测代价、适用场景）")


class ModelPatchBody(BaseModel):
    """没带的字段保持原样；传空串是「清空」。名字不在这里 —— 它不可改。"""
    label: Optional[str] = Field(default=None, max_length=64)
    purpose: Optional[str] = Field(default=None, description="text / vision")
    thinking: Optional[str] = Field(default=None, description="auto / on / off")
    note: Optional[str] = Field(default=None, max_length=255)
    status: Optional[str] = Field(default=None,
                                  description="enabled / disabled（停用只挪出下拉推荐位，不改在跑的档位）")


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
    # 「这一格的值是模型名」由后端判，前端不再抄一遍 `键名以 MODEL 结尾` 那条规则。
    # ASR 那两档不标：它们打的是另一个端点、能力由 asr.PROVIDERS 声明，混进这份候选
    # 只会让人选出一个文本模型名去转写录音。
    llm_models = set(models.model_setting_keys()) - {
        k for k, spec in settings.SPEC.items() if spec.get("group") == "ASR"}
    items = [{**it, "is_model": it["key"] in llm_models} for it in settings.list_all()]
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
def _utc_iso(v) -> str | None:
    return v.isoformat(timespec="seconds") + "Z" if v else None


def _range_from_dates(created_from: str | None,
                      created_to: str | None) -> dict[str, Any]:
    """裸日期 → UTC naive 区间（左闭右开）；读不出来或反了报 ``ValueError``。

    换算只在 ``task_db.when_to_utc`` 做，接口层不许自己猜时区。抽出来给任务列表和租户
    账目共用：门户和后台选同一天却查出两个行数，是最难自证的那种错。
    """
    bounds: dict[str, Any] = {}
    for name, raw, is_end in (("created_from", created_from, False),
                              ("created_to", created_to, True)):
        if not (raw or "").strip():
            continue
        try:
            bounds[name] = task_db.when_to_utc(raw, end=is_end)
        except ValueError as exc:
            raise ValueError(f"{name} 读不出来：{exc}") from exc
    if (bounds.get("created_from") and bounds.get("created_to")
            and bounds["created_from"] >= bounds["created_to"]):
        # 区间反了查出来是空，页面看着像「那天没任务」—— 当场拒，不给空列表这种假象
        raise ValueError("起止日期反了：起始日在截止日之后")
    return bounds


@router.get("/api/admin/tasks")
async def admin_tasks(
    type: str | None = None,
    status: str | None = None,
    callback_status: str | None = None,
    keyword: str | None = None,
    tenant: str | None = Query(
        default=None, description="按调用方筛：租户 ID，或 unassigned=后台/未登记"),
    created_from: str | None = Query(
        default=None, description="起始日期（含当天）：YYYY-MM-DD"),
    created_to: str | None = Query(
        default=None, description="截止日期（含当天）：YYYY-MM-DD，展开成次日 00:00 右开"),
    limit: int = 50,
    offset: int = 0,
) -> dict:
    """后台列表：状态/类型/回调状态/关键词/调用方/起止日期筛选 + 分页 + 总数。

    ``tenant`` 收租户 ID，或 ``unassigned`` —— 后者是「后台自己跑的 + 历史上没记归属」
    那一档，214 条老任务全在这里。

    日期换算成 UTC 区间后**回显**在 ``range`` 里，连服务自己的时区偏移一起给：库里的
    时间是 UTC naive，裸日期按服务本地时区展开，服务和浏览器不在同一个时区时（跨区
    部署、容器里跑 TZ=UTC）这一天会整体错开几个钟头 —— 页面看得见，就不会出现「明明
    跑过却查不到」。要跨时区精确查，把偏移写进来即可：``2026-11-04T00:00+08:00``。
    """
    try:
        bounds = _range_from_dates(created_from, created_to)
    except ValueError as exc:
        return fail_envelope(str(exc))
    rows, total = await task_repo.search_tasks(
        flow_type=type, status=status, callback_status=callback_status,
        keyword=keyword,
        # 「unassigned」这个词不能当成 tenant_id 传下去：那样两个条件是矛盾的
        # （= 'unassigned' AND IS NULL），谁都查不到
        tenant_id=None if not tenant or tenant == _UNASSIGNED else tenant,
        no_tenant=tenant == _UNASSIGNED,
        limit=limit, offset=offset, **bounds)
    from api.tasks import _brief

    items = [_brief(r) for r in rows]
    # 「谁调的」在列表上是一列名字：名字整批从租户缓存取一次，不在每行查一次库
    names = await tenants.name_map()
    for it in items:
        tid = it.get("tenant_id")
        it["tenant_name"] = names.get(tid) if tid else None
    return ok_envelope({"total": total, "limit": min(max(1, limit), 200),
                        "offset": max(0, offset),
                        "items": items,
                        "range": {
                            "service_offset_minutes": task_db.service_offset_minutes(),
                            # 库里那一列是 UTC naive，这里给的就是比它用的那两条边
                            "created_from": _utc_iso(bounds.get("created_from")),
                            "created_to": _utc_iso(bounds.get("created_to")),
                        }}, valuetype="json")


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


@router.delete("/api/admin/tasks/{task_id}", dependencies=[Depends(require_admin)])
async def delete_task(task_id: str) -> dict:
    """单条删除：把这一条任务连步骤正文和事件行一起抹掉（P1「数据可删除」的单条入口）。

    为什么窗口清理不够用：``POST /api/admin/cleanup`` 只有「按时间扫一批」这一个形状，
    判据是 ``finished_at`` 在保留窗之外。而合规请求是点状的 —— 个人行使删除权、宏视误推
    了一条测试设备号、某条抓图后来证明是内部演练，三种要的都是「就这一条没有」。拿窗口
    清理去答这种问题，要么等满 30 天，要么为了删一条把窗口调短、连带删掉别人要的 500 条。

    只碰终态，判据在 ``task_repo.purge_task`` 里和窗口清理同源；非终态回一句「先取消」，
    不在这里另写一套状态判断。``usage_*``/``callback_*`` 是主表列，跟着这一行走 ——
    这一条花过的钱也从用量账上消失，所以返回体把三类行数如实给出，不写「删除成功」这种
    看不出删了什么的句子。
    """
    out = await task_repo.purge_task(task_id)
    if out is None:
        raise HTTPException(status_code=404, detail=f"任务不存在: {task_id}")
    if not out.get("ok"):
        return fail_envelope(out.get("reason") or "不可删除")
    return ok_envelope({**out, "note":
                        "步骤正文与事件行一并删除；这一条的 token 记账随主表行一起消失，"
                        "用量报表里那一格会跟着变小"}, valuetype="json")


# ---------------------------------------------------------------------------
# 租户与密钥
# ---------------------------------------------------------------------------
def _tenant_view(rec: dict, usage: dict) -> dict:
    """租户行 + 这一家的账：时间统一成带 Z 的 ISO，和 admin_tasks 那一屏同一口径。

    账的那半直接复用门户的 ``_usage_view``，不在这里再拼一遍：``usage_by_tenant`` 里的
    ``flows`` 是 ``{流程: 条数}``，页面要的是 ``[{flow_type, name, tasks}]``。两边各写一份
    的话后台这屏发的是字典、前端按数组读，「调用条数 1」和「还没调过」能同时摆在同一行上
    （2026-11-06 走查就是这么撞见的），而且名字那列还得靠 ``_flow_label`` 现取。
    """
    from api.tenant import _usage_view  # 函数内导入：tenant 那边也 import 了本模块的 _range_from_dates

    return {
        **{k: v for k, v in rec.items() if k != "usage"},
        "created_at": _utc_iso(rec["created_at"]),
        "updated_at": _utc_iso(rec["updated_at"]),
        "disabled_at": _utc_iso(rec["disabled_at"]),
        "last_used_at": _utc_iso(rec["last_used_at"]),
        "usage": _usage_view(usage),
    }


@router.get("/api/admin/tenants")
async def list_tenants(
    created_from: str | None = Query(default=None, description="账目的起始日 YYYY-MM-DD"),
    created_to: str | None = Query(default=None, description="账目的截止日 YYYY-MM-DD"),
) -> dict:
    """租户列表 + 每家的调用账（条数/成功率/耗时/步骤字节），外加「后台/未登记」一档。

    只读，所以不要 ``X-Admin-Token``（和 ``/api/admin/tasks`` 同一口径）：这一屏不给
    密钥明文，``key_hint`` 只是前 11 个字符，认不出是谁的钥匙，也不足以调用任何接口。
    """
    try:
        bounds = _range_from_dates(created_from, created_to)
    except ValueError as exc:
        return fail_envelope(str(exc))
    rows = await tenants.list_tenants()
    book = await tenants.usage_by_tenant(**bounds)
    # 停用的租户没有任务行时 book 里根本没有它这一格；补个空账，列表上才是齐的
    items = [_tenant_view(r, book.get(r["tenant_id"]) or tenants.empty_usage())
             for r in rows]
    unassigned = book.get("") or tenants.empty_usage()
    from api.tenant import _usage_view

    return ok_envelope({
        "items": items,
        "total": len(items),
        "unassigned": {**_usage_view(unassigned),
                       "label": "后台/未登记",
                       # 条数由 unassigned.tasks 现算，页面那一格直接读它；文案里再写死一个
                       # 数字，下一次入库就成了第二份事实（而且立刻是错的那一份）。
                       "note": "走全局 API_KEY 的任务、以及「归属」上线之前的老任务都在这一档："
                               "那些行当时真的没记归属，补不出来"},
        "range": {"created_from": _utc_iso(bounds.get("created_from")),
                  "created_to": _utc_iso(bounds.get("created_to"))},
        "key_shape": f"{tenants.KEY_PREFIX} + {tenants.KEY_HEX_CHARS} 位十六进制",
    }, valuetype="json")


@router.post("/api/admin/tenants", dependencies=[Depends(require_admin)])
async def create_tenant(body: TenantCreateBody) -> dict:
    """登记一家租户并发钥匙。**明文只在这一次返回**，库里存的是 SHA-256。

    所以这一屏没有「查看密钥」按钮可言：关了就得轮换重发。对接文档里的 key 由调用方
    自己保存，后台只留 ``key_hint`` 前缀用于认人。
    """
    try:
        rec, plaintext = await tenants.create(
            body.name, contact=body.contact, note=body.note, created_by="admin")
    except tenants.TenantError as e:
        return fail_envelope(str(e))
    return ok_envelope({
        **_tenant_view(rec, tenants.empty_usage()),
        "api_key": plaintext,
        "once": True,
        "usage_note": ("用量目前只有条数/成功率/执行耗时/步骤字节；token 与钱还没进这一屏"
                       "（flow_tasks 上没有可用量列，也没有价目表）"),
    }, valuetype="json")


@router.patch("/api/admin/tenants/{tenant_id}", dependencies=[Depends(require_admin)])
async def patch_tenant(tenant_id: str, body: TenantPatchBody) -> dict:
    """改名 / 对接人 / 备注 / 启停用。停用不等于删行：老任务的归属还要查得到名字。"""
    changed = body.model_dump(exclude_unset=True)
    if not changed:
        return fail_envelope("没说要改什么：name / contact / note / status 至少给一个")
    status = changed.pop("status", None)
    try:
        if changed:
            rec = await tenants.update_info(tenant_id, **changed)
        else:
            rec = await tenants.get(tenant_id)
            if rec is None:
                raise tenants.TenantError(f"没有这家租户：{tenant_id}")
        if status is not None:
            rec = await tenants.set_status(tenant_id, status)
    except tenants.TenantError as e:
        return fail_envelope(str(e))
    return ok_envelope(_tenant_view(rec, await tenants.usage_for(rec["tenant_id"])),
                       valuetype="json")


@router.post("/api/admin/tenants/{tenant_id}/rotate_key",
             dependencies=[Depends(require_admin)])
async def rotate_tenant_key(tenant_id: str) -> dict:
    """换钥匙，旧钥匙当场认不出（本进程立刻，跨进程最迟 5 秒 —— 缓存 TTL）。

    没有「同时给两把」的过渡期：调用方要在贴出新 key 之后再重启它那边的配置，否则旧
    key 已经失效、新 key 还没换上，中间那批请求会全 401。
    """
    try:
        rec, plaintext = await tenants.rotate_key(tenant_id)
    except tenants.TenantError as e:
        return fail_envelope(str(e))
    return ok_envelope({
        **_tenant_view(rec, await tenants.usage_for(rec["tenant_id"])),
        "api_key": plaintext,
        "once": True,
        "warning": "旧钥匙已经失效，正在用旧钥匙的调用方会立刻开始 401",
    }, valuetype="json")


# ---------------------------------------------------------------------------
# 大模型清单
# ---------------------------------------------------------------------------
def _model_view(row: dict) -> dict:
    """时间统一成带 Z 的 ISO，和租户/任务那两屏同一口径。"""
    return {
        **row,
        "created_at": _utc_iso(row.get("created_at")),
        "updated_at": _utc_iso(row.get("updated_at")),
        "disabled_at": _utc_iso(row.get("disabled_at")),
        "purpose_label": models.PURPOSE_LABEL.get(row.get("purpose"), "待确认"),
        "thinking_label": models.THINKING_LABEL.get(row.get("thinking"), ""),
    }


@router.get("/api/admin/models")
async def list_models() -> dict:
    """清单那一屏：登记过的行 + 现在在用但还没登记的名字，每行带「谁正在用它」。

    只读，所以不要 ``X-Admin-Token``（和 ``/api/admin/tenants`` 同一口径）：这一屏
    没有凭证明文，模型钥匙在「配置项 → 模型调用」那一格，只写不读。
    """
    await settings.load()
    rows = await models.board()
    items = [_model_view(r) for r in rows]
    registered = sum(1 for r in items if r["registered"])
    return ok_envelope({
        "items": items,
        "total": len(items),
        "registered": registered,
        "unregistered": len(items) - registered,
        "purposes": [{"key": k, "label": v} for k, v in models.PURPOSE_LABEL.items()],
        "thinking_choices": [{"key": k, "label": v} for k, v in models.THINKING_LABEL.items()],
        "note": "清单是候选，不是闸门：档位里存的仍是模型名字符串，停用或删行都不会改变"
                "已经在跑的调用。删之前先看「谁正在用」那一列 —— 代码兜底那一层也算引用，"
                "删掉登记行也拦不住兜底照发它。",
    }, valuetype="json")


@router.post("/api/admin/models", dependencies=[Depends(require_admin)])
async def create_model(body: ModelCreateBody) -> dict:
    """登记一个模型名。名字就是发给网关的那个字符串，登记后不可改。"""
    try:
        row = await models.create(
            body.name, label=body.label, purpose=body.purpose,
            thinking=body.thinking, note=body.note, created_by="admin")
    except models.ModelError as e:
        return fail_envelope(str(e))
    refs = (await models.references_all()).get(row["name"], [])
    return ok_envelope({**_model_view(row), "registered": True, "refs": refs},
                       valuetype="json")


@router.patch("/api/admin/models/{name}", dependencies=[Depends(require_admin)])
async def patch_model(name: str, body: ModelPatchBody) -> dict:
    """改中文名 / 用途 / 思考能力声明 / 备注 / 启停用。

    能力声明那一格是真会改行为的：写成 off，这个模型的调用就不再下发
    ``enable_thinking``；写回 auto 则退回模型族判（``qwen[3-9]``）。本进程当场生效，跨进程最迟 5 秒。
    """
    changed = body.model_dump(exclude_unset=True)
    if not changed:
        return fail_envelope("没说要改什么：label / purpose / thinking / note / status 至少给一个")
    status = changed.pop("status", None)
    try:
        if changed:
            row = await models.update(name, **changed)
        else:
            row = next((r for r in await models.list_models() if r["name"] == name), None)
            if row is None:
                raise models.ModelError(f"「{name}」还没登记")
        if status is not None:
            row = await models.set_status(name, status)
    except models.ModelError as e:
        return fail_envelope(str(e))
    refs = (await models.references_all()).get(name, [])
    return ok_envelope({**_model_view(row), "registered": True, "refs": refs},
                       valuetype="json")


@router.delete("/api/admin/models/{name}", dependencies=[Depends(require_admin)])
async def delete_model(name: str, force: bool = Query(default=False)) -> dict:
    """删一行登记。有引用时先拒并把引用摆出来，``force=true`` 才真删。

    两道而不是一道：界面上先按引用数做二次确认，接口这边再拦一次 —— 确认框弹出之后
    别人可能刚把某个档位指过来，只信前端那一次快照就等于让人盲删。
    """
    refs = (await models.references_all()).get(name, [])
    if refs and not force:
        where = "；".join(r["where"] for r in refs)
        return fail_envelope(
            f"「{name}」还有 {len(refs)} 处正在用：{where}。"
            f"删登记行不会改这些档位（它们存的是名字字符串），确认要删就带 force=true")
    try:
        await models.remove(name)
    except models.ModelError as e:
        return fail_envelope(str(e))
    return ok_envelope({"name": name, "deleted": True, "refs_at_delete": refs},
                       valuetype="json")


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
