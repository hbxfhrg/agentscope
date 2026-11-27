# -*- coding: utf-8 -*-
"""后台口令那道门的失败限流。

为什么要有
----------
11-19 那份渗透报告里，测试方对着 ``POST /api/admin/login`` 连打了 77 个候选口令，
服务端**一次惩罚都没有**（无延迟、无验证码、无锁定），第 77 个命中。口令本身是弱口令
那是人设的，但「可以无限次慢慢试」是我们这一侧的工程问题：只要试够次数，任何口令迟早中。

策略（11-26 报告第 2 条之后改成两把键）
----------------------------------------
- **账号级**：同一个来源 IP 试同一个登录名，5 分钟窗口内 10 次失败 → 锁这个账号 15 分钟。
  对着一个名字慢慢试还是十次就锁，这条和上一版一样。
- **IP 级**：只在出现**不同登录名**时计数（默认 4 个名字），到点锁整个来源 IP。
  上一版是「任何失败都算在 IP 头上」，于是测试方那 22 次换名把整个来源段锁死，
  连正确口令都进不来 —— 对管理员是 DoS，而它并不比账号级多挡住任何一次爆破。
  散号撞库（一个口令试一堆名字）由 IP 级负责；单个账号的口令由账号级负责。
- 登录成功只清这一个账号的账（含它的名字），同 IP 其它账号继续背着。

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
FAIL_LIMIT = 10        # 同一登录名在窗口内允许的失败次数
NAME_LIMIT = 4         # 同一来源 IP 在窗口内允许的「不同登录名」个数
LOCK_SECS = 900        # 超了锁多久

#: (ip, 登录名) -> 失败时间戳（单调时钟），只留窗口内的
_failures: dict[tuple[str, str], list[float]] = {}
#: (ip, 登录名) -> 解锁时刻
_locked_account: dict[tuple[str, str], float] = {}
#: ip -> 解锁时刻（散号撞库触发的整段锁）
_locked_ip: dict[str, float] = {}
#: ip -> (窗口内试过的登录名, 这个名字第一次被试的时刻)
_seen_names: dict[str, dict[str, float]] = {}


def client_ip(request) -> str:
    """直连来源地址；拿不到就按空串计（同一条兜底通道，不影响判定）。"""
    try:
        return str(request.client.host or "") if request.client else ""
    except Exception:  # noqa: BLE001 - 探不到来源就不计账，别把登录整条打挂
        return ""


def _expired(stamps: list[float] | None, now: float) -> list[float]:
    return [t for t in (stamps or ()) if now - t < WINDOW_SECS]


def _left(until: float | None, now: float) -> int:
    if until is None:
        return 0
    if until <= now:
        return 0
    return int(until - now) + 1


def gate(ip: str, username: str = "") -> int:
    """还要等多秒才能再试；0 = 现在可以试。整段锁与账号锁取更长的那个。"""
    now = time.monotonic()
    ip_wait = _left(_locked_ip.get(ip), now)
    acct_wait = _left(_locked_account.get((ip, username)), now) if username else 0
    return max(ip_wait, acct_wait)


def _sweep(now: float) -> None:
    """账本自己也要封顶：换名的攻击每试一个新名字就留一个键，不清会把内存吃掉。
    只在键多了之后走一遍（窗口内的事件本来就少，每次请求全表扫不划算）。
    """
    if len(_failures) <= 512 and len(_seen_names) <= 512:
        return

    for key in [k for k, v in _failures.items() if not _expired(v, now)]:
        _failures.pop(key, None)
    for key in [k for k, v in _locked_account.items() if v <= now]:
        _locked_account.pop(key, None)
    for ip in [i for i, v in _locked_ip.items() if v <= now]:
        _locked_ip.pop(ip, None)
    for ip in list(_seen_names):
        fresh = {n: ts for n, ts in _seen_names[ip].items() if now - ts < WINDOW_SECS}
        if fresh:
            _seen_names[ip] = fresh
        else:
            _seen_names.pop(ip, None)


def note_failure(ip: str, username: str = "") -> None:
    now = time.monotonic()
    _sweep(now)
    name = (username or "").strip()
    if not name:
        # 没给登录名（老调用方/异常路径）时无处归属，退回按 IP 计一次。
        stamps = _expired(_failures.get((ip, "")), now)
        stamps.append(now)
        _failures[(ip, "")] = stamps
        if len(stamps) >= FAIL_LIMIT:
            _locked_ip[ip] = now + LOCK_SECS
            _failures[(ip, "")] = []
            _seen_names.pop(ip, None)
        return

    seen = _seen_names.setdefault(ip, {})
    if name not in seen:
        seen[name] = now
        if len(seen) >= NAME_LIMIT:
            _locked_ip[ip] = now + LOCK_SECS
            _seen_names.pop(ip, None)

    key = (ip, name)
    stamps = _expired(_failures.get(key), now)
    stamps.append(now)
    _failures[key] = stamps
    if len(stamps) >= FAIL_LIMIT:
        _locked_account[key] = now + LOCK_SECS
        _failures[key] = []


def note_success(ip: str, username: str = "") -> None:
    """登成一次只清这一个账号的账：同 IP 另一些名字还在观察期，不该跟着翻篇。"""
    name = (username or "").strip()
    _failures.pop((ip, name), None)
    _locked_account.pop((ip, name), None)
    _failures.pop((ip, ""), None)
    if name and (ip in _seen_names):
        _seen_names[ip].pop(name, None)


def reset() -> None:
    """测线用：把账清干净。"""
    _failures.clear()
    _locked_account.clear()
    _locked_ip.clear()
    _seen_names.clear()
