# -*- coding: utf-8 -*-
"""出站回调投递（outbox 模式）。

为什么用 outbox 而不是「跑完直接 POST」
--------------------------------------
跑完直接发有三个老问题：进程在发送前崩了就永久丢通知；发送失败会把一个已经
成功的业务结果连带标记成失败；没有投递记录，第三方说「我没收到」时无从查起。
这里把「投递」做成独立状态机，挂在 ``flow_tasks`` 的 ``callback_*`` 列上：

    任务到终态 -> callback_status=pending -> 投递协程抢占成 sending -> 2xx 则 succeeded
                                                              \\-> 非 2xx 指数退避重投
                                     次数用尽 -> failed（**任务状态不变**）

抢占那一手（``task_repo.claim_callback_batch``）是为多实例准备的：只按 ``pending`` 读，
两台机器各跑一个投递器就会把同一行各发一遍。占住后进程被杀，租约到期自动回到待发。

关键取舍：**投递失败绝不回滚任务状态**。业务结果已经落库了，回调只是通知通道；
两者耦合会让一次网络抖动毁掉一个跑了几分钟的流程。

签名：``X-Task-Signature = hex(hmac_sha256(secret, f"{timestamp}.{body}"))``，时间戳走
``X-Task-Timestamp``（Unix 秒）。未配 secret 时不签名（开发态），只警告一次。

接收侧按这三条核一条回调（口径由我方定，写在这里和对外文档各一份，改的时候两处一起改）：

- **时间戳容差 ±300 秒**：超过就拒。签名里带着时间戳，不给容差等于不防重放 ——
  一条旧回调可以被无限次重发，而幂等在识别侧是永久命中的，重发不会多烧一次模型，
  只会让宏视自己把同一条结果弹第二遍。300 秒的余量是按最坏投递算的：单次超时 10 秒
  + 退避表里 60 秒那一档，加时钟漂移仍宽裕；再短就会在正常重试下误杀。
- **验签原文是「``{timestamp}.{body}``」**：body 用收到字节原样参与计算，不要先解析
  JSON 再重新序列化（键序、空格、非 ASCII 转义一变，签名就对不上）。
- **换密钥不用停机**：把新密钥给我们，你们在窗口期内两个密钥都试一遍验签，任一命中即
  通过；我们这边一次性切到新密钥。

其余四个键（``flow_type`` / ``biz_key`` / ``session_id`` / ``attempt``）11-16 起不再随回调
发出：它们是内部诊断，落在任务行里，编排台和 ``GET /api/ai/tasks/{task_id}`` 照样能看。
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

from common import error_codes, outbound, outward, sanitize, task_repo

_warned_no_secret = False

#: 出站投递的身份标识，与对客稿 §7.3 那一份请求头逐字一致。
USER_AGENT = "zhiliu-callback/1.0"


def _int_env(name: str, default: int) -> int:
    from common import settings

    if name in settings.SPEC:
        return settings.get_int(name)
    try:
        return int(os.getenv(name, "") or default)
    except ValueError:
        return default


def _float_setting(name: str, default: float) -> float:
    from common import settings

    if name in settings.SPEC:
        return settings.get_float(name)
    try:
        return float(os.getenv(name, "") or default)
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

    外层只有这五组：任务号、状态、结果、失败原因（``error`` + ``code``）、起止时间；
    按条结算的流程多一组 ``usage``（这一次任务真烧掉的 token，见 :func:`common.outward.usage_of`）。
    对账靠 ``task_id``（同时也在 ``X-Task-Id`` 头里）；``biz_key`` 就是调用方自己给的那个
    业务键、``session_id`` 是我们内部的会话列、``attempt`` 是第几次投递尝试，三样都在任务行
    里查得到，发出去只让每一家接收方多解析三格它本来不需要读的东西 —— 而 ``attempt`` 一旦
    被当成业务语义，重投一次就变成「两条不同的结果」。
    """

    def _iso(v: datetime | None) -> str | None:
        if v is None:
            return None
        return v.isoformat(timespec="seconds") + "Z"

    code, detail = error_codes.split_for_outward(task.error)
    # 网关请求号从句子搬到独立一格（宏视 11-30：出错要拿 request_id 去网关侧查这次调用）。
    # 没有号就连这格都不给 —— 连接失败、超时这类根本没有，硬塞 null 等于让对方分支一个
    # 不存在的查询。
    detail, rid = error_codes.request_id_of(detail)
    # 回调体的 ``code`` 和接口信封同一张表、同一句判据：``SUCCESS`` 之外都按码兜底。
    # 跑成功时 ``error`` 列是空的，摘不出码，那不等于「没结果」，所以给 SUCCESS；
    # 失败却摘不出码 = 有条路没按表归类，兜给 PROVIDER_ERROR（对方的动作本来就是
    # 「看服务状态、恢复后重推」），留着 null 让对方拿空值当分支条件才是真没法接。
    if code is None:
        code = (error_codes.SUCCESS if task.status == task_repo.SUCCEEDED
                else error_codes.PROVIDER_ERROR)
    payload = {
        "task_id": task.task_id,
        "status": task.status,
        "result": task.result if result is None else result,
        # error 只留可读原因，CODE 前缀搬到下面这一格：任务表里只有 error 一列，
        # 所以内部仍写「CODE: 原因」，到这里才拆。两格恒在：跑成功时
        # ``error`` 是 null、``code`` 是 SUCCESS，接收方按值分支，不用先问「这个键
        # 有没有」，也不会把「没码」和「没出错」看成同一件事。
        "error": detail,
        "code": code,
        "created_at": _iso(task.created_at),
        "finished_at": _iso(task.finished_at),
    }
    if rid:
        payload["request_id"] = rid
    # 按条结算的流程（``FLOW_META["usage_outward"]``）另外带一格 token 总账，宏视拿它
    # 对账。不在这里默认打开：这一份是所有流程共用的出口，多塞一格等于替没提这个诉求的
    # 调用方改契约 —— 上一轮刚把 ``attempt`` 那四格内部诊断收回去，道理是同一句。
    if outward.wants_usage(getattr(task, "flow_type", "") or ""):
        payload["usage"] = outward.usage_of(task)
    return payload


def sign(secret: str, timestamp: str, body: str) -> str:
    return hmac.new(
        secret.encode("utf-8"),
        f"{timestamp}.{body}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


async def deliver(task, *, client: httpx.AsyncClient | None = None) -> tuple[bool, int | None, str | None]:
    """投递一次。返回 ``(是否成功, HTTP 状态码, 错误信息)``。2xx 记成功。"""
    global _warned_no_secret

    # 出站闸：这一格地址是调用方给的，投递器从我方这台云上机器发出去 —— 元数据端点和同 VPC
    # 的内网服务都在射程里。拦在**发之前**，不是发失败之后：一次 POST 到 100.100.100.200
    # 就已经把请求（含签名头和这份报警正文）交到那个端点手上了。
    blocked = await outbound.check(task.callback_url or "")
    if blocked:
        return False, None, f"回调地址不投：{blocked}"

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
    # 对客那份《回调验签密钥与方法》里列了这个头，代码没发就是文档多写了一格。
    # 显式覆盖：httpx 默认发的是 python-httpx/x.y，对方按前缀过滤会把我们的投递当脚本扫掉。
    headers["User-Agent"] = USER_AGENT

    own_client = client is None
    # 这一格按**每次投递**现读，且显式带进 post：投递器那个共用 client 是起进程时建的，
    # 那时吃的是平台值、也没绑任何一家 —— 只建 client 时传 timeout，页面上这一格永远无效。
    timeout = _int_env("CALLBACK_TIMEOUT", 10)
    try:
        cli = client or httpx.AsyncClient(timeout=timeout)
        resp = await cli.post(task.callback_url, content=body.encode("utf-8"),
                              headers=headers, timeout=timeout)
        code = resp.status_code
        ok = 200 <= code < 300
        # 对方回的那 200 字要遮再过手：宏视接收端的报错常常把收到的 body 原样吐回来，
        # 而那个 body 里就是我们这条报警的 summary / rationale —— 它接下来既进 stdout，
        # 也进 callback_last_error 那一列（P1「日志脱敏」要挡的就是这一条径）。
        return ok, code, None if ok else sanitize.text(f"HTTP {code}: {resp.text[:200]}")
    except Exception as e:
        # httpx 的异常 str 里带着完整的请求地址：回调地址是宏视给的，上面可能挂着他们
        # 自己的鉴权参数。
        return False, None, sanitize.text(f"{type(e).__name__}: {e}")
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
        # 走设置中心而不是 os.getenv：页面上这一格写了值，投递器重启就该吃它，
        # 否则「配置项」里那一格对投递器无效。hot=False —— 只在起进程时定一次。
        self.interval = interval if interval is not None else _float_setting(
            "CALLBACK_POLL_INTERVAL", 2.0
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
                print(sanitize.text(f"[callback] 投递轮异常: {e}"), flush=True)
            await asyncio.sleep(self.interval)

    async def tick(self) -> int:
        """跑一轮投递，返回处理条数。单独拆出来便于测试直接驱动。"""
        from common import settings

        # 先抢再投：只 ``load_callback_due`` 的话，两条投递径同时读到同一批 pending 行
        # 就会各发一遍，宏视收到两条一样的结果。租约按「三次投递都还没回」给下限，
        # 免得正常慢一点就被别人重抢。
        lease = max(3 * _int_env("CALLBACK_TIMEOUT", 10), 60)
        due = await task_repo.claim_callback_batch(self.batch, lease_secs=lease)
        for task in due:
            # 投的是哪一家，就先把自己算成哪一家：签名密钥、超时、退避表、重试上限这四格
            # 全在下面的调用里现读作用域，不在这儿绑就等于「租户参数页摆了格子、投递器不吃」。
            # 密钥那格吃错最贵 —— 对方拿我们发过去的那把验签，第一条就对不上。
            token = settings.open_tenant_scope(getattr(task, "tenant_id", None))
            try:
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
            finally:
                settings.reset_tenant_scope(token)
        return len(due)
