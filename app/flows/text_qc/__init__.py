"""文本质检流程（text_qc）：直接输入文本 → 抽取 → 并行质检 → 报告。

与工牌质检的区别：去掉「上传录音 / ASR / 查工单」三步，直接接收用户提供的
文本做质检。真实接入时把 mock 换成真实 LLM 调用即可，引擎无需改动。
"""
from .steps import build_flow

FLOW_META = {
    "name": "文本质检",
    "description": "文本输入 → 抽取 → 并行质检 → 报告（无需录音/文件）",
    "input": "text",
    "input_hint": "粘贴待质检文本（支持长文本）…",
}

__all__ = ["build_flow", "FLOW_META"]
