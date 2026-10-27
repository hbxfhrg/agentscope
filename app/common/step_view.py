# -*- coding: utf-8 -*-
"""步骤输出的读侧裁剪：接口和看板只拿预览，全文按需取。

为什么单独一层：写侧已经把每步正文存进 ``flow_task_steps``（trace 里不再带 data），
但前端一直在用 ``trace[i].data`` 画「步骤详情」面板。这一层负责在响应里把预览补回
``data`` 字段 —— 小结果（默认 4KB 以内）还原成原始结构，行为与改造前完全一致；
大正文给截断文本 + ``data_truncated``/``data_bytes``，想看全文再打
``GET /api/ai/tasks/{task_id}/steps/{step_name}``。

这样一次看板刷新传的是一列 ``preview``（KB 级），而不是把整份转写全文 × 每个订阅者
× 每 0.4 秒推一遍。
"""
import json
from typing import Any

from common import result_refs, task_repo

# 引擎写进步骤表的内部键（断点下标、决策等），不给前端看
_INTERNAL_PREFIX = "__"


async def summaries(task_id: str) -> dict[str, dict]:
    """``step_name -> 概览``，过滤掉引擎的内部键。"""
    rows = await task_repo.step_summaries(task_id)
    return {r["step"]: r for r in rows if not str(r["step"]).startswith(_INTERNAL_PREFIX)}


def unwrap(val: Any) -> Any:
    """步骤表里存的是 ``StepResult.to_dict()``，前端习惯直接看 ``data`` 那层。"""
    if isinstance(val, dict) and "data" in val and "ok" in val:
        return val["data"]
    return val


def display_value(summary: dict | None) -> tuple[Any, bool]:
    """返回 (给前端的 data, 是否被截断)。"""
    if not summary:
        return None, False
    preview = summary.get("preview")
    if summary.get("truncated"):
        return preview, True
    try:
        return unwrap(json.loads(preview)), False
    except Exception:
        return preview, False


def _decorate_one(item: dict, smap: dict[str, dict], *, with_data: bool = True) -> dict:
    out = dict(item)
    summary = smap.get(str(item.get("step") or ""))
    if summary is None:
        # 步骤行不在了（被保留策略清掉之类）：主表里那格只是个引用，标出来
        out["data"] = result_refs.mark_unavailable(out.get("data"))
    else:
        if with_data:
            value, truncated = display_value(summary)
            out["data"] = value
            out["data_truncated"] = truncated
        else:
            # 同一个响应里已经有一处带预览了（result / steps），trace 只报元信息，
            # 否则一份 4KB 预览要发两遍——9 步 × 150KB 的任务详情因此虚胖到 216KB。
            out.pop("data", None)
            out["data_truncated"] = bool(summary.get("truncated"))
        out["data_bytes"] = summary.get("bytes")
    if isinstance(item.get("group"), list):
        out["group"] = [_decorate_one(g, smap, with_data=with_data) for g in item["group"]]
    return out


def decorate_trace(trace: list | None, smap: dict[str, dict], *,
                   with_data: bool = True) -> list:
    """给 trace 的每个节点补回 ``data``（预览），并行组递归处理。

    ``with_data=False`` 只留 ``data_bytes``/``data_truncated``，给那些已经另带
    ``result`` 的响应（任务详情、终态帧）用。
    """
    return [_decorate_one(t, smap, with_data=with_data) for t in (trace or [])]


def decorate_items(items: list | None, smap: dict[str, dict], *,
                   with_data: bool = True) -> list:
    """后台步骤结果列表（``result.background``）用同一套规则。"""
    return [_decorate_one(t, smap, with_data=with_data) for t in (items or [])]


def result_view(smap: dict[str, dict]) -> dict[str, Any]:
    """用预览重建 ``result.steps`` 这种「步骤名 -> 输出」的结构。"""
    out: dict[str, Any] = {}
    for name, summary in smap.items():
        value, truncated = display_value(summary)
        out[name] = value
        if truncated:
            out[f"{name}__truncated"] = True
    return out
