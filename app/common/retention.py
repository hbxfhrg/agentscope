"""保留窗口与清理：把「表只会越来越大」这件事收敛成几格可配置的窗。

管五样（都在设置中心里，见 ``common/settings.py`` 的「保留」组）：

- 事件 ``FLOW_EVENT_RETENTION_SECS`` —— append-only 表，不删就是无上限增长；
- 步骤正文 ``FLOW_STEP_RETENTION_DAYS`` —— 只删 BLOB，留任务行和预览，老任务在列表里
  还在、只是全文取不回（取不回时接口标 ``unavailable``，不报错）；
- 终态任务 ``FLOW_TASK_RETENTION_DAYS`` —— 连任务行一起删，只碰 succeeded/failed/canceled。
- 挂起会话 ``FLOW_AWAIT_EXPIRE_DAYS`` —— 等回答等太久就关成 canceled（关的是状态，不是行）。
- 上传件 ``FLOW_UPLOAD_RETENTION_DAYS`` + ``FLOW_UPLOAD_MAX_MB`` —— 前四样在库里，这一样是
  磁盘上的文件（``app/uploads/``）：时间窗之外还有一道体积封顶，防的是「一批批量测试今天
  就把盘塞满」，那种情形下等下一轮时间窗没有意义。

清理有两个入口：sweeper 每 N 轮自动做一次（``retention.apply``），后台「存储」页可以先
``plan`` 看影响面再手动执行。两者走同一套窗口读取，所以「页面上看到会删多少」和
「自动清理实际删多少」是同一个口径。
"""
from __future__ import annotations

import asyncio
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
        # 上传件是磁盘上的文件，不是库里的行：时间窗之外还有一道体积封顶，
        # 因为一批批量测试在一小时内就能塞满盘，而时间窗最快也要下一轮才动手。
        "uploads_secs": settings.get_int("FLOW_UPLOAD_RETENTION_DAYS") * DAY,
        "uploads_max_bytes": settings.get_int("FLOW_UPLOAD_MAX_MB") * 1024 * 1024,
    }


def _sweep_uploads(*, secs: int, max_bytes: int, dry_run: bool) -> dict[str, int]:
    """按时间窗 + 体积封顶清 ``app/uploads/``，回「删了几张、多少字节」。

    放在这一格而不是 ``api/upload.py`` 里：上传口只管写，删的口径跟其它四类一起走
    （``plan`` 能 dry-run、sweeper 每 N 轮自动做），免得出现「页面上说会删 12 张、
    实际另一套逻辑按别的数删」。封顶是从最旧的往新删到线以下，时间窗先算，
    两者命中的同一个文件只算一次。
    """
    import time
    from pathlib import Path

    from common import uploads

    root = Path(uploads.UPLOAD_DIR)
    if not root.is_dir():
        return {"files": 0, "bytes": 0}
    now = time.time()
    dated: list[tuple[float, int, Path]] = []
    for p in root.iterdir():
        if not p.is_file():
            continue
        try:
            st = p.stat()
        except OSError:
            continue
        dated.append((st.st_mtime, st.st_size, p))
    dated.sort()

    doomed: list[tuple[int, Path]] = []
    seen: set[str] = set()

    def take(size: int, p: Path) -> None:
        if str(p) in seen:
            return
        seen.add(str(p))
        doomed.append((size, p))

    if secs > 0:
        for mtime, size, p in dated:
            if now - mtime > secs:
                take(size, p)
    total = sum(size for _, size, _ in dated)
    if max_bytes > 0:
        for mtime, size, p in dated:      # 已经按 mtime 从旧到新排过
            if total <= max_bytes:
                break
            take(size, p)
            total -= size
    if not dry_run:
        for _, p in doomed:
            try:
                p.unlink()
            except OSError:
                pass    # 别的实例刚删过、或文件正被占用：下一轮再试，不算失败
    return {"files": len(doomed), "bytes": sum(size for size, _ in doomed)}


def _upload_stat() -> dict[str, int]:
    """上传目录现在有多大（几张、多少字节），给后台「存储」页当现状读数。"""
    from pathlib import Path

    from common import uploads

    root = Path(uploads.UPLOAD_DIR)
    if not root.is_dir():
        return {"files": 0, "bytes": 0}
    sizes = []
    for p in root.iterdir():
        try:
            if p.is_file():
                sizes.append(p.stat().st_size)
        except OSError:
            continue
    return {"files": len(sizes), "bytes": sum(sizes)}


async def plan() -> dict[str, Any]:
    """dry-run：各窗口下会被删多少行、释放多少字节。不落任何 DELETE。"""
    from common import task_repo

    w = windows()
    out = {"windows": w, "events_rows": 0, "steps_rows": 0,
           "steps_stored_bytes": 0, "steps_raw_bytes": 0,
           "tasks": 0, "task_steps": 0, "task_events": 0, "task_bytes": 0,
           "awaiting_closed": 0, "uploads_files": 0, "uploads_bytes": 0}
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
    if w["uploads_secs"] > 0 or w["uploads_max_bytes"] > 0:
        # 磁盘那一格不进 freed_bytes_est：那是「库里的字节」，跟盘上的文件不是一回事，
        # 混在一个数里会让人以为清一次盘能腾出数据库那么大空间
        swept = await asyncio.to_thread(
            _sweep_uploads, secs=w["uploads_secs"], max_bytes=w["uploads_max_bytes"],
            dry_run=True)
        out.update({"uploads_files": swept["files"], "uploads_bytes": swept["bytes"]})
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
    if w["uploads_secs"] > 0 or w["uploads_max_bytes"] > 0:
        swept = await asyncio.to_thread(
            _sweep_uploads, secs=w["uploads_secs"], max_bytes=w["uploads_max_bytes"],
            dry_run=False)
        done.update({"uploads_files": swept["files"], "uploads_bytes": swept["bytes"]})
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
    # 盘上的上传件跟库里那三张表不同源，但「清完再看一眼有没有降」要能同一屏对着读
    disk = await asyncio.to_thread(_upload_stat)
    out.update({"uploads_files": disk["files"], "uploads_bytes": disk["bytes"]})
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
