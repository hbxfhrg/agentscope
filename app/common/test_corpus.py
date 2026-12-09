"""宏视测试页的语料账：写一句、按人按钥匙导出一份 CSV。

为什么单独一个模块而不是塞进 ``task_repo``：那边管的是"一条流程跑到哪了"，
这边管的是"这个人这句话得到了什么回复"。两边读写的表不同、留存口径也不同
（任务行会被后台按时间清，语料行要留到验收结束）。

导出走 **UTF-8 BOM**：宏视那边用 Excel/WPS 直接双击打开 CSV，没有 BOM 时
中文列会开成乱码，第一份交付就撞过一次。
"""
from __future__ import annotations

import csv
import io
import secrets
from datetime import datetime
from typing import Any

from sqlalchemy import select

from common import task_db
from common.task_db import FlowTestCorpusRow, session, utcnow

#: 导出列的顺序与表头。加一列就在这里加，别在 SQL 侧各写一套顺序。
COLUMNS: tuple[tuple[str, str], ...] = (
    ("created_at", "提问时间"),
    ("tester", "测试人"),
    ("key_label", "钥匙用途"),
    ("key_hint", "钥匙前缀"),
    ("tenant_id", "归属"),
    ("said", "那句原话"),
    ("status", "屏上状态"),
    ("code", "业务码"),
    ("reply", "屏上那句话"),
    ("config_json", "落成的配置"),
    ("lang", "屏面语言"),
    ("elapsed_ms", "耗时毫秒"),
    ("session_id", "会话ID"),
    ("task_id", "任务ID"),
)


#: 只有这一屏的来源标记会写语料表（接口那边判不判都走这里，两处一把尺子）
SOURCE = "hstest"


def wanted(source: Any) -> bool:
    """这一句该不该记进语料表。大小写与首尾空白不算差别。"""
    return str(source or "").strip().lower() == SOURCE


async def record(**fields: Any) -> str:
    """记一句语料。任何一格缺了就留空，不在这层判"该不该记"（判在接口那一层）。"""
    row_id = secrets.token_hex(16)
    async with session() as s:
        s.add(FlowTestCorpusRow(
            row_id=row_id,
            created_at=fields.get("created_at") or utcnow(),
            tenant_id=(fields.get("tenant_id") or "")[:32] or None,
            key_hint=(fields.get("key_hint") or "")[:16] or None,
            key_label=(fields.get("key_label") or "")[:64] or None,
            tester=(fields.get("tester") or "")[:64] or None,
            session_id=(fields.get("session_id") or "")[:32] or None,
            task_id=(fields.get("task_id") or "")[:32] or None,
            said=str(fields.get("said") or "")[:4000],
            status=(fields.get("status") or "")[:16] or None,
            code=(fields.get("code") or "")[:32] or None,
            reply=str(fields.get("reply") or "")[:4000] or None,
            config_json=(fields.get("config_json") or "")[:8000] or None,
            lang=(fields.get("lang") or "")[:8] or None,
            elapsed_ms=int(fields.get("elapsed_ms") or 0) or None,
        ))
        await s.commit()
    return row_id


async def rows(tenant_id: str | None = None, tester: str | None = None,
               key_hint: str | None = None, since: datetime | None = None,
               until: datetime | None = None, limit: int = 5000) -> list[dict]:
    """按条件取语料行（时间倒序）。``tenant_id`` 由调用方从鉴权结果传进来，不看请求体。"""
    stmt = select(FlowTestCorpusRow)
    if tenant_id:
        stmt = stmt.where(FlowTestCorpusRow.tenant_id == tenant_id)
    if tester:
        stmt = stmt.where(FlowTestCorpusRow.tester == tester)
    if key_hint:
        stmt = stmt.where(FlowTestCorpusRow.key_hint == key_hint)
    if since:
        stmt = stmt.where(FlowTestCorpusRow.created_at >= since)
    if until:
        stmt = stmt.where(FlowTestCorpusRow.created_at <= until)
    stmt = stmt.order_by(FlowTestCorpusRow.created_at.desc()).limit(max(1, min(limit, 20000)))
    async with session() as s:
        return [_as_dict(r) for r in (await s.execute(stmt)).scalars()]


def _as_dict(r: FlowTestCorpusRow) -> dict:
    return {k: getattr(r, k) for k, _ in COLUMNS}


async def stats(tenant_id: str | None = None) -> list[dict]:
    """按测试人汇总（导之前先看一眼谁说了多少句）。"""
    got = await rows(tenant_id=tenant_id, limit=20000)
    out: dict[str, dict] = {}
    for r in got:
        who = r.get("tester") or "（没填姓名）"
        one = out.setdefault(who, {"tester": who, "said": 0, "saved": 0,
                                   "key_label": r.get("key_label") or ""})
        one["said"] += 1
        if r.get("status") == "saved":
            one["saved"] += 1
    return sorted(out.values(), key=lambda x: -x["said"])


def to_csv(items: list[dict]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([title for _, title in COLUMNS])
    for one in items:
        row = []
        for key, _ in COLUMNS:
            value = one.get(key)
            if isinstance(value, datetime):
                value = value.strftime("%Y-%m-%d %H:%M:%S")
            row.append("" if value is None else value)
        writer.writerow(row)
    return buf.getvalue()

