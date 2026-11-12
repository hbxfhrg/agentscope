# -*- coding: utf-8 -*-
"""提示词分段覆盖的存储层：一行 = 一个流程、一个节点、一段。

为什么按「段」存而不是整份覆盖：一条 prompt 里真正需要反复调的就那么几块
（角色设定、红线、输出契约、提问模板），大部分内容是所有节点共用的。整份覆盖
有两个后果 —— 改一个标点要重抄 1.7 万字，改错了没人能看出来；而且模型侧的
隐式前缀缓存是按公共前缀算的，六个分组一旦各自抄了一份略有出入的开头，缓存直接
不命中，等于把 125% 的创建费付六遍。按段存之后，没动过的段继续共享同一份文本，
改动只有那一小块，还能反查「这一版是谁把哪段改坏的」。

优先级：**节点段 > 同段落级 > 代码默认值**。段级用 ``extract.*`` / ``summary.*``
这种伪节点名表示「六个分组共用这一段」，所以改一次红线不用点六遍。维度级的段
（值域、条数上限）不参与段级继承 —— 每个维度的值域本来就不一样。

表里只登记被改过的段。**空串是一次真实覆盖**（这段就是要空着，比如把总结 prompt
里的对话段删掉），要回落必须走 DELETE —— 这一点和 ``flow_settings`` 不同，那边
空串等于删除，这里如果也这么定，「清空一段」就永远写不进去了。

读侧同步走进程缓存（TTL 5 秒，和设置中心一个节奏）：prompt 拼装在一次任务里要跑
十几遍，不能每遍打一次库。写侧落库后本进程立刻生效。
"""
from __future__ import annotations

import time
from typing import Any

# 缓存：(flow_type, node, part) -> 覆盖内容（原样字符串，含空串）
_vals: dict[tuple[str, str, str], str] = {}
# 同一批行顺手带出的归因：(flow_type, node, part) -> (修改人, 修改时间 ISO)
# 覆盖表本来就有这两列，以前只 SELECT content 把它们丢了，于是界面上
# 「这一格被改过」说得出口，「谁哪天改的」说不出口。
_stamps: dict[tuple[str, str, str], tuple[str, str]] = {}
_loaded_at = 0.0
_TTL = 5.0
# 每次缓存内容真的变了就 +1。下游（比如维度的合并视图）拿它当版本号做自己的缓存，
# 不必再抄一份 TTL —— 否则两处刷新节奏不同，会出现「prompt 已更新、校验器还在用旧值域」。
_version = 0


class PromptConfigError(ValueError):
    """段落覆盖不合法（未知节点/段落、占位符缺失、内容超预算等）。"""


def _fmt_at(value: Any) -> str:
    """把「改动时间」统一成 ``YYYY-MM-DD HH:MM:SS`` 给界面用。

    为什么两种都要吃：读侧走的是 ``text()`` 原生 SQL，MySQL 驱动回 datetime、SQLite
    回的是建库时那份字符串 —— 单测跑在 SQLite 上，只按一种写就会在测试里报
    ``replace() takes at least 2 positional arguments``，而生产库上好好的。
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return value[:19]
    return value.replace(microsecond=0).isoformat(sep=" ")


def bump_version() -> int:
    return _version


def _bump() -> None:
    global _version
    _version += 1


# ---------------------------------------------------------------------------
# 与 DB 的往来
# ---------------------------------------------------------------------------
async def load(force: bool = False) -> dict[tuple[str, str, str], str]:
    """把 flow_prompt_overrides 读进进程缓存；TTL 内重复调用直接返回旧值。"""
    global _vals, _loaded_at
    if not force and time.monotonic() - _loaded_at < _TTL:
        return _vals
    from sqlalchemy import text

    from common import task_db

    rows: list[Any] = []
    try:
        async with task_db.session() as s:
            rows = (await s.execute(text(
                "SELECT flow_type, node, part, content, updated_by, updated_at"
                " FROM flow_prompt_overrides"
            ))).all()
    except Exception:
        # 表还没建（老库、单测用的内存库）：一律回落代码默认值，读侧不能因为它挂
        _loaded_at = time.monotonic()
        return _vals
    new = {(r[0], r[1], r[2]): r[3] for r in rows}
    new_stamps = {
        (r[0], r[1], r[2]): (str(r[4] or ""), _fmt_at(r[5]))
        for r in rows
    }
    _loaded_at = time.monotonic()
    _stamps.clear()
    _stamps.update(new_stamps)
    if new != _vals:
        _vals = new
        _bump()
    return _vals


def invalidate() -> None:
    """写完调用：让本进程的下一次 ``load`` 立刻重读。"""
    global _loaded_at
    _loaded_at = 0.0


def get(flow_type: str, node: str, part: str) -> str | None:
    """这一段有没有被覆盖过；返回 None 表示「用代码默认值」。"""
    return _vals.get((flow_type, node, part))


def resolve(flow_type: str, node: str, part: str, default: str,
            chain: tuple[str, ...] = ()) -> tuple[str, str]:
    """按「节点 > 段级链 > 默认」取值，返回 ``(文本, 来源)``。

    ``chain`` 由流程侧声明（例如 ``("extract.*",)``），这里只管按顺序找，不认得
    任何具体流程 —— 存储层不该知道标签提取有几个分组。
    """
    got = get(flow_type, node, part)
    if got is not None:
        return got, node
    for up in chain:
        got = get(flow_type, up, part)
        if got is not None:
            return got, up
    return default, "default"


def overrides_of(flow_type: str) -> dict[str, dict[str, str]]:
    """这个流程当前所有覆盖，按节点归堆（给页面列「哪儿被改过」）。"""
    out: dict[str, dict[str, str]] = {}
    for (ft, node, part), content in _vals.items():
        if ft == flow_type:
            out.setdefault(node, {})[part] = content
    return out


def stamp_of(flow_type: str, node: str, part: str) -> dict[str, str]:
    """这一格现在的覆盖是谁、什么时候写的；没被改过回空字典。"""
    got = _stamps.get((flow_type, node, part))
    return {"by": got[0], "at": got[1]} if got else {}


def stamps_of(flow_type: str) -> dict[str, dict[str, dict[str, str]]]:
    """这个流程每一格「谁在什么时候改的」，按节点归堆（给总览挂在「已改过」那枚标上）。

    只认覆盖表里现存的行 —— 一段被删回默认之后这里就没有它了，历史另走 :func:`history`。
    """
    out: dict[str, dict[str, dict[str, str]]] = {}
    for (ft, node, part), (by, at) in _stamps.items():
        if ft == flow_type:
            out.setdefault(node, {})[part] = {"by": by, "at": at}
    return out


def counts_by_flow() -> dict[str, int]:
    return {ft: sum(1 for k in _vals if k[0] == ft) for ft in {k[0] for k in _vals}}


# ---------------------------------------------------------------------------
# 写侧
# ---------------------------------------------------------------------------
def _hist(s, rows: list[tuple[str, str, str, str | None, str | None, str]]) -> None:
    """把一次改动追加进流水表（和改动本身同一个事务，不会出现「改了没记账」）。

    ``rows`` 每项是 ``(flow_type, node, part, old, new, by)``；``old=None`` 表示改之前吃
    代码默认值，``new=None`` 表示这次是删除。
    """
    from common import task_db

    for ft, node, part, old, new, by in rows:
        s.add(task_db.FlowPromptOverrideHistRow(
            flow_type=ft, node=node, part=part,
            action="set" if new is not None else "delete",
            old_content=old, new_content=new, updated_by=by))


async def set_one(flow_type: str, node: str, part: str, content: str,
                  updated_by: str = "admin") -> None:
    """落一段覆盖。幂等：同值重复写也只更新一行（但会留一条流水，改错了能追认）。"""
    from sqlalchemy import select
    from sqlalchemy.dialects import mysql, sqlite

    from common import task_db

    async with task_db.session() as s:
        old = (await s.execute(
            select(task_db.FlowPromptOverrideRow.content)
            .where(task_db.FlowPromptOverrideRow.flow_type == flow_type)
            .where(task_db.FlowPromptOverrideRow.node == node)
            .where(task_db.FlowPromptOverrideRow.part == part)
        )).scalar_one_or_none()
        dialect = task_db.dialect_name()
        if dialect == "mysql":
            stmt = mysql.insert(task_db.FlowPromptOverrideRow).values(
                flow_type=flow_type, node=node, part=part,
                content=content, updated_by=updated_by)
            stmt = stmt.on_duplicate_key_update(
                content=stmt.inserted.content,
                updated_by=stmt.inserted.updated_by,
                updated_at=task_db.utcnow())
        elif dialect == "sqlite":
            stmt = sqlite.insert(task_db.FlowPromptOverrideRow).values(
                flow_type=flow_type, node=node, part=part,
                content=content, updated_by=updated_by)
            stmt = stmt.on_conflict_do_update(
                index_elements=["flow_type", "node", "part"],
                set_={"content": stmt.excluded.content,
                      "updated_by": stmt.excluded.updated_by,
                      "updated_at": task_db.utcnow()})
        else:
            raise PromptConfigError(f"不支持的数据库方言: {dialect}")
        await s.execute(stmt)
        _hist(s, [(flow_type, node, part, old, content, updated_by)])
        await s.commit()
    _vals[(flow_type, node, part)] = content
    _bump()
    invalidate()


async def delete(flow_type: str, node: str, part: str | None = None,
                 updated_by: str = "admin") -> int:
    """删掉覆盖，回落段级或代码默认值。``part=None`` 是删这个节点的全部段。"""
    from sqlalchemy import delete as sa_delete
    from sqlalchemy import select

    from common import task_db

    where = [(task_db.FlowPromptOverrideRow.flow_type == flow_type),
             (task_db.FlowPromptOverrideRow.node == node)]
    if part is not None:
        where.append(task_db.FlowPromptOverrideRow.part == part)
    async with task_db.session() as s:
        gone = (await s.execute(
            select(task_db.FlowPromptOverrideRow.node,
                   task_db.FlowPromptOverrideRow.part,
                   task_db.FlowPromptOverrideRow.content).where(*where)
        )).all()
        r = await s.execute(sa_delete(task_db.FlowPromptOverrideRow).where(*where))
        # 「恢复默认」本身也是一次改动：不记这一笔，删掉的那一版就彻底找不回来了
        _hist(s, [(flow_type, n, p, c, None, updated_by) for n, p, c in gone])
        await s.commit()
    n = r.rowcount or 0
    for key in [k for k in _vals
                if k[0] == flow_type and k[1] == node
                and (part is None or k[2] == part)]:
        _vals.pop(key, None)
    if n or _vals:
        _bump()
    invalidate()
    return n


async def delete_many(items: list[tuple[str, str, str | None]],
                      updated_by: str = "admin") -> int:
    n = 0
    for flow_type, node, part in items:
        n += await delete(flow_type, node, part, updated_by=updated_by)
    return n


async def history(flow_type: str, node: str | None = None,
                  part: str | None = None, limit: int = 30) -> list[dict]:
    """这一格（或这个节点/流程）最近若干次改动，新的在前。

    只读流水表，不碰覆盖表：界面上「上一版长什么样、谁哪天改的、能不能退回去」问的
    都是历史，而「现在生效的是哪版」问的是覆盖表，两件事别混在一个查询里答。
    """
    from sqlalchemy import select

    from common import task_db

    cond = [task_db.FlowPromptOverrideHistRow.flow_type == flow_type]
    if node:
        cond.append(task_db.FlowPromptOverrideHistRow.node == node)
    if part:
        cond.append(task_db.FlowPromptOverrideHistRow.part == part)
    try:
        async with task_db.session() as s:
            rows = (await s.scalars(
                select(task_db.FlowPromptOverrideHistRow).where(*cond)
                .order_by(task_db.FlowPromptOverrideHistRow.id.desc())
                .limit(max(1, min(int(limit), 200)))
            )).all()
    except Exception:
        # 流水表还没建（老库）：历史这一层当没有，不能把整个段清单接口带崩
        return []
    return [{
        "node": r.node, "part": r.part, "action": r.action,
        "old": r.old_content, "new": r.new_content,
        "old_chars": len(r.old_content or ""), "new_chars": len(r.new_content or ""),
        "by": r.updated_by or "",
        "at": _fmt_at(r.created_at),
    } for r in rows]


def snapshot() -> list[dict]:
    """当前缓存里的覆盖清单（不含正文，只给长度与指纹），排查用。"""
    import hashlib

    return [
        {"flow_type": ft, "node": node, "part": part,
         "chars": len(content), "sha1": hashlib.sha1(
             content.encode("utf-8")).hexdigest()[:12]}
        for (ft, node, part), content in sorted(_vals.items())
    ]
