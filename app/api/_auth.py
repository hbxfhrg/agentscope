"""内部 API 鉴权：API Key 校验（设置中心 > env，未配置则不启用）。

约定：
- 密钥来源：``flow_settings`` 表里的 API_KEY，回落到环境变量 / .env 的 API_KEY；
- 两处都没配 -> 视为「本地开发模式」，所有接口放行；
- 配了的话，所有挂载了本依赖的接口必须携带密钥，二选一：
    1. 请求头  X-API-Key: <key>      （常规调用）
    2. 查询参数 api_key=<key>        （EventSource/SSE 无法自定义请求头时的兜底）
- 校验失败返回 401。

密钥走 DB 覆盖意味着「页面改完立即生效」，也包括改错立即全体 401 —— 所以设置页对
API_KEY 只写不读、且改完必须在同一页里给出「当前生效值指纹」，避免肉眼比对。
"""
import hmac

from fastapi import Header, HTTPException, Query, status


def _expected_key() -> str | None:
    """期望的 API Key：设置中心（DB）> env > 无（= 不启用鉴权）。"""
    from common import settings

    return settings.get_secret("API_KEY") or None


async def verify_api_key(
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    api_key: str | None = Query(default=None),
) -> None:
    from common import settings

    # TTL 缓存在这里兜住刷新：5 秒内不重复查表，页面上改了最迟 5 秒后开始生效
    await settings.load()
    expected = _expected_key()
    if not expected:  # 未配置 -> 开发模式放行
        return
    provided = x_api_key or api_key
    if not provided or not hmac.compare_digest(str(provided), expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing API key.",
        )
