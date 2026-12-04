# -*- coding: utf-8 -*-
"""运维自检里那行「行为层的账」。

配置吃的是哪一份，写在 ``/api/admin/health`` 的 ``settings_source`` 里；这一模块补的是
**另一类看不见**：区域归属这一刀，最近有多少次其实没核到。

为什么要有这一行：``rule_regions`` 给 ``unknown`` 时按既定口径**不压命中**（宁可多推一条
让人看一眼，不能少推一条出事后查不出原因）。单条这样是对的，攒起来就不是了 ——
如果模型连续几百条都给不出「这条事件由哪个目标支撑」，那一帧一帧的「判不了」实际等于
「区域约束这段时间根本没生效」，而每一条报文都合法、每一条都不报错。没有任何一处会喊，
这就是新的静默路径。这一行就是让它喊。

判据只在这一处算，接口与页面都读同一份结果。
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import and_, select

from common import settings
from common.task_db import FlowTaskRow, FlowTaskStepRow, session

#: 少于这么多条不报警：样本小的时候比例没有意义（十条里两条 unknown 就 20%，会天天报）。
MIN_ENTRIES_FOR_WARN = 10


def window() -> int:
    """看最近多少条。设置中心那一格，改了立即生效、不用重启。"""
    return int(settings.get_int("SELFCHECK_REGION_WINDOW"))


def warn_pct() -> int:
    """unknown 占比超过这个百分比就提示。"""
    return int(settings.get_int("SELFCHECK_REGION_WARN_PCT"))


def summarize(statuses: list[str], *, rows_read: int, window_size: int,
              threshold: int) -> dict[str, Any]:
    """把一串 ``inside`` / ``outside`` / ``unknown`` 算成自检那一行。

    纯函数：接口、测线、以后别的读处都从这一份算，不各写一遍百分比。
    """
    inside = statuses.count("inside")
    outside = statuses.count("outside")
    unknown = statuses.count("unknown")
    total = len(statuses)
    pct = round(100.0 * unknown / total, 1) if total else 0.0
    return {
        "bound_rules": total,
        "inside": inside,
        "outside": outside,
        "unknown": unknown,
        "unknown_pct": pct,
        "threshold_pct": threshold,
        "warn": bool(total >= MIN_ENTRIES_FOR_WARN and pct > threshold),
        "rows_read": rows_read,
        "window": window_size,
        # 样本太小就别把比例当结论：这一格给页面看，免得把「2 条里 1 条」读成「50%」
        "meaningful": total >= MIN_ENTRIES_FOR_WARN,
    }


def callback_windows() -> tuple[int, int]:
    """回调这一行看最近多少条、失败占比超过几成报警（两格都在设置中心，热生效）。"""
    return (int(settings.get_int("SELFCHECK_CALLBACK_WINDOW")),
            int(settings.get_int("SELFCHECK_CALLBACK_WARN_PCT")))


def summarize_callbacks(statuses: list[str], *, rows_read: int, window_size: int,
                        threshold: int) -> dict[str, Any]:
    """把一串回调状态算成自检那一行。跟 :func:`summarize` 同一条规矩：只算一处。

    分母是**已经落定的那些**（成功 + 放弃重投的失败），不含还在排队/正在投的：一条刚登记
    的任务停在 ``pending`` 不是故障，把它算进失败率会让低峰期读数假高。
    ``skipped``（任务本来就没带回调地址）在上游就被筛掉，不进这里。
    """
    from common.task_db import (
        CALLBACK_FAILED, CALLBACK_PENDING, CALLBACK_SENDING, CALLBACK_SUCCEEDED,
    )

    delivered = statuses.count(CALLBACK_SUCCEEDED)
    failed = statuses.count(CALLBACK_FAILED)
    in_flight = statuses.count(CALLBACK_PENDING) + statuses.count(CALLBACK_SENDING)
    settled = delivered + failed
    pct = round(100.0 * failed / settled, 1) if settled else 0.0
    return {
        "settled": settled,
        "delivered": delivered,
        "failed": failed,
        "in_flight": in_flight,
        "failed_pct": pct,
        "threshold_pct": threshold,
        "warn": bool(settled >= MIN_ENTRIES_FOR_WARN and pct > threshold),
        "rows_read": rows_read,
        "window": window_size,
        "meaningful": settled >= MIN_ENTRIES_FOR_WARN,
    }


async def callback_delivery(limit: int | None = None) -> dict[str, Any]:
    """最近 N 条**带回调地址**的任务里，有多少条最终没投出去。

    为什么要有这一行：投递失败是就地记账的 —— 重试次数用光就把那行写成 ``failed``，
    原因留在 ``callback_last_error``，然后没有任何人会再看它。单条失败是正常业务
    （对方 500、地址写错、闸拦下内网地址），攒成一片就是「我们一直在推、对面一条没收到」，
    而每条报文照样合法、接口照样回 200。这一行就是让它喊出来。
    """
    win, threshold = callback_windows()
    size = int(limit) if limit else win
    if size <= 0:
        return summarize_callbacks([], rows_read=0, window_size=size, threshold=threshold)
    from common.task_db import (
        CALLBACK_FAILED, CALLBACK_PENDING, CALLBACK_SENDING, CALLBACK_SUCCEEDED)

    try:
        async with session() as s:
            rows = (
                await s.execute(
                    select(FlowTaskRow.callback_status)
                    .where(FlowTaskRow.callback_url.is_not(None))
                    .where(FlowTaskRow.callback_status.in_(
                        [CALLBACK_SUCCEEDED, CALLBACK_FAILED,
                         CALLBACK_PENDING, CALLBACK_SENDING]))
                    .order_by(FlowTaskRow.created_at.desc())
                    .limit(size)
                )
            ).all()
    except Exception as exc:  # noqa: BLE001 - 自检不许把 health 带崩
        return {"error": f"读最近回调账没成：{type(exc).__name__}: {str(exc)[:80]}"}

    statuses = [str(r[0]) for r in rows if r[0]]
    return summarize_callbacks(statuses, rows_read=len(rows),
                               window_size=size, threshold=threshold)


async def region_attribution(limit: int | None = None) -> dict[str, Any]:
    """最近 N 条识别结果里，带区域绑定的规则一共给了多少 ``unknown``。

    读的是 ``match_rules`` 那一步的正文（三个出口同源那一份），所以这里看到的比例
    和宏视在回调/查询里看到的 ``rule_regions`` 是同一件事，不是第二套统计。
    """
    size = int(limit) if limit else window()
    if size <= 0:
        return summarize([], rows_read=0, window_size=size, threshold=warn_pct())
    try:
        async with session() as s:
            rows = (
                await s.execute(
                    select(FlowTaskStepRow.data, FlowTaskStepRow.encoding)
                    .join(FlowTaskRow, FlowTaskRow.task_id == FlowTaskStepRow.task_id)
                    .where(and_(
                        FlowTaskStepRow.step_name == "match_rules",
                        FlowTaskRow.flow_type == "alarm_recognize",
                        FlowTaskRow.status == "succeeded",
                    ))
                    .order_by(FlowTaskRow.created_at.desc())
                    .limit(size)
                )
            ).all()
    except Exception as exc:  # noqa: BLE001 - 自检不许把 health 带崩
        return {"error": f"读最近识别结果没成：{type(exc).__name__}: {str(exc)[:80]}"}

    from common.flow_store import _decode

    statuses: list[str] = []
    for raw, encoding in rows:
        try:
            payload = _decode(raw, encoding)
        except Exception:  # noqa: BLE001 - 单条读不出来就跳过，不拦整行自检
            continue
        data = payload.get("data") if isinstance(payload, dict) else None
        check = ((data or {}).get("region_check") or {}).get("rule_regions") or {}
        for side in ("focus", "mute"):
            for state in (check.get(side) or {}).values():
                if isinstance(state, str):
                    statuses.append(state)
    return summarize(statuses, rows_read=len(rows), window_size=size, threshold=warn_pct())
