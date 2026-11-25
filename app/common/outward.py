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

声明在 ``FLOW_META["output"]`` 之外还有一个开关 ``usage_outward``：置了它的流程，三个出口
另外带一格 ``usage``（任务行的 token 总账，见 :func:`usage_of`）。这一格不在 ``fields``
白名单里，因为它不是业务判定，是给对方对账用的计量读数 —— 和 ``elapsed_ms`` 同一层。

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


#: 用量对外的四格键名，和 ``flow_tasks.usage_*`` 四列、门户「消耗」那一格同一套叫法：
#: 同一个数出现两种拼法，对账的人就要先猜哪一份是真的。
USAGE_KEYS = (
    ("tokens_prompt", "usage_prompt_tokens"),
    ("tokens_completion", "usage_completion_tokens"),
    ("tokens_cached", "usage_cached_tokens"),
    ("llm_calls", "usage_calls"),
)


def usage_of(row: Any) -> dict:
    """任务行上的 token 总账 → 对外的 ``usage``。

    读列而不是读步骤正文里的桶：正文只有那一步自己的账，重投的每一遍、Schema 回灌的每一遍，
    只有在列上（worker 收尾按遍累加，见 ``task_repo._usage_updates``）
    才汇齐 —— 而「这一条报警烧了多少」要的正是齐的那一份。

    用 ``getattr`` 兜 0：测试与内部构造的行对象常常没有这几列，而这几列落地之前的历史行
    本来就是 0 —— 少一格账比整条回调发不出去好。四格全 0 有两种意思（没打模型 / 老数据），
    对账方按 ``task_id`` 拿单条任务详情对，这里不替他们猜是哪种。
    """
    return {key: int(getattr(row, col, 0) or 0) for key, col in USAGE_KEYS}


def is_declared(flow_key: str) -> bool:
    return bool(declaration(flow_key).get("node"))


def wants_usage(flow_key: str) -> bool:
    """这一条流程的结果要不要带用量：只有按条跟对方结算的那几口在 ``FLOW_META`` 里声明。

    不默认打开：回调体是通用的，别的流程（配置链路、标签提取、演示流程）没有对账诉求，
    在通用出口上多塞一格就是替所有调用方改了契约。
    """
    from flows import FLOW_REGISTRY

    return bool((FLOW_REGISTRY.get(flow_key) or {}).get("usage_outward"))


def _pick(node_data: Any, fields: Any) -> dict:
    if not isinstance(node_data, dict):
        return {}
    if not fields:
        return dict(node_data)
    return {k: node_data[k] for k in fields if k in node_data}


def _sent(flow_key: str, data: dict) -> dict:
    """按流程声明决定要不要做出口文本清洗，然后把这份「要发出去的东西」交回。

    开关写在 ``FLOW_META["output"]`` 里而不是无条件执行：``[[…]]`` 这个形状在 PIA 那两条
    流程里是**合法的去标识写法**（那边有保险箱、能还原），在通用出口上无脑替换会把人家的
    契约字段改坏。目前只有 ``alarm_recognize`` 声明这个开关 —— 告警链路没有保险箱，
    模型抄来的占位符还原不了，只能在发出去之前去掉。接口一那一路不经过这一层
    （响应体在 ``api/intent.py`` 里拼），它自己在 ``_ok`` 那道关上洗。
    """
    if not declaration(flow_key).get("clean_placeholders"):
        return data
    from common import alarm_core as core

    return core.scrub_outward(data)


def from_ctx(flow_key: str, ctx: dict) -> dict:
    """同步直调那条路：引擎返回的 ctx 里每步输出已经在内存，不用回表。"""
    d = declaration(flow_key)
    if not d.get("node"):
        return {k: v for k, v in ctx.items() if not str(k).startswith("_")}
    return _sent(flow_key, _pick(ctx.get(d["node"]), d.get("fields")))


async def public_result(task) -> dict:
    """任务行的对外结果。``task`` 是 ``task_repo`` 的行（要 ``task_id``/``flow_type``/``result``）。"""
    flow_key = getattr(task, "flow_type", "") or ""
    d = declaration(flow_key)
    if not d.get("node"):
        return await result_refs.expand(task.result or {}, task.task_id)
    return _sent(flow_key, _pick(await _node_data(task, d["node"]), d.get("fields")))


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
