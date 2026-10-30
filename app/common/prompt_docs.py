# -*- coding: utf-8 -*-
"""「贴一份提示词 → 大模型拆解」的草稿存储层：一行 = 一次解析，还没生效。

为什么草稿要落库而不是只回给前端：一次解析要花钱（≈0.02~0.03 元），前端拿着一份
没落库的结果就是拿着一份易失的东西 —— 刷新页面、换个浏览器、网络抖一下都得重解析
一遍、再付一遍钱；更糟的是「页面上勾了哪几条」和「最后生效了哪几条」中间没有凭据，
出了问题回溯不到是谁点的。落一行 pending 之后，生效只是把状态推一格 + 按里面的
edits 写覆盖表，凭据、token 账、旧值（rollback）全在这一行上。

``flow_prompt_overrides`` 仍然是**唯一**的生效真相：拼装路径读不到这一行，也不该读到。这样「人在看的那版」和「模型在吃的那版」即使不一致，
不一致也只可能来自「还没点生效」这一件事，不会有第二种解释。
"""
from __future__ import annotations

import uuid
from typing import Any


class PromptDocError(ValueError):
    """草稿读不到、状态推不动（已经生效过的不允许再点一次生效）。"""


def new_doc_id() -> str:
    return uuid.uuid4().hex[:20]


async def create(flow_type: str, raw: str, *, doc: dict[str, Any],
                 updated_by: str = "编排台") -> str:
    """插一行 pending，返回 doc_id。

    ``doc`` 是解析层的产物（edits / blocked / params / notes / usage / rendered /
    model / error）；这里不解释内容，也不校验 —— 校验在解析层做过、生效前还要再验一次，
    存储层只管把这坨草稿原样存下来。
    """
    from common import task_db

    doc_id = new_doc_id()
    edits = doc.get("edits") or []
    blocked = doc.get("blocked") or []
    row = task_db.FlowPromptDocRow(
        flow_type=flow_type, doc_id=doc_id, state="pending", raw=raw,
        rendered=doc.get("rendered") or "", edits=edits, blocked=blocked,
        params=doc.get("params") or [], notes=doc.get("notes") or [],
        usage=doc.get("usage") or {}, rollback=[],
        model=doc.get("model") or "", error=doc.get("error") or "",
        edit_count=len(edits), blocked_count=len(blocked), updated_by=updated_by,
    )
    async with task_db.session() as s:
        s.add(row)
        await s.commit()
    return doc_id


async def get(flow_type: str, doc_id: str) -> dict[str, Any] | None:
    """整行（含正文与草稿明细）；没有就回 None，不抛。"""
    from sqlalchemy import select

    from common import task_db

    async with task_db.session() as s:
        row = (await s.execute(
            select(task_db.FlowPromptDocRow).where(
                task_db.FlowPromptDocRow.flow_type == flow_type,
                task_db.FlowPromptDocRow.doc_id == doc_id)
        )).scalar_one_or_none()
    if row is None:
        return None
    return {c: getattr(row, c) for c in ("flow_type", "doc_id", "state", "raw",
                                        "rendered", "edits", "blocked", "params",
                                        "notes", "usage", "rollback", "model",
                                        "error", "edit_count", "blocked_count",
                                        "updated_by", "created_at", "applied_at")}


async def list_docs(flow_type: str, limit: int = 12) -> list[dict[str, Any]]:
    """清单页：只回元信息，不回 raw/rendered/edits（一份草稿几万字，列表不该背着它）。"""
    from sqlalchemy import select

    from common import task_db

    cols = [task_db.FlowPromptDocRow.doc_id, task_db.FlowPromptDocRow.state,
            task_db.FlowPromptDocRow.model, task_db.FlowPromptDocRow.edit_count,
            task_db.FlowPromptDocRow.blocked_count, task_db.FlowPromptDocRow.error,
            task_db.FlowPromptDocRow.updated_by, task_db.FlowPromptDocRow.created_at,
            task_db.FlowPromptDocRow.applied_at]
    async with task_db.session() as s:
        rows = (await s.execute(
            select(*cols).where(task_db.FlowPromptDocRow.flow_type == flow_type)
            .order_by(task_db.FlowPromptDocRow.created_at.desc()).limit(limit)
        )).all()
    out = []
    keys = [c.key for c in cols]
    for r in rows:
        out.append(dict(zip(keys, tuple(r))))
    return out


async def latest(flow_type: str, state: str = "applied") -> dict[str, Any] | None:
    """最近一条某状态的草稿 —— 界面上「最后一次输出给你的模板」就是它。"""
    from sqlalchemy import select

    from common import task_db

    async with task_db.session() as s:
        row = (await s.execute(
            select(task_db.FlowPromptDocRow.doc_id).where(
                task_db.FlowPromptDocRow.flow_type == flow_type,
                task_db.FlowPromptDocRow.state == state)
            .order_by(task_db.FlowPromptDocRow.created_at.desc()).limit(1)
        )).scalar_one_or_none()
    return await get(flow_type, row) if row else None


async def promote(flow_type: str, doc_id: str, *, state: str,
                  rendered: str | None = None, rollback: list[Any] | None = None,
                  edits: list[Any] | None = None,
                  blocked: list[Any] | None = None,
                  updated_by: str = "编排台") -> None:
    """推状态：pending → applied / reverted / discarded。

    生效时要把「旧值账」和「这次真正落了哪些行」一起写回去 —— 只写状态不写 rollback，
    「退回这一版」就只能靠猜；把 edits 收窄成真正落的那几条，界面上才能说清「你没勾的
    那 3 条没生效」，而不是留着一条看起来像全生效了的草稿。
    """
    from sqlalchemy import update

    from common import task_db

    values: dict[str, Any] = {"state": state, "updated_by": updated_by}
    if state == "applied":
        values["applied_at"] = task_db.utcnow()
    if rendered is not None:
        values["rendered"] = rendered
    if rollback is not None:
        values["rollback"] = rollback
    if edits is not None:
        values["edits"] = edits
        values["edit_count"] = len(edits)
    if blocked is not None:
        values["blocked"] = blocked
        values["blocked_count"] = len(blocked)
    async with task_db.session() as s:
        await s.execute(
            update(task_db.FlowPromptDocRow).where(
                task_db.FlowPromptDocRow.flow_type == flow_type,
                task_db.FlowPromptDocRow.doc_id == doc_id).values(**values)
        )
        await s.commit()


async def discard(flow_type: str, doc_id: str) -> int:
    """删掉一行草稿（只允许删没生效的；生效过的是账，不能抹）。"""
    from sqlalchemy import delete as sa_delete

    from common import task_db

    row = await get(flow_type, doc_id)
    if row is None:
        raise PromptDocError(f"没有这份草稿：{flow_type} / {doc_id}")
    if row["state"] == "applied":
        raise PromptDocError("这一版已经生效，请用「退回这一版」而不是删掉凭据")
    async with task_db.session() as s:
        r = await s.execute(
            sa_delete(task_db.FlowPromptDocRow).where(
                task_db.FlowPromptDocRow.flow_type == flow_type,
                task_db.FlowPromptDocRow.doc_id == doc_id)
        )
        await s.commit()
    return int(r.rowcount or 0)
