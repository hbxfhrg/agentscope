"""工牌质检流程（badge_qc）：录音上传 → ASR → 抽取 → 并行质检 → 报告。"""
from .steps import build_flow

FLOW_META = {
    "name": "工牌质检",
    "description": "录音上传 → ASR → 抽取 → 并行质检 → 报告",
    "input": "file",
}

__all__ = ["build_flow", "FLOW_META"]
