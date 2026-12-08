# -*- coding: utf-8 -*-
"""租户（调用方）身份层：发钥匙、认钥匙、按家数账。

为什么要这一层
--------------
``flow_tasks.user_id`` 是调用方在请求体里自己填的，填什么都不校验；全局只有一把
``API_KEY``，两家共用就等于没人知道「这条任务是谁跑的」。运维问「后面是谁调的、
调的哪个方法、消耗多少」，今天只有中间那半（``flow_type``）答得上来。

四把尺子
--------
**钥匙本身就是凭证**：租户密钥形状为 ``qk-`` + 32 位十六进制，库里只存 SHA-256
哈希和一个用于认人的前缀，明文只在发放/轮换那一次返回。不再造第二种 token ——
鉴权那侧只需要「拿这个字符串查出一行」，命中就是这一家，查不出来就是 401。

**归属由服务端写死**：``flow_tasks.tenant_id`` 只从鉴权解析出来的那一行写，请求体
里的 ``user_id`` 之类一律不参与。否则谁都能把自己的账单挂到别人头上。

**全局 ``API_KEY`` 继续有效**：它是后台自己的凭证，走这条路的任务 ``tenant_id``
为 NULL，运维中心显示成「后台/未登记」。历史任务永远补不出归属，那一列空着不是
bug，是那时候真的没记。

**行不删**：停用只改 ``status`` + ``disabled_at``，轮换只覆盖哈希。删行会让老任务
上的归属查不到名字，账单变成一堆匿名 ID。

读侧为什么整表进内存
--------------------
租户是「几家调用方」这个量级，不是「几个用户」这个量级。鉴权每个请求都要认一次
钥匙，一次 ``SELECT`` 在开发库上是 ~25ms，比业务本身还慢，所以 :func:`load` 把
整张表读进进程缓存（TTL 5 秒，和设置中心、分段覆盖同一节奏）。代价是**停用一把
钥匙最迟 5 秒后才全网生效**；本进程的写操作会立刻让缓存失效，跨进程只等 TTL。
"""
from __future__ import annotations

import hashlib
import secrets
import time
from datetime import datetime
from typing import Any

from sqlalchemy import Integer, and_, case, cast, func, literal_column, select, update

from common import task_db
from common.task_db import (
    FAILED,
    FlowTaskRow,
    FlowTaskStepRow,
    FlowTenantKeyRow,
    FlowTenantRow,
    SUCCEEDED,
    utcnow,
)

# 一把钥匙的两种状态。revoked 不删行：老任务上的归属、账单要能一直查下去。
KEY_ENABLED = "enabled"
KEY_REVOKED = "revoked"

KEY_PREFIX = "qk-"
#: 前缀 + 16 字节随机数（32 位十六进制）：够短好贴进对接文档，也够长不用防碰撞。
KEY_HEX_CHARS = 32
STATUS_ENABLED = "enabled"
STATUS_DISABLED = "disabled"
STATUSES = (STATUS_ENABLED, STATUS_DISABLED)
MAX_NAME_CHARS = 64
MAX_CONTACT_CHARS = 128
MAX_NOTE_CHARS = 255

# 认钥匙是热路径：距上次写 last_used_at 不足这个秒数就跳过这次写。否则每个请求多
# 一次 UPDATE（开发库实测队列上限 ~180 q/s，全砸在同一行同一列上）。
TOUCH_MIN_SECS = 60.0

_TTL = 5.0
# key_hash -> 公开视图（没有 key_hash 本身）。整表一起换，不做单行淘汰，
# 免得出现「名字是新的、状态还是旧的」这种半新半旧的判定。
_cache: dict[str, dict[str, Any]] = {}
_loaded_at = 0.0
_touch_at: dict[str, float] = {}


class TenantError(ValueError):
    """写侧校验失败；接口层把它换成给后台看的那句话，不往外抛栈。"""


# ---------------------------------------------------------------------------
# 钥匙
# ---------------------------------------------------------------------------

def new_key() -> str:
    """一把新的租户密钥明文（只在发放 / 轮换那一次的返回值里出现）。"""
    return KEY_PREFIX + secrets.token_hex(KEY_HEX_CHARS // 2)


def hash_key(plaintext: str) -> str:
    return hashlib.sha256(str(plaintext).encode("utf-8")).hexdigest()


def key_hint(plaintext: str) -> str:
    """后台列表上认人用的前缀（``qk-1a2b3c4d5``）—— 不是凭证的一部分。"""
    return str(plaintext)[:11]


# ---------------------------------------------------------------------------
# 读
# ---------------------------------------------------------------------------

def _public(r: FlowTenantRow) -> dict[str, Any]:
    return {
        "tenant_id": r.tenant_id,
        "name": r.name,
        "status": r.status,
        "key_hint": r.key_hint or "",
        "contact": r.contact or "",
        "note": r.note or "",
        # 功能位原样带出（逗号串）：鉴权那一道要按它判，界面那份清单由
        # common/tenant_features.py 现算，不在这里再拼一遍。
        "capabilities": r.capabilities or "",
        "created_by": r.created_by or "",
        "created_at": r.created_at,
        "updated_at": r.updated_at,
        "disabled_at": r.disabled_at,
        "last_used_at": r.last_used_at,
    }


async def load(force: bool = False) -> dict[str, dict[str, Any]]:
    """整表读进缓存，返回 ``key_hash -> 这一家的公开视图 + 这把钥匙的信息``；TTL 内不重复查库。

    11-19 起认钥匙**只读 ``flow_tenant_keys``**：一家可以多把，每把单独停用。
    ``flow_tenants.key_hash`` 那两列还在写，但只是遗留镜像（列是 NOT NULL + 唯一索引，
    而开发库账号缺 ALTER，删列要等 DMS 窗口），读它的路径一条都不剩 —— 这样「镜像」
    不会变成第二份事实：就算镜像漂了，鉴权也不看它。
    """
    global _loaded_at
    if not force and (time.monotonic() - _loaded_at) < _TTL:
        return _cache
    async with task_db.session() as s:
        tenants_rows = list((await s.scalars(select(FlowTenantRow))).all())
        key_rows = list((await s.scalars(select(FlowTenantKeyRow))).all())
    by_tenant = {r.tenant_id: r for r in tenants_rows}
    rebuilt: dict[str, dict[str, Any]] = {}
    for k in key_rows:
        t = by_tenant.get(k.tenant_id)
        if t is None:
            continue          # 钥匙指向一家已被删掉的租户：不认，也不报错
        view = _public(t)
        # ``key_hint`` 用这把钥匙自己的前缀，不用租户行上那列：一家多把之后，
        # 门户上「你手里这把是 qk-xxxx」必须就是这次请求用的那把，否则认人认错。
        view.update({"key_id": k.key_id, "key_label": k.label or "",
                     "key_status": k.status, "key_created_at": k.created_at,
                     "key_hint": k.key_hint or ""})
        rebuilt[k.key_hash] = view
    # 表本来为空时 rebuilt 也是空 dict；先赋值再置时间戳，别让空缓存被当成没加载过
    _cache.clear()
    _cache.update(rebuilt)
    _loaded_at = time.monotonic()
    return _cache


def invalidate() -> None:
    """让下一次 :func:`load` 立刻查库（写操作之后调用，本进程当场生效）。"""
    global _loaded_at
    _loaded_at = 0.0


async def resolve(key: str) -> dict[str, Any] | None:
    """按密钥明文认租户；只有 ``enabled`` 的行认得出，其余一律 ``None``。"""
    if not key:
        return None
    rec = (await load()).get(hash_key(key))
    if rec is None or rec["status"] != STATUS_ENABLED:
        return None
    if rec.get("key_status") != KEY_ENABLED:
        return None       # 这一家还在，但这把钥匙已被单独停用
    await _touch(rec["tenant_id"])
    await _touch_key(rec["key_id"])
    return rec


async def _touch(tenant_id: str) -> None:
    now = time.monotonic()
    if now - _touch_at.get(tenant_id, 0.0) < TOUCH_MIN_SECS:
        return
    _touch_at[tenant_id] = now
    async with task_db.session() as s:
        # 只动 last_used_at：updated_at 是「配置什么时候被改过」，被每次调用推着走
        # 就没了意义，所以这一列不参与 onupdate，写侧各函数自己填。
        await s.execute(
            update(FlowTenantRow)
            .where(FlowTenantRow.tenant_id == tenant_id)
            .values(last_used_at=utcnow())
        )
        await s.commit()


async def _touch_key(key_id: str) -> None:
    """按钥匙记一次使用：哪家在用、哪把在用，是两个问题。"""
    now = time.monotonic()
    if now - _touch_at.get("k" + key_id, 0.0) < TOUCH_MIN_SECS:
        return
    _touch_at["k" + key_id] = now
    async with task_db.session() as s:
        await s.execute(
            update(FlowTenantKeyRow)
            .where(FlowTenantKeyRow.key_id == key_id)
            .values(last_used_at=utcnow())
        )
        await s.commit()


def _key_public(k: FlowTenantKeyRow) -> dict[str, Any]:
    return {
        "key_id": k.key_id,
        "tenant_id": k.tenant_id,
        "label": k.label or "",
        "key_hint": k.key_hint or "",
        "status": k.status,
        "created_by": k.created_by or "",
        "created_at": k.created_at.isoformat(timespec="seconds") if k.created_at else "",
        "last_used_at": k.last_used_at.isoformat(timespec="seconds") if k.last_used_at else "",
        "revoked_at": k.revoked_at.isoformat(timespec="seconds") if k.revoked_at else "",
    }


async def list_keys(tenant_id: str) -> list[dict[str, Any]]:
    async with task_db.session() as s:
        rows = list((await s.scalars(
            select(FlowTenantKeyRow).where(FlowTenantKeyRow.tenant_id == tenant_id)
            .order_by(FlowTenantKeyRow.created_at)
        )).all())
    return [_key_public(k) for k in rows]


async def list_all_keys() -> dict[str, list[dict[str, Any]]]:
    """一次查回所有钥匙，按 ``tenant_id`` 分好：租户列表那一屏按家挂钥匙清单。

    为什么不在列表接口里一家查一次：十几家就是十几次往返，而开发库一次往返实测 ~200ms，
    那一屏会比业务接口还慢 —— 和 ``admin_tasks`` 早先踩过的同一个坑。
    """
    async with task_db.session() as s:
        rows = list((await s.scalars(
            select(FlowTenantKeyRow).order_by(FlowTenantKeyRow.created_at)
        )).all())
    out: dict[str, list[dict[str, Any]]] = {}
    for k in rows:
        out.setdefault(k.tenant_id, []).append(_key_public(k))
    return out


async def add_key(tenant_id: str, label: str = "",
                  created_by: str = "admin") -> tuple[dict[str, Any], str]:
    """给这一家再加一把钥匙。返回 ``(钥匙公开视图, 明文)``，明文只这一次给出。"""
    plaintext = new_key()
    row = FlowTenantKeyRow(
        key_id=secrets.token_hex(16),
        tenant_id=tenant_id,
        label=(label or "")[:MAX_NOTE_CHARS] or None,
        key_hash=hash_key(plaintext),
        key_hint=key_hint(plaintext),
        status=KEY_ENABLED,
        created_by=created_by,
        created_at=utcnow(),
    )
    async with task_db.session() as s:
        s.add(row)
        await s.commit()
    invalidate()
    return _key_public(row), plaintext


async def revoke_key(key_id: str) -> int:
    """停用一把钥匙。返回改了几行（0 = 已经不在了或早就停用）。"""
    async with task_db.session() as s:
        r = await s.execute(
            update(FlowTenantKeyRow)
            .where(FlowTenantKeyRow.key_id == (key_id or "").strip(),
                   FlowTenantKeyRow.status == KEY_ENABLED)
            .values(status=KEY_REVOKED, revoked_at=utcnow())
        )
        await s.commit()
    invalidate()
    return r.rowcount or 0


async def migrate_legacy_keys() -> int:
    """把老列里那把唯一钥匙搬进新表（幂等，启动时跑一次）。

    判据是「这家在新表里一行都没有」而不是「哈希对不上」：搬完之后老列继续被写，
    按哈希比对会把已经存在的钥匙再搬一遍，撞唯一索引。
    """
    moved = 0
    async with task_db.session() as s:
        tenants_rows = list((await s.scalars(select(FlowTenantRow))).all())
        have = {k.tenant_id for k in (await s.scalars(select(FlowTenantKeyRow))).all()}
        for t in tenants_rows:
            if t.tenant_id in have or not t.key_hash:
                continue
            s.add(FlowTenantKeyRow(
                key_id=secrets.token_hex(16), tenant_id=t.tenant_id,
                label="主密钥（迁移）", key_hash=t.key_hash, key_hint=t.key_hint,
                status=KEY_ENABLED if t.status == STATUS_ENABLED else KEY_REVOKED,
                created_by=t.created_by or "migration",
                created_at=t.created_at or utcnow(),
                last_used_at=t.last_used_at,
                revoked_at=t.disabled_at,
            ))
            moved += 1
        await s.commit()
    if moved:
        invalidate()
    return moved


async def get(tenant_id: str) -> dict[str, Any] | None:
    """按 tenant_id 取一行（直查库，不走缓存 —— 写侧要先读到旧值再改）。"""
    async with task_db.session() as s:
        row = await s.get(FlowTenantRow, tenant_id)
        return _public(row) if row is not None else None


async def list_tenants() -> list[dict[str, Any]]:
    async with task_db.session() as s:
        rows = list((await s.scalars(
            select(FlowTenantRow).order_by(FlowTenantRow.created_at.desc())
        )).all())
    return [_public(r) for r in rows]


async def name_map() -> dict[str, str]:
    """``tenant_id -> 租户名``，给列表页标「谁调的」用（吃缓存，不查库）。"""
    return {rec["tenant_id"]: rec["name"] for rec in (await load()).values()}


# ---------------------------------------------------------------------------
# 写
# ---------------------------------------------------------------------------

def _clean(value: Any, limit: int, what: str) -> str:
    text = str(value or "").strip()
    if len(text) > limit:
        raise TenantError(f"{what}太长了（{len(text)} 字，上限 {limit}）")
    return text


async def create(name: str, *, contact: str = "", note: str = "",
                 created_by: str = "") -> tuple[dict[str, Any], str]:
    """登记一家租户并发一把钥匙。返回 ``(租户信息, 密钥明文)`` —— 明文只回这一次。"""
    name = _clean(name, MAX_NAME_CHARS, "租户名")
    if not name:
        raise TenantError("租户名不能为空")
    contact = _clean(contact, MAX_CONTACT_CHARS, "对接人")
    note = _clean(note, MAX_NOTE_CHARS, "备注")
    if await _name_taken(name):
        raise TenantError(f"已经有叫「{name}」的租户了，换个名字或用改名")

    plaintext = new_key()
    now = utcnow()
    row = FlowTenantRow(
        tenant_id="tn_" + secrets.token_hex(8),
        name=name,
        key_hash=hash_key(plaintext),
        key_hint=key_hint(plaintext),
        status=STATUS_ENABLED,
        contact=contact or None,
        note=note or None,
        created_by=created_by or None,
        created_at=now,
        updated_at=now,
    )
    primary = FlowTenantKeyRow(
        key_id=secrets.token_hex(16), tenant_id=row.tenant_id, label="主密钥",
        key_hash=row.key_hash, key_hint=row.key_hint, status=KEY_ENABLED,
        created_by=created_by or "admin", created_at=now,
    )
    async with task_db.session() as s:
        s.add(row)
        s.add(primary)          # 认钥匙只读这张表，所以建家就必须落一行
        await s.commit()
        await s.refresh(row)
    invalidate()
    return _public(row), plaintext


async def _name_taken(name: str, *, except_id: str = "") -> bool:
    cond = [func.lower(FlowTenantRow.name) == name.lower()]
    if except_id:
        cond.append(FlowTenantRow.tenant_id != except_id)
    async with task_db.session() as s:
        return bool((await s.execute(
            select(func.count()).select_from(FlowTenantRow).where(*cond)
        )).scalar())


async def update_info(tenant_id: str, *, name: str | None = None,
                      contact: str | None = None, note: str | None = None,
                      capabilities: str | None = None,
                      ) -> dict[str, Any]:
    """改名 / 对接人 / 备注 / 功能位。不传的字段保持原样（传空串是「清空」，是明确意图）。"""
    if name is not None:
        name = _clean(name, MAX_NAME_CHARS, "租户名")
        if not name:
            raise TenantError("租户名不能为空")
        # 撞名先查，别开着写会话再查第二次（连接池只有 5 条，嵌套会话会自己排队）
        if await _name_taken(name, except_id=tenant_id):
            raise TenantError(f"已经有叫「{name}」的租户了")
    if contact is not None:
        contact = _clean(contact, MAX_CONTACT_CHARS, "对接人")
    if note is not None:
        note = _clean(note, MAX_NOTE_CHARS, "备注")
    if capabilities is not None:
        # 未知位在这里就被丢掉（见 tenant_features.clean）：勾错一格不该让整次保存失败，
        # 但也不能让一行「代码不认识的权限」留在库里。空串是合法的「一格都不开」。
        from common import tenant_features
        capabilities = tenant_features.clean(capabilities)
    async with task_db.session() as s:
        row = await s.get(FlowTenantRow, tenant_id)
        if row is None:
            raise TenantError(f"没有这家租户：{tenant_id}")
        if name is not None:
            row.name = name
        if contact is not None:
            row.contact = contact or None
        if note is not None:
            row.note = note or None
        if capabilities is not None:
            row.capabilities = capabilities
        row.updated_at = utcnow()
        await s.commit()
        await s.refresh(row)
        out = _public(row)
    invalidate()
    return out


async def set_status(tenant_id: str, status: str) -> dict[str, Any]:
    """启用 / 停用。停用后这把钥匙立刻（本进程）认不出，跨进程最迟 5 秒。"""
    if status not in STATUSES:
        raise TenantError(f"状态只能是 {' / '.join(STATUSES)}，收到 {status!r}")
    async with task_db.session() as s:
        row = await s.get(FlowTenantRow, tenant_id)
        if row is None:
            raise TenantError(f"没有这家租户：{tenant_id}")
        now = utcnow()
        row.status = status
        row.disabled_at = now if status == STATUS_DISABLED else None
        row.updated_at = now
        await s.commit()
        await s.refresh(row)
        out = _public(row)
    _touch_at.pop(tenant_id, None)  # 停用后马上再启用时不该被节流挡住写 last_used_at
    invalidate()
    return out


async def rotate_key(tenant_id: str) -> tuple[dict[str, Any], str]:
    """换主钥匙：**这家所有已停/在用的钥匙一起停用**，再发一把新的。

    老版只覆盖一列哈希，效果就是「旧钥匙当场认不出来」。多把并存之后要保住同一个语义，
    否则「轮换」在界面上看着做了、手里那把旧钥匙却还能调 —— 轮换的动机恰恰是怀疑泄露。
    想只停某一把，用 ``revoke_key``；想再加一把，用 ``add_key``。
    """
    plaintext = new_key()
    now = utcnow()
    async with task_db.session() as s:
        row = await s.get(FlowTenantRow, tenant_id)
        if row is None:
            raise TenantError(f"没有这家租户：{tenant_id}")
        row.key_hash = hash_key(plaintext)     # 遗留镜像，读路径不看它
        row.key_hint = key_hint(plaintext)
        row.updated_at = now
        await s.execute(
            update(FlowTenantKeyRow)
            .where(FlowTenantKeyRow.tenant_id == tenant_id,
                   FlowTenantKeyRow.status == KEY_ENABLED)
            .values(status=KEY_REVOKED, revoked_at=now)
        )
        s.add(FlowTenantKeyRow(
            key_id=secrets.token_hex(16), tenant_id=tenant_id, label="主密钥（轮换）",
            key_hash=row.key_hash, key_hint=row.key_hint, status=KEY_ENABLED,
            created_by="admin", created_at=now,
        ))
        await s.commit()
        await s.refresh(row)
        out = _public(row)
    invalidate()
    return out, plaintext


# ---------------------------------------------------------------------------
# 按家数账
# ---------------------------------------------------------------------------

def _duration_ms():
    """``finished_at - started_at`` 的合计表达式（毫秒）。

    两种库的日期差不通用：MySQL 用 ``TIMESTAMPDIFF``，SQLite 只有 ``julianday``。
    这里是只读报表里的一列，不碰绑定参数，所以按方言分支；模块头上「时间全部由
    Python 侧算」那条约定讲的是**写入**，读侧聚合没有第二个办法 —— 逐行拉回 Python
    减一次，开发库上是几万行网络往返。
    """
    if task_db.dialect_name() == "mysql":
        return func.timestampdiff(
            literal_column("MICROSECOND"),
            FlowTaskRow.started_at, FlowTaskRow.finished_at,
        ) / 1000.0
    # SQLite 不能用 julianday 相减：那是个 ~2.46e6 的浮点日数，双精度只有 15~16 位有效数字，
    # 换算回毫秒后单行误差就有 ±0.1ms，报表里四行相加能差到 0.6ms —— 测线上表现为
    # 「50000 偶尔读成 49999」这种查半天的假故障（全量里撞过一次，单跑三条全绿）。
    # 换成秒数 ×1000 加毫秒段，全程整数，读一次准一次。
    def _ms(col: Any):
        # %s 是整秒（小数部分截断），%f 是「SS.SSS」—— 取后三位当毫秒，全程整数。
        # 不用 %L：那不是 SQLite 的替换码，SQLite 给它返回 NULL，整条表达式跟着变 NULL
        # （12-08 我先试了 %L，报表那一格直接读成 0，测线当场照出来）。
        secs = cast(func.strftime("%s", col), Integer)
        milli = cast(func.substr(func.strftime("%f", col), 4, 3), Integer)
        return secs * 1000 + milli

    return _ms(FlowTaskRow.finished_at) - _ms(FlowTaskRow.started_at)


def _range_cond(created_from: datetime | None,
                created_to: datetime | None) -> list[Any]:
    cond = []
    if created_from:
        cond.append(FlowTaskRow.created_at >= created_from)
    if created_to:
        cond.append(FlowTaskRow.created_at < created_to)
    return cond


#: 一格里放什么：条数、终态数、成功率、执行耗时合计、token 合计、步骤字节合计、按流程拆分
async def usage_by_tenant(*, created_from: datetime | None = None,
                          created_to: datetime | None = None,
                          ) -> dict[str, dict[str, Any]]:
    """按租户汇总一段时间的调用情况；``key`` 为空串代表「后台 / 未登记」。

    「消耗」有两类：跑量（条数、成功率、执行耗时合计、步骤正文的字节数）和钱的前半
    段（模型调用次数 + 四格 token，来自 ``flow_tasks.usage_*``）。后者只到 token 为止：
    换算成钱还差一张价目表，今天没有，就不在这里编一个数。
    """
    cond = _range_cond(created_from, created_to)
    where = and_(*cond) if cond else True
    out: dict[str, dict[str, Any]] = {}

    async with task_db.session() as s:
        for (tid, n, ok, bad, ms, last,
             tok_in, tok_out, tok_cached, calls) in (await s.execute(
            select(FlowTaskRow.tenant_id, func.count(),
                   func.sum(case((FlowTaskRow.status == SUCCEEDED, 1), else_=0)),
                   func.sum(case((FlowTaskRow.status == FAILED, 1), else_=0)),
                   func.sum(_duration_ms()),
                   func.max(FlowTaskRow.created_at),
                   func.sum(FlowTaskRow.usage_prompt_tokens),
                   func.sum(FlowTaskRow.usage_completion_tokens),
                   func.sum(FlowTaskRow.usage_cached_tokens),
                   func.sum(FlowTaskRow.usage_calls))
            .where(where).group_by(FlowTaskRow.tenant_id)
        )).all():
            key = tid or ""
            done = int(ok or 0) + int(bad or 0)
            out[key] = {**empty_usage(), "tasks": int(n or 0), "succeeded": int(ok or 0),
                        "failed": int(bad or 0), "duration_ms": round(float(ms or 0)),
                        "last_created_at": last,
                        "tokens_prompt": int(tok_in or 0),
                        "tokens_completion": int(tok_out or 0),
                        "tokens_cached": int(tok_cached or 0),
                        "llm_calls": int(calls or 0),
                        # 成功率只在「有终态任务」时给数，一条没跑完时是 None 而不是
                        # 0% —— 把「还没结果」显示成「全失败」是最容易误判的一格。
                        "success_rate": (round(int(ok or 0) / done, 4)
                                         if done else None)}

        rows = list((await s.execute(
            select(FlowTaskRow.tenant_id, FlowTaskRow.flow_type, func.count())
            .where(where).group_by(FlowTaskRow.tenant_id, FlowTaskRow.flow_type)
            .order_by(func.count().desc())
        )).all())
        for tid, flow, n in rows:
            out.setdefault(tid or "", empty_usage())["flows"][flow] = int(n or 0)

        for tid, n, raw, stored in (await s.execute(
            select(FlowTaskRow.tenant_id, func.count(),
                   func.sum(FlowTaskStepRow.raw_bytes),
                   func.sum(FlowTaskStepRow.stored_bytes))
            .select_from(FlowTaskStepRow)
            .join(FlowTaskRow, FlowTaskRow.task_id == FlowTaskStepRow.task_id)
            .where(where).group_by(FlowTaskRow.tenant_id)
        )).all():
            cell = out.setdefault(tid or "", empty_usage())
            cell["step_rows"] = int(n or 0)
            cell["step_raw_bytes"] = int(raw or 0)
            cell["step_stored_bytes"] = int(stored or 0)

    return out


async def usage_for(tenant_id: str | None, *, created_from: datetime | None = None,
                    created_to: datetime | None = None) -> dict[str, Any]:
    """单家租户的汇总（门户页那一屏）。``tenant_id=None`` 是「全部门加后台」。"""
    all_of = await usage_by_tenant(created_from=created_from, created_to=created_to)
    if tenant_id is not None:
        return {**empty_usage(), **all_of.get(tenant_id, {})}
    merged = empty_usage()
    for cell in all_of.values():
        for k in ("tasks", "succeeded", "failed", "duration_ms", "step_rows",
                  "step_raw_bytes", "step_stored_bytes", "tokens_prompt",
                  "tokens_completion", "tokens_cached", "llm_calls"):
            merged[k] += cell[k]
        for flow, n in cell["flows"].items():
            merged["flows"][flow] = merged["flows"].get(flow, 0) + n
        last = cell["last_created_at"]
        if last and (not merged["last_created_at"] or last > merged["last_created_at"]):
            merged["last_created_at"] = last
    done = merged["succeeded"] + merged["failed"]
    merged["success_rate"] = round(merged["succeeded"] / done, 4) if done else None
    return merged


def empty_usage() -> dict[str, Any]:
    return {"tasks": 0, "succeeded": 0, "failed": 0, "success_rate": None,
            "duration_ms": 0, "step_rows": 0, "step_raw_bytes": 0,
            "step_stored_bytes": 0, "tokens_prompt": 0, "tokens_completion": 0,
            "tokens_cached": 0, "llm_calls": 0,
            "flows": {}, "last_created_at": None}
