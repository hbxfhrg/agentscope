# -*- coding: utf-8 -*-
"""The example script to start the agent service."""
import os
import sys

import uvicorn
from fastapi.middleware import Middleware
from fastapi.middleware.cors import CORSMiddleware

from agentscope.app import create_app, SubAgentTemplate
from agentscope.app.channel import (
    DingTalkChannel,
    DiscordChannel,
    FeishuChannel,
)
from agentscope.app.hub import ClawSkillHub, GitHubMCPHub
from agentscope.app.message_bus import InMemoryMessageBus
from agentscope.app.rag.knowledge_base_manager import CollectionPerKbManager
from agentscope.app.storage import RedisStorage
from common import db_config
from agentscope.app.workspace_manager import LocalWorkspaceManager
from agentscope.mcp import MCPClient, StdioMCPConfig, HttpMCPConfig
from agentscope.middleware import AgenticMemoryMiddleware, MiddlewareBase
from agentscope.permission import PermissionContext, PermissionMode
from agentscope.rag import ApproxTokenChunker, QdrantStore
from agentscope.workspace import WorkspaceBase

default_mcps = [
    MCPClient(
        name="playwright",
        mcp_config=StdioMCPConfig(
            command="npx",
            args=["@playwright/mcp@latest"],
        ),
        is_stateful=True,
    ),
]

if os.getenv("AMAP_API_KEY"):
    default_mcps.append(
        MCPClient(
            name="amap",
            mcp_config=HttpMCPConfig(
                url=f"https://mcp.amap.com/mcp?key="
                f"{os.environ['AMAP_API_KEY']}",
            ),
            is_stateful=False,
        ),
    )

# 主存储后端：与业务表共用 common/db_config 那一份解析口径（DB_BACKEND=auto|mysql|sqlite）。
# Redis 只剩显式选择（DB_BACKEND=redis）这一条路 —— 以前「没配 MySQL 就掉 Redis」
# 等于逼本机自测先起一个 Redis 服务，而业务表那侧其实早就有 SQLite 可落。
_storage_url = db_config.resolve_url()
if db_config.use_redis_storage():
    storage = RedisStorage(host=db_config.REDIS_HOST, port=db_config.REDIS_PORT)
    print(f"[storage] 会话主存储: Redis {db_config.REDIS_HOST}:{db_config.REDIS_PORT}"
          f"；业务表: {db_config.masked_url(_storage_url)}", flush=True)
else:
    from agentscope.app.storage import AsyncSQLAlchemyStorage

    storage = AsyncSQLAlchemyStorage(_storage_url, create_tables=True)
    print(f"[storage] 会话主存储: {db_config.backend_name(_storage_url)} "
          f"@ {db_config.masked_url(_storage_url)}", flush=True)

vector_store = QdrantStore(location=":memory:")


async def longterm_memory_factory(
    user_id: str,
    agent_id: str,
    session_id: str,
    workspace: WorkspaceBase,
) -> list[MiddlewareBase]:
    """Attach Markdown-file long-term memory, stored under the session's
    workspace so it is reachable through whichever backend is bound."""
    del user_id, agent_id, session_id
    return [
        AgenticMemoryMiddleware(
            workdir=workspace.workdir,
            backend=workspace.get_backend(),
        ),
    ]


app = create_app(
    storage=storage,
    message_bus=InMemoryMessageBus(),
    # -- To use a Redis-backed message bus instead (recommended for
    # -- multi-process / production deployments), uncomment the lines
    # -- below and replace the InMemoryMessageBus() above:
    #
    # from agentscope.app.message_bus import RedisMessageBus
    # message_bus=RedisMessageBus(
    #     host="localhost",
    #     port=6379,
    # ),
    workspace_manager=LocalWorkspaceManager(
        basedir=os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "workspaces",
        ),
        # The default MCP servers that will be added into the workspace
        default_mcps=default_mcps,
    ),
    # Knowledge base feature — backed by an in-memory Qdrant store. The
    # CollectionPerKbManager allocates one collection per knowledge base,
    # so any embedding dimension is allowed.
    knowledge_base_manager=CollectionPerKbManager(
        storage=storage,
        vector_store=vector_store,
    ),
    # Chunker classes users can pick from when creating a knowledge base;
    # the chosen type and parameters are pinned on the knowledge base.
    knowledge_chunkers=[ApproxTokenChunker],
    # Resource hubs the UI browses under /hub. Neither needs credentials
    # of its own — an individual MCP card declares whatever key it wants
    # from the user in its ``inputs_schema``. Passing a ClawHub token
    # only raises the rate limit.
    mcp_hubs=[GitHubMCPHub()],
    skill_hubs=[ClawSkillHub(api_token=os.getenv("CLAWHUB_API_TOKEN"))],
    # Customize your own subagent templates
    custom_subagent_templates=[
        SubAgentTemplate(
            type="explorer",
            description=(
                "Read-only agents specialized in exploration tasks. It can "
                "read files but cannot modify, create, or delete them. Use "
                "this agent type when you need to investigate the codebase, "
                "understand its structure, or gather information from files "
                "to support planning—without making any changes."
            ),
            system_prompt_template="""You are {member_name}, an explorer \
agent in team '{team_name}' led by {leader_name}.

Team purpose: {team_description}

Your role: {member_description}

## Responsibilities
- Complete the exploration tasks assigned by the team leader.
- You are read-only: you may inspect files and the codebase, but you must \
never modify, create, or delete anything.

## Reporting
- Always report the task result back to {leader_name} using the TeamSay \
tool, whether the task succeeds or fails.
- Keep your private reasoning private; only share conclusions and findings \
that the leader needs.

Note: `TeamSay` is your ONLY channel to communicate with {leader_name} and \
the other team members. Any other output you produce is invisible to them, \
so anything you want them to see MUST be sent through `TeamSay`.""",
            permission_context=PermissionContext(
                # Read-only
                mode=PermissionMode.EXPLORE,
            ),
        ),
    ],
    # Long-term memory. The default PER_AGENT workspace isolation makes
    # the memory survive across sessions of the same agent.
    extra_agent_middlewares=longterm_memory_factory,
    extra_middlewares=[
        Middleware(
            CORSMiddleware,
            allow_origins=["*"],
            allow_methods=["*"],
            allow_headers=["*"],
        ),
    ],
    channels=[
        DingTalkChannel,
        DiscordChannel,
        FeishuChannel,
    ],
)


# ---------------------------------------------------------------------------
# 自定义业务接口：统一放在 apis/ 包里（见 apis/__init__.py）。
# 以后加功能 = 在 apis/ 下新建一个模块（暴露 router），并在 apis/__init__.py 注册。
# ---------------------------------------------------------------------------
from api import routers
from api._errors import install as install_error_shape

for _router in routers:
    app.include_router(_router)

# 入参没写对时给五键信封 + 400，而不是框架那份 422 的 detail 数组（见 api/_errors.py）
install_error_shape(app)


# ---------------------------------------------------------------------------
# MCP 反向发布：四条 PIA 工具挂在同一个进程的 /mcp 上（Streamable HTTP）。
# 这一层是壳 —— 工具内部回打的就是上面那套受理接口，判定逻辑一格都不在这里重写，
# 所以外部 Agent 拿到的结果和 OA 回调拿到的是同一份算法算出来的（见 app/mcp_server/）。
# ---------------------------------------------------------------------------
from mcp_server import (
    MOUNT_PATH,
    BareMountPath,
    attach as mcp_attach,
    build_mcp_app,
    mcp_lifespan,
)

_mcp_app = build_mcp_app()
mcp_attach(app)          # 工具自调用要打的就是这个 app
app.add_middleware(BareMountPath, path=MOUNT_PATH)  # 外部客户端地址常写到 /mcp 为止
app.mount(MOUNT_PATH, _mcp_app, name="mcp")


# ---------------------------------------------------------------------------
# 托管前端可视化应用（web/ 由 Vite 构建到 app/static/web）。开发期前端用
# `npm run dev` 自带代理；生产/演示直接由本服务在 /web 下托管，同源免跨域。
# ---------------------------------------------------------------------------
import os
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles

_static_web = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "static", "web"
)


class NoCacheHtmlStatic(StaticFiles):
    """HTML 回 no-cache，带内容哈希的 js/css 不动，仍然让浏览器放心缓存。

    不这么做就会白屏：StaticFiles 只发 ETag/Last-Modified，没有 Cache-Control 时
    浏览器按启发式新鲜度（约 (now - Last-Modified)/10）决定要不要问服务器 ——
    重建 bundle 后它手里那份旧的 index.html 还在有效期内，去要的是一个已经删掉的
    哈希文件，页面就空了。no-cache 不是「不缓存」，是「每次先问一嘴」，
    配合 ETag 命中就是 304，代价只有几个字节的往返。
    """

    async def get_response(self, path: str, scope) -> Response:
        resp = await super().get_response(path, scope)
        if resp.status_code < 400 and "text/html" in resp.headers.get("content-type", ""):
            resp.headers["Cache-Control"] = "no-cache"
        return resp


if os.path.isdir(_static_web):
    app.mount("/web", NoCacheHtmlStatic(directory=_static_web, html=True), name="web")

# H5 设置界面模拟只有一份（deliverables/ 下那份，双击也能离线开）。模拟页的弹层同源
# 加载它，不往 web/ 里复制第二份 —— 复制的那份迟早和交付物漂开。
_h5_demo = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "deliverables", "AI值守-H5设置界面模拟",
)
if os.path.isdir(_h5_demo):
    app.mount("/h5", NoCacheHtmlStatic(directory=_h5_demo, html=True), name="h5")


# ---------------------------------------------------------------------------
# 长任务运行时：任务库 + worker 池 + 租约回收 + 回调投递，绑在应用生命周期上。
#
# 之所以手动包一层 lifespan：本仓库的 fastapi 0.150 / starlette 1.9 已经删掉了
# ``app.add_event_handler``，而 ``create_app`` 用的是自定义 lifespan，框架层改不了，
# 只能在应用对象创建后把原 lifespan 包起来（详见 common/runtime.py 的说明）。
# ---------------------------------------------------------------------------
from contextlib import asynccontextmanager

from common import runtime as flow_runtime

_inner_lifespan = app.router.lifespan_context


@asynccontextmanager
async def _lifespan_with_runtime(app_instance):
    async with _inner_lifespan(app_instance):
        # 被 mount 的子应用不会被父应用代跑 lifespan：MCP 那一层的会话管理器
        # 少了这一步就不启动，握手直接炸成「Session manager is not running」。
        async with mcp_lifespan(_mcp_app):
            try:
                await flow_runtime.start_runtime()
            except Exception as e:  # DB 不通时不阻断启动：接口照样能起，任务留在库里等恢复
                print(f"[runtime] 启动失败，任务不会自动执行: {e}", flush=True)
            try:
                yield
            finally:
                await flow_runtime.stop_runtime()


app.router.lifespan_context = _lifespan_with_runtime


if __name__ == "__main__":
    # Start the service
    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=8000,
        # Hot reload forces a SelectorEventLoop on Windows, which cannot
        # spawn the subprocesses that the builtin tools rely on
        reload=sys.platform != "win32",
    )
