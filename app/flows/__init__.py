"""flows —— 业务流程集合。

每个业务流程一个子目录（如 badge_qc/），目录 __init__.py 暴露 ``build_flow()``
即可被自动发现并登记；可选定义 ``FLOW_META = {"name", "description"}`` 提供展示信息。
新增流程无需改本文件，也无需改 API 层。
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
    "list_flows",
    "get_flow",
]

# 自动发现：扫描子目录，凡是暴露 build_flow() 的即登记为一个流程
FLOW_REGISTRY: dict = {}
for _m in pkgutil.iter_modules(__path__):
    if _m.name.startswith("_"):
        continue
    _mod = importlib.import_module(f".{_m.name}", __name__)
    _build = getattr(_mod, "build_flow", None)
    if callable(_build):
        _meta = getattr(_mod, "FLOW_META", {}) or {}
        FLOW_REGISTRY[_m.name] = {
            "key": _m.name,
            "name": _meta.get("name", _m.name),
            "description": _meta.get("description", ""),
            "input": _meta.get("input", "file"),  # 默认需要文件
            "api": _meta.get("api", ""),  # 可选：同步调用接口地址（供前端展示）
            "build": _build,
        }


def list_flows() -> list[dict]:
    """所有已注册流程的清单（供前端下拉选择）。"""
    return [
        {
            "key": v["key"],
            "name": v["name"],
            "description": v["description"],
            "input": v["input"],
            "api": v.get("api", ""),
        }
        for v in FLOW_REGISTRY.values()
    ]


def get_flow(key: str):
    """按 key 取 build_flow 工厂；未知 key 抛 404。"""
    if key not in FLOW_REGISTRY:
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail=f"未知流程: {key}")
    return FLOW_REGISTRY[key]["build"]
