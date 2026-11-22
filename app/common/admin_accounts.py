# -*- coding: utf-8 -*-
"""登录账号：一行一个**人**，一家租户可以有多个，超级管理员也在同一张表里。

形状
----
``flow_login_accounts`` 存 ``username``（全局唯一、落小写）+ PBKDF2 加盐哈希，
和超管口令、租户管理口令、``qk-`` 密钥同一口径：**只写不读**，忘了就重置，
任何读侧接口都不回显哈希（哈希能离线爆破，等于把明文仓库换了个名字）。

为什么不复用 ``qk-`` 租户密钥当登录凭证
--------------------------------------
那把钥匙是**机器调用**用的。人和机器共用一把就有两件事躲不掉：

1. 轮换密钥（怀疑泄漏时的标准动作）会把正在用后台的管理员一起踢下线；
2. 密钥只在发放那一次回显，没法像密码那样「输错就再试」。

为什么超管也进这张表，而不是继续吃 ``flow_settings.ADMIN_PASSCODE``
--------------------------------------------------------------
登录页改成「登录名 + 密码」两格之后，判定要先知道这个名字属于哪种身份；超管单留在
设置中心那一格，就得两处各查一次才知道归谁，而且会出现两份口令真相：改了账号里的
密码，``ADMIN_PASSCODE`` 那串旧哈希不会跟着变，下次有人照着它去猜「哪个才是现役口令」
就是又一次「换台电脑登不进来」式的排查。迁移时那串哈希被原样搬进这一张表
（:func:`migrate_legacy`），``flow_settings`` 里那一格随后删掉。

为什么这一层不建进程缓存
----------------------
``admin_sessions`` 那层每个请求都要验会话，所以整表进内存；**账号只在登录那一刻用一次**，
一次 SELECT 换一次登录，加缓存只会多一个「改了密码但缓存里还是旧哈希」的时延口径。
"""
from __future__ import annotations

import secrets
from typing import Any

from sqlalchemy import select

from common import settings
from common import task_db
from common.task_db import (
    FlowAdminAccountRow,
    FlowLoginAccountRow,
    FlowSettingRow,
    FlowTenantRow,
    utcnow,
)

#: 两种身份，落在 ``role`` 列上；会话行继承同一个值。
ROLE_ADMIN = "admin"
ROLE_TENANT = "tenant"
ROLES = (ROLE_ADMIN, ROLE_TENANT)

#: 迁移出来的老账号没有登录名时，登录名从哪儿来：优先用租户名，取名不行就退到这里。
FALLBACK_PREFIX = "t"

ACCOUNT_ID_PREFIX = "ac_"


class AccountError(ValueError):
    """账号操作不合格（登录名撞重、租户不存在、密码为空）。消息里不带任何口令。"""


def new_account_id() -> str:
    return ACCOUNT_ID_PREFIX + secrets.token_hex(14)


def clean_username(value: str) -> str:
    """登录名的写法闸门：长度 2~64，允许字母数字与 ``. _ - @``，不许有空白，统一落小写。

    为什么要在这一层管而不是前端管：这是唯一会被拿去当键用的用户输入，前后端各判一遍
    迟早漂；也是在这里挡掉空串和纯空白，免得出现两个「看起来不一样」其实同一个的账号。

    为什么落小写：登录名要人手打，``HongShi.Ops`` 和 ``hongshi.ops`` 在人的记忆里是
    同一个名字。大小写敏感的表上摆两个这种名字，多半只有一个人登得进去，而报错的话
    是「密码不正确」—— 那会把一次拼写问题查成一晚上。中文不受 ``lower()`` 影响。
    """
    v = (value or "").strip().lower()
    if not v:
        return ""
    if len(v) < 2 or len(v) > 64:
        raise AccountError("登录名长度要在 2~64 之间")
    if any(c.isspace() for c in v):
        raise AccountError("登录名不能含空格")
    if not all(c.isalnum() or c in "._-@" for c in v):
        raise AccountError("登录名只能用字母、数字和 . _ - @")
    return v


def _clean_display(value: str) -> str:
    return (value or "").strip()[:64]


def _clean_password(plain: str) -> str:
    # 6 位这条线和接口侧 PasscodeBody.min_length、scripts/reset_passcode.py 同一口径，
    # 三处不一致会让人设出一个界面认、接口不收的密码。
    if not (plain or "").strip():
        raise AccountError("密码不能为空")
    if len(plain) < 6:
        raise AccountError("密码至少 6 位")
    return plain


# ---------------------------------------------------------------------------
# 写
# ---------------------------------------------------------------------------
async def create(username: str, plain: str, *, role: str = ROLE_TENANT,
                 tenant_id: str | None = None, display_name: str = "",
                 created_by: str = "admin") -> dict[str, Any]:
    """开一个登录账号。密码原文只用来算哈希，不进 DB、不进日志、不返回。"""
    if role not in ROLES:
        raise AccountError(f"角色只认 {'/'.join(ROLES)}，现在是 {role}")
    uname = clean_username(username)
    if not uname:
        raise AccountError("登录名不能为空")
    _clean_password(plain)
    tid: str | None = None
    if role == ROLE_TENANT:
        tid = (tenant_id or "").strip()
        if not tid:
            raise AccountError("租户账号要指定归属租户（tenant_id）")
        async with task_db.session() as s:
            if await s.get(FlowTenantRow, tid) is None:
                raise AccountError(f"找不到这家租户：{tid}")
    elif (tenant_id or "").strip():
        raise AccountError("超级管理员账号不归属任何租户")
    if await get_by_username(uname) is not None:
        raise AccountError(f"登录名「{uname}」已经存在")

    row = FlowLoginAccountRow(
        account_id=new_account_id(),
        username=uname,
        role=role,
        tenant_id=tid,
        display_name=_clean_display(display_name) or None,
        passcode_hash=settings.hash_passcode(plain),
        enabled=1,
        created_by=created_by,
        updated_by=created_by,
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    async with task_db.session() as s:
        s.add(row)
        await s.commit()
        out = _public(row)
    return out


async def update(account_id: str, *, username: str | None = None,
                 display_name: str | None = None, enabled: bool | None = None,
                 updated_by: str = "admin") -> dict[str, Any] | None:
    """改登录名 / 说明 / 启停用。没传的字段保持原样，账号不存在返回 ``None``。"""
    async with task_db.session() as s:
        row = await s.get(FlowLoginAccountRow, (account_id or "").strip())
        if row is None:
            return None
        if username is not None:
            uname = clean_username(username)
            if not uname:
                raise AccountError("登录名不能为空")
            if uname != row.username:
                clash = (await s.execute(select(FlowLoginAccountRow).where(
                    FlowLoginAccountRow.username == uname))).scalars().first()
                if clash is not None:
                    raise AccountError(f"登录名「{uname}」已经属于另一个账号")
                row.username = uname
        if display_name is not None:
            row.display_name = _clean_display(display_name) or None
        if enabled is not None:
            row.enabled = 1 if enabled else 0
        row.updated_by = updated_by
        row.updated_at = utcnow()
        out = _public(row)
        await s.commit()
    return out


async def set_password(account_id: str, plain: str,
                       updated_by: str = "admin") -> dict[str, Any] | None:
    """重置某个账号的密码。账号不存在返回 ``None``。"""
    _clean_password(plain)
    digest = settings.hash_passcode(plain)
    async with task_db.session() as s:
        row = await s.get(FlowLoginAccountRow, (account_id or "").strip())
        if row is None:
            return None
        row.passcode_hash = digest
        row.updated_by = updated_by
        row.updated_at = utcnow()
        out = _public(row)
        await s.commit()
    return out


async def remove(account_id: str) -> int:
    """删账号：指向已经不存在的账号的哈希没有意义。"""
    from sqlalchemy import delete

    async with task_db.session() as s:
        r = await s.execute(delete(FlowLoginAccountRow).where(
            FlowLoginAccountRow.account_id == (account_id or "").strip()))
        await s.commit()
    return r.rowcount or 0


# ---------------------------------------------------------------------------
# 读
# ---------------------------------------------------------------------------
async def get(account_id: str) -> dict[str, Any] | None:
    async with task_db.session() as s:
        row = await s.get(FlowLoginAccountRow, (account_id or "").strip())
    return None if row is None else _public(row)


async def get_by_username(username: str) -> dict[str, Any] | None:
    async with task_db.session() as s:
        row = (await s.execute(select(FlowLoginAccountRow).where(
            FlowLoginAccountRow.username == clean_username(username))
        )).scalars().first()
    return None if row is None else _public(row)


async def list_all() -> list[dict[str, Any]]:
    async with task_db.session() as s:
        rows = (await s.execute(
            select(FlowLoginAccountRow).order_by(FlowLoginAccountRow.username)
        )).scalars().all()
    return [_public(r) for r in rows]


async def list_by_tenant(tenant_id: str) -> list[dict[str, Any]]:
    tid = (tenant_id or "").strip()
    return [a for a in await list_all() if a["tenant_id"] == tid]


async def list_admins() -> list[dict[str, Any]]:
    return [a for a in await list_all() if a["role"] == ROLE_ADMIN]


async def lookup_for_login(username: str) -> dict[str, Any] | None:
    """登录那一次查行：返回公开视图 **+ ``passcode_hash``**，名字查不到或账号停用返回 ``None``。

    哈希为什么单独在这条路上带出来：比对必须拿它，而比对是 CPU 活、要放
    ``asyncio.to_thread`` 里跑，所以查行和比对分两步（调用方见 ``api/admin.py`` 的
    ``login``）。这个键**只在那一步内流转**，任何响应体都不许带上它 —— 哈希可以离线爆破，
    回显出去等于把 ``flow_login_accounts`` 变成明文仓库。
    """
    uname = _safe_username(username)
    if not uname:
        return None
    async with task_db.session() as s:
        row = (await s.execute(select(FlowLoginAccountRow).where(
            FlowLoginAccountRow.username == uname))).scalars().first()
        if row is None or not int(row.enabled or 0):
            return None
        out = _public(row)
        out["passcode_hash"] = row.passcode_hash or ""
    return out


# ---------------------------------------------------------------------------
# 一次性迁移（老库升级，幂等）
# ---------------------------------------------------------------------------
async def migrate_legacy() -> dict[str, int]:
    """把上一版的两份口令真相搬进 ``flow_login_accounts``。

    搬什么
    ------
    1. ``flow_admin_accounts`` 每家一行的租户管理口令 —— 有登录名的原样搬；没有名字的
       补一个（优先用租户名，中文也能当登录名；取名不合法就用 ``t`` + 租户 ID 前 8 位），
       否则登录名必填之后那家谁也登不进来。
    2. ``flow_settings.ADMIN_PASSCODE`` 里那串超管哈希 —— 登录名取 ``ADMIN_USERNAME``
       （默认 ``admin``）。
    3. 搬完之后删掉 ``ADMIN_PASSCODE`` 那一行：留着它就有两份口令真相，改了账号密码而
       设置里那串不动，下一次排查「到底哪个生效」又要重来一遍。

    判据用「已经有没有行」而不是「哈希对不对」：搬完之后老表继续存在，按哈希比对会把
    已经存在的账号再搬一次撞唯一索引。老表 ``flow_admin_accounts`` 的行**不删**，
    回滚还要靠它。
    """
    moved_accounts = 0
    moved_admin = 0
    dropped_settings = 0
    async with task_db.session() as s:
        existing = {r.username for r in (await s.scalars(
            select(FlowLoginAccountRow))).all()}
        roles = set((await s.scalars(select(FlowLoginAccountRow.role))).all())
        tenants_with_account = {r.tenant_id for r in (await s.scalars(
            select(FlowLoginAccountRow).where(
                FlowLoginAccountRow.role == ROLE_TENANT))).all()}
        names = {t.tenant_id: (t.name or "") for t in (await s.scalars(
            select(FlowTenantRow))).all()}

        legacy = list((await s.scalars(select(FlowAdminAccountRow))).all())
        for old in legacy:
            if old.tenant_id in tenants_with_account:
                continue
            uname = _safe_username(old.username) or suggest_username(
                names.get(old.tenant_id, ""), old.tenant_id)
            if uname in existing:
                # 撞名不能覆盖：老账号行上的哈希是真的，把别人的名字抢过来等于送他一把钥匙
                uname = suggest_username("", old.tenant_id)
            if uname in existing:
                continue
            s.add(FlowLoginAccountRow(
                account_id=new_account_id(), username=uname, role=ROLE_TENANT,
                tenant_id=old.tenant_id, display_name="（迁移自旧账号表）",
                passcode_hash=old.passcode_hash, enabled=int(old.enabled or 0),
                created_by=old.updated_by or "migration",
                updated_by=old.updated_by or "migration",
                created_at=old.created_at or utcnow(), updated_at=utcnow(),
            ))
            existing.add(uname)
            tenants_with_account.add(old.tenant_id)
            moved_accounts += 1

        setting_row = await s.get(FlowSettingRow, "ADMIN_PASSCODE")
        if setting_row is not None and ROLE_ADMIN not in roles:
            # 超管登录名：设置中心/env 的 ADMIN_USERNAME，默认 admin。调用方（runtime）
            # 已经把 settings 读进缓存了，这里不再自己查库拿第二套口径。
            want = clean_username(settings.get_str("ADMIN_USERNAME")) or "admin"
            uname = want if want not in existing else f"{want}.1"
            s.add(FlowLoginAccountRow(
                account_id=new_account_id(), username=uname, role=ROLE_ADMIN,
                tenant_id=None, display_name="超级管理员（迁移自设置中心）",
                passcode_hash=setting_row.cfg_value, enabled=1,
                created_by=setting_row.updated_by or "migration",
                updated_by=setting_row.updated_by or "migration",
                created_at=setting_row.updated_at or utcnow(), updated_at=utcnow(),
            ))
            roles.add(ROLE_ADMIN)
            moved_admin = 1

        # 删掉旧的那一份真相。只在这次已经有超管账号可登时才删：全新库上
        # ADMIN_PASSCODE 还没落进 ``flow_settings``（引导还没跑），这一格本来就没有值，
        # 而「搬出账号」这件事由上一段完成，两段各自幂等。
        if setting_row is not None and ROLE_ADMIN in roles:
            await s.delete(setting_row)
            dropped_settings = 1
        await s.commit()
    if dropped_settings:
        # 缓存里那一格还留着旧哈希：不刷新的话 ``settings.passcode_hash()`` 会回答
        # 「口令设过」，而库里已经没有这一行了 —— 两份真相换成了「一份真、一份影」。
        settings.invalidate()
        await settings.load(force=True)
    return {"tenant_accounts": moved_accounts, "admin_accounts": moved_admin,
            "legacy_settings_rows_dropped": dropped_settings}


def _safe_username(value: str | None) -> str:
    """老行上的登录名可能不符合现在这套闸门（空白、超长）：读不出来就当没有，别让它挡住迁移。"""
    try:
        return clean_username(value or "")
    except AccountError:
        return ""


def suggest_username(tenant_name: str, tenant_id: str) -> str:
    """给这家现取一个登录名：能用租户名就用它，否则用租户 ID 的前 8 位。

    建租户时只填了密码没想起名字、老账号行上根本没有名字，两处都靠它兜住。
    为什么不能留空：登录名现在是必填项，留空的那家在登录页上没有对应的名字可填，
    等于「有密码、没入口」—— 上一版「管理口令未设的那家没有入口」就是这么撞的。
    """
    cand = _safe_username(tenant_name)
    if cand:
        return cand
    tail = (tenant_id or "").replace("_", "").lower()
    return f"{FALLBACK_PREFIX}{tail[:8]}" if tail else "tenant"


def _public(r: FlowLoginAccountRow) -> dict[str, Any]:
    """账号视图：**永远不含哈希**。"""
    return {
        "account_id": r.account_id,
        "username": r.username or "",
        "role": r.role or ROLE_TENANT,
        "tenant_id": r.tenant_id or "",
        "display_name": r.display_name or "",
        "enabled": bool(int(r.enabled or 0)),
        "created_by": r.created_by or "",
        "updated_by": r.updated_by or "",
        "created_at": r.created_at.isoformat(timespec="seconds") if r.created_at else "",
        "updated_at": r.updated_at.isoformat(timespec="seconds") if r.updated_at else "",
    }
