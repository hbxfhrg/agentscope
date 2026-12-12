# -*- coding: utf-8 -*-
"""任务仓储：所有 flow_tasks 的读写都走这里，接口层和 worker 不直接写 SQL。

并发正确性靠**租约（lease）**而不是分布式锁：
  * 抢活用「先 SELECT 候选、再带条件 UPDATE 校验 rowcount」的 CAS，
    不依赖 ``FOR UPDATE SKIP LOCKED``（SQLite 不支持，MySQL 才有），
    一套代码在开发机 SQLite 和生产 MySQL 上语义一致；
  * 拿到租约后靠心跳续约，worker 崩溃/被 kill 时租约自然过期，
    sweeper 把它退回 pending 重跑（attempt 已 +1，不会无限循环）；
  * 只有租约持有者会写 trace/events，所以整份 JSON 覆盖写是安全的；步骤结果
    按步骤一行写 ``flow_task_steps``（:class:`DbStore` 负责），互不干扰。
"""
import json
import os
from datetime import datetime
from typing import Any

from sqlalchemy import and_, delete, func, insert, or_, select, update

from common import error_codes as ec

from common.task_db import (
    ACTIVE,
    AWAITING,
    CALLBACK_PENDING,
    CALLBACK_SENDING,
    CALLBACK_SKIPPED,
    CALLBACK_FAILED,
    CALLBACK_SUCCEEDED,
    CANCELED,
    CANCELING,
    FAILED,
    PENDING,
    RUNNING,
    SUCCEEDED,
    TERMINAL,
    FlowTaskEventRow,
    FlowTaskRow,
    FlowTaskStepRow,
    session,
    utcnow,
)


def _backoff_schedule() -> tuple[int, ...]:
    """重试退避秒数表：走设置中心（DB > env FLOW_RETRY_BACKOFF > 默认表）。"""
    from common import settings

    return settings.get_ints("FLOW_RETRY_BACKOFF")


def retry_delay(attempt: int) -> int:
    """第 attempt 次尝试失败后的等待秒数（attempt 从 1 开始）。"""
    table = _backoff_schedule()
    return table[min(max(attempt, 1), len(table)) - 1]


# ---------------------------------------------------------------------------
# 提交 / 查询
# ---------------------------------------------------------------------------

async def submit(
    flow_type: str,
    *,
    input: dict[str, Any] | None = None,
    biz_key: str | None = None,
    dedupe_key: str | None = None,
    session_id: str | None = None,
    user_id: str | None = None,
    tenant_id: str | None = None,
    callback_url: str | None = None,
    max_attempts: int = 3,
    priority: int = 100,
    reuse_in_flight: bool = True,
) -> tuple[FlowTaskRow, bool]:
    """登记一个任务。返回 ``(任务行, 是否新建)``。

    两层去重：
      1) ``dedupe_key`` 唯一索引 —— 数据库级，防并发重复提交（如同一 event_id 重推）；
      2) ``biz_key`` 非终态复用 —— 业务级，「同一个 flow_id 还在跑就别再起一条」。
    第 2 层是代码级检查，两个进程同时提交极端情况下仍可能各起一条；需要严格
    幂等的场景请把 dedupe_key 也填上。
    """
    import uuid

    now = utcnow()
    async with session() as s:
        if dedupe_key:
            existing = await s.scalar(
                select(FlowTaskRow).where(FlowTaskRow.dedupe_key == dedupe_key)
            )
            if existing is not None:
                return existing, False
        if reuse_in_flight and biz_key:
            inflight = await s.scalar(
                select(FlowTaskRow)
                .where(
                    and_(
                        FlowTaskRow.flow_type == flow_type,
                        FlowTaskRow.biz_key == biz_key,
                        FlowTaskRow.status.in_(tuple(ACTIVE)),
                    )
                )
                .order_by(FlowTaskRow.created_at.desc())
                .limit(1)
            )
            if inflight is not None:
                return inflight, False

        row = FlowTaskRow(
            task_id=uuid.uuid4().hex,
            flow_type=flow_type,
            biz_key=biz_key,
            dedupe_key=dedupe_key,
            session_id=session_id,
            user_id=user_id,
            tenant_id=tenant_id,
            status=PENDING,
            priority=priority,
            input=input or {},
            trace=[],
            attempt=0,
            max_attempts=max_attempts,
            callback_url=callback_url,
            callback_status=None if callback_url else CALLBACK_SKIPPED,
            created_at=now,
            updated_at=now,
        )
        s.add(row)
        try:
            await s.commit()
        except Exception:
            # 唯一索引撞车 = 另一个进程/请求先提交了同一个 dedupe_key
            await s.rollback()
            if dedupe_key:
                again = await s.scalar(
                    select(FlowTaskRow).where(FlowTaskRow.dedupe_key == dedupe_key)
                )
                if again is not None:
                    return again, False
            raise
        await s.refresh(row)
        return row, True


async def get(task_id: str) -> FlowTaskRow | None:
    async with session() as s:
        return await s.get(FlowTaskRow, task_id)


async def get_by_biz_key(flow_type: str, biz_key: str) -> FlowTaskRow | None:
    async with session() as s:
        return await s.scalar(
            select(FlowTaskRow)
            .where(
                and_(
                    FlowTaskRow.flow_type == flow_type,
                    FlowTaskRow.biz_key == biz_key,
                )
            )
            .order_by(FlowTaskRow.created_at.desc())
            .limit(1)
        )


async def latest_for_flow(flow_type: str) -> FlowTaskRow | None:
    """这条流程最近提交的一次运行（提示词配置屏用它答「我改完跑过没有」）。

    只取一行、不算 total：这一列在页面加载时打，配置屏不该为它付一次 COUNT 的代价。
    ``WHERE flow_type`` 走 ``ix_flow_type_biz_key`` 的前导列，排序在筛出来的那一小撮里做。
    """
    async with session() as s:
        return await s.scalar(
            select(FlowTaskRow)
            .where(FlowTaskRow.flow_type == flow_type)
            .order_by(FlowTaskRow.created_at.desc())
            .limit(1)
        )


async def latest_by_session(
    session_id: str, flow_type: str | None = None,
    tenant_id: str | None = None,
) -> FlowTaskRow | None:
    """会话最近一条任务（intent 用它替代原来的内存 dict）。

    带 ``tenant_id`` 时只在这一家的任务里找：会话 ID 是调用方自己起的字符串，撞名或
    被别人猜到，就能把别人的挂起会话续跑掉。
    """
    cond = [FlowTaskRow.session_id == session_id]
    if flow_type:
        cond.append(FlowTaskRow.flow_type == flow_type)
    if tenant_id:
        cond.append(FlowTaskRow.tenant_id == tenant_id)
    async with session() as s:
        return await s.scalar(
            select(FlowTaskRow)
            .where(and_(*cond))
            .order_by(FlowTaskRow.created_at.desc())
            .limit(1)
        )


async def previous_by_session(
    session_id: str, flow_type: str | None = None,
    tenant_id: str | None = None, not_task_id: str | None = None,
) -> FlowTaskRow | None:
    """会话里**这一行之前**那一行。

    换轮那一问答「不用」要回到客户刚才看的那一屏（那一问自己那一行不是他要回去的地方），
    而挂起那行只带得回它自己的正文 —— 往前再要一行。
    """
    cond = [FlowTaskRow.session_id == session_id]
    if flow_type:
        cond.append(FlowTaskRow.flow_type == flow_type)
    if tenant_id:
        cond.append(FlowTaskRow.tenant_id == tenant_id)
    if not_task_id:
        # 不按时间戳筛：同一秒里建的两行会互相被 `<` 排除（sqlite 的默认秒级精度），
        # 而"这一行之前那一行"要的是**不是它自己**
        cond.append(FlowTaskRow.task_id != not_task_id)
    async with session() as s:
        return await s.scalar(
            select(FlowTaskRow)
            .where(and_(*cond))
            .order_by(FlowTaskRow.created_at.desc())
            .limit(1)
        )


async def count_session_turns(
    session_id: str, flow_type: str | None = None, tenant_id: str | None = None,
) -> int:
    """这个会话里已经说过几句（= 建了几行任务）。配置链路的轮次上限用它判。

    数**行**而不是数「问了几个问题」：一次运行本来就只问一问，跨轮次堆叠才是那种「同一句
    追问被问第四遍」的情形，而行就是轮次本身。确认屏上按「确认」那一句也算一行 —— 它确实
    占了一轮。
    """
    cond = [FlowTaskRow.session_id == session_id]
    if flow_type:
        cond.append(FlowTaskRow.flow_type == flow_type)
    if tenant_id:
        cond.append(FlowTaskRow.tenant_id == tenant_id)
    async with session() as s:
        return int((await s.execute(
            select(func.count()).select_from(FlowTaskRow).where(and_(*cond))
        )).scalar() or 0)


async def list_tasks(
    flow_type: str | None = None,
    status: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[FlowTaskRow]:
    cond = []
    if flow_type:
        cond.append(FlowTaskRow.flow_type == flow_type)
    if status:
        cond.append(FlowTaskRow.status == status)
    stmt = (
        select(FlowTaskRow)
        .where(and_(*cond) if cond else True)
        .order_by(FlowTaskRow.created_at.desc())
        .limit(max(1, min(int(limit), 200)))
        .offset(max(0, int(offset)))
    )
    async with session() as s:
        return list((await s.scalars(stmt)).all())


async def count_by_status(tenant_id: str | None = None) -> dict[str, int]:
    """按状态数任务。给 ``tenant_id`` 就只数这一家的（租户门户看的是自己的盘子）。"""
    cond = [FlowTaskRow.tenant_id == tenant_id] if tenant_id else []
    async with session() as s:
        rows = (
            await s.execute(
                select(FlowTaskRow.status, func.count())
                .where(*cond).group_by(FlowTaskRow.status)
            )
        ).all()
    return {st: int(n) for st, n in rows}


async def flow_types_of_tenant(tenant_id: str) -> set[str]:
    """这一家跑过哪些流程（去重）。租户管理员的流程清单按它过滤。

    为什么按「跑过」而不是按配置里勾了：本期没有「租户 ↔ 可用流程」的授权表，
    而跑过的流程就是这家实际在用的一切；将来要预先授权还没跑过的流程，
    应该加那张关系表，而不是在这里猜。
    """
    tid = (tenant_id or "").strip()
    if not tid:
        return set()
    async with session() as s:
        rows = (await s.execute(
            select(FlowTaskRow.flow_type).where(FlowTaskRow.tenant_id == tid).distinct()
        )).all()
    return {str(r[0]) for r in rows if r[0]}


async def max_event_id(task_id: str) -> int:
    """该任务当前事件游标的最大值（续跑时用它做「只看新事件」的起点）。"""
    async with session() as s:
        return int(
            await s.scalar(
                select(func.max(FlowTaskEventRow.id)).where(
                    FlowTaskEventRow.task_id == task_id
                )
            )
            or 0
        )


async def read_events(
    task_id: str, after: int = 0, limit: int = 200
) -> list[FlowTaskEventRow]:
    """SSE 重放：只取 id > after 的追加事件（自增主键即游标）。"""
    async with session() as s:
        return list(
            (
                await s.scalars(
                    select(FlowTaskEventRow)
                    .where(
                        and_(
                            FlowTaskEventRow.task_id == task_id,
                            FlowTaskEventRow.id > int(after),
                        )
                    )
                    .order_by(FlowTaskEventRow.id)
                    .limit(max(1, min(int(limit), 1000)))
                )
            ).all()
        )


# ---------------------------------------------------------------------------
# worker：抢活 / 续约 / 收尾
# ---------------------------------------------------------------------------

async def claim_next(node_id: str, lease_secs: int) -> FlowTaskRow | None:
    """抢一个 pending 任务并占为 running。抢不到返回 None。"""
    now = utcnow()
    async with session() as s:
        cands = list(
            (
                await s.scalars(
                    select(FlowTaskRow)
                    .where(
                        and_(
                            FlowTaskRow.status == PENDING,
                            or_(
                                FlowTaskRow.next_retry_at.is_(None),
                                FlowTaskRow.next_retry_at <= now,
                            ),
                        )
                    )
                    .order_by(FlowTaskRow.priority, FlowTaskRow.created_at)
                    .limit(5)
                )
            ).all()
        )
        for cand in cands:
            res = await s.execute(
                update(FlowTaskRow)
                .where(
                    and_(
                        FlowTaskRow.task_id == cand.task_id,
                        FlowTaskRow.status == PENDING,
                    )
                )
                .values(
                    status=RUNNING,
                    attempt=FlowTaskRow.attempt + 1,
                    processing_node=node_id,
                    lease_expires_at=_plus(now, lease_secs),
                    heartbeat_at=now,
                    started_at=cand.started_at or now,
                    updated_at=now,
                )
            )
            if res.rowcount == 1:
                await s.commit()
                row = await s.get(FlowTaskRow, cand.task_id)
                await s.refresh(row)
                return row
        await s.commit()
        return None


async def heartbeat(task_id: str, node_id: str, lease_secs: int) -> bool:
    """续约。返回 False 表示租约已易主（被 sweeper 回收过），worker 应立刻收手。

    RUNNING 与 CANCELING 都要续约：用户点「取消」后状态转 canceling，但任务**仍在
    本 worker 手里**（要等它协作退出）。若这里只认 running，续约 CAS 失败会被误判成
    「租约丢失」，worker 直接弃坑，任务就永久卡在 canceling —— 没人会去收尾它。
    """
    now = utcnow()
    async with session() as s:
        res = await s.execute(
            update(FlowTaskRow)
            .where(
                and_(
                    FlowTaskRow.task_id == task_id,
                    FlowTaskRow.status.in_((RUNNING, CANCELING)),
                    FlowTaskRow.processing_node == node_id,
                )
            )
            .values(
                lease_expires_at=_plus(now, lease_secs),
                heartbeat_at=now,
                updated_at=now,
            )
        )
        await s.commit()
        return res.rowcount == 1


async def is_canceled(task_id: str) -> bool:
    """worker 在步骤之间自查取消标志（取消是协作式的，不强杀协程）。"""
    async with session() as s:
        st = await s.scalar(
            select(FlowTaskRow.status).where(FlowTaskRow.task_id == task_id)
        )
    return st in (CANCELING, CANCELED)


async def append_events(events: list[dict]) -> int:
    """追加进度事件。

    事件表是 append-only 的**观测日志**，不参与业务状态，所以这里刻意不做租约 CAS：
    一次「租约刚好易主」不该在 SSE 时间线上留下空洞（客户端重连时会出现无法解释的
    跳号，比多几条重复事件难排查得多）。
    """
    if not events:
        return 0
    async with session() as s:
        await s.execute(insert(FlowTaskEventRow), events)
        await s.commit()
    return len(events)


async def save_progress(
    task_id: str, node_id: str, *, trace: list | None = None,
    events: list[dict] | None = None,
) -> None:
    """刷进度：事件只追加；``trace`` 快照带租约 CAS 覆盖写。

    * ``trace=None`` 表示本次不碰 trace 列（此前传 ``[]`` 会把已存的进度快照清空）；
    * ``trace`` 是「整份 JSON 覆盖写」，只有租约持有者能写，否则会踩掉别人的快照；
      引擎从这一刻起不再把步骤正文塞进 trace，所以这份覆盖写只有 KB 级；
    * 步骤结果由 :class:`DbStore` 一行一步 write-through 到 ``flow_task_steps``，
      各管各的表。
    """
    now = utcnow()
    if events:
        await append_events(events)
    if trace is None:
        return
    async with session() as s:
        res = await s.execute(
            update(FlowTaskRow)
            .where(
                and_(
                    FlowTaskRow.task_id == task_id,
                    FlowTaskRow.status.in_((RUNNING, CANCELING)),
                    FlowTaskRow.processing_node == node_id,
                )
            )
            .values(trace=trace, updated_at=now)
        )
        await s.commit()
        if res.rowcount != 1:
            raise LeaseLost(f"任务 {task_id} 租约已丢失")


async def clear_suspend(task_id: str) -> None:
    """断点已被 worker 取走（转成 run(start=...) 的入参），清掉列防止重复消费。"""
    async with session() as s:
        await s.execute(
            update(FlowTaskRow)
            .where(FlowTaskRow.task_id == task_id)
            .values(suspend_index=None, suspend_step=None, updated_at=utcnow())
        )
        await s.commit()


class LeaseLost(RuntimeError):
    """租约被 sweeper 抢走（本 worker 已不是权威写入方），应立即放弃本次执行。"""


async def finish_succeeded(task_id: str, node_id: str, result: Any,
                           *, usage: dict | None = None) -> None:
    await _finish(task_id, node_id, SUCCEEDED, result=result, error=None, usage=usage)


def _usage_updates(usage: dict | None) -> dict[str, Any]:
    """把这一次执行烧掉的 token 写成「列 = 列 + 增量」。

    累加而不是覆盖：一条任务可能被跑好几遍（退避重投、停机退回 pending、租约易主后
    别的节点接手），每一遍的钱都是真花的。覆盖会把上一遍的账抹掉，那笔钱就从报表里
    消失了 —— 汇总口径宁可偏大，不可漏记。

    租约易主那一路**不写终态**（本 worker 已不是权威写入方，写了会踩别人的数据），
    所以那一遍花掉的 token 进不了账。少记的只有这一种情况，且下一次接手那遍重新打的
    调用会照常记上（成功过的步骤命中缓存，不重烧）。

    数字来自 :func:`common.llm_client.open_task_usage` 那本总账；判据只在计费那一个
    点，这里只做搬运。
    """
    if not usage:
        return {}

    def col(name: str, key: str) -> dict[str, Any]:
        n = int(usage.get(key) or 0)
        return {} if n <= 0 else {name: getattr(FlowTaskRow, name) + n}

    out: dict[str, Any] = {}
    for name, key in (("usage_prompt_tokens", "prompt"),
                      ("usage_completion_tokens", "completion"),
                      ("usage_cached_tokens", "cached"),
                      ("usage_calls", "calls")):
        out.update(col(name, key))
    return out


async def save_screen(task_id: str, payload: dict) -> None:
    """把这一屏的对外报文落到任务行的 ``result`` 列（只在挂起那一屏用）。

    为什么要落：客户答「不用」要回到**刚才那一屏**，而这一屏的句子与候选是接口现场拼的
    （步骤只留草稿与号牌），既不落库也没别处能取 —— 12-12 浏览器实测：现算重画出来的
    是另一句（「先按「」列进这条」这种空字），客户读着像机器答非所问。存在**发生那一轮**
    那一行上，回看就是原样回放，同一份事实只有一个出处。
    """
    if not task_id or not isinstance(payload, dict):
        return
    # 信封里偶尔有元组/集合这类 JSON 列收不下的值（MySQL 与 SQLite 都收不了）。
    # 先过一遍标准库的编码器换成可存形状：存不进去的字段宁可原样变通，也别静默丢掉整屏
    payload = json.loads(json.dumps(payload, ensure_ascii=False))
    async with session() as s:
        await s.execute(
            update(FlowTaskRow).where(FlowTaskRow.task_id == task_id)
            .values(result=payload, updated_at=utcnow())
        )
        await s.commit()


async def finish_awaiting(
    task_id: str, node_id: str, *, step: str, index: int,
    usage: dict | None = None,
) -> None:
    """挂起：释放租约、状态置 awaiting、断点留下标。不占 worker，可以等几天。

    注意不去改 ``trace`` —— trace 由 :meth:`save_progress` 统一维护，这里再写一次
    会把刚刷进去的进度覆盖掉。
    """
    now = utcnow()
    async with session() as s:
        res = await s.execute(
            update(FlowTaskRow)
            .where(
                and_(
                    FlowTaskRow.task_id == task_id,
                    FlowTaskRow.status == RUNNING,
                    FlowTaskRow.processing_node == node_id,
                )
            )
            .values(
                status=AWAITING,
                suspend_step=step,
                suspend_index=index,
                lease_expires_at=None,
                processing_node=None,
                updated_at=now,
                **_usage_updates(usage),
            )
        )
        await s.commit()
        if res.rowcount != 1:
            raise LeaseLost(f"任务 {task_id} 租约已丢失")


async def finish_failed(task_id: str, node_id: str, error: str, *,
                        permanent: bool = False,
                        usage: dict | None = None) -> str:
    """失败收尾：还能重试就退回 pending + 退避，否则终态 failed。返回最终状态。

    任务正处于 canceling（用户已请求取消）时不退回重跑，直接落 canceled ——
    否则「取消」会被重试逻辑吃掉，任务又跑一遍。

    ``permanent=True`` 用于业务判定失败（见 flows.engine.FlowFailure.retryable）：
    这类结果重跑一次还是同样答复，退避重试只是白烧模型调用 + 把接口卡住几分钟。

    ``usage`` 是这一次执行烧掉的 token 总账（见 :func:`_usage_updates`）。退回 pending
    的那一遍也照样记 —— 钱已经花出去了，只是任务还没结束。
    """
    now = utcnow()
    from common import sanitize

    # 进 ``error`` 列之前再遮一遍。构造器那道闸管的是「别把凭证回灌给模型」，这一道管的是
    # 「别把明文留在库里」—— 这一列的文本不全来自 AlarmError：步骤里 ``StepResult.fail``
    # 给的是裸字符串，引擎那句「重试 n 次仍失败」也是现拼的，而这一列接下来被查询响应、
    # 回调体和后台列表三处原样读走。判据不同，所以两道都得在。
    error = sanitize.text(error) if error else error
    async with session() as s:
        row = await s.get(FlowTaskRow, task_id)
        if row is None or row.status not in (RUNNING, CANCELING):
            raise LeaseLost(f"任务 {task_id} 已不在可收尾状态（{row and row.status}）")
        if row.processing_node != node_id:
            raise LeaseLost(f"任务 {task_id} 租约已丢失")
        if row.status == CANCELING:
            await s.execute(
                update(FlowTaskRow)
                .where(FlowTaskRow.task_id == task_id)
                .values(
                    status=CANCELED,
                    error=error or f"{ec.CANCELED}: 已取消",
                    finished_at=now,
                    updated_at=now,
                    lease_expires_at=None,
                    processing_node=None,
                    callback_status=(
                        CALLBACK_PENDING if row.callback_url else CALLBACK_SKIPPED
                    ),
                    callback_next_at=now,
                    **_usage_updates(usage),
                )
            )
            await s.commit()
            return CANCELED
        can_retry = not permanent and row.attempt < row.max_attempts
        values: dict[str, Any] = {
            "error": error,
            "updated_at": now,
            "lease_expires_at": None,
            "processing_node": None,
            # 退回 pending 的那一遍也要记账：这一遍的模型调用真打出去了，不是「还没花」
            **_usage_updates(usage),
        }
        if can_retry:
            values.update(
                status=PENDING,
                next_retry_at=_plus(now, retry_delay(row.attempt)),
            )
        else:
            # 「这句做不到」不是这次跑坏了：模型答完了、流程走完了，只是业务上没答应。
            # 这种行记 failed 有两处会咬人 —— 回调体里 ``status`` 和 ``code`` 是同时发的，
            # 接收方按 status 兜底就会去重推一条我们自己在 FALLBACK_HINT 里写着「不重推」的
            # 结果；另外看板和验收稿的失败率会被这类正常答复灌满（12-08 台上量的：两天 4224 轮
            # 里 582 记 failed，全是业务结论）。所以 status 只说跑没跑成，业务结论由 code 说。
            terminal = (SUCCEEDED if ec.is_business_conclusion(error) else FAILED)
            values.update(
                status=terminal,
                finished_at=now,
                callback_status=CALLBACK_PENDING if row.callback_url else CALLBACK_SKIPPED,
                callback_next_at=now,
            )
        await s.execute(
            update(FlowTaskRow)
            .where(FlowTaskRow.task_id == task_id)
            .values(**values)
        )
        await s.commit()
        return PENDING if can_retry else values["status"]


async def _finish(
    task_id: str, node_id: str, status: str, *, result: Any, error: str | None,
    usage: dict | None = None,
) -> None:
    """落终态。

    放行 RUNNING 与 CANCELING 两种前置状态：取消是「API 置 canceling → worker
    协作退出后落 canceled」，worker 眼里任务已经不再是 running 了，若只认 RUNNING
    就会永远卡在 canceling（没有任何其它角色会去收尾它）。
    """
    now = utcnow()
    async with session() as s:
        row = await s.get(FlowTaskRow, task_id)
        if row is None or row.status not in (RUNNING, CANCELING):
            raise LeaseLost(f"任务 {task_id} 已不在可收尾状态（{row and row.status}）")
        if row.processing_node != node_id:
            raise LeaseLost(f"任务 {task_id} 租约已丢失")
        await s.execute(
            update(FlowTaskRow)
            .where(FlowTaskRow.task_id == task_id)
            .values(
                status=status,
                result=result,
                error=error,
                finished_at=now,
                updated_at=now,
                lease_expires_at=None,
                processing_node=None,
                suspend_step=None,
                suspend_index=None,
                callback_status=(
                    CALLBACK_PENDING if row.callback_url else CALLBACK_SKIPPED
                ),
                callback_next_at=now,
                **_usage_updates(usage),
            )
        )
        await s.commit()


async def release_to_pending(task_id: str, node_id: str,
                             *, usage: dict | None = None) -> None:
    """优雅停机：把自己正在跑的任务退回 pending，让别的节点立刻接手。

    ``usage`` 同 :func:`finish_failed`：停机前那一遍的模型调用已经打出去了，不记就没人记。
    """
    now = utcnow()
    async with session() as s:
        await s.execute(
            update(FlowTaskRow)
            .where(
                and_(
                    FlowTaskRow.task_id == task_id,
                    FlowTaskRow.status == RUNNING,
                    FlowTaskRow.processing_node == node_id,
                )
            )
            .values(
                status=PENDING,
                next_retry_at=now,
                lease_expires_at=None,
                processing_node=None,
                updated_at=now,
                **_usage_updates(usage),
            )
        )
        await s.commit()


async def requeue(task_id: str, decision: str | None = None,
            input_extra: dict | None = None) -> FlowTaskRow | None:
    """resume / 人工重推：awaiting|failed -> pending，并带上人工决策。

    ``input_extra`` 是给**续跑这一轮**带过去的界面事实（客户在确认屏点好的那几块）：
    worker 只认 ``task.input`` 建 ctx，续跑时调用方那份 ctx 根本进不去 —— 不并这一格，
    点确认存下的就是缓存里那份没块的旧草稿（12-09 实测：两块亮着点确认，回包 regions 空）。

    回调状态一并清空：重跑成功后终态会重新 arm 一次回调，避免用旧投递记录
    挡住新结果的推送。
    """
    now = utcnow()
    async with session() as s:
        values: dict = dict(
                status=PENDING,
                decision=decision,
                next_retry_at=now,
                error=None,
                finished_at=None,
                callback_status=None,
                updated_at=now,
            )
        if input_extra:
            # 只并给出来的那几格，旧 input 里其余（text/lang/那一轮的草稿）照旧留着
            prior = await s.get(FlowTaskRow, task_id)
            merged = dict(prior.input or {})
            merged.update({k: v for k, v in input_extra.items() if v is not None})
            values["input"] = merged
        res = await s.execute(
            update(FlowTaskRow)
            .where(
                and_(
                    FlowTaskRow.task_id == task_id,
                    FlowTaskRow.status.in_((AWAITING, FAILED, PENDING)),
                )
            )
            .values(**values)
        )
        await s.commit()
        if res.rowcount != 1:
            return None
        return await s.get(FlowTaskRow, task_id)


async def take_decision(task_id: str) -> str | None:
    """worker 取走并清空 decision（一次性消费，防止重跑时被误读为已确认）。"""
    async with session() as s:
        row = await s.get(FlowTaskRow, task_id)
        if row is None or row.decision is None:
            return None
        decision = row.decision
        await s.execute(
            update(FlowTaskRow)
            .where(FlowTaskRow.task_id == task_id)
            .values(decision=None, updated_at=utcnow())
        )
        await s.commit()
        return decision


async def add_usage(task_id: str, usage: dict | None) -> None:
    """把**流程之外**烧掉的一次调用补记到任务行那四列上（累加，与 :func:`_usage_updates` 同一把尺）。

    为什么需要这一条：``/api/ai/intent`` 的整屏本地化是在流程跑完、拼对外响应时打的
    （见 ``api/intent.py`` 的 ``_ok``），worker 那套按执行遍数记账的路径碰不到它。
    不补这一笔，宏视按条对账和门户「消耗」那一格就会系统性地少掉外语流量的钱 ——
    而「这一条没花钱」和「这一条没记账」在报表上必须是两个值。

    只加不减、不判状态：任务行这时通常已经终态（succeeded/awaiting），补的是真实发生过的
    一次调用；行不存在就什么都不做。
    """
    upd = _usage_updates(usage)
    if not upd or not task_id:
        return
    async with session() as s:
        await s.execute(update(FlowTaskRow).where(FlowTaskRow.task_id == task_id)
                        .values(**upd))
        await s.commit()


async def request_cancel(task_id: str) -> str | None:
    """取消：终态不可取消；running 只置 canceling 由 worker 协作退出；其余直接 canceled。"""
    now = utcnow()
    async with session() as s:
        row = await s.get(FlowTaskRow, task_id)
        if row is None:
            return None
        if row.status in TERMINAL:
            return row.status
        if row.status == RUNNING:
            await s.execute(
                update(FlowTaskRow)
                .where(FlowTaskRow.task_id == task_id)
                .values(status=CANCELING, updated_at=now)
            )
            await s.commit()
            return CANCELING
        await s.execute(
            update(FlowTaskRow)
            .where(FlowTaskRow.task_id == task_id)
            .values(
                status=CANCELED,
                finished_at=now,
                updated_at=now,
                lease_expires_at=None,
                processing_node=None,
                callback_status=(
                    CALLBACK_PENDING if row.callback_url else CALLBACK_SKIPPED
                ),
                callback_next_at=now,
            )
        )
        await s.commit()
        return CANCELED


async def finish_canceled(task_id: str, node_id: str,
                          *, usage: dict | None = None) -> None:
    # 这句接下来去查询响应、回调体和出站回调三处，摘得出码才算「按码分支」的一条 ——
    # 留着裸文本，宏视拿到的就是 code=null + 一句中文，等于又多一种判据。
    await _finish(task_id, node_id, CANCELED, result=None,
                  error=f"{ec.CANCELED}: 已取消", usage=usage)


# ---------------------------------------------------------------------------
# sweeper：租约过期回收
# ---------------------------------------------------------------------------

async def sweep_expired_leases() -> dict[str, int]:
    """租约过期回收：running 退回 pending（次数用尽判 failed），canceling 判 canceled。

    这是「DB 当真相」的兜底：进程被 kill -9、机器重启、事件循环卡死都只表现为
    心跳停止，任务不会永远卡在 running。

    canceling 一并收：用户已点取消、worker 却没来得及落终态就死了，这种行不该
    退回重跑（重跑等于把用户撤掉的任务又跑一遍），直接判 canceled。
    """
    now = utcnow()
    stats = {"requeued": 0, "failed": 0, "canceled": 0}
    async with session() as s:
        stale = list(
            (
                await s.scalars(
                    select(FlowTaskRow).where(
                        and_(
                            FlowTaskRow.status.in_((RUNNING, CANCELING)),
                            FlowTaskRow.lease_expires_at.is_not(None),
                            FlowTaskRow.lease_expires_at < now,
                        )
                    )
                )
            ).all()
        )
        for row in stale:
            if row.status == CANCELING:
                await s.execute(
                    update(FlowTaskRow)
                    .where(
                        and_(
                            FlowTaskRow.task_id == row.task_id,
                            FlowTaskRow.status == CANCELING,
                        )
                    )
                    .values(
                        status=CANCELED,
                        finished_at=now,
                        updated_at=now,
                        lease_expires_at=None,
                        processing_node=None,
                        error=f"{ec.CANCELED}: 已取消（租约过期，由回收兜底落终态）",
                        callback_status=(
                            CALLBACK_PENDING if row.callback_url else CALLBACK_SKIPPED
                        ),
                        callback_next_at=now,
                    )
                )
                stats["canceled"] += 1
            elif row.attempt < row.max_attempts:
                await s.execute(
                    update(FlowTaskRow)
                    .where(
                        and_(
                            FlowTaskRow.task_id == row.task_id,
                            FlowTaskRow.status == RUNNING,
                        )
                    )
                    .values(
                        status=PENDING,
                        next_retry_at=now,
                        lease_expires_at=None,
                        processing_node=None,
                        error=f"租约过期，已退回重跑（第 {row.attempt} 次）",
                        updated_at=now,
                    )
                )
                stats["requeued"] += 1
            else:
                await s.execute(
                    update(FlowTaskRow)
                    .where(
                        and_(
                            FlowTaskRow.task_id == row.task_id,
                            FlowTaskRow.status == RUNNING,
                        )
                    )
                    .values(
                        status=FAILED,
                        finished_at=now,
                        updated_at=now,
                        lease_expires_at=None,
                        processing_node=None,
                        error="租约过期且重试次数用尽",
                        callback_status=(
                            CALLBACK_PENDING if row.callback_url else CALLBACK_SKIPPED
                        ),
                        callback_next_at=now,
                    )
                )
                stats["failed"] += 1
        await s.commit()
    return stats


# ---------------------------------------------------------------------------
# 回调投递（outbox）
# ---------------------------------------------------------------------------

def _callback_due_clause(now: datetime) -> Any:
    """这一条现在该不该投：等着投（到点或没排期），或上一台拿它的进程已经没影了。

    ``sending`` 那半个条件是崩溃回收：投递器占住一条后就死了，那一行不会自己回到
    ``pending``。按租约到期重抢，和 worker 那边 ``sweep_expired_leases`` 同一个道理，
    只是这里不用另起一个清理器 —— 租约时刻本来就写在 ``callback_next_at`` 上。
    """
    return or_(
        and_(
            FlowTaskRow.callback_status == CALLBACK_PENDING,
            or_(
                FlowTaskRow.callback_next_at.is_(None),
                FlowTaskRow.callback_next_at <= now,
            ),
        ),
        and_(
            FlowTaskRow.callback_status == CALLBACK_SENDING,
            FlowTaskRow.callback_next_at.is_not(None),
            FlowTaskRow.callback_next_at <= now,
        ),
    )


async def load_callback_due(limit: int = 20) -> list[FlowTaskRow]:
    now = utcnow()
    async with session() as s:
        return list(
            (
                await s.scalars(
                    select(FlowTaskRow)
                    .where(
                        and_(
                            _callback_due_clause(now),
                            FlowTaskRow.callback_url.is_not(None),
                        )
                    )
                    .order_by(FlowTaskRow.callback_next_at)
                    .limit(max(1, min(int(limit), 100)))
                )
            ).all()
        )


async def claim_callback_batch(
    limit: int = 20, *, lease_secs: int = 60,
) -> list[FlowTaskRow]:
    """抢一批待投回调并占成 ``sending``，抢到的才归本轮投。

    为什么不能只 ``load_callback_due`` 就读：两条投递径（多实例部署、后台手动重投撞上
    轮询、同一进程里多起一个投递器）同时读到同一批 ``pending`` 行，就会各发一遍，宏视
    收到两条一模一样的结果。提交侧那把 ``event_id`` 幂等挡不住它 —— 那条管的是「同一件
    事别跑两遍模型」，不管「同一个结果别发两遍通知」。

    判据照 :func:`claim_next`：候选先读，再逐条按条件 UPDATE 看 ``rowcount``，不加新列
    （``callback_next_at`` 兼作租约到期时刻，MySQL 与 SQLite 同一条语句都跑得通）。
    租约只管「别两个人同时投」，不保证一条只发一次：占住之后、落账之前进程被杀，那一行
    到期后会被重抢，宏视仍可能收到第二条 —— 所以他们对账按 ``task_id`` 幂等那一句还是要留。
    """
    now = utcnow()
    due = [row.task_id for row in await load_callback_due(limit)]
    claimed: list[str] = []
    async with session() as s:
        for task_id in due:
            res = await s.execute(
                update(FlowTaskRow)
                .where(
                    and_(
                        FlowTaskRow.task_id == task_id,
                        _callback_due_clause(now),
                    )
                )
                .values(
                    callback_status=CALLBACK_SENDING,
                    callback_next_at=_plus(now, max(1, int(lease_secs))),
                    updated_at=now,
                )
            )
            if res.rowcount == 1:
                claimed.append(task_id)
        await s.commit()
        rows = []
        for task_id in claimed:
            row = await s.get(FlowTaskRow, task_id)
            if row is not None:
                await s.refresh(row)
                rows.append(row)
    return rows


async def mark_callback_sent(
    task_id: str, *, ok: bool, code: int | None, error: str | None, attempts: int,
    max_attempts: int, next_delay: int,
) -> None:
    now = utcnow()
    values: dict[str, Any] = {
        "callback_attempts": attempts,
        "callback_code": code,
        "callback_last_error": error,
        "updated_at": now,
    }
    if ok:
        values.update(callback_status=CALLBACK_SUCCEEDED, callback_next_at=None)
    elif attempts >= max_attempts:
        values.update(callback_status=CALLBACK_FAILED, callback_next_at=None)
    else:
        values.update(callback_status=CALLBACK_PENDING, callback_next_at=_plus(now, next_delay))
    async with session() as s:
        await s.execute(
            update(FlowTaskRow)
            .where(FlowTaskRow.task_id == task_id)
            .values(**values)
        )
        await s.commit()


# ---------------------------------------------------------------------------
# 运维辅助
# ---------------------------------------------------------------------------

async def purge_events(before_seconds: int = 86400) -> int:
    """事件表只追加，需要定期清理，否则长跑会无限膨胀。"""
    cutoff = _plus(utcnow(), -abs(int(before_seconds)))
    async with session() as s:
        res = await s.execute(
            delete(FlowTaskEventRow).where(FlowTaskEventRow.created_at < cutoff)
        )
        await s.commit()
    return int(res.rowcount or 0)


# ---------------------------------------------------------------------------
# 步骤结果（flow_task_steps）
# ---------------------------------------------------------------------------

async def step_summaries(task_id: str) -> list[dict]:
    """步骤概览：名称/类型/大小/预览。

    刻意**不选 data 列** —— 转写这类正文一行就是上百 KB，看板列表和详情为了显示
    「每步输出了什么」而去解压全部正文，是上一版接口体积失控的直接原因。
    """
    async with session() as s:
        rows = (
            await s.execute(
                select(
                    FlowTaskStepRow.step_name,
                    FlowTaskStepRow.valuetype,
                    FlowTaskStepRow.raw_bytes,
                    FlowTaskStepRow.stored_bytes,
                    FlowTaskStepRow.preview,
                    FlowTaskStepRow.truncated,
                )
                .where(FlowTaskStepRow.task_id == task_id)
                .order_by(FlowTaskStepRow.created_at, FlowTaskStepRow.step_name)
            )
        ).all()
    return [
        {
            "step": r[0], "valuetype": r[1], "bytes": r[2], "stored_bytes": r[3],
            "preview": r[4], "truncated": bool(r[5]),
        }
        for r in rows
    ]


async def step_full(task_id: str, step_name: str) -> Any:
    """按主键取单步全文（解压 + 反序列化）。找不到返回 None。"""
    async with session() as s:
        row = (
            await s.execute(
                select(FlowTaskStepRow).where(
                    and_(FlowTaskStepRow.task_id == task_id,
                         FlowTaskStepRow.step_name == step_name)
                )
            )
        ).scalar_one_or_none()
    if row is None:
        return None
    from common.flow_store import _decode

    return _decode(row.data, row.encoding)


async def last_offered(session_id: str, flow_type: str | None = None,
                       tenant_id: str | None = None, within: int = 3) -> list[str]:
    """这个会话最近几轮里，上一屏画出去过的那排「出路」（可点的说法名单）。

    为什么要从步骤表里翻而不是等草稿：走到「做不到」那一屏的那一轮**没有草稿可留**（那是
    失败出口，一份草稿都没落），可客户常常隔一句才点那排里的另一条。名单不带回来，第二轮
    点的那条就被当成新增规则并排存着 —— 12-08 台上那条三步序列（做不到 → 点「物品出现」→
    再点「人员出现」）照出来的正是这个。

    只数最近 ``within`` 行、且**最近一轮优先**：隔太多轮还拿旧名单当「他正要点的那排」，
    等于把客户后来自己说的一条规则删掉，那比多一条更糟。
    """
    cond = [FlowTaskRow.session_id == session_id]
    if flow_type:
        cond.append(FlowTaskRow.flow_type == flow_type)
    if tenant_id:
        cond.append(FlowTaskRow.tenant_id == tenant_id)
    async with session() as s:
        ids = [r[0] for r in (await s.execute(
            select(FlowTaskRow.task_id).where(and_(*cond))
            .order_by(FlowTaskRow.created_at.desc()).limit(max(1, int(within)))
        )).all()]
        if not ids:
            return []
        rows = (await s.execute(
            select(FlowTaskStepRow.task_id, FlowTaskStepRow.data,
                   FlowTaskStepRow.encoding)
            .where(FlowTaskStepRow.task_id.in_(ids))
        )).all()
    from common.flow_store import _decode
    from common.step_view import unwrap

    order = {tid: n for n, tid in enumerate(ids)}      # 0 = 最近那一轮
    for tid, data, enc in sorted(rows, key=lambda r: order.get(r[0], len(ids))):
        # 步骤表里存的是整份 ``StepResult.to_dict()``（``{"ok":…, "data":…}``），
        # 出路那两格在 ``data`` 底下 —— 少剥这一层，读到的永远是空。
        got = unwrap(_decode(data, enc))
        if not isinstance(got, dict):
            continue
        pool = ((got.get("alternatives") or {}).get("options")
                if isinstance(got.get("alternatives"), dict) else None) \
            or ((got.get("draft") or {}).get("offered")
                if isinstance(got.get("draft"), dict) else None) \
            or got.get("offered") or []
        names = [str(x or "").strip() for x in pool if str(x or "").strip()]
        if names:
            return names
    return []


async def delete_steps(task_id: str) -> int:
    """删掉一个任务的全部步骤结果（保留策略用；任务行删除前先删这里）。"""
    async with session() as s:
        res = await s.execute(
            delete(FlowTaskStepRow).where(FlowTaskStepRow.task_id == task_id)
        )
        await s.commit()
    return int(res.rowcount or 0)


async def purge_steps(before_seconds: int = 7 * 86400) -> int:
    """按写入时间清理步骤结果，走 ``ix_flow_task_steps_created``，不扫主表。"""
    cutoff = _plus(utcnow(), -abs(int(before_seconds)))
    async with session() as s:
        res = await s.execute(
            delete(FlowTaskStepRow).where(FlowTaskStepRow.created_at < cutoff)
        )
        await s.commit()
    return int(res.rowcount or 0)


def _plus(dt, seconds: int):
    from datetime import timedelta

    return dt + timedelta(seconds=seconds)


# ---------------------------------------------------------------------------
# 保留窗口：按时间清理（后台「存储」页与 sweeper 共用）
# ---------------------------------------------------------------------------

async def count_awaiting_before(seconds: int) -> int:
    """挂起超过这个时长、会被关掉的条数（dry-run 用，不落 UPDATE）。"""
    cutoff = _plus(utcnow(), -abs(int(seconds)))
    async with session() as s:
        return int((await s.execute(
            select(func.count()).select_from(FlowTaskRow)
            .where(FlowTaskRow.status == AWAITING,
                   FlowTaskRow.created_at < cutoff)
        )).scalar() or 0)


async def expire_awaiting(seconds: int, *, batch: int = 200) -> int:
    """把「等用户回答」等过期的挂起任务关成 canceled，返回关掉的条数。

    为什么这一条要存在：挂起行不占 worker，所以以前谁也不管它 —— ``latest_by_session``
    只认最近一行是不是 awaiting，于是三天前那句没答完的话会一直占着这个会话，客户三天后
    再说同一句，续跑的是当初那份草稿（他早换需求了）。关掉之后他再说一句就是新会话。

    只碰 awaiting，不碰 running/pending（那是 worker 的活）；``error`` 那句是给客户看的
    收口说明，走的是任务详情与后台列表，不进模型也不进日志打印路径。
    """
    if seconds <= 0:
        return 0
    now = utcnow()
    cutoff = _plus(now, -abs(int(seconds)))
    async with session() as s:
        ids = list((await s.scalars(
            select(FlowTaskRow.task_id)
            .where(FlowTaskRow.status == AWAITING, FlowTaskRow.created_at < cutoff)
            .limit(max(1, int(batch)))
        )).all())
        if not ids:
            return 0
        await s.execute(
            update(FlowTaskRow)
            .where(FlowTaskRow.task_id.in_(ids))
            .values(status=CANCELED, finished_at=now, updated_at=now,
                    lease_expires_at=None, processing_node=None,
                    error=f"{ec.CANCELED}: 这一轮没等到你的回答，先关了；"
                          f"再说一句会重新起")
        )
        await s.commit()
    return len(ids)


async def count_events_before(seconds: int) -> int:
    """将要被清掉的事件行数（dry-run 用，不落 DELETE）。"""
    cutoff = _plus(utcnow(), -abs(int(seconds)))
    async with session() as s:
        return int((await s.execute(
            select(func.count()).select_from(FlowTaskEventRow)
            .where(FlowTaskEventRow.created_at < cutoff)
        )).scalar() or 0)


async def count_steps_before(seconds: int) -> dict[str, int]:
    """将要被清掉的步骤行数与字节数（dry-run 用）。"""
    cutoff = _plus(utcnow(), -abs(int(seconds)))
    async with session() as s:
        row = (await s.execute(
            select(func.count(), func.sum(FlowTaskStepRow.stored_bytes),
                   func.sum(FlowTaskStepRow.raw_bytes))
            .where(FlowTaskStepRow.created_at < cutoff)
        )).one()
    return {"rows": int(row[0] or 0), "stored_bytes": int(row[1] or 0),
            "raw_bytes": int(row[2] or 0)}


async def purge_terminal_tasks(seconds: int, *, dry_run: bool = False,
                               batch: int = 500) -> dict[str, int]:
    """删掉早于窗口的**终态**任务，连带它的步骤行与事件行。

    只碰 succeeded/failed/canceled：pending/running/awaiting 的行即使很老也不能删，
    那是「还活着」的凭据（awaiting 挂几天等人确认是正常业务）。删除顺序是子表在前，
    中途失败也不会留下指向已消失主表的孤儿行。
    """
    cutoff = _plus(utcnow(), -abs(int(seconds)))
    out = {"tasks": 0, "steps": 0, "events": 0, "stored_bytes": 0}
    async with session() as s:
        ids = [r[0] for r in (await s.execute(
            select(FlowTaskRow.task_id)
            .where(FlowTaskRow.status.in_(TERMINAL))
            .where(FlowTaskRow.finished_at < cutoff)
            .limit(batch)
        )).all()]
    if not ids:
        return out
    if dry_run:
        async with session() as s:
            out["tasks"] = len(ids)
            row = (await s.execute(
                select(func.count(), func.sum(FlowTaskStepRow.stored_bytes))
                .where(FlowTaskStepRow.task_id.in_(ids))
            )).one()
            out["steps"] = int(row[0] or 0)
            out["stored_bytes"] = int(row[1] or 0)
            out["events"] = int((await s.execute(
                select(func.count()).select_from(FlowTaskEventRow)
                .where(FlowTaskEventRow.task_id.in_(ids))
            )).scalar() or 0)
        return out
    async with session() as s:
        r = await s.execute(delete(FlowTaskStepRow).where(
            FlowTaskStepRow.task_id.in_(ids)))
        out["steps"] = int(r.rowcount or 0)
        r = await s.execute(delete(FlowTaskEventRow).where(
            FlowTaskEventRow.task_id.in_(ids)))
        out["events"] = int(r.rowcount or 0)
        r = await s.execute(delete(FlowTaskRow).where(
            FlowTaskRow.task_id.in_(ids)))
        out["tasks"] = int(r.rowcount or 0)
        await s.commit()
    return out


async def purge_task(task_id: str) -> dict[str, Any] | None:
    """删掉**一条**任务，连带它的步骤行与事件行。行不存在回 ``None``。

    判据和 :func:`purge_terminal_tasks` 同一把尺子（只碰终态），差的只是「按时间扫一批」
    和「按 task_id 点一条」。这条必须写死在同源，否则会出现窗口清理认为还不能删的行、
    后台手一下就没了 —— 两个入口对同一条任务给出不同的「能不能删」，页面和运维就再也
    对不上账了。

    非终态要挡在库里而不是页面上：``pending``/``running`` 的行是「这条报警还没出结论」
    的唯一凭据，删掉等于让它无声消失 —— 宏视按「没回调就是还在跑」等着，而我方再没
    这一条可查；``awaiting`` 更是在等人确认的中间态，删了连确认的地方都没了。所以这里
    回一句先取消：取消是协作式的（worker 在检查点收手、落成 ``canceled``），那之后就是
    终态，能删。

    三张表之间没有外键（建表时就没写），所以顺序照 ``purge_terminal_tasks``：子表在前、
    同一个 session 一次提交。``usage_*`` 和 ``callback_*`` 都是主表列，跟着这一行一起
    消失 —— 也就是说「这一条花过多少钱」的账一起没了，这是删除权的代价，不是这一刀的
    缺陷，接口层要把这句话带给操作的人。
    """
    async with session() as s:
        row = (await s.execute(
            select(FlowTaskRow).where(FlowTaskRow.task_id == task_id)
        )).scalar_one_or_none()
        if row is None:
            return None
        if row.status not in TERMINAL:
            return {"ok": False,
                    "reason": f"任务还在 {row.status}，只有终态能删；"
                              "要先中止请走取消接口，等它落成 canceled 之后再删"}
        r = await s.execute(delete(FlowTaskStepRow).where(
            FlowTaskStepRow.task_id == task_id))
        steps = int(r.rowcount or 0)
        r = await s.execute(delete(FlowTaskEventRow).where(
            FlowTaskEventRow.task_id == task_id))
        events = int(r.rowcount or 0)
        r = await s.execute(delete(FlowTaskRow).where(
            FlowTaskRow.task_id == task_id))
        task_rows = int(r.rowcount or 0)
        status, finished = row.status, row.finished_at
        await s.commit()
    return {"ok": True, "task_id": task_id, "status": status,
            "finished_at": finished, "steps": steps, "events": events,
            "task": task_rows}


async def search_tasks(
    *,
    flow_type: str | None = None,
    status: str | None = None,
    keyword: str | None = None,
    callback_status: str | None = None,
    tenant_id: str | None = None,
    no_tenant: bool = False,
    created_from: datetime | None = None,
    created_to: datetime | None = None,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[FlowTaskRow], int]:
    """后台任务列表：筛选 + 分页 + 总数。

    和 ``list_tasks`` 分开写是因为这里要同时给 total（分页器要用），而且关键词只允许
    打在 task_id / biz_key 这两个有索引或基数极低的列上 —— 去 JSON 列里 LIKE 会让
    列表接口变成全表扫，开发库上实测一次就是几百毫秒。

    ``created_from`` / ``created_to`` 是**左闭右开**的 UTC naive 区间（页面选的是日期，
    换算在 ``task_db.when_to_utc`` 里做，接口层不许自己猜时区）。这里不校验谁大谁小：
    区间反了查出来是空，接口那层会当场拒掉，不让页面显示一个看起来正常的空列表。
    """
    cond = []
    if flow_type:
        cond.append(FlowTaskRow.flow_type == flow_type)
    if status:
        cond.append(FlowTaskRow.status == status)
    if callback_status:
        cond.append(FlowTaskRow.callback_status == callback_status)
    if tenant_id:
        cond.append(FlowTaskRow.tenant_id == tenant_id)
    if no_tenant:
        # 「后台/未登记」那一档：看板自己跑的流程和历史上没有归属的任务都是 NULL，
        # 不给这条筛选就没法把它们和「有租户的」分开数。
        cond.append(FlowTaskRow.tenant_id.is_(None))
    if created_from:
        cond.append(FlowTaskRow.created_at >= created_from)
    if created_to:
        cond.append(FlowTaskRow.created_at < created_to)
    if keyword:
        like = f"%{keyword.strip()}%"
        cond.append(or_(FlowTaskRow.task_id.like(like), FlowTaskRow.biz_key.like(like)))
    where = and_(*cond) if cond else True
    limit = max(1, min(int(limit), 200))
    async with session() as s:
        total = int((await s.execute(
            select(func.count()).select_from(FlowTaskRow).where(where)
        )).scalar() or 0)
        rows = list((await s.scalars(
            select(FlowTaskRow).where(where)
            .order_by(FlowTaskRow.created_at.desc())
            .limit(limit).offset(max(0, int(offset)))
        )).all())
    return rows, total


async def reset_callback(task_id: str) -> dict[str, Any] | None:
    """手动重投回调：把 outbox 状态清回 pending、尝试次数归零。

    只改投递账本，不动任务本身的状态；已经成功的任务重投是合法操作（第三方漏收、
    或者他们那边改了接收端），但会再发一次，页面上要说清楚。
    """
    now = utcnow()
    async with session() as s:
        row = (await s.execute(
            select(FlowTaskRow).where(FlowTaskRow.task_id == task_id)
        )).scalar_one_or_none()
        if row is None:
            return None
        if not row.callback_url:
            return {"ok": False, "reason": "该任务没有 callback_url"}
        if row.status not in TERMINAL:
            return {"ok": False, "reason": f"任务还在 {row.status}，终态才会投递回调"}
        await s.execute(
            update(FlowTaskRow).where(FlowTaskRow.task_id == task_id).values(
                callback_status=CALLBACK_PENDING,
                callback_attempts=0,
                callback_next_at=now,
                callback_code=None,
                callback_last_error=None,
                updated_at=now,
            )
        )
        await s.commit()
    return {"ok": True, "task_id": task_id}
