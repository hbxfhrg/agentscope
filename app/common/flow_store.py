# -*- coding: utf-8 -*-
"""流程状态存储统一入口 —— 修掉「看板一个 store、接口一个 store」的历史 bug。

背景：原来 ``api/flow.py`` 与 ``common/flow_runner.py`` 各自 ``MockStore()`` 了一份，
两个入口跑的是同一份流程、却各自持有互不相通的断点与步骤结果：看板挂起的流程
接口侧续不了，反之亦然，trace 也存成两份。这里收敛成**一个进程内单例**，
并且默认落在 DB（``flow_task_steps``，一步一行）上，重启不丢。

接口与引擎原有的 ``MockStore`` 完全一致（has/get/put/mark_failed/snapshot），
所以 ``flows/engine.py`` 的执行逻辑一行都不用改。
"""
import gzip
import json
import os
from typing import Any

from sqlalchemy import and_, select, update

from common import task_db
from common.task_db import CANCELING, RUNNING, FlowTaskRow, FlowTaskStepRow, session

# 后台旁路步骤失败时写进 payload 的错误键，沿用引擎既有命名
_ERROR_SUFFIX = "__error"


def is_engine_internal(name: str) -> bool:
    """步骤表里不是业务输出的键：断点标记（``__suspend_index__`` 这类）+ 失败原因副本。

    读侧要把步骤表还原成引擎 ctx 时必须跳过它们，否则「有哪些步骤」这一问就混进了
    引擎自己的记账。
    """
    return name.startswith("__") or name.endswith(_ERROR_SUFFIX)


def _json_safe(val: Any, _depth: int = 0) -> Any:
    """把任意步骤返回值转成可 JSON 落库的结构。

    步骤函数可能返回 Path / datetime / 自定义对象（``StepResult.data`` 是 Any），
    直接塞进 JSON 列会在**写库那一刻**抛错、把整条流程打死。这里统一降级成
    ``str``，宁可丢一点类型，也不让一次落库失败毁掉长任务。
    """
    if val is None or isinstance(val, (bool, int, float, str)):
        return val
    if _depth > 12:  # 防御自引用结构
        return repr(val)
    if isinstance(val, dict):
        return {str(k): _json_safe(v, _depth + 1) for k, v in val.items()}
    if isinstance(val, (list, tuple, set)):
        return [_json_safe(v, _depth + 1) for v in val]
    try:
        return str(val)
    except Exception:  # pragma: no cover - 兜底中的兜底
        return "<unserializable>"


class MemoryStore:
    """进程内存储：只给单测和「运行时没起来」的极端场景用。"""

    def __init__(self) -> None:
        self._data: dict[str, dict] = {}

    async def has(self, fid: str, name: str) -> bool:
        return fid in self._data and name in self._data[fid]

    async def get(self, fid: str, name: str) -> Any:
        return self._data[fid][name]

    async def put(self, fid: str, name: str, val: Any) -> None:
        self._data.setdefault(fid, {})[name] = val

    async def mark_failed(self, fid: str, name: str, err: str) -> None:
        self._data.setdefault(fid, {})[f"{name}{_ERROR_SUFFIX}"] = err

    async def snapshot(self, fid: str) -> dict:
        return self._data.get(fid, {})

    async def open(self, fid: str, *, node_id: str | None = None) -> None:
        self._data.setdefault(fid, {})

    async def release(self, fid: str) -> None:
        self._data.pop(fid, None)


class DbStore:
    """DB 版存储：一步一行写 ``flow_task_steps``，只有租约持有者能写。

    写入是 write-through —— 每次 ``put`` 立刻落库。长任务最怕「跑完 9 步在第 10 步
    崩了，前 9 步只在内存里」，所以这里不做批量攒写：攒写的收益是几十次 INSERT 的
    量级（一条流程而已），代价却是崩溃后重跑全部步骤。

    与旧实现的区别：旧版把整份运行态塞在 ``flow_tasks.payload`` 一列里，第 k 步要连
    此前 k-1 步的结果一起重写（单步 150KB、9 步 ≈ 6.75MB 写放大，还和心跳抢同一行的
    行锁）。现在第 k 步只写自己那一行，主表上只剩一次轻量 ``updated_at`` touch 用来
    校验租约。
    """

    def __init__(self) -> None:
        # 只缓存「本进程已 open（即持有租约）」的任务；未持有的读一律走 DB，
        # 否则多节点部署时本地缓存会读到别的节点写之前的旧值。
        self._buf: dict[str, dict] = {}      # fid -> 已解压的步骤值
        self._names: dict[str, set[str]] = {}  # fid -> 该任务已有的步骤名（不含正文）
        self._owner: dict[str, str | None] = {}

    # -- 生命周期（worker 在抢到租约后 open，终态/挂起后 release） --
    async def open(self, fid: str, *, node_id: str | None = None) -> None:
        async with session() as s:
            names = set(
                (
                    await s.execute(
                        select(FlowTaskStepRow.step_name).where(
                            FlowTaskStepRow.task_id == fid
                        )
                    )
                )
                .scalars()
                .all()
            )
        self._buf[fid] = {}
        self._names[fid] = names
        self._owner[fid] = node_id

    async def release(self, fid: str) -> None:
        self._buf.pop(fid, None)
        self._names.pop(fid, None)
        self._owner.pop(fid, None)

    async def _touch_lease(self, fid: str) -> None:
        """主表上只更新 ``updated_at``：顺带确认自己仍是租约持有者。

        CANCELING 也算持有：用户点取消后任务仍在本 worker 手里等它协作退出，
        这里若只认 RUNNING，取消刚好落在步骤落库前就会抛 LeaseLost，worker 弃坑
        不写终态，任务永久卡在 canceling。与 heartbeat / save_progress / _finish
        同一口径。
        """
        from common.task_repo import LeaseLost

        node_id = self._owner.get(fid)
        cond = [FlowTaskRow.task_id == fid]
        if node_id is not None:
            cond += [FlowTaskRow.status.in_((RUNNING, CANCELING)),
                     FlowTaskRow.processing_node == node_id]
        async with session() as s:
            res = await s.execute(
                update(FlowTaskRow).where(and_(*cond)).values(
                    updated_at=task_db.utcnow()
                )
            )
            await s.commit()
        if node_id is not None and res.rowcount != 1:
            raise LeaseLost(f"任务 {fid} 租约已丢失，拒绝写入步骤结果")

    async def _write_step(self, fid: str, name: str, val: Any) -> None:
        safe = _json_safe(val)
        blob, encoding, raw, stored = _encode(safe)
        preview, truncated = _preview(safe)
        now = task_db.utcnow()
        cols = {
            "task_id": fid, "step_name": name, "data": blob, "encoding": encoding,
            "valuetype": _typeof(val), "raw_bytes": raw, "stored_bytes": stored,
            "preview": preview, "truncated": truncated,
            "created_at": now, "updated_at": now,
        }
        # created_at 只在首次插入时生效，覆盖写不能把「首次写入时间」改掉
        upd = {k: v for k, v in cols.items()
               if k not in ("task_id", "step_name", "created_at")}
        stmt = _upsert_stmt(task_db.dialect_name(), cols, upd)
        async with session() as s:
            if stmt is not None:
                await s.execute(stmt)   # 一条语句搞定「有则覆盖、无则插入」
            else:
                res = await s.execute(
                    update(FlowTaskStepRow)
                    .where(and_(FlowTaskStepRow.task_id == fid,
                                FlowTaskStepRow.step_name == name))
                    .values(**upd)
                )
                if res.rowcount == 0:
                    s.add(FlowTaskStepRow(**cols))
            await s.commit()

    async def _read_step(self, fid: str, name: str) -> Any:
        async with session() as s:
            row = (
                await s.execute(
                    select(FlowTaskStepRow).where(
                        and_(FlowTaskStepRow.task_id == fid,
                             FlowTaskStepRow.step_name == name)
                    )
                )
            ).scalar_one_or_none()
        if row is None:
            raise KeyError(f"{fid}.{name}")
        return _decode(row.data, row.encoding)

    # -- 引擎用到的五个方法 --
    async def has(self, fid: str, name: str) -> bool:
        if fid in self._names:
            return name in self._names[fid]
        async with session() as s:
            hit = await s.execute(
                select(FlowTaskStepRow.step_name).where(
                    and_(FlowTaskStepRow.task_id == fid,
                         FlowTaskStepRow.step_name == name)
                )
            )
        return hit.first() is not None

    async def get(self, fid: str, name: str) -> Any:
        buf = self._buf.get(fid)
        if buf is not None and name in buf:
            return buf[name]
        val = await self._read_step(fid, name)
        if buf is not None:
            buf[name] = val
            self._names.setdefault(fid, set()).add(name)
        return val

    async def put(self, fid: str, name: str, val: Any) -> None:
        await self._touch_lease(fid)
        await self._write_step(fid, name, val)
        self._buf.setdefault(fid, {})[name] = val
        self._names.setdefault(fid, set()).add(name)

    async def write_step(self, fid: str, name: str, val: Any) -> None:
        """不带租约校验写一步：只给「已挂起任务」的记账用（见 :meth:`DbStore.write_step`）。"""
        await self.put(fid, name, val)

    async def write_step(self, fid: str, name: str, val: Any) -> None:
        """写一步但**不校验租约**。

        为什么需要：`confirm_slot` 这类"客户在挂起屏上点了一下"的记账，发生在
        已经没有 worker 持有租约的时候（任务处于 awaiting）。走 ``put`` 会先
        ``_touch_lease``，那条路只在跑动中成立。这里只写自己那一行，
        不动主表、不碰别的步骤。
        """
        await self._write_step(fid, name, val)
        self._buf.setdefault(fid, {})[name] = val
        self._names.setdefault(fid, set()).add(name)

    async def mark_failed(self, fid: str, name: str, err: str) -> None:
        await self.put(fid, f"{name}{_ERROR_SUFFIX}", err)

    async def snapshot(self, fid: str) -> dict:
        """整份运行态（含正文），只在确实要一次性看全部步骤时用；大正文流程别滥用。"""
        if fid in self._buf and fid in self._names and self._names[fid] <= self._buf[fid].keys():
            return dict(self._buf[fid])
        async with session() as s:
            rows = (
                await s.execute(
                    select(FlowTaskStepRow).where(FlowTaskStepRow.task_id == fid)
                )
            ).scalars().all()
        data = {r.step_name: _decode(r.data, r.encoding) for r in rows}
        if fid in self._buf:
            self._buf[fid].update(data)
            self._names[fid] = set(data)
        return data


# ---------------------------------------------------------------------------
# 编解码：正文 gzip + 写入时算好预览
# ---------------------------------------------------------------------------

def _env_int(name: str, default: int) -> int:
    """取值走设置中心（DB 覆盖 env 覆盖默认），env 兜底保留给设置表还没建的时候。"""
    from common import settings

    if name in settings.SPEC:
        return settings.get_int(name)
    try:
        return int(os.getenv(name, "") or default)
    except ValueError:
        return default


def _encode(val: Any) -> tuple[bytes, str, int, int]:
    """步骤值 -> (入库字节, 编码, 原始字节, 入库字节数)。

    转写/大模型输出这类正文压缩比很高（3-5 倍），但几百字节的小结果压缩反而变大，
    所以只有超过 ``FLOW_STEP_GZIP_MIN`` 才压。
    """
    raw = json.dumps(val, ensure_ascii=False, default=str).encode("utf-8")
    if len(raw) >= _env_int("FLOW_STEP_GZIP_MIN", 2048):
        packed = gzip.compress(raw, 6)
        return packed, "gz", len(raw), len(packed)
    return raw, "json", len(raw), len(raw)


def _decode(blob: bytes, encoding: str) -> Any:
    if blob is None:
        return None
    raw = gzip.decompress(blob) if encoding == "gz" else blob
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception:  # pragma: no cover - 库里存的不是 JSON 时原样给回
        return raw.decode("utf-8", errors="replace")


def _preview(val: Any) -> tuple[str, int]:
    """写入时顺手算好的截断预览，返回 (预览文本, 是否截断)。

    看板/详情接口只读这一列，避免为了展示「这一步输出了什么」把 150KB 正文整个拉进
    内存再序列化给浏览器。超过 ``FLOW_STEP_PREVIEW_CHARS`` 就截断，全文另有端点取。
    """
    text = json.dumps(val, ensure_ascii=False, default=str)
    cap = _env_int("FLOW_STEP_PREVIEW_CHARS", 4096)
    if len(text) <= cap:
        return text, 0
    return text[:cap], 1


def _typeof(val: Any) -> str:
    """StepResult 的 valuetype 落在行上，省得读预览时还要解压正文。"""
    if isinstance(val, dict) and "valuetype" in val:
        return str(val.get("valuetype"))[:16]
    return type(val).__name__[:16]


def _upsert_stmt(dialect: str, cols: dict, upd: dict):
    """一步一行的「有则覆盖、无则插入」单条语句。

    原来先 UPDATE（``rowcount=0`` 说明是首写）再 INSERT，每步两次往返；公网 RDS 上
    一次往返 ~30ms，9 步就多花 ~0.27s。方言不认识的（既不是 mysql 也不是 sqlite）
    返回 ``None``，调用方退回那两条语句，行为不变。
    """
    if dialect == "mysql":
        from sqlalchemy.dialects.mysql import insert as mysql_insert

        stmt = mysql_insert(FlowTaskStepRow).values(**cols)
        return stmt.on_duplicate_key_update(
            **{k: getattr(stmt.inserted, k) for k in upd}
        )
    if dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        stmt = sqlite_insert(FlowTaskStepRow).values(**cols)
        return stmt.on_conflict_do_update(
            index_elements=["task_id", "step_name"], set_=upd
        )
    return None


# ---------------------------------------------------------------------------
# 进程内单例
# ---------------------------------------------------------------------------
_store: Any = None
_kind = ""


def get_store():
    """取全局 store。运行时未初始化则退回内存版（保证单测/脚本可独立跑）。"""
    global _store, _kind
    if _store is not None:
        return _store
    if os.getenv("FLOW_STORE_BACKEND", "db").lower() == "memory":
        _store, _kind = MemoryStore(), "memory"
    else:
        try:
            task_db.session()
            _store, _kind = DbStore(), "db"
        except RuntimeError:
            _store, _kind = MemoryStore(), "memory"
    return _store


def store_kind() -> str:
    get_store()
    return _kind


def set_store(store: Any, kind: str = "") -> None:
    """测试/启动时注入。"""
    global _store, _kind
    _store = store
    _kind = kind or ("memory" if isinstance(store, MemoryStore) else "db")
