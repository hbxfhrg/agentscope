# -*- coding: utf-8 -*-
"""Minimal AgentScope app for a startup smoke test (no external services)."""
import os

from agentscope.app import create_app
from agentscope.app.message_bus import InMemoryMessageBus
from agentscope.app.storage import AsyncSQLAlchemyStorage
from agentscope.app.workspace_manager import LocalWorkspaceManager

WS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_smoke_ws")
os.makedirs(WS_DIR, exist_ok=True)

storage = AsyncSQLAlchemyStorage("sqlite+aiosqlite:///./_smoke.db")
message_bus = InMemoryMessageBus()
workspace_manager = LocalWorkspaceManager(basedir=WS_DIR)

app = create_app(
    storage=storage,
    message_bus=message_bus,
    workspace_manager=workspace_manager,
)
