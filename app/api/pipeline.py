"""示例：多步骤流程（大模型只是其中一步，每步带重试/校验）。

演示一个典型业务流：
  步骤1：从对话中抽取结构化信息（要求 JSON + 字段校验，格式不对就重试）
  步骤2：基于抽取结果生成执行建议（又一步 LLM，带重试）
最后把两步结果组合返回。
"""
from fastapi import APIRouter
from pydantic import BaseModel

from common.result import ok_envelope, fail_envelope
from ._client import chat_with_retry, _safe_json

router = APIRouter()


class AnalyzeRequest(BaseModel):
    conversation: str


def _is_valid_report(obj: object) -> bool:
    return (
        isinstance(obj, dict)
        and {"participants", "topics", "summary"} <= set(obj.keys())
    )


@router.post("/api/analyze")
async def analyze(req: AnalyzeRequest) -> dict:
    # 步骤 1：抽取结构化信息（JSON 解析 + 字段校验，不合格重试）
    step1 = await chat_with_retry(
        "从对话中抽取结构化信息，只输出 JSON，字段："
        "participants(字符串列表)、topics(字符串列表)、summary(字符串)。",
        f"对话：\n{req.conversation}",
        parse=_safe_json,
        validate=_is_valid_report,
        max_retries=3,
    )
    if not step1["ok"]:
        return fail_envelope(f"步骤1失败: {step1['error']}")
    info = step1["result"]

    # 步骤 2：基于抽取结果生成执行建议（又一步 LLM，带重试）
    step2 = await chat_with_retry(
        "你是项目经理，根据下面的结构化信息，给出 3 条可执行建议，纯文本。",
        f"信息：{info}",
        max_retries=2,
    )
    if not step2["ok"]:
        return fail_envelope(f"步骤2失败: {step2['error']}")

    return ok_envelope({
        "extracted": info,
        "suggestions": step2["result"],
        "attempts": step1["attempts"] + step2["attempts"],
    })
