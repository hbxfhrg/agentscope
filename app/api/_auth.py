"""内部 API 鉴权：一把全局密钥 + 每家租户自己的密钥，顺带把「谁调的」记下来。

约定
----
- 全局密钥来源：``flow_settings`` 表的 API_KEY，回落到环境变量 / .env；两处都没配
  视为「本地开发模式」，不带钥匙也放行（看板自己跑流程走的就是这条路）。
- 租户密钥（``common/tenants.py`` 发的 ``qk-`` 开头那把）走同一道依赖：命中租户表
  就放行，并把这一家的信息挂到 ``request.state.tenant`` 上。它是**独立凭证**，
  所以即使全局密钥没配、或和这把不一样，也照样能用。
- 携带方式二选一：``X-API-Key: <key>``（常规调用）/ ``?api_key=<key>``
  （EventSource 不能自定义请求头时的兜底）。
- 都不认识 -> 401；认出是租户但走了内部面 -> 403。

为什么要拦内部面
----------------
所有业务路由被同一个父路由包着（见 ``api/__init__.py``），租户密钥一旦在这道门被
放行，``/api/flow/config/*`` 那些编排台接口也就跟着能打了 —— 那是改判定口径、读
流程源码、起「贴一份提示词让大模型拆」这种花钱任务的面，属于我们自己的控制台。
所以认出租户之后还要按路径再挡一道。新增内部接口时前缀落在 ``_INTERNAL_PREFIXES``
里就自动被覆盖；确实要开放给租户的，别放进这几个前缀。
"""
import hmac

from fastapi import Header, HTTPException, Query, Request, status

#: 租户密钥不许走的前缀（编排台 / 后台 / 演示接口）。
_INTERNAL_PREFIXES = ("/api/flow", "/api/admin", "/api/demo")


def _expected_key() -> str | None:
    """期望的全局 API Key：设置中心（DB）> env > 无（= 不启用鉴权）。"""
    from common import settings

    return settings.get_secret("API_KEY") or None


async def verify_api_key(
    request: Request,
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    api_key: str | None = Query(default=None),
) -> None:
    from common import models, settings, tenants

    # TTL 缓存在这里兜住刷新：5 秒内不重复查表，页面上改了最迟 5 秒后开始生效。
    # 模型清单挂同一处：accepts_thinking_switch 是同步读缓存的，它自己不会查库，
    # 少了这个刷新点就会出现「清单里写了不认思考、接口进程还按前缀猜」。
    await settings.load()
    await models.load()
    provided = (x_api_key or api_key or "").strip()
    # 先按租户密钥认一次：认出来就把身份钉在 request.state 上，后面写任务归属用。
    # 顺序放在全局密钥之前 —— 全局密钥没配（开发模式）时，租户密钥仍然是有效凭证，
    # 否则「拿着客户钥匙却记不到归属」正好是这次要修的那件事。
    rec = await tenants.resolve(provided) if provided else None
    if rec is not None:
        _deny_internal(request, rec)
        request.state.tenant = rec
        return

    request.state.tenant = None
    # 认不出来的租户钥匙不许降级成「匿名开发模式」：停用的那把如果不拦，就会顺着
    # 下面 `not expected` 那条放行，等于换了一把作废凭证反而拿到内部面的访问权
    # （_deny_internal 只在认出租户时才拦）。
    if provided.startswith(tenants.KEY_PREFIX):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="这把租户钥匙已停用或不认识。",
        )
    expected = _expected_key()
    if not expected:  # 未配置 -> 开发模式放行
        return
    if not provided or not hmac.compare_digest(provided, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing API key.",
        )


def _deny_internal(request: Request, rec: dict) -> None:
    path = request.url.path
    for prefix in _INTERNAL_PREFIXES:
        if path == prefix or path.startswith(prefix + "/"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"租户密钥不能调用这个接口（{prefix} 是后台侧的控制台）。",
            )


def tenant_of(request: Request) -> dict | None:
    """当前请求解析出的租户；全局密钥 / 开发模式下是 ``None``。"""
    return getattr(request.state, "tenant", None)


def tenant_id_of(request: Request) -> str | None:
    """写进 ``flow_tasks.tenant_id`` 的那个值。只从鉴权结果来，不看请求体。"""
    rec = tenant_of(request)
    return rec["tenant_id"] if rec else None
