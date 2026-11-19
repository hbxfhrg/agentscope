"""流程看板 API：流程清单 / DAG 结构 / 运行 trace / SSE 实时进度。

这一层现在只做两件事：把看板的「运行」请求转成**任务登记**（执行交给 worker 池），
以及把任务的事件流转发成前端在用的 SSE 事件。URL 与事件结构保持原样，前端不用改。

历史上这里自己 new 了一个 ``MockStore`` 并在 SSE 生成器里直接 ``flow.run(...)``：
客户端一断线，执行就成孤儿；和接口侧（``common/flow_runner``）的另一份 store 之间
断点也互不相通。现在两边共用同一张 ``flow_tasks`` 表。
"""
import importlib
import json
import sys
from pathlib import Path

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse

from common import flow_symbols, step_view, task_db, task_repo
from common.result import fail_envelope, ok_envelope
from flows import FLOW_REGISTRY, discover_flows, get_flow, list_flows

# 编排台整片是超管面：租户管理员只该看到「自己用过哪些流程」，
# 提示词正文、参数、步骤源码、热重载都是整台机器的东西。
from ._auth import reject_tenant_admin

router = APIRouter()


def biz_key_of(type_: str, flow_id: str) -> str:
    """看板侧的业务键：同一流程实例（type + flow_id）复用同一条任务记录。"""
    return f"{type_}:{flow_id}"


def _parse_params(raw: str) -> dict | str:
    """SSE 是 GET，覆盖值只能以 JSON 串挂在 query 上；解析失败回一句说法，不 500。

    这里只判形状，不判「这个变量存不存在」—— 没定义的键 worker 会滤掉（和
    ``flow_params.set_request_params`` 的严格口径同一处），在这儿报错反而会让
    「先建变量再试跑」的顺序变成死结。
    """
    try:
        got = json.loads(raw)
    except ValueError:
        return "params 得是 JSON 对象，例如 {\"品牌名\":\"腾势D9\"}"
    if not isinstance(got, dict):
        return "params 得是 JSON 对象（键是变量名，值是这次要用的内容）"
    return {str(k): "" if v is None else str(v) for k, v in got.items()}


@router.get("/api/flow/list")
async def flow_list(request: Request) -> dict:
    """流程清单（前端下拉）。

    超管看全部；租户管理员只看**这一家跑过的**那些流程 —— 清单本身不涉密，但「有哪些
    流程可选」等于把这台机器上全部业务摆在人家面前。过滤条件来自服务端会话里的
    ``tenant_id``，不来自查询参数。
    """
    from common import admin_sessions, task_repo

    rec = await admin_sessions.verify_request(request) or {}
    flows = list_flows()
    if (rec.get("role") or "admin") == "tenant":
        used = await task_repo.flow_types_of_tenant(rec.get("tenant_id") or "")
        flows = [f for f in flows if f["key"] in used]
    return ok_envelope(flows, valuetype="json")


@router.get("/api/flow/dag", dependencies=[Depends(reject_tenant_admin)])
async def flow_dag(type: str = "badge_qc") -> dict:
    """指定流程的结构化 DAG。"""
    return ok_envelope(get_flow(type)().to_dag(), valuetype="json")


@router.get("/api/flow/asr/providers")
async def asr_providers() -> dict:
    """语音转写那条流程的厂商清单（页面那排芯片的取值、默认档和凭证现值）。

    为什么要有这个接口而不是前端写死一份：每一行的 ``available`` 读的是进程环境和
    设置中心当下的值，默认档读设置项 ``ASR_PROVIDER``。写死的话，「腾讯的 key 配上了
    但页面上还挂着缺凭证」就只能靠人记得改前端 —— 而这一列本来就是给人判断
    「现在能选谁」的。

    只在这一个接口里 import ``common.asr``：看板那套机器（清单/DAG/trace/SSE）
    不需要知道 ASR 的存在。
    """
    from common import asr

    return ok_envelope(asr.providers_view(), valuetype="json")


@router.get("/api/flow/symbols", dependencies=[Depends(reject_tenant_admin)])
async def flow_symbols_of(type: str = "badge_qc", step: str = "") -> dict:
    """一个节点相关的全部可编辑方法：步骤本体 + 同文件 helper/常量 + 跨文件业务依赖。

    DAG 只挂步骤函数，改一个节点时它调用的私有 helper、``common/`` 里的业务函数都
    看不见。这里按引用关系把符号铺平，每项带 ``file`` / ``lineno`` / ``end`` / ``code``，
    前端逐个编辑、逐个调 ``/api/flow/save_code`` 保存（``file`` 原样回传即可）。
    """
    fn = get_flow(type)().find_step(step)
    if fn is None:
        return fail_envelope(f"流程 {type} 里没有名为 {step or '(空)'} 的步骤节点")
    data = flow_symbols.node_symbols(fn)
    if not data.get("items"):
        return fail_envelope(data.get("error") or "没有解析到可编辑源码")
    return ok_envelope({"type": type, "step": step, **data}, valuetype="json")


async def _session_of(request: Request) -> dict:
    """这次请求的后台会话（没有就是纯 API Key 调用，按超管对待，与改造前一致）。"""
    from common import admin_sessions

    return await admin_sessions.verify_request(request) or {}


def _same_tenant_or_admin(request_info: dict, row) -> bool:
    """租户会话只能看自己家的任务；超管/纯钥匙调用不受限。

    为什么这里必须有这一格：``/api/flow/trace`` 和 ``/api/flow/stream`` 只按
    ``type + flow_id`` 取任务，本身不认归属。以前后台只有超管一种身份，无所谓；
    11-19 加了租户管理员之后，同一个 URL 换个 ``flow_id`` 就能读到别家的步骤正文。
    """
    if (request_info.get("role") or "admin") != "tenant":
        return True
    return (row.tenant_id or "") == (request_info.get("tenant_id") or "")


@router.get("/api/flow/trace")
async def flow_trace(request: Request, type: str = "badge_qc",
                     flow_id: str | None = None) -> dict:
    """指定流程最近一次运行的 trace（从任务表读，不再是进程内存）。"""
    who = await _session_of(request)
    if flow_id:
        row = await task_repo.get_by_biz_key(type, biz_key_of(type, flow_id))
    else:
        rows = await task_repo.list_tasks(type, limit=1)
        row = rows[0] if rows else None
    if row is not None and not _same_tenant_or_admin(who, row):
        return fail_envelope("这条任务不属于这一家租户")
    if row is None:
        return ok_envelope({"type": type, "flow_id": None, "trace": [],
                            "status": None, "task_id": None}, valuetype="json")
    result = row.result or {}
    smap = await step_view.summaries(row.task_id)
    return ok_envelope(
        {
            "type": type,
            "flow_id": (row.biz_key or "").split(":", 1)[-1],
            "task_id": row.task_id,
            "status": row.status,
            # trace 列是引擎快照（每步只有元信息），步骤正文在这里按预览补回前端
            "trace": step_view.decorate_trace(row.trace, smap),
            "background": step_view.decorate_items(result.get("background") or [], smap),
            "elapsed_ms": result.get("elapsed_ms"),
        },
        valuetype="json",
    )


@router.get("/api/flow/stream", dependencies=[Depends(reject_tenant_admin)])
async def flow_stream(
    request: Request,
    type: str = "badge_qc",
    flow_id: str = "demo-001",
    file_id: str | None = None,
    text: str | None = None,
    resume: bool = False,
    decision: str | None = None,
    wait: bool = True,
    params: str | None = None,
):
    """SSE：提交（或续跑）流程并实时推送进度。

    事件 kinds 与旧版一致，前端按原逻辑渲染：
      open / progress(step,status,current,trace) / suspended(step,reason,options)
      / result(steps,trace,background,elapsed_ms) / error(message) / end
      新增 state(status,trace,current) —— 任务状态快照，重连时对齐用。

    执行不再发生在本请求里：这里只登记任务 + 订阅事件，所以关页面、断网、
    重启服务都不会打断流程；``wait=false`` 时更是直接返回 task_id 让调用方自行轮询。

    ``params`` 是 JSON 对象串，本次覆盖流程预设变量（不传就用参数页上的预设值）。
    """
    get_flow(type)  # 未知流程直接 404
    key = biz_key_of(type, flow_id)
    ctx: dict = {"order_id": "A12345", "flow_id": flow_id, "flow_type": type}
    if file_id:
        ctx["file_id"] = file_id
    if text is not None:
        ctx["text"] = text
    if params:
        parsed = _parse_params(params)
        if isinstance(parsed, str):
            return fail_envelope(parsed)
        ctx["params"] = parsed

    # 续跑的流只看「这次新产生」的事件：从当前游标起订阅。
    # 若从 0 起，上一轮的 awaiting 会被重放成一条 suspended 帧，前端收到 end
    # 时以为自己还在等确认（它靠这帧保留「等待确认」面板），于是任务已经成功了
    # 按钮还亮着 —— 旧实现里续跑本来也只推新步骤，这里保持一致。
    resume_after = 0

    if resume:
        row = await task_repo.get_by_biz_key(type, key)
        if row is None:
            return fail_envelope(f"没有可续跑的任务: {key}")
        if row.status not in (task_db.AWAITING, task_db.FAILED, task_db.PENDING):
            return fail_envelope(f"任务 {row.task_id} 当前 {row.status}，不能续跑")
        resume_after = await task_repo.max_event_id(row.task_id)
        row = await task_repo.requeue(row.task_id, decision=decision) or row
        task_id = row.task_id
    else:
        # 已有同 biz_key 的活跃任务 = 复用，避免看板重复点「运行」起两遍
        existing = await task_repo.get_by_biz_key(type, key)
        if existing is not None and existing.status in task_db.ACTIVE and not resume:
            row = existing
        else:
            row, _ = await task_repo.submit(type, input=ctx, biz_key=key)
        task_id = row.task_id

    if not wait:
        return ok_envelope({"task_id": task_id, "status": row.status,
                            "flow_id": flow_id, "type": type}, valuetype="json")

    after = max(_last_event_id(request), resume_after)
    return StreamingResponse(
        _board_stream(task_id, after=after),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",  # 关掉 nginx 缓冲，确保实时
            "Connection": "keep-alive",
        },
    )


def _last_event_id(request: Request) -> int:
    """EventSource 重连会带 Last-Event-ID，从那条事件之后继续推。"""
    try:
        return max(0, int(request.headers.get("last-event-id") or 0))
    except ValueError:
        return 0


async def _board_stream(task_id: str, *, after: int = 0):
    from api.tasks import stream_task_events  # 函数级导入：避开 api 包的循环依赖

    yield f"data: {json.dumps({'kind': 'open', 'task_id': task_id}, ensure_ascii=False)}\n\n"
    async for frame in stream_task_events(task_id, after=after):
        yield frame


def _flow_keys_of_modules(modules: list[str]) -> set[str]:
    """从「会被连带重载的模块名」里挑出流程 key（flows.<key>.steps / flows.<key>.*）。"""
    out = set()
    for m in modules:
        parts = m.split(".")
        if parts[0] == "flows" and len(parts) >= 2:
            out.add(parts[1])
    return out & set(FLOW_REGISTRY)


def _defines(src: str, name: str) -> bool:
    """这段源码在顶层是否定义了 ``name``（函数/类/模块级赋值）。"""
    import ast

    try:
        tree = ast.parse(src.replace("\ufeff", ""))
    except SyntaxError:
        return False
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name == name:
                return True
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Name) and t.id == name for t in targets):
                return True
    return False


@router.post("/api/flow/save_code", dependencies=[Depends(reject_tenant_admin)])
async def flow_save_code(payload: dict) -> dict:
    """把编辑过的源码写回它所在的 .py 并热重载 —— 节点相关方法逐个保存。

    请求体：{type, step, lineno, end, code, file?, symbol?}
      - file：这个符号在哪个文件（app 相对路径，``/api/flow/symbols`` 原样给的）。
        不传沿用旧口径写 ``flows/<type>/steps.py``，老前端与既有测试不用改
      - symbol：这段区间应当定义的符号名（同上原样回传）。传了就双向校验：旧区间
        确实定义它、新代码也定义它 —— 「分别保存」时如果拿着过期的行号去保存别的
        符号，会把文件切坏，这里拦住
      - lineno/end：该符号在此文件里的起止行（含装饰器行），整段替换
    步骤：定位文件 → 占用检查（改公共函数时会被连带重载的不只这一个流程）→
    语法校验 → 区间与符号核对 → 按行号替换 → 先重载被改模块、再重载用它的人 →
    回绑 FLOW_REGISTRY。
    """
    type_ = payload.get("type")
    lineno = payload.get("lineno")
    end = payload.get("end")
    code = payload.get("code")
    symbol = payload.get("symbol")
    rel = payload.get("file") or f"flows/{type_}/steps.py"
    if not all(isinstance(x, (str, int)) for x in (type_, payload.get("step"), lineno, end)) \
            or not isinstance(code, str) or not isinstance(rel, str) \
            or (symbol is not None and not isinstance(symbol, str)):
        return fail_envelope("参数缺失或类型错误")
    if type_ not in FLOW_REGISTRY:
        return fail_envelope(f"找不到流程: {type_}")

    path = flow_symbols.editable_file(rel)
    module = flow_symbols.module_of_file(rel) if path else ""
    order = flow_symbols.reload_order(module) if module else []

    # 正在跑的流程不能换实现：worker 手里的 build_flow 是旧函数，热重载后
    # 断点续跑会「前半段旧代码 + 后半段新代码」，结果不可复现。改 common/ 里的
    # 公共函数时，跟着一起重载的还有别的流程，所以逐个流程查占用。
    # 占用检查排在文件校验之前：路径不合法（比如测试用的假流程没有对应文件）时，
    # 先给出「为什么现在不能改」这条更有用的信息。
    touched = (_flow_keys_of_modules(order) | {type_}) if module else {type_}
    busy_desc = []
    for t in sorted(touched):
        rows = [
            r for r in await task_repo.list_tasks(t, limit=200)
            if r.status in task_db.ACTIVE
        ]
        if rows:
            busy_desc.append(f"{t} 有 {len(rows)} 个（{rows[0].task_id} 等）")
    if busy_desc:
        return fail_envelope(
            "受这次改动影响的流程还在跑：" + "；".join(busy_desc) +
            "。请等它们结束后再保存代码")

    if path is None:
        return fail_envelope(
            f"只能保存 flows/ 或 common/ 下的业务步骤文件（收到 {rel}）")
    file = str(path)
    try:
        compile(code, file, "exec")
    except SyntaxError as e:
        return fail_envelope(f"语法错误（第 {e.lineno} 行）: {e.msg}")
    try:
        lines = Path(file).read_text(encoding="utf-8").split("\n")
        s = int(lineno) - 1
        e = int(end)
        if s < 0 or e > len(lines) or s >= e:
            return fail_envelope("行号越界，请刷新节点方法清单后重试")
        if symbol and not _defines("\n".join(lines[s:e]), symbol):
            return fail_envelope(
                f"第 {lineno}-{end} 行不是 {symbol} 的定义（行号多半已过期），"
                "请重新选中节点后再保存")
        if symbol and not _defines(code, symbol):
            return fail_envelope(f"新代码里没有定义 {symbol}，不能整段替换这个区间")
        lines[s:e] = code.split("\n")
        Path(file).write_text("\n".join(lines), encoding="utf-8")
    except Exception as e:
        return fail_envelope(f"写文件失败: {e}")
    try:
        for m in order:  # 依赖先刷，用它的人后刷：from x import name 才会拿到新函数
            mod_obj = sys.modules.get(m)
            if mod_obj is not None:
                importlib.reload(mod_obj)
        for t in touched:  # 步骤模块换了，装配函数是新的，注册表要回绑
            steps_mod = sys.modules.get(f"flows.{t}.steps")
            if steps_mod is not None and hasattr(steps_mod, "build_flow"):
                FLOW_REGISTRY[t]["build"] = steps_mod.build_flow
    except Exception as e:
        return fail_envelope(f"重载失败（文件已写入，需手动重启服务）: {e}")
    # 接口层这类不可编辑目录也 import 了它时，绑死的还是旧函数对象，只能重启兜底
    restart_needed = flow_symbols.consumers_of(module)["other"]
    return ok_envelope(
        {
            "ok": True,
            "file": file,
            "module": module,
            "reloaded": [m for m in order if m in sys.modules],
            "restart_needed": restart_needed,
        },
        valuetype="json",
    )


@router.post("/api/flow/rescan", dependencies=[Depends(reject_tenant_admin)])
async def flow_rescan() -> dict:
    """重扫 ``flows/`` 目录，把新增的流程补进注册表 —— 不用重启服务。

    为什么需要这一步：流程发现只在 import ``flows`` 时跑一次，而 Windows 上
    ``uvicorn.run`` 的 reload 是关的（开了会退化成带不动子进程的 SelectorEventLoop），
    于是「新加一个流程目录」和「重启服务」被绑死了。这个接口把发现动作单独露出来：
    点一下 = 跑一遍和启动时同一套 ``flows.discover_flows()``。

    和 save_code 的分工：这里只管**新流程进不来**，已有流程的实现一律不动
    （改代码请走 ``/api/flow/save_code``，那条路有占用检查与语法校验）。扫描本身
    只增不删、失败逐个隔离，所以正在跑的任务不受影响。

    返回 ``{added, kept, skipped, failed, total, flows}``：四个列表/字典是这次扫描
    的账，``flows`` 是扫完的最新清单，前端直接拿来刷下拉，不用再请求一次 list。
    """
    report = discover_flows()
    return ok_envelope(
        {**report, "total": len(FLOW_REGISTRY), "flows": list_flows()},
        valuetype="json",
    )
