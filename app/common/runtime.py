# -*- coding: utf-8 -*-
"""运行时装配：把任务库、worker 池、sweeper、回调投递器绑到 FastAPI 生命周期上。

挂载方式说明
------------
本仓库的 FastAPI/Starlette 版本（fastapi 0.150 / starlette 1.9）**已经删掉了
``app.add_event_handler``**，而 ``create_app`` 用的是自定义 ``lifespan``，
所以启动钩子只能包在 ``app.router.lifespan_context`` 外面（见 app/main.py）。
"""
import asyncio
import os
from typing import Any

from common import callback as callback_mod
from common import flow_store, prompt_overrides, task_db, task_repo
from common.worker import FlowWorkerPool, Sweeper


class Runtime:
    def __init__(self, pool: FlowWorkerPool, sweeper: Sweeper, dispatcher) -> None:
        self.pool = pool
        self.sweeper = sweeper
        self.dispatcher = dispatcher
        self.started_at = task_db.utcnow()

    def status(self) -> dict[str, Any]:
        return {
            "node_id": self.pool.node_id,
            "concurrency": self.pool.concurrency,
            "lease_secs": self.pool.lease_secs,
            "running": len(self.pool._live),
            "completed": self.pool.completed,
            "failed": self.pool.failed,
            "db": task_db.db_url().split("://", 1)[0],
            "store": flow_store.store_kind(),
            "callbacks_delivered": self.dispatcher.delivered,
            "callbacks_failed": self.dispatcher.failed,
        }


_runtime: Runtime | None = None
# FLOW_RUNTIME=off 时唯一在跑的后台协程：只做保留窗清理，不带 worker/回调。
_offline_sweeper: Sweeper | None = None


def retention_running() -> bool:
    """清理这一样现在有没有人跑（on 模式跟着 Runtime 走，off 模式看离线那一把）。

    给后台读数用：`get_runtime()` 在 off 模式下**故意**还是 None（``api/recognize.py``
    与 ``api/tasks.py`` 拿它判「有没有执行者」，把它变成非 None 会让接口改行为），
    所以这一格要单独问。
    """
    return _offline_sweeper is not None or _runtime is not None


async def _start_offline_retention() -> None:
    global _offline_sweeper
    if _offline_sweeper is not None:
        return
    _offline_sweeper = Sweeper(retention_only=True)
    await _offline_sweeper.start()


def _enabled() -> bool:
    from common import settings

    return settings.get_bool("FLOW_RUNTIME")


async def start_runtime() -> Runtime | None:
    """初始化任务库并拉起后台协程。幂等。"""
    global _runtime
    if _runtime is not None:
        return _runtime
    from common import settings

    # 库先连上：设置中心、「任务运维」接口、任务登记都靠它，和跑不跑后台协程无关。
    # （以前这里先判 FLOW_RUNTIME 就 return，接口模式下 flow_settings 压根没建表，
    #  管理页全部 500 —— 关掉运行时只是不拉 worker，不该把库也关掉。）
    await task_db.init_db()
    await settings.load(force=True)
    # 一家多把钥匙（11-19）：老列里那把先搬进 flow_tenant_keys，否则升级后
    # 现存的调用方一把都认不出来 —— 那不是「结构没对齐」，是全线 401。
    #
    # 登录账号的那次搬家（11-21）不在这儿：它读的是已经废弃的 flow_admin_accounts 和
    # flow_settings.ADMIN_PASSCODE，留在启动路径上就等于让运行期一直认识那两份旧真相。
    # 2026-11-22 挪进 scripts/migrate_login_accounts.py —— 老库升级时跑一次（先预演、
    # 可导出、--apply 才写），新库根本碰不到这条。
    from common import tenants as _tenants

    moved = await _tenants.migrate_legacy_keys()
    if moved:
        print(f"[runtime] 已把 {moved} 家租户的老钥匙搬进 flow_tenant_keys（幂等，跑过就不再搬）",
              flush=True)

    # 提示词分段覆盖和设置中心一个节奏：启动读一遍，之后靠 TTL 跟上页面上的改动
    await prompt_overrides.load(force=True)
    from common import models

    await models.load(force=True)

    if not _enabled():
        # env 或设置里任一关掉都不拉协程：接口照常登记任务，等运行时开回来再执行。
        # 但**保留窗的清理不能跟着停**：那种机器一样在往库里写事件、往 uploads/ 传图，
        # 停掉清理等于「只进不出」，而它跟"谁来执行任务"本来就是两件事（见 Sweeper 的
        # retention_only）。多实例同时清也是幂等的 —— 删的是同一批过期行/过期文件。
        await _start_offline_retention()
        print("[runtime] FLOW_RUNTIME=off，仅接口模式（不启动 worker/回调；库仍可用，"
              "保留窗清理照跑）", flush=True)
        return None

    flow_store.set_store(flow_store.DbStore(), "db")

    pool = FlowWorkerPool()
    sweeper = Sweeper()
    dispatcher = callback_mod.CallbackDispatcher()
    await pool.start()
    await sweeper.start()
    await dispatcher.start()

    # 启动即扫一遍：把上次进程遗留的 running/awaiting 之外的孤儿任务尽快唤醒
    stats = await task_repo.sweep_expired_leases()
    if any(stats.values()):
        print(f"[runtime] 启动时回收遗留任务: {stats}", flush=True)

    _runtime = Runtime(pool, sweeper, dispatcher)
    print(f"[runtime] 就绪: {_runtime.status()}", flush=True)
    return _runtime


async def stop_runtime(drain_secs: float | None = None) -> None:
    global _runtime, _offline_sweeper
    if _offline_sweeper is not None:
        await _offline_sweeper.stop()
        _offline_sweeper = None
    if _runtime is None:
        return
    if drain_secs is None:
        from common import settings

        drain_secs = settings.get_float("FLOW_SHUTDOWN_DRAIN_SECS")
    print(f"[runtime] 停机中，最多等在跑任务 {drain_secs:.0f}s ...", flush=True)
    # 顺序：先停投递/扫描（不再产生新副作用），再停 worker（会释放租约回 pending）
    await _runtime.dispatcher.stop()
    await _runtime.sweeper.stop()
    await _runtime.pool.stop(drain_secs=drain_secs)
    _runtime = None
    print("[runtime] 已停机", flush=True)


def get_runtime() -> Runtime | None:
    return _runtime


async def ensure_runtime() -> Runtime | None:
    """接口层调用：允许在 lifespan 未生效的环境里懒启动（如脚本、TestClient）。"""
    return await start_runtime()


async def await_terminal(
    task_id: str,
    timeout: float = 30.0,
    *,
    poll: float = 0.3,
    also_stop_on_awaiting: bool = True,
) -> task_db.FlowTaskRow | None:
    """轮询等任务到终态（或挂起）。给「同步语义」的接口用。

    用 DB 轮询而不是进程内事件：任务可能在另一个进程/节点上跑，进程内通知不可靠，
    而「DB 当真相」的前提就是任何观察者都从库里读同一份状态。
    """
    from common.task_db import AWAITING, TERMINAL

    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0.0, float(timeout))
    row = await task_repo.get(task_id)
    while row is not None:
        if row.status in TERMINAL:
            return row
        if also_stop_on_awaiting and row.status == AWAITING:
            return row
        if loop.time() >= deadline:
            return row  # 超时也照样返回当前快照，由调用方决定怎么报
        await asyncio.sleep(poll)
        row = await task_repo.get(task_id)
    return None
