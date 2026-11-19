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
    """账号操作不合格（租户不存在、口令为空）。消息里不带任何口令。"""


async def set_passcode(tenant_id: str, plain: str, updated_by: str = "admin") -> dict[str, Any]:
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
    values = {"tenant_id": tid, "passcode_hash": settings.hash_passcode(plain),
              "enabled": 1, "updated_by": updated_by}
    dialect = task_db.dialect_name()
    async with task_db.session() as s:
        if dialect == "mysql":
            stmt = mysql.insert(FlowAdminAccountRow).values(**values)
            stmt = stmt.on_duplicate_key_update(
                passcode_hash=stmt.inserted.passcode_hash, enabled=stmt.inserted.enabled,
                updated_by=stmt.inserted.updated_by)
        elif dialect == "sqlite":
            stmt = sqlite.insert(FlowAdminAccountRow).values(**values)
            stmt = stmt.on_conflict_do_update(
                index_elements=["tenant_id"],
                set_={"passcode_hash": stmt.excluded.passcode_hash,
                      "enabled": stmt.excluded.enabled,
                      "updated_by": stmt.excluded.updated_by})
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
        "enabled": bool(int(r.enabled or 0)),
        "updated_by": r.updated_by or "",
        "created_at": r.created_at.isoformat(timespec="seconds") if r.created_at else "",
        "updated_at": r.updated_at.isoformat(timespec="seconds") if r.updated_at else "",
    }
