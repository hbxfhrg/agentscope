"""flows —— 业务流程集合。

每个业务流程一个子目录（如 badge_qc/），目录 __init__.py 暴露 ``build_flow()``
即可被自动发现并登记；可选定义 ``FLOW_META = {"name", "description"}`` 提供展示信息。
新增流程无需改本文件，也无需改 API 层。

发现动作在 ``discover_flows()`` 里：import 本文件时跑一次（所以正常启动不用管），
服务已经跑着再新加流程目录时，调 ``POST /api/flow/rescan`` 补登记，不必重启。
"""
import importlib
import pkgutil

from .engine import Flow, FlowFailure, FlowSuspend, MockStore, StepResult, step

__all__ = [
    "Flow",
    "FlowFailure",
    "FlowSuspend",
    "MockStore",
    "StepResult",
    "step",
    "FLOW_REGISTRY",
    "discover_flows",
    "list_flows",
    "get_flow",
]

# 自动发现：扫描子目录，凡是暴露 build_flow() 的即登记为一个流程
FLOW_REGISTRY: dict = {}


def _register(name: str) -> tuple[str, str]:
    """导入 ``flows.<name>`` 并按 ``build_flow`` / ``FLOW_META`` 登记。

    返回 ``(状态, 错误信息)``，状态取 ``added`` / ``skipped``：
    ``skipped`` 是「这个子模块不是流程」（``engine.py``、公共 helper 都属这类），
    不是故障；导入本身炸掉才由调用方记成 ``failed``。
    """
    mod = importlib.import_module(f".{name}", __name__)
    build = getattr(mod, "build_flow", None)
    if not callable(build):
        return "skipped", ""
    meta = getattr(mod, "FLOW_META", {}) or {}
    FLOW_REGISTRY[name] = {
        "key": name,
        "name": meta.get("name", name),
        "description": meta.get("description", ""),
        "input": meta.get("input", "file"),  # 默认需要文件
        # 可选：运行台输入框那句提示。要吃文本的流程各家要贴的东西不一样（报警是 JSON
        # 报文、标签提取是整段对话），所以由流程自己说，前端不猜。
        "input_hint": meta.get("input_hint", ""),
        "api": meta.get("api", ""),  # 可选：同步调用接口地址（供前端展示）
        # 可选：对外结果声明（输出节点 + 字段白名单），见 :mod:`common.outward`。
        # 声明了它，回调体和直调回执只给这些字段；没声明的流程照旧给全部步骤正文。
        "output": meta.get("output") or {},
        # 可选：结果出口带不带用量那格（按条结算的口才声明），见 :mod:`common.outward`。
        "usage_outward": bool(meta.get("usage_outward")),
        # 不给看板入口的流程标 internal，两类：工具流程（提示词拆解）和本项目不接的业务
        # 流程（PIA 三条）。它们照样能被 worker 执行、照样进任务表 —— 这张卡片回答的是
        # 「拿这段数据跑哪条业务」，工具流程的输入是一份配置、不接的流程压根不该被点到，
        # 摆在旁边只会让人点开去找数据。
        "internal": bool(meta.get("internal")),
        "build": build,
    }
    return "added", ""


def discover_flows() -> dict:
    """扫一遍 flows/ 目录，把新出现的流程补进 ``FLOW_REGISTRY``。

    启动时 import 本文件会自动跑一次；之后新增流程目录不必重启服务，调
    ``/api/flow/rescan``（或前端「重扫流程目录」）再跑一次即可。

    三条规矩都为了「重扫不会把在跑的流程搞坏」：

    - **只增不删**：注册表里已有、这次目录里没了的 key 照样留着，正在跑它的
      worker 手里那份 ``build_flow`` 不会凭空消失；
    - **已有 key 不动**：不重新导入、不回绑实现。改代码走 ``/api/flow/save_code``
      的热重载，那条路有占用检查和语法校验，这里不越权；
    - **逐个隔离**：某个新目录的代码写炸了（语法错、缺依赖）只让它自己进
      ``failed``，其它流程照常登记 —— 一个半成品流程不该拖垮整个注册表。
      失败没被记进注册表，所以修好后点一次重扫就能补上。

    返回值是一次扫描的账：``added`` 新登记、``kept`` 本来就在、``skipped``
    不是流程的模块、``failed`` 导入失败（key → 错误信息）。
    """
    added: list[str] = []
    kept: list[str] = []
    skipped: list[str] = []
    failed: dict[str, str] = {}
    for m in pkgutil.iter_modules(__path__):
        if m.name.startswith("_"):
            continue
        if m.name in FLOW_REGISTRY:
            kept.append(m.name)
            continue
        try:
            state, _ = _register(m.name)
        except Exception as e:
            failed[m.name] = f"{type(e).__name__}: {e}"
            continue
        (added if state == "added" else skipped).append(m.name)
    return {"added": added, "kept": kept, "skipped": skipped, "failed": failed}


# 进程启动即扫一次（原行为：import flows 就能拿到全部流程）。
# 以前这里导入失败会直接把启动炸掉；现在逐个隔离、只打印，因为一个半成品流程
# 目录不该让整站起不来 —— 打印出来是为了让运维在控制台看见它没进来。
_boot = discover_flows()
if _boot["failed"]:
    print("[flows] 以下目录没扫成流程: "
          + "；".join(f"{k}（{v}）" for k, v in _boot["failed"].items()), flush=True)


def list_flows() -> list[dict]:
    """业务流程的清单（供前端下拉/卡片）。标了 ``internal`` 的流程不在这里。

    隐藏的流程照样能提交、照样进任务表（``/api/ai/tasks`` 查的是 ``FLOW_REGISTRY``，
    不是这份清单），只是不给它一个「跑数据」的入口 —— 隐藏的是入口，不是它跑过的账。
    """
    return [
        {
            "key": v["key"],
            "name": v["name"],
            "description": v["description"],
            "input": v["input"],
            "input_hint": v.get("input_hint", ""),
            "api": v.get("api", ""),
        }
        for v in FLOW_REGISTRY.values() if not v.get("internal")
    ]


def get_flow(key: str):
    """按 key 取 build_flow 工厂；未知 key 抛 404。"""
    if key not in FLOW_REGISTRY:
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail=f"未知流程: {key}")
    return FLOW_REGISTRY[key]["build"]
