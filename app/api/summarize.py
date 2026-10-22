"""POST /api/summarize — 对话总结，带重试与结果校验。

不走 agent_service 的 /chat，直接请求-响应。
"""
from fastapi import APIRouter
from pydantic import BaseModel

from common.result import ok_envelope, fail_envelope
from ._client import chat_with_retry

router = APIRouter()


class SummarizeRequest(BaseModel):
    # 原始对话文本，例如 "A: ...\nB: ..."
    conversation: str


SUMMARIZE_SYSTEM = (
    "你是一个专业的对话总结助手。请阅读下面的一段对话，"
    "输出一段简洁、结构化的中文总结，至少包含：参与方、核心议题、结论或待办事项。"
)


def _valid_summary(text: str) -> bool:
    # 结果检查示例：总结不能太短（不符合标准就重试）
    return isinstance(text, str) and len(text.strip()) >= 20


@router.post("/api/summarize")
async def summarize(req: SummarizeRequest) -> dict:
    out = await chat_with_retry(
        SUMMARIZE_SYSTEM,
        f"以下是需要总结的对话：\n\n{req.conversation}",
        validate=_valid_summary,
        max_retries=3,
    )
    if not out["ok"]:
        return fail_envelope(f"总结生成失败: {out['error']}")
    return ok_envelope({"summary": out["result"], "attempts": out["attempts"]})
