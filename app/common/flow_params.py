# -*- coding: utf-8 -*-
"""流程预设参数：一行 = 一个流程里的一个具名参数。

为什么补这一层：分段覆盖管「这段提示词正文长什么样」，设置中心管「全局打哪个模型、
上限多少」，中间缺一块 —— 业务想让「品牌名 / 门店 / 当前活动口径」这类值在流程级
配一次、被多段提示词共用，既不想为它改一次代码部署，也不想每条任务都重填一遍。

三类参数（``kind``）走同一张表，语义完全不同，别混着看：

``prompt``  提示词变量。正文里写 ``{品牌名}``，渲染时按这里预设的值填进去。成品
            prompt 的指纹（``quality.prompts`` 里那个 sha1）算的是**填完之后**的文
            本，所以改一次变量值，下一批任务的指纹就变了 —— 事后能查清「这条结果
            是用哪个品牌名跑出来的」。
``input``   任务入参的默认值。提交任务时不传这个字段就用预设值，传了以传的为准。
            ctx 没有 schema（引擎把提交时的 dict 原样交给步骤），所以能填哪些字段名
            由 :func:`ctx_keys` 现扫 ``steps.py`` 里的 ``ctx[...]`` 得到，而不是另养
            一张字段表。
``alias``   运行参数的只读别名。``value`` 恒为空，真正的值在 ``binds_to`` 指过去
            的那一层里（设置中心键，或某个节点的档位回落链），读的时候现取。允许
            它出现在参数页上是为了「一屏看全这条流程的可调项」，但绝不允许把值抄
            一份存进 ``value`` —— 抄进来就是第二份事实，两处迟早各说各话。

名字规则：允许中文（``{品牌名}`` 业务才看得懂，``{brand_name}`` 也行），但不许和
程序自己要用占位符撞名 —— ``{dialogue}``、``{ids}`` 这些是代码往里填内容的，被
业务占走那段内容就永远填不进去。撞名在写侧直接拒。

删除规则：还有段正文在引用这个变量时不许删。删掉之后替换就成了空操作，prompt 里会
原样留着 ``{品牌名}`` 这几个字给模型看 —— 结果照样能返回、只是不再带那个值，这种
「静默少了一块」比当场报错难查得多，所以引用反查放在写侧。

读侧同步走进程缓存（TTL 5 秒，和分段覆盖、设置中心一个节奏）：一次任务要拼十几份
prompt，不能每份打一次库。写侧落库后本进程立刻生效。
"""
from __future__ import annotations

import contextvars
import re
import time
from typing import Any

# 缓存：(flow_type, name) -> {kind, value, label, note, binds_to}
_rows: dict[tuple[str, str], dict[str, Any]] = {}
_loaded_at = 0.0
_TTL = 5.0
_version = 0

KINDS = ("prompt", "input", "alias")
#: 一个变量值的长度上限。它是要整段塞进 prompt 的，比单段提示词预算小一个量级就够，
#: 写错了拿它贴一篇对话进去应当当场被拒，而不是让每次调用多付几万 token。
MAX_VALUE_CHARS = 2000
MAX_NAME_CHARS = 32

_NAME_RE = re.compile(r"^[^\d_]\w{0,31}$")   # \w 在 str 上含中文，所以 {品牌名} 合法
#: 名字形状、去掉首尾锚点，给「值里不许再套占位符」那类检查拼接用。
NAME_RE = re.compile(r"[^\d_]\w{0,31}")
#: 正文里的一处**变量引用**：带花括号的整形状。不匹配 ``{"id": "x"}``（引号、冒号、
#: 空格都不在这个形状里），所以提示词里当例子写的 JSON 不会被当成引用了个变量。
VAR_REF_RE = re.compile(r"\{(" + NAME_RE.pattern + r")\}")
# 别名指向。节点名可以带点（``extract.*`` / ``summary.*`` 是段级伪节点），所以分隔
# 符不能靠「第一个点」判，只能靠结尾字段名判 —— field 就 model / thinking 两个，
# 贪心吃到倒数第二个点即为节点名。
_BINDS_RE = re.compile(r"^(settings:[A-Z0-9_]+|runtime:.+\.(?:model|thinking))$")


class ParamConfigError(ValueError):
    """参数不合法（名字非法、类别未知、别名指向不认识、值超长等）。"""


def bump_version() -> int:
    return _version


def _bump() -> None:
    global _version
    _version += 1


# ---------------------------------------------------------------------------
# 与 DB 的往来
# ---------------------------------------------------------------------------
async def load(force: bool = False) -> dict[tuple[str, str], dict[str, Any]]:
    """把 flow_params 读进进程缓存；TTL 内重复调用直接返回旧值。"""
    global _rows, _loaded_at
    if not force and time.monotonic() - _loaded_at < _TTL:
        return _rows
    from sqlalchemy import text

    from common import task_db

    rows: list[Any] = []
    try:
        async with task_db.session() as s:
            rows = (await s.execute(text(
                "SELECT flow_type, name, kind, value, label, note, binds_to "
                "FROM flow_params"
            ))).all()
    except Exception:
        # 表还没建（老库、单测用的内存库）：一律按「没配过任何参数」处理，
        # 读侧不能因为它挂 —— 这一点和 flow_prompt_overrides 同款。
        _loaded_at = time.monotonic()
        return _rows
    new = {
        (r[0], r[1]): {"kind": r[2] or "prompt", "value": r[3] or "",
                       "label": r[4], "note": r[5], "binds_to": r[6]}
        for r in rows
    }
    _loaded_at = time.monotonic()
    if new != _rows:
        _rows = new
        _bump()
    return _rows


def invalidate() -> None:
    """写完调用：让本进程的下一次 ``load`` 立刻重读。"""
    global _loaded_at
    _loaded_at = 0.0


# ---------------------------------------------------------------------------
# 读侧（同步，只碰缓存）
# ---------------------------------------------------------------------------
def get(flow_type: str, name: str) -> dict[str, Any] | None:
    row = _rows.get((flow_type, name))
    return dict(row) if row else None


def of(flow_type: str) -> list[dict[str, Any]]:
    """这个流程的全部参数，按类别再按名字排（页面分组显示就靠这个顺序）。"""
    out = [
        {"name": n, "flow_type": ft, **row}
        for (ft, n), row in _rows.items() if ft == flow_type
    ]
    return sorted(out, key=lambda r: (KINDS.index(r["kind"]) if r["kind"] in KINDS else 9,
                                      r["name"]))


def prompt_values(flow_type: str) -> dict[str, str]:
    """给渲染用的「变量名 -> 预设值」。alias / input 两类不进 prompt。"""
    return {r["name"]: r["value"] for r in of(flow_type) if r["kind"] == "prompt"}


def input_defaults(flow_type: str) -> dict[str, str]:
    """给组 ctx 用的「入参字段 -> 默认值」。"""
    return {r["name"]: r["value"] for r in of(flow_type) if r["kind"] == "input"}


def names(flow_type: str, kind: str | None = None) -> list[str]:
    return [r["name"] for r in of(flow_type) if kind is None or r["kind"] == kind]


def prompt_names(flow_type: str) -> tuple[str, ...]:
    """这条流程定义过的提示词变量名（校验白名单、删除守卫都吃这个）。"""
    return tuple(names(flow_type, "prompt"))


def ctx_keys(flow_type: str) -> list[str]:
    """这条流程**提交时**能传的字段名 —— 「入参默认值」那栏的候选名单。

    ctx 没有 schema（引擎把提交时的 dict 原样交给步骤），所以能填什么不能靠一张表，
    只能去 ``flows/<type>/steps.py`` 里看步骤实际读了哪几个键，再把「步骤自己算出来的
    中间结果」扣掉 —— 步骤名就是它写回 ctx 的键，那些是流程内部传的，给它们设默认值
    等于让业务去预填一个还没算出来的东西。

    用 AST 现扫而不是维护一份字段清单：加一个入参时名单自动跟上，会过时的只有代码。
    """
    import ast
    import importlib.util

    try:
        spec = importlib.util.find_spec(f"flows.{flow_type}.steps")
    except (ImportError, ValueError, ModuleNotFoundError, AttributeError):
        return []
    origin = getattr(spec, "origin", None) if spec else None
    if not origin or not str(origin).endswith(".py"):
        return []
    try:
        # utf-8-sig：这几个 steps.py 有一份带 BOM，按 utf-8 读会把第一个关键字变成 \ufeffdef
        with open(str(origin), encoding="utf-8-sig") as fh:
            tree = ast.parse(fh.read())
    except (OSError, SyntaxError):
        return []
    got: list[str] = []
    for node in ast.walk(tree):
        key = None
        if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) \
                and node.value.id == "ctx" \
                and isinstance(node.slice, ast.Constant):
            key = node.slice.value
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and node.func.attr in ("get", "pop", "setdefault") \
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "ctx" \
                and node.args and isinstance(node.args[0], ast.Constant):
            key = node.args[0].value
        if isinstance(key, str) and not key.startswith("_"):
            got.append(key)
    return [k for k in dict.fromkeys(got)
            if k not in ("flow_id", "flow_type") and k not in _step_names(flow_type)]


def _step_names(flow_type: str) -> set[str]:
    """步骤名（= 它写回 ctx 的键）。建不出流程就回空集，宁可不减也别把真入参减掉。"""
    try:
        from flows import FLOW_REGISTRY, discover_flows, get_flow

        discover_flows()
        if flow_type not in FLOW_REGISTRY:
            return set()
        return {s["name"] for s in get_flow(flow_type)().steps_info()}
    except Exception:
        return set()


# ---------------------------------------------------------------------------
# 单次请求的变量覆盖：跟着任务走，不落在模块全局上
# ---------------------------------------------------------------------------
# 用 contextvar 而不是「把 params 一层层传进每个取值函数」：一次任务的 prompt 要拼
# 十几份、每份又读十几个维度/标签字段，签名全改一遍不说，校验器读值域、渲染读值域
# 必须是同一份参数 —— 传漏一处就出现「正文写了新品牌名、校验还按旧值域判」，正是
# 这一层要消灭的那类 bug。contextvar 在 worker 里随任务上下文设置，任务之间互不影响
# （每条任务是独立的 asyncio Task，拿到的是上下文的副本），也不会有「上一个请求的值
# 漏给下一个请求」这种全局态泄漏。
_request_override: contextvars.ContextVar[dict[str, str]] = contextvars.ContextVar(
    "flow_params_request_override", default={})


def set_request_params(values: dict[str, Any] | None, flow_type: str = "",
                       *, strict: bool = True) -> contextvars.Token:
    """任务开跑前调用；返回的 token 交回 :func:`reset_request_params`。

    ``strict`` （默认开）只认这台流程已定义的变量名：没定义过的键填进来不会有任何一段
    引用它，留着只会让人以为「传了就生效」，所以在这儿滤掉 —— 接口层按同一个口径报错，
    两处说的话不一样就是第二份事实。

    预览那一路要关：参数页上「先看看这个值填进去正文长什么样、再决定保不保存」是正常
    动作，那时变量还没落库，按严格口径过滤会把要试的值丢掉，预览就成了「填了个和没填
    一样」。
    """
    got = dict(values or {})
    defined = set(prompt_names(flow_type)) if (flow_type and strict) else None
    clean = {str(k): "" if v is None else str(v)
             for k, v in got.items() if defined is None or str(k) in defined}
    return _request_override.set(clean)


def reset_request_params(token: contextvars.Token) -> None:
    try:
        _request_override.reset(token)
    except Exception:
        pass


def request_params() -> dict[str, str]:
    """当前任务上下文里的覆盖值（渲染与接口回显共用这一个来源）。"""
    return dict(_request_override.get())


def params_digest(flow_type: str) -> str:
    """生效变量值的短指纹，给下游按「值」而不是按「版本号」缓存用。

    维度合并视图缓存的是填过变量的值域：同一进程里两条任务可以带不同的覆盖值，只看
    「参数表改过没有」那个版本号的话，后跑的那条会读到前一条的值域 —— 缓存键里放进
    这份指纹，两条任务就各拿各的。
    """
    import hashlib

    items = sorted(effective_prompt_values(flow_type).items())
    return hashlib.sha1(repr(items).encode("utf-8")).hexdigest()[:12]


def effective_prompt_values(flow_type: str) -> dict[str, str]:
    """预设值 + 本次任务的覆盖，覆盖赢。

    覆盖键的取舍在 :func:`set_request_params` 那一步就做完了（严格口径下只留已定义的
    名字），这里只管合并 —— 两处各滤一遍，早晚滤出两种结果。
    """
    preset = prompt_values(flow_type)
    preset.update(_request_override.get())
    return preset


# ---------------------------------------------------------------------------
# 校验（写侧与页面共用同一套说法，避免「接口拒了、页面却写着能存」）
# ---------------------------------------------------------------------------
def name_error(name: str, reserved: tuple[str, ...] = ()) -> str:
    """名字合法就返回空串，否则返回给用户看的那句为什么。"""
    if not name:
        return "参数名不能为空"
    if len(name) > MAX_NAME_CHARS:
        return f"参数名 {len(name)} 字，超过 {MAX_NAME_CHARS} 字"
    if not _NAME_RE.match(name):
        return ("参数名只能是字母、数字、下划线或中文，且不能以数字或下划线开头"
                f"（现在这个不行：{name}）")
    if name.startswith("__"):
        return "以两个下划线开头的名字是引擎内部用的（__decision__ 这类），换一个"
    if name in reserved:
        return (f"「{name}」是程序要往里填内容的占位符，不能被参数占用；"
                "换个名字，例如把程序那个含义留给自己、给业务值起个中文名片段")
    return ""


def value_error(kind: str, value: str, binds_to: str = "",
                reserved: tuple[str, ...] = ()) -> str:
    if kind not in KINDS:
        return f"未知参数类别 {kind}，只能是 {' / '.join(KINDS)} 之一"
    if len(value) > MAX_VALUE_CHARS:
        return (f"预设值 {len(value)} 字，超过上限 {MAX_VALUE_CHARS} 字；"
                "要贴这么长的内容，说明它该是一段提示词而不是一个变量")
    if kind == "alias":
        if not binds_to:
            return "别名类必须指明指向哪里（binds_to）"
        if not _BINDS_RE.match(binds_to):
            return ("别名指向写成 settings:键名 或 runtime:节点名.model / "
                    f".thinking，现在是：{binds_to}")
        return ""
    if binds_to:
        return "只有别名类才有指向，prompt / input 类的值就存在本行里"
    if kind == "prompt" and value:
        # 值是「往里填的内容」，不该再带程序的占位符：替换只走一遍，{对话正文} 这类
        # 名字填进去以后再也轮不到渲染，最后只会留一个花括号给模型看。
        # 只点名「程序会填的那些名字」，不拦所有花括号 —— 门店清单这类值本来就可以
        # 写成 JSON 样子，带花括号是正常内容，不是写错了。
        hit = [n for n in reserved if ("{" + n + "}") in value]
        if hit:
            return (f"预设值里不要再写程序的占位符（看见了 {'、'.join(hit)}）；"
                    "变量的值是最终文本，不参与二次替换")
    return ""


async def resolve_alias(flow_type: str, binds_to: str) -> dict[str, Any]:
    """别名的值现取：只读那一层的真相，不往本表回写。

    ``source`` 给的是回落链的层标签原值（``node`` / ``flow`` / ``settings`` /
    ``global`` / ``env`` / ``default``），翻成中文由前端那套已有的说法去翻 ——
    后端再抄一份对照表，就是第二份事实。
    """
    out: dict[str, Any] = {"value": "", "source": "", "error": ""}
    if not _BINDS_RE.match(binds_to or ""):
        out["error"] = value_error("alias", "", binds_to) or "指向不合法"
        return out
    layer, _, rest = binds_to.partition(":")
    try:
        if layer == "settings":
            from common import settings

            await settings.load()
            kind = str(settings.SPEC.get(rest, {}).get("kind", ""))
            if kind in ("secret", "passcode"):
                # 密钥只写不读：参数页不是设置页，没有理由在这儿回显原文。
                # 给个「有值/没值」就够判断了，长度都不必报。
                raw, src = settings.raw_value(rest)
                out["source"] = src
                out["value"] = "已配置（密钥类，不回显）" if (raw or "") else "未配置"
                return out
            raw, src = settings.raw_value(rest)
            out["source"] = src
            if raw is not None and raw != "":
                out["value"] = raw
            else:
                out["value"] = str(settings.SPEC.get(rest, {}).get("default", ""))
            return out
        # 从右往左分：节点名可以带点（extract.* / summary.*），field 只有两个取值
        node, _, field = rest.rpartition(".")
        got = await _resolved_runtime(flow_type, node)
        if got is None:
            out["error"] = f"流程 {flow_type} 没有可读的运行参数回落链"
            return out
        value = got.get(field)
        if field == "thinking":
            out["value"] = {True: "开", False: "关"}.get(value, "不发这个键")
        else:
            out["value"] = "" if value is None else str(value)
        out["source"] = str(got.get(f"{field}_from", "")) or ""
    except Exception as exc:            # 别名读失败不该拖垮整个参数页
        out["error"] = f"读 {binds_to} 失败：{exc}"
    return out


async def _resolved_runtime(flow_type: str, node: str) -> dict[str, Any] | None:
    """取这个节点的档位解析结果。

    只有运行参数的流程把它挂在 ``prompt_parts`` 上；标签提取挂在 ``rules`` 上
    （它的正文拼装本来就在 rules 里，段落清单模块不反向 import 它）。
    """
    import importlib

    for sub in ("prompt_parts", "rules"):
        try:
            mod = importlib.import_module(f"flows.{flow_type}.{sub}")
        except ModuleNotFoundError:
            continue
        fn = getattr(mod, "resolved_runtime", None)
        if callable(fn):
            return fn(node) or None
    return None


# ---------------------------------------------------------------------------
# 写侧
# ---------------------------------------------------------------------------
async def set_one(flow_type: str, name: str, *, kind: str = "prompt",
                  value: str = "", label: str = "", note: str = "",
                  binds_to: str = "", updated_by: str = "编排台") -> dict[str, Any]:
    """落一个参数。幂等：同值重复写只更新那一行。"""
    from sqlalchemy.dialects import mysql, sqlite

    from common import task_db

    row = {"kind": kind, "value": value, "label": label, "note": note,
           "binds_to": binds_to}
    async with task_db.session() as s:
        dialect = task_db.dialect_name()
        if dialect == "mysql":
            stmt = mysql.insert(task_db.FlowParamRow).values(
                flow_type=flow_type, name=name, **row, updated_by=updated_by)
            stmt = stmt.on_duplicate_key_update(
                kind=stmt.inserted.kind, value=stmt.inserted.value,
                label=stmt.inserted.label, note=stmt.inserted.note,
                binds_to=stmt.inserted.binds_to,
                updated_by=stmt.inserted.updated_by,
                updated_at=task_db.utcnow())
        elif dialect == "sqlite":
            stmt = sqlite.insert(task_db.FlowParamRow).values(
                flow_type=flow_type, name=name, **row, updated_by=updated_by)
            stmt = stmt.on_conflict_do_update(
                index_elements=["flow_type", "name"],
                set_={**{k: stmt.excluded[k] for k in
                         ("kind", "value", "label", "note", "binds_to")},
                      "updated_by": stmt.excluded.updated_by,
                      "updated_at": task_db.utcnow()})
        else:
            raise ParamConfigError(f"不支持的数据库方言: {dialect}")
        await s.execute(stmt)
        await s.commit()
    _rows[(flow_type, name)] = row
    _bump()
    invalidate()
    return {"flow_type": flow_type, "name": name, **row}


async def delete(flow_type: str, name: str) -> bool:
    """删一个参数。有没有提示词段还在用它，由调用方在之前就判掉。"""
    from sqlalchemy import delete as sa_delete

    from common import task_db

    async with task_db.session() as s:
        r = await s.execute(
            sa_delete(task_db.FlowParamRow)
            .where(task_db.FlowParamRow.flow_type == flow_type)
            .where(task_db.FlowParamRow.name == name))
        await s.commit()
    n = bool(r.rowcount)
    if _rows.pop((flow_type, name), None) is not None or n:
        _bump()
    invalidate()
    return n


def snapshot() -> list[dict[str, Any]]:
    """当前缓存里的参数清单（不含值原文，只给长度），排查与探针用。"""
    return [{"flow_type": ft, "name": n, "kind": row["kind"],
             "chars": len(row["value"]), "binds_to": row.get("binds_to") or ""}
            for (ft, n), row in sorted(_rows.items())]
