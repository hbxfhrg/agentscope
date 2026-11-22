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
就是又一次「换台电脑登不进来」式的排查。老库上那串哈希由
``scripts/migrate_login_accounts.py`` 原样搬进这一张表，``flow_settings`` 里那一格随后
删掉 —— 2026-11-22 起这一格和 ``ADMIN_USERNAME`` 都已经不在设置中心的清单里了：它们是
迁移的输入，不是运行期配置。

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
from common.task_db import FlowLoginAccountRow, FlowTenantRow, utcnow

#: 两种身份，落在 ``role`` 列上；会话行继承同一个值。
ROLE_ADMIN = "admin"
ROLE_TENANT = "tenant"
ROLES = (ROLE_ADMIN, ROLE_TENANT)

#: 迁移出来的老账号没有登录名时，登录名从哪儿来：优先用租户名，取名不行就退到这里。
FALLBACK_PREFIX = "t"

#: 全新库里第一个超管账号叫什么：界面首次引导和老库迁移两条路共用这一个常量，
#: 别让人在两处各数一遍同一个默认值。
DEFAULT_ADMIN_USERNAME = "admin"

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
# 一次性迁移（老库升级；由 scripts/migrate_login_accounts.py 调用，不在启动路径上）
# ---------------------------------------------------------------------------
LEGACY_TABLE = "flow_admin_accounts"
LEGACY_COLUMNS = ("tenant_id", "username", "passcode_hash", "enabled", "updated_by")


async def plan_legacy_migration() -> dict[str, Any]:
    """只读预演：这台库上 ``migrate_legacy`` 会搬什么。脚本拿它先给人看一眼再动手。"""
    from sqlalchemy import text

    rows, admins, hash_ = await _legacy_inputs()
    have_tenant = {a["tenant_id"] for a in await list_all()
                   if a["role"] == ROLE_TENANT}
    names = await _tenant_names()
    taken = {a["username"] for a in await list_all()}
    todo = []
    for r in rows:
        if r["tenant_id"] in have_tenant:
            continue
        uname = _safe_username(r["username"]) or suggest_username(
            names.get(r["tenant_id"], ""), r["tenant_id"])
        if uname in taken:
            uname = suggest_username("", r["tenant_id"])
        if uname in taken:
            continue
        todo.append({"tenant_id": r["tenant_id"], "username": uname,
                     "enabled": int(r["enabled"] or 0), "from": r})
        taken.add(uname)
    return {"tenant_accounts": todo,
            "admin_account": (None if admins or not hash_
                              else bootstrap_admin_name()),
            "drop_admin_passcode": bool(hash_),
            "legacy_rows": len(rows)}


async def migrate_legacy(*, dry_run: bool = False) -> dict[str, int]:
    """把上一版的两份口令真相搬进 ``flow_login_accounts``（幂等）。

    搬什么
    ------
    1. ``flow_admin_accounts`` 每家一行的租户管理口令 —— 有登录名的原样搬；没有名字的
       补一个（优先用租户名，中文也能当登录名；取名不合法就用 ``t`` + 租户 ID 前 8 位），
       否则登录名必填之后那家谁也登不进来。
    2. ``flow_settings.ADMIN_PASSCODE`` 里那串超管哈希 —— 登录名取 ``ADMIN_USERNAME``
       环境变量（默认 ``admin``）。
    3. 搬完之后删掉 ``ADMIN_PASSCODE`` 那一行：留着它就有两份口令真相，改了账号密码而
       设置里那串不动，下一次排查「到底哪个生效」又要重来一遍。

    为什么读老表用裸 SQL 而不是映射类
    --------------------------------
    2026-11-22 把 ``FlowAdminAccountRow`` 从映射类里删了：一张已经废弃的表在代码里再留
    一个名字，就等于给「两份口令真相」留一个还能被重新读起来的入口。这里只按表名列名读，
    表在就有内容、表不在这一步直接是 0 行。哈希**原样搬**而不是重算 —— 重算的话所有人
    手里的旧口令当场作废，那不是迁移而是又一次密码重置。

    判据用「这一家在新表里有没有行」而不是「哈希对不对」：按哈希比对会把已经存在的账号
    再搬一次，撞唯一索引。
    """
    from sqlalchemy import text

    plan = await plan_legacy_migration()
    if dry_run:
        return {"tenant_accounts": len(plan["tenant_accounts"]),
                "admin_accounts": 1 if plan["admin_account"] else 0,
                "legacy_settings_rows_dropped": 0}

    moved_accounts = moved_admin = dropped_settings = 0
    async with task_db.session() as s:
        for item in plan["tenant_accounts"]:
            r = item["from"]
            s.add(FlowLoginAccountRow(
                account_id=new_account_id(), username=item["username"],
                role=ROLE_TENANT, tenant_id=r["tenant_id"],
                display_name="（迁移自旧账号表）",
                passcode_hash=r["passcode_hash"], enabled=int(r["enabled"] or 0),
                created_by="migration", updated_by="migration",
                created_at=utcnow(), updated_at=utcnow(),
            ))
            moved_accounts += 1
        if plan["admin_account"]:
            stored, by = await _legacy_passcode_hash()
            if stored:
                s.add(FlowLoginAccountRow(
                    account_id=new_account_id(), username=plan["admin_account"],
                    role=ROLE_ADMIN, tenant_id=None,
                    display_name="超级管理员（迁移自设置中心）",
                    passcode_hash=stored, enabled=1,
                    created_by=by or "migration", updated_by=by or "migration",
                    created_at=utcnow(), updated_at=utcnow(),
                ))
                moved_admin = 1
        if plan["drop_admin_passcode"]:
            r = await s.execute(text(
                "delete from flow_settings where cfg_key='ADMIN_PASSCODE'"))
            dropped_settings = int(r.rowcount or 0)
        await s.commit()
    if dropped_settings:
        # 缓存里那一格还留着旧哈希：不刷新的话下一次读设置中心会答「口令还在」，
        # 而库里已经没有这一行 —— 两份真相换成了「一份真、一份影」。
        settings.invalidate()
        await settings.load(force=True)
    return {"tenant_accounts": moved_accounts, "admin_accounts": moved_admin,
            "legacy_settings_rows_dropped": dropped_settings}


async def _legacy_inputs() -> tuple[list[dict], list[dict], str]:
    """``(老表行, 现有超管, ADMIN_PASSCODE 哈希)`` —— 老表不存在时第一项是空表。"""
    from sqlalchemy import text

    rows: list[dict] = []
    async with task_db.session() as s:
        cols = ", ".join(LEGACY_COLUMNS)
        try:
            got = (await s.execute(text(
                f"select {cols} from {LEGACY_TABLE} order by tenant_id"))).all()
            rows = [dict(zip(LEGACY_COLUMNS, g)) for g in got]
        except Exception:  # noqa: BLE001 - 表不存在（新库、或已经 drop）就是没东西可搬
            rows = []
        _, hash_ = await _legacy_passcode_hash()
    return rows, await list_admins(), hash_


async def _legacy_passcode_hash() -> tuple[str, str]:
    from sqlalchemy import text

    async with task_db.session() as s:
        row = (await s.execute(text(
            "select cfg_value, updated_by from flow_settings "
            "where cfg_key='ADMIN_PASSCODE'"))).first()
    return (row[0] or "", row[1] or "") if row else ("", "")


async def _tenant_names() -> dict[str, str]:
    async with task_db.session() as s:
        rows = (await s.execute(select(FlowTenantRow.tenant_id, FlowTenantRow.name))).all()
    return {r[0]: (r[1] or "") for r in rows}


def bootstrap_admin_name() -> str:
    """第一个超管账号叫什么：``ADMIN_USERNAME`` 环境变量 > :data:`DEFAULT_ADMIN_USERNAME`。

    界面首次引导（``api/admin.py`` 的 ``set_passcode``）、老库迁移（:func:`migrate_legacy`）、
    运维出口（``scripts/reset_passcode.py``）三条路都调这一个函数 —— 这个默认值以前在设置中心
    SPEC 里也有一份，两处各数一遍迟早漂成两个名字。"""
    import os

    return _safe_username(os.environ.get("ADMIN_USERNAME") or "") or DEFAULT_ADMIN_USERNAME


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
