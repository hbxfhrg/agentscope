# -*- coding: utf-8 -*-
"""按家算的调用频率闸门 —— 除登录那道门之外，全平台唯一的一道限流。

为什么现在要加
--------------
12-03 那次盘点对上的账：``/api/ai/recognize``、``/api/ai/intent``、``/api/ai/regions``、
``/api/upload`` 四条对外口**一条限流都没有**，而跑流程的 worker 池默认并发只有 3。
于是「一家把池子占满」只需要一家写错一个循环：请求全排队、别家的报警一起变慢、
模型账单按排队的条数继续烧。客户口径是峰值 QPS 150，那不是「想限到 150」，而是
「峰值会到 150」——所以默认阈值一律放在峰值之上，它挡的是失控，不是业务量。

口径
----
- **按家算**（``request.state.tenant``）：一把 ``qk-`` 钥匙算一家；没认出租户的那一路
  （全局钥匙、开发直通）合用 ``platform`` 这一个桶，不给它开后门。
- **两个桶**：接口一/候选区域/上传件走「后台那一路」的桶（人在点，量级是每分钟几十次），
  接口二走「量产」的桶（客户峰值 9000 次/分，默认放在 12000）。
- **失败形状照业务失败那一路**：HTTP 仍是 200、信封五键、``code=RATE_LIMITED``、
  句子里带上「多少秒后再推」。不新开 429 状态码 —— 同步口早在 11 月就定成「失败也是 200
  + 信封」，为一格限流改状态码等于让宏视所有按状态码分支的客户端多写一条路。

两条要说清的边界（与 :mod:`api._gate` 同一套取舍）
--------------------------------------------------
1. **计数在进程内存里**，多进程/多实例部署是每个进程各记一份（N 倍额度）。选内存不选库：
   限流要的是当场拦住，不该为一次拒绝去写共享库、更不该让攻击者拿写库放大自己的成本。
   要跨实例统一，等真上多实例再说，别提前引 Redis。
2. **窗口是 60 秒滑动**，不是自然分钟：按自然分钟会在整点处放行两倍流量（59 分打满 +
   0 分再打满），滑动窗口没这个缝。
"""
from __future__ import annotations

import time
from collections import deque
from typing import Any, Deque, Optional

from fastapi import Request

from common import error_codes as ec

#: 一个窗口多长（秒）。阈值那一格按「每分钟」写，换算只在这一处。
WINDOW_SECS = 60.0

#: 桶名 → 设置中心里那一格。加一条业务口时在这里挂桶，不要在调用点写数字。
BUCKETS = {
    "config": "RATE_LIMIT_CONFIG_PER_MIN",
    "recognize": "RATE_LIMIT_RECOGNIZE_PER_MIN",
}

#: (租户, 桶) -> 窗口内的请求时刻（单调时钟）
_stamps: dict[tuple[str, str], Deque[float]] = {}


def reset() -> None:
    """清空计数（测线与后台排障用：改完阈值想看效果，不必等窗口滚过去）。"""
    _stamps.clear()


def limit_for(bucket: str) -> int:
    """这一桶每分钟允许多少次。``0`` = 这一桶不限（设置中心里填 0 就是明确关掉）。"""
    from common import settings

    key = BUCKETS.get(bucket)
    if not key:
        raise KeyError(f"没有这个限流桶: {bucket}")
    return int(settings.get_int(key))


def _who(request: Request) -> str:
    """这一条算在谁头上。认不出租户（全局钥匙/开发直通）时全平台合用一个桶名。"""
    tenant = getattr(getattr(request, "state", None), "tenant", None) or {}
    return str(tenant.get("tenant_id") or tenant.get("id") or "platform")


def wait_secs(bucket: str, who: str, *, now: float | None = None) -> tuple[int, int]:
    """看一眼要不要拦：返回 ``(还要等几秒, 本窗口的额度)``，``0`` = 现在可以放行。

    只读不记账 —— 给「先看一眼」和测试用；真正放行由 :func:`admit` 落一笔。
    """
    limit = limit_for(bucket)
    if limit <= 0:
        return 0, limit
    now = time.monotonic() if now is None else now
    hits = _stamps.get((who, bucket))
    if not hits:
        return 0, limit
    while hits and now - hits[0] >= WINDOW_SECS:
        hits.popleft()
    if len(hits) < limit:
        return 0, limit
    return max(1, int(WINDOW_SECS - (now - hits[0])) + 1), limit


def admit(bucket: str, who: str) -> tuple[int, int]:
    """放行并记一笔；该拦就只返回等待秒数、不落这笔账。"""
    wait, limit = wait_secs(bucket, who)
    if wait:
        return wait, limit
    _stamps.setdefault((who, bucket), deque()).append(time.monotonic())
    return 0, limit


def _wants_english(request: Request, body: Any) -> bool:
    """这一句该中文还是英文说：与 400 那一路同一把尺子（``lang`` 优先，其次原话文字）。"""
    from api import _errors

    return _errors._wants_english(body if isinstance(body, dict) else None)


def guard(request: Request, bucket: str, body: Any = None) -> Optional[dict]:
    """每条对外口的第一句：该拦就回一个失败信封（调用方直接 ``return`` 它），否则回 ``None``。

    写在处理函数**第一行**而不是做成依赖：依赖跑在 body 校验之前，那时连 ``lang`` 都还没
    解析出来，句子该用哪种文字说就没法判 —— 而这一句和 400 那句是同一条要求。
    """
    wait, limit = admit(bucket, _who(request))
    if not wait:
        return None
    if _wants_english(request, body):
        text = (f"Rate limit reached: at most {limit} requests per minute for this account. "
                f"Please retry in about {wait} seconds. This is our own admission control, "
                f"not a model failure - nothing was computed and nothing was billed.")
    else:
        text = (f"这家账号每分钟最多 {limit} 次，这一分钟已经用完，请约 {wait} 秒后再推。"
                f"这一条是本服务自己挡的，不是模型故障：这次没跑、也没计费。")
    return ec.fail_envelope(f"{ec.RATE_LIMITED}: {text}", "json",
                            {"limit_per_min": limit, "retry_after": wait})
