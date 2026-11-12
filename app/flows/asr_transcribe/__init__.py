"""语音转写流程（asr_transcribe）：录音 → 转写 → 角色分离 → 热词替换 → 回调。

厂商可插拔（阿里内联 / 阿里任务式 / 腾讯扩展位），派发、归一、分桶、替换都在
``common/asr.py``；这里只有四步编排。角色分离和热词替换在厂商没给说话人标记时
是「留步骤」—— 跑过、有形状、implemented=False 带回原因，不是没跑。
"""
from .steps import build_flow

FLOW_META = {
    "name": "语音转写",
    "description": "录音（上传件或公网 URL）→ ASR 转写 → 角色分离 → 热词替换",
    "input": "file",
    "api": "POST /api/ai/tasks?type=asr_transcribe",
    # 对外给这一格：最后一步的信封已经带上转写正文、段落、角色分离和热词替换的账。
    # usage（token/时长计费口径）和 has_speaker_marks（内部判断位）照样落进步骤表，
    # 编排台「步骤全文」看得到，不跟着回调发出去。
    "output": {
        "node": "replace_hotwords",
        "fields": ["provider", "model", "language", "duration_ms", "text",
                   "segments", "diarization", "hot_words", "stand_in"],
    },
}

__all__ = ["build_flow", "FLOW_META"]
