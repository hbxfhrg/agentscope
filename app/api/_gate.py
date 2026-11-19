# -*- coding: utf-8 -*-
"""后台口令那道门的失败限流。

为什么要有
----------
11-19 那份渗透报告里，测试方对着 ``POST /api/admin/login`` 连打了 77 个候选口令，
服务端**一次惩罚都没有**（无延迟、无验证码、无锁定），第 77 个命中。口令本身是弱口令
那是人设的，但「可以无限次慢慢试」是我们这一侧的工程问题：只要试够次数，任何口令迟早中。

策略
----
按**来源 IP** 计失败：5 分钟窗口内 10 次失败 → 锁 15 分钟，回 400/429 带 ``Retry-After``。
成功一次就清零，避免自己人登进来还背着账。

两条要说清的边界
----------------
1. **计数在进程内存里**，多进程部署是每个进程各记一份（N 倍额度）。这里选内存而不是数据库：
   限流要的是「当场拦住」，不该为一次失败去写共享库、更不该让攻击者用写库来放大自己的成本。
   真要跨进程统一，等这台服务改多 worker 时再换 Redis，别提前上。
2. **来源 IP 取的是直连地址**，前面挂了反代就要改成读 ``X-Forwarded-For`` 的第一跳 ——
   但那个头是客户端可伪造的，只有当反代确实会覆盖它时才能信。这一版按直连地址算，
   并在 ``main.py`` 的反代讨论里挂着这条待办。
"""
from __future__ import annotations

import time

WINDOW_SECS = 300      # 失败计数窗口
FAIL_LIMIT = 10        # 窗口内允许的次数
LOCK_SECS = 900        # 超了锁多久

#: ip -> 失败时间戳（单调时钟），只留窗口内的
_failures: dict[str, list[float]] = {}
#: ip -> 解锁时刻（单调时钟）
_locked_until: dict[str, float] = {}


def client_ip(request) -> str:
    """直连来源地址；拿不到就按空串计（同一条兜底通道，不影响判定）。"""
    try:
        return str(request.client.host or "") if request.client else ""
    except Exception:  # noqa: BLE001 - 探不到来源就不计账，别把登录整条打挂
        return ""


def gate(ip: str) -> int:
    """还要等多秒才能再试；0 = 现在可以试。"""
    until = _locked_until.get(ip)
    if until is None:
        return 0
    left = until - time.monotonic()
    if left <= 0:
        _locked_until.pop(ip, None)
        _failures.pop(ip, None)
        return 0
    return int(left) + 1


def note_failure(ip: str) -> None:
    now = time.monotonic()
    stamps = [t for t in _failures.get(ip, []) if now - t < WINDOW_SECS]
    stamps.append(now)
    _failures[ip] = stamps
    if len(stamps) >= FAIL_LIMIT:
        _locked_until[ip] = now + LOCK_SECS
        _failures[ip] = []


def note_success(ip: str) -> None:
    _failures.pop(ip, None)
    _locked_until.pop(ip, None)


def reset() -> None:
    """测线用：把账清干净。"""
    _failures.clear()
    _locked_until.clear()
