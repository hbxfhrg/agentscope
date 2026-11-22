# -*- coding: utf-8 -*-
"""后台登录会话：口令换发一次登录，登录态是一行数据而不是本机的一串字符串。

为什么要这一层
--------------
口令在库里只有 PBKDF2 哈希（11-21 之后是 ``flow_login_accounts.passcode_hash``，
一行一个登录名），这没问题；出问题的是
「谁登录着」这件事存在哪儿。原先它是 ``admin.<过期时间戳>.<HMAC 签名>`` 这样一串无状态
token，只待在使用者浏览器的 localStorage 里，于是三个说法都答不上来：

1. **换台电脑/换个浏览器**：本机没有那串就要重新登，而登录页第一格还要一把「接口密钥」，
   那把密钥同样只在这台机器的 localStorage 里 —— 别人连门都摸不到。
2. **谁登着**：无状态 token 不落库，后台既列不出设备，也说不出某人上次是什么时候用的。
3. **踢掉一个人**：只能改口令，把所有人一起踢（而且没配 API_KEY 时签名密钥就是口令哈希，
   改口令等于换签名密钥，本来就会全踢）。

落库之后这三条各变成一次 SELECT、一次 UPDATE，撤销某一个人就是把他那行的
``revoked_at`` 填上。

为什么库里只存哈希
------------------
会话号本身就是凭证，``flow_admin_sessions`` 里存的是它的 SHA-256（和租户密钥同一口径，
见 ``common/tenants.py``）。这张表被读走也拿不出能用的 cookie。``ref`` 是给人看的短编号，
撤销接口按它认，跟凭证无关，泄露它没有意义。

读侧为什么整表进内存
--------------------
和租户密钥同一个理由：鉴权是每个请求都要做的事，开发库上一次 SELECT 实测 ~25ms，比被
保护的接口本身还慢。:func:`load` 把未撤销的行读进进程缓存（TTL 5 秒，与设置中心、分段
覆盖同一节奏），本进程的登录/撤销立刻失效缓存。代价是**跨进程撤销最迟 5 秒后才生效**。
"""
from __future__ import annotations

import hashlib
import secrets
import time
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select, update

from common import task_db
from common.task_db import FlowAdminSessionRow, utcnow

#: 会话号放 cookie 时的名字。HttpOnly + SameSite=Lax，前端 JS 读不到它，
#: 所以 ``web/src/api.js`` 里不再有 ``qc.admin_token`` 这一格。
COOKIE_NAME = "qc_admin"
#: 会话号形状：``as_`` + 43 位 base64url（``secrets.token_urlsafe(32)``）。前缀只为让人
#: 在日志/抓包里一眼认出「这是后台会话，不是租户钥匙」，判定不看前缀。
TOKEN_PREFIX = "as_"
REF_CHARS = 8
_TTL = 5.0
# 距上次写 last_seen_at 不足这个秒数就跳过这次写：否则每个请求多一次 UPDATE，
# 而「最近使用」精确到分钟就够运维看了。
TOUCH_MIN_SECS = 60.0
#: 只有这几个方法算「会改东西」；cookie 认证时它们要再过一道同源判定。
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

_cache: dict[str, dict[str, Any]] = {}
_loaded_at = 0.0
_touch_at: dict[str, float] = {}
_warned_missing = False


# ---------------------------------------------------------------------------
# 凭证
# ---------------------------------------------------------------------------
def new_token() -> str:
    """一个新的会话号明文（只出现在 Set-Cookie 和登录响应里，库里不留原文）。"""
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


def hash_token(raw: str) -> str:
    return hashlib.sha256(str(raw).encode("utf-8")).hexdigest()


def new_ref() -> str:
    """给人看的短编号；只用来指认「哪一台」，不参与鉴权。"""
    return secrets.token_hex(REF_CHARS // 2)


# ---------------------------------------------------------------------------
# 读
# ---------------------------------------------------------------------------
def _public(r: FlowAdminSessionRow) -> dict[str, Any]:
    return {
        "ref": r.ref,
        "ua": r.ua or "",
        "ip": r.ip or "",
        "created_at": r.created_at,
        "last_seen_at": r.last_seen_at,
        "expires_at": r.expires_at,
        # 11-19：一次登录属于哪个角色。权限判定要在服务端有出处，不能只靠前端藏菜单。
        "role": getattr(r, "role", None) or "admin",
        "tenant_id": getattr(r, "tenant_id", None) or "",
        # 11-21：一次登录对应到哪个登录名/哪个账号。一家多个账号之后「谁登着」要能指到人，
        # 而且改某个人的密码时只能撤销他自己的会话（:func:`revoke_account`）。
        "username": getattr(r, "username", None) or "",
        "account_id": getattr(r, "account_id", None) or "",
    }


async def load(force: bool = False) -> dict[str, dict[str, Any]]:
    """未撤销的会话整表进缓存，返回 ``token_hash -> 公开视图``；TTL 内不重复查库。

    表还不存在时（新加的 ``flow_admin_sessions`` 没在库上建出来）不能把每个请求都变成
    500：这里当成「没有人在登录状态」，第一道门照旧走 API Key / 开发直通，只有写类接口
    会 401，并且把原因当场说一次。真查库失败和「查出来是空」是两回事，所以这条只报不静默。
    """
    global _loaded_at, _warned_missing
    if not force and (time.monotonic() - _loaded_at) < _TTL:
        return _cache
    try:
        async with task_db.session() as s:
            rows = list((await s.scalars(
                select(FlowAdminSessionRow).where(FlowAdminSessionRow.revoked_at.is_(None))
            )).all())
    except Exception as exc:  # noqa: BLE001 - 表缺失/无权限都要让服务照跑
        if not _warned_missing:
            _warned_missing = True
            print("[admin_sessions] 读不到后台会话表，登录态一律按「未登录」处理："
                  f"{type(exc).__name__}: {exc}\n"
                  "                 先跑 python scripts/schema_ddl.py 看缺哪张表，"
                  "再拿它打的 CREATE TABLE 到有权限的账号（RDS 控制台 / DMS）上执行",
                  flush=True)
        _cache.clear()
        _loaded_at = time.monotonic()
        return _cache
    _warned_missing = False
    rebuilt = {r.token_hash: _public(r) for r in rows}
    # 先换内容再置时间戳：表为空时也不能让下一次又去查一遍
    _cache.clear()
    _cache.update(rebuilt)
    _loaded_at = time.monotonic()
    return _cache


def invalidate() -> None:
    """让下一次 :func:`load` 立刻查库（本进程写完就调，跨进程只等 TTL）。"""
    global _loaded_at
    _loaded_at = 0.0


def forget() -> None:
    """把整份缓存丢掉，连「下次查哪张库」都不假设：给换了库的测试收尾用。

    ``invalidate`` 只把时间戳归零，条目还留在 ``_cache`` 里。同一进程里换了一个库
    （各套测试各自开一个临时 SQLite）时，那 5 秒 TTL 会让上一个库发出去的会话在这个库
    照样认 —— 于是「没配 API_KEY 时不该放行」这类判据绿在一半、红在另一半，红的还像
    是被测代码坏了。
    """
    global _loaded_at, _warned_missing
    _cache.clear()
    _loaded_at = 0.0
    _warned_missing = False


async def verify(raw: str) -> dict[str, Any] | None:
    """按会话号明文认一次登录；过期、已撤销、不认识都返回 ``None``。"""
    if not raw:
        return None
    token_hash = hash_token(raw)
    rec = (await load()).get(token_hash)
    if rec is None:
        return None
    if rec["expires_at"] < utcnow():
        return None
    await _touch(token_hash, rec["last_seen_at"])
    return rec


async def _touch(token_hash: str, last_seen: datetime) -> None:
    now = time.monotonic()
    if now - _touch_at.get(token_hash, 0.0) < TOUCH_MIN_SECS:
        return
    _touch_at[token_hash] = now
    async with task_db.session() as s:
        await s.execute(
            update(FlowAdminSessionRow)
            .where(FlowAdminSessionRow.token_hash == token_hash)
            .values(last_seen_at=utcnow())
        )
        await s.commit()
    invalidate()


# ---------------------------------------------------------------------------
# 请求侧：从三种携带方式里认一次登录
# ---------------------------------------------------------------------------
def raw_from_request(request: Any) -> str:
    """会话号的三种携带方式：cookie（浏览器）> ``X-Admin-Token``（curl/服务）> ``?admin_token=``。

    浏览器只走 cookie：JS 读不到它，也就没有「凭证存在本机 localStorage」这件事。
    后两种留给脚本和探针，它们拿的是登录响应里那一次性的 ``token``。
    """
    return (request.cookies.get(COOKIE_NAME)
            or request.headers.get("X-Admin-Token")
            or request.query_params.get("admin_token")
            or "").strip()


def came_from_cookie(request: Any) -> bool:
    return bool(request.cookies.get(COOKIE_NAME))


def same_origin(request: Any) -> bool:
    """cookie 认证时的 CSRF 挡板：跨站发来的写请求一定带 Origin/Referer，对不上就拒。

    两个头都没有 = 不是浏览器（curl、httpx、服务对服务），按原样放行；否则每个脚本调用
    都要先伪造一个 Origin，那是给自己找麻烦，不是加安全。
    """
    origin = request.headers.get("origin") or request.headers.get("referer") or ""
    if not origin:
        return True
    try:
        parsed = urlsplit(origin)
    except ValueError:
        return False
    return (parsed.scheme, parsed.netloc) == (request.url.scheme, request.url.netloc)


async def verify_request(request: Any) -> dict[str, Any] | None:
    """认一次登录，命中就把会话记在 ``request.state`` 上供下游复用。"""
    raw = raw_from_request(request)
    if not raw:
        return None
    rec = await verify(raw)
    if rec is None:
        return None
    request.state.admin_token = raw
    request.state.admin_session = rec
    return rec


# ---------------------------------------------------------------------------
# 写
# ---------------------------------------------------------------------------
async def create(raw: str, *, ua: str = "", ip: str = "",
                 ttl_secs: int = 8 * 3600, role: str = "admin",
                 tenant_id: str | None = None, username: str | None = None,
                 account_id: str | None = None) -> dict[str, Any]:
    """登记一次登录，返回公开视图（``ref`` 等，不含会话号）。

    顺手清掉过期一天以上的行：登录是低频动作（一天几次），把它当这张表唯一的清理时机，
    就不必再为它单开一个设置项或挂进 sweeper —— 列表里也永远不会出现半年前那台设备。
    """
    await prune_expired()
    now = utcnow()
    row = FlowAdminSessionRow(
        token_hash=hash_token(raw),
        ref=new_ref(),
        ua=(ua or "")[:200] or None,
        ip=(ip or "")[:64] or None,
        created_at=now,
        last_seen_at=now,
        expires_at=now + timedelta(seconds=int(ttl_secs)),
        role=role if role in ("admin", "tenant") else "admin",
        tenant_id=(tenant_id or None) if role == "tenant" else None,
        username=(username or None),
        account_id=(account_id or None) if role == "tenant" or username else None,
    )
    async with task_db.session() as s:
        s.add(row)
        await s.commit()
    invalidate()
    return (await load(force=True)).get(row.token_hash) or _public(row)


async def revoke_tenant(tenant_id: str) -> int:
    """撤销这一家的全部登录会话：停用账号、改这家口令、删租户时都要跟着做。

    为什么不能留着：会话行只认「没撤销 + 没过期」，账号被停用后旧会话还能继续读，
    那就是「停用了但没停」——和改超管口令时把别人一起踢掉是同一件事，只是范围收到一家。
    """
    from sqlalchemy import update

    tid = (tenant_id or "").strip()
    if not tid:
        return 0
    async with task_db.session() as s:
        r = await s.execute(
            update(FlowAdminSessionRow)
            .where(FlowAdminSessionRow.tenant_id == tid,
                   FlowAdminSessionRow.revoked_at.is_(None))
            .values(revoked_at=utcnow()))
        await s.commit()
    invalidate()
    return r.rowcount or 0


async def revoke_account(account_id: str, keep_raw: str = "") -> int:
    """只撤销某个登录账号的会话（``keep_raw`` 那一次登录留着，改自己密码的人不该被踢下线）。

    为什么不用 revoke_tenant：一家有多个登录名之后，「张三改了密码」和「这家所有人退出」
    是两件事。范围收到一个人，才敢让人自己改密码。
    """
    from sqlalchemy import update

    aid = (account_id or "").strip()
    if not aid:
        return 0
    stmt = (update(FlowAdminSessionRow)
            .where(FlowAdminSessionRow.account_id == aid,
                   FlowAdminSessionRow.revoked_at.is_(None))
            .values(revoked_at=utcnow()))
    if keep_raw:
        stmt = stmt.where(FlowAdminSessionRow.token_hash != hash_token(keep_raw))
    async with task_db.session() as s:
        r = await s.execute(stmt)
        await s.commit()
    invalidate()
    return r.rowcount or 0


async def revoke_ref(ref: str) -> int:
    """按短编号撤销一台设备（只认还没撤销的那行）。"""
    now = utcnow()
    async with task_db.session() as s:
        r = await s.execute(
            update(FlowAdminSessionRow)
            .where(FlowAdminSessionRow.ref == (ref or "").strip(),
                   FlowAdminSessionRow.revoked_at.is_(None))
            .values(revoked_at=now)
        )
        await s.commit()
    n = r.rowcount or 0
    if n:
        invalidate()
    return n


async def revoke_token(raw: str) -> int:
    """撤销「我自己」这一台：退出登录用的就是它。"""
    now = utcnow()
    async with task_db.session() as s:
        r = await s.execute(
            update(FlowAdminSessionRow)
            .where(FlowAdminSessionRow.token_hash == hash_token(raw or ""),
                   FlowAdminSessionRow.revoked_at.is_(None))
            .values(revoked_at=now)
        )
        await s.commit()
    n = r.rowcount or 0
    if n:
        invalidate()
    return n


async def revoke_all_except(raw_keep: str = "") -> int:
    """换口令之后把别人的会话全清掉，只留操作者这一台（传空串就是全清）。

    口令是登录的唯一入口，换了口令还让旧会话继续活着，等于「改了钥匙但旧钥匙还能开」；
    但也不能把正在改口令的这个人一起踢出去 —— 他会立刻掉回登录页，看不出自己改成功了。
    """
    now = utcnow()
    keep = hash_token(raw_keep) if raw_keep else None
    async with task_db.session() as s:
        stmt = update(FlowAdminSessionRow).where(
            FlowAdminSessionRow.revoked_at.is_(None)).values(revoked_at=now)
        if keep:
            stmt = stmt.where(FlowAdminSessionRow.token_hash != keep)
        r = await s.execute(stmt)
        await s.commit()
    n = r.rowcount or 0
    if n:
        invalidate()
    return n


async def prune_expired(before: datetime | None = None) -> int:
    """删掉过期已久的行（留着只会让列表越来越长，且已经没有鉴权价值）。"""
    cutoff = before or (utcnow() - timedelta(days=1))
    async with task_db.session() as s:
        r = await s.execute(
            select(FlowAdminSessionRow).where(
                FlowAdminSessionRow.expires_at < cutoff)
        )
        rows = list(r.scalars().all())
        for row in rows:
            await s.delete(row)
        await s.commit()
    if rows:
        invalidate()
    return len(rows)


async def list_active() -> list[dict[str, Any]]:
    """当前还有效的会话（未撤销、未过期），按登录时间倒序。"""
    now = utcnow()
    out = [rec for rec in (await load()).values() if rec["expires_at"] >= now]
    out.sort(key=lambda rec: rec["created_at"], reverse=True)
    return out
