"""ASR 公共层：厂商派发、回参归一、角色分离、热词替换。

放在 common 的理由和 alarm_core 一样：这几件事既被流程步骤吃，也被单测和验证
探针吃。规则只写这一处，流程里就不许再出现第二份「怎么调厂商」。

三条路线的性质其实完全不同，这是这一层存在的主要原因：

* 内联式（qwen3-asr-flash）—— 录音字节 base64 进请求体，一次同步调用回全文。
  本地上传的录音走这条：厂商不必能下载它。实测 0.4 秒静音回 200、audio_tokens=10。
* 任务式（paraformer-v2 录音文件识别）—— 只收厂商自己下载得到的 URL，异步建任务、
  轮询、再取一个 JSON 链接。无效地址当场 FILE_DOWNLOAD_FAILED。好处是每句带
  speaker_id，角色分离在这条路上是真做得动的。
* 扩展位（腾讯等）—— 注册表里有条目，缺凭证就当场红。绝不静默换厂商：
  页面上看到阿里的结果、以为是腾讯的，比失败更难查。

角色分离和热词替换都是纯函数，输入是归一后的 segments：厂商给没给说话人标记，
只影响「能不能真做」，不影响这两步长什么样 —— 所以「留步骤」留下的形状和
真做出来的形状是同一个，回调侧不需要分支。
"""
from __future__ import annotations

import asyncio
import base64
import json
import mimetypes
import re
import time
from pathlib import Path
from typing import Any

import httpx

from common import llm_client, settings

_DASH = "https://dashscope.aliyuncs.com/api/v1"
_QWEN_PATH = "/services/aigc/multimodal-generation/generation"
_PARA_PATH = "/services/audio/asr/transcription"

# 错误码沿用识别那条链的词汇表（api/recognize.py 文档里就这四个前缀）：
# 前面那截是给外面读的码，后面那句是给人看的原因。
AUDIO_UNAVAILABLE = "AUDIO_UNAVAILABLE"
ASR_TIMEOUT = "ASR_TIMEOUT"
ASR_ERROR = "ASR_ERROR"
ASR_PARSE_FAILED = "ASR_PARSE_FAILED"
VENDOR_UNAVAILABLE = "VENDOR_UNAVAILABLE"


class AsrError(RuntimeError):
    """带前缀的厂商/输入错误。步骤层原样写进 fail 文案，不再二次包装。"""


# ---------------------------------------------------------------------------
# 厂商注册表：页面那排芯片、设置项的取值、单测的断言都从这一处现算
# ---------------------------------------------------------------------------
PROVIDERS: list[dict[str, Any]] = [
    {
        "key": "stand_in",
        "label": "替身转写（不打厂商、不花钱）",
        "inline": True,
        "supports_diarization": False,
        "credential": None,
        "note": "给定一段带说话人标记的假转写，用来把四步链跑通、被单测钉住。",
    },
    {
        "key": "qwen3_asr",
        "label": "阿里 Qwen3-ASR（录音内联）",
        "inline": True,
        "supports_diarization": False,
        "credential": "DASHSCOPE_API_KEY",
        "note": "本地上传的录音走这条：字节直接 base64 进请求体，厂商不需要下载它。"
                "一次同步调用只回全文，不回每句的说话人 —— 角色分离在这条上是留步骤。",
    },
    {
        "key": "paraformer",
        "label": "阿里 Paraformer 录音文件识别",
        "inline": False,
        "supports_diarization": True,
        "credential": "DASHSCOPE_API_KEY",
        "note": "只收厂商自己下载得到的公网 URL；异步建任务 + 轮询 + 取转写 JSON。"
                "每句带 speaker_id，角色分离在这条路上是真做的。",
    },
    {
        "key": "tencent",
        "label": "腾讯 ASR（扩展位，缺凭证）",
        "inline": True,
        "supports_diarization": True,
        "credential": "TENCENT_SECRET_ID",
        "note": "注册表里的位置是留给它的。没配到凭证就当场报错，不回落到达里。",
    },
]


def provider_keys() -> list[str]:
    return [p["key"] for p in PROVIDERS]


def provider_spec(key: str) -> dict[str, Any]:
    for p in PROVIDERS:
        if p["key"] == key:
            return p
    raise AsrError(f"{VENDOR_UNAVAILABLE}: 未知 ASR 厂商「{key}」，可选：{'、'.join(provider_keys())}")


def credential_of(key: str) -> str:
    """厂商要的那把 key 的现值（空串 = 没配）。

    阿里的 key 委托 ``llm_client.get_api_key()``（设置中心 DB > .env），和文本/视觉
    调用同一处 —— 两处各读一份就会出现「设置页看着有、调用时拿不到」。腾讯那两把本来
    就走设置中心，而且 ID 和 KEY 缺一把都不算配齐：只查 ID 的话，页面会显示
    「凭证已配」，选它却签名不出来。
    """
    if key == "tencent":
        sid = settings.get_secret("TENCENT_SECRET_ID")
        skey = settings.get_secret("TENCENT_SECRET_KEY")
        return sid if sid and skey else ""
    return (llm_client.get_api_key() or "").strip()


def providers_view() -> list[dict[str, Any]]:
    """给页面/接口看的厂商清单：available 是当场算的，不是清单里写死的。

    写死过一次的话，「腾讯配好了但页面上还挂着缺凭证」就只能靠人记得改代码 ——
    这一列本来就是给人判断「现在能选谁」的，必须跟着环境走。
    """
    out = []
    for p in PROVIDERS:
        item = dict(p)
        item["available"] = (p["credential"] is None) or bool(credential_of(p["key"]))
        item["default"] = p["key"] == default_provider()
        out.append(item)
    return out


def default_provider() -> str:
    return settings.get_str("ASR_PROVIDER") or "qwen3_asr"


# ---------------------------------------------------------------------------
# HTTP：单独收成两个函数，让单测能顶掉它而不动业务分支
# ---------------------------------------------------------------------------
async def _post(url: str, headers: dict, payload: dict, timeout: float) -> dict:
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(url, headers=headers, json=payload)
        resp.raise_for_status()
        return resp.json()


async def _get(url: str, headers: dict, timeout: float) -> dict:
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.get(url, headers=headers)
        resp.raise_for_status()
        return resp.json()


def _timeout() -> float:
    return float(settings.get_int("ASR_TIMEOUT_SECS") or 120)


def _headers(key: str) -> dict[str, str]:
    token = credential_of(key)
    if not token:
        raise AsrError(
            f"{VENDOR_UNAVAILABLE}: 厂商「{key}」要 {provider_spec(key)['credential']}，"
            f"设置中心与 .env 里都没有 —— 不做静默回落，请配上再选它")
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


# ---------------------------------------------------------------------------
# 输入侧：本地录音 -> 能被厂商吃下去的形状
# ---------------------------------------------------------------------------
def audio_data_url(path: Path) -> tuple[str, int]:
    """把本地录音读成 data URL，返回 (data_url, 字节数)。

    上限是配置项：内联这条路把整段录音塞进一个请求体，几十兆的音频既可能被厂商
    拒掉，也可能先把我们这侧的内存吃穿，所以在读之前就当场拒，而不是读完了再说。
    """
    size = path.stat().st_size
    limit_mb = settings.get_int("ASR_INLINE_MAX_MB") or 10
    if size == 0:
        raise AsrError(f"{AUDIO_UNAVAILABLE}: 录音是空文件（{path.name}）")
    if size > limit_mb * 1024 * 1024:
        raise AsrError(
            f"{AUDIO_UNAVAILABLE}: 录音 {size:,} 字节，超过内联上限 {limit_mb} MB"
            f"（设置项 ASR_INLINE_MAX_MB）；大文件改走只收 URL 的厂商或先切片")
    mime = mimetypes.guess_type(path.name)[0] or "audio/wav"
    raw = path.read_bytes()
    return f"data:{mime};base64,{base64.b64encode(raw).decode()}", size


def _classify(e: Exception) -> str:
    """把厂商/传输异常收成带前缀的错误码（和 alarm_core 那把尺子同一套词汇）。"""
    if isinstance(e, httpx.TimeoutException):
        return f"{ASR_TIMEOUT}: 厂商响应超时 ({e})"
    if isinstance(e, httpx.HTTPStatusError):
        body = e.response.text[:500]
        low = body.lower()
        if "download" in low or "file" in low or "url" in low or "audio" in low:
            return f"{AUDIO_UNAVAILABLE}: 厂商拿不到这段录音 ({body or e})"
        return f"{ASR_ERROR}: 厂商返回异常 ({body or e})"
    return f"{ASR_ERROR}: {e}"


def _norm(provider: str, model: str, text: str, segments: list[dict], *,
          duration_ms: int | None = None, language: str = "", usage: dict | None = None,
          stand_in: bool = False) -> dict:
    """三份厂商回参收成一份：段落缺时间戳就补 None，缺说话人就补 None。

    「有没有说话人标记」在这里一次算清（has_speaker_marks），下游角色分离那一步
    只看这一个布尔值 —— 不在两处各自判断，否则厂商多接一家就得改两处。
    """
    segs = []
    for s in segments:
        txt = (s.get("text") or "").strip()
        if not txt:
            continue
        segs.append({"text": txt, "begin_ms": s.get("begin_ms"), "end_ms": s.get("end_ms"),
                     "speaker_id": s.get("speaker_id")})
    body = text or "".join(s["text"] for s in segs)
    return {"provider": provider, "model": model, "language": language,
            "duration_ms": duration_ms, "text": body, "segments": segs,
            "has_speaker_marks": any(s["speaker_id"] is not None for s in segs),
            "usage": usage or {}, "stand_in": stand_in}


# ---------------------------------------------------------------------------
# 各厂商的调用
# ---------------------------------------------------------------------------
# 说话人标记写成一二列，不靠「客服:」这种字符串去切：切法一变，段落数和角色分离
# 的断言就跟着变，而单测钉的正是「几段、几个人」。
_STAND_IN_LINES = [
    ("客服", "您好，工牌丢失需要补办"),
    ("客户", "对，昨天掉的"),
    ("客服", "请提供工号"),
    ("客户", "A12345"),
    ("客服", "已登记，补办事宜稍后短信通知"),
]
_STAND_IN_TEXT = "".join(f"{sp}：{t}。" for sp, t in _STAND_IN_LINES)


async def _stand_in(audio: dict, opts: dict) -> dict:
    """替身：一段假转写，但带说话人标记 —— 让角色分离那一步在没有真厂商时也能真跑。

    形状和厂商归一后完全一致，所以流程、单测、页面看的都是同一份契约。
    speaker_marks=False 用来模拟「厂商没回标记」那一家，好让留步骤那条路也能当场跑。
    """
    await asyncio.sleep(0.05)
    marks = opts.get("speaker_marks", True)
    ids: dict[str, int] = {}
    segs, clock = [], 0
    for sp, text in _STAND_IN_LINES:
        if marks:
            ids.setdefault(sp, len(ids))  # 按首次出现顺序编号，和厂商 speaker_id 同一语义
        segs.append({"text": text, "begin_ms": clock, "end_ms": clock + 1500,
                     "speaker_id": ids.get(sp) if marks else None})
        clock += 1500
    return _norm("stand_in", "stand_in", _STAND_IN_TEXT, segs,
                 duration_ms=clock, language="zh", stand_in=True)


async def _qwen3_asr(audio: dict, opts: dict) -> dict:
    """阿里 Qwen3-ASR：一次同步调用。录音已是 data URL，厂商不必自己下载。"""
    model = opts.get("model") or settings.get_str("ASR_MODEL") or "qwen3-asr-flash"
    payload = {
        "model": model,
        "input": {"messages": [{"role": "user", "content": [{"audio": audio["data_url"]}]}]},
        "parameters": {"asr_options": {"enable_itn": bool(opts.get("itn", True))}},
    }
    # 凭证不齐不进 try：那是配置问题，被 except 收成 ASR_ERROR 后看不出该改哪儿，
    # 而「配好 key」和「厂商抖动」在错误文案里必须是两回事。
    heads = _headers("qwen3_asr")
    try:
        data = await _post(_DASH + _QWEN_PATH, heads, payload, _timeout())
    except Exception as e:
        raise AsrError(_classify(e)) from e
    if data.get("code"):
        raise AsrError(f"{ASR_ERROR}: 厂商拒了 ({data.get('code')}: {str(data.get('message'))[:200]})")
    choices = (data.get("output") or {}).get("choices") or []
    if not choices:
        raise AsrError(f"{ASR_PARSE_FAILED}: 回参里没有 choices ({json.dumps(data)[:200]})")
    msg = choices[0].get("message") or {}
    parts = msg.get("content") or []
    text = "".join(p.get("text", "") for p in parts if isinstance(p, dict))
    info = next((a for a in (msg.get("annotations") or []) if a.get("type") == "audio_info"), {})
    # 这条口只回全文，不回每句的起止和说话人 —— 段落就一段，has_speaker_marks=False
    segs = [{"text": text, "begin_ms": None, "end_ms": None, "speaker_id": None}] if text else []
    usage = data.get("usage") or {}
    return _norm("qwen3_asr", model, text, segs,
                 language=info.get("language", "") or "",
                 usage={"audio_tokens": usage.get("audio_tokens"),
                        "input_tokens": usage.get("input_tokens"),
                        "output_tokens": usage.get("output_tokens"),
                        "total_tokens": usage.get("total_tokens")})


async def _paraformer(audio: dict, opts: dict) -> dict:
    """阿里 Paraformer 录音文件识别：建任务 -> 轮询 -> 下载转写 JSON -> 收段落。

    只吃 URL：本地上传的录音到不了厂商手里，这一步会在轮询里以
    FILE_DOWNLOAD_FAILED 结束（实测过），错误文案会收成 AUDIO_UNAVAILABLE。
    """
    model = opts.get("model") or settings.get_str("ASR_PARAFORMER_MODEL") or "paraformer-v2"
    want_diar = bool(opts.get("diarization", True))
    params: dict[str, Any] = {"channel_id": [0]}
    if want_diar:
        params["diarization_enabled"] = True
        if opts.get("speaker_count"):
            params["speaker_count"] = int(opts["speaker_count"])
    payload = {"model": model, "input": {"file_urls": [audio["url"]]}, "parameters": params}
    heads = {**_headers("paraformer"), "X-DashScope-Async": "enable"}
    try:
        created = await _post(_DASH + _PARA_PATH, heads, payload, _timeout())
        task_id = (created.get("output") or {}).get("task_id")
        if not task_id:
            raise AsrError(f"{ASR_ERROR}: 建任务没回 task_id ({json.dumps(created)[:200]})")
        body = await _poll(task_id, heads)
        return await _parse_paraformer(body, model)
    except AsrError:
        raise
    except Exception as e:
        raise AsrError(_classify(e)) from e


async def _poll(task_id: str, heads: dict) -> dict:
    """轮询到终态。上限是一个配置项：录音越长厂商排得越久，不能写死。"""
    max_secs = settings.get_int("ASR_POLL_MAX_SECS") or 300
    start = time.time()
    while True:
        data = await _get(f"{_DASH}/tasks/{task_id}", {"Authorization": heads["Authorization"]}, _timeout())
        out = data.get("output") or {}
        status = out.get("task_status")
        if status == "SUCCEEDED":
            return data
        if status in ("FAILED", "CANCELED", "UNKNOWN"):
            code = out.get("code") or data.get("code") or ""
            if "DOWNLOAD" in str(code).upper():
                raise AsrError(f"{AUDIO_UNAVAILABLE}: 厂商下载不到这段录音（{code}）—— "
                               f"任务式厂商只收公网可下载的 URL")
            raise AsrError(f"{ASR_ERROR}: 任务终态 {status}（{code} {str(out.get('message'))[:200]}）")
        if time.time() - start > max_secs:
            raise AsrError(f"{ASR_TIMEOUT}: 厂商 {max_secs} 秒内没跑完（task_id {task_id}）")
        await asyncio.sleep(min(3.0, max(0.5, max_secs / 60)))


async def _parse_paraformer(body: dict, model: str) -> dict:
    """把厂商那份转写 JSON 收成归一形状（单测钉的就是这里，不联网）。

    transcription_url 是厂商给的一个带签名的临时链接，指向另一份 JSON —— 所以这里
    还有一次下载。它不需要 Authorization（签名在 URL 里），但必须 await：写同步
    httpx.get 会把整个 worker 的事件循环钉住几十毫秒到几秒。
    """
    results = ((body.get("output") or {}).get("results")) or []
    ok = [r for r in results if r.get("transcription_url")]
    if not ok:
        raise AsrError(f"{ASR_ERROR}: 任务成功但没有可取的转写链接 "
                       f"({json.dumps(results)[:200]})")
    segs, texts, duration = [], [], 0
    for item in ok:
        # 厂商在成功时也回 code: "SUCCESS" —— 只把「不是 SUCCESS 的 code」当错误，
        # 否则每个成功的任务都会被自己判成失败。
        code = str(item.get("code") or "SUCCESS").upper()
        if code != "SUCCESS":
            raise AsrError(f"{ASR_ERROR}: {code} {str(item.get('message'))[:120]}")
        doc = await _get(item["transcription_url"], {}, 30.0)
        for tr in (doc.get("transcripts") or []):
            for s in (tr.get("sentences") or []):
                segs.append({"text": s.get("text", ""),
                             "begin_ms": s.get("begin_time"), "end_ms": s.get("end_time"),
                             "speaker_id": s.get("speaker_id")})
            texts.append(tr.get("text", ""))
            duration = max(duration, int(tr.get("content_duration_in_milliseconds") or 0))
    usage = (body.get("usage") or {})
    return _norm("paraformer", model, "\n".join(t for t in texts if t), segs,
                 duration_ms=duration, usage={"duration_seconds": usage.get("duration")})


async def _tencent(audio: dict, opts: dict) -> dict:
    raise AsrError(
        f"{VENDOR_UNAVAILABLE}: 腾讯 ASR 是注册表里的扩展位，还没有可用的调用实现。"
        f"补它需要 TENCENT_SECRET_ID / TENCENT_SECRET_KEY，并且要照它的签名协议另写一份 "
        f"transport —— 现在选它就是把这句话回给你，不会偷偷改用别家。")


_DISPATCH = {"stand_in": _stand_in, "qwen3_asr": _qwen3_asr,
             "paraformer": _paraformer, "tencent": _tencent}


async def transcribe(provider: str, *, data_url: str | None = None, url: str | None = None,
                     opts: dict | None = None) -> dict:
    """派发一次转写，返回归一形状。provider 不在注册表里 = 当场红。"""
    spec = provider_spec(provider)
    if spec["inline"] and not data_url and not url:
        raise AsrError(f"{AUDIO_UNAVAILABLE}: 既没有内联录音也没有 URL")
    if not spec["inline"] and not url:
        raise AsrError(f"{AUDIO_UNAVAILABLE}: 厂商「{spec['label']}」只收公网可下载的 URL，"
                       f"本地上传的录音喂给它（要喂上传件就选内联那家）")
    audio = {"data_url": data_url, "url": url}
    try:
        return await _DISPATCH[provider](audio, dict(opts or {}))
    except AsrError:
        raise
    except Exception as e:
        raise AsrError(_classify(e)) from e


# ---------------------------------------------------------------------------
# 第二步：角色分离
# ---------------------------------------------------------------------------
def diarize(result: dict, speaker_count: int | None = None) -> dict:
    """按说话人聚合归一后的段落。厂商没给标记就留步骤，形状不变、只多两个字段。

    留步骤不是「这一步没跑」：段落照样往下传，回调里照样有这一格。区别写在
    implemented/reason 上，看的人不用猜那段文本是没分还是分不出来。
    """
    segs = result.get("segments") or []
    if not result.get("has_speaker_marks"):
        return {
            "implemented": False,
            "reason": "转写厂商没回说话人标记（内联那一家只回全文），这一段没有可按人拆的依据",
            "speakers": [],
            "segments": segs,
            "speaker_count": 0,
        }
    order: list[int] = []
    buckets: dict[int, dict] = {}
    for s in segs:
        sid = s.get("speaker_id")
        if sid is None:
            continue
        if sid not in buckets:
            buckets[sid] = {"speaker_id": sid, "sentences": [], "chars": 0, "duration_ms": 0}
            order.append(sid)
        b = buckets[sid]
        b["sentences"].append(s["text"])
        b["chars"] += len(s["text"])
        if s.get("begin_ms") is not None and s.get("end_ms") is not None:
            b["duration_ms"] += int(s["end_ms"]) - int(s["begin_ms"])
        b["text"] = " ".join(b["sentences"])
    speakers = [buckets[k] for k in order]
    out = {"implemented": True, "reason": "", "speakers": speakers,
           "speaker_count": len(speakers), "segments": segs}
    if speaker_count and len(speakers) != int(speaker_count):
        # 期望人数和分出来的人数对不上，是要给人看见的事实，不当错误处理
        out["count_mismatch"] = f"你说 {speaker_count} 人，厂商分出 {len(speakers)} 人"
    return out


# ---------------------------------------------------------------------------
# 第三步：热词替换（纯后处理，不打任何厂商）
# ---------------------------------------------------------------------------
def _pair(entry: Any, idx: int) -> tuple[str, str]:
    if not isinstance(entry, dict):
        raise AsrError(f"{ASR_PARSE_FAILED}: 第 {idx + 1} 条热词不是对象，"
                       f"要 {{'wrong': '…', 'right': '…'}}")
    wrong = (entry.get("wrong") or "").strip()
    right = (entry.get("right") or "").strip()
    missing = [n for n, v in (("wrong", wrong), ("right", right)) if not v]
    if missing:
        raise AsrError(f"{ASR_PARSE_FAILED}: 第 {idx + 1} 条热词缺 {' 和 '.join(missing)}，"
                       f"两个字都非空才知道要把什么换成什么")
    return wrong, right


def replace_hotwords(result: dict, hot_words: list | None) -> dict:
    """按热词表逐条替换，带回命中记账和改前改后的对照。

    两个细节决定了替换结果稳不稳定：

    * 按字数从长到短排：两条热词有包含关系时（「科音」和「科音科技」），先换短的
      会把长的拆碎。
    * 一次扫描、不重扫替换产物：分条 for text.replace() 会拿上一轮的输出再找下一
      轮的词，「工牌丢失→工牌遗失」之后「工牌→工作牌」会把刚修好的那截改成
      「工作牌遗失」。用一条 alternation 正则 sub 一次，命中的区间就地消费掉。
    """
    if not hot_words:
        return {"implemented": True, "reason": "", "changed": False,
                "rules": [], "hits": 0, "text": result.get("text", ""),
                "segments": result.get("segments") or []}
    pairs = []
    for i, entry in enumerate(hot_words):
        wrong, right = _pair(entry, i)
        for prev_wrong, prev_right in pairs:
            if prev_wrong == wrong and prev_right != right:
                raise AsrError(f"{ASR_PARSE_FAILED}: 「{wrong}」同时被要求换成"
                               f"「{prev_right}」和「{right}」，两张表打架时替换结果没有确定答案")
        pairs.append((wrong, right))
    pairs.sort(key=lambda p: len(p[0]), reverse=True)
    mapping = dict(pairs)
    pattern = re.compile("|".join(re.escape(w) for w in mapping))

    before = result.get("text", "")
    hits_each = {w: 0 for w in mapping}
    for matched in pattern.findall(before):
        hits_each[matched] += 1
    text = pattern.sub(lambda m: mapping[m.group(0)], before)
    rules = [{"wrong": w, "right": mapping[w], "hits": hits_each[w]} for w in mapping]

    segs, seg_changes = [], 0
    for s in (result.get("segments") or []):
        t = pattern.sub(lambda m: mapping[m.group(0)], s["text"])
        if t != s["text"]:
            seg_changes += 1
        segs.append({**s, "text": t})
    return {"implemented": True, "reason": "", "changed": text != before,
            "rules": rules, "hits": sum(hits_each.values()), "changed_segments": seg_changes,
            "text": text, "segments": segs,
            "before_snippet": before[:60], "after_snippet": text[:60]}
