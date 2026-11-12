# -*- coding: utf-8 -*-
"""大正文在 ``flow_tasks.result`` 里只留引用，取用时按步回表。

「DB 当真相」把每步正文放进了 ``flow_task_steps``（一步一行、gzip、带预览），但
``flow_tasks.result`` 仍然把 ``_pick_result`` 从 ctx 里摘出来的全部步骤输出原样塞了
一份。实测一个 9 步 × 150KB 的任务：``result`` 列 1.35 MB，终态那条 UPDATE 绑定参数
2.64 MB（JSON 列默认 ``ensure_ascii=True``，中文按 \\u 转义发出去要膨胀近一倍），
占改造后单任务写库量的 87%。主表是租约心跳、sweeper 扫描、列表与详情都要碰的热表，
让 1.35 MB 的正文躺在每一行上是白交的保护费。

这里的规则很窄：**小结果照旧内联**（默认 8 KB 以内，``FLOW_RESULT_INLINE_MAX`` 可调），
只有大正文换成引用 —— 常见的小 JSON 输出行为完全不变。全文回表取（
:meth:`common.flow_store.FlowStore.get` → ``StepResult.to_dict()`` → ``data`` 层），
和 ``result`` 内联时读到的形状一致。

引用化只是存储上的事，读侧要全文随时能回表：``flow_runner`` 的 ctx 照旧用
:func:`expand` 展开全部步骤；回调体改由 :mod:`common.outward` 按流程声明只取输出节点
那一步（没声明的流程就是 ``expand`` 那份，一个字节没变）。接口详情/看板走的是
``step_view`` 的预览，本来就不读这一列。
"""
import json
import os
from typing import Any

# 引用标记的键名；下划线前缀避开与业务输出字段撞名
REF_KEY = "__ref"


def inline_max() -> int:
    """内联阈值（序列化后的 UTF-8 字节数）。<=0 表示禁用引用化，全部内联。

    走设置中心：页面上调这个值就等于在「主表行大小」和「回调/引擎要不要多打一次库展开」
    之间挪砝码，0 是把引用化整个关掉（回到 #12 之前的行为，排障时好用）。
    """
    from common import settings

    return settings.get_int("FLOW_RESULT_INLINE_MAX")


def is_ref(val: Any) -> bool:
    return isinstance(val, dict) and val.get(REF_KEY)


def mark_unavailable(val: Any) -> Any:
    """引用回不了表（步骤行已被清理保留策略清掉、或本来就没落库）时的读侧说法。"""
    return {**val, "unavailable": True} if is_ref(val) else val


def fallback_steps(steps: Any) -> dict:
    """``result["steps"]`` 直接当响应用的兜底：非引用原样，引用标注不可用。"""
    if not isinstance(steps, dict):
        return {}
    return {k: mark_unavailable(v) for k, v in steps.items()}


def _size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, default=str).encode("utf-8"))


def inline_or_ref(name: str, value: Any) -> Any:
    """小结果原样内联，大结果只留「哪一步、多大、什么类型」。"""
    if inline_max() <= 0 or is_ref(value):
        return value
    size = _size(value)
    if size <= inline_max():
        return value
    return {REF_KEY: name, "data_bytes": size}


def demote_item(item: Any, key: str = "step") -> Any:
    """后台步骤结果条目（``{"step":…, "data":…}``）里同样只摘 ``data``。"""
    if not isinstance(item, dict) or item.get("data") is None:
        return item
    out = dict(item)
    out["data"] = inline_or_ref(str(item.get(key) or ""), out["data"])
    return out


async def expand(result: Any, task_id: str) -> Any:
    """把引用换回全文。取不到（步骤被清理、任务本来就没写进步骤表）就原样留着标记。"""
    if not isinstance(result, dict):
        return result
    limit = inline_max()
    out = dict(result)
    steps = out.get("steps")
    if isinstance(steps, dict):
        out["steps"] = {
            k: (await _resolve(v, task_id) if (is_ref(v) and limit > 0) else v)
            for k, v in steps.items()
        }
    bg = out.get("background")
    if isinstance(bg, list):
        out["background"] = [
            ({**it, "data": await _resolve(it["data"], task_id)}
             if (limit > 0 and isinstance(it, dict) and is_ref(it.get("data"))) else it)
            for it in bg
        ]
    return out


async def step_value(val: Any, task_id: str) -> Any:
    """引用就回表取全文、内联值原样给。

    :func:`expand` 一次展开全部步骤，而对外结果只要输出节点那一步 —— 逐键取用比先把
    17 步正文全捞进内存再扔掉 16 步省。
    """
    return await _resolve(val, task_id) if is_ref(val) else val


async def _resolve(val: Any, task_id: str) -> Any:
    if not is_ref(val):
        return val
    from common import flow_store, step_view

    name = str(val[REF_KEY])
    try:
        stored = await flow_store.get_store().get(task_id, name)
    except KeyError:
        return mark_unavailable(val)
    if isinstance(stored, dict) and "data" in stored and "ok" in stored:
        return stored["data"]
    return step_view.unwrap(stored)
