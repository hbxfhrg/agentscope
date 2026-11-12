# -*- coding: utf-8 -*-
"""对外结果：调用方只拿流程声明要的字段，诊断与中间步骤留在任务表里。

为什么单独一层
------------
``tag_extract`` 一次跑 17 步，收尾那步 14,305 字里只有 7,860 字是业务要的
（``detailed_extraction`` + ``summary_tags``），其余 6,379 字是 ``quality`` / ``meta``：
生效提示词指纹、每组每标签的 token 与模型档、程序动过哪儿的记账。那些是排障和算钱的
依据，该在步骤表里、该在编排台的「步骤全文」里，但不该跟着回调体和直调回执发给客户 ——
改造前回调把 17 步正文全量展开后发出去（实测这条任务 109,833 字节，其中
``receive_dialogue`` 单步就占 55,773），而客户要核的是那 21 项取值。

声明写在流程的 ``FLOW_META["output"]``：

    {"node": "assemble_result", "fields": ["detailed_extraction", "summary_tags"]}

``fields`` 可以省略，省略就是整个输出节点的正文。没声明 ``output`` 的流程按老形状给
（全部步骤全文）：``passenger_flow``、``badge_qc`` 这些入口各自的调用方认的就是
``result.steps.<步骤名>``，那几条要收口得逐条对过业务口径，不在这一刀里顺手改。
"""
from typing import Any

from common import result_refs, step_view


def declaration(flow_key: str) -> dict:
    """流程声明的对外输出；没声明给空 dict。"""
    from flows import FLOW_REGISTRY

    return (FLOW_REGISTRY.get(flow_key) or {}).get("output") or {}


def is_declared(flow_key: str) -> bool:
    return bool(declaration(flow_key).get("node"))


def _pick(node_data: Any, fields: Any) -> dict:
    if not isinstance(node_data, dict):
        return {}
    if not fields:
        return dict(node_data)
    return {k: node_data[k] for k in fields if k in node_data}


def from_ctx(flow_key: str, ctx: dict) -> dict:
    """同步直调那条路：引擎返回的 ctx 里每步输出已经在内存，不用回表。"""
    d = declaration(flow_key)
    if not d.get("node"):
        return {k: v for k, v in ctx.items() if not str(k).startswith("_")}
    return _pick(ctx.get(d["node"]), d.get("fields"))


async def public_result(task) -> dict:
    """任务行的对外结果。``task`` 是 ``task_repo`` 的行（要 ``task_id``/``flow_type``/``result``）。"""
    flow_key = getattr(task, "flow_type", "") or ""
    d = declaration(flow_key)
    if not d.get("node"):
        return await result_refs.expand(task.result or {}, task.task_id)
    return _pick(await _node_data(task, d["node"]), d.get("fields"))


async def _node_data(task, node: str) -> Any:
    """输出节点的正文：主表那格是引用就回步骤表取，内联值直接用。

    主表里没有这个键说明这一步没落库（内存版 store、或正文被保留策略清掉、或那次跑的
    代码里还没这个节点）—— 取不着就给 ``None``，对外是一份空结果，比凭空造字段好。
    """
    steps = (task.result or {}).get("steps")
    value = steps.get(node) if isinstance(steps, dict) else None
    if value is not None:
        return await result_refs.step_value(value, task.task_id)
    from common import flow_store

    try:
        stored = await flow_store.get_store().get(task.task_id, node)
    except KeyError:
        return None
    return step_view.unwrap(stored)
