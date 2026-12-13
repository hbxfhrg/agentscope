"""AI 值守「已保存的规则」这一张账：写一条、按会话查回。

为什么单独一个模块而不是塞进 ``task_repo``：那边管的是「一条流程跑到哪了」，
这张表管的是「客户存下来哪几条规则」。生命周期也不同 —— 任务行会被后台按保留窗口清掉，
客户配的规则不该跟着一起没了（同 :mod:`common.test_corpus` 分出去的那个理由）。

存的形状只有一个出处：先过 :func:`common.alarm_core.merge_draft`（把界面那份洗成规范草稿：
块名对上、时段折叠、生效日展开），再取 :func:`common.alarm_core.outward_config`（对客契约字段，
内部记账那一层剔掉）。所以「库里的一行」和「接口回的 config」是同一份东西，
不出现「页面看得见、库里是另一套」那种漂。
"""
from __future__ import annotations

import json
import secrets
from datetime import datetime
from typing import Any

from sqlalchemy import select

from common import alarm_core as core
from common.task_db import FlowAlarmRuleRow, session, utcnow

#: 读侧一次最多回多少条（页面只要最近那几条，后台要全量自己翻页）。
LIST_MAX = 50

#: ``config_json`` 的字数上限。真数据量出来的余量：一条带 8 块几何区域的规则约 900 字，
#: 上限留到 20,000 是二十多倍，挡的是「把整段报文塞进一格」那种误用，不是正常配置。
CONFIG_MAX_CHARS = 20000


def is_blank(cfg: Any) -> bool:
    """这份配置算不算「一条都不会响的规则」：关注、勿扰、环境类干扰三格全空。

    判据与界面那颗按钮该不该亮着是同一件事，但**必须在服务端再判一遍**：界面那一路只是
    不给点，直接敲接口的人拦不住。存一条永远不响的规则比拒收更难查 —— 客户看到的是
    「存成功了却不提醒」，而库里每一格都合法。
    """
    if not isinstance(cfg, dict):
        return True
    return not (core.rule_labels(cfg.get("focus_events"))
                or core.rule_labels(cfg.get("mute_events"))
                or bool(cfg.get("mute_abstract")))


async def save(raw: Any, *, session_id: str = "", tenant_id: str | None = None,
               task_id: str = "", source: str = "h5", lang: str = "") -> dict:
    """把界面上那份已确认的配置写成一规则行，回读侧要用的那一份。

    不做的事：不替客户补勾（缺事件就是缺，:func:`is_blank` 在接口那一层就拒了）、
    不重新问模型（能走到这一格说明配置已经是客户确认过的那份）。
    """
    draft = core.merge_draft(core.draft_default(), dict(raw or {}))
    config = core.outward_config(draft)
    rule_id = secrets.token_hex(16)
    now = utcnow().replace(microsecond=0)
    text = json.dumps(config, ensure_ascii=False, default=str)[:CONFIG_MAX_CHARS]
    async with session() as s:
        s.add(FlowAlarmRuleRow(
            rule_id=rule_id,
            created_at=now,
            tenant_id=(tenant_id or "")[:32] or None,
            session_id=(session_id or "")[:32] or None,
            task_id=(task_id or "")[:32] or None,
            source=(source or "h5")[:16],
            scene=(str(draft.get("scene") or ""))[:16] or None,
            lang=(lang or "")[:8] or None,
            config_json=text,
            # 存的是中文底稿（与 confirm_save 步骤正文同一口径）：外语屏读的那一版由出口现算，
            # 落到库里再翻一次就成了第二份事实
            confirm_text=str(core.confirm_text(draft, "cn") or "")[:4000] or None,
        ))
        await s.commit()
    return as_out({"rule_id": rule_id, "created_at": now,
                   "session_id": session_id or None, "tenant_id": tenant_id or None,
                   "task_id": task_id or None, "source": source,
                   "scene": draft.get("scene"), "lang": lang or None,
                   "config": config, "confirm_text": core.confirm_text(draft, "cn")})


async def by_session(session_id: str, tenant_id: str | None = None,
                     limit: int = 10) -> list[dict]:
    """这个会话存过哪几条（时间倒序，第一条就是现在生效的那份）。

    ``tenant_id`` 由调用方从**鉴权结果**传进来，不看请求体 —— 否则带着别人的会话号就能读出
    别人配的规则。没归属（开发模式没有密钥）时这一格不加条件，与任务列表同一口径。
    """
    return await _query(session_id=session_id, tenant_id=tenant_id, limit=limit)


async def by_rule(rule_id: str, tenant_id: str | None = None) -> dict | None:
    got = await _query(rule_id=rule_id, tenant_id=tenant_id, limit=1)
    return got[0] if got else None


async def count_of_tenant(tenant_id: str | None = None) -> int:
    """这一家存了多少条（后台/门户那一屏的数，不参与任何判定）。"""
    stmt = select(FlowAlarmRuleRow.rule_id)
    if tenant_id:
        stmt = stmt.where(FlowAlarmRuleRow.tenant_id == tenant_id)
    async with session() as s:
        return len(list((await s.execute(stmt)).scalars()))


async def _query(session_id: str = "", tenant_id: str | None = None,
                 rule_id: str = "", limit: int = 10) -> list[dict]:
    stmt = select(FlowAlarmRuleRow)
    if session_id:
        stmt = stmt.where(FlowAlarmRuleRow.session_id == session_id[:32])
    if rule_id:
        stmt = stmt.where(FlowAlarmRuleRow.rule_id == rule_id[:32])
    if tenant_id:
        stmt = stmt.where(FlowAlarmRuleRow.tenant_id == tenant_id[:32])
    stmt = stmt.order_by(FlowAlarmRuleRow.created_at.desc()).limit(max(1, min(limit, LIST_MAX)))
    async with session() as s:
        return [as_out(r) for r in (await s.execute(stmt)).scalars()]


def as_out(row: Any) -> dict:
    """一行规则换成读侧那一份：``config_json`` 还原成对象，时间给带 Z 的 ISO。

    行对象和字典都吃：``save()`` 刚写完时手上只有值，不想再查一遍库。
    """
    get = row.get if isinstance(row, dict) else (lambda k, d=None: getattr(row, k, d))
    cfg = get("config")
    if cfg is None:
        cfg = _loads(get("config_json"))
    when = get("created_at")
    return {
        "rule_id": get("rule_id"),
        "saved_at": when.isoformat(timespec="seconds") + "Z" if isinstance(when, datetime) else None,
        "session_id": get("session_id"),
        "task_id": get("task_id"),
        "tenant_id": get("tenant_id"),
        "source": get("source"),
        "scene": get("scene"),
        "lang": get("lang"),
        "config": cfg if isinstance(cfg, dict) else {},
        "confirm_text": get("confirm_text"),
    }


def _loads(raw: Any) -> Any:
    if isinstance(raw, (dict, list)) or raw is None:
        return raw
    try:
        return json.loads(str(raw))
    except Exception:  # noqa: BLE001  库里躺着一行脏数据不该让整个列表读不出来
        return {}
