"""后台管理接口：设置中心、概览、任务检索、回调重投、保留窗口清理。

挂载方式沿用 ``api/__init__.py`` 的自动发现 —— 本文件里的 ``router`` 会被自动包进
带 ``verify_api_key`` 的父路由，所以这些接口**先要过第一道门，再要过管理会话**。

登录为什么要和 API Key 分开：API Key 是「服务对服务」的凭证，谁拿到它谁就能调业务
接口；它挡得住外网乱调，挡不住拿着 key 的人改配置。所以写类接口一律再要一次登录，
由 ``/api/admin/login`` 用**登录名 + 密码**换发。

密码本身只存 PBKDF2 哈希（``flow_login_accounts.passcode_hash``，超管和各家账号同一形状、
同一张表），不可回读。登录换来的不是本机自己算得出的一串，而是 ``flow_admin_sessions``
里的一行（见 ``common/admin_sessions.py``）：浏览器拿 HttpOnly cookie，脚本拿响应里那一次
性的 ``token`` 走 ``X-Admin-Token``。于是「谁登着、哪个名字登的」列得出来、某一台能单独
踢掉、某一个人能被停用，换浏览器或换电脑也不再需要本机留着什么秘密 —— 只要账号和密码对。
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Optional

from fastapi.responses import JSONResponse
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from . import _gate as gate
from ._auth import reject_tenant_admin, require_feature, require_superadmin, tenant_of
from common import admin_accounts, admin_sessions, code_stamp, models, retention, selfcheck, runtime, settings, task_db, task_repo, tenant_features, tenants
from common.result import fail_envelope, ok_envelope

router = APIRouter()

#: ``/api/admin/tasks?tenant=`` 的保留值：查「后台/未登记」那一档（tenant_id 为 NULL）。
#: 租户 ID 一律是 ``tn_`` + 16 位十六进制，撞不上这个词，所以不用另开一个参数。
_UNASSIGNED = "unassigned"


# ---------------------------------------------------------------------------
# 请求模型
# ---------------------------------------------------------------------------
class LoginBody(BaseModel):
    username: str = Field(min_length=1, max_length=64,
                          description="登录名。超管和租户管理员都填自己那一个，"
                                      "不区分大小写；由超管在「后台登录账号」或「租户与密钥」里开")
    passcode: str = Field(min_length=1, max_length=128, description="密码")


class SettingsBody(BaseModel):
    values: dict[str, Any] = Field(default_factory=dict,
                                   description="{配置键: 新值}；空串=恢复默认")


class ResetBody(BaseModel):
    keys: list[str] = Field(default_factory=list)


class PasscodeBody(BaseModel):
    old: Optional[str] = Field(default=None, description="已设过密码且没登录时必填")
    new: str = Field(min_length=6, description="新密码，至少 6 位")
    username: Optional[str] = Field(
        default=None, max_length=64,
        description="改哪个超管账号：首次引导时用来定名字；没登录时用来指认旧密码属于谁。"
                    "已登录就不用填 —— 改的永远是自己那一格")


class CleanupBody(BaseModel):
    dry_run: bool = Field(default=True, description="只算影响面，不真删")


class TenantCreateBody(BaseModel):
    name: str = Field(min_length=1, max_length=64, description="租户名（调用方公司/项目）")
    contact: str = Field(default="", max_length=128, description="对接人")
    note: str = Field(default="", max_length=255, description="备注")
    admin_username: str = Field(
        default="", max_length=64,
        description="可选：同时给这家开第一个登录账号的名字。留空时按租户名现取一个，"
                    "后面再加第二个、第三个在「租户与密钥」那一屏点「加登录名」")
    admin_passcode: str = Field(default="", max_length=64,
                                description="配套密码（≥6 位，只写不读；忘了只能重置）")


class TenantPatchBody(BaseModel):
    """没带的字段保持原样；传空串是「清空」，是明确意图。"""
    name: Optional[str] = Field(default=None, max_length=64)
    contact: Optional[str] = Field(default=None, max_length=128)
    note: Optional[str] = Field(default=None, max_length=255)
    capabilities: Optional[str] = Field(
        default=None, max_length=255,
        description="已开放的功能位，逗号分隔（如 \"sim\"；空串 = 一格都不开）。"
                    "清单见 GET /api/admin/tenants 的 feature_defs；代码不认识的位会被丢掉")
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
def _is_https(request: Request) -> bool:
    """该不该给 cookie 打 Secure：直连看 scheme，过反代看 ``X-Forwarded-Proto``。

    本地 :8000 是 http，打了 Secure 浏览器就不存 cookie，登录等于没成功；所以这里
    只在真的走 https 时才打 —— 不能写死 False，那是把会话明文留在不安全信道上的默认值。
    """
    forwarded = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip()
    return (forwarded or request.url.scheme) == "https"


def _issue_cookie(response: Response, token: str, max_age: int, *, secure: bool) -> None:
    """把会话号放进 HttpOnly cookie：JS 读不到它，本机也不再留任何凭证。"""
    response.set_cookie(
        key=admin_sessions.COOKIE_NAME, value=token, max_age=max_age, path="/",
        httponly=True, samesite="lax", secure=secure,
    )


async def require_admin(request: Request) -> None:
    """写类接口的第二道门。API Key / 会话在第一道门上已经过一次，这里只认会话。

    认的是 ``flow_admin_sessions`` 里那一行，不再是本机自己算得出的一串 ——
    所以后台列得出「谁登着」，也踢得掉单独一个人。
    """
    if await admin_sessions.verify_request(request) is None:
        raise HTTPException(
            status_code=401,
            detail="需要后台登录（先 POST /api/admin/login 用登录名和密码换会话）",
        )


async def _issue_session(request: Request, response: Response, *,
                         role: str = "admin",
                         tenant_id: str | None = None,
                         username: str = "",
                         account_id: str = "") -> tuple[dict, str]:
    """发一次登录：库里落一行 + 下 cookie，返回 ``(会话视图, 错误说明)``。

    ``flow_admin_sessions`` 是新加的表，DDL 在实例侧跑之前服务不该因为有人登录就 500：
    错误说明非空时接口回一条业务错误，把「先建表」这件事当场说清楚。
    """
    ttl = int(settings.get_int("SESSION_TTL_SECS"))
    token = admin_sessions.new_token()
    try:
        rec = await admin_sessions.create(
            token,
            ua=request.headers.get("user-agent") or "",
            ip=(request.client.host if request.client else "") or "",
            ttl_secs=ttl,
            role=role,
            tenant_id=tenant_id,
            username=username,
            account_id=account_id,
        )
    except Exception as exc:  # noqa: BLE001 - 表缺失/无权限都换成一句能照着办的话
        return {}, (f"后台会话表写不进去（{type(exc).__name__}）："
                    "需要先建出 flow_admin_sessions")
    _issue_cookie(response, token, ttl, secure=_is_https(request))
    return ({"token": token, "ref": rec["ref"],
             "expires_at": int(time.time()) + ttl, "ttl_secs": ttl}), ""


def _presents_api_key(request) -> bool:
    """这次请求有没有带一把能验的全局钥匙（不带或带错都算匿名）。

    只判「有没有过 verify」这一件事，不复制 :mod:`api._auth` 的完整策略：
    租户密钥在这道门本来就被明令拒绝，所以这里也只认全局那把。
    """
    from common import settings

    raw = (request.headers.get("x-api-key") or request.query_params.get("api_key") or "")
    expected = settings.get_str("API_KEY")
    return bool(raw) and bool(expected) and raw == expected


_DUMMY: str = ""


def _dummy_hash() -> str:
    """一串真实的 PBKDF2 哈希，只用来给「登录名查不到」那次补足等量的 CPU 时间。

    第一次用时才算（一次 ~40ms），之后进程内复用。它对应的明文不存在于任何地方，
    比对永远返回 False。
    """
    global _DUMMY
    if not _DUMMY:
        _DUMMY = settings.hash_passcode("qc-不存在-的这一串")
    return _DUMMY


@router.post("/api/admin/login")
async def login(request: Request, response: Response, body: LoginBody) -> dict:
    """登录名 + 密码换一次登录：库里落一行会话，浏览器拿 HttpOnly cookie。

    两种身份一张表：超管和租户管理员都是 ``flow_login_accounts`` 上的一行，登录名全局唯一，
    所以不用先问「登哪家」—— 名字背后是谁、归哪家，账号行自己说。
    首次使用（库里还没有超管账号）时不认任何密码，请先调 ``POST /api/admin/passcode``
    那一步引导（它要带入口密钥，登录这一步不算开账号的口子）。
    """
    await settings.load()
    ip = gate.client_ip(request)
    wait = gate.gate(ip, body.username)
    if wait:
        # 这一句回的是「等多久」而不是「你被拉黑了多久」：锁分两把键，账号级只锁这一个
        # 登录名，IP 级只在散号试（多个不同名字）时才锁整段 —— 说清是暂时的，别让人以为被封死。
        # 上一版这条只挂在超管那条路上，登租户名的失败次数根本不进账 —— 现在两种身份
        # 走同一段代码，限流也就天然覆盖两边了。
        # 这里必须自己构造响应而不是 raise HTTPException：异常处理器会新建一份响应，
        # 中间件与 ``response.headers`` 里塞的 ``Retry-After`` 都会被绕掉（测线撞过一次）。
        return JSONResponse(
            status_code=429,
            headers={"Retry-After": str(wait)},
            content={"detail": f"密码连续失败次数过多，请 {wait} 秒后再试"})

    # 查不到账号、账号停用、密码错回同一句话 —— 分开说就等于对外提供一个
    # 「哪些登录名存在」的枚举口，而限流只放慢试的次数，不消除它。
    # PBKDF2 那 12 万次迭代是 CPU 活（实测单次 37~600ms），放在事件循环里算的话几个人同时
    # 输错就能把整台服务的其它请求一起拖住 —— 挪到线程里去。查行本身要用 DB 会话，连接池
    # 按事件循环分配，不能整段丢线程，所以拆成「await 查行 + to_thread 比对」两步。
    found = await admin_accounts.lookup_for_login(body.username)
    if found is None:
        # 名字查不到也要把哈希比一次：否则「查不到」比「密码错」快几十毫秒，
        # 而延时差本身就是那扇枚举口。拿一串固定假哈希凑等长工作量。
        await asyncio.to_thread(settings.verify_passcode, _dummy_hash(), body.passcode)
        gate.note_failure(ip, body.username)
        raise HTTPException(status_code=401, detail="登录名或密码不正确")
    ok = await asyncio.to_thread(settings.verify_passcode,
                                 found["passcode_hash"], body.passcode)
    if not ok:
        gate.note_failure(ip, body.username)
        raise HTTPException(status_code=401, detail="登录名或密码不正确")
    acct = found

    if acct["role"] == admin_accounts.ROLE_TENANT:
        # 停一家租户要连带停掉这家的登录：账号行自己没表态，但这一家整体不做了。
        row = await tenants.get(acct["tenant_id"])
        if row is None:
            gate.note_failure(ip, body.username)
            raise HTTPException(status_code=401, detail="登录名或密码不正确")
        if str(row.get("status") or "") not in ("", "enabled", "active"):
            gate.note_failure(ip, body.username)
            raise HTTPException(
                status_code=403,
                detail=f"这家租户已停用（{row.get('status')}），登录账号同样登不进来")

    gate.note_success(ip, body.username)
    issued, err = await _issue_session(
        request, response, role=acct["role"],
        tenant_id=acct["tenant_id"] or None,
        username=acct["username"], account_id=acct["account_id"])
    if err:
        return fail_envelope(err)
    # 菜单在登录那一下就要画对。只挂在 /api/admin/session 上的话，
    # 登进来那一屏还得刷新一次才看得到被开放的那一格。
    grant = await _session_grant({"role": acct["role"],
                                  "tenant_id": acct["tenant_id"]})
    issued.update({"role": acct["role"], "tenant_id": acct["tenant_id"],
                   "username": acct["username"], **grant})
    # ``token`` 是这一次登录的凭证本身：浏览器用不到它（cookie 已经带上），
    # 但 curl / 探针 / 脚本没有 cookie 罐，靠它继续走 ``X-Admin-Token``。
    return ok_envelope(issued, valuetype="json")


async def _session_grant(rec: dict | None) -> dict:
    """这次登录能进哪几格菜单，以及改的是哪一家。

    ``features``：超管全给 —— 那些界面本来就是我们的；租户只给这家勾上的位。前端照这份画
    菜单，服务端 ``require_feature`` 读的是同一份注册表，所以不会出现「条上画了、点进去 403」。

    ``tenant_name`` 是给「租户参数」那一屏的：自服务那一口不查租户清单（那是超管那一口，
    租户会话进去就是 403），所以「你现在改的是哪家」只能由会话自己报出来，否则页面上
    只剩一个 ``hongshi`` 这种号。
    """
    from common import tenant_features

    if not rec:
        return {"features": [], "tenant_name": ""}
    if (rec.get("role") or "admin") == "admin":
        return {"features": [dict(v, key=k, enabled=True)
                             for k, v in tenant_features.FEATURES.items()],
                "tenant_name": ""}
    row = await tenants.get(rec.get("tenant_id") or "")
    return {"features": [f for f in tenant_features.views((row or {}).get("capabilities", ""))
                         if f["enabled"]],
            "tenant_name": (row or {}).get("name", "")}


@router.get("/api/admin/session")
async def session_info(request: Request) -> dict:
    """口令是否已设、这次请求带没带有效会话 —— 前端据此决定停在登录页还是引导页。"""
    await settings.load()
    rec = await admin_sessions.verify_request(request)
    # 口令设过没有这一格，只给「已经证明是自己人」的调用方：带对了全局钥匙，
    # 或者手里已有一次有效会话。匿名调用只看得到自己登没登 —— 渗透报告第 10 条
    # 说的就是这一格原先对公网无条件回答「口令已设置/未设置」，等于替扫描器
    # 判断这台机器是不是还没设口令（还没设 = 可以直接去 POST 引导一个）。
    identified = rec is not None or _presents_api_key(request)
    # ``passcode_set`` 问的还是那句「这台机器的后台口令设过没有」，只是出处从
    # flow_settings 那一格换成了「有没有一个能登进来的超管账号」。答案对匿名调用照样
    # 藏着（渗透报告第 10 条），因为「还没设 = 可以直接去引导一个」这件事本身是情报。
    admin_ready = bool(await admin_accounts.list_admins())
    # 这一家能进哪几格控制台。菜单照它画，收权在 require_feature —— 两处读同一份，
    # 不会出现「条上画了、点进去 403」或者反过来。没登进来时两个键都给空值，
    # 前端不必为「匿名」写另一条判据。
    grant = await _session_grant(rec)
    return ok_envelope({
        "passcode_set": admin_ready if identified else None,
        "logged_in": rec is not None,
        "role": (rec or {}).get("role", ""),
        "tenant_id": (rec or {}).get("tenant_id", ""),
        "username": (rec or {}).get("username", ""),
        **grant,
        "ref": (rec or {}).get("ref", ""),
        "expires_at": _utc_iso((rec or {}).get("expires_at")),
    }, valuetype="json")


@router.post("/api/admin/logout")
async def logout(request: Request, response: Response) -> dict:
    """退出：把自己那一行标成已撤销，并把 cookie 抹掉。"""
    raw = admin_sessions.raw_from_request(request)
    n = await admin_sessions.revoke_token(raw) if raw else 0
    response.delete_cookie(key=admin_sessions.COOKIE_NAME, path="/")
    return ok_envelope({"revoked": n}, valuetype="json")


@router.get("/api/admin/sessions", dependencies=[Depends(require_superadmin)])
async def list_sessions(request: Request) -> dict:
    """现在有哪些浏览器/机器登录着后台、分别是哪个登录名，以及哪一行是「我自己」。

    名字这一格是多家多账号之后才有的：只显示角色会把「张三在开会那台」和「李四的笔记本」
    画成同一个人，而踢错人比不踢更难解释。上一版留下的会话行没有记名字，那一格就是空串。
    """
    recs = await admin_sessions.list_active()
    mine = getattr(request.state, "admin_session", None) or {}
    ttl = int(settings.get_int("SESSION_TTL_SECS"))
    return ok_envelope({
        "items": [{
            "ref": r["ref"],
            "ua": r["ua"],
            "ip": r["ip"],
            "username": r.get("username", ""),
            "role": r.get("role", "admin"),
            "tenant_id": r.get("tenant_id", ""),
            "created_at": _utc_iso(r["created_at"]),
            "last_seen_at": _utc_iso(r["last_seen_at"]),
            "expires_at": _utc_iso(r["expires_at"]),
            "current": r["ref"] == mine.get("ref"),
        } for r in recs],
        "total": len(recs),
        "ttl_secs": ttl,
    }, valuetype="json")


@router.delete("/api/admin/sessions/{ref}", dependencies=[Depends(require_superadmin)])
async def revoke_session(ref: str) -> dict:
    """踢掉一台设备：只填那一行的 ``revoked_at``，别人的会话不受影响。"""
    n = await admin_sessions.revoke_ref(ref)
    if not n:
        return fail_envelope(f"没有可撤销的会话（{ref}）：已经退出或编号不对")
    return ok_envelope({"ref": ref, "revoked": n}, valuetype="json")


@router.post("/api/admin/passcode")
async def set_passcode(
    request: Request,
    response: Response,
    body: PasscodeBody,
) -> dict:
    """改**自己**这个超管账号的密码；库里还没有超管账号时（首次引导）用它建出第一个。

    三条路，判据只有一个问题：「你凭什么改」。

    1. 库里还没有超管账号 —— 此时既没有密码可验、也不可能存在合法会话，硬要登录会死锁，
       所以只靠入口密钥（API_KEY）保护。没有它的话，公网任何人都能给自己开一个超管。
       登录名取 ``username``，没填就用 ``admin_accounts.bootstrap_admin_name()``。
    2. 已经登录（会话里有 account_id）—— 改的就是自己这一格，不用报旧密码。
    3. 没登录 —— 必须带对 ``old``（针对 ``username`` 那一格，不填且只有一个超管时用它）。

    上一版这里是「改了全局那一格 = 所有人一起踢」。现在一家有多个登录名、超管也可能有好几个，
    把范围收到**这个账号自己的会话**：张三改密码不该把李四的笔记本踢下线，也不该把客户那边
    正在看门户的人赶走。只有首次引导那一步例外（那时还没有别人）。
    """
    await settings.load()
    admins = await admin_accounts.list_admins()
    current_raw = admin_sessions.raw_from_request(request)
    current = await admin_sessions.verify(current_raw) if current_raw else None
    wanted = admin_accounts.clean_username(body.username or "")

    if not admins:
        if not _presents_api_key(request):
            return fail_envelope(
                "这台后端还没有超管账号。首次设置要带入口密钥（X-API-Key: <API_KEY>）："
                "不设这一道，公网任何人都能给自己开一个超管。")
        uname = wanted or admin_accounts.bootstrap_admin_name()
        try:
            acct = await admin_accounts.create(uname, body.new,
                                               role=admin_accounts.ROLE_ADMIN,
                                               display_name="超级管理员",
                                               created_by="bootstrap")
        except admin_accounts.AccountError as exc:
            return fail_envelope(str(exc))
        kicked = 0
        issued, err = await _issue_session(
            request, response, role=admin_accounts.ROLE_ADMIN,
            username=acct["username"], account_id=acct["account_id"])
        if err:
            return fail_envelope(err)
        issued.update({"ok": True, "bootstrap": True, "revoked_others": kicked,
                       "username": acct["username"], "role": acct["role"],
                       "tenant_id": ""})
        return ok_envelope(issued, valuetype="json")

    target = None
    if current and current.get("account_id"):
        target = await admin_accounts.get(current["account_id"])
        if target is None or target["role"] != admin_accounts.ROLE_ADMIN:
            return fail_envelope(
                "这一格改的是超级管理员账号的密码；租户管理员的密码请找超管在"
                "「租户与密钥」那一屏重置")
    if target is None:
        # 没登录，或登进来的是升级前那批没记 account_id 的老会话：认旧密码。
        uname = wanted or (admins[0]["username"] if len(admins) == 1 else "")
        if not uname:
            return fail_envelope(
                f"这台上有 {len(admins)} 个超级管理员账号，请带上要改哪一个（username）")
        found = await admin_accounts.lookup_for_login(uname)
        if found is None:
            return fail_envelope(f"没有这个超级管理员账号，或它已被停用：{uname}")
        if not await asyncio.to_thread(settings.verify_passcode,
                                       found["passcode_hash"], body.old or ""):
            return fail_envelope("原密码不正确（或未登录），拒绝修改")
        target = found
        kicked = await admin_sessions.revoke_account(target["account_id"])
    else:
        kicked = await admin_sessions.revoke_account(
            target["account_id"], keep_raw=current_raw)
    try:
        await admin_accounts.set_password(target["account_id"], body.new,
                                          updated_by=target["username"])
    except admin_accounts.AccountError as exc:
        return fail_envelope(str(exc))
    if current:
        return ok_envelope({
            "ok": True, "bootstrap": False, "revoked_others": kicked,
            "username": target["username"], "ref": current["ref"],
            "expires_at": _utc_iso(current["expires_at"]),
        }, valuetype="json")
    # 没登录的那两条路（首次引导、只带对原密码）：顺手发一次登录，
    # 省掉「设密码 → 又没登录 → 还要再登一次」的绕路
    issued, err = await _issue_session(
        request, response, role=target["role"], tenant_id=target["tenant_id"] or None,
        username=target["username"], account_id=target["account_id"])
    if err:
        return fail_envelope(err)
    issued.update({"ok": True, "bootstrap": False, "revoked_others": kicked,
                   "username": target["username"], "role": target["role"],
                   "tenant_id": target["tenant_id"]})
    return ok_envelope(issued, valuetype="json")


# ---------------------------------------------------------------------------
# 设置中心
# ---------------------------------------------------------------------------
def _llm_setting_keys() -> set[str]:
    """哪些格的值是「一个模型名」：前端据此摆模型下拉，而不是抄一条键名规则。

    ASR 那两档不标：它们打的是另一个端点、能力由 asr.PROVIDERS 声明，混进这份候选
    只会让人选出一个文本模型名去转写录音。
    """
    return set(models.model_setting_keys()) - {
        k for k, spec in settings.SPEC.items() if spec.get("group") == "ASR"}


@router.get("/api/admin/settings", dependencies=[Depends(reject_tenant_admin)])
async def list_settings() -> dict:
    """所有配置项：当前生效值、来源（db/env/default）、是否热生效。密钥只给掩码。"""
    await settings.load()
    llm_models = _llm_setting_keys()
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


@router.put("/api/admin/settings", dependencies=[Depends(require_superadmin)])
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


@router.post("/api/admin/settings/reset", dependencies=[Depends(require_superadmin)])
async def reset_settings(body: ResetBody) -> dict:
    """删掉 DB 覆盖，让配置项回落到 env / 代码默认值。"""
    n = await settings.reset(body.keys)
    return ok_envelope({"reset": n, "keys": body.keys}, valuetype="json")


# ---------------------------------------------------------------------------
# 租户参数：同一份 SPEC，多一层「这一家」
# ---------------------------------------------------------------------------
async def _tenant_settings_view(tenant_id: str) -> dict:
    """这一家能设的那几格：现在生效的值、是从这家来的还是跟平台的、平台那份是多少。

    只列 ``settings.TENANT_KEYS`` 那 24 格 —— 执行/存储/保留那几组是全进程共用的，
    摆在这一家的页面上等于骗人：改了只影响别人家的排队。
    密钥项照平台侧口径只回掩码，明文写不进这里也读不出去；``platform_value`` 走的是同一个
    ``_entry``，所以「撤掉这一格会落到多少」对密钥类同样只有掩码 —— 租户侧看得见形状，
    看不见我方那把钥匙。
    """
    await settings.load()
    llm_models = _llm_setting_keys()
    items = [{**it, "is_model": it["key"] in llm_models}
             for it in settings.list_scoped(tenant_id)]
    groups: dict[str, list] = {}
    for it in items:
        groups.setdefault(it["group"], []).append(it)
    return ok_envelope({
        "tenant_id": tenant_id,
        "items": items,
        "groups": list(groups.keys()),
        "by_group": groups,
        "overridden": [it["key"] for it in items if it["overridden"]],
        # 这一家改过、但平台侧那格没重启就还不生效的：与平台页同一口径提示
        "pending_restart": [it["key"] for it in items
                            if it["source"] == "tenant" and not it["hot"]],
        "dialect": task_db.dialect_name(),
    }, valuetype="json")


async def _tenant_settings_save(tenant_id: str, values: dict) -> dict:
    """批量改这一家的覆盖。判据吃同一份 SPEC：形态、范围、只读键全一样。

    留空 = 撤掉这一格、回落到平台值（与设置中心「恢复默认」同一语义），所以这里只有
    一个写口，不再另发一个 reset。名单外的键整批拒（不是 silently 丢掉）—— 半写状态
    最难查：客户看到 5 格里 4 格变了、1 格没变，界面却不报错。
    """
    try:
        written = await settings.set_many_tenant(
            tenant_id, {k: ("" if v is None else str(v)) for k, v in values.items()})
    except settings.SpecError as e:
        return fail_envelope(str(e))
    cold = [k for k in written if not settings.SPEC[k]["hot"]]
    return ok_envelope({
        "written": written,
        "needs_restart": cold,
        "note": ("这些项要重启进程才生效：" + "、".join(cold)) if cold else "全部热生效",
    }, valuetype="json")


def _self_tenant_id(request: Request) -> str:
    """会话里那一家。说不出自己属于哪一家的人，不许用 self 这一口。

    ``require_feature`` 只管「租户会话有没有勾上这一位」，超管会话和机器钥匙是直接放行的，
    所以这里补掉另外两种人：超管没有「自己那一家」，该用按号那一口；``qk-`` 机器钥匙早在
    ``_deny_internal`` 就被 ``/api/admin`` 前缀挡在外面，这里再认一次来源，不靠那一条兜底。
    """
    if getattr(request.state, "tenant_source", "") != "session":
        raise HTTPException(
            status_code=403,
            detail="这一口改的是「登录进来的那一家」；超管请按号用 "
                   "/api/admin/tenants/{tenant_id}/settings，机器钥匙不进后台口")
    tid = (tenant_of(request) or {}).get("tenant_id") or ""
    if not tid:
        raise HTTPException(status_code=403,
                            detail="这个登录账号没有归属的租户，改不了任何一家的参数")
    return tid


@router.get("/api/admin/tenants/{tenant_id}/settings",
            dependencies=[Depends(require_superadmin)])
async def list_tenant_settings(tenant_id: str) -> dict:
    """按号点某一家（超管那一屏：下拉选谁就配谁，一家一份）。"""
    if await tenants.get(tenant_id) is None:
        return fail_envelope(f"没有这家租户：{tenant_id}")
    return await _tenant_settings_view(tenant_id)


@router.put("/api/admin/tenants/{tenant_id}/settings",
            dependencies=[Depends(require_superadmin)])
async def update_tenant_settings(tenant_id: str, body: SettingsBody) -> dict:
    if await tenants.get(tenant_id) is None:
        return fail_envelope(f"没有这家租户：{tenant_id}")
    return await _tenant_settings_save(tenant_id, body.values)


@router.get("/api/admin/tenant/self/settings",
            dependencies=[Depends(require_feature("tenantcfg"))])
async def my_tenant_settings(request: Request) -> dict:
    """租户账号读自己那一家的参数 —— 与上面两口同一份判据、同一份回参形状。

    为什么不把按号那两口的超管门放宽成「或这一家自己」：这一口的号**来自会话**，
    调用方说不出别人的号，也就点不到别人的格子。按号那一版要多证明一句「这个号就是你」，
    漏掉那一句就是跨家读写 —— 11-22 那条跨家读的教训还在这儿摆着。
    """
    return await _tenant_settings_view(_self_tenant_id(request))


@router.put("/api/admin/tenant/self/settings",
            dependencies=[Depends(require_feature("tenantcfg"))])
async def update_my_tenant_settings(request: Request, body: SettingsBody) -> dict:
    """租户自己保存：名单还是那 24 格，判据还是那份 SPEC，只是号由会话定。"""
    return await _tenant_settings_save(_self_tenant_id(request), body.values)


@router.get("/api/admin/tenant/self/models",
            dependencies=[Depends(require_feature("tenantcfg"))])
async def my_tenant_models(request: Request) -> dict:
    """租户那一屏的模型候选：行还是那些行，但「登记没登记」这一列对他们没有意义。

    为什么不复用 ``/api/flow/config/models``：那条挂 ``reject_tenant_admin``，租户会话打它是
    403，界面就把「清单没读到：Request failed with status code 403」摊在每一格模型框底下
    （12-01 走查实测，一个组 7 格里 5 格中招）。而台账里那两种行对超管是两句话 ——
    「还没登记，去『设置 → 大模型』补一行」——租户看不见那一屏，说给他只是噪音，
    所以这里统一当成候选。在用未登记的名字也留着：新环境一行都没登记时，
    候选至少要包含平台现在真在跑的那几个名字，否则这一屏的下拉里只剩「自己填」。
    停用的行同样留着（带 status）：某家正吃着一个停用档时剔掉它，框会显示成留空。
    """
    _self_tenant_id(request)  # 同一道门：必须是「登进来的那一家」，超管与机器钥匙不进
    from common import models

    items = [{**{k: r.get(k) for k in
                 ("name", "label", "purpose_label", "thinking_label", "status")},
              "registered": True}   # 共用件按这一格决定要不要写「未登记」，这里恒为真
             for r in await models.choices()]
    return ok_envelope({"items": items}, valuetype="json")


# ---------------------------------------------------------------------------
# 概览与运行时
# ---------------------------------------------------------------------------
@router.get("/api/admin/overview")
async def overview(request: Request) -> dict:
    """一屏看清：任务分布、待人工确认、回调积压、存储占用、保留窗口影响面。

    租户管理员走的是同一口但**只看自己那家**：计数、样本、回调都按 ``tenant_id`` 过滤，
    而存储占用、保留窗口影响面、运行时状态这三块整台机器的数字直接不给 ——
    「这家占了多少字节」和「整台库多大」是两个问题，后者会把别家的量暴露成自己的分母。
    """
    rec = await admin_sessions.verify_request(request) or {}
    scoped = (rec.get("role") or "admin") == "tenant"
    tid = rec.get("tenant_id") or ""
    counts = await task_repo.count_by_status(tenant_id=tid if scoped else None)
    rt = runtime.get_runtime()
    stats = None if scoped else await retention.stats()
    plan = None if scoped else await retention.plan()
    awaiting, _ = await task_repo.search_tasks(status=task_db.AWAITING, limit=5,
                                               tenant_id=tid if scoped else None)
    stuck, _ = await task_repo.search_tasks(status=task_db.RUNNING, limit=5,
                                            tenant_id=tid if scoped else None)
    cb_failed, cb_total = 0, 0
    async with task_db.session() as s:
        from sqlalchemy import func, select

        stmt = (select(task_repo.FlowTaskRow.callback_status, func.count())
                .group_by(task_repo.FlowTaskRow.callback_status))
        if scoped:
            stmt = stmt.where(task_repo.FlowTaskRow.tenant_id == tid)
        cb_rows = (await s.execute(stmt)).all()
        cb_total = int(sum(int(n) for _, n in cb_rows))
        cb_failed = int(next((int(n) for st, n in cb_rows
                              if st == task_repo.CALLBACK_FAILED), 0))
    retention_view = None if plan is None else {
        "windows": plan["windows"],
        "will_delete": {
            "events_rows": plan["events_rows"], "steps_rows": plan["steps_rows"],
            "tasks": plan["tasks"], "freed_bytes_est": plan["freed_bytes_est"],
            # 删任务会连带删掉的子表行数：不给的话页面只能显示 0，看着像「没影响」
            "task_steps": plan["task_steps"], "task_events": plan["task_events"],
        },
    }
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
        # 这一格说清「这屏数是谁的账」：租户管理员看到的 task_counts 只有自己那家，
        # 不给口径的话它会拿自己那点量去和整台机器的历史比。
        "scope": "tenant" if scoped else "all",
        "runtime": None if scoped else (rt.status() if rt else None),
        "storage": stats,
        "retention": retention_view,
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
    request: Request,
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
    limit: int = Query(default=50, le=1_000_000),
    offset: int = Query(default=0, ge=0, le=1_000_000),
) -> dict:
    """后台列表：状态/类型/回调状态/关键词/调用方/起止日期筛选 + 分页 + 总数。

    分页两格都有区间（11-26 报告第 9 条）：``offset`` 以前不设上界，``offset=10^20`` 会一路
    走到 MySQL 才炸成 500 裸文本，所以两边都设界；``limit`` 不设下界 —— 负数由仓储层钳成 1
    并回显（``limit=9999`` 拿到 200 同一条规矩），那是页面在吃的行为，不是缺陷。

    ``tenant`` 收租户 ID，或 ``unassigned`` —— 后者是「后台自己跑的 + 历史上没记归属」
    那一档，214 条老任务全在这里。

    日期换算成 UTC 区间后**回显**在 ``range`` 里，连服务自己的时区偏移一起给：库里的
    时间是 UTC naive，裸日期按服务本地时区展开，服务和浏览器不在同一个时区时（跨区
    部署、容器里跑 TZ=UTC）这一天会整体错开几个钟头 —— 页面看得见，就不会出现「明明
    跑过却查不到」。要跨时区精确查，把偏移写进来即可：``2026-11-04T00:00+08:00``。
    """
    rec = await admin_sessions.verify_request(request) or {}
    if (rec.get("role") or "admin") == "tenant":
        # 租户管理员传什么 tenant 都不算：只能看自己那家。放在服务端而不是前端下拉里，
        # 是因为前端那个筛选框是可以被 curl 绕过的。
        tenant = rec.get("tenant_id") or ""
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
             dependencies=[Depends(require_superadmin)])
async def replay_callback(task_id: str) -> dict:
    """手动重投回调：把 outbox 清回 pending，投递器下一轮就会再发一次。"""
    out = await task_repo.reset_callback(task_id)
    if out is None:
        raise HTTPException(status_code=404, detail=f"任务不存在: {task_id}")
    if not out.get("ok"):
        return fail_envelope(out.get("reason") or "不可重投")
    return ok_envelope(out, valuetype="json")


@router.delete("/api/admin/tasks/{task_id}", dependencies=[Depends(require_superadmin)])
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


@router.get("/api/admin/tenants", dependencies=[Depends(reject_tenant_admin)])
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
    grouped: dict[str, list[dict]] = {}
    for a in await admin_accounts.list_all():
        if a["role"] == admin_accounts.ROLE_TENANT and a["tenant_id"]:
            grouped.setdefault(a["tenant_id"], []).append(a)
    all_keys = await tenants.list_all_keys()
    # 停用的租户没有任务行时 book 里根本没有它这一格；补个空账，列表上才是齐的
    items = []
    for r in rows:
        v = _tenant_view(r, book.get(r["tenant_id"]) or tenants.empty_usage())
        # 「这一家有哪几个登录名、启没启用」摆在这一行上：超管要能一眼看出哪家还没账号、
        # 哪家被停用了。密码本身永远不出现在这里（只写不读，和超管口令同一口径）。
        v["keys"] = all_keys.get(r["tenant_id"], [])
        v["accounts"] = grouped.get(r["tenant_id"], [])
        items.append(v)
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
        # 功能位清单由后端现算：前端只照这份画勾，别再抄一份 key 表（抄的那份迟早和
        # common/tenant_features.py 漂开，出现「界面上有这一格、后端不认识」）。
        "feature_defs": tenant_features.views(),
    }, valuetype="json")


@router.post("/api/admin/tenants", dependencies=[Depends(require_superadmin)])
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
    account = None
    if body.admin_username.strip() or body.admin_passcode.strip():
        # 开租户和开管理员账号一起做：分两步的话常见漏第二步，
        # 而那家就只有一把机器密钥、没人能登后台或门户看自己那家。
        uname = body.admin_username.strip() or admin_accounts.suggest_username(
            rec["name"], rec["tenant_id"])
        try:
            account = await admin_accounts.create(
                uname, body.admin_passcode, role=admin_accounts.ROLE_TENANT,
                tenant_id=rec["tenant_id"], created_by="admin")
        except admin_accounts.AccountError as e:
            # 租户已经建出来了，不回滚（密钥可能已被抄走）；把两件事分别说清
            return ok_envelope({**_tenant_view(rec, tenants.empty_usage()),
                                "api_key": plaintext,
                                "accounts": [],
                                "account_error": str(e),
                                "note": "租户已建好，但登录账号没开：密码至少 6 位、"
                                        "登录名只能用字母数字和 . _ - @"}, valuetype="json")
    return ok_envelope({
        **_tenant_view(rec, tenants.empty_usage()),
        "accounts": [account] if account else [],
        "api_key": plaintext,
        "once": True,
        "usage_note": ("用量目前只有条数/成功率/执行耗时/步骤字节；token 与钱还没进这一屏"
                       "（flow_tasks 上没有可用量列，也没有价目表）"),
    }, valuetype="json")


@router.patch("/api/admin/tenants/{tenant_id}", dependencies=[Depends(require_superadmin)])
async def patch_tenant(tenant_id: str, body: TenantPatchBody) -> dict:
    """改名 / 对接人 / 备注 / 启停用。停用不等于删行：老任务的归属还要查得到名字。"""
    changed = body.model_dump(exclude_unset=True)
    if not changed:
        return fail_envelope("没说要改什么：name / contact / note / status / "
                                   "capabilities 至少给一个")
    status = changed.pop("status", None)
    kicked = 0
    try:
        if changed:
            rec = await tenants.update_info(tenant_id, **changed)
        else:
            rec = await tenants.get(tenant_id)
            if rec is None:
                raise tenants.TenantError(f"没有这家租户：{tenant_id}")
        if status is not None:
            rec = await tenants.set_status(tenant_id, status)
            # 停用一家要连带踢掉这家的登录会话。账号行本身不用改（登录时还会再查一次
            # 租户状态并拒掉，见 ``login``），但已经登进来的那些浏览器不该继续读：
            # 会话行只认「没撤销 + 没过期」，而机器密钥那边 ``tenants.resolve`` 已经认不出了。
            if str(status) != "enabled":
                kicked = await admin_sessions.revoke_tenant(rec["tenant_id"])
    except tenants.TenantError as e:
        return fail_envelope(str(e))
    return ok_envelope({**_tenant_view(rec, await tenants.usage_for(rec["tenant_id"])),
                        "revoked_sessions": kicked}, valuetype="json")


# ---------------------------------------------------------------------------
# 登录账号（超管与租户管理员同一张表，一家可以多个）
# ---------------------------------------------------------------------------
#: 这一节替代上一版的 ``/api/admin/tenants/{id}/passcode`` 那两个接口：一家只有一个
#: 管理口令时，「给这家设口令」是个说得通的动作；一家有多个登录名之后，动作的对象变成
#: 「哪个账号」，再留那两个接口等于同一件事两套寻址。
class AccountCreateBody(BaseModel):
    username: str = Field(min_length=1, max_length=64, description="登录名（全局唯一，不区分大小写）")
    password: str = Field(min_length=6, max_length=64, description="密码（≥6 位，只写不读）")
    role: str = Field(default=admin_accounts.ROLE_TENANT,
                      description="tenant=某家的登录账号 / admin=超级管理员")
    tenant_id: str = Field(default="", max_length=64,
                           description="归属租户（role=tenant 时必填）")
    display_name: str = Field(default="", max_length=64,
                              description="这个账号给谁用，如「运维-张三」「报表只读」")


class AccountPatchBody(BaseModel):
    """没带的字段保持原样。``password`` 是重置密码，``enabled`` 是启停用。"""
    username: Optional[str] = Field(default=None, max_length=64)
    display_name: Optional[str] = Field(default=None, max_length=64)
    enabled: Optional[bool] = Field(default=None, description="false=停用（数据保留，可再启用）")
    password: Optional[str] = Field(default=None, min_length=6, max_length=64)


async def _accounts_view(*, tenant_id: str = "") -> list[dict]:
    """账号列表 + 每个人现在登着几台（不额外查库：会话那层本来就有 5 秒缓存）。"""
    online = await admin_sessions.list_active()
    counts: dict[str, int] = {}
    for rec in online:
        aid = rec.get("account_id") or ""
        if aid:
            counts[aid] = counts.get(aid, 0) + 1
    out = []
    for a in await admin_accounts.list_all():
        if tenant_id and a["tenant_id"] != tenant_id:
            continue
        out.append({**a, "active_sessions": counts.get(a["account_id"], 0)})
    return out


@router.get("/api/admin/accounts", dependencies=[Depends(require_superadmin)])
async def list_accounts(tenant: str = Query(default="", description="只看这一家")) -> dict:
    """登录账号清单。**永远不含密码哈希** —— 只写不读，和密钥、口令同一口径。"""
    items = await _accounts_view(tenant_id=tenant.strip())
    return ok_envelope({
        "items": items, "total": len(items),
        "roles": list(admin_accounts.ROLES),
        "note": ("一家可以有多个登录名，各自独立密码；停用一个只踢掉他自己那些设备，"
                 "这家的 ``qk-`` 机器密钥和别人的登录都不受影响。忘了密码只能重置，读不回来。"),
    }, valuetype="json")


@router.post("/api/admin/accounts", dependencies=[Depends(require_superadmin)])
async def create_account(request: Request, body: AccountCreateBody) -> dict:
    """开一个登录账号。密码原文只在这一次经过这里，库里落的是 PBKDF2 哈希。"""
    try:
        acct = await admin_accounts.create(
            body.username, body.password, role=body.role, tenant_id=body.tenant_id,
            display_name=body.display_name,
            created_by=(getattr(request.state, "admin_session", None) or {}).get(
                "username") or "admin")
    except admin_accounts.AccountError as exc:
        return fail_envelope(str(exc))
    return ok_envelope({**acct, "active_sessions": 0}, valuetype="json")


@router.patch("/api/admin/accounts/{account_id}",
              dependencies=[Depends(require_superadmin)])
async def patch_account(request: Request, account_id: str, body: AccountPatchBody) -> dict:
    """改登录名 / 说明 / 启停用 / 重置密码。停用与重置都当场撤销这个账号的会话。"""
    current = getattr(request.state, "admin_session", None) or {}
    existing = await admin_accounts.get(account_id)
    if existing is None:
        return fail_envelope(f"没有这个登录账号：{account_id}")
    changed = body.model_dump(exclude_unset=True)
    if not changed:
        return fail_envelope("没说要改什么：username / display_name / enabled / password 至少给一个")

    # 两条「别把自己锁死」的硬线，先说更根本的那条：这台上一个启用的超管都没有的话，
    # 界面上就再没人能进设置中心，唯一出口变成 scripts/reset_passcode.py（要数据库凭证）。
    # 第二条是「别把自己这一台停掉/删掉」——同一次事故，只是范围收到操作者自己。
    if existing["role"] == admin_accounts.ROLE_ADMIN and changed.get("enabled") is False:
        others = [a for a in await admin_accounts.list_admins()
                  if a["account_id"] != account_id and a["enabled"]]
        if not others:
            return fail_envelope("这是最后一个启用中的超级管理员账号，停掉之后没人能进设置中心")
    if account_id == (current.get("account_id") or "") and changed.get("enabled") is False:
        return fail_envelope("不能停用你自己正在登录的这个账号 —— 换台机器就没人能进设置了")
    if account_id == (current.get("account_id") or "") and "password" in changed:
        # 改自己的密码走 /api/admin/passcode 那一格，那里会顺手保住当前会话
        return fail_envelope("改自己的密码请走「设置 → 登录账号」上面那一屏；这一格是用来重置别人的")

    kicked = 0
    try:
        if any(k in changed for k in ("username", "display_name", "enabled")):
            view = await admin_accounts.update(
                account_id, username=changed.get("username"),
                display_name=changed.get("display_name"),
                enabled=changed.get("enabled"),
                updated_by=current.get("username") or "admin")
        else:
            view = existing
        if "password" in changed:
            view = await admin_accounts.set_password(
                account_id, changed["password"],
                updated_by=current.get("username") or "admin")
        # 「重置密码」最常见的动机就是这个人不该再进来了；只改哈希不清会话等于重置了但没踢
        if "password" in changed or changed.get("enabled") is False:
            kicked = await admin_sessions.revoke_account(account_id)
    except admin_accounts.AccountError as exc:
        return fail_envelope(str(exc))
    if view is None:
        return fail_envelope(f"没有这个登录账号：{account_id}")
    return ok_envelope({**view, "revoked_sessions": kicked}, valuetype="json")


@router.delete("/api/admin/accounts/{account_id}",
               dependencies=[Depends(require_superadmin)])
async def delete_account(request: Request, account_id: str) -> dict:
    """删账号：登不进来，但这家租户和 ``qk-`` 密钥照旧能用。"""
    current = getattr(request.state, "admin_session", None) or {}
    existing = await admin_accounts.get(account_id)
    if existing is None:
        return fail_envelope(f"没有这个登录账号：{account_id}")
    # 先拒「删自己」：这一条永远成立，而下面那条只在只剩一个超管时成立。反过来写的话，
    # 一个人试着删自己时会收到一句「这是最后一个账号」，看不出真正挡住的是哪一条。
    if account_id == (current.get("account_id") or ""):
        return fail_envelope("不能删掉自己正在用的这个账号")
    if existing["role"] == admin_accounts.ROLE_ADMIN:
        others = [a for a in await admin_accounts.list_admins()
                  if a["account_id"] != account_id and a["enabled"]]
        if not others:
            return fail_envelope("这是最后一个超级管理员账号，删掉之后没人能进设置中心")
    kicked = await admin_sessions.revoke_account(account_id)
    n = await admin_accounts.remove(account_id)
    return ok_envelope({"removed": n, "revoked_sessions": kicked}, valuetype="json")


class TenantKeyBody(BaseModel):
    label: str = Field(default="", max_length=64,
                       description="这把钥匙给谁用（如「OA 对接」「报表任务」）")


@router.get("/api/admin/tenants/{tenant_id}/keys",
            dependencies=[Depends(require_superadmin)])
async def list_tenant_keys(tenant_id: str) -> dict:
    """这一家的全部钥匙（含已停用的）。明文不在这里 —— 只有哈希与前缀。"""
    if await tenants.get(tenant_id) is None:
        return fail_envelope(f"没有这家租户：{tenant_id}")
    rows = await tenants.list_keys(tenant_id)
    return ok_envelope({"items": rows, "total": len(rows),
                        "enabled": sum(1 for r in rows if r["status"] == tenants.KEY_ENABLED)},
                       valuetype="json")


@router.post("/api/admin/tenants/{tenant_id}/keys",
             dependencies=[Depends(require_superadmin)])
async def add_tenant_key(tenant_id: str, body: TenantKeyBody) -> dict:
    """给这一家再加一把钥匙。**明文只在这一次返回**，和轮换那格同一口径。"""
    if await tenants.get(tenant_id) is None:
        return fail_envelope(f"没有这家租户：{tenant_id}")
    view, plaintext = await tenants.add_key(tenant_id, label=body.label,
                                           created_by="admin")
    return ok_envelope({**view, "api_key": plaintext,
                        "note": "明文只显示这一次，关掉就得再发一把或停用这把"}, valuetype="json")


@router.post("/api/admin/tenants/{tenant_id}/keys/{key_id}/revoke",
             dependencies=[Depends(require_superadmin)])
async def revoke_tenant_key(tenant_id: str, key_id: str) -> dict:
    """停用一把钥匙，别的不受影响。行不删：老任务的归属和账单要一直查得到。"""
    n = await tenants.revoke_key(key_id)
    return ok_envelope({"revoked": n, "key_id": key_id,
                        "note": "" if n else "这把已经不在了或早就停用"}, valuetype="json")


@router.post("/api/admin/tenants/{tenant_id}/rotate_key",
             dependencies=[Depends(require_superadmin)])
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


@router.get("/api/admin/models", dependencies=[Depends(reject_tenant_admin)])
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


@router.post("/api/admin/models", dependencies=[Depends(require_superadmin)])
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


@router.patch("/api/admin/models/{name}", dependencies=[Depends(require_superadmin)])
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


@router.delete("/api/admin/models/{name}", dependencies=[Depends(require_superadmin)])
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
@router.post("/api/admin/cleanup", dependencies=[Depends(require_superadmin)])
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


@router.get("/api/admin/cleanup/plan", dependencies=[Depends(reject_tenant_admin)])
async def cleanup_plan() -> dict:
    """只读的影响面预估，给「清理」页进来先亮个数用。"""
    await settings.load()
    return ok_envelope(await retention.plan(), valuetype="json")


# ---------------------------------------------------------------------------
# 自检：配置到底吃的是哪一份
# ---------------------------------------------------------------------------
@router.get("/api/admin/health", dependencies=[Depends(reject_tenant_admin)])
async def health() -> dict:
    """把「读到的值」原样摊开，排查「页面上改了但行为没变」这类问题用。"""
    await settings.load(force=True)
    return ok_envelope({
        "settings_source": {k: settings.raw_value(k)[1] for k in sorted(settings.SPEC)},
        "override_rows": len(settings.current_overrides()),
        "runtime": runtime.get_runtime().status() if runtime.get_runtime() else None,
        "dialect": task_db.dialect_name(),
        "db": task_db._masked_url(task_db.db_url()),
        # 和 /api/admin/session 那一格同一判据：有没有一个能登进来的超管账号。
        # 老的 ``settings.passcode_hash()`` 在迁移之后恒为空，留着这格就会在真机上永远说
        # 「口令没设」，而屏幕上明明登得进去 —— 排查的人会被这句带偏。
        "passcode_set": bool(await admin_accounts.list_admins()),
        "callback_max_attempts": settings.get_int("CALLBACK_MAX_ATTEMPTS"),
        # 行为层的账：区域约束这一帧到底核上没有（判据见 common/selfcheck.py）。
        # 放在这里而不是另开一个接口：这一屏就是「排查时看一眼」，多一次请求就多一处会超时。
        "region_attribution": await selfcheck.region_attribution(),
        # 同一屏第二行：回调到底有没有投出去。失败是就地记账、没人回看的，所以要有个数。
        "callback_delivery": await selfcheck.callback_delivery(),
        # 入口在 Windows 上不开 reload，所以「改了 .py」不等于「服务在跑新代码」。
        # 指纹在这里出来，探针和排查的人一比就知道差的是哪一块（详见 common/code_stamp.py）。
        "code": code_stamp.loaded(),
    }, valuetype="json")
