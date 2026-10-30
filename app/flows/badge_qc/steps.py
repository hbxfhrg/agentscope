"""工牌质检流水线 —— 模拟步骤（顺序 + 并行 + 后台 混合编排，统一返回结构）。

真实接入时把 mock 换成真实 HTTP/DB/LLM 调用即可，引擎不用动。
返回值约定：优先 return StepResult（统一结构）；裸值也兼容（引擎自动包装）。

步骤的中文描述用 @step(desc=...) 注解写在函数上，引擎自动读取，
build_flow 里只需 Flow().add(fn)，描述不再重复传。
"""
import asyncio
import os
import re
from pathlib import Path

from flows.engine import Flow, StepResult, step
from common.llm_client import chat_completion, _safe_json

# 档位按节点取：编排台给 extract 配过模型就用配的，没配过落到 .env 的默认大模型。
from flows.badge_qc import prompt_parts as pp

# 上传文件目录（与 api/upload.py 保持一致）：flows/badge_qc/ 上溯两级到 app/
UPLOAD_DIR = Path(__file__).resolve().parents[2] / "uploads"

# ------------------------- 模拟数据（假数据，不调真实服务） -------------------------
MOCK_TRANSCRIPT = (
    "客服: 您好，工牌丢失需要补办。客户: 对，昨天掉的。"
    "客服: 请提供工号。客户: A12345。客服: 已登记，补办事宜稍后短信通知。"
)
MOCK_ORDER = {"order_id": "A12345", "type": "工牌补办", "status": "pending"}
MOCK_EXTRACT = {
    "participants": ["客服", "客户"],
    "topics": ["工牌丢失", "补办登记"],
    "summary": "客户工号 A12345 工牌丢失，已登记补办",
}


@step(desc="按 file_id 从本地磁盘读取上传的录音文件")
async def upload(ctx: dict) -> StepResult:
    """真实版：按 ctx["file_id"] 读取 /api/upload 落盘的文件。

    真实生产中这一步也可以改为「按 file_id 从 OSS 拉取」，逻辑不变。
    """
    file_id = ctx.get("file_id")
    if not file_id:
        return StepResult.fail("缺少 file_id，请先调用 /api/upload 上传录音", valuetype="json")
    # 校验 file_id 格式（32位 hex），防路径穿越
    if not re.fullmatch(r"[0-9a-f]{32}", file_id):
        return StepResult.fail(f"file_id 格式非法: {file_id}", valuetype="json")

    matches = list(UPLOAD_DIR.glob(f"{file_id}.*"))
    if not matches:
        return StepResult.fail(f"未找到上传文件: {file_id}", valuetype="json")

    path = matches[0]
    await asyncio.sleep(0.15)  # 模拟少量 IO 延迟（真实场景：读文件/拉 OSS）
    ctx["file_path"] = str(path)          # 下游步骤（ASR 等）从这里取
    ctx["audio_url"] = str(path)          # 兼容旧字段名
    return StepResult.success(
        {
            "file_id": file_id,
            "path": str(path),
            "size": path.stat().st_size,
            "suffix": path.suffix,
        },
        valuetype="json",
    )


@step(desc="语音转写：把录音转成文字", requires=["upload"])
async def asr(ctx: dict) -> StepResult:
    # 真实: transcript = await call_asr_api(ctx["audio_url"])
    await asyncio.sleep(0.2)
    return StepResult.success(MOCK_TRANSCRIPT, valuetype="text")
    # 失败时: return StepResult.fail("ASR 服务超时", valuetype="text")


@step(desc="查询工单库，加载工牌补办工单")
async def load_order(ctx: dict) -> StepResult:
    # 真实: row = await db.query("SELECT ... WHERE order_id=%s", ctx["order_id"])
    await asyncio.sleep(0.2)
    if not ctx.get("order_id"):
        return StepResult.fail("缺少 order_id，无法查询工单", valuetype="json")
    return StepResult.success(MOCK_ORDER, valuetype="json")




EXTRACT_SYSTEM = (
    "你是一个信息抽取助手。请阅读下面提供的对话文本，严格只输出一个 JSON 对象"
    "（不要任何解释文字、不要 Markdown 代码块），必须包含三个字段：\n"
    "1) participants：字符串数组，列出对话中的参与方/说话人；\n"
    "2) topics：字符串数组，列出核心议题/事项；\n"
    "3) summary：字符串，用一句话概括对话主旨。\n"
    "若文本未明确提及某项，给空数组或合理默认值即可。"
)


def _mock_extract(ctx: dict) -> StepResult:
    """无模型 key / 调用失败时的演示降级：前两次返回缺 summary 的残缺 JSON，
    第三次返回完整结构，从而演示引擎的验收重试可视化。"""
    ctx.setdefault("_extract_tries", 0)
    ctx["_extract_tries"] += 1
    if ctx["_extract_tries"] < 3:
        return StepResult.success(
            {"participants": ["客服", "客户"], "topics": ["工牌丢失"]},  # 缺 summary
            valuetype="json",
        )
    return StepResult.success(MOCK_EXTRACT, valuetype="json")


@step(desc="大模型信息抽取：从对话中抽取关键字段（带验收重试）", requires=["asr"])
async def extract(ctx: dict) -> StepResult:
    # 真实抽取：调用 DashScope 大模型。返回非法 JSON（文本大/截断）→ _safe_json
    # 抛异常 → 引擎重试；返回合法 JSON 但缺 summary → 引擎 validate 不通过 → 重试。
    # 无 key 或调用失败时降级为演示 mock，保证流程可跑通。
    src = ctx["asr"]
    if not os.getenv("DASHSCOPE_API_KEY"):
        return _mock_extract(ctx)
    try:
        raw = await chat_completion(
            EXTRACT_SYSTEM, f"待抽取对话：\n{src}", temperature=0.3,
            **pp.llm_args("extract")
        )
        return StepResult.success(_safe_json(raw), valuetype="json")
    except Exception as e:
        print(f"[badge_qc] 模型调用失败，降级 mock: {e}", flush=True)
        return _mock_extract(ctx)


# ---- 并行组：3 个质检子项同时跑（影响主流程，qc_score 等它们汇总） ----
@step(desc="敏感词检测：识别对话中的敏感内容", requires=["extract"])
async def sensitive_check(ctx: dict) -> StepResult:
    await asyncio.sleep(0.3)
    return StepResult.success({"sensitive": False, "hits": []}, valuetype="json")


@step(desc="合规性检查：核对流程是否合规", requires=["extract"])
async def compliance_check(ctx: dict) -> StepResult:
    await asyncio.sleep(0.3)
    return StepResult.success({"compliance": True, "missing": []}, valuetype="json")


@step(desc="情绪分析：评估客户情绪倾向", requires=["extract"])
async def sentiment_check(ctx: dict) -> StepResult:
    await asyncio.sleep(0.3)
    return StepResult.success({"sentiment": "neutral", "score": 0.1}, valuetype="json")


@step(desc="汇总三项检查结果，生成质检评分",
      requires=["sensitive_check", "compliance_check", "sentiment_check"])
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
    # 真实: await db.update("qc_reports", ctx["qc_score"])
    await asyncio.sleep(0.15)
    return StepResult.success({"saved": True, "report_id": "R-001"}, valuetype="json")


# ---- 后台任务：不影响主流程（主流程不等它们、失败也不阻断） ----
@step(desc="通知主管（后台旁路）", requires=["qc_score"])
async def notify_supervisor(ctx: dict) -> StepResult:
    await asyncio.sleep(0.3)
    return StepResult.success({"notified": True, "to": "supervisor@x"}, valuetype="json")


@step(desc="写审计日志（后台旁路）", requires=["qc_score"])
async def write_audit(ctx: dict) -> StepResult:
    await asyncio.sleep(0.3)
    return StepResult.success({"audit": True, "id": "A-001"}, valuetype="json")


@step(desc="推送质检看板（后台旁路）", requires=["qc_score"])
async def push_to_dashboard(ctx: dict) -> StepResult:
    # 故意模拟一个后台失败：它不该影响主流程返回 200
    await asyncio.sleep(0.2)
    return StepResult.fail("Dashboard 服务暂时不可用", valuetype="json")


def build_flow() -> Flow:
    return (
        Flow("工牌质检")
        .add(upload)
        .add(asr)
        .add(load_order)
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
