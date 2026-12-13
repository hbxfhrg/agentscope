"""内部 API 鉴权：一把全局密钥 + 每家租户自己的密钥，顺带把「谁调的」记下来。

约定
----
- 全局密钥来源：``flow_settings`` 表的 API_KEY，回落到环境变量 / .env；两处都没配
  视为「本地开发模式」，不带钥匙也放行（看板自己跑流程走的就是这条路）。
- 租户密钥（``common/tenants.py`` 发的 ``qk-`` 开头那把）走同一道依赖：命中租户表
  就放行，并把这一家的信息挂到 ``request.state.tenant`` 上。它是**独立凭证**，
  所以即使全局密钥没配、或和这把不一样，也照样能用。
- 后台会话（``common/admin_sessions.py``：浏览器放 HttpOnly cookie，脚本放
  ``X-Admin-Token``）也是这一道门的合法凭证。这一条是给「换台电脑就登不进来」补的：
  配了 API_KEY 的部署里，浏览器不该先被要求粘一把只存在于本机 localStorage 的密钥 ——
  登录换来的会话就够，第二道门验的还是同一串。
  11-21 起登录是「登录名 + 密码」（账号在 ``common/admin_accounts.py`` 的
  ``flow_login_accounts``，超管和租户管理员同一张表），会话带着角色与归属。11-22 起
  **租户角色的会话在任何口前都被换算成 ``request.state.tenant``**（登录类那三条除外，
  那时还没有归属可推）：门户因此不再需要人粘 ``qk-`` 钥匙，业务面 ``/api/ai/*`` 的按家
  过滤与任务归属也一起吃这一个值。换算不了的那一年是条实测到的跨家读 —— 见
  ``verify_api_key`` 里那段注释。
- 功能位（``common/tenant_features.py``）：一家能用控制台的哪几格，存在
  ``flow_tenants.capabilities`` 上，收权在 :func:`require_feature`。**只约束人的会话，
  不约束 ``qk-`` 钥匙** —— 钥匙那一路是已经写进对接文档、在客户生产代码里跑着的机器调用。
- 携带方式二选一：``X-API-Key: <key>``（常规调用）/ ``?api_key=<key>``
  （EventSource 不能自定义请求头时的兜底）。
- ``/api/admin/login``、``/api/admin/session``、``/api/admin/logout`` 不受全局密钥约束：
  走到这三条时手上还没有任何凭证可带，硬要钥匙等于把门锁在钥匙里面。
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
import re

from fastapi import Header, HTTPException, Query, Request, status

from common import admin_sessions

#: 租户密钥不许走的前缀（编排台 / 后台 / 演示接口）。
_INTERNAL_PREFIXES = ("/api/flow", "/api/admin", "/api/demo")

#: 任务口里那几条**排障面**：路径带任务号，前缀判据盖不住，所以单列一条正则。
#: 为什么和 `/api/ai/tasks/{id}`、`/result` 分开：那两条回的是这一家自己的任务状态与
#: 契约结果，本来就该他们读；这三条回的是**我方流程的内部步骤名**（`understand`、
#: `awaiting`…）、逐步事件流和 worker 运行时（内网主机名、DB 驱动、并发计数）。
#: 一旦写进对客文档就成了契约：以后改一个步骤名、挪一个 worker 节点，都变成破坏兼容。
#: 编排台照用不误 —— 它走的是超管会话，不是 `qk-` 钥匙（见 web/src/api.js 那两处调用）。
_INTERNAL_PATHS = re.compile(r"^/api/ai/(runtime|tasks/[^/]+/(steps|events|stream)(/.*)?)$")

#: 登录类入口：进来时手上只有口令，还没有任何凭证，所以这道门要先放过它们。
_LOGIN_PATHS = ("/api/admin/login", "/api/admin/session", "/api/admin/logout")


def _anon_allowed() -> bool:
    """没配全局密钥时，匿名调用放不放行（判据见 :func:`verify_api_key` 那一处）。"""
    import os

    from common import db_config
    if os.getenv("AUTH_ALLOW_NO_KEY", "").strip().lower() in ("1", "true", "yes"):
        return True
    return db_config.backend_name() != "mysql"


def _same_key(provided: str, expected: str) -> bool:
    """定长比较，两边先转字节。

    ``hmac.compare_digest`` 收 ``str`` 时只接受 ASCII，任一侧含非 ASCII 就抛
    ``TypeError`` —— 而这一串是**每个请求**都要过的门，所以入口密钥只要被填成带中文的
    值（手输时误粘、或谁把密钥改成了中文名），整个服务就变成每请求 500，而不是「这把
    钥匙不对、回 401」。encode 之后非 ASCII 只是不相等，走原来那条 401。
    """
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def _expected_key() -> str | None:
    """期望的全局 API Key：设置中心（DB）> env > 无（= 不启用鉴权）。"""
    from common import settings

    return settings.get_secret("API_KEY") or None


def _pin_tenant(request: Request, rec: dict, source: str) -> None:
    """把「这一家」同时钉到 ``request.state`` 和设置中心的作用域上。

    后半句是这次加的：区域识别、提示词解析这些口在**请求里**直接打模型，读的是
    ``settings.get_secret/get_str`` —— 它们没有 tenant_id 参数可传（调用点在十几处）。
    不绑就有两种错法：拿平台的钥匙花了本家的钱，或本家改了档位而这一路仍吃平台值。
    worker 那一侧同一个动作在 ``_run_task`` 里做（任务行的 ``tenant_id``）。
    """
    from common import settings

    request.state.tenant = rec
    request.state.tenant_source = source
    settings.open_tenant_scope(rec.get("tenant_id"))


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
        _pin_tenant(request, rec, "key")
        return

    request.state.tenant = None
    request.state.tenant_source = ""
    # 认不出来的租户钥匙不许降级成「匿名开发模式」：停用的那把如果不拦，就会顺着
    # 下面 `not expected` 那条放行，等于换了一把作废凭证反而拿到内部面的访问权
    # （_deny_internal 只在认出租户时才拦）。
    if provided.startswith(tenants.KEY_PREFIX):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="这把租户钥匙已停用或不认识。",
        )
    expected = _expected_key()
    # 后台会话：浏览器每个请求都自动带 cookie，这里认它，前端就不必再持有一把密钥。
    # 判定放在全局密钥之前 —— 配了 API_KEY 的部署里，登录过的后台照样要能用。
    session = await admin_sessions.verify_request(request)
    if session is not None:
        # cookie 是浏览器会自动带的，跨站页面也借得到；所以写类方法必须同源，否则
        # 某个恶意页面点一下，就等于以登录状态改了配置、起了花钱任务。
        if (admin_sessions.came_from_cookie(request)
                and request.method.upper() in admin_sessions.UNSAFE_METHODS
                and not admin_sessions.same_origin(request)):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="后台会话 cookie 不接受跨站写请求（Origin 对不上）。",
            )
        # 租户管理员登进来之后，「这一家」的身份要从会话行推出来，和 ``qk-`` 钥匙同一个值。
        # 11-22 之前这段只管 ``/api/tenant`` 前缀，于是留下一条实测到的跨家读：门户那面按
        # 会话钉死了，业务面（``/api/ai/tasks``、``/api/ai/tasks/{id}``）读的是
        # ``tenant_of(request)`` —— 那时它还是空，所以租户账号能列出**所有家**的任务，
        # 拿着列出来的 task_id 再读详情、结果和步骤正文也不拦。同一件事还有第二半：那面
        # 提交的任务 ``tenant_id`` 落 NULL，全混进「后台/未登记」那一档，这家的账少了这一笔。
        # 现在除登录类那三个口（还没登进来时本来就没有归属可推）之外一律推导出来。
        if session.get("role") == "tenant":
            if request.url.path in _LOGIN_PATHS:
                return
            rec = await tenants.get(session.get("tenant_id") or "")
            if rec is None or str(rec.get("status") or "") not in ("", "enabled", "active"):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="这个登录账号所属的租户已停用或查不到，先不放开（找对接人确认状态）。")
            _pin_tenant(request, rec, "session")
        return
    if not expected:
        # 12-13 R4-10：原来「没配钥匙 = 本地开发模式」是谁都不拦 —— 生产上漏配一次，
        # 整套业务口就变成公开面。判据改成看存储：连的是 MySQL（部署那套）就不放行；
        # 本机 sqlite 自测照旧放行；`AUTH_ALLOW_NO_KEY=1` 是给压测/联调的显式逃生口。
        if _anon_allowed():
            return
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="服务端没配全局密钥（设置中心 API_KEY 或 .env），生产环境不接受匿名调用。")
    if request.url.path in _LOGIN_PATHS:
        return
    if not provided or not _same_key(provided, expected):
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
    if _INTERNAL_PATHS.match(path):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="这一格是我方排障用的内部步骤/事件/运行时信息，不在对接契约里；"
                   "要读自己家的任务请用 /api/ai/tasks（列表）、"
                   "/api/ai/tasks/{task_id}（状态）和 /api/ai/tasks/{task_id}/result（结果）。",
        )


def tenant_of(request: Request) -> dict | None:
    """当前请求解析出的租户；全局密钥 / 开发模式下是 ``None``。"""
    return getattr(request.state, "tenant", None)


def tenant_id_of(request: Request) -> str | None:
    """写进 ``flow_tasks.tenant_id`` 的那个值。只从鉴权结果来，不看请求体。"""
    rec = tenant_of(request)
    return rec["tenant_id"] if rec else None


async def require_superadmin(request: Request) -> None:
    """超管专属的一道门：租户管理员登进来也只是一家，这些接口管的是整台机器。

    403 而不是 401：他已经登录了，「没登录」那句会把他送回登录页反复登；要说清的是
    「你登进来了，但这一屏不属于这个角色」。
    只在前端藏菜单不算收权 —— 直接敲 ``#/settings`` 或 curl 这些接口照样打得到，
    所以判定必须落在服务端这一层。
    """
    rec = await admin_sessions.verify_request(request)
    if rec is None:
        raise HTTPException(
            status_code=401,
            detail="需要后台登录（先 POST /api/admin/login 用登录名和密码换会话）")
    if (rec.get("role") or "admin") != "admin":
        raise HTTPException(
            status_code=403,
            detail="这一屏是超级管理员范围（配置项、租户与密钥、模型清单、保留窗口清理、"
                   "健康检查、会话管理、超管登录账号）；租户管理员请只看任务与用量")


async def reject_tenant_admin(request: Request) -> None:
    """只读接口的收权：不要求登录，但**拒绝租户会话**。

    为什么不复用上面那个：这几个口原本的设计就是「只读，所以不要 ``X-Admin-Token``」——
    ``scripts/restart.ps1`` 靠 ``/api/admin/health`` 的 ``code.stamp`` 判重启成功，
    要求登录等于把那条自动化和所有运维探针一起改坏。所以这里只加一条：
    带着租户管理员会话来 → 403；没会话（只有全局 API Key）→ 照旧放行。
    """
    rec = await admin_sessions.verify_request(request)
    if rec is not None and (rec.get("role") or "admin") != "admin":
        raise HTTPException(
            status_code=403,
            detail="这些只读数字是整台机器的（配置项、租户清单、模型清单、保留窗口、"
                   "健康检查）；租户管理员请只看任务与用量")


async def require_identified(request: Request) -> None:
    """「必须带着真凭证来」的一道门：不给开发模式的匿名直通用。

    为什么单开一条（11-26 渗透报告第 4/5 条）
    ---------------------------------------
    上传件按系统级共享设计：file_id 是 uuid4、没有列文件的口，所以「拿到 id」本身就算授权，
    这一条不改。要改的是**id 可以从哪来**：``verify_api_key`` 在没配 ``API_KEY`` 的部署上
    是放行的（``/api/upload/{id}`` 那个口今天谁都能读，实测就是这样），而配了的那半边走的
    是「全局密钥」而不是「登录态」—— 一把装在服务器环境变量里的钥匙，泄漏面比一次登录大得多，
    却比一次登录更持久。上传件读的是客户材料，不该由这两种匿名形态敞开。

    认哪三种凭证：后台会话（超管/租户登录都算，过期算没带）、租户 ``qk-`` 钥匙（父路由已经
    认过，落在 ``request.state`` 上）、全局 ``API_KEY``（要真配了且对得上）。
    都不带 → 401。开发模式（没配全局钥匙又不带别的）从「放行」变成「401」，这是本条的目的。
    """
    if getattr(request.state, "tenant_source", "") in ("key", "session"):
        return
    if await admin_sessions.verify_request(request) is not None:
        return
    provided = (request.headers.get("x-api-key")
                or request.query_params.get("api_key") or "").strip()
    expected = _expected_key()
    if provided and expected and _same_key(provided, expected):
        return
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="取件/上传要带凭证（后台登录后浏览器自动带的会话 cookie、租户 qk- 钥匙，"
               "或服务端配了全局密钥时的 X-API-Key）；这台服务没配密钥时不再匿名放行这一条。")


def require_feature(key: str):
    """按**功能位**收权的一道门：这一格有没有开放给这一家。

    只管人不管机器
    --------------
    只有「租户登录会话」受这一格约束。``qk-`` 钥匙不受 —— 那是已经写进对接文档、
    在他们生产代码里跑着的机器调用，拿一个「控制台界面给不给看」的开关去拦它，
    等于我们这边勾一下就把客户的线上打挂。超管会话和没配归属的开发模式同样直接放行。

    为什么不能只靠前端不画那一格菜单
    --------------------------------
    和 ``require_superadmin`` 一个理由：直接敲 ``#/sim`` 或者 curl 那五个口照样打得到。
    而这一格背后是真花钱的模型调用（``intent`` 一次 + 视觉一次），漏一次就是一次额度。
    """
    from common import tenant_features

    async def _dep(request: Request) -> None:
        if getattr(request.state, "tenant_source", "") != "session":
            return
        rec = tenant_of(request) or {}
        if tenant_features.has(rec.get("capabilities", ""), key):
            return
        spec = tenant_features.FEATURES.get(key) or {}
        raise HTTPException(
            status_code=403,
            detail=f"「{spec.get('label', key)}」这一格还没对「{rec.get('name', '这一家')}」"
                   f"开放 —— 需要我方在「设置 → 租户与密钥」里勾上这一位。")
    return _dep
