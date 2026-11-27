# -*- coding: utf-8 -*-
"""PIA 知识底座：场景 / 问题项 / 规则 / 案例的一层门面 —— 读写、版本治理、导入。

为什么这一层必须存在
--------------------
方案里的三个能力（审批必要性判断、表单预填写、合规预审核）吃的是同一份业务口径，
而这份口径今天只活在客户的 Word 文件和评审记录里。把它抄进 ``.py`` 的话，11.10
规则冻结会之后每改一条都要改代码 + 重启，并且没人能说出「线上这次跑的是哪一版」
—— 这正好是方案里「全链路留痕：规则版本」要防的那件事。所以口径在表里，代码只认
这张表，改口径 = 改行 + 推生效，一次 ``.py`` 都不用动。

四条边界
--------
**生效只有一档，且一个编号只有一行生效**。``status`` 三态 draft / active / retired，
主键是「编号 + 版本」：改口径写新版本的草稿行，:func:`promote` 把目标行置 active
并把同编号原来的 active 退成 retired，:func:`revert` 就是拿 ``promote`` 选上一行。
「改完悄悄生效」在这套状态里表达不出来，这是刻意设计。

**结构示例不是业务口径**。:mod:`common.pia.seed` 里那份种子的每一行都标 ``demo=1``，
判据、材料映射一律留空，正文写成「这个槽位放什么」而不是「合规要求是什么」。它的
用途只有验证链路通不通；:func:`readiness` 会把「生效的全是示例」单独报成一条问题，
维护屏第一屏就能看到，避免把示例当口径跑出来的结论拿去给客户看。

**比较语法只有一份**。决策树条件（``pia_scenarios.tree``）和确定性规则的比较式
（``pia_rules.check``）都走 :func:`evaluate_tree`。写两份迟早判得不一样，而这两处
必须给出同一个结论：一处说「走 PIA」，另一处说「不适用」。

**空库不许静默跑空**。流程侧读不到生效口径时必须报错停下，而不是拿一份空问题清单
跑完 58 次的钱然后回一个空报告 —— :func:`readiness` 就是给流程在第一个步骤里调的。

读侧为什么整表进内存，案例为什么例外
------------------------------------
场景十几行、问题项几十行、规则几百行，一次任务里分组扇出要反复读它们，TTL 5 秒的
进程缓存（和设置中心、模型清单同一节奏）比每步一次 SELECT 划算。案例表例外：一条
案例正文是几千到几万字节，整表进缓存等于把内存上界交给客户导入的案例数，所以案例
只按需查、按需匹配（结构化精确匹配就是方案里那条「收益不足则退回」的落点）。
"""
from __future__ import annotations

import hashlib
import io
import json
import re
import time
from datetime import date, datetime
from typing import Any

from sqlalchemy import select

from common import task_db
from common.task_db import (
    PiaCaseRow,
    PiaFeedbackRow,
    PiaQuestionRow,
    PiaRuleRow,
    PiaScenarioRow,
    utcnow,
)

STATUS_DRAFT = "draft"
STATUS_ACTIVE = "active"
STATUS_RETIRED = "retired"
STATUSES = (STATUS_DRAFT, STATUS_ACTIVE, STATUS_RETIRED)
STATUS_LABEL = {STATUS_DRAFT: "草稿", STATUS_ACTIVE: "生效", STATUS_RETIRED: "已退回"}

KIND_FIXED = "fixed"
KIND_CHOICE = "choice"
SCENARIO_KINDS = (KIND_FIXED, KIND_CHOICE)
SCENARIO_KIND_LABEL = {KIND_FIXED: "一定适用", KIND_CHOICE: "择一适用"}

RULE_HARD = "hard"
RULE_SOFT = "soft"
RULE_KINDS = (RULE_HARD, RULE_SOFT)
RULE_KIND_LABEL = {RULE_HARD: "规则引擎（确定性检查）", RULE_SOFT: "大模型（语义审查）"}

GRADE_REDLINE = "redline"
GRADE_ADVICE = "advice"
GRADES = (GRADE_REDLINE, GRADE_ADVICE)
GRADE_LABEL = {GRADE_REDLINE: "红线", GRADE_ADVICE: "建议"}

ACTION_ESCALATE = "escalate"
ACTION_CONFLICT = "conflict"
ACTION_WARN = "warn"
ACTION_DOWNGRADE = "downgrade"
ACTIONS = (ACTION_ESCALATE, ACTION_CONFLICT, ACTION_WARN, ACTION_DOWNGRADE)
ACTION_LABEL = {ACTION_ESCALATE: "转人工", ACTION_CONFLICT: "标硬冲突",
                ACTION_WARN: "提示", ACTION_DOWNGRADE: "降级"}

VERDICTS = ("approved", "rejected", "after_fix")
VERDICT_LABEL = {"approved": "通过", "rejected": "驳回", "after_fix": "整改后通过"}

#: 缓存的三张口径表；案例表刻意不在里面（见模块文档）。
KINDS = ("scenario", "question", "rule")

_TTL = 5.0
_cache: dict[str, list[dict[str, Any]]] = {}
_loaded_at = 0.0

FINGERPRINT_HEX = 12


class KnowledgeError(ValueError):
    """口径写不进去：字段缺失、超长、枚举不认识、比较式语法不对。"""


# ---------------------------------------------------------------------------
# 字段声明：一处声明，校验 / 导入 / 导出 / 维护屏四家用同一份
# ---------------------------------------------------------------------------

def _f(key: str, label: str, *, max_chars: int = 0, enum: tuple[str, ...] = (),
       is_json: bool = False, is_int: bool = False, required: bool = False,
       default: Any = "", readonly: bool = False, long_text: bool = False) -> dict[str, Any]:
    return {
        "key": key, "label": label, "max_chars": max_chars, "enum": enum,
        "json": is_json, "int": is_int, "required": required, "default": default,
        "readonly": readonly, "long_text": long_text,
    }


#: 每个 kind 的字段清单。``readonly`` 的键由这一层自己写（状态、版本、修改人），
#: 导入的 Excel 里出现也不采纳 —— 让人在表格里填 status=active 就等于绕过推生效。
_SPECS: dict[str, dict[str, Any]] = {
    "scenario": {
        "row": PiaScenarioRow, "pk": "code", "label": "场景", "versioned": True,
        "order": ("code", "version"),
        "fields": [
            _f("code", "场景编号", max_chars=16, required=True),
            _f("label", "场景名", max_chars=64, required=True),
            _f("kind", "适用方式", enum=SCENARIO_KINDS, default=KIND_CHOICE),
            _f("enabled", "纳入首期", is_int=True, default=0),
            _f("tree", "决策树条件", is_json=True),
            _f("summary", "一句话说明", max_chars=255),
            _f("source_ref", "原文出处", max_chars=255),
            _f("demo", "结构示例", is_int=True, default=0),
            _f("note", "备注", max_chars=255),
            _f("status", "状态", enum=STATUSES, default=STATUS_DRAFT, readonly=True),
            _f("version", "版本号", is_int=True, default=1, readonly=True),
            _f("updated_by", "最近修改人", max_chars=64, readonly=True),
        ],
    },
    "question": {
        "row": PiaQuestionRow, "pk": "qno", "label": "问题项", "versioned": True,
        "order": ("group_key", "seq", "version"),
        "fields": [
            _f("qno", "问题编号", max_chars=16, required=True),
            _f("group_key", "主题组", max_chars=32, required=True),
            _f("group_label", "主题组名", max_chars=64),
            _f("seq", "组内顺序", is_int=True, default=0),
            _f("text", "问题原文", required=True, long_text=True),
            _f("criteria", "判定口径", long_text=True),
            _f("materials", "材料映射", is_json=True),
            _f("position", "表单位置", max_chars=64),
            _f("scenarios", "适用场景", is_json=True),
            _f("required", "必答", is_int=True, default=1),
            _f("source_ref", "原文出处", max_chars=255),
            _f("demo", "结构示例", is_int=True, default=0),
            _f("note", "备注", max_chars=255),
            _f("status", "状态", enum=STATUSES, default=STATUS_DRAFT, readonly=True),
            _f("version", "版本号", is_int=True, default=1, readonly=True),
            _f("updated_by", "最近修改人", max_chars=64, readonly=True),
        ],
    },
    "rule": {
        "row": PiaRuleRow, "pk": "rid", "label": "审查规则", "versioned": True,
        "order": ("kind", "rid", "version"),
        "fields": [
            _f("rid", "规则号", max_chars=32, required=True),
            _f("label", "规则名", max_chars=128, required=True),
            _f("scenarios", "适用场景", is_json=True),
            _f("question_ids", "关联问题项", is_json=True),
            _f("kind", "检查级别", enum=RULE_KINDS, default=RULE_SOFT),
            _f("grade", "分级", enum=GRADES, default=GRADE_ADVICE),
            _f("check", "确定性比较式", is_json=True),
            _f("text", "规则正文", long_text=True),
            _f("action", "命中动作", enum=ACTIONS, default=ACTION_WARN),
            _f("source_ref", "原文出处", max_chars=255),
            _f("demo", "结构示例", is_int=True, default=0),
            _f("note", "备注", max_chars=255),
            _f("status", "状态", enum=STATUSES, default=STATUS_DRAFT, readonly=True),
            _f("version", "版本号", is_int=True, default=1, readonly=True),
            _f("updated_by", "最近修改人", max_chars=64, readonly=True),
        ],
    },
    # 案例不是「口径」，是历史事实：没有草稿/生效之分，写进去就是 active。
    "case": {
        "row": PiaCaseRow, "pk": "case_id", "label": "历史案例", "versioned": False,
        "order": ("scenario", "case_id"),
        "fields": [
            _f("case_id", "案例号", max_chars=32, required=True),
            _f("scenario", "场景编号", max_chars=16),
            _f("activity_type", "活动类型", max_chars=64),
            _f("title", "标题", max_chars=128),
            _f("facts", "关键要素", is_json=True),
            _f("text", "案例文本", long_text=True),
            _f("verdict", "历史结论", enum=VERDICTS),
            _f("reason", "结论理由", long_text=True),
            _f("gold", "金标准", is_int=True, default=0),
            _f("indexed", "已向量化", is_int=True, default=0, readonly=True),
            _f("embed_model", "向量化模型", max_chars=64, readonly=True),
            _f("source_ref", "原文出处", max_chars=255),
            _f("demo", "结构示例", is_int=True, default=0),
            _f("note", "备注", max_chars=255),
            _f("status", "状态", enum=STATUSES, default=STATUS_ACTIVE, readonly=True),
            _f("updated_by", "最近修改人", max_chars=64, readonly=True),
        ],
    },
}

MAX_TEXT_CHARS = 200_000   # 问题原文 / 规则正文 / 案例文本：列是 Text 与 LONGTEXT


def spec_of(kind: str) -> dict[str, Any]:
    spec = _SPECS.get(kind)
    if spec is None:
        raise KnowledgeError(f"知识底座没有「{kind}」这一类，只能是 "
                             f"{' / '.join(_SPECS)}")
    return spec


def field_keys(kind: str, *, editable: bool = False) -> list[str]:
    fields = spec_of(kind)["fields"]
    return [f["key"] for f in fields if not (editable and f["readonly"])]


def field_specs(kind: str) -> list[dict[str, Any]]:
    """给维护屏与导入模板用：字段 key、中文标签、上限、可选值、是否只读。"""
    out = []
    for f in spec_of(kind)["fields"]:
        out.append({
            "key": f["key"], "label": f["label"], "max_chars": f["max_chars"],
            "enum": list(f["enum"]), "json": f["json"], "int": f["int"],
            "required": f["required"], "default": f["default"],
            "readonly": f["readonly"], "long_text": f["long_text"],
        })
    return out


def labels(kind: str, field: str, value: str) -> str:
    """枚举值 -> 中文；认不出来就原样回，页面宁可显示英文也不要显示空白。"""
    table = {"kind": RULE_KIND_LABEL, "grade": GRADE_LABEL, "action": ACTION_LABEL,
             "status": STATUS_LABEL, "verdict": VERDICT_LABEL}.get(field)
    if field == "kind" and kind == "scenario":
        table = SCENARIO_KIND_LABEL
    return (table or {}).get(value, value)


# ---------------------------------------------------------------------------
# 读：整表缓存
# ---------------------------------------------------------------------------

def _public(row: Any, kind: str) -> dict[str, Any]:
    """行 -> 对外视图：字段齐全，``None`` 一律抹成空串（前端不用防 None 分支）。"""
    return {f["key"]: ("" if getattr(row, f["key"], None) is None
                       else getattr(row, f["key"])) for f in _SPECS[kind]["fields"]}


async def load(force: bool = False) -> dict[str, list[dict[str, Any]]]:
    """三张口径表整表读进缓存（含草稿与已退回，维护屏要看的正是这三态）。

    写侧写完 :func:`_refresh` 用的是 ``force=True`` 而不是标过期：``cached()`` 是同步
    读缓存的，标过期之后它仍回旧值，要等下一次请求才跟上 —— 而「推完生效这一版，
    马上跑的任务就吃得到」正是这一层要换来的东西。
    """
    global _loaded_at
    if not force and (time.monotonic() - _loaded_at) < _TTL:
        return _cache
    rebuilt: dict[str, list[dict[str, Any]]] = {}
    async with task_db.session() as s:
        for kind in KINDS:
            spec = _SPECS[kind]
            model = spec["row"]
            rows = list((await s.scalars(select(model))).all())
            rows.sort(key=lambda r, _s=spec: tuple(
                ("" if getattr(r, f, None) is None else getattr(r, f))
                for f in _s["order"]))
            rebuilt[kind] = [_public(r, kind) for r in rows]
    _cache.clear()
    _cache.update(rebuilt)
    _loaded_at = time.monotonic()
    return _cache


def cached(kind: str) -> list[dict[str, Any]]:
    """同步读缓存。**调用方必须先 ``await load()``**；没加载过回空表，不抛。

    留这个同步口子是给提示词拼装那一类纯函数用的（它们不在 await 上下文里）。
    异步侧一律用下面几个 ``*_for`` 函数，别在流程步骤里直接调它。
    """
    return _cache.get(kind, [])


async def rows_of(kind: str, *, status: str = "",
                  scenario: str = "") -> list[dict[str, Any]]:
    """按状态 / 场景筛。"""
    await load()
    out = [r for r in _cache.get(kind, []) if not status or r["status"] == status]
    if scenario:
        out = [r for r in out if scenario in _as_list(r.get("scenarios"))]
    return out


async def all_keys(kind: str) -> list[str]:
    """库里出现过的编号（不筛状态、不筛版本）—— 导入前问「这行有了没有」用这个。

    为什么不复用 :func:`rows_of`：案例表不进缓存，走缓存那条路会回空表，于是每次都
    以为「没有」，把已经存在的案例又写一遍。
    """
    spec = spec_of(kind)
    if kind in KINDS:
        await load()
        return [_norm(r[spec["pk"]]) for r in _cache.get(kind, [])]
    async with task_db.session() as s:
        rows = list((await s.scalars(select(spec["row"]))).all())
    return [_norm(getattr(r, spec["pk"])) for r in rows]


async def history(kind: str, key: str) -> list[dict[str, Any]]:
    """一个编号的全部版本，新→旧。推生效之前给人看「这次改的是哪一版之上」。"""
    spec = spec_of(kind)
    await load()
    rows = [r for r in _cache.get(kind, []) if str(r[spec["pk"]]) == str(key)]
    rows.sort(key=lambda r: int(r.get("version") or 0), reverse=True)
    return rows


async def latest(kind: str, key: str) -> dict[str, Any] | None:
    h = await history(kind, key)
    return h[0] if h else None


async def active_of(kind: str, key: str) -> dict[str, Any] | None:
    for r in await history(kind, key):
        if r["status"] == STATUS_ACTIVE:
            return r
    return None


async def questions_for(scenario: str = "") -> list[dict[str, Any]]:
    """生效问题项，按「主题组 + 组内顺序」排好 —— 扇出顺序就是它。

    ``scenario`` 为空 = 全部生效问题项（首期只放开一个场景时两者通常等价，但让
    调用方选，别让这一层猜）。``scenarios`` 留空的问题项算「通用」，任何场景都吃，
    因为冻结会之前没人能断定哪一问绑哪个场景。
    """
    rows = await rows_of("question", status=STATUS_ACTIVE)
    if scenario:
        rows = [r for r in rows if not _as_list(r.get("scenarios"))
                or scenario in _as_list(r.get("scenarios"))]
    return rows


async def rules_for(scenario: str = "", kind: str = "") -> list[dict[str, Any]]:
    """生效规则。``kind=hard`` 是第一级（规则引擎），``soft`` 是第二级（大模型）。"""
    rows = await rows_of("rule", status=STATUS_ACTIVE)
    if kind:
        rows = [r for r in rows if r["kind"] == kind]
    if scenario:
        rows = [r for r in rows if not _as_list(r.get("scenarios"))
                or scenario in _as_list(r.get("scenarios"))]
    return rows


async def groups_for(scenario: str = "") -> list[dict[str, Any]]:
    """把生效问题项按主题组收拢：``[{group_key,label,seq,questions:[…]}]``。

    方案里「每 6–8 问一组、组间并行」的那一组就是这里的每一项。分组是数据不是代码，
    所以问题项增减、重新分组都不动流程实现。
    """
    out: list[dict[str, Any]] = []
    index: dict[str, dict[str, Any]] = {}
    for q in await questions_for(scenario):
        gk = str(q.get("group_key") or "")
        g = index.get(gk)
        if g is None:
            g = {"group_key": gk, "label": str(q.get("group_label") or gk),
                 "questions": []}
            index[gk] = g
            out.append(g)
        g["questions"].append(q)
    for g in out:
        g["count"] = len(g["questions"])
    return out


async def scenario_of(code: str) -> dict[str, Any] | None:
    """生效场景行；没有回 None（调用方决定是报错还是转人工，这一层不替它判）。"""
    rows = await rows_of("scenario", status=STATUS_ACTIVE)
    for r in rows:
        if str(r["code"]) == str(code):
            return r
    return None


async def scenarios_for_first_phase() -> list[dict[str, Any]]:
    """首期纳入的场景：``fixed`` 全进，``choice`` 只进被确认放开（``enabled=1``）的。

    方案里那句「首期不覆盖固定场景之外的活动类型」落到数据上就是这一句筛法。
    """
    out = []
    for r in await rows_of("scenario", status=STATUS_ACTIVE):
        if r["kind"] == KIND_FIXED or int(r.get("enabled") or 0):
            out.append(r)
    return out


async def search_cases(scenario: str = "", activity_type: str = "",
                       limit: int = 3, *, gold_only: bool = True) -> list[dict[str, Any]]:
    """结构化精确匹配取历史案例（不进缓存，见模块文档）。

    先按「场景 + 活动类型」精确筛，筛不到再放宽到只按场景 —— few-shot 少给一组比
    不给好，但硬凑不相关案例会更糟，所以放宽一次就到头。``gold_only`` 默认只给有
    金标的：会议纪要定的口径。
    """
    async with task_db.session() as s:
        stmt = select(PiaCaseRow).where(PiaCaseRow.status == STATUS_ACTIVE)
        if scenario:
            stmt = stmt.where(PiaCaseRow.scenario == str(scenario))
        if activity_type:
            stmt = stmt.where(PiaCaseRow.activity_type == str(activity_type))
        if gold_only:
            stmt = stmt.where(PiaCaseRow.gold == 1)
        rows = list((await s.scalars(
            stmt.order_by(PiaCaseRow.created_at.desc()).limit(max(1, limit))
        )).all())
        if not rows and activity_type:
            # 放宽一次：只按场景查
            stmt2 = select(PiaCaseRow).where(PiaCaseRow.status == STATUS_ACTIVE)
            if scenario:
                stmt2 = stmt2.where(PiaCaseRow.scenario == str(scenario))
            if gold_only:
                stmt2 = stmt2.where(PiaCaseRow.gold == 1)
            rows = list((await s.scalars(
                stmt2.order_by(PiaCaseRow.created_at.desc()).limit(max(1, limit))
            )).all())
    return [_public(r, "case") for r in rows]


# ---------------------------------------------------------------------------
# 比较语法：决策树条件与确定性规则共用一份
# ---------------------------------------------------------------------------
#
# 一个节点要么是组合，要么是叶子：
#
#   {"all": [节点…]} / {"any": [节点…]} / {"not": 节点}
#   {"f": "字段路径", "op": "等于", "v": 值 或 "v_from": "另一个字段路径",
#    "why": "给业务看的一句话依据"}
#
# ``f`` 支持点号路径（``q3.satisfy``、``roster.0.name``），取值来自「事实卡片」：
# 表单已填字段 + 材料抽取出来的结构化要素。
#
# ``op = "llm"`` 是刻意留在语法里的：它表示这一叶子程序判不了，必须交大模型。
# 决策树因此天然写了「规则覆盖到哪、语义兜底从哪接手」的边界，而不是靠代码里
# 一个 if 隐式决定。:func:`evaluate_tree` 对这种叶子回 ``ok=None``。
#
# 三值逻辑（True / False / None=判不了）：
#   all：任一 False 即 False；否则有 None 就 None；否则 True。
#   any：任一 True 即 True；否则有 None 就 None；否则 False。
#   not：True/False 互换，None 保持 None。
# 不短路：「逐条依据」要求每个叶子都报出判定，短路会让依据少几条而结论看不出来自哪。

OPS = ("eq", "ne", "in", "not_in", "contains", "gt", "gte", "lt", "lte",
       "empty", "nonempty", "llm")
OP_LABEL = {
    "eq": "等于", "ne": "不等于", "in": "属于", "not_in": "不属于",
    "contains": "包含", "gt": "大于", "gte": "大于等于", "lt": "小于",
    "lte": "小于等于", "empty": "为空", "nonempty": "非空", "llm": "需要语义判断",
}

_NUM_RE = re.compile(r"^-?\d+(\.\d+)?$")

#: 条件里 ``f`` 能引用的字段路径 —— 这是「业务写的条件」和「程序造的事实卡片」之间
#: 唯一的对照表。程序侧的构造者在 :mod:`common.pia.pipeline`，两边对不上会让条件
#: 永远取不到值（判不了 → 转人工），所以 ``tests/pia_pipeline_test.py`` 拿这张表去比
#: 事实卡片的实际形状，而不是让人照着文档猜。
FACT_PATHS: tuple[tuple[str, str], ...] = (
    ("meta.scenario", "本次评估走的场景编号（1 / 6 / 8 / 9 / 15）"),
    ("meta.activity_type", "活动类型（业务叫法，来自表单或材料）"),
    ("meta.form_id", "OA 表单实例 ID"),
    ("q.<问题编号>.satisfy", "这一问已填的结论：是 / 否 / 不适用"),
    ("q.<问题编号>.reason", "这一问已填的理由阐述"),
    ("doc.<要素名>", "从材料里抽出来的一个要素，如 doc.roster_count"),
    ("attachments", "附件文件名列表（op=contains 用来查有没有某类附件）"),
)


def fact_paths() -> list[dict[str, str]]:
    return [{"path": p, "desc": d} for p, d in FACT_PATHS]


class TreeError(KnowledgeError):
    """比较式语法不对 —— 必须在写入时就报错，不能等到跑任务。"""


def validate_tree(node: Any, *, path: str = "条件", _depth: int = 0) -> None:
    """递归检查一棵比较式，不通过就抛 :class:`TreeError`，话里带上出错的位置。"""
    if _depth > 12:
        raise TreeError(f"{path}：条件嵌套超过 12 层，太深了没人读得动")
    if isinstance(node, dict):
        keys = set(node)
        if keys & {"all", "any", "not"}:
            bad = keys - {"all", "any", "not", "why"}
            if bad:
                raise TreeError(f"{path}：组合节点里混进了叶子字段 {sorted(bad)}；"
                                "组合只用 all / any / not")
            for combo in ("all", "any"):
                if combo in node:
                    if not isinstance(node[combo], list) or not node[combo]:
                        raise TreeError(f"{path}.{combo} 必须是非空数组")
                    for i, sub in enumerate(node[combo]):
                        validate_tree(sub, path=f"{path}.{combo}[{i}]",
                                      _depth=_depth + 1)
            if "not" in node:
                validate_tree(node["not"], path=f"{path}.not", _depth=_depth + 1)
            return
        if "f" not in node:
            raise TreeError(f"{path}：叶子条件必须有 f（字段路径），"
                            "组合条件用 all / any / not")
        op = node.get("op")
        if op not in OPS:
            raise TreeError(f"{path}：op 只能是 {' / '.join(OPS)}，收到 {op!r}")
        if op == "llm":
            if not str(node.get("q") or node.get("why") or "").strip():
                raise TreeError(f"{path}：op=llm 的叶子要写 q（交给大模型判的那句话）")
            return
        if op in ("empty", "nonempty"):
            return
        if "v" not in node and "v_from" not in node:
            raise TreeError(f"{path}：op={op} 需要给 v（字面值）或 v_from（另一个字段）")
        if op in ("in", "not_in") and not isinstance(node.get("v"), (list, tuple, str)):
            raise TreeError(f"{path}：op={op} 的 v 必须是数组或逗号分隔的字符串")
        return
    raise TreeError(f"{path}：条件必须是对象，收到 {type(node).__name__}")


def _as_list(value: Any) -> list[Any]:
    """把「可能是 JSON 字符串 / 逗号分隔 / 单个值」压成一个列表。

    需要这一手是因为 Excel 单元格只能放字符串：业务在表格里写 ``方案、名单`` 和
    程序写 ``["方案","名单"]`` 必须是同一个意思。
    """
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return [v for v in value]
    if isinstance(value, dict):
        return [value]
    text = str(value).strip()
    if not text:
        return []
    if text[0] in "[{":
        try:
            parsed = json.loads(text)
        except Exception:
            parsed = None
        if isinstance(parsed, list):
            return parsed
        if parsed is not None:
            return [parsed]
    parts = [p.strip() for p in re.split(r"[,;，、；|]", text)]
    return [p for p in parts if p]


def _norm(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _num(value: Any) -> float | None:
    text = _norm(value)
    if text in ("是", "有"):
        return 1.0
    if text in ("否", "无", "没有"):
        return 0.0
    return float(text) if _NUM_RE.match(text) else None


def _get(facts: dict[str, Any], path: str) -> tuple[bool, Any]:
    """按点号路径取值；取不到回 ``(False, None)``，与「取到了但是空」严格区分。"""
    cur: Any = facts
    for part in str(path or "").split("."):
        if isinstance(cur, dict):
            if part not in cur:
                return False, None
            cur = cur[part]
        elif isinstance(cur, list):
            try:
                cur = cur[int(part)]
            except (ValueError, IndexError):
                return False, None
        else:
            return False, None
    return True, cur


def _show(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        return "、".join(_norm(v) for v in value) or "（空）"
    text = _norm(value)
    return text if text else "（空）"


def _compare(leaf: dict[str, Any], facts: dict[str, Any], *, key: str = "",
             answers: dict[str, Any] | None = None) -> dict[str, Any]:
    path = str(leaf.get("f") or "")
    op = leaf["op"]
    found, got = _get(facts, path)

    if op == "llm":
        item = {"f": path, "op": op, "mode": "llm", "key": key, "ok": None,
                "q": str(leaf.get("q") or leaf.get("why") or ""),
                "got": _show(got) if found else "（字段缺失）",
                "why": str(leaf.get("why") or "")}
        back = (answers or {}).get(key)
        if isinstance(back, dict):
            # 大模型的答案回填在这一刻发生：结构（all/any/not）还是树说了算，模型只
            # 交出叶子的是非。让它去合结论就会出现「三条都不成立但整体命中」。
            # 业务写的那句 why 留着不动，模型的话记进 note —— 依据清单上两条都要看得见：
            # 前者说明「为什么要问这一句」，后者说明「模型凭什么这么答」。
            if back.get("why"):
                item["note"] = str(back["why"])
            if back.get("hit") is not None:
                item["ok"] = bool(back["hit"])
                item["judged_by"] = "大模型"
        return item
    if not found:
        return {"f": path, "op": op, "mode": "rule", "ok": None, "missing": True,
                "want": "", "got": "",
                "why": str(leaf.get("why") or "") or f"材料里没有「{path}」这个字段"}

    if op in ("empty", "nonempty"):
        want_val = "空" if op == "empty" else "非空"
        values = got if isinstance(got, (list, tuple, dict)) else [got]
        blank = all(_norm(v) == "" for v in values)
        ok = blank if op == "empty" else not blank
    elif op in ("gt", "gte", "lt", "lte"):
        want_val = (_get(facts, leaf["v_from"])[1] if "v_from" in leaf
                    else leaf.get("v"))
        a, b = _num(got), _num(want_val)
        if a is None or b is None:
            return {"f": path, "op": op, "mode": "rule", "ok": None,
                    "want": _show(want_val), "got": _show(got),
                    "why": str(leaf.get("why") or "")
                    or f"「{path}」的值 {got!r} 不是能比的数"}
        ok = {"gt": a > b, "gte": a >= b, "lt": a < b, "lte": a <= b}[op]
    else:
        if "v_from" in leaf:
            hit, want_val = _get(facts, leaf["v_from"])
            if not hit:
                return {"f": path, "op": op, "mode": "rule", "ok": None,
                        "want": "", "got": _show(got),
                        "why": str(leaf.get("why") or "")
                        or f"比较对象「{leaf['v_from']}」也没取到"}
        else:
            want_val = leaf.get("v")
        if op in ("in", "not_in"):
            options = [_norm(v) for v in _as_list(want_val)]
            ok = (_norm(got) in options) == (op == "in")
        elif op == "contains":
            parts = got if isinstance(got, (list, tuple)) else [got]
            target = _norm(want_val)
            ok = any(target in _norm(p) for p in parts) if target else False
        else:
            a, b = _num(got), _num(want_val)
            same = (a == b) if (a is not None and b is not None) \
                else (_norm(got) == _norm(want_val))
            ok = same if op == "eq" else not same

    return {"f": path, "op": op, "mode": "rule", "ok": bool(ok),
            "want": _show(want_val), "got": _show(got),
            "why": str(leaf.get("why") or "")}


def _combine(node: dict[str, Any], facts: dict[str, Any],
             detail: list[dict[str, Any]], state: dict[str, Any]) -> bool | None:
    oks: list[bool | None] = []
    if "all" in node:
        for sub in node["all"]:
            oks.append(_walk(sub, facts, detail, state))
        if False in oks:
            return False
        return None if None in oks else True
    if "any" in node:
        for sub in node["any"]:
            oks.append(_walk(sub, facts, detail, state))
        if True in oks:
            return True
        return None if None in oks else False
    inner = _walk(node["not"], facts, detail, state)
    return None if inner is None else not inner


def _walk(node: Any, facts: dict[str, Any], detail: list[dict[str, Any]],
          state: dict[str, Any]) -> bool | None:
    if "f" in node:
        key = ""
        if node.get("op") == "llm":
            # 待判据的编号：同一棵树的第 N 个 llm 叶子。两次求值（一次纯规则、一次带上
            # 模型的答案）必须给同一条判据编出同一个号，否则回填会张冠李戴 —— 而这里
            # 编号靠的是遍历顺序，非短路遍历（见模块文档）保证了顺序只由树决定。
            state["seq"] += 1
            key = f'{state["prefix"]}#{state["seq"]}'
        leaf = _compare(node, facts, key=key, answers=state["answers"])
        detail.append(leaf)
        return leaf["ok"]
    return _combine(node, facts, detail, state)


def evaluate_tree(node: Any, facts: dict[str, Any] | None, *,
                  answers: dict[str, Any] | None = None,
                  key_prefix: str = "") -> dict[str, Any]:
    """按比较式判一份事实卡片，回 ``{ok, why, pending, judged}``。

    ``ok``：True 命中 / False 不命中 / **None 程序判不了**（字段缺失或叶子是
    ``op=llm``）。``why`` 是逐条依据（每个叶子一条，含结论、取到的值、原文出处列
    里那句业务说明），``pending`` 是需要交大模型的那几条形同一个 ``why`` 项 ——
    调用方据此决定「语义兜底问什么」和「置信度上限」，而不是自己再解析一遍树。

    ``answers`` 是语义兜底那一趟带回来的 ``{编号: {"hit": 真/假/None, "why": 一句话}}``。
    回填只发生在叶子层：**结构（all/any/not）永远由树合**，模型只交每条叶子的是非。
    让模型自己去合结论，就会出「三条判据都不成立但整体命中」这种没人能核对的结果。
    典型用法是先不带 ``answers`` 跑一趟拿 ``pending``，问完模型再带上去跑第二趟拿终值；
    两趟之间 ``key_prefix`` 必须同一个（一般是场景编号或规则号），否则编号对不上。

    ``judged`` 是这趟真被模型判掉的 llm 叶子条数：置信度阶梯要用「问了几条 / 判了几条」
    两个数，光看 ``pending`` 剩下几条分不清「全判完了」和「压根没问」。

    语法错误按「判不了」处理并附一条依据，不抛：跑任务中途因为一条规则写歪而整单
    失败，比退化成转人工糟得多。写入侧的 :func:`validate_tree` 已经把这种形状挡在
    库外，这里只是兜最后一路。
    """
    detail: list[dict[str, Any]] = []
    state = {"answers": answers or {}, "prefix": key_prefix, "seq": 0}
    try:
        ok = _walk(node, facts or {}, detail, state)
    except TreeError as e:
        ok, why = None, f"条件式读不出来：{e}"
    except Exception as e:  # 数据形状完全出人意料时同样降级，别把栈抛给任务
        ok, why = None, f"条件式执行异常：{type(e).__name__}: {e}"
    else:
        why = ""
    if why:
        # 已经判出来的那几条依据留着：整棵树的依据不该因为最后一条式子写歪而全丢
        detail.append({"ok": None, "mode": "error", "why": why})
        ok = None
    pending = [d for d in detail
               if d.get("ok") is None and d.get("mode") in ("llm", "rule")]
    judged = len([d for d in detail if d.get("judged_by")])
    return {"ok": ok, "why": detail, "pending": pending, "judged": judged}


def describe_tree(node: Any) -> list[str]:
    """把一棵比较式摊成人读得懂的几条「字段 关系 值」，给维护屏的条件预览用。

    连接词只在前两个组合上出现（并且 / 或者 / 非），单独一行读起来才是条件本身；
    缩进不保留层级 —— 树再深，页面上也要一眼看完，深了就该改数据而不是改渲染。
    """
    out: list[str] = []

    def rec(n: Any, join: str) -> None:
        if not isinstance(n, dict):
            return
        if "f" in n:
            op = n.get("op", "")
            if op == "llm":
                text = f"语义判断：{n.get('q') or n.get('why') or '（没写问题）'}"
            elif op in ("empty", "nonempty"):
                text = f"{n['f']} {OP_LABEL.get(op, op)}"
            elif "v_from" in n:
                text = (f"{n['f']} {OP_LABEL.get(op, op)}"
                        f"「{n['v_from']}」的值")
            else:
                text = f"{n['f']} {OP_LABEL.get(op, op)} {_show(n.get('v'))}"
            out.append(join + text)
            return
        if "all" in n:
            for sub in n["all"]:
                rec(sub, join)
            return
        if "any" in n:
            for sub in n["any"]:
                rec(sub, join + "或者 ")
            return
        if "not" in n:
            rec(n["not"], join + "非 ")

    rec(node, "")
    return out


# ---------------------------------------------------------------------------
# 写
# ---------------------------------------------------------------------------

def _coerce(f: dict[str, Any], raw: Any) -> Any:
    """把一个外部值（JSON 请求 / Excel 单元格）换成列里能存的东西 + 校验。"""
    key, label = f["key"], f["label"]
    if isinstance(raw, (datetime, date)):
        raw = raw.isoformat()
    if f["json"]:
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            return None
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except Exception:
                # 业务在 Excel 里手打「方案、名单」是常态，退回分隔符解析
                raw = _as_list(raw)
        return raw if isinstance(raw, (list, dict)) else _as_list(raw)
    if f["int"]:
        if raw is None or raw == "":
            return int(f["default"] or 0)
        if isinstance(raw, bool):
            return int(raw)
        try:
            return int(float(str(raw).strip()))
        except Exception:
            raise KnowledgeError(f"「{label}」要填数字，收到 {raw!r}") from None
    text = _norm(raw)
    if f["enum"]:
        if not text:
            return f["default"] if not f["required"] else ""
        if text not in f["enum"]:
            raise KnowledgeError(f"「{label}」只能是 {' / '.join(f['enum'])}，"
                                 f"收到 {text!r}")
        return text
    if f["long_text"]:
        if len(text) > MAX_TEXT_CHARS:
            raise KnowledgeError(f"「{label}」{len(text)} 字，超过上限 {MAX_TEXT_CHARS}")
        return text
    if f["max_chars"]:
        if len(text) > f["max_chars"]:
            raise KnowledgeError(f"「{label}」{len(text)} 字，超过上限 {f['max_chars']}")
        return text
    return text


def check_row(kind: str, payload: dict[str, Any], *, partial: bool = False) -> dict[str, Any]:
    """校验 + 归一一行口径；``readonly`` 的键从外部传入一律丢弃。

    ``partial=True`` 是维护屏「只改一格」用的：缺失的必填项不再报错，交由已存在的
    那一行补上（:func:`put` 里做）。全量校验（导入）必须走 ``partial=False``。
    """
    spec = spec_of(kind)
    out: dict[str, Any] = {}
    for f in spec["fields"]:
        if f["readonly"]:
            continue
        if f["key"] not in payload:
            if partial:
                continue
            if f["required"]:
                raise KnowledgeError(f"少了一列「{f['label']}（{f['key']}）」")
            if f["json"]:
                continue
            out[f["key"]] = f["default"] if (f["enum"] or f["int"]) else ""
            continue
        out[f["key"]] = _coerce(f, payload[f["key"]])
    # 必填列在 Excel 里最常见的形态是「有这一列但格子是空的」：只查键存在不存在
    # 会放着一整片空原文进库，等到跑任务才发现 58 问里有 20 问没题面。
    if not partial:
        for f in spec["fields"]:
            if f["required"] and not f["readonly"] and f["key"] != spec["pk"]:
                if not _norm(out.get(f["key"], "")):
                    raise KnowledgeError(f"「{f['label']}」不能留空")
    pk = spec["pk"]
    if not _norm(out.get(pk, payload.get(pk, ""))):
        raise KnowledgeError(f"「{spec['label']}」少了主键 {pk}")
    if kind == "rule":
        if out.get("kind") == RULE_HARD and not out.get("check"):
            raise KnowledgeError(f"规则「{out.get('rid')}」标了 hard（规则引擎判）"
                                 "却没写 check 比较式：这一条会静默不参与第一级审查")
        if out.get("kind") == RULE_SOFT and not out.get("text"):
            raise KnowledgeError(f"规则「{out.get('rid')}」是 soft（大模型判）"
                                 "却没写 text 规则正文：模型拿不到判据")
    for col in ("check", "tree"):
        if out.get(col):
            try:
                validate_tree(out[col])
            except TreeError as e:
                raise KnowledgeError(f"「{pk}={out.get(pk)}」的{col}不合法：{e}") from None
    return out


async def _refresh() -> None:
    await load(force=True)


async def put(kind: str, payload: dict[str, Any], *, updated_by: str = "",
              partial: bool = False, refresh: bool = True) -> dict[str, Any]:
    """写一行口径 —— 永远落成草稿，生效是 :func:`promote` 的事。

    已在库里的最新版仍是草稿时**原地覆盖**：草稿反复改不该堆出十几个版本号，那样
    「退回上一版」会退到上一次手滑的中间态。已生效过的编号要改，则写新版本行，
    生效那版原封不动躺着 —— 任务留痕里的版本号才对得上当时跑的内容。

    ``refresh=False`` 给批量导入用：导 58 行不该刷 58 次缓存，由调用方刷一次。
    """
    spec = spec_of(kind)
    model = spec["row"]
    pk = spec["pk"]
    clean = check_row(kind, payload, partial=partial)
    key = _norm(clean[pk])
    async with task_db.session() as s:
        if not spec["versioned"]:
            values = dict(clean)
            values["status"] = STATUS_ACTIVE
            values["updated_by"] = updated_by or None
            row = await s.get(model, key)
            if row is None:
                row = model(**values, created_at=utcnow(), updated_at=utcnow())
                s.add(row)
            else:
                for k, v in values.items():
                    setattr(row, k, v)
                row.updated_at = utcnow()
            await s.commit()
            await s.refresh(row)
            out = _public(row, kind)
            if refresh:
                await _refresh()
            return out
        rows = list((await s.scalars(
            select(model).where(getattr(model, pk) == key))).all())
        rows.sort(key=lambda r: int(r.version or 0))
        newest = rows[-1] if rows else None
        if newest is not None and newest.status == STATUS_DRAFT:
            target = newest
            for k, v in clean.items():
                setattr(target, k, v)
            target.updated_at = utcnow()
        else:
            version = int(newest.version) + 1 if newest else 1
            target = model(**{**clean, pk: key}, status=STATUS_DRAFT, version=version)
            target.updated_by = updated_by or None
            s.add(target)
        if updated_by:
            target.updated_by = updated_by
        await s.commit()
        await s.refresh(target)
        out = _public(target, kind)
    if refresh:
        await _refresh()
    return out


async def promote(kind: str, key: str, version: int | None = None,
                  *, updated_by: str = "", refresh: bool = True) -> dict[str, Any]:
    """把某个编号的某一版置为生效，原来的生效行自动退成已退回。

    ``version`` 不给 = 推版本号最大的非生效行（维护屏上那颗「推生效」就是它）。
    「推生效」和「退回」在这里是同一个动作的两个入口，区别只在选哪一行：这样
    退回不会有任何特殊记账，也绝不会写出「只有退回才有的状态」这种东西。
    """
    spec = spec_of(kind)
    if not spec["versioned"]:
        raise KnowledgeError(f"「{spec['label']}」没有版本治理，写进去就是生效")
    model = spec["row"]
    now = utcnow()
    async with task_db.session() as s:
        rows = list((await s.scalars(
            select(model).where(getattr(model, spec["pk"]) == _norm(key))
        )).all())
        if not rows:
            raise KnowledgeError(f"「{key}」在库里一行都没有，没什么可推的")
        by_v = {int(r.version or 0): r for r in rows}
        if version is None:
            cands = [v for v in by_v if by_v[v].status != STATUS_ACTIVE]
            if not cands:
                top = max(by_v)
                raise KnowledgeError(
                    f"「{key}」的 v{top} 已经是生效版，没有待生效的草稿；"
                    "要改请先在维护屏改出新草稿")
            target_v = max(cands)
        else:
            target_v = int(version)
            if target_v not in by_v:
                raise KnowledgeError(f"「{key}」没有 v{target_v}，现有版本 "
                                     f"{sorted(by_v)}")
        target = by_v[target_v]
        retired = []
        for r in rows:
            if r.status == STATUS_ACTIVE and r is not target:
                r.status = STATUS_RETIRED
                r.updated_at = now
                retired.append(int(r.version or 0))
        target.status = STATUS_ACTIVE
        target.updated_at = now
        if updated_by:
            target.updated_by = updated_by
        await s.commit()
        await s.refresh(target)
        out = _public(target, kind)
    if refresh:
        await _refresh()
    out["retired_versions"] = retired
    return out


async def revert(kind: str, key: str, *, updated_by: str = "") -> dict[str, Any]:
    """退回上一版：把当前生效行退掉，生效版本号比它小的那一行。"""
    spec = spec_of(kind)
    model = spec["row"]
    async with task_db.session() as s:
        rows = list((await s.scalars(
            select(model).where(getattr(model, spec["pk"]) == _norm(key))
        )).all())
        cur = [int(r.version or 0) for r in rows if r.status == STATUS_ACTIVE]
        if not cur:
            raise KnowledgeError(f"「{key}」现在没有生效行，退回无从谈起")
        prevs = [int(r.version or 0) for r in rows
                 if int(r.version or 0) < max(cur)]
        if not prevs:
            raise KnowledgeError(f"「{key}」只有 v{max(cur)} 这一版，没有上一版可退")
        target_v = max(prevs)
    out = await promote(kind, key, target_v, updated_by=updated_by)
    out["reverted_from"] = max(cur)
    return out


async def discard(kind: str, key: str, version: int, *, updated_by: str = "") -> None:
    """删掉一个草稿版本。生效中的行删不掉 —— 那是「改口径」不是「丢记录」。"""
    spec = spec_of(kind)
    if not spec["versioned"]:
        raise KnowledgeError(f"「{spec['label']}」没有草稿，请用删除整行")
    model = spec["row"]
    async with task_db.session() as s:
        row = await s.get(model, (_norm(key), int(version)))
        if row is None:
            raise KnowledgeError(f"「{key} v{version}」不存在")
        if row.status == STATUS_ACTIVE:
            raise KnowledgeError(f"「{key} v{version}」正在生效，先推别的版本生效再删它")
        await s.delete(row)
        await s.commit()
    await _refresh()


async def remove(kind: str, key: str) -> None:
    """删掉一个编号的所有版本。知识底座的「这个口径不要了」，不可撤销。"""
    spec = spec_of(kind)
    model = spec["row"]
    async with task_db.session() as s:
        rows = list((await s.scalars(
            select(model).where(getattr(model, spec["pk"]) == _norm(key))
        )).all())
        if not rows:
            raise KnowledgeError(f"「{key}」不在库里")
        for r in rows:
            await s.delete(r)
        await s.commit()
    await _refresh()


# ---------------------------------------------------------------------------
# 导入 / 导出
# ---------------------------------------------------------------------------

def _find_key_row(header_rows: list[list[Any]], pk: str) -> int:
    """在前几行里找「字段 key 行」：第 1 列正好是主键字段名的那一行。

    为什么允许表头之上还有一行中文标签：业务拿到的模板第一行是中文列名，第二行才是
    字段名，中间删掉任一行都得照样导进来。判据用主键而不是「第一行」，是为了让
    「先删掉中文那行」和「加了自己的备注行」两种改法都不报错。
    """
    for i, row in enumerate(header_rows[:6]):
        if row and _norm(row[0]) == pk:
            return i
    raise KnowledgeError(f"表头里找不到主键列「{pk}」：第一行填中文列名、"
                         f"第二行填字段名（{pk} 打头），数据从第三行开始")


async def import_rows(kind: str, payloads: list[dict[str, Any]],
                      *, updated_by: str = "", activate: bool = False,
                      row_lines: list[int] | None = None) -> dict[str, Any]:
    """整批校验 → 整批写入。

    先全部校验再写：导 58 问时第 30 行少一列，必须「一行都没落」并说出第 30 行的问题，
    而不是落 29 行让人以为导完了。``activate`` 默认不开 —— 导进来的东西要人推生效，
    这条规矩对批量导入同样成立。

    ``row_lines`` 是给 Excel 用的行号对照：跳过的空行会让「第几条」和「表格里第几行」
    对不上，报错时报错的位置必须指得下去。
    """
    spec = spec_of(kind)
    if not payloads:
        raise KnowledgeError("导入的内容是空的（一行都没读到）")
    cleaned: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    def where(i: int) -> int:
        return int(row_lines[i]) if row_lines else i + 1

    for i, p in enumerate(payloads):
        try:
            cleaned.append(check_row(kind, p))
        except KnowledgeError as e:
            errors.append({"row": where(i), "key": _norm(p.get(spec["pk"], "")),
                           "error": str(e)})
    if errors:
        return {"kind": kind, "total": len(payloads), "imported": 0,
                "activated": 0, "errors": errors,
                "committed": False,
                "message": f"{len(errors)} 行有问题，整批没写入（共 {len(payloads)} 行）"}
    written = 0
    for p in cleaned:
        row = await put(kind, p, updated_by=updated_by, refresh=False)
        written += 1
        if activate and spec["versioned"]:
            await promote(kind, _norm(row[spec["pk"]]), int(row["version"]),
                          updated_by=updated_by, refresh=False)
    await _refresh()
    return {"kind": kind, "total": len(payloads), "imported": written,
            "activated": written if activate and spec["versioned"] else 0,
            "errors": [], "committed": True,
            "message": (f"导入 {written} 行并推生效" if activate and spec["versioned"]
                        else f"导入 {written} 行（草稿，还没生效）")}


async def import_excel(kind: str, payload: bytes, *, updated_by: str = "",
                       activate: bool = False) -> dict[str, Any]:
    """从 .xlsx 导入。取第一个工作表，按字段 key 行认列，多余列忽略。"""
    try:
        from openpyxl import load_workbook
    except ImportError:  # pragma: no cover - 依赖缺失是部署问题，话要说清装哪个包
        raise KnowledgeError(
            "读 Excel 需要 openpyxl，当前环境没装：pip install openpyxl"
            "（本项目 pyproject 的 rag extra 已声明）") from None

    spec = spec_of(kind)
    try:
        wb = load_workbook(io.BytesIO(payload), data_only=True, read_only=True)
    except Exception as e:
        raise KnowledgeError(f"这个文件打不开（不是 .xlsx 或已损坏）：{e}") from None
    try:
        ws = wb[wb.sheetnames[0]]
        grid = [list(r) for r in ws.iter_rows(values_only=True)]
    finally:
        wb.close()
    if not grid:
        raise KnowledgeError("第一个工作表是空的")
    idx = _find_key_row(grid, spec["pk"])
    keys = [_norm(c) for c in grid[idx]]
    known = {f["key"] for f in spec["fields"]}
    unknown = [k for k in keys if k and k not in known]
    rows: list[dict[str, Any]] = []
    lines: list[int] = []
    for ln, raw in enumerate(grid[idx + 1:], start=idx + 2):
        rec: dict[str, Any] = {}
        for col, key in enumerate(keys):
            if key in known and col < len(raw):
                rec[key] = raw[col]
        if not any(_norm(v) not in ("", "None") for v in rec.values()):
            continue  # 空行：Excel 尾部常见的空白格式行，不算数据也不算错误
        rows.append(rec)
        lines.append(ln)
    out = await import_rows(kind, rows, updated_by=updated_by, activate=activate,
                            row_lines=lines)
    if unknown:
        out["ignored_columns"] = unknown
        out["message"] += f"（忽略了认不出的列：{'、'.join(unknown[:5])}）"
    return out


async def export_excel(kind: str, *, status: str = "") -> bytes:
    """导出 .xlsx：中文标签行 + 字段 key 行 + 数据，导回来即同一份。"""
    try:
        from openpyxl import Workbook
    except ImportError:  # pragma: no cover
        raise KnowledgeError("导出 Excel 需要 openpyxl：pip install openpyxl") from None

    spec = spec_of(kind)
    fields = spec["fields"]
    wb = Workbook()
    ws = wb.active
    ws.title = spec["label"]
    ws.append([f["label"] for f in fields])
    ws.append([f["key"] for f in fields])
    src: list[dict[str, Any]] = []
    if kind in KINDS:
        src = await rows_of(kind, status=status)
    else:
        async with task_db.session() as s:
            stmt = select(PiaCaseRow)
            if status:
                stmt = stmt.where(PiaCaseRow.status == status)
            src = [_public(r, kind) for r in (await s.scalars(stmt)).all()]
    for r in src:
        cells = []
        for f in fields:
            v = r.get(f["key"])
            if f["json"] and v is not None:
                v = json.dumps(v, ensure_ascii=False)
            cells.append("" if v is None else v)
        ws.append(cells)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# 就绪判定 + 留痕指纹
# ---------------------------------------------------------------------------

async def counts(kind: str) -> dict[str, int]:
    await load()
    out = {s: 0 for s in STATUSES}
    for r in _cache.get(kind, []):
        out[str(r.get("status"))] = out.get(str(r.get("status")), 0) + 1
    return out


async def board() -> dict[str, Any]:
    """维护屏一屏的元信息：每类各状态多少行、生效里多少是示例、指纹是什么。"""
    await load()
    per_kind: dict[str, Any] = {}
    for kind in KINDS + ("case",):
        if kind in KINDS:
            rows = _cache.get(kind, [])
        else:
            async with task_db.session() as s:
                rows = [_public(r, "case")
                        for r in (await s.scalars(select(PiaCaseRow))).all()]
        active = [r for r in rows if r.get("status") == STATUS_ACTIVE]
        demo_col = "demo" if any("demo" in r for r in rows) else ""
        per_kind[kind] = {
            "label": spec_of(kind)["label"],
            "total": len(rows),
            "draft": sum(1 for r in rows if r.get("status") == STATUS_DRAFT),
            "active": len(active),
            "retired": sum(1 for r in rows if r.get("status") == STATUS_RETIRED),
            "active_demo": sum(1 for r in active if demo_col and int(r.get(demo_col) or 0)),
            "keys": len({str(r.get(spec_of(kind)["pk"])) for r in rows}),
        }
    return {"kinds": per_kind, "fingerprint": await fingerprint(),
            "readiness": await readiness()}


async def readiness() -> dict[str, Any]:
    """流程开工前问一句「现在这份知识底座能不能跑」。回问题清单，不只回布尔。

    为什么要 blocking / warning 两档：空库和「只有示例口径」都得停下来（前者会拿零问
    跑出一份空报告，后者会让结论看起来像真判过），但「没有硬规则」只是第一级审查
    变薄，流程还能出东西，报成警告更诚实。
    """
    await load()
    problems: list[dict[str, str]] = []
    q_active = _rows_active("question")
    r_active = _rows_active("rule")
    s_active = _rows_active("scenario")

    def add(level: str, msg: str) -> None:
        problems.append({"level": level, "msg": msg})

    if not q_active:
        add("block", "问题项库还没导入：pia_questions 里没有生效的问题项。"
                     "去知识底座那屏导入问题项 Excel 并推生效。")
    if not s_active:
        add("block", "场景表没有生效行：必要性判断没有决策树可走。"
                     "至少要让场景 1 和 9（固定适用）生效。")
    if q_active and all(int(r.get("demo") or 0) for r in q_active):
        add("warn", f"现在生效的 {len(q_active)} 问全是结构示例（demo=1），"
                    "业务口径还没进来：跑出来的结论只能当链路验证看，"
                    "不能拿去给客户。")
    if not r_active:
        add("warn", "一条生效的审查规则都没有：预审核会只剩大模型语义那一半，"
                    "方案里「硬冲突零漏报」那条承诺不成立。")
    elif not [r for r in r_active if r.get("kind") == RULE_HARD]:
        add("warn", "生效规则里没有 hard（规则引擎）那一档：第一级确定性检查等于空跑。")
    for r in r_active:
        if r.get("kind") == RULE_HARD and not r.get("check"):
            add("warn", f"规则「{r.get('rid')}」标了 hard 却没写 check，"
                        "它不会参与第一级审查。")
    return {"ready": not any(p["level"] == "block" for p in problems),
            "problems": problems,
            # demo_only 单独回一个字段而不是只塞进那句 warning：页面上「现在吃的还是
            # 示例」必须是一等显示位，否则跑出来的结论看起来就像真判过。
            "demo_only": bool(q_active) and all(int(r.get("demo") or 0) for r in q_active),
            "questions": len(q_active), "rules": len(r_active),
            "scenarios": len(s_active)}


def _rows_active(kind: str) -> list[dict[str, Any]]:
    """从缓存挑生效行。**同步**函数，调用方要先 ``await load()``。"""
    return [r for r in _cache.get(kind, []) if r.get("status") == STATUS_ACTIVE]


async def fingerprint() -> str:
    """当前生效知识底座的指纹，记进任务行，回溯时能对上「这次吃的是哪一版」。

    只算生效行 + 版本号，不含正文：正文改一个字版本号就变了（:func:`put` 会落新版本
    草稿，:func:`promote` 之后生效行换人），所以版本号是能表达「内容换过」的最小事实，
    而把它摊进指纹比再算一次全文摘要便宜。这里走 SELECT 而不是读缓存，是为了冷启动
    时也能拿到真值 —— 一个来自空缓存的指纹会静默记成「什么都没吃」。
    """
    parts: list[str] = []
    async with task_db.session() as s:
        for kind in KINDS:
            spec = _SPECS[kind]
            model = spec["row"]
            rows = list((await s.scalars(
                select(model).where(model.status == STATUS_ACTIVE)
            )).all())
            for r in sorted(rows, key=lambda x: (str(getattr(x, spec["pk"])),
                                                 int(x.version or 0))):
                parts.append(f"{kind}:{getattr(r, spec['pk'])}:v{r.version or 0}")
        cases = list((await s.execute(
            select(PiaCaseRow.case_id, PiaCaseRow.updated_at, PiaCaseRow.gold)
            .where(PiaCaseRow.status == STATUS_ACTIVE)
        )).all())
        for cid, upd, gold in sorted(cases):
            parts.append(f"case:{cid}:{int(gold or 0)}"
                         f":{(upd.isoformat() if hasattr(upd, 'isoformat') else upd)}")
    blob = "|".join(parts).encode("utf-8")
    return hashlib.sha1(blob).hexdigest()[:FINGERPRINT_HEX]


# ---------------------------------------------------------------------------
# 采纳回流（标注）
# ---------------------------------------------------------------------------

FEEDBACK_ACTIONS = ("accept", "reject", "override")
FEEDBACK_ACTION_LABEL = {"accept": "采纳", "reject": "不采纳", "override": "改判"}
ROOT_CAUSES = ("rule", "prompt", "model")
ROOT_CAUSE_LABEL = {"rule": "改规则", "prompt": "改提示词", "model": "升档位"}


def new_feedback_id() -> str:
    import uuid

    return "fb" + uuid.uuid4().hex[:18]


async def add_feedback(*, item: str, action: str, task_id: str = "",
                       form_id: str = "", ai_answer: str = "",
                       human_answer: str = "", reason: str = "",
                       root_cause: str = "", created_by: str = "") -> dict[str, Any]:
    """记一条「AI 说了什么 × 人最后判了什么」。

    不写这张表，方案里那两个数（准确率 / 误报率）就只能靠回忆，每周归因也没有输入。
    ``item`` 是问题编号或规则号 —— 误报 TOP 项就是按它 group by 出来的。
    """
    if action not in FEEDBACK_ACTIONS:
        raise KnowledgeError(f"表态只能是 {' / '.join(FEEDBACK_ACTIONS)}，收到 {action!r}")
    if root_cause and root_cause not in ROOT_CAUSES:
        raise KnowledgeError(f"归因只能是 {' / '.join(ROOT_CAUSES)}，收到 {root_cause!r}")
    item = _norm(item)
    if not item:
        raise KnowledgeError("反馈少了 item（问题编号或规则号）")
    row = PiaFeedbackRow(
        fb_id=new_feedback_id(), task_id=task_id or None, form_id=form_id or None,
        item=item, action=action, ai_answer=ai_answer or None,
        human_answer=human_answer or None, reason=reason or None,
        root_cause=root_cause or None, created_by=created_by or None,
        created_at=utcnow(),
    )
    async with task_db.session() as s:
        s.add(row)
        await s.commit()
        await s.refresh(row)
    return {k: getattr(row, k) for k in
            ("fb_id", "task_id", "form_id", "item", "action", "ai_answer",
             "human_answer", "reason", "root_cause", "created_by", "created_at")}


async def feedback_stats(limit_days: int = 0) -> dict[str, Any]:
    """双口径评估的分子分母：按 item 汇总采纳/不采纳/改判，外加归因分布。

    误报口径刻意用 ``reject + override``（AI 报了、人没认），漏报口径用「AI 没给结论
    但人补了结论」—— 后者在这张表里表达不出来，因为它没有「AI 没说」这一行。所以
    这里只报能报的，并把「漏报无法统计」明写出来，而不是造一个看着像的数。
    """
    async with task_db.session() as s:
        stmt = select(PiaFeedbackRow)
        if limit_days > 0:
            from datetime import timedelta

            stmt = stmt.where(PiaFeedbackRow.created_at
                              >= utcnow() - timedelta(days=limit_days))
        rows = list((await s.scalars(stmt)).all())
    by_item: dict[str, dict[str, int]] = {}
    causes: dict[str, int] = {}
    for r in rows:
        d = by_item.setdefault(r.item, {"accept": 0, "reject": 0, "override": 0})
        d[r.action] = d.get(r.action, 0) + 1
        if r.root_cause:
            causes[r.root_cause] = causes.get(r.root_cause, 0) + 1
    ranked = sorted(by_item.items(),
                    key=lambda kv: -(kv[1].get("reject", 0) + kv[1].get("override", 0)))
    return {
        "total": len(rows),
        "by_action": {a: sum(1 for r in rows if r.action == a) for a in FEEDBACK_ACTIONS},
        "root_causes": causes,
        "worst_items": [{"item": k, **v, "false_pos": v.get("reject", 0) + v.get("override", 0)}
                        for k, v in ranked[:10]],
        "note": "漏报（AI 没报、人后来认定有问题）在本表里没有对应记录，统计不出来。",
    }
