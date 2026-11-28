"""保留窗口与清理：把「表只会越来越大」这件事收敛成三个可配置的时间窗。

三个窗口（都在设置中心里，见 ``common/settings.py`` 的「保留」组）：

- 事件 ``FLOW_EVENT_RETENTION_SECS`` —— append-only 表，不删就是无上限增长；
- 步骤正文 ``FLOW_STEP_RETENTION_DAYS`` —— 只删 BLOB，留任务行和预览，老任务在列表里
  还在、只是全文取不回（取不回时接口标 ``unavailable``，不报错）；
- 终态任务 ``FLOW_TASK_RETENTION_DAYS`` —— 连任务行一起删，只碰 succeeded/failed/canceled。

清理有两个入口：sweeper 每 N 轮自动做一次（``retention.apply``），后台「存储」页可以先
``plan`` 看影响面再手动执行。两者走同一套窗口读取，所以「页面上看到会删多少」和
「自动清理实际删多少」是同一个口径。
"""
from __future__ import annotations

from typing import Any

DAY = 86400


def windows() -> dict[str, int]:
    """当前生效的窗口（秒）。0 表示该窗口关闭，不清理。"""
    from common import settings

    return {
        "events_secs": settings.get_int("FLOW_EVENT_RETENTION_SECS"),
        "steps_secs": settings.get_int("FLOW_STEP_RETENTION_DAYS") * DAY,
        "tasks_secs": settings.get_int("FLOW_TASK_RETENTION_DAYS") * DAY,
        # 「等回答」的挂起行不是垃圾，但它也不能永远占着会话 —— 这一窗关的是状态不是行，
        # 所以排在天删之前：同一轮里关掉的挂起，若也过了终态窗口就一起删掉。
        "await_secs": settings.get_int("FLOW_AWAIT_EXPIRE_DAYS") * DAY,
    }


async def plan() -> dict[str, Any]:
    """dry-run：各窗口下会被删多少行、释放多少字节。不落任何 DELETE。"""
    from common import task_repo

    w = windows()
    out = {"windows": w, "events_rows": 0, "steps_rows": 0,
           "steps_stored_bytes": 0, "steps_raw_bytes": 0,
           "tasks": 0, "task_steps": 0, "task_events": 0, "task_bytes": 0,
           "awaiting_closed": 0}
    if w.get("await_secs", 0) > 0:
        out["awaiting_closed"] = await task_repo.count_awaiting_before(w["await_secs"])
    if w["events_secs"] > 0:
        out["events_rows"] = await task_repo.count_events_before(w["events_secs"])
    if w["steps_secs"] > 0:
        st = await task_repo.count_steps_before(w["steps_secs"])
        out.update({"steps_rows": st["rows"], "steps_stored_bytes": st["stored_bytes"],
                    "steps_raw_bytes": st["raw_bytes"]})
    if w["tasks_secs"] > 0:
        t = await task_repo.purge_terminal_tasks(w["tasks_secs"], dry_run=True)
        out.update({"tasks": t["tasks"], "task_steps": t["steps"],
                    "task_events": t["events"], "task_bytes": t["stored_bytes"]})
    # 事件行按每行 ~150B 估（实测：start/done 事件都是短 JSON），只用来给个量级
    out["freed_bytes_est"] = (out["steps_stored_bytes"] + out["task_bytes"]
                              + (out["events_rows"] + out["task_events"]) * 150)
    return out


async def apply(*, batch: int = 500) -> dict[str, int]:
    """按窗口真删。顺序：先步骤正文，再整任务（连带子表），最后事件。

    步骤正文删在整任务之前，是为了让「正文窗口 7 天、任务窗口 30 天」这种配置下
    老任务只剩预览 —— 反过来先删任务行会留下没有主人的步骤行。
    """
    from common import task_repo

    w = windows()
    done: dict[str, int] = {}
    if w.get("await_secs", 0) > 0:
        # 先关挂起，再删终态：这一轮关掉的行如果也过了终态窗口，同一遍就一起清了
        done["awaiting_closed"] = await task_repo.expire_awaiting(w["await_secs"])
    if w["steps_secs"] > 0:
        done["steps"] = await task_repo.purge_steps(w["steps_secs"])
    if w["tasks_secs"] > 0:
        t = await task_repo.purge_terminal_tasks(w["tasks_secs"], batch=batch)
        done.update({"tasks": t["tasks"], "task_steps": t["steps"],
                     "task_events": t["events"]})
    if w["events_secs"] > 0:
        done["events"] = await task_repo.purge_events(w["events_secs"])
    return done


async def stats() -> dict[str, Any]:
    """三张表现在有多大，给后台「存储」页和清理结果对比用。"""
    from sqlalchemy import func, select, text

    from common import task_db, task_repo
    from common.task_db import FlowTaskEventRow, FlowTaskRow, FlowTaskStepRow

    async with task_db.session() as s:
        tasks = int((await s.execute(select(func.count()).select_from(FlowTaskRow))
                     ).scalar() or 0)
        events = int((await s.execute(select(func.count()).select_from(FlowTaskEventRow))
                      ).scalar() or 0)
        steps = (await s.execute(
            select(func.count(), func.sum(FlowTaskStepRow.stored_bytes),
                   func.sum(FlowTaskStepRow.raw_bytes),
                   func.sum(func.length(FlowTaskStepRow.preview)))
        )).one()
        main = (await s.execute(
            select(func.sum(func.length(FlowTaskRow.trace)),
                   func.sum(func.length(FlowTaskRow.result)))
        )).one()

    out = {
        "tasks": tasks,
        "events": events,
        "step_rows": int(steps[0] or 0),
        "step_stored_bytes": int(steps[1] or 0),
        "step_raw_bytes": int(steps[2] or 0),
        "preview_bytes": int(steps[3] or 0),
        # 主表 JSON 列的字符长度：这是「行会不会又变大」的直接指标，正常应该是 KB 级
        "main_json_bytes": int((main[0] or 0) + (main[1] or 0)),
    }
    if task_db.dialect_name() == "mysql":
        try:
            async with task_db.session() as s:
                rows = (await s.execute(text(
                    "SELECT TABLE_NAME, DATA_LENGTH, INDEX_LENGTH FROM information_schema"
                    ".TABLES WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME IN "
                    "('flow_tasks','flow_task_events','flow_task_steps','flow_settings')"
                ))).all()
            out["mysql_table_bytes"] = {
                str(r[0]): int((r[1] or 0) + (r[2] or 0)) for r in rows
            }
        except Exception:
            pass
    return out
