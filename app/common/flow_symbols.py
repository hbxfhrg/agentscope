# -*- coding: utf-8 -*-
"""节点相关方法枚举：给编排台「点一个节点 → 看到它碰到的全部源码」。

改造前一个 DAG 节点只挂步骤函数自己（``engine.to_dag`` 里的 ``code``），于是改一个
步骤时，它调用的同文件私有 helper、``common/`` 里的业务函数全都看不见，只能把逻辑
整段抄回 steps.py。这里按引用关系把符号铺平：步骤本体 → 同文件 helper/常量 →
跨文件依赖（并继续往下走两层），每个符号带自己的文件、行号范围与源码，前端可以
逐个编辑、逐个保存（接口见 ``api/flow.py`` 的 ``/api/flow/symbols`` 与
``/api/flow/save_code``）。

三条口径，避免清单变成噪声：

1. 只列业务代码。标准库、三方库、以及引擎/统一返回结构这类框架件（``FRAMEWORK_MODULES``）
   不列 —— 否则每个节点都会被 ``StepResult`` 占满。
2. 只列 ``app/flows/`` 与 ``app/common/`` 下的文件。这两个目录是可编辑范围，改坏了
   也只影响业务流程，不会碰到接口层。
3. 递归有界：``MAX_DEPTH`` 层、``MAX_ITEMS`` 条封顶，公共工具函数不至于把页面撑爆。
"""
import ast
import importlib.util
import inspect
import sys
from collections import deque
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
EDITABLE_DIRS = ("common", "flows")
# 「谁在用这个文件」要扫的范围：接口层不可编辑，但改公共函数时得告诉用户它被接口吃了
SCAN_DIRS = ("api", "common", "flows", "tests", "main.py")
FRAMEWORK_MODULES = {
    "flows.engine",
    "common.result",
    "common.flow_store",
    "common.settings",
    "common.task_db",
    "common.task_repo",
    "common.step_view",
    "common.result_refs",
}
MAX_DEPTH = 3
MAX_ITEMS = 60

# 运行时骨架：不是业务符号（清单里不出现），也禁止被 save_code 改写 ——
# 在跑任务时热重载它们会把 worker/队列/回调这条链换成「前半旧、后半新」。
NON_EDITABLE_MODULES = FRAMEWORK_MODULES | {
    "common.runtime",
    "common.worker",
    "common.callback",
    "common.retention",
    "common.flow_runner",
    "common.db_config",
    "flows",
}

_FUNC_KINDS = ("FunctionDef", "AsyncFunctionDef")


def _rel(path: Path) -> str:
    """app 根下的相对路径（给前端显示、也作为保存时的定位键）。"""
    try:
        return path.resolve().relative_to(APP_DIR).as_posix()
    except ValueError:
        return path.resolve().as_posix()


def _module_of_path(path: Path) -> str:
    """文件路径 → 模块名：``app/common/alarm_core.py`` → ``common.alarm_core``。"""
    rel = path.resolve().relative_to(APP_DIR)
    parts = list(rel.parts)
    if parts[-1] == "__init__.py":
        parts.pop()
    elif parts[-1].endswith(".py"):
        parts[-1] = parts[-1][:-3]
    return ".".join(parts)


def _app_path_of(module: str) -> Path | None:
    """模块名 → app 内可编辑文件路径；框架件、标准库、三方库一律返回 None。"""
    if module in NON_EDITABLE_MODULES or module.startswith("agentscope"):
        return None
    try:
        spec = importlib.util.find_spec(module)
    except (ImportError, ValueError, ModuleNotFoundError, AttributeError):
        return None
    origin = getattr(spec, "origin", None) if spec else None
    if not origin or not str(origin).endswith(".py"):
        return None  # built-in / frozen / namespace package
    path = Path(str(origin)).resolve()
    if APP_DIR not in path.parents:
        return None
    if path.relative_to(APP_DIR).parts[0] not in EDITABLE_DIRS:
        return None
    return path


class _FileIndex:
    """一个源文件的符号表：模块级定义 + import 绑定 + 原始行。

    行号口径与 ``api/flow.save_code`` 的行区间替换一致（1 基、两端闭），装饰器行
    算进函数范围内 —— 否则「保存步骤」会把 ``@step(...)`` 一起抹掉。
    """

    def __init__(self, path: Path) -> None:
        self.path = path.resolve()
        self.rel = _rel(self.path)
        self.module = _module_of_path(self.path) if APP_DIR in self.path.parents else ""
        # 相对 import 的锚点：__init__.py 的锚点是它自己的包，普通模块是它的父包
        parts = self.module.split(".") if self.module else []
        self.anchor = tuple(parts if path.name == "__init__.py" else parts[:-1])
        # utf-8-sig：部分 steps.py 带 BOM，用 utf-8 读会把 U+FEFF 留在第一行，
        # ast.parse 直接 SyntaxError（清单就空了）。BOM 不占行，行号口径不受影响。
        self.text = path.read_text(encoding="utf-8-sig")
        self.lines = self.text.split("\n")
        self.mtime = path.stat().st_mtime
        self.defs: dict[str, dict] = {}
        # 工厂闭包里的函数定义：key 用 qualname（``make_extract_step.<locals>.extract_group``），
        # 和运行时函数对象的 ``__qualname__`` 完全一致，所以「点节点 → 找到它的源码」走得通。
        # 只有模块级定义的话，靠 ``fn.__name__`` 在 defs 里找不到闭包步骤，清单会空。
        self.nested: dict[str, dict] = {}
        self.imports: dict[str, tuple] = {}
        try:
            tree = ast.parse(self.text)
        except SyntaxError:
            return
        for node in tree.body:
            self._collect(node)
        for name, d in list(self.defs.items()):
            if d["kind"] in ("func", "async_func"):
                self._collect_nested(d["node"], name)

    def lookup(self, sym: str) -> dict | None:
        """按符号名取定义：模块级优先，再找工厂闭包里的嵌套定义。"""
        return self.defs.get(sym) or self.nested.get(sym)

    def _collect_nested(self, parent: ast.AST, prefix: str) -> None:
        """递归收函数内部的函数定义（深度不设限，但只有被当步骤用时才会进清单）。"""
        for sub in getattr(parent, "body", []):
            if type(sub).__name__ not in _FUNC_KINDS:
                continue
            start = sub.lineno
            if sub.decorator_list:
                start = min(d.lineno for d in sub.decorator_list)
            qual = f"{prefix}.<locals>.{sub.name}"
            self.nested[qual] = {
                "kind": "func" if type(sub).__name__ == "FunctionDef" else "async_func",
                "node": sub,
                "name": sub.name,
                "qualname": qual,
                "lineno": start,
                "end": sub.end_lineno or start,
            }
            self._collect_nested(sub, qual)

    def _collect(self, node: ast.stmt) -> None:
        kind = type(node).__name__
        if kind in _FUNC_KINDS:
            start = node.lineno
            if node.decorator_list:
                start = min(d.lineno for d in node.decorator_list)
            self.defs[node.name] = {
                "kind": "func" if kind == "FunctionDef" else "async_func",
                "node": node,
                "lineno": start,
                "end": node.end_lineno or start,
            }
        elif kind == "ClassDef":
            start = node.lineno
            if node.decorator_list:
                start = min(d.lineno for d in node.decorator_list)
            self.defs[node.name] = {
                "kind": "class",
                "node": node,
                "lineno": start,
                "end": node.end_lineno or start,
            }
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for t in targets:
                if isinstance(t, ast.Name):
                    self.defs[t.id] = {
                        "kind": "const",
                        "node": node,
                        "lineno": node.lineno,
                        "end": node.end_lineno or node.lineno,
                    }
        elif isinstance(node, ast.Import):
            for a in node.names:
                bound = a.asname or a.name.split(".")[0]
                self.imports[bound] = ("module", a.name, None)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:  # from . import x / from ..pkg import y
                keep = max(len(self.anchor) - (node.level - 1), 0)
                base = ".".join(list(self.anchor[:keep]) + ([base] if base else []))
            for a in node.names:
                if a.name == "*":
                    continue
                bound = a.asname or a.name
                self.imports[bound] = ("from", base, a.name)

    def code(self, d: dict) -> str:
        return "\n".join(self.lines[d["lineno"] - 1: d["end"]])


_CACHE: dict[str, "_FileIndex"] = {}
_CONSUMERS: dict[str, set[str]] = {}
_CONSUMERS_MTIME: float = 0.0


def _index(path: Path) -> _FileIndex | None:
    """按 mtime 缓存的文件符号表（改了文件下一次就重解析）。"""
    global _CONSUMERS_MTIME
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    key = str(path.resolve())
    hit = _CACHE.get(key)
    if hit is not None and hit.mtime == mtime:
        return hit
    try:
        idx = _FileIndex(path)
    except OSError:
        return None
    _CACHE[key] = idx
    if mtime > _CONSUMERS_MTIME:
        _CONSUMERS_MTIME = mtime
        _CONSUMERS.clear()
    return idx


def _index_of_module(module: str) -> _FileIndex | None:
    path = _app_path_of(module)
    return _index(path) if path else None


# ---------------------------------------------------------------------------
# 引用解析
# ---------------------------------------------------------------------------

def _locals_of(node: ast.AST) -> set[str]:
    """函数内的局部名：局部变量与参数不算「引用模块级符号」。"""
    out: set[str] = set()
    args = getattr(node, "args", None)
    if args is not None:
        for group in (args.posonlyargs, args.args, args.kwonlyargs):
            out.update(a.arg for a in group)
        for extra in (args.vararg, args.kwarg):
            if extra is not None:
                out.add(extra.arg)
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name) and isinstance(sub.ctx, (ast.Store, ast.Del)):
            out.add(sub.id)
        elif isinstance(sub, (ast.ExceptHandler,)) and sub.name:
            out.add(sub.name)
        elif isinstance(sub, (ast.Global, ast.Nonlocal)):
            out.update(sub.names)
    return out


def _refs_of(node: ast.AST) -> list[tuple[str, tuple[str, ...]]]:
    """(根名, 属性链) 列表：``core.perceive(...)`` → ``("core", ("perceive",))``。"""
    skip = _locals_of(node)
    out: list[tuple[str, tuple[str, ...]]] = []
    seen: set[tuple] = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Attribute):
            chain: list[str] = []
            cur: ast.AST = sub
            while isinstance(cur, ast.Attribute):
                chain.append(cur.attr)
                cur = cur.value
            if isinstance(cur, ast.Name) and cur.id not in skip:
                key = (cur.id, tuple(reversed(chain)))
                if key not in seen:
                    seen.add(key)
                    out.append(key)
        elif isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load):
            if sub.id in skip:
                continue
            key = (sub.id, ())
            if key not in seen:
                seen.add(key)
                out.append(key)
    return out


def _resolve_ref(idx: _FileIndex, root: str, chain: tuple[str, ...]):
    """把一处引用落到 (目标文件索引, 符号名)；落不到业务代码返回 None。"""
    if root in idx.defs:
        return idx, root
    rec = idx.imports.get(root)
    if rec is None:
        return None
    kind, mod, orig = rec
    if not mod:
        return None
    if kind == "from":
        if not orig:
            return None
        sub = _index_of_module(f"{mod}.{orig}")
        if sub is not None:
            # 导进来的是个子模块（from common import alarm_core as core），
            # 那真正被用的符号是 core.perceive 里的 perceive
            return (sub, chain[0]) if chain else None
        if chain:
            return None  # 用的是对象的属性（实例/类属性），不做动态推断
        return _index_of_module(mod), orig
    # import a.b.c [as m]：沿属性链找最深的可导入模块前缀
    cur, i, target = mod, 0, None
    while i < len(chain):
        nxt = _index_of_module(f"{cur}.{chain[i]}")
        if nxt is None:
            break
        cur, i, target = f"{cur}.{chain[i]}", i + 1, nxt
    if i >= len(chain):
        return None  # 只引用了模块本身，没有具体符号
    return (target or _index_of_module(cur)), chain[i]


# ---------------------------------------------------------------------------
# 谁在用这个文件
# ---------------------------------------------------------------------------

def _scan_consumers() -> dict[str, set[str]]:
    """模块名 → 引用它的 app 内模块集合（单层 import，够用于「改了会影响谁」提示）。"""
    global _CONSUMERS_MTIME, _CONSUMERS
    now = max(
        (p.stat().st_mtime for p in APP_DIR.rglob("*.py")
         if "__pycache__" not in p.parts and "static" not in p.parts),
        default=0.0,
    )
    if _CONSUMERS and now <= _CONSUMERS_MTIME:
        return _CONSUMERS
    out: dict[str, set[str]] = {}
    for path in sorted(APP_DIR.rglob("*.py")):
        parts = path.relative_to(APP_DIR).parts
        if "__pycache__" in parts or "static" in parts or "uploads" in parts:
            continue
        top = parts[0]
        if top not in ("api", "common", "flows") and len(parts) > 1:
            continue
        if top == "tests":
            continue
        idx = _index(path)
        if idx is None or not idx.module:
            continue
        for root, rec in idx.imports.items():
            kind, mod, orig = rec
            if not mod:
                continue
            targets = [mod] if kind == "module" else [mod, f"{mod}.{orig}"]
            for t in targets:
                out.setdefault(t, set()).add(idx.module)
    _CONSUMERS = out
    _CONSUMERS_MTIME = now
    return out


def _reloadable(module: str) -> bool:
    """能不能安全热重载：只刷可编辑目录里的普通模块。

    包 ``__init__``（``flows``、``flows.badge_qc``）不刷 —— ``flows/__init__.py``
    一旦重跑就会按缓存的子模块重建 FLOW_REGISTRY，把刚换好的新实现又盖回旧的。
    """
    if module.split(".")[0] not in EDITABLE_DIRS or module in NON_EDITABLE_MODULES:
        return False
    path = _app_path_of(module)
    return path is not None and path.name != "__init__.py"


def consumers_of(module: str) -> dict:
    """``{"reloadable": [...], "packages": [...], "other": [...]}``：改这个文件后谁受影响。

    三个桶按「接口能不能替你处理」分：
      * ``reloadable``：``common/`` ``flows/`` 里的普通模块，接口会按依赖顺序重载；
      * ``packages``：流程包的 ``__init__``（只有 ``from .steps import build_flow``
        和 FLOW_META），保存后接口直接回绑 FLOW_REGISTRY，所以不算遗留问题；
      * ``other``：接口层（``api/*``、``main.py``）这类不可编辑目录 —— 它们用
        ``from x import name`` 绑死了函数对象，只有重启才换得掉，要提醒用户。
    """
    graph = _scan_consumers()
    direct = graph.get(module, set())
    reloadable = sorted(m for m in direct if _reloadable(m))
    packages = sorted(
        m for m in direct
        if m.split(".")[0] in EDITABLE_DIRS and m not in reloadable
    )
    other = sorted(m for m in direct if m.split(".")[0] not in EDITABLE_DIRS)
    return {"reloadable": reloadable, "packages": packages, "other": other}


def reload_order(start_module: str) -> list[str]:
    """被改模块 + 全部（间接）引用方，按 BFS 排序：先刷依赖，再刷用它的人。"""
    graph = _scan_consumers()
    out: list[str] = []
    seen = {start_module}
    queue = deque([start_module])
    while queue:
        cur = queue.popleft()
        if cur != start_module and not _reloadable(cur):
            continue
        out.append(cur)
        for m in graph.get(cur, set()):
            if m not in seen:
                seen.add(m)
                queue.append(m)
    return out


def flow_types_using(module: str) -> list[str]:
    """哪些流程的步骤文件用到这个模块（共用程度：改公共函数前的提醒）。"""
    graph = _scan_consumers()
    users = set(graph.get(module, set()))
    out = []
    for m in sorted(users):
        parts = m.split(".")
        if parts[0] == "flows" and len(parts) >= 3 and parts[-1] == "steps":
            out.append(parts[1])
        elif parts[0] == "flows" and len(parts) == 2:
            out.append(parts[1])
    return out


# ---------------------------------------------------------------------------
# 对外：节点的符号清单
# ---------------------------------------------------------------------------

def _role(idx: _FileIndex, name: str, depth: int, step_module: str) -> str:
    """清单上的分类：步骤本身 / 本文件的辅助件 / 外部文件的依赖 / 流程装配。

    「同文件」和「外部」必须分得开 —— 前端拿这个决定风险提示的写法，用户在
    ``common/`` 里改一个常量，和在 ``steps.py`` 里改私有 helper，影响范围完全不同。
    """
    if depth == 0:
        return "step"
    if name == "build_flow" and idx.module == step_module:
        return "assembly"
    kind = (idx.lookup(name) or {}).get("kind", "")
    if idx.module == step_module:
        return {"const": "const", "class": "class"}.get(kind, "helper")
    if kind == "const":
        return "external_const"
    if kind == "class":
        return "external_class"
    return "dependency"


def _item(idx: _FileIndex, name: str, depth: int, via: list[str], step_module: str) -> dict:
    d = idx.lookup(name)
    if d is None:
        return {}
    return {
        "key": f"{idx.module}::{name}",
        # 嵌套（工厂闭包）步骤：清单和保存都用函数自己的短名，qualname 只用来定位
        "name": d.get("name", name),
        "qualname": d.get("qualname", name),
        "role": _role(idx, name, depth, step_module),
        "kind": d["kind"],
        "module": idx.module,
        "file": idx.rel,
        "external": idx.module != step_module,
        "lineno": d["lineno"],
        "end": d["end"],
        "code": idx.code(d),
        "depth": depth,
        "via": via,
        # 这个文件被哪几个流程用到：改 common/ 里的公共函数前的「会不会牵连别人」提示
        "shared_with": flow_types_using(idx.module),
    }


def node_symbols(step_fn) -> dict:
    """步骤函数 → 它相关的全部可编辑符号（含自身），按「本文件优先、引用层级」排序。

    参数是函数对象而不是名字：调用方（``api/flow.py``）先用 ``Flow.find_step`` 从
    DAG 节点标签找回函数，注册名可以被 ``add(fn, name=...)`` 覆盖，只有函数对象
    能确定它真正的定义位置。
    """
    mod = inspect.getmodule(step_fn)
    if mod is None or not getattr(mod, "__file__", None):
        return {"items": [], "error": "定位不到步骤所在文件"}
    path = Path(mod.__file__).resolve()
    if _app_path_of(mod.__name__) is None:
        return {"items": [], "error": f"{mod.__name__} 不在可编辑目录（flows/ common/）内"}
    start_idx = _index(path)
    if start_idx is None:
        return {"items": [], "error": "源文件读不到"}
    name = getattr(step_fn, "__name__", "")
    qual = getattr(step_fn, "__qualname__", "")
    start_sym = name if name in start_idx.defs else (
        qual if qual in start_idx.nested else None)
    if start_sym is None:
        return {"items": [], "error": f"{start_idx.rel} 里找不到 {name} 的定义"}

    step_module = start_idx.module
    items: list[dict] = []
    seen: set[tuple[str, str]] = set()
    queue: deque[tuple[_FileIndex, str, int, list[str]]] = deque([(start_idx, start_sym, 0, [])])
    while queue and len(items) < MAX_ITEMS:
        idx, sym, depth, via = queue.popleft()
        d = idx.lookup(sym)
        if d is None:
            continue
        key = (idx.rel, sym)
        if key in seen:
            continue
        seen.add(key)
        items.append(_item(idx, sym, depth, via, step_module))
        if depth >= MAX_DEPTH:
            continue
        for root, chain in _refs_of(d["node"]):
            got = _resolve_ref(idx, root, chain)
            if got is None:
                continue
            tidx, tsym = got
            if tidx is None or tidx.lookup(tsym) is None:
                continue
            tkey = (tidx.rel, tsym)
            if tkey in seen:
                continue
            queue.append((tidx, tsym, depth + 1, [sym]))

    # 流程装配函数：节点的串行/并行/重试都写在 build_flow 里，改编排也得能碰到
    if "build_flow" in start_idx.defs and (start_idx.rel, "build_flow") not in seen:
        items.append(_item(start_idx, "build_flow", 1, [name], step_module))

    items.sort(key=lambda it: (it["role"] != "step", it["depth"], it["file"], it["lineno"]))
    return {
        "items": items,
        "step_module": step_module,
        "step_file": start_idx.rel,
        "file_count": len({it["file"] for it in items}),
    }


def editable_file(rel: str) -> Path | None:
    """把前端回传的文件定位成真实路径，并守住「只能改业务步骤文件」。

    校验只看路径，不解析 import：``resolve()`` 后仍在 app 根下、首段目录在可编辑
    范围、后缀 .py 且存在 —— 传 ``../`` 或指到接口层都拦得住。再叠两条口径：
    ``__init__.py``（只有 FLOW_META）和 ``NON_EDITABLE_MODULES`` 里的运行时骨架
    （引擎、任务表、worker、回调）不给写，防止热重载把正在跑的队列换一半。
    """
    if not rel or rel.startswith("/") or ".." in Path(rel).parts:
        return None
    try:
        path = (APP_DIR / rel).resolve()
    except OSError:
        return None
    if APP_DIR not in path.parents or path.suffix != ".py" or not path.is_file():
        return None
    rel_parts = path.relative_to(APP_DIR).parts
    if rel_parts[0] not in EDITABLE_DIRS or "__pycache__" in path.parts:
        return None
    if path.name == "__init__.py":
        return None
    if _module_of_path(path) in NON_EDITABLE_MODULES:
        return None
    return path


def module_of_file(rel: str) -> str:
    path = editable_file(rel)
    return _module_of_path(path) if path else ""


if __name__ == "__main__":  # 手工看一眼某个节点的相关方法
    if str(APP_DIR) not in sys.path:
        sys.path.insert(0, str(APP_DIR))
    from flows import get_flow  # noqa: E402

    t, s = (sys.argv[1], sys.argv[2]) if len(sys.argv) > 2 else ("alarm_recognize", "perceive_image")
    fn = get_flow(t)().find_step(s)
    for it in node_symbols(fn)["items"]:
        print(f'{it["role"]:>10} d{it["depth"]} {it["file"]}:{it["lineno"]}-{it["end"]} '
              f'{it["name"]} <- {",".join(it["via"]) or "-"}')
