# -*- coding: utf-8 -*-
"""大模型清单：登记有哪些模型可用、每个模型认不认思考开关。

为什么要这一层
--------------
模型名今天散在 28 个自由文本框里（编排台 23 个 + 设置中心 5 个），全仓没有一份清单：
打错一个字符要等跑一次任务才由网关回「模型不存在」，报错点离改动点隔着三四个流程。
更贵的一处是 ``enable_thinking`` —— 它认不认靠 ``name.startswith("qwen3")`` 猜，
登记一个非 qwen 的模型就会出现「页面上开了思考、程序静默不发这个参数」，而账上还写着
「来自 本节点」。清单把这两件事变成登记出来的事实，和 ASR 厂商注册表同一把尺子
（能力由注册表声明，不靠推断）。

三条边界
--------
**清单是候选，不是闸门**：档位里存的仍是名字字符串，删一行不改变已经在跑的行为。
所以 :func:`references_all` 先算出「谁正在用这个名字」，删之前接口把它回给人看。

**可以真删**：这一点和租户表刻意不同。历史任务的 ``quality`` 里记的是模型名字面量
（``llm_client.add_usage`` 取的是服务端回的名字），不靠这张表反查，删行不会让老账单
变成一堆匿名 ID。

**没登记就退回今天的判断**：:func:`thinking_of` 对没登记的名字、以及登记成 ``auto``
的行都回 ``None``，调用方继续用模型族判（``qwen[3-9]``）—— 清单上线这一步不改任何一次调用的行为。

读侧为什么整表进内存
--------------------
清单是「十几个模型」这个量级，而 ``accepts_thinking_switch`` 在每次调用的热路径上。
:func:`load` 整表读进进程缓存（TTL 5 秒，和设置中心、分段覆盖、租户同一节奏），
刷新点也和它们同一处：启动、每个请求的鉴权依赖、每个任务开工前。
"""
from __future__ import annotations

import re
import time
from typing import Any

from sqlalchemy import select

from common import settings, task_db
from common.task_db import FlowModelRow, FlowPromptOverrideRow, utcnow

PURPOSE_TEXT = "text"
PURPOSE_VISION = "vision"
PURPOSES = (PURPOSE_TEXT, PURPOSE_VISION)
PURPOSE_LABEL = {PURPOSE_TEXT: "文本", PURPOSE_VISION: "视觉"}

THINKING_AUTO = "auto"
THINKING_ON = "on"
THINKING_OFF = "off"
THINKING_CHOICES = (THINKING_AUTO, THINKING_ON, THINKING_OFF)
THINKING_LABEL = {
    THINKING_AUTO: "按模型族判（没表态）",
    THINKING_ON: "认这个参数",
    THINKING_OFF: "不认这个参数",
}

STATUS_ENABLED = "enabled"
STATUS_DISABLED = "disabled"
STATUSES = (STATUS_ENABLED, STATUS_DISABLED)

MAX_NAME_CHARS = 64
MAX_LABEL_CHARS = 64
MAX_NOTE_CHARS = 255

#: 模型名的形态规则。设置中心 SPEC 里那条 pattern 是同一规则的字符串写法（所有模型项
#: 共用，个数见 :func:`model_setting_keys`），这里编译它；``node_runtime.check_model_name``
#: 再借这个对象，全仓只有一份。
NAME_RE = re.compile(settings.MODEL_NAME_PATTERN)

_TTL = 5.0
# name -> 公开视图。整表一起换，不做单行淘汰，免得出现「名字是新的、能力还是旧的」。
_cache: dict[str, dict[str, Any]] = {}
_loaded_at = 0.0


class ModelError(ValueError):
    """写侧校验失败；接口层把它换成给后台看的那句话，不往外抛栈。"""


# ---------------------------------------------------------------------------
# 读
# ---------------------------------------------------------------------------

def _public(r: FlowModelRow) -> dict[str, Any]:
    return {
        "name": r.name,
        "label": r.label or "",
        "purpose": r.purpose,
        "thinking": r.thinking,
        "status": r.status,
        "note": r.note or "",
        "created_by": r.created_by or "",
        "created_at": r.created_at,
        "updated_at": r.updated_at,
        "disabled_at": r.disabled_at,
    }


async def load(force: bool = False) -> dict[str, dict[str, Any]]:
    """整表读进缓存，返回 ``name -> 公开视图``；TTL 内不重复查库。

    写侧写完直接 ``await load(force=True)``，不是只把缓存标过期：``thinking_of`` 是
    同步读缓存的，标过期之后它仍回旧值，要等下一次请求或下一个任务开工才跟上 ——
    而「改了能力声明这一次调用就按新的走」正是这一层存在的理由。清单只有十几行，
    多这一次 SELECT 换掉一个说不清的生效时机。
    """
    global _loaded_at
    if not force and (time.monotonic() - _loaded_at) < _TTL:
        return _cache
    async with task_db.session() as s:
        rows = list((await s.scalars(select(FlowModelRow))).all())
    rebuilt = {r.name: _public(r) for r in rows}
    _cache.clear()
    _cache.update(rebuilt)
    _loaded_at = time.monotonic()
    return _cache


def thinking_of(name: str) -> bool | None:
    """这个模型认不认 ``enable_thinking``：``None`` = 清单没表态，退回模型族判断。

    停用的行照样给出能力声明 —— 清单不是闸门，停用只是把它从下拉的推荐位挪走，
    已经指着这个名字的档位仍会照发，能力判错才是真会改结果的那一件事。
    """
    rec = _cache.get((name or "").strip())
    if rec is None:
        return None
    return {THINKING_ON: True, THINKING_OFF: False}.get(rec["thinking"])


def label_of(name: str) -> str:
    """登记过的中文名；没登记回空串（页面直接显示模型名）。"""
    rec = _cache.get((name or "").strip())
    return (rec or {}).get("label", "")


async def list_models() -> list[dict[str, Any]]:
    """直查库（写侧要先读到旧值再改），按用途、名字排。"""
    async with task_db.session() as s:
        rows = list((await s.scalars(
            select(FlowModelRow).order_by(FlowModelRow.purpose, FlowModelRow.name)
        )).all())
    return [_public(r) for r in rows]


def model_setting_keys() -> list[str]:
    """设置中心里「值是模型名」的那些键，按 SPEC 现挑，不写死一份清单。

    判据是 ``kind == "text"`` 且键名以 ``MODEL`` 结尾（默认大模型、视觉钉死档、
    三档对照表那三格、提示词解析、标签提取、ASR 两档、值守备用档），
    以后加一项不用回来改这里。
    """
    return [k for k, spec in settings.SPEC.items()
            if spec.get("kind") == "text" and k.endswith("MODEL")]


async def references_all() -> dict[str, list[dict[str, str]]]:
    """``模型名 -> 谁正在用它``。一次扫完，删之前和清单那一屏都吃这一份。

    四处都算，漏一处就等于让人盲删：编排台的节点/段级覆盖、设置中心的现值、
    ``.env`` 的现值、以及代码兜底那一层（删掉 qwen-max 的登记行，兜底照样发它）。
    """
    from common import llm_client  # 延迟导入：那条链上 accepting_thinking_switch 反过来读本模块

    out: dict[str, list[dict[str, str]]] = {}

    def add(name: str, kind: str, where: str) -> None:
        name = (name or "").strip()
        if name:
            out.setdefault(name, []).append({"kind": kind, "where": where})

    async with task_db.session() as s:
        rows = list((await s.scalars(
            select(FlowPromptOverrideRow).where(FlowPromptOverrideRow.part == "model")
        )).all())
    labels = _flow_labels()
    for r in rows:
        node = "公共段" if r.node.endswith(".*") else r.node
        add(r.content, "node",
            f"编排台 · {labels.get(r.flow_type, r.flow_type)} · {node}")

    for key in model_setting_keys():
        raw, src = settings.raw_value(key)
        label = settings.SPEC[key].get("label", key)
        if src == "db":
            add(raw, "settings", f"设置中心 · {label}")
        elif src == "env":
            add(raw, "env", f".env 的 {key}（{label}）")

    add(llm_client.FALLBACK_MODEL, "code", "代码兜底 · 不带模型名的文本调用")
    add(llm_client.FALLBACK_VL_MODEL, "code", "代码兜底 · 视觉调用")
    return out


def _flow_labels() -> dict[str, str]:
    """流程 key -> 中文名。读不出来就回空字典，引用照样报得出 key。"""
    try:
        from flows import FLOW_REGISTRY

        return {k: v.get("name", k) for k, v in FLOW_REGISTRY.items()}
    except Exception:
        return {}


async def board() -> list[dict[str, Any]]:
    """清单那一屏的行：登记过的 + 现在在用但还没登记的，合成一张表。

    为什么要合：只列登记过的行，新环境第一次打开就是一屏空白，而库里其实已经有一串
    名字在跑（``.env``、设置中心、代码兜底、ASR 各带几个，从 :func:`references_all` 现算）。
    把「在用未登记」也摆出来，登记这件事才有起点；不自动写库，是因为往共享开发库里
    塞种子行属于替人做决定。
    """
    rows = await list_models()
    refs = await references_all()
    known = {r["name"] for r in rows}
    out = [{**r, "registered": True, "refs": refs.get(r["name"], [])} for r in rows]
    for name, where in sorted(refs.items()):
        if name in known:
            continue
        out.append({
            "name": name, "label": "", "purpose": "", "thinking": THINKING_AUTO,
            "status": STATUS_ENABLED, "note": "", "created_by": "",
            "created_at": None, "updated_at": None, "disabled_at": None,
            "registered": False, "refs": where,
        })
    return out


async def choices() -> list[dict[str, Any]]:
    """档位下拉的候选：登记过的全给（停用的标出来），在用未登记的也补进去。

    停用行不剔掉是刻意的：某个档位正指着它时，剔掉会让那个框显示成空 —— 看起来像
    「没配」，实际是「配了一个已停用的名字」。前端按 status 排序并标注，选择权留给人。
    """
    items = []
    for row in await board():
        item = {k: row[k] for k in
                ("name", "label", "purpose", "thinking", "status", "registered")}
        item["purpose_label"] = PURPOSE_LABEL.get(row["purpose"], "待确认")
        item["thinking_label"] = THINKING_LABEL.get(row["thinking"], "")
        items.append(item)
    items.sort(key=lambda r: (r["status"] != STATUS_ENABLED, not r["registered"],
                              r["purpose"], r["name"]))
    return items


# ---------------------------------------------------------------------------
# 写
# ---------------------------------------------------------------------------

def check_name(value: Any, *, max_chars: int = MAX_NAME_CHARS, what: str = "模型名") -> str:
    """模型名形态校验：非空、长度、字符集。真名对不对由网关判，这里只拦写法。"""
    v = str(value or "").strip()
    if not v:
        raise ModelError(f"{what}不能为空")
    if len(v) > max_chars:
        raise ModelError(f"{what}太长了（{len(v)} 字，上限 {max_chars}）")
    if not NAME_RE.match(v):
        raise ModelError(f"{what}看起来不是模型名：{v!r}。只能是字母、数字和 . _ : / - ，"
                         "比如 qwen3.8-flash")
    return v


def _clean(value: Any, limit: int, what: str) -> str:
    text = str(value or "").strip()
    if len(text) > limit:
        raise ModelError(f"{what}太长了（{len(text)} 字，上限 {limit}）")
    return text


def _choice(value: Any, allowed: tuple[str, ...], what: str) -> str:
    v = str(value or "").strip()
    if v not in allowed:
        raise ModelError(f"{what}只能是 {' / '.join(allowed)}，收到 {v!r}")
    return v


async def create(name: str, *, label: str = "", purpose: str = PURPOSE_TEXT,
                 thinking: str = THINKING_AUTO, note: str = "",
                 created_by: str = "") -> dict[str, Any]:
    """登记一个模型名。名字是主键，撞名就拒（要改中文名用 update，别删了重建）。"""
    name = check_name(name)
    label = _clean(label, MAX_LABEL_CHARS, "中文名")
    note = _clean(note, MAX_NOTE_CHARS, "备注")
    purpose = _choice(purpose, PURPOSES, "用途")
    thinking = _choice(thinking, THINKING_CHOICES, "思考开关")
    async with task_db.session() as s:
        if await s.get(FlowModelRow, name) is not None:
            raise ModelError(f"「{name}」已经登记过了；要改它的中文名/用途/能力请用修改")
        now = utcnow()
        row = FlowModelRow(
            name=name, label=label or None, purpose=purpose, thinking=thinking,
            status=STATUS_ENABLED, note=note or None, created_by=created_by or None,
            created_at=now, updated_at=now,
        )
        s.add(row)
        await s.commit()
        await s.refresh(row)
        out = _public(row)
    await load(force=True)
    return out


async def update(name: str, *, label: str | None = None, purpose: str | None = None,
                 thinking: str | None = None, note: str | None = None) -> dict[str, Any]:
    """改中文名 / 用途 / 能力声明 / 备注。不传的字段保持原样，传空串是「清空」。

    名字本身不可改：它就是发给网关的那个字符串，改了等于把指着旧名字的档位全部
    悬空。要换名字是「登记新的 + 把档位指过去 + 删旧的」三步，界面不该把它伪装成改名。
    """
    if label is not None:
        label = _clean(label, MAX_LABEL_CHARS, "中文名")
    if note is not None:
        note = _clean(note, MAX_NOTE_CHARS, "备注")
    if purpose is not None:
        purpose = _choice(purpose, PURPOSES, "用途")
    if thinking is not None:
        thinking = _choice(thinking, THINKING_CHOICES, "思考开关")
    async with task_db.session() as s:
        row = await s.get(FlowModelRow, name)
        if row is None:
            raise ModelError(f"「{name}」还没登记，先登记再改")
        if label is not None:
            row.label = label or None
        if note is not None:
            row.note = note or None
        if purpose is not None:
            row.purpose = purpose
        if thinking is not None:
            row.thinking = thinking
        row.updated_at = utcnow()
        await s.commit()
        await s.refresh(row)
        out = _public(row)
    await load(force=True)
    return out


async def set_status(name: str, status: str) -> dict[str, Any]:
    """启用 / 停用。停用只把它从下拉的推荐位挪走，不改任何已经在跑的档位。"""
    status = _choice(status, STATUSES, "状态")
    async with task_db.session() as s:
        row = await s.get(FlowModelRow, name)
        if row is None:
            raise ModelError(f"「{name}」还没登记")
        now = utcnow()
        row.status = status
        row.disabled_at = now if status == STATUS_DISABLED else None
        row.updated_at = now
        await s.commit()
        await s.refresh(row)
        out = _public(row)
    await load(force=True)
    return out


async def remove(name: str) -> None:
    """真删一行。调用方必须先看过 :func:`references_all`：这里不再替它判一次。"""
    async with task_db.session() as s:
        row = await s.get(FlowModelRow, name)
        if row is None:
            raise ModelError(f"「{name}」还没登记，没什么可删的")
        await s.delete(row)
        await s.commit()
    await load(force=True)