"""同进程回打受理接口的那只手。

这里不许出现任何业务判断：只有一个 ``attach``（拿主服务那个 app 对象）和一个
``call_json``（发一次请求、把非 2xx 折算成异常）。钥匙是谁、能不能进、任务归哪家，
全在 :mod:`api._auth` 和 :mod:`api.tasks` 那两头算 —— 壳里再算一遍就会和线上那份漂。
"""
from typing import Any

import httpx

#: 自调用的假基址。ASGITransport 只看 path，不真去连这个地址；留成回环是因为
#: 内网 IP / 域名之类的 Host 会撞上门禁白名单（见 :func:`mcp_server.build_mcp_app`）。
_SELF_BASE = "http://127.0.0.1"

#: 单次自调用的默认超时。受理接口那边 ``wait_secs`` 最长 120 秒，同步语义的那几次
#: 调用由工具自己放大这一格（见 :mod:`mcp_server.tools`）。
_DEFAULT_TIMEOUT = 30.0

_app: Any = None


def attach(app: Any) -> None:
    """挂上主服务的应用对象（``main.app``）；测试挂一个只带业务路由的小 app。"""
    global _app
    _app = app


def attached() -> bool:
    return _app is not None


async def call_json(method: str, path: str, *, json_body: dict | None = None,
                    api_key: str = "", timeout: float = _DEFAULT_TIMEOUT) -> dict:
    """打一次自家接口，回那份 JSON。

    ``api_key`` 是调用方带进 MCP 的那把钥匙，原样转成 ``X-API-Key``：不带（空串）就走
    匿名那条约，全局密钥没配时等于开发模式，配了则被 :mod:`api._auth` 拒在门外 ——
    判的不是这里。

    非 2xx 一律抛 :class:`SelfCallError`，把状态码和对方给的 ``detail`` 一起带出去：
    Agent 那边要看得见「404 任务不存在」和「401 钥匙不对」是两件事，糊成一句
    「调用失败」就只能让人去翻日志。
    """
    if _app is None:
        raise SelfCallError(0, "MCP 层还没挂上主服务（main.py 里没调用 attach）")
    transport = httpx.ASGITransport(app=_app)
    headers = {"X-API-Key": api_key} if api_key else {}
    async with httpx.AsyncClient(transport=transport, base_url=_SELF_BASE,
                                 timeout=timeout) as client:
        resp = await client.request(method, path, json=json_body, headers=headers)
    try:
        body = resp.json()
    except Exception:
        body = {"raw": resp.text[:500]}
    if resp.status_code >= 400:
        raise SelfCallError(resp.status_code, _detail_of(body))
    if not isinstance(body, dict):
        raise SelfCallError(resp.status_code, f"接口回的不是对象：{body!r}"[:200])
    # 全工程那一份信封（``common/result.py``）：200 也可能是 ``ok=False`` —— 流程自己
    # 判成失败时就是这么发的。只按状态码判成功，Agent 会拿到一个没有 data 的空对象。
    if "ok" in body:
        if not body["ok"]:
            raise SelfCallError(resp.status_code, _detail_of(body) or "流程执行失败")
        data = body.get("data")
        return data if isinstance(data, dict) else {"data": data}
    return body


class SelfCallError(RuntimeError):
    """受理接口回的 4xx/5xx。``status`` + ``detail`` 原样带给工具那层。"""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"HTTP {status}：{detail}")
        self.status = status
        self.detail = detail


def _detail_of(body: dict) -> str:
    """FastAPI 的错误体是 ``{"detail": ...}``，我们的成功体是 ``{"code":0,...}``。

    两边都认一遍：402 那种自定义码会把原因写在 ``message`` 里而不是 ``detail``，
    只取 ``detail`` 就变成「调用失败：null」。
    """
    for key in ("detail", "message", "error"):
        val = body.get(key)
        if isinstance(val, str) and val:
            return val
        if isinstance(val, dict):
            inner = val.get("msg") or val.get("message")
            if inner:
                return f"{inner}"
    return str(body)[:300]
