# -*- coding: utf-8 -*-
"""租户管理员账号：一家租户一个管理口令，和超管口令同一套形状。

为什么不复用 ``qk-`` 租户密钥
--------------------------
那把钥匙是**机器调用**用的。人和机器共用一把就有两件事躲不掉：

1. 轮换密钥（怀疑泄漏时的标准动作）会把正在用后台的管理员一起踢下线；
2. 密钥在库里存的是哈希、只在发放时回显一次，没法像口令那样「输错就再试」。

所以这里单独一张 ``flow_admin_accounts``，存的也是 PBKDF2 加盐哈希 ——
和超管口令、租户密钥同一口径：**只写不读**，忘了就重置，读侧接口一律不回显。

为什么这一层不建进程缓存
----------------------
``admin_sessions`` 那层每个请求都要验会话，所以整表进内存；**账号只在登录那一刻用一次**，
一次 SELECT 换一次登录，加缓存只会多一个「改了口令但缓存里还是旧哈希」的时延口径。
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import select

from common import settings
from common import task_db
from common.task_db import FlowAdminAccountRow, utcnow


class AccountError(ValueError):
    """账号操作不合格（租户不存在、口令为空、登录名撞重）。消息里不带任何口令。"""


def clean_username(value: str) -> str:
    """登录名的写法闸门：长度 2~64，允许字母数字与 ``. _ - @``，不许有空白。

    为什么要在这一层管而不是前端管：这是唯一会被拿去当键用的用户输入，
    前后端各判一遍迟早漂；也是在这里挡掉空串和纯空白，免得出现两个「看起来不一样」
    其实同一个的账号。
    """
    v = (value or "").strip()
    if not v:
        return ""
    if len(v) < 2 or len(v) > 64:
        raise AccountError("登录名长度要在 2~64 之间")
    if any(c.isspace() for c in v):
        raise AccountError("登录名不能含空格")
    if not all(c.isalnum() or c in "._-@" for c in v):
        raise AccountError("登录名只能用字母、数字和 . _ - @")
    return v


async def set_passcode(tenant_id: str, plain: str, updated_by: str = "admin",
                       username: str | None = None) -> dict[str, Any]:
    """给这一家设/改管理口令：算完 PBKDF2 再落库，原文不进 DB、不进日志、不返回。

    幂等写走方言分支（和 ``settings._upsert``、步骤表同一套做法）：MySQL 是
    ``ON DUPLICATE KEY UPDATE`` + ``stmt.inserted``，SQLite 是 ``ON CONFLICT DO UPDATE``
    + ``stmt.excluded`` —— 两个方言对象暴露的别名不一样，不能混用。
    """
    from sqlalchemy.dialects import mysql, sqlite

    tid = (tenant_id or "").strip()
    if not tid:
        raise AccountError("缺少租户 ID")
    if not (plain or "").strip():
        raise AccountError("管理口令不能为空")
    uname = clean_username(username or "")
    if username is None:
        # 没传这一格 = 不动已有登录名（重置口令不该顺手把人家的账号名改了）
        uname = (await _raw_username(tid)) if (await get(tid)) else ""
    if uname:
        holder = await _owner_of_username(uname)
        if holder and holder != tid:
            raise AccountError(f"登录名「{uname}」已经属于另一家租户（{holder}）")
    values = {"tenant_id": tid, "passcode_hash": settings.hash_passcode(plain),
              "enabled": 1, "updated_by": updated_by}
    if uname:
        values["username"] = uname
    dialect = task_db.dialect_name()
    async with task_db.session() as s:
        if dialect == "mysql":
            stmt = mysql.insert(FlowAdminAccountRow).values(**values)
            upd = {"passcode_hash": stmt.inserted.passcode_hash,
                   "enabled": stmt.inserted.enabled,
                   "updated_by": stmt.inserted.updated_by}
            if uname:
                upd["username"] = stmt.inserted.username
            stmt = stmt.on_duplicate_key_update(**upd)
        elif dialect == "sqlite":
            stmt = sqlite.insert(FlowAdminAccountRow).values(**values)
            upd = {"passcode_hash": stmt.excluded.passcode_hash,
                   "enabled": stmt.excluded.enabled,
                   "updated_by": stmt.excluded.updated_by}
            if uname:
                upd["username"] = stmt.excluded.username
            stmt = stmt.on_conflict_do_update(index_elements=["tenant_id"], set_=upd)
        else:
            raise AccountError(f"不支持的数据库方言: {dialect}")
        await s.execute(stmt)
        await s.commit()
        out = await get(tid)
    return out


async def verify(tenant_id: str, plain: str) -> bool:
    """这一家的管理口令对不对。租户没设过账号、或已停用，都回 False（不区分原因）。"""
    tid = (tenant_id or "").strip()
    if not tid:
        return False
    async with task_db.session() as s:
        row = await s.get(FlowAdminAccountRow, tid)
    if row is None or not int(row.enabled or 0):
        return False
    return settings.verify_passcode(row.passcode_hash, plain or "")


async def passcode_hash(tenant_id: str) -> str:
    """这一家当前生效的口令哈希；账号不存在或已停用回空串。

    这是**内部**取法，只给登录那一次比对用 —— 任何读侧接口都不许把它塞进响应：
    哈希本身可以离线爆破，超管口令那一格也是同一口径（``settings.passcode_hash`` 只在内层用）。
    """
    tid = (tenant_id or "").strip()
    async with task_db.session() as s:
        row = await s.get(FlowAdminAccountRow, tid)
    if row is None or not int(row.enabled or 0):
        return ""
    return row.passcode_hash or ""


async def _raw_username(tenant_id: str) -> str:
    async with task_db.session() as s:
        row = await s.get(FlowAdminAccountRow, (tenant_id or "").strip())
    return (row.username or "") if row is not None else ""


async def _owner_of_username(username: str) -> str:
    """这个登录名属于哪家租户；没有就回空串。"""
    async with task_db.session() as s:
        row = (await s.execute(
            select(FlowAdminAccountRow).where(
                FlowAdminAccountRow.username == (username or "").strip())
        )).scalars().first()
    return row.tenant_id if row is not None else ""


async def resolve_login(username: str) -> dict[str, Any] | None:
    """按登录名取账号（登录那一步用）。"""
    uname = (username or "").strip()
    if not uname:
        return None
    async with task_db.session() as s:
        row = (await s.execute(
            select(FlowAdminAccountRow).where(FlowAdminAccountRow.username == uname)
        )).scalars().first()
    return None if row is None else _public(row)


async def passcode_hash_of_username(username: str) -> tuple[str, str]:
    """``(租户ID, 口令哈希)``；账号不存在或已停用都回 ``("", "")``。

    停用为什么不回哈希：那等于「名字对、口令也对」还能登进来，停用这一格就成了装饰。
    """
    uname = (username or "").strip()
    if not uname:
        return "", ""
    async with task_db.session() as s:
        row = (await s.execute(
            select(FlowAdminAccountRow).where(FlowAdminAccountRow.username == uname)
        )).scalars().first()
    if row is None or not int(row.enabled or 0):
        return "", ""
    return row.tenant_id, row.passcode_hash or ""


async def get(tenant_id: str) -> dict[str, Any] | None:
    """这一家账号的状态（**不含哈希**）：登录页与「租户与密钥」那一屏读的是这份。"""
    async with task_db.session() as s:
        row = await s.get(FlowAdminAccountRow, (tenant_id or "").strip())
    return None if row is None else _public(row)


async def list_all() -> list[dict[str, Any]]:
    async with task_db.session() as s:
        rows = (await s.execute(select(FlowAdminAccountRow))).scalars().all()
    return [_public(r) for r in rows]


async def set_enabled(tenant_id: str, enabled: bool) -> dict[str, Any] | None:
    """停用不删数据：口令哈希留着，重新启用就能登。停用同时该撤销这家的会话。"""
    from sqlalchemy import update

    async with task_db.session() as s:
        await s.execute(
            update(FlowAdminAccountRow)
            .where(FlowAdminAccountRow.tenant_id == (tenant_id or "").strip())
            .values(enabled=1 if enabled else 0, updated_at=utcnow()))
        await s.commit()
    return await get(tenant_id)


async def remove(tenant_id: str) -> int:
    """删租户时顺手清账号，留一行指向已经不存在的租户的哈希没有意义。"""
    from sqlalchemy import delete

    async with task_db.session() as s:
        r = await s.execute(
            delete(FlowAdminAccountRow).where(
                FlowAdminAccountRow.tenant_id == (tenant_id or "").strip()))
        await s.commit()
    return r.rowcount or 0


def _public(r: FlowAdminAccountRow) -> dict[str, Any]:
    return {
        "tenant_id": r.tenant_id,
        "username": r.username or "",
        "enabled": bool(int(r.enabled or 0)),
        "updated_by": r.updated_by or "",
        "created_at": r.created_at.isoformat(timespec="seconds") if r.created_at else "",
        "updated_at": r.updated_at.isoformat(timespec="seconds") if r.updated_at else "",
    }
