"""Shared DashScope (Tongyi Qianwen) chat helpers for the whole app layer.

- chat_completion: 单次调用
- chat_with_retry: 带重试 / 格式校验 / 结果检查（流程编排用）

为什么在 ``common`` 而不是 ``api``：路由（api/*）、流程（flows/*）、业务核心
（common/alarm_core）都要用它。放在 ``api`` 包里会让 ``api/__init__`` 的自动发现
和 ``flows/__init__`` 的自动发现互相 import 成环（flows → steps → common.alarm_core
→ api 包 → api/__init__ → api.flow → flows，半初始化）。这里只是基础设施，不属于路由。
"""
import json
import os
from typing import Any, Callable, Optional

import httpx

# 端点与模型名均来自环境变量，缺省为 DashScope 兼容模式 / qwen-max。
# 想换模型或切到自建/第三方 OpenAI 兼容网关，只改环境变量即可，无需改代码。
DASHSCOPE_BASE_URL = os.getenv(
    "DASHSCOPE_BASE_URL",
    "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
)


def get_api_key() -> str | None:
    """Read the DashScope key from the environment."""
    return os.getenv("DASHSCOPE_API_KEY")


def default_model() -> str:
    """模型名来自环境变量 DASHSCOPE_MODEL，缺省 qwen-max。"""
    return os.getenv("DASHSCOPE_MODEL", "qwen-max")


def default_vl_model() -> str:
    """视觉理解模型名来自环境变量 DASHSCOPE_VL_MODEL，缺省 qwen-vl-max。"""
    return os.getenv("DASHSCOPE_VL_MODEL", "qwen-vl-max")


async def chat_completion(
    system: str,
    user: str,
    model: str | None = None,
    temperature: float = 0.3,
) -> str:
    """Call a DashScope chat model and return the assistant text."""
    api_key = get_api_key()
    if not api_key:
        raise RuntimeError(
            "DASHSCOPE_API_KEY 未设置（启动服务前请 set/export 该环境变量）"
        )
    model = model or default_model()
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "temperature": temperature,
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    async with httpx.AsyncClient(timeout=60) as client:
        resp = await client.post(DASHSCOPE_BASE_URL, json=payload, headers=headers)
        resp.raise_for_status()
        data = resp.json()
    return data["choices"][0]["message"]["content"]


def _safe_json(text: str) -> Any:
    """解析模型返回的 JSON，兼容 ```json 代码块包裹。"""
    text = text.strip()
    if text.startswith("```"):
        parts = text.split("```", 2)
        if len(parts) >= 2:
            text = parts[1]
            if text.lstrip().startswith("json"):
                text = text.lstrip()[4:]
    return json.loads(text.strip())


async def chat_with_retry(
    system: str,
    user: str,
    *,
    model: str | None = None,
    temperature: float = 0.3,
    max_retries: int = 3,
    parse: Optional[Callable[[str], Any]] = None,
    validate: Optional[Callable[[Any], bool]] = None,
    retry_prompt: str = "请严格按照要求重新输出。",
) -> dict:
    """带重试 / 格式校验 / 结果检查的 LLM 调用。

    适用于「大模型只是流程中的一步」的场景：
    - 模型 API 报错                                  -> 重试
    - parse(raw) 抛异常（格式不对，如不是合法 JSON）  -> 重试，并把错误回灌给模型
    - validate(parsed) 返回 False（结果不符合标准）   -> 重试

    返回 {"ok": True, "result": ..., "attempts": n}
    或   {"ok": False, "error": ..., "attempts": max_retries}
    """
    last_error = None
    for attempt in range(1, max_retries + 1):
        try:
            raw = await chat_completion(
                system, user, model=model, temperature=temperature
            )
        except Exception as exc:
            last_error = f"调用失败: {exc}"
            user += f"\n\n{retry_prompt}（错误：{last_error}）"
            continue
        # 1) 格式解析（如要求 JSON）
        if parse is not None:
            try:
                parsed = parse(raw)
            except Exception as exc:
                last_error = f"格式解析失败: {exc}"
                user += (
                    f"\n\n{retry_prompt}（格式错误：{last_error}；"
                    f"上次原始输出：{raw}）"
                )
                continue
        else:
            parsed = raw
        # 2) 业务校验（结果是否符合标准）
        if validate is not None and not validate(parsed):
            last_error = "结果不符合标准"
            user += "\n\n[上次结果不符合要求，请重新生成]"
            continue
        return {"ok": True, "result": parsed, "attempts": attempt}
    return {"ok": False, "error": last_error, "attempts": max_retries}


async def vl_completion(
    system: str,
    user: str,
    image_url: str,
    model: str | None = None,
    temperature: float = 0.1,
) -> str:
    """调用 DashScope 视觉理解模型（图片 URL + 文本 → 文本）。

    与 chat_completion 同一兼容模式端点，模型侧用 qwen-vl 系列。
    """
    api_key = get_api_key()
    if not api_key:
        raise RuntimeError(
            "DASHSCOPE_API_KEY 未设置（启动服务前请 set/export 该环境变量）"
        )
    model = model or default_vl_model()
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": image_url}},
                    {"type": "text", "text": user},
                ],
            },
        ],
        "temperature": temperature,
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    async with httpx.AsyncClient(timeout=60) as client:
        resp = await client.post(DASHSCOPE_BASE_URL, json=payload, headers=headers)
        resp.raise_for_status()
        data = resp.json()
    return data["choices"][0]["message"]["content"]
