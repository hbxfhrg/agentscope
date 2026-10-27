"""内部 API 鉴权：API Key 校验（env 注入，未配置则不启用）。

约定：
- 密钥来源：环境变量 API_KEY（本地开发放 .env，生产由平台注入）；
- 未配置 API_KEY 时视为"本地开发模式"，所有接口放行，不影响开发；
- 已配置时，所有挂载了本依赖的接口必须携带密钥，二选一：
    1. 请求头  X-API-Key: <key>      （常规调用）
    2. 查询参数 api_key=<key>        （EventSource/SSE 无法自定义请求头时的兜底）
- 校验失败返回 401。
"""
import hmac
import os

from fastapi import Header, HTTPException, Query, status


def _expected_key() -> str | None:
    """从环境读取期望的 API Key；未配置返回 None（= 不启用鉴权）。"""
    return (os.getenv("API_KEY") or "").strip() or None


async def verify_api_key(
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    api_key: str | None = Query(default=None),
) -> None:
    expected = _expected_key()
    if not expected:  # 未配置 -> 开发模式放行
        return
    provided = x_api_key or api_key
    if not provided or not hmac.compare_digest(str(provided), expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing API key.",
        )
