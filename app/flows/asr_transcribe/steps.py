"""语音转写流程（asr_transcribe）：录音 → 转写 → 角色分离 → 热词替换。

四步一条主链，没有并行也没有后台旁路：每一步都吃上一步那份归一后的转写信封，
所以第 3、4 步的输出长和第 2 步一样，只多一格 —— 「留步骤」留下的形状和真做出来的
形状是同一个，回调侧不需要分支（这是这条链唯一的外形约定，厂商层 asr.py 里也守着它）。

调用厂商、分桶、替换这些活全在 ``common/asr.py``，这里只做编排和 ctx 记账：
换一家厂、加一个后处理，不该动这个文件。

可配的输入（提交任务时给，不给就用默认）：
``file_id`` / ``audio_url`` 二选一、``provider``、``asr_model``、``speaker_count``、
``hot_words``（[{"wrong","right"}]）、``provider_opts``（厂商私有开关，如 speaker_marks）。
"""
import json
import re
from pathlib import Path

from common import asr
from flows.engine import Flow, StepResult, step

# 上传文件目录（与 api/upload.py 保持一致）：flows/asr_transcribe/ 上溯两级到 app/
UPLOAD_DIR = Path(__file__).resolve().parents[2] / "uploads"

# 厂商侧的抖动交给 worker 重试；输入拿不到、厂商没配凭证这类重试一万次也是同一个结果，
# 直接 StepResult.fail 落终态 —— 这两种性质的错误混在一个 AsrError 里，靠错误码前缀分。
_RETRYABLE = {asr.ASR_TIMEOUT, asr.ASR_ERROR}


def _code(err: Exception) -> str:
    return str(err).split(":", 1)[0].strip()


def _retry_or_fail(err: asr.AsrError) -> bool:
    return _code(err) in _RETRYABLE


@step(desc="收下录音：本地上传件（file_id）或公网 URL，二选一")
async def receive_audio(ctx: dict) -> StepResult:
    """录音有两种来路，性质不同，所以在这里收成一份、下游不再判断。

    file_id 是 /api/upload 落盘的本地件 —— 只有「内联」那一路厂商能吃（字节直接进
    请求体）；audio_url 是公网地址，任务式厂商（要自己下载录音的）只认这一种。
    """
    file_id = ctx.get("file_id")
    url = (ctx.get("audio_url") or "").strip()
    if file_id and url:
        return StepResult.fail("file_id 和 audio_url 只能给一个：一个说的是本地上传件、"
                               "一个说的是厂商自己下载地址，同时给就不知道喂哪份录音",
                               valuetype="json")
    if not file_id and not url:
        return StepResult.fail("缺少录音：先调 /api/upload 拿 file_id，或直接给公网 audio_url",
                               valuetype="json")

    if url:
        if not url.startswith(("http://", "https://")):
            return StepResult.fail(f"audio_url 不是 http(s) 地址：{url[:120]}", valuetype="json")
        return StepResult.success(
            {"source": "url", "url": url, "path": "", "size": None,
             "downloadable_by_vendor": True}, valuetype="json")

    # 校验 file_id 格式（32 位 hex），防路径穿越 —— 和 badge_qc 那一步同一把尺子
    if not re.fullmatch(r"[0-9a-f]{32}", str(file_id)):
        return StepResult.fail(f"file_id 格式非法: {file_id}", valuetype="json")
    matches = list(UPLOAD_DIR.glob(f"{file_id}.*"))
    if not matches:
        return StepResult.fail(f"未找到上传文件: {file_id}（服务重启前清过 uploads 就重传）",
                               valuetype="json")
    path = matches[0]
    return StepResult.success(
        {
            "source": "upload",
            "file_id": file_id,
            "path": str(path),
            "size": path.stat().st_size,
            "suffix": path.suffix,
            # 本地路径到不了厂商手里：只有内联那一路能喂它，页面按这一列决定给不给选
            "downloadable_by_vendor": False,
        },
        valuetype="json",
    )


@step(desc="转写：按厂商派发一次 ASR，回参归一成 text + segments", requires=["receive_audio"])
async def transcribe(ctx: dict) -> StepResult:
    audio = ctx["receive_audio"]
    provider = (ctx.get("provider") or "").strip() or asr.default_provider()
    opts = dict(ctx.get("provider_opts") or {})
    if ctx.get("asr_model"):
        opts["model"] = str(ctx["asr_model"]).strip()
    if ctx.get("speaker_count"):
        opts["speaker_count"] = int(ctx["speaker_count"])

    try:
        if audio["source"] == "upload":
            data_url, _ = asr.audio_data_url(Path(audio["path"]))
            env = await asr.transcribe(provider, data_url=data_url, opts=opts)
        else:
            env = await asr.transcribe(provider, url=audio["url"], opts=opts)
    except asr.AsrError as e:
        if _retry_or_fail(e):
            raise  # 厂商抖动/超时：交给 worker 按 max_attempts 重试，别直接落终态
        return StepResult.fail(str(e), valuetype="json")
    return StepResult.success(env, valuetype="json")


@step(desc="角色分离：按说话人聚合段落，厂商没给标记就留步骤", requires=["transcribe"])
async def diarize(ctx: dict) -> StepResult:
    env = dict(ctx["transcribe"])
    env["diarization"] = asr.diarize(env, ctx.get("speaker_count"))
    return StepResult.success(env, valuetype="json")


@step(desc="热词替换：按热词表纠偏，带回命中记账", requires=["diarize"])
async def replace_hotwords(ctx: dict) -> StepResult:
    env = dict(ctx["diarize"])
    try:
        rules = _hot_words(ctx.get("hot_words"))
        section = asr.replace_hotwords(env, rules)
    except asr.AsrError as e:
        return StepResult.fail(str(e), valuetype="json")

    env = {**env, "text": section["text"], "segments": section["segments"],
           "hot_words": section}
    if section["changed"]:
        # 分桶归属不会因为改字而变化，但 speakers 里那份 sentences 是改之前的文本 ——
        # 用改后的段落再算一遍，两格说的才是同一份话。没改字就不白算。
        env["diarization"] = asr.diarize(env, ctx.get("speaker_count"))
    return StepResult.success(env, valuetype="json")


def _hot_words(raw) -> list[dict]:
    """热词表允许是数组，也允许是 JSON 字符串（编排台的入参默认值那一栏存的是字符串）。"""
    if raw is None or raw == "":
        return []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError as e:
            raise asr.AsrError(f"{asr.ASR_PARSE_FAILED}: hot_words 不是合法 JSON "
                               f"({e})，形状要 [{{'wrong': '…', 'right': '…'}}]") from e
    if not isinstance(raw, list):
        raise asr.AsrError(f"{asr.ASR_PARSE_FAILED}: hot_words 要数组，现在是 "
                           f"{type(raw).__name__}")
    return raw


def build_flow() -> Flow:
    # 转写这一步刻意不给 max_attempts（默认 1）：引擎层的重试是把整段录音再喂厂商
    # 一遍 —— 内联那一路一次调用就是整段音频的钱，任务式那一路还会在厂商侧多建一个
    # 任务，旧任务照样跑完照样计费。抛出来的超时/抖动由任务层按退避表重投，那时
    # receive_audio 的结果已在步骤表里，重投只重打厂商一次，不重跑收录音那步。
    return (
        Flow("语音转写")
        .add(receive_audio)
        .add(transcribe)
        .add(diarize)
        .add(replace_hotwords)
    )
