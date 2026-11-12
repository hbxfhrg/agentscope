# -*- coding: utf-8 -*-
"""出站回调投递（outbox 模式）。

为什么用 outbox 而不是「跑完直接 POST」
--------------------------------------
跑完直接发有三个老问题：进程在发送前崩了就永久丢通知；发送失败会把一个已经
成功的业务结果连带标记成失败；没有投递记录，第三方说「我没收到」时无从查起。
这里把「投递」做成独立状态机，挂在 ``flow_tasks`` 的 ``callback_*`` 列上：

    任务到终态 -> callback_status=pending -> 投递协程扫描 -> 2xx 则 succeeded
                                                      \\-> 非 2xx 指数退避重投
                                     次数用尽 -> failed（**任务状态不变**）

关键取舍：**投递失败绝不回滚任务状态**。业务结果已经落库了，回调只是通知通道；
两者耦合会让一次网络抖动毁掉一个跑了几分钟的流程。

签名：``X-Task-Signature = hex(hmac_sha256(secret, f"{timestamp}.{body}"))``，
配合 ``X-Task-Timestamp`` 让接收方能验签 + 防重放。未配 secret 时不签名（开发态），
只警告一次。
"""
import asyncio
import hashlib
import hmac
import json
import os
import time
from datetime import datetime
from typing import Any

import httpx

from common import error_codes, outward, task_repo

_warned_no_secret = False


def _int_env(name: str, default: int) -> int:
    from common import settings

    if name in settings.SPEC:
        return settings.get_int(name)
    try:
        return int(os.getenv(name, "") or default)
    except ValueError:
        return default


def callback_backoff() -> tuple[int, ...]:
    """退避表走设置中心（DB > env > 默认），非法值由 settings.get_ints 兜回默认。"""
    from common import settings

    return settings.get_ints("CALLBACK_RETRY_BACKOFF")


def _secret(name: str) -> str:
    """密钥类配置：DB 覆盖 env。没配置就返回空串，调用方按「不签名」处理。"""
    from common import settings

    return settings.get_secret(name)


def build_payload(task, result: Any = None) -> dict[str, Any]:
    """回调体：只带第三方判断结果所需的最小信息。

    ``result`` 由调用方传入 :func:`common.outward.public_result` 算好的那份 ——
    声明了 ``FLOW_META["output"]`` 的流程只给业务要的字段（``tag_extract`` 就是
    ``detailed_extraction`` + ``summary_tags``），没声明的照旧给全部步骤全文。
    不传则退回 ``result`` 列里存的原样，方便单测直接构造行。
    """

    def _iso(v: datetime | None) -> str | None:
        if v is None:
            return None
        return v.isoformat(timespec="seconds") + "Z"

    code, detail = error_codes.split(task.error)
    return {
        "task_id": task.task_id,
        "flow_type": task.flow_type,
        "biz_key": task.biz_key,
        "session_id": task.session_id,
        "status": task.status,
        "result": task.result if result is None else result,
        # error 只留可读原因，CODE 前缀搬到下面这一格：任务表里只有 error 一个字符串列，
        # 所以内部仍写「CODE: 原因」，到这里才拆。摘不出码就是 null —— 业务性失败
        # （需求超出能力边界）本就没有码，宏视按 null 走业务兜底、按码走 §5.4.4.5 的异常兜底。
        "error": detail,
        "code": code,
        "attempt": task.attempt,
        "created_at": _iso(task.created_at),
        "finished_at": _iso(task.finished_at),
    }


def sign(secret: str, timestamp: str, body: str) -> str:
    return hmac.new(
        secret.encode("utf-8"),
        f"{timestamp}.{body}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


async def deliver(task, *, client: httpx.AsyncClient | None = None) -> tuple[bool, int | None, str | None]:
    """投递一次。返回 ``(是否成功, HTTP 状态码, 错误信息)``。2xx 记成功。"""
    global _warned_no_secret

    payload = build_payload(task, result=await outward.public_result(task))
    body = json.dumps(payload, ensure_ascii=False, default=str)
    headers = {"Content-Type": "application/json; charset=utf-8"}
    secret = _secret("CALLBACK_SIGN_SECRET")
    if secret:
        ts = str(int(time.time()))
        headers["X-Task-Timestamp"] = ts
        headers["X-Task-Signature"] = sign(secret, ts, body)
    elif not _warned_no_secret:
        print("[callback] 未配置 CALLBACK_SIGN_SECRET，回调不签名（生产请配置）", flush=True)
        _warned_no_secret = True
    headers["X-Task-Id"] = task.task_id
    headers["X-Task-Status"] = task.status or ""

    own_client = client is None
    timeout = _int_env("CALLBACK_TIMEOUT", 10)
    try:
        cli = client or httpx.AsyncClient(timeout=timeout)
        resp = await cli.post(task.callback_url, content=body.encode("utf-8"), headers=headers)
        code = resp.status_code
        ok = 200 <= code < 300
        return ok, code, None if ok else f"HTTP {code}: {resp.text[:200]}"
    except Exception as e:
        return False, None, f"{type(e).__name__}: {e}"
    finally:
        if own_client:
            await cli.aclose()


class CallbackDispatcher:
    """轮询 callback_status=pending 的行并投递。与 worker 池完全独立。"""

    def __init__(
        self,
        *,
        interval: float | None = None,
        batch: int | None = None,
        max_attempts: int | None = None,
    ) -> None:
        self.interval = interval if interval is not None else float(
            os.getenv("CALLBACK_POLL_INTERVAL") or 2.0
        )
        self.batch = batch or _int_env("CALLBACK_BATCH", 20)
        # 显式传参（单测/特殊部署）就固定；否则每轮现读，页面上改完不用重启投递器
        self._max_attempts = max_attempts
        self.delivered = 0
        self.failed = 0
        self._task: asyncio.Task | None = None
        self._client: httpx.AsyncClient | None = None

    @property
    def max_attempts(self) -> int:
        return self._max_attempts or _int_env("CALLBACK_MAX_ATTEMPTS", 5)

    async def start(self) -> None:
        if self._task is None:
            self._client = httpx.AsyncClient(timeout=_int_env("CALLBACK_TIMEOUT", 10))
            self._task = asyncio.create_task(self._run(), name="callback-dispatcher")
            print(f"[callback] 投递器启动，最多 {self.max_attempts} 次尝试", flush=True)

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _run(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # pragma: no cover
                print(f"[callback] 投递轮异常: {e}", flush=True)
            await asyncio.sleep(self.interval)

    async def tick(self) -> int:
        """跑一轮投递，返回处理条数。单独拆出来便于测试直接驱动。"""
        due = await task_repo.load_callback_due(self.batch)
        for task in due:
            ok, code, err = await deliver(task, client=self._client)
            attempts = int(task.callback_attempts or 0) + 1
            delay = callback_backoff()[min(attempts, len(callback_backoff())) - 1]
            await task_repo.mark_callback_sent(
                task.task_id,
                ok=ok,
                code=code,
                error=err,
                attempts=attempts,
                max_attempts=self.max_attempts,
                next_delay=delay,
            )
            if ok:
                self.delivered += 1
            elif attempts >= self.max_attempts:
                self.failed += 1
                print(
                    f"[callback] 任务 {task.task_id} 回调 {attempts} 次仍失败，"
                    f"已标记 failed（任务状态不受影响）: {err}",
                    flush=True,
                )
        return len(due)
