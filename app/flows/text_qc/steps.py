"""文本质检流水线 —— 模拟步骤（文本输入 → 抽取 → 并行质检 → 报告）。

与工牌质检的区别：去掉「上传录音 / ASR / 查工单」三步，直接接收用户提供的
文本做质检。真实接入时把 mock 换成真实 LLM 调用即可。

演示点：抽取步骤带验收重试（文本大 / 模型返回截断 → JSON 不完整 → 自动重抽）。
"""
import asyncio
import os

from flows.engine import Flow, StepResult, step
from common.llm_client import chat_completion, _safe_json

# 档位按节点取：编排台上给 extract / sensitive_check 配过模型就用配的，没配过一路
# 落到 .env 的默认大模型（见 flows/text_qc/prompt_parts.py）。
from flows.text_qc import prompt_parts as pp


@step(desc="接收用户提供的待质检文本")
async def receive_text(ctx: dict) -> StepResult:
    text = (ctx.get("text") or "").strip()
    if not text:
        return StepResult.fail("文本不能为空，请先在页面输入文本", valuetype="text")
    return StepResult.success(text, valuetype="text")


EXTRACT_SYSTEM = (
    "你是一个信息抽取助手。请阅读下面提供的文本，严格只输出一个 JSON 对象"
    "（不要任何解释文字、不要 Markdown 代码块），必须包含三个字段：\n"
    "1) participants：字符串数组，列出文本中的参与方/说话人；\n"
    "2) topics：字符串数组，列出核心议题/事项；\n"
    "3) summary：字符串，用一句话概括文本主旨。\n"
    "若文本未明确提及某项，给空数组或合理默认值即可。"
)


def _mock_extract(ctx: dict) -> StepResult:
    """无模型 key / 调用失败时的演示降级：前两次返回缺 summary 的残缺 JSON，
    第三次补齐全字段，从而演示引擎的验收重试可视化。"""
    ctx.setdefault("_extract_tries", 0)
    ctx["_extract_tries"] += 1
    src = ctx["receive_text"]
    if ctx["_extract_tries"] < 3:
        return StepResult.success(
            {"participants": ["客服", "客户"], "topics": ["待抽取"]},  # 缺 summary
            valuetype="json",
        )
    summary = "根据提供的文本已完成关键信息抽取（原文前40字：" + src[:40] + "…）"
    return StepResult.success(
        {
            "participants": ["客服", "客户"],
            "topics": ["工牌丢失", "补办登记"],
            "summary": summary,
        },
        valuetype="json",
    )


@step(desc="大模型信息抽取：从文本中抽取关键字段（带验收重试）", requires=["receive_text"])
async def extract(ctx: dict) -> StepResult:
    # 真实抽取：调用 DashScope 大模型。返回非法 JSON（文本大/截断）→ _safe_json
    # 抛异常 → 引擎重试；返回合法 JSON 但缺 summary → 引擎 validate 不通过 → 重试。
    # 无 key 或调用失败时降级为演示 mock，保证流程可跑通。
    src = ctx["receive_text"]
    if not os.getenv("DASHSCOPE_API_KEY"):
        return _mock_extract(ctx)
    try:
        raw = await chat_completion(
            EXTRACT_SYSTEM, f"待抽取文本：\n{src}", temperature=0.3,
            **pp.llm_args("extract")
        )
        data = _safe_json(raw)  # 非法 JSON 抛异常 → 引擎重试
        return StepResult.success(data, valuetype="json")
    except Exception as e:
        print(f"[text_qc] 模型调用失败，降级为演示 mock: {e}", flush=True)
        return _mock_extract(ctx)



# ---- 并行组：3 个质检子项同时跑（影响主流程，qc_score 等它们汇总） ----
SENSITIVE_SYSTEM = (
    "你是一个内容安全审核助手。请判断下面的文本是否包含敏感或违规内容。"
    "只输出一个 JSON 对象，字段：sensitive(布尔，是否含敏感内容)、"
    "hits(字符串数组，命中的敏感词或短语，无则空数组)。不要任何解释文字。"
)


def _mock_sensitive() -> StepResult:
    return StepResult.success({"sensitive": False, "hits": []}, valuetype="json")


@step(desc="敏感词检测：调用大模型识别文本中的敏感内容", requires=["extract"])
async def sensitive_check(ctx: dict) -> StepResult:
    # 真实调用大模型做敏感词检测（真正 await 模型回复，不再是固定 0.3s 占位）。
    # 无 key 或调用失败 → 降级 mock，保证流程不崩；且 qc_score 读取安全。
    src = ctx.get("receive_text") or ""
    if not os.getenv("DASHSCOPE_API_KEY"):
        return _mock_sensitive()
    try:
        raw = await chat_completion(
            SENSITIVE_SYSTEM, f"待检测文本：\n{src}", temperature=0.1,
            **pp.llm_args("sensitive_check")
        )
        data = _safe_json(raw)
        if not isinstance(data, dict) or "sensitive" not in data:
            return _mock_sensitive()
        data.setdefault("hits", [])
        return StepResult.success(data, valuetype="json")
    except Exception as e:
        print(f"[text_qc] sensitive_check 模型调用失败，降级 mock: {e}", flush=True)
        return _mock_sensitive()


@step(desc="合规性检查：核对流程是否合规", requires=["extract"])
async def compliance_check(ctx: dict) -> StepResult:
    await asyncio.sleep(0.3)
    return StepResult.success({"compliance": True, "missing": []}, valuetype="json")




@step(desc="情绪分析：评估客户情绪倾向", requires=["extract"])
async def sentiment_check(ctx: dict) -> StepResult:
    await asyncio.sleep(0.3)
    return StepResult.success({"sentiment": "neutral", "score": 0.1}, valuetype="json")


@step(
    desc="汇总三项检查结果，生成质检评分",
    requires=["sensitive_check", "compliance_check", "sentiment_check"],
)
async def qc_score(ctx: dict) -> StepResult:
    checks = {
        "sensitive": ctx["sensitive_check"],
        "compliance": ctx["compliance_check"],
        "sentiment": ctx["sentiment_check"],
    }
    passed = (not checks["sensitive"]["sensitive"]) and checks["compliance"]["compliance"]
    await asyncio.sleep(0.15)
    return StepResult.success(
        {
            "score": 92 if passed else 60,
            "passed": passed,
            "checks": checks,
            "reason": "三项并行检查均通过" if passed else "存在不合规项",
        },
        valuetype="json",
    )


@step(desc="质检报告回写数据库", requires=["qc_score"])
async def save_report(ctx: dict) -> StepResult:
    await asyncio.sleep(0.15)
    return StepResult.success({"saved": True, "report_id": "R-TXT-001"}, valuetype="json")


# ---- 后台任务：不影响主流程（主流程不等它们、失败也不阻断） ----
@step(desc="通知主管（后台旁路）", requires=["qc_score"])
async def notify_supervisor(ctx: dict) -> StepResult:
    await asyncio.sleep(0.3)
    return StepResult.success({"notified": True, "to": "supervisor@x"}, valuetype="json")


@step(desc="写审计日志（后台旁路）", requires=["qc_score"])
async def write_audit(ctx: dict) -> StepResult:
    await asyncio.sleep(0.3)
    return StepResult.success({"audit": True, "id": "A-TXT-001"}, valuetype="json")


@step(desc="推送质检看板（后台旁路，演示后台失败不阻断主流程）", requires=["qc_score"])
async def push_to_dashboard(ctx: dict) -> StepResult:
    await asyncio.sleep(0.2)
    return StepResult.fail("Dashboard 服务暂时不可用", valuetype="json")


def build_flow() -> Flow:
    return (
        Flow("文本质检")
        .add(receive_text)
        .add(
            extract,
            max_attempts=3,
            validate=lambda d: isinstance(d, dict) and "summary" in d,
        )
        # 并行组（影响主流程）：三项检查同时跑，qc_score 等它们汇总
        .add_parallel(
            [sensitive_check, compliance_check, sentiment_check],
            desc="并行质检：敏感词 / 合规 / 情绪三项同时检查",
        )
        .add(qc_score)
        .add(save_report)
        # 后台任务（不影响主流程）：主流程不等它们、失败也不阻断
        .add_background(notify_supervisor)
        .add_background(write_audit)
        .add_background(push_to_dashboard)
    )
