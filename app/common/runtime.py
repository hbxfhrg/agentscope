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
    # 引导口令：库里还没有口令时，拿 .env 的 ADMIN_PASSCODE 建一个。
    # ``settings.ensure_passcode()`` 本来就是为这一步写的，但全仓库没人调用它 ——
    # 结果是「新库 + .env 明明写了口令」的部署（宏视那台就是这样）打开后台还是
    # 「首次使用」那一屏。库里已有口令就一概不动：改 env 不该把已设过的口令顶掉。
    # 一家多把钥匙（11-19）：老列里那把先搬进 flow_tenant_keys，否则升级后
    # 现存的调用方一把都认不出来 —— 那不是「结构没对齐」，是全线 401。
    from common import tenants as _tenants

    moved = await _tenants.migrate_legacy_keys()
    if moved:
        print(f"[runtime] 已把 {moved} 家租户的老钥匙搬进 flow_tenant_keys（幂等，跑过就不再搬）",
              flush=True)

    bootstrap = (os.environ.get("ADMIN_PASSCODE") or "").strip()
    # 引导只在「库里还没有超管账号」时跑：11-21 之后超管口令的真相落在
    # flow_login_accounts 那一行上，拿 env 覆盖它等于让一次重启改掉了别人手动改过的密码。
    from common import admin_accounts as _accounts

    if bootstrap and not await _accounts.list_admins():
        if await settings.ensure_passcode(bootstrap):
            print("[runtime] 后台口令由 .env 引导写入（库里原先没有超管账号）", flush=True)

    # 登录账号（11-21）：老库上的两份口令真相搬进 flow_login_accounts ——
    # 上一版一家一行的租户管理口令，和设置中心里的超管哈希。不搬的话登录名必填之后
    # 现存的账号一个都登不进来（那不是「结构没对齐」，是全线锁在门外）。
    moved = await _accounts.migrate_legacy()
    if any(moved.values()):
        print(f"[runtime] 登录账号迁移完成: 租户账号 {moved['tenant_accounts']} 个、"
              f"超管账号 {moved['admin_accounts']} 个、"
              f"旧的 flow_settings.ADMIN_PASSCODE 删掉 {moved['legacy_settings_rows_dropped']} 行"
              f"（幂等，跑过就不再搬）", flush=True)
    # 提示词分段覆盖和设置中心一个节奏：启动读一遍，之后靠 TTL 跟上页面上的改动
    await prompt_overrides.load(force=True)
    from common import models

    await models.load(force=True)

    if not _enabled():
        # env 或设置里任一关掉都不拉协程：接口照常登记任务，等运行时开回来再执行
        print("[runtime] FLOW_RUNTIME=off，仅接口模式（不启动 worker/回调；库仍可用）", flush=True)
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
    global _runtime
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
