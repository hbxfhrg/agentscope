# -*- coding: utf-8 -*-
"""兼容转发：LLM 客户端已迁到 :mod:`common.llm_client`。

留在 ``api`` 包里会形成 ``flows -> common.alarm_core -> api 包 -> api.flow -> flows``
的循环导入（api/__init__ 会自动收集路由，而路由模块又依赖 flows）。业务代码请
直接 ``from common.llm_client import ...``；本模块只为兼容既有 ``._client`` 引用。
"""
from common.llm_client import (  # noqa: F401
    DASHSCOPE_BASE_URL,
    _safe_json,
    chat_completion,
    chat_with_retry,
    default_model,
    default_vl_model,
    get_api_key,
    vl_completion,
)

__all__ = [
    "DASHSCOPE_BASE_URL",
    "chat_completion",
    "chat_with_retry",
    "vl_completion",
    "get_api_key",
    "default_model",
    "default_vl_model",
    "_safe_json",
]
