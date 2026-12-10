"""轻量流水线引擎：顺序 / 并行 / 后台 三种步骤 + 统一返回结构。

- add(name, fn):           串行（必须完成才继续）
- add_parallel(name, ...): 并行组 fan-out/fan-in（整组完成主流程才继续 → 影响主流程）
- add_background(name, fn):后台任务（fire-and-forget，不阻塞主流程、失败不阻断 → 不影响主流程）

统一返回结构 StepResult：
    ok    执行结果（True/False）
    valuetype  结果类型（text / json / object / list ...，方便下游按类型处理）
    data  返回值（业务数据，失败时默认 None；带记账时是一小份 dict，见 common/result.py）
    error 出错信息（成功时为 None）
步骤可以直接 return StepResult，也可以 return 裸值（引擎自动包装，兼容旧写法）。
失败步骤的 data 走 trace 的 ``failed_data`` 出去：串行步骤失败不落步骤行，trace 是唯一出口。
"""
import asyncio
import inspect
import time
from typing import Any, Awaitable, Callable

from common import error_codes as ec  # 失败原因里的码：判「这句重投一遍有没有可能变好」
from common.result import Result as StepResult  # 统一返回结构（全工程共用，见 common/result.py）
from common.flow_store import MemoryStore  # 状态存储实现（内存版；DB 版见 DbStore）

StepFn = Callable[[dict], Awaitable[Any]]


class FlowSuspend(Exception):
    """步骤主动挂起（等待人工/外部确认）。

    引擎捕获后保存断点（步骤下标 + 名称）、标记 awaiting，并提前结束本次
    运行；调用方（SSE）发 ``suspended`` 事件。resume 时从断点续跑，并把
    人工决策注入 ``ctx["__decision__"]`` 供挂起步骤读取。
    """

    def __init__(self, reason: str = "", options: list | None = None,
                 display: str = "", asked: str = "", state: dict | None = None):
        super().__init__(reason)
        self.reason = reason
        # 这一问属于哪一格（12-10 五格逐条确认）。**必须随断点带下去**：
        # resume 会从头重跑挂起那一步，而那时 `ctx["text"]` 已经是客户的**答案**，
        # 再拿它重算 kind 会得到另一个值 → 记账永远不触发（三版接线都不前进的真因）。
        self.asked = asked
        # 挂起那一刻的草稿（同一格问完接着问下一格时，前一格的答案只活在那一刻）：
        # 续跑若还从缓存的 ``understand`` 草稿起，客户点过的那几条会整个丢掉（12-11 实测
        # 「点了人员进入，回包还是人员出现」，且游标退回第一问）。和 ``asked`` 同一节奏落库。
        self.state = state
        # 可选的候选回答（如澄清问题的快捷选项），随 suspended 事件下发给前端
        self.options = list(options) if options else None
        # 这一屏读到的那一版（12-03：``reason`` 恒中文底稿，外语版随这一格带下去）。
        # 走这条而不是「出口再翻一遍」有两个理由：① 两版都出自同一张文案表，不会漂；
        # ② 出口再翻要为一句话多打一次模型。
        self.display = display


class FlowFailure(RuntimeError):
    """步骤重试耗尽后由引擎抛出（worker 据此收尾）。

    ``retryable`` 区分两种「失败」，队列层据此决定要不要重跑：
      * True  —— 步骤抛的异常（网络抖动、模型超时、进程被杀），换个时间再试有意义；
      * False —— 步骤自己 return StepResult.fail，那是业务判定「这事做不成」
        （如需求超出能力范围）。重跑只会再烧一次模型调用，还会把同步接口
        按退避表（30s/120s/…）卡住好几分钟，调用方拿到的是「还在跑」这种误导。

    并行组是这两类的叠加，判据是「这一组有没有可能变成全绿」：组里既有抛异常的
    子步、又躺着一句确定性业务结论时，重投只会把没命中的子步再喂一遍模型，而那
    句结论照样不过 —— 所以按 False 收（见下面并行分支的注释）。
    """

    def __init__(self, message: str, *, retryable: bool = True) -> None:
        super().__init__(message)
        self.retryable = retryable


def _safe_validate(validate, data) -> bool:
    """运行校验器；抛异常或返回非真都视为未通过。"""
    try:
        return bool(validate(data))
    except Exception:
        return False


_STEPRESULT_KEYS = {"ok", "valuetype", "data", "error"}
#: ``Result.to_dict()`` 里可能额外出现、但仍然是「一份步骤结果」的键。
_STEPRESULT_EXTRA = {"code"}


def _wrap(res: Any) -> StepResult:
    """步骤返回值统一包装：裸值 → success；StepResult → 原样。"""
    if isinstance(res, StepResult):
        return res
    return StepResult.success(res)


def _is_envelope(val: Any) -> bool:
    """这份 store 值是不是一份「步骤结果信封」，而不是步骤自己产的正文。"""
    if not isinstance(val, dict):
        return False
    keys = set(val.keys())
    return keys == _STEPRESULT_KEYS or (_STEPRESULT_KEYS < keys <=
                                        _STEPRESULT_KEYS | _STEPRESULT_EXTRA)


def _unwrap(val: Any) -> Any:
    """从 store 读回时还原：统一结构 dict → 取 data；裸值 → 原样。

    ``ok=False`` 的信封给 None，即使它带了 ``data``：失败步骤带的那一格是记账（见
    common/result.py），不是这一步的产出。并行组的失败信封今天也会落进步骤行，断点
    续跑时若把 ``{"usage": …}`` 当感知结果喂给规则匹配，出来的是一条**看着正常**的
    报警判定 —— 拿不到结果应当响亮地坏，不许悄悄地错。
    """
    if _is_envelope(val):
        return None if val.get("ok") is False else val["data"]
    return val


async def _cached_row(store: "MockStore", fid: str, name: str) -> Any:
    """取这一步的缓存；**只有成功的步骤行才算命中**，没命中给 None。

    ``store.has`` 只问名字在不在，而失败子步的整份信封也落行（见下面并行分支的
    ``store.put``）。拿「行存在」当命中，重跑时失败那一步就被当缓存跳过去，下游读到的
    是上一遍失败信封里的 ``data``（记账那格，不是结论），任务却报成功 —— 钱没再花，
    结论也没再出。所以这里按信封的 ``ok`` 判，不看行存不存在。

    命中时返回的一定是那份行（成功信封是 dict），因此 None 只表示「没命中」。
    """
    if not await store.has(fid, name):
        return None
    row = await store.get(fid, name)
    if _is_envelope(row) and row.get("ok") is False:
        return None
    return row


class MockStore(MemoryStore):
    """兼容旧名字：真实实现已收敛到 :class:`common.flow_store.MemoryStore`。

    进程内 store 现在只有一个全局单例（``common.flow_store.get_store()``），
    历史上 ``api/flow.py`` 与 ``common/flow_runner.py`` 各 new 一份、断点互不相通
    的 bug 就是这么来的。这里保留类名只为兼容既有 import。
    """


def step(desc: str = "", requires: list[str] | None = None) -> Callable[[StepFn], StepFn]:
    """步骤注解：把中文描述与数据依赖直接写在步骤函数上，引擎自动读取。

    用法::

        @step(desc="语音转写：把录音转成文字", requires=["upload"])
        async def asr(ctx): ...

    - desc:      流程结点说明（给人看，看板上展示）。
    - requires:  此步依赖的上游步骤名（数据依赖，非执行顺序）。引擎运行前
                 校验这些步骤都在它之前定义且已执行；引用后台步骤或并行组
                 内兄弟会被拒绝。缺依赖时启动即报错，而非跑到一半 KeyError。

    build_flow 里只需 `Flow().add(asr)`，描述与依赖不再重复传。
    步骤「类型」(串行/并行/后台) 由编排方法决定，不在注解里。
    """

    def deco(fn: StepFn) -> StepFn:
        fn._flow_step = {  # type: ignore[attr-defined]
            "name": fn.__name__,
            "desc": desc,
            "requires": list(requires or []),
        }
        return fn

    return deco


def _step_meta(fn: StepFn) -> dict:
    """读取步骤函数上的注解元数据；没有注解则回退到函数名。"""
    m = getattr(fn, "_flow_step", None)
    if m:
        return {
            "name": m["name"],
            "desc": m.get("desc", ""),
            "requires": list(m.get("requires", [])),
        }
    return {"name": fn.__name__, "desc": "", "requires": []}


def _req_ok(name: str, requires: list[str], seen: set[str]) -> None:
    """校验 requires 里的每个名字都已出现在 seen（即它之前的步骤）。"""
    for r in requires:
        if r not in seen:
            raise RuntimeError(
                f"步骤[{name}]声明依赖 [{r}]，但 [{r}] 不是它之前的步骤"
                f"（请检查 @step(requires=...) 或 build_flow 编排顺序）"
            )


def _check_requires(steps: list[dict]) -> None:
    """依赖声明预校验：启动即失败，一步都不执行。

    - 被引用步骤必须已定义且在当前步骤之前（顺序依赖）；
    - 不可引用后台步骤（后台不保证先于主流程完成）；
    - 并行组内子步骤不可互相依赖（并行同时执行，无先后）。
    """
    seen: set[str] = set()  # 主流程中已出现的步骤名（串行 + 并行子）
    for spec in steps:
        if spec["kind"] == "serial":
            _req_ok(spec["name"], _step_meta(spec["fn"])["requires"], seen)
            seen.add(spec["name"])
        elif spec["kind"] == "parallel":
            group_names = [_step_meta(f)["name"] for f in spec["steps"]]
            for fn in spec["steps"]:
                meta = _step_meta(fn)
                bad = [r for r in meta["requires"] if r in group_names]
                if bad:
                    raise RuntimeError(
                        f"并行组子步骤[{meta['name']}]不能依赖同组步骤 {bad}"
                        f"（并行步骤同时执行，无法保证先后）"
                    )
                _req_ok(meta["name"], meta["requires"], seen)
                seen.add(meta["name"])
        else:  # background：不加入 seen（主流程不可依赖后台结果）
            _req_ok(spec["name"], _step_meta(spec["fn"])["requires"], seen)


def _group_failure_msg(failures: list[tuple[str, str]]) -> str:
    """并行组的失败说明：把出错子步的业务原因原样带出来。

    原来整组只报「并行组[x]存在失败步骤」，子步那句 ``IMAGE_UNAVAILABLE`` /
    ``MODEL_TIMEOUT`` / ``PARSE_FAILED`` 死在组里面，对外接口只能转交这一句 ——
    文档 5.4.4.5 约定的错误码就丢了。措辞与串行一致（``步骤[名]…仍失败: 原因``），
    接口侧剥引擎前缀的那套 ``_strip_engine_prefix`` 不用改就能拿到原因。
    """
    name, err = failures[0]
    head = f"步骤[{name}]重试 1 次仍失败: {err}"
    if len(failures) == 1:
        return head
    rest = "；".join(f"{n}: {e}" for n, e in failures[1:])
    return f"{head}；同组另有 {rest}"


class Flow:
    def __init__(self, name: str) -> None:
        self.name = name
        self._steps: list[dict] = []
        self._bg: list[tuple[str, asyncio.Task]] = []

    def add(
        self,
        fn: StepFn,
        name: str | None = None,
        desc: str | None = None,
        max_attempts: int = 1,
        validate: Callable | None = None,
    ) -> "Flow":
        """串行步骤。

        - max_attempts: 最多尝试次数（默认 1，即不重试）。每次失败（执行异常或
          validate 不通过）后自动重试，超出则整步失败。
        - validate: 验收器 ``validate(data) -> bool``，额外判定结果是否合格
          （例如检查抽取出的 JSON 是否含必需字段）。与 ``ok`` 共同决定通过。
        """
        meta = _step_meta(fn)
        self._steps.append({
            "kind": "serial",
            "name": name or meta["name"],
            "fn": fn,
            "desc": desc if desc is not None else meta["desc"],
            "max_attempts": max_attempts,
            "validate": validate,
        })
        return self

    def add_parallel(self, steps: list[StepFn], name: str | None = None, desc: str | None = None) -> "Flow":
        # 并发执行，结果分别写入 ctx[sub_name]，整组完成主流程才继续
        # steps: [fn, ...]  每个 fn 上的 @step 注解提供子步 name/desc
        self._steps.append({
            "kind": "parallel",
            "name": name or "并行组",
            "steps": steps,
            "desc": desc or "",
        })
        return self

    def add_background(self, fn: StepFn, name: str | None = None, desc: str | None = None) -> "Flow":
        # 后台任务：主流程不阻塞、失败不阻断
        meta = _step_meta(fn)
        self._steps.append({
            "kind": "background",
            "name": name or meta["name"],
            "fn": fn,
            "desc": desc if desc is not None else meta["desc"],
        })
        return self

    def steps_info(self) -> list[dict]:
        """流程结构（供可视化/文档使用），含每步中文描述。"""
        out: list[dict] = []
        for i, spec in enumerate(self._steps):
            if spec["kind"] == "serial":
                out.append({"id": f"n{i}", "name": spec["name"], "kind": "serial",
                            "desc": spec.get("desc", "")})
            elif spec["kind"] == "parallel":
                out.append({"id": f"g{i}", "name": spec["name"], "kind": "parallel",
                            "desc": spec.get("desc", "")})
                for j, fn in enumerate(spec["steps"]):
                    m = _step_meta(fn)
                    out.append({"id": f"n{i}_{j}", "name": m["name"], "kind": "parallel_sub",
                                "desc": m["desc"]})
            else:
                out.append({"id": f"b{i}", "name": spec["name"], "kind": "background",
                            "desc": spec.get("desc", "")})
        return out

    def find_step(self, name: str):
        """按步骤名找回函数对象（并行子步也算），找不到返回 None。

        DAG 节点标签用的是注册名，注册名可以被 ``add(fn, name=...)`` 覆盖，
        所以从标签反查实现必须走这里，不能假设标签 == 函数名。
        """
        for spec in self._steps:
            if spec["kind"] == "parallel":
                if spec["name"] == name:
                    return None  # 组本身没有实现函数
                for fn in spec["steps"]:
                    if _step_meta(fn)["name"] == name:
                        return fn
            elif spec["name"] == name:
                return spec["fn"]
        return None

    def _label(self, name: str, desc: str) -> str:
        """Mermaid 节点文本：名称 + 灰色小字描述（<br/> 换行）。"""
        return name + (f'<br/><span style="font-size:11px;color:#57606a">{desc}</span>' if desc else "")

    def to_mermaid(self) -> str:
        """渲染成 Mermaid flowchart 文本：串行直连、并行组扇出/汇合、后台虚线旁路。"""
        lines: list[str] = ["flowchart TD", "__start__((开始))"]
        prev = "__start__"
        for i, spec in enumerate(self._steps):
            if spec["kind"] == "serial":
                nid = f"n{i}"
                lines.append(f'{nid}["{self._label(spec["name"], spec.get("desc",""))}"]')
                lines.append(f"{prev} --> {nid}")
                prev = nid
            elif spec["kind"] == "parallel":
                gid = f"g{i}"
                lines.append(f'{gid}{{"并行组: {self._label(spec["name"], spec.get("desc",""))}"}}')
                lines.append(f"{prev} --> {gid}")
                subs: list[str] = []
                for j, fn in enumerate(spec["steps"]):
                    sid = f"n{i}_{j}"
                    m = _step_meta(fn)
                    lines.append(f'{sid}["{self._label(m["name"], m["desc"])}"]')
                    subs.append(sid)
                lines.append(f"{gid} --> " + " & ".join(subs))
                join = f"j{i}"
                lines.append(f'{join}{{{self._label("汇合", "并行结果汇合后继续主流程")}}}')
                lines.append(" & ".join(subs) + " --> " + join)
                prev = join
            else:  # background：旁路虚线，不接管主链
                bid = f"b{i}"
                lines.append(f'{bid}[/"{self._label("后台: "+spec["name"], spec.get("desc",""))}"/]')
                lines.append(f"{prev} -.-> {bid}")
        lines.append(f"{prev} --> __end__((结束))")
        return "\n".join(lines)

    def to_dag(self) -> dict:
        """结构化 DAG（供 React Flow 等前端图库渲染）：节点 + 带层级关系的连线。

        并行组：组节点(g{i}) + 子节点(n{i}_{j}, parent=g{i}) + 汇合节点(j{i})，
        连线表达「主链→组→各子步→汇合→主链」；后台任务标记为虚线(dashed)。
        """
        nodes: list[dict] = []
        edges: list[dict] = []
        prev = None

        def _loc(fn):
            try:
                sl, s0 = inspect.getsourcelines(fn)
                return s0, s0 + len(sl) - 1
            except Exception:
                return None, None

        for i, spec in enumerate(self._steps):
            if spec["kind"] == "serial":
                nid = f"n{i}"
                ln, le = _loc(spec["fn"])
                nodes.append({"id": nid, "label": spec["name"], "kind": "serial",
                              "desc": spec.get("desc", ""),
                              "requires": _step_meta(spec["fn"])["requires"],
                              "code": inspect.getsource(spec["fn"]),
                              "lineno": ln, "end": le})
                if prev:
                    edges.append({"source": prev, "target": nid})
                prev = nid
            elif spec["kind"] == "parallel":
                gid = f"g{i}"
                nodes.append({"id": gid, "label": spec["name"], "kind": "parallel",
                              "desc": spec.get("desc", ""), "requires": []})
                if prev:
                    edges.append({"source": prev, "target": gid})
                subs: list[str] = []
                for j, fn in enumerate(spec["steps"]):
                    sid = f"n{i}_{j}"
                    m = _step_meta(fn)
                    ln, le = _loc(fn)
                    nodes.append({"id": sid, "label": m["name"], "kind": "parallel_sub",
                                  "parent": gid, "desc": m["desc"],
                                  "requires": m["requires"],
                                  "code": inspect.getsource(fn),
                                  "lineno": ln, "end": le})
                    subs.append(sid)
                for s in subs:
                    edges.append({"source": gid, "target": s})
                join = f"j{i}"
                nodes.append({"id": join, "label": "汇合", "kind": "join",
                              "desc": "并行结果汇合后继续主流程", "requires": []})
                for s in subs:
                    edges.append({"source": s, "target": join})
                prev = join
            else:  # background：虚线旁路
                bid = f"b{i}"
                ln, le = _loc(spec["fn"])
                nodes.append({"id": bid, "label": spec["name"], "kind": "background",
                              "desc": spec.get("desc", ""),
                              "requires": _step_meta(spec["fn"])["requires"],
                              "code": inspect.getsource(spec["fn"]),
                              "lineno": ln, "end": le})
                if prev:
                    edges.append({"source": prev, "target": bid, "dashed": True})
        return {"nodes": nodes, "edges": edges}

    async def _run_bg(self, fn: StepFn, ctx: dict, store: MockStore, fid: str, name: str):
        try:
            sr = _wrap(await fn(ctx))
            await store.put(fid, name, sr.to_dict())
            return (name, sr.ok, sr.error, sr.valuetype, sr.data)
        except Exception as e:
            await store.mark_failed(fid, name, str(e))
            return (name, False, str(e), "object", None)

    async def run(
        self, ctx: dict, store: MockStore, fid: str, start: int = 0,
        on_progress=None,
    ) -> dict:
        """执行流程。

        on_progress(step, status, trace) 在每步「开始(start)」与「完成(done)」时回调，
        status 为 "start"/"done"，trace 为到目前为止的已完成步骤快照。前端据此做
        实时进度：当前节点高亮 + 入边动画，走过的节点静态上色。
        """
        self._bg = []
        trace: list[dict] = []
        t0 = time.monotonic()
        _check_requires(self._steps)   # 依赖声明预校验：启动即失败，一步都不跑

        def _emit(step: str, status: str) -> None:
            if on_progress is not None:
                on_progress(step, status, trace)

        # 续跑：挂起那一步「问的是哪一格」+「那一刻的草稿」要跟着断点回来。上一版只把
        # 它们写进当次运行的内存 ctx，而 resume 是另一条任务执行（worker 从任务行 input
        # 重建 ctx）—— 两格都是空，于是答题那轮 kind 重算成空（客户的点被当新需求放过）、
        # 草稿退回第一问之前（12-11 端到端照出来的两处）。
        # 不看 ``start`` 单独判：挂在第 0 步的续跑 start 也是 0，靠 `__decision__` 补上；
        # 而不对模型说话的常态跑法（没有断点）一次库都不多查 —— 每次挂起都会覆盖这两个键，
        # 所以留在 store 里的一定是**这一次**要续的那个断点。
        if start > 0 or ctx.get("__decision__") is not None:
            if await store.has(fid, "__suspend_asked__"):
                ctx.setdefault("_suspend_asked",
                               str(await store.get(fid, "__suspend_asked__") or ""))
            if await store.has(fid, "__suspend_state__"):
                _st = await store.get(fid, "__suspend_state__")
                if isinstance(_st, dict):
                    ctx.setdefault("_suspend_state", _st)

        for i, spec in enumerate(self._steps):
            if i < start:                      # 断点续跑：恢复前序步骤结果到 ctx 与 trace
                if spec["kind"] == "serial":
                    sd = await _cached_row(store, fid, spec["name"])
                    if sd is not None:
                        ctx[spec["name"]] = _unwrap(sd)
                        trace.append({"step": spec["name"], "status": "cached",
                                      "valuetype": sd.get("valuetype", "object"),
                                      "duration_ms": 0})
                elif spec["kind"] == "parallel":
                    group_trace = []
                    for f in spec["steps"]:
                        sn = _step_meta(f)["name"]
                        sd = await _cached_row(store, fid, sn)
                        if sd is not None:
                            ctx[sn] = _unwrap(sd)
                            group_trace.append({"step": sn, "status": "cached",
                                                "valuetype": sd.get("valuetype", "object")})
                    trace.append({"step": spec["name"], "status": "cached",
                                  "group": group_trace, "duration_ms": 0})
                else:  # background
                    sd = await _cached_row(store, fid, spec["name"])
                    if sd is not None:
                        ctx[spec["name"]] = _unwrap(sd)
                        trace.append({"step": spec["name"], "status": "background_started"})
                continue
            kind = spec["kind"]
            if kind == "serial":
                name, fn = spec["name"], spec["fn"]
                max_a = spec.get("max_attempts", 1)
                validate = spec.get("validate")
                sd = await _cached_row(store, fid, name)   # 成功过才取缓存
                if sd is not None:
                    ctx[name] = _unwrap(sd)
                    trace.append({"step": name, "status": "cached", "duration_ms": 0})
                    _emit(name, "done")
                    continue
                attempt = 0
                last_err = None
                # 每次尝试都会重写：异常来的（True）还是步骤自己返回失败（False）
                last_from_exc = False
                while attempt < max_a:
                    attempt += 1
                    _emit(name, "start")
                    ts = time.monotonic()
                    try:
                        res = await fn(ctx)
                    except FlowSuspend as susp:
                        # 挂起：保存断点并提前结束本次运行，等待 resume
                        dur = int((time.monotonic() - ts) * 1000)
                        await store.put(fid, "__suspend_index__", i)
                        await store.put(fid, "__suspend_step__", name)
                        # 这一格要和上面两个断点标记一起落库：``__`` 前缀在读取侧被
                        # ``flow_store.is_engine_internal`` 滤掉，不会当成业务输出发出去
                        await store.put(fid, "__suspend_asked__",
                                        getattr(susp, "asked", "") or "")
                        await store.put(fid, "__suspend_state__",
                                        getattr(susp, "state", None))
                        trace.append({"step": name, "status": "awaiting",
                                      "reason": susp.reason,
                                      "options": getattr(susp, "options", None),
                                      "duration_ms": dur})
                        _emit(name, "awaiting")
                        ctx["_suspended"] = True
                        ctx["_suspend_step"] = name
                        ctx["_suspend_reason"] = susp.reason
                        ctx["_suspend_reason_display"] = getattr(susp, "display", "") or ""
                        ctx["_suspend_options"] = getattr(susp, "options", None)
                        ctx["_suspend_asked"] = getattr(susp, "asked", "") or ""
                        break  # 跳出 while，外层 for 检测到 _suspended 后结束
                    except Exception as e:
                        sr = StepResult.fail(str(e))
                        last_from_exc = True
                    else:
                        sr = _wrap(res)
                        last_from_exc = False
                    dur = int((time.monotonic() - ts) * 1000)
                    passed = sr.ok and (validate is None or _safe_validate(validate, sr.data))
                    if passed:
                        ctx[name] = sr.data
                        await store.put(fid, name, sr.to_dict())
                        item = {"step": name, "status": "ok" if sr.ok else "failed",
                                "valuetype": sr.valuetype, "duration_ms": dur,
                                "attempts": attempt}
                        if sr.error:
                            item["error"] = sr.error
                        trace.append(item)
                        _emit(name, "done")
                        break
                    # 未通过：记录一次失败尝试，决定是否重试
                    last_err = sr.error or ("校验未通过" if sr.ok else "执行失败")
                    # 额度用尽那一类不进步骤重试：账号没钱，再打一遍还是同一句，
                    # 而每一遍都真记账（判据在 :func:`common.error_codes.is_out_of_quota`）。
                    if attempt < max_a and not ec.is_out_of_quota(last_err):
                        trace.append({"step": name, "status": "retry",
                                      "attempt": attempt, "error": last_err,
                                      "duration_ms": dur})
                        _emit(name, "retry")
                        continue
                    # 重试次数用尽
                    await store.mark_failed(fid, name, last_err)
                    item = {"step": name, "status": "failed",
                            "valuetype": sr.valuetype, "duration_ms": dur,
                            "attempts": attempt, "error": last_err}
                    # 失败信封也可以带正文（见 common/result.py）：串行步骤失败不落步骤行，
                    # trace 是这一步唯一的出口，而「三次都没出合规结果」那几遍是真花了钱的。
                    # 引擎不认识里面的键名，只搬运 —— 今天全工程只有值守那几步用它记账。
                    if sr.data:
                        item["failed_data"] = sr.data
                        # 失败那一步的正文也落一行。以前只有 ``{name}__error`` 那一行，
                        # 正文只活在 trace 里、而 trace 是异步刷的（``on_progress`` 入队、
                        # 独立协程定时写），失败当场抛出去时最后那一条常常没落库。
                        # 于是「这句做不到」那一步给模型的近似说法、烧掉的 token 账，
                        # 三个出口（同步回执 / 查询 / 回调）一个都读不到 —— 宏视 11-30
                        # 要的可点选项就缺这一手。写的是这一步自己那个键名，与
                        # ``mark_failed`` 那条 ``{name}__error`` 是两个键，互不覆盖。
                        await store.put(fid, name, sr.to_dict())
                    trace.append(item)
                    _emit(name, "done")
                    # 步骤自己返回的失败 = 业务结论，不值得队列重跑；抛出来的异常
                    # 才可能是抖动/超时，交给任务层按退避表重试。
                    raise FlowFailure(
                        f"步骤[{name}]重试 {attempt} 次仍失败: {last_err}",
                        retryable=last_from_exc and not ec.is_out_of_quota(last_err),
                    )
                if ctx.get("_suspended"):
                    break  # 跳出 for 主循环，保留已完成步骤等待 resume
            elif kind == "parallel":
                gname = spec["name"]
                steps = spec["steps"]
                names = [_step_meta(f)["name"] for f in steps]
                cached_rows: dict[str, Any] = {}
                for sn in names:            # 缓存检查（逐个 await，避免生成器里 await 的坑）
                    sd = await _cached_row(store, fid, sn)
                    if sd is not None:
                        cached_rows[sn] = sd
                if len(cached_rows) == len(names):   # 空组同样算命中：没东西要跑
                    for sn in names:
                        sd = cached_rows[sn]
                        ctx[sn] = _unwrap(sd)
                        trace.append({"step": sn, "status": "cached",
                                      "valuetype": sd.get("valuetype", "object"),
                                      "duration_ms": 0})
                    trace.append({"step": gname, "status": "cached", "duration_ms": 0})
                    _emit(gname, "done")
                    continue
                # 只重跑没成功的那几个。组里一个子步失败就把整组再喂一遍模型，等于让
                # 已经出过结果的兄弟白再花一次钱 —— 结论不会变，账却多了一笔。
                pending = [f for f in steps
                           if _step_meta(f)["name"] not in cached_rows]
                for sn in names:
                    if sn in cached_rows:
                        ctx[sn] = _unwrap(cached_rows[sn])
                try:
                    ts = time.monotonic()
                    if names:               # 并行组整体开始（current=组名，子步只 emit done）
                        _emit(gname, "start")
                    results = await asyncio.gather(
                        *(f(ctx) for f in pending), return_exceptions=True
                    )
                    dur = int((time.monotonic() - ts) * 1000)
                    group_trace: list[dict] = [
                        {"step": sn, "status": "cached",
                         "valuetype": cached_rows[sn].get("valuetype", "object"),
                         "duration_ms": 0}
                        for sn in names if sn in cached_rows]
                    ok = True
                    group_from_exc = False  # 组里有子步是「抛异常失败」还是「自己返回失败」
                    failures: list[tuple[str, str]] = []  # (子步名, 失败原因)，给上面的消息用
                    business_errors: list[str] = []  # 「自己返回失败」那几条原因，判重投值不值
                    for f, res in zip(pending, results):
                        sn = _step_meta(f)["name"]
                        if isinstance(res, Exception):
                            ok = False
                            group_from_exc = True
                            await store.mark_failed(fid, sn, str(res))
                            failures.append((sn, str(res)))
                            group_trace.append(
                                {"step": sn, "status": "failed", "error": str(res)}
                            )
                        else:
                            sr = _wrap(res)
                            ctx[sn] = sr.data
                            await store.put(fid, sn, sr.to_dict())
                            item = {"step": sn, "status": "ok" if sr.ok else "failed",
                                    "valuetype": sr.valuetype}
                            if sr.error:
                                item["error"] = sr.error
                            # 失败子步的 data 不在这里另抄一份：上面那句 store.put 已经把
                            # 整份信封落进步骤行，读侧（decorate_trace）从行里补 data。串行
                            # 才需要 failed_data —— 串行失败不落步骤行，trace 是唯一出口。
                            group_trace.append(item)
                            if not sr.ok:
                                ok = False
                                failures.append((sn, sr.error or "unknown"))
                                business_errors.append(sr.error or "unknown")
                                await store.mark_failed(fid, sn, sr.error or "unknown")
                        _emit(sn, "done")
                    if not ok:
                        for gtr in group_trace:
                            trace.append(dict(gtr))
                        trace.append(
                            {"step": gname, "status": "failed",
                             "group": group_trace, "duration_ms": dur}
                        )
                        # 整组重投的前提：这一组**有可能**变成全绿。抛异常那一路（连不上、
                        # 超时）换个时间再试有意义，但组里只要躺着一句确定性结论（超边界、
                        # 字段缺、值不合规，以及没码的业务判定），重跑多少遍都是这句失败 ——
                        # 而每次重投都会把没命中的子步再喂一遍模型。一个打不通 + 一个答不上
                        # 那种混着failed 的组，钱全花在「答不上」那步的三遍重试上。
                        # 判据只在 :func:`common.error_codes.is_transient` 那一格。
                        # 抛异常那一路也要过一遍额度判据：欠费的子步抛的是 PROVIDER_ERROR，
                        # 它不在 ``business_errors`` 里（那一份只收「自己返回失败」），
                        # 只看那份就等于「组里有人欠费，整组照样重投三轮」。
                        raise FlowFailure(
                            _group_failure_msg(failures),
                            retryable=group_from_exc
                            and all(ec.is_transient(e) for e in business_errors)
                            and not any(ec.is_out_of_quota(msg) for _, msg in failures),
                        )
                    for gtr in group_trace:
                        trace.append(dict(gtr))
                    trace.append(
                        {"step": gname, "status": "ok",
                         "group": group_trace, "duration_ms": dur}
                    )
                except Exception as e:
                    if not trace or "group" not in trace[-1]:
                        trace.append({"step": gname, "status": "failed", "error": str(e)})
                    raise
            elif kind == "background":
                name, fn = spec["name"], spec["fn"]
                # 不阻塞主流程：创建任务并继续；失败稍后汇总，不会冒泡到主流程
                task = asyncio.create_task(self._run_bg(fn, ctx, store, fid, name))
                self._bg.append((name, task))
                trace.append({"step": name, "status": "background_started"})
                _emit(name, "start")
        # 主流程步骤结束：best-effort 等待后台任务跑完（确保不丢，但失败不阻断）。
        # 若想「响应立即返回、后台完全独立」，删掉下面这段，改为把 self._bg
        # 交给 FastAPI 的 BackgroundTasks 或自行持有 task 即可。
        bg_results: list[dict] = []
        if self._bg:
            done = await asyncio.gather(
                *(t for _, t in self._bg), return_exceptions=True
            )
            for (name, _), res in zip(self._bg, done):
                if isinstance(res, Exception):
                    bg_results.append({"step": name, "status": "failed", "error": str(res)})
                else:
                    # 正文已经由 _run_bg 写进步骤表，这里只记元信息；读侧按需补预览
                    item = {"step": name, "status": "ok" if res[1] else "failed",
                            "valuetype": res[3]}
                    if res[2]:
                        item["error"] = res[2]
                    bg_results.append(item)
                _emit(name, "done")
        ctx["_trace"] = trace
        ctx["_background"] = bg_results
        ctx["_elapsed_ms"] = int((time.monotonic() - t0) * 1000)
        return ctx
