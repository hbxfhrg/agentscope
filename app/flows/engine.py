"""轻量流水线引擎：顺序 / 并行 / 后台 三种步骤 + 统一返回结构。

- add(name, fn):           串行（必须完成才继续）
- add_parallel(name, ...): 并行组 fan-out/fan-in（整组完成主流程才继续 → 影响主流程）
- add_background(name, fn):后台任务（fire-and-forget，不阻塞主流程、失败不阻断 → 不影响主流程）

统一返回结构 StepResult：
    ok    执行结果（True/False）
    valuetype  结果类型（text / json / object / list ...，方便下游按类型处理）
    data  返回值（业务数据，失败时为 None）
    error 出错信息（成功时为 None）
步骤可以直接 return StepResult，也可以 return 裸值（引擎自动包装，兼容旧写法）。
"""
import asyncio
import inspect
import time
from typing import Any, Awaitable, Callable

from common.result import Result as StepResult  # 统一返回结构（全工程共用，见 common/result.py）
from common.flow_store import MemoryStore  # 状态存储实现（内存版；DB 版见 DbStore）

StepFn = Callable[[dict], Awaitable[Any]]


class FlowSuspend(Exception):
    """步骤主动挂起（等待人工/外部确认）。

    引擎捕获后保存断点（步骤下标 + 名称）、标记 awaiting，并提前结束本次
    运行；调用方（SSE）发 ``suspended`` 事件。resume 时从断点续跑，并把
    人工决策注入 ``ctx["__decision__"]`` 供挂起步骤读取。
    """

    def __init__(self, reason: str = "", options: list | None = None):
        super().__init__(reason)
        self.reason = reason
        # 可选的候选回答（如澄清问题的快捷选项），随 suspended 事件下发给前端
        self.options = list(options) if options else None


class FlowFailure(RuntimeError):
    """步骤重试耗尽后由引擎抛出（worker 据此收尾）。

    ``retryable`` 区分两种「失败」，队列层据此决定要不要重跑：
      * True  —— 步骤抛的异常（网络抖动、模型超时、进程被杀），换个时间再试有意义；
      * False —— 步骤自己 return StepResult.fail，那是业务判定「这事做不成」
        （如需求超出能力范围）。重跑只会再烧一次模型调用，还会把同步接口
        按退避表（30s/120s/…）卡住好几分钟，调用方拿到的是「还在跑」这种误导。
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


def _unwrap(val: Any) -> Any:
    """从 store 读回时还原：统一结构 dict → 取 data；裸值 → 原样。"""
    if isinstance(val, dict):
        keys = set(val.keys())
        if keys == _STEPRESULT_KEYS or (_STEPRESULT_KEYS < keys <=
                                        _STEPRESULT_KEYS | _STEPRESULT_EXTRA):
            return val["data"]
    return val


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

        for i, spec in enumerate(self._steps):
            if i < start:                      # 断点续跑：恢复前序步骤结果到 ctx 与 trace
                if spec["kind"] == "serial":
                    if await store.has(fid, spec["name"]):
                        sd = await store.get(fid, spec["name"])
                        ctx[spec["name"]] = _unwrap(sd)
                        trace.append({"step": spec["name"], "status": "cached",
                                      "valuetype": sd.get("valuetype", "object"),
                                      "duration_ms": 0})
                elif spec["kind"] == "parallel":
                    group_trace = []
                    for f in spec["steps"]:
                        sn = _step_meta(f)["name"]
                        if await store.has(fid, sn):
                            sd = await store.get(fid, sn)
                            ctx[sn] = _unwrap(sd)
                            group_trace.append({"step": sn, "status": "cached",
                                                "valuetype": sd.get("valuetype", "object")})
                    trace.append({"step": spec["name"], "status": "cached",
                                  "group": group_trace, "duration_ms": 0})
                else:  # background
                    if await store.has(fid, spec["name"]):
                        sd = await store.get(fid, spec["name"])
                        ctx[spec["name"]] = _unwrap(sd)
                        trace.append({"step": spec["name"], "status": "background_started"})
                continue
            kind = spec["kind"]
            if kind == "serial":
                name, fn = spec["name"], spec["fn"]
                max_a = spec.get("max_attempts", 1)
                validate = spec.get("validate")
                if await store.has(fid, name):  # 已完成则取缓存
                    sd = await store.get(fid, name)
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
                        trace.append({"step": name, "status": "awaiting",
                                      "reason": susp.reason,
                                      "options": getattr(susp, "options", None),
                                      "duration_ms": dur})
                        _emit(name, "awaiting")
                        ctx["_suspended"] = True
                        ctx["_suspend_step"] = name
                        ctx["_suspend_reason"] = susp.reason
                        ctx["_suspend_options"] = getattr(susp, "options", None)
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
                    if attempt < max_a:
                        trace.append({"step": name, "status": "retry",
                                      "attempt": attempt, "error": last_err,
                                      "duration_ms": dur})
                        _emit(name, "retry")
                        continue
                    # 重试次数用尽
                    await store.mark_failed(fid, name, last_err)
                    trace.append({"step": name, "status": "failed",
                                  "valuetype": sr.valuetype, "duration_ms": dur,
                                  "attempts": attempt, "error": last_err})
                    _emit(name, "done")
                    # 步骤自己返回的失败 = 业务结论，不值得队列重跑；抛出来的异常
                    # 才可能是抖动/超时，交给任务层按退避表重试。
                    raise FlowFailure(
                        f"步骤[{name}]重试 {attempt} 次仍失败: {last_err}",
                        retryable=last_from_exc,
                    )
                if ctx.get("_suspended"):
                    break  # 跳出 for 主循环，保留已完成步骤等待 resume
            elif kind == "parallel":
                gname = spec["name"]
                steps = spec["steps"]
                names = [_step_meta(f)["name"] for f in steps]
                cached = True
                for sn in names:            # 缓存检查（逐个 await，避免生成器里 await 的坑）
                    if not await store.has(fid, sn):
                        cached = False
                        break
                if cached:
                    for sn in names:
                        sd = await store.get(fid, sn)
                        ctx[sn] = _unwrap(sd)
                        trace.append({"step": sn, "status": "cached",
                                      "valuetype": sd.get("valuetype", "object"),
                                      "duration_ms": 0})
                    trace.append({"step": gname, "status": "cached", "duration_ms": 0})
                    _emit(gname, "done")
                    continue
                try:
                    ts = time.monotonic()
                    if names:               # 并行组整体开始（current=组名，子步只 emit done）
                        _emit(gname, "start")
                    results = await asyncio.gather(
                        *(f(ctx) for f in steps), return_exceptions=True
                    )
                    dur = int((time.monotonic() - ts) * 1000)
                    group_trace: list[dict] = []
                    ok = True
                    group_from_exc = False  # 组里有子步是「抛异常失败」还是「自己返回失败」
                    failures: list[tuple[str, str]] = []  # (子步名, 失败原因)，给上面的消息用
                    for f, res in zip(steps, results):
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
                            group_trace.append(item)
                            if not sr.ok:
                                ok = False
                                failures.append((sn, sr.error or "unknown"))
                                await store.mark_failed(fid, sn, sr.error or "unknown")
                        _emit(sn, "done")
                    if not ok:
                        for gtr in group_trace:
                            trace.append(dict(gtr))
                        trace.append(
                            {"step": gname, "status": "failed",
                             "group": group_trace, "duration_ms": dur}
                        )
                        raise FlowFailure(
                            _group_failure_msg(failures),
                            retryable=group_from_exc,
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
