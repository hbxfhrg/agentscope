# -*- coding: utf-8 -*-
"""流程 worker 池：从任务表抢租约、执行、刷进度、收尾。

为什么不是「提交即 asyncio.create_task」
----------------------------------------
提交起 task 的做法在短任务上没问题，长任务上有三个硬伤：进程重启全丢、无法限
并发（一波告警能把模型 QPS 打爆）、SSE 一断执行就成孤儿。这里改成「DB 是真相，
worker 是消费者」：

    提交 -> flow_tasks(pending) -> worker 抢租约 -> running -> 终态/awaiting

Redis/内存总线只用来「催一下」，丢消息最多晚一个轮询周期，不会丢任务。

关键机制
--------
* **租约 + 心跳**：worker 崩溃（``kill -9``、机器重启）后租约自然过期，
  sweeper 把它退回 pending 重跑；已完成步骤的结果在 flow_task_steps 里（一步一行），
  重跑自动走缓存。
* **挂起不占坑**：``FlowSuspend`` 后状态转 awaiting、释放租约，worker 数不会被
  「等人工确认」的任务吃掉。
* **取消是协作 + 强杀混合**：请求取消置 canceling，watcher 轮询到就 cancel 掉
  执行协程（模型调用可能几十秒，纯协作等不到边界）。
* **进度节流**：引擎的 on_progress 是同步回调，这里只往内存队列塞，由独立协程
  每 ``FLOW_PROGRESS_FLUSH`` 秒批量落库，避免每步两次 DB 往返拖慢长任务。
"""
import asyncio
import os
import socket
import sys
import uuid
from typing import Any

from common import llm_client, result_refs, sanitize, task_db, task_repo
from common.flow_store import get_store, store_kind


def _log(msg: str) -> None:
    """worker/sweeper 的一行日志：先过 P1「日志脱敏」那道清洗再进 stdout。

    这里的文本全是异常 ``str``，看着人畜无害，实际形态是「``OperationalError: (1045,
    "Access denied for user 'dl'@'10.20.30.40' ...")``」和「``步骤[x]重试 1 次仍失败:
    PROVIDER_ERROR: …响应体…``」—— 数据库凭证、宏视的预签名抓图地址、网关回显的请求片段
    都在这条径上。库里那份有 :func:`common.task_repo.finish_failed` 把关，stdout 这一份
    只有这里：这是执行期唯一会把原文直接吐到控制台的地方。
    """
def _log(msg: str) -> None:
    """执行期唯一把原文吐到控制台的地方，所以它自己**绝不能抛**。

    实测到的失败形态：步骤正文里带一个 ``∉``（钟点闸门那句「钟点与 config 不一致 …」），
    Windows 上 stdout 的默认编码是 GBK，``print`` 当场 ``UnicodeEncodeError`` —— 而这个
    print 在 ``_run_one`` 的异常处理路径上，它一抛就把任务整个卡在 ``pending``：既没写失败、
    也没写成功，接口那边等到 ``wait_secs`` 超时拿一句「未在 90s 内完成」走人。一条日志的
    编码问题值一条任务。

    两道：先把这条流的编码定成 UTF-8 并配 ``backslashreplace``（``[worker]`` 前缀和中文照
    原样出，``∉`` 变成 ``\\u2209`` 而不是整行没），万一流被换成不支持 reconfigure 的对象
    （测线重定向 stdout）再退一层把 print 包起来。
    """
    out = sys.stdout
    if getattr(out, "_zhiliu_utf8", False) is not True:
        try:
            out.reconfigure(encoding="utf-8", errors="backslashreplace")
            out._zhiliu_utf8 = True
        except Exception:  # noqa: BLE001 - 换不动就退回逐条兜底，别把 worker 搭进去
            pass
    try:
        print(sanitize.text(msg), flush=True)
    except Exception:  # noqa: BLE001 - 日志失败永远不许影响任务判定
        try:
            out.write("[worker] (log dropped: stdout refused this line)\n")
        except Exception:  # noqa: BLE001
            pass




def _int_env(name: str, default: int) -> int:
    """整型配置：优先设置中心（DB > env > 默认），设置表不可用时退回 env 读法。"""
    from common import settings

    if name in settings.SPEC:
        return settings.get_int(name)
    try:
        return int(os.getenv(name, "") or default)
    except ValueError:
        return default


def _float_env(name: str, default: float) -> float:
    from common import settings

    if name in settings.SPEC:
        return settings.get_float(name)
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        return default


def default_node_id() -> str:
    """节点标识：主机名 + 随机后缀，够用来判断租约归谁、也便于排查僵尸任务。"""
    return f"{socket.gethostname()}:{uuid.uuid4().hex[:8]}"


class FlowWorkerPool:
    """一组消费者协程。并发上限即池大小，天然给下游模型限流。"""

    def __init__(
        self,
        concurrency: int | None = None,
        *,
        node_id: str | None = None,
        lease_secs: int | None = None,
        poll_secs: float | None = None,
        flush_secs: float | None = None,
    ) -> None:
        self.concurrency = concurrency or _int_env("FLOW_WORKER_CONCURRENCY", 3)
        self.node_id = node_id or default_node_id()
        self.lease_secs = lease_secs or _int_env("FLOW_LEASE_SECS", 120)
        self.poll_secs = poll_secs if poll_secs is not None else _float_env(
            "FLOW_POLL_INTERVAL", 0.5
        )
        self.flush_secs = flush_secs if flush_secs is not None else _float_env(
            "FLOW_PROGRESS_FLUSH", 0.25
        )
        self._tasks: list[asyncio.Task] = []
        self._stopping = asyncio.Event()
        self._live: dict[str, asyncio.Task] = {}  # task_id -> 执行协程，停机/取消用
        self.completed = 0
        self.failed = 0

    # ---------------------------------------------------------------- 生命周期
    async def start(self) -> None:
        if self._tasks:
            return
        for i in range(self.concurrency):
            self._tasks.append(
                asyncio.create_task(self._loop(i), name=f"flow-worker-{i}")
            )
        print(
            f"[worker] 启动 {self.concurrency} 个 worker，节点 {self.node_id}，"
            f"租约 {self.lease_secs}s",
            flush=True,
        )

    async def stop(self, drain_secs: float = 10.0) -> None:
        """优雅停机：不再抢新活；在跑的要么等完，要么退回 pending 让别人接手。"""
        self._stopping.set()
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

        live = list(self._live.values())
        if live:
            print(f"[worker] 等待 {len(live)} 个在跑任务收尾（最多 {drain_secs}s）", flush=True)
            done, pending = await asyncio.wait(live, timeout=drain_secs)
            for t in pending:
                t.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        self._live.clear()

    # ------------------------------------------------------------------ 主循环
    async def _loop(self, idx: int) -> None:
        idle_rounds = 0
        while not self._stopping.is_set():
            try:
                task = await task_repo.claim_next(self.node_id, self.lease_secs)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                _log(f"[worker-{idx}] 抢活失败（DB 异常？）: {e}")
                task = None
                await asyncio.sleep(min(5.0, self.poll_secs * 10))
            if task is None:
                # 空转时退避，最远到 next_retry_at 也没必要每 0.5s 扫一次全表
                idle_rounds += 1
                await asyncio.sleep(min(2.0, self.poll_secs * (1 + idle_rounds)))
                continue
            idle_rounds = 0
            await self._guarded(task)

    async def _guarded(self, task) -> None:
        runner = asyncio.create_task(self._execute(task))
        self._live[task.task_id] = runner
        try:
            await runner
        except asyncio.CancelledError:
            raise
        except Exception as e:  # pragma: no cover - _execute 内部已兜大部分异常
            _log(f"[worker] 任务 {task.task_id} 执行器异常: {e}")
        finally:
            self._live.pop(task.task_id, None)

    # -------------------------------------------------------------------- 执行
    async def _execute(self, task) -> None:
        from flows import FlowFailure, get_flow  # 延迟导入：避免与流程注册互相依赖

        # 每个任务开工前对齐一次提示词覆盖（TTL 5 秒内不打库）。放在这里而不是 worker
        # 启动时：页面上改了红线，下一个任务就该用新的，不该等重启。
        from common import flow_params as fpr
        from common import models, prompt_overrides, settings

        await prompt_overrides.load()
        await fpr.load()
        # 设置中心与模型清单同一节奏：任务执行不经过接口那道鉴权依赖（缓存在那儿刷新），
        # 多节点部署时 worker 还可能是另一个进程。少了这两行，后台换的模型钥匙与
        # 「认不认思考」的声明要等重启才进得了任务。
        await settings.load()
        await models.load()

        fid = task.task_id
        store = get_store()
        progress = _ProgressSink(fid, self.flush_secs, self.node_id)

        # 断点：awaiting 续跑从 suspend_index 起；失败重跑从 0 起（引擎自带步骤缓存）
        start = int(task.suspend_index or 0)
        await task_repo.clear_suspend(fid)

        ctx: dict[str, Any] = dict(task.input or {})
        ctx.setdefault("flow_id", fid)
        ctx.setdefault("flow_type", task.flow_type)
        # 流程预设参数的两处作用点，都只在「这一次没传」时兜底：入参默认值直接补进
        # ctx 的空字段（提交时传了就以传的为准，预设不覆盖真实入参）；提示词变量的
        # 覆盖值放进任务上下文，由 prompt 拼装和校验器同一个来源读。
        for k, v in fpr.input_defaults(task.flow_type).items():
            ctx.setdefault(k, v)
        fpr.set_request_params(ctx.get("params") or {}, task.flow_type)
        decision = await task_repo.take_decision(fid)
        if decision is not None:
            ctx["__decision__"] = decision

        try:
            await store.open(fid, node_id=self.node_id)
        except Exception as e:
            _log(f"[worker] 打开 store 失败 {fid}: {e}")
            await self._safe_fail(fid, f"store 初始化失败: {e}")
            return

        flow = get_flow(task.flow_type)()
        progress.start()
        # 任务级 token 总账：必须在 create_task 之前绑好 —— 子协程复制的是这本账的
        # 引用，并行子步与后台步骤写的都是同一本。收尾那几条 UPDATE 读它落列。
        # 每遍执行一本新的：重投的每一遍真花了钱，列是按遍累加的（见 task_repo）。
        usage = llm_client.open_task_usage()
        # 这一家的参数覆盖格（模型档位、钥匙、回调超时……）跟着任务走：读侧没有 tenant_id
        # 可传 —— 那些读取点在十几处，漏一处就用平台的值记了本家的账。绑在执行协程的上下文里，
        # 和上面那本总账同一节奏；每个任务一个协程，互不串。
        settings.open_tenant_scope(task.tenant_id)
        # 心跳协程发现「租约丢了 / 用户取消 / 正在停机」时要能立刻打断执行协程：
        # 模型调用可能几十秒，只靠步骤边界协作退出等于没退出。
        state: dict[str, Any] = {"reason": None}
        hb = asyncio.create_task(self._heartbeat_loop(fid, progress, state))
        runner = asyncio.create_task(
            flow.run(ctx, store, fid, start=start, on_progress=progress.on_progress),
            name=f"flow-run-{fid[:8]}",
        )
        state["runner"] = runner
        try:
            result_ctx = await runner
        except asyncio.CancelledError:
            await progress.stop()
            hb.cancel()
            await asyncio.gather(hb, return_exceptions=True)
            # reason 为空说明是本协程被外部 cancel（停机），不是用户取消
            reason = state.get("reason") or (
                "shutdown" if self._stopping.is_set() else "canceled"
            )
            await store.release(fid)
            if reason == "lease_lost":
                print(f"[worker] 租约已易主，放弃任务 {fid}（不写终态）", flush=True)
                return
            if reason == "shutdown":
                # 停机退场：退回 pending，别的节点/下次启动马上接手（已完成步骤有缓存）
                await self._safe_release(fid, usage)
                return
            await self._safe_cancel(fid, usage)
            return
        except task_repo.LeaseLost as e:
            _log(f"[worker] {e}；放弃任务 {fid}")
            hb.cancel()
            await asyncio.gather(hb, return_exceptions=True)
            await store.release(fid)
            return
        except FlowFailure as e:
            # 引擎给出的失败。业务结论（步骤自己 return fail，retryable=False）
            # 直接落终态：退避重跑只会再烧一次模型调用，还会让同步接口按
            # 30s/120s 的表干等，调用方看到的是「还在跑」这种误导。
            await progress.stop()
            hb.cancel()
            await asyncio.gather(hb, return_exceptions=True)
            self.failed += 1
            await store.release(fid)
            await self._safe_fail(fid, str(e), permanent=not e.retryable, usage=usage)
            return
        except Exception as e:
            await progress.stop()
            hb.cancel()
            await asyncio.gather(hb, return_exceptions=True)
            self.failed += 1
            await store.release(fid)
            await self._safe_fail(fid, str(e), usage=usage)
            return

        hb.cancel()
        await asyncio.gather(hb, return_exceptions=True)

        if result_ctx.get("_suspended"):
            await progress.stop()
            index = 0
            try:
                index = int(await store.get(fid, "__suspend_index__") or 0)
            except Exception:
                index = start
            # 事件必须在状态转出 RUNNING 之前写：save_progress 的 CAS 条件带
            # status='running'，先 finish_awaiting 的话这条 awaiting 事件会被拒写。
            await self._emit_event(fid, result_ctx.get("_suspend_step"), "awaiting", {
                "reason": result_ctx.get("_suspend_reason"),
                "reason_display": result_ctx.get("_suspend_reason_display"),
                "options": result_ctx.get("_suspend_options"),
            })
            await task_repo.finish_awaiting(
                fid,
                self.node_id,
                step=str(result_ctx.get("_suspend_step") or ""),
                index=index,
                usage=usage,
            )
            await store.release(fid)
            return

        await progress.stop()
        await store.release(fid)
        self.completed += 1
        await task_repo.finish_succeeded(
            fid, self.node_id, _pick_result(result_ctx), usage=usage)

    async def _heartbeat_loop(
        self, fid: str, progress: "_ProgressSink", state: dict
    ) -> None:
        """续约 + 盯取消标志。

        一旦发现「租约已易主」或「用户请求取消」或「本机正在停机」，就在这里写下
        ``state["reason"]`` 并直接 cancel 执行协程 —— 取消必须是强杀 + 协作混合，
        否则一个 60s 的模型调用会把取消拖到下一步才生效。
        """
        interval = max(1.0, self.lease_secs / 3)
        while True:
            await asyncio.sleep(interval)
            reason = None
            if self._stopping.is_set():
                reason = "shutdown"
            else:
                try:
                    ok = await task_repo.heartbeat(fid, self.node_id, self.lease_secs)
                except Exception as e:
                    _log(f"[worker] 心跳写库失败 {fid}: {e}")
                    continue
                if not ok:
                    reason = "lease_lost"
                elif await task_repo.is_canceled(fid):
                    reason = "canceled"
            if reason is None:
                continue
            state["reason"] = reason
            print(f"[worker] {reason}，中断执行 {fid}", flush=True)
            progress.cancel()
            runner = state.get("runner")
            if runner is not None:
                runner.cancel()
            return

    async def _safe_release(self, fid: str, usage: dict | None = None) -> None:
        try:
            await task_repo.release_to_pending(fid, self.node_id, usage=usage)
        except Exception as e:  # pragma: no cover
            _log(f"[worker] 退回 pending 出错 {fid}: {e}")

    async def _safe_fail(self, fid: str, err: str, *, permanent: bool = False,
                         usage: dict | None = None) -> None:
        try:
            await task_repo.finish_failed(fid, self.node_id, err,
                                          permanent=permanent, usage=usage)
        except task_repo.LeaseLost:
            pass
        except Exception as e:  # pragma: no cover
            _log(f"[worker] 写失败状态出错 {fid}: {e}")

    async def _safe_cancel(self, fid: str, usage: dict | None = None) -> None:
        try:
            await task_repo.finish_canceled(fid, self.node_id, usage=usage)
        except task_repo.LeaseLost:
            pass
        except Exception as e:  # pragma: no cover
            _log(f"[worker] 写取消状态出错 {fid}: {e}")

    async def _emit_event(self, fid: str, step: str | None, status: str, data: dict) -> None:
        try:
            await task_repo.append_events([{
                "task_id": fid, "step": step, "status": status,
                "data": data, "created_at": task_db.utcnow(),
            }])
        except Exception:  # pragma: no cover - 事件写失败不该影响主流程
            pass


def _pick_result(ctx: dict) -> dict:
    """把引擎的 ctx 收成可对外的结果对象。

    引擎返回的 ctx 里下划线开头的是元信息，其余每个 key 是一个步骤的输出，
    按步骤名取用（``result["steps"]["match_rules"]`` 这种）。

    大正文在这里换成引用（见 :mod:`common.result_refs`）：步骤表里已经有一行了，
    再在主表塞一份 150KB 的转写全文，等于让热表的每一行都驮着正文。内存版 store
    没有可回表的持久化（``release`` 就把字典 pop 了），所以只在 db 后端引用化。
    """
    steps_raw = {k: v for k, v in ctx.items() if not k.startswith("_")}
    background = ctx.get("_background") or []
    if store_kind() == "db":
        steps = {k: result_refs.inline_or_ref(k, v) for k, v in steps_raw.items()}
        background = [result_refs.demote_item(it) for it in background]
    else:
        steps = steps_raw
    return {
        "steps": steps,
        "background": background,
        "elapsed_ms": ctx.get("_elapsed_ms"),
        # trace 不再往 result 里塞一份：整份轨迹已经覆盖写在 flow_tasks.trace 列上，
        # 再存一遍就是第二份副本，且终态响应本来也是从那一列取的。
    }


class _ProgressSink:
    """引擎同步回调 -> 异步批量落库的适配器。

    引擎的 ``on_progress(step, status, trace)`` 是同步的，不能在里面 await；
    这里只入队，由独立协程定时把事件与 trace 快照写库。

    两点讲究：
    * **停机不用 task.cancel()**：cancel 会打断正在进行的 INSERT，事件从队列里
      取出来却没落库，SSE 时间线就出现空洞。改用「唤醒 + 自然退出」。
    * **写失败要回灌队列**：DB 抖一下丢几条进度，比多写几条更难排查。
    """

    def __init__(self, fid: str, flush_secs: float, node_id: str) -> None:
        self.fid = fid
        self.flush_secs = flush_secs
        self.node_id = node_id
        self._events: list[dict] = []
        self._trace: list = []
        self._task: asyncio.Task | None = None
        self._stopping = False
        self._wake = asyncio.Event()

    def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name=f"progress-{self.fid[:8]}")

    def on_progress(self, step: str, status: str, trace: list) -> None:
        self._trace = [dict(t) for t in trace]
        # awaiting 不在这里出事件：引擎的 on_progress 只给 step/status，写出来就是
        # 一条「挂起了，但不知道为什么」的帧，而 worker 紧接着会补一条带
        # reason/options 的权威事件。留一条完整的就够，否则 SSE 时间线上重复 + 空帧。
        if status == "awaiting":
            return
        self._events.append({
            "task_id": self.fid, "step": step, "status": status,
            "data": None, "created_at": task_db.utcnow(),
        })

    async def _run(self) -> None:
        while not self._stopping:
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self.flush_secs)
            except (TimeoutError, asyncio.TimeoutError):
                pass
            self._wake.clear()
            if self._stopping:
                break
            await self.flush()

    async def flush(self) -> None:
        if not self._events and not self._trace:
            return
        events, self._events = self._events, []
        trace = self._trace
        try:
            await task_repo.save_progress(
                self.fid, self.node_id, trace=trace, events=events
            )
        except task_repo.LeaseLost:
            # save_progress 里事件是先追加成功的，只有 trace 覆盖写被 CAS 挡下：
            # 租约已易主，快照交给下一个持有者写，这里收工（不回灌，否则事件重复）。
            self._stopping = True
        except Exception as e:  # pragma: no cover
            _log(f"[worker] 进度落库失败 {self.fid}: {e}")
            self._events = events + self._events  # 回灌，下轮再试

    async def stop(self) -> None:
        self._stopping = True
        self._wake.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=2.0)
            except (TimeoutError, asyncio.TimeoutError):
                self._task.cancel()
                await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        await self.flush()  # 兜底最后一批

    def cancel(self) -> None:
        self._stopping = True
        self._wake.set()


# ---------------------------------------------------------------------------
# sweeper：租约过期回收 + 事件表清理
# ---------------------------------------------------------------------------

class Sweeper:
    """租约过期回收 + 按保留窗口清理。

    每轮都重新读设置中心，所以保留窗口是热生效的：页面把事件保留从 7 天改成 1 天，
    下一轮清理就按新窗口执行，不用重启。间隔本身改了要重启（协程已经在 sleep 里）。

    ``retention_only=True`` 是给 ``FLOW_RUNTIME=off`` 那台用的：那种机器上没有 worker，
    回收租约没有意义（没有人在抢），但**清理不能跟着一起停** —— 保留窗停摆的后果是
    库和盘只涨不消，而它跟"谁来执行任务"是两件事。
    """

    def __init__(self, interval: float | None = None, purge_days: int | None = None,
                 *, retention_only: bool = False) -> None:
        self.interval = interval if interval is not None else _int_env("FLOW_SWEEP_INTERVAL", 30)
        self.purge_before = _int_env("FLOW_EVENT_RETENTION_SECS", 7 * 86400)
        self.purge_every = _int_env("FLOW_EVENT_PURGE_EVERY", 20)  # 每 N 轮清一次
        self.retention_only = retention_only
        self._task: asyncio.Task | None = None
        self._rounds = 0
        self.last_stats: dict[str, int] = {}
        self.last_purge: dict[str, int] = {}

    async def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="flow-sweeper")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _run(self) -> None:
        from common import retention, settings

        while True:
            await asyncio.sleep(self.interval)
            try:
                await settings.load()          # 让清理窗口跟上页面上的改动
                if not self.retention_only:
                    self.last_stats = await task_repo.sweep_expired_leases()
                    if any(self.last_stats.values()):
                        print(f"[sweeper] 回收过期租约: {self.last_stats}", flush=True)
                self._rounds += 1
                every = _int_env("FLOW_EVENT_PURGE_EVERY", 20)
                if every > 0 and self._rounds % every == 0:
                    n = await retention.apply()
                    self.last_purge = n
                    if any(n.values()):
                        print(f"[sweeper] 按保留窗口清理: {n}", flush=True)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # pragma: no cover
                _log(f"[sweeper] 异常: {e}")
