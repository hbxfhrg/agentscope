# -*- coding: utf-8 -*-
"""双目/多目拼接图：按固定比例切子图、逐片送识别、目标框还原到整图。

出处是 11-12 调研会议纪要技术接口段「多镜头处理：存在双目/多目摄像头，图片为多个画面
拼接（如上下叠加），比例固定，需 AI 侧按规则裁剪或识别」，配套要宏视给的是同一份纪要
任务第 8 项「提供多镜头（双目/三目等）的样例图片」。样张至今没到位（计划里的宏视依赖
D10 那一行仍是「待宏视提供」），所以这一层按**等分行列**实现：请求里声明几行几列，
程序照比例切，不猜任何具体设备的画面比例、留边或分隔黑缝。真样张到位后如果拼接不是
等分，改的是这里的切法，接口形状与对外字段都不用动。

为什么值得单独切一次再送：拼接图里每个画面只占整图的一部分像素，视觉网关收到大图会先
缩到输入预算内再认，缩完每片的实际分辨率比单目机还低；分开送则每一片独享一次输入预算。
代价是**一条报警变成 N 次视觉调用**，钱和并发都乘 N，四目就是四倍 —— 所以这一路只在
宏视明确声明布局时才走，不传就还是原来的单画面路径，一次调用、出口字段一个不多。

坐标口径：模型只知道自己手里那张子图，回的是子图内的 0~1；本层换算回整图的 0~1
（:func:`remap_bbox`），三个出口的 ``targets[].bbox`` 仍然是「整图归一化」这一个意思，
宏视乘显示宽高就是像素框 —— 和单画面同一把尺子，不新增字段、也不改现有字段的含义。

下载这一刀是新出现的：单画面路径把 URL 原样交给视觉网关，图是**网关**去下载的；切片要
先解像素，只能**我方**把整图取回来。因此多目设备的报警地址必须能被我方出口 IP 直接下载
（预签名有效期与白名单口径见对接确认单第 3 节第 2 条，那条今天就要宏视答复）。
"""
from __future__ import annotations

import asyncio
import base64
import io
from typing import Any, Awaitable, Callable

import httpx

from common import error_codes as ec
from common import settings, uploads

#: 一条报警最多切成几片。双目/三目/四目是值守摄像头的现有形态；再多的画面既不可能是
#: 同一台设备，也只能是把好几台拼在一张图上，那种图按多台设备分别上报才对。
TILE_LIMIT = 4

#: 整图字节上限，与 ``uploads.MAX_IMAGE_BYTES`` 同一把尺子：切片要先解像素，超大图在
#: 解码那一步就把 worker 线程占住几秒，不如当场说清超限。
MAX_FRAME_BYTES = uploads.MAX_IMAGE_BYTES

#: 取整图的超时。比模型调用短得多：下载不到图属于「图片无法获取」，不该拖满一次视觉调用的额度。
DOWNLOAD_TIMEOUT = httpx.Timeout(15.0, connect=5.0)

#: 送给模型的子图内联格式。视觉接口收 data URL（本地上传件那条路今天就在用同一种写法）。
_TILE_MIME = "image/jpeg"
_TILE_QUALITY = 90


# ---------------------------------------------------------------------------
# 一、入参里的画面布局
# ---------------------------------------------------------------------------

def grid_of(raw: Any) -> tuple[int, int] | None:
    """报文里的 ``frame_layout`` → ``(rows, cols)``；``None`` = 单画面，走原来的路径。

    没传、传空、或 1×1 都算单画面：1×1 说的是「这张图就一个画面」，那就没必要为它下载
    一次整图再原样切回去。行列数不合规（不是正整数、乘积超过 :data:`TILE_LIMIT`）当场拒，
    不能当没传 —— 静默按整图跑一次，回给宏视的是「这条认过了」，而它其实只看了一眼挤在一起
    的两个画面，那正是这一刀要解决的问题。
    """
    if raw is None or raw == "" or raw == {}:
        return None
    if isinstance(raw, str):
        # 看板直投 JSON 时有人写成 "2x1" 这种口语；行列都认，顺序按「行×列」
        parts = raw.lower().replace(" ", "").split("x")
        if len(parts) != 2:
            raise _bad_layout(f"frame_layout 要的是 {{\"rows\": 2, \"cols\": 1}}，收到 {raw!r}")
        raw = {"rows": parts[0], "cols": parts[1]}
    if not isinstance(raw, dict):
        raise _bad_layout(f"frame_layout 要的是 {{\"rows\": 2, \"cols\": 1}}，收到 {type(raw).__name__}")
    rows, cols = _positive(raw.get("rows")), _positive(raw.get("cols"))
    if rows is None or cols is None:
        raise _bad_layout(f"frame_layout 的 rows/cols 都要是正整数，收到 {raw!r}")
    if rows == 1 and cols == 1:
        return None
    if rows * cols > TILE_LIMIT:
        raise _bad_layout(f"画面切成 {rows}×{cols} = {rows * cols} 片，超过上限 {TILE_LIMIT} 片"
                          f"（一条报警要打 {rows * cols} 次视觉调用，四倍已经是四倍钱和四倍并发）")
    return rows, cols


def _positive(v) -> int | None:
    try:
        n = int(v)
    except (TypeError, ValueError):
        return None
    return n if n > 0 and str(v).strip() == str(n) else None


def _bad_layout(why: str) -> ec.AlarmError:
    return ec.AlarmError(ec.FIELD_MISSING, f"入参不符合约定：{why}")


# ---------------------------------------------------------------------------
# 二、取整图字节、切子图
# ---------------------------------------------------------------------------

async def frame_bytes(image_url: str, image_file_id: str = "") -> bytes:
    """整图字节：公网地址由我方下载，本地上传件从 ``uploads/`` 读。取不到抛 IMAGE_UNAVAILABLE。"""
    if image_file_id:
        hit = uploads.find_image(image_file_id)
        if hit is None:
            raise ec.AlarmError(ec.IMAGE_UNAVAILABLE,
                                f"uploads/ 里没有这个 file_id 的图片件（{image_file_id}）")
        path, _mime = hit
        if path.stat().st_size > MAX_FRAME_BYTES:
            raise ec.AlarmError(ec.IMAGE_UNAVAILABLE,
                                f"整图超过 {MAX_FRAME_BYTES // 1024 // 1024}MB，切片要先解像素，"
                                "先压到 1~2MB 再推")
        return await asyncio.to_thread(path.read_bytes)
    try:
        async with httpx.AsyncClient(timeout=DOWNLOAD_TIMEOUT, follow_redirects=True) as client:
            resp = await client.get(image_url)
            resp.raise_for_status()
            body = resp.content
    except httpx.HTTPStatusError as e:
        # 取图失败的码写在下载这一步，不交给 ``classify_exc``：那一套是给模型网关的异常
        # 归类的，拿它判我方自己的下载，403 会变成「模型调用失败」，宏视按码分支就去查
        # 模型侧了，而这里该查的是取图。文案按状态码分四类，一句里不混两种原因——
        # 「或出口 IP 没加白」那种并列表述会让人去查一个与本问题无关的东西。
        code = e.response.status_code
        why = {401: "签名缺失或已失效",
               403: "预签名已过期，或该对象不允许匿名 GET",
               404: "对象不存在（路径里的 %2F 之类转义被解掉了也会 404）"}.get(
            code, f"回 HTTP {code}")
        raise ec.AlarmError(
            ec.IMAGE_UNAVAILABLE, f"我方下载抓图失败：{why}") from e
    except httpx.TimeoutException as e:
        raise ec.AlarmError(
            ec.IMAGE_UNAVAILABLE,
            f"我方下载抓图超时（连接 {DOWNLOAD_TIMEOUT.connect:.0f} 秒、"
            f"整体 {DOWNLOAD_TIMEOUT.read:.0f} 秒）") from e
    except httpx.RequestError as e:
        # 连不上和 DNS 解析失败都归这一类：对 OSS 内网端点来说，答案不是「加白名单」，
        # 而是「我方这台机器和 bucket 是不是同一个地域」。
        raise ec.AlarmError(
            ec.IMAGE_UNAVAILABLE,
            f"我方连不到这个地址（{type(e).__name__}）：内网端点只在同地域内网可路由"
            "（本部署在 cn-hangzhou）；跨地域内网端点、或必须带鉴权头才给图的地址，"
            "请改用同地域内网端点或公网端点") from e
    except Exception as e:  # noqa: BLE001
        raise ec.AlarmError(ec.IMAGE_UNAVAILABLE,
                            f"我方下载抓图失败（{type(e).__name__}: {e}）") from e
    if not body:
        raise ec.AlarmError(ec.IMAGE_UNAVAILABLE, "抓图地址回的是空内容（0 字节）")
    if len(body) > MAX_FRAME_BYTES:
        raise ec.AlarmError(ec.IMAGE_UNAVAILABLE,
                            f"抓图 {len(body) // 1024} KB 超过 {MAX_FRAME_BYTES // 1024 // 1024}MB")
    return body


def tile_rects(width: int, height: int, rows: int, cols: int) -> list[list[float]]:
    """整图尺寸 → 每片在**整图里的位置**，用 0~1 表示 ``[x0, y0, 片宽, 片高]``。

    像素切分按整数除法，除不尽时余数给最后一片，保证整张图一个像素都不丢：宁可某片比别人
    宽一两个像素，也不能让两片接缝中间留出一条谁都没看过的带子 —— 那正是「明明有人却报
    没事件」的形态。用比例而不是像素矩形回值，是为了让坐标还原只做一次乘加，不必再拿整图
    宽高去除（那要求还原这一步还知道原始尺寸，而尺寸在切片之后已经不参与任何计算）。
    """
    out = []
    for r in range(rows):
        y0, y1 = height * r // rows, height * (r + 1) // rows
        for c in range(cols):
            x0, x1 = width * c // cols, width * (c + 1) // cols
            out.append([x0 / width, y0 / height, (x1 - x0) / width, (y1 - y0) / height])
    return out


def slice_frame(data: bytes, rows: int, cols: int) -> tuple[list[bytes], list[list[float]]]:
    """整图字节 → ``(每片的 JPEG 字节, 每片的整图位置)``。

    ``convert("RGB")`` 是为 PNG 带 alpha、灰度图这类存不回 JPEG 的输入：存不回 JPEG 的话
    视觉网关只会回一句图片无法解析，而原因出在我们这一步。

    **先按像素拒，再解码**：这一步占的是内存，不是磁盘。字节闸门（``MAX_IMAGE_BYTES``）
    量的是编码后的大小，一张 0.3 MB 的 PNG 可以有 1 亿像素、解码要吃 286 MB，字节上完全
    合规。所以这里在 ``load()`` 之前先读 ``src.size``（PIL 只看文件头，不解码）比一遍
    :data:`settings` 里那格「多目切片允许的最大像素」，超了当场 ``IMAGE_UNAVAILABLE`` ——
    宁可拒一条，也不让 worker 线程把整台机器吃满。PIL 自带的 8900 万阈值不能用：它超限时
    只发一条警告，图照样解，等于没拦。

    图像对象一律 ``with`` 关掉。今天靠引用计数也会释放（实测 400 次切片后存活对象为 0），
    但异常路径与引用环会把释放时机交给 GC；栅格是原生内存，早一毫秒关比赌 GC 时机好。
    """
    from PIL import Image  # 只有真走多目这一路才需要，单画面路径不碰这个依赖

    limit = int(settings.get_int("ALARM_MAX_FRAME_PIXELS"))
    with Image.open(io.BytesIO(data)) as src:
        w, h = src.size
        pixels = w * h
        if pixels > limit:
            raise ec.AlarmError(
                ec.IMAGE_UNAVAILABLE,
                f"抓图像素 {pixels / 1e6:.0f}M（{w}×{h}）超过切片上限 "
                f"{limit / 1e6:.0f}M；解码要占约 {pixels * 3 / 1048576:.0f} MB 内存，"
                "请设备侧先压缩再推（模型侧每图最多 1678 万像素，超出部分本来也不参与识别）")
        src.load()
        rects = tile_rects(w, h, rows, cols)
        pieces = []
        for (x0, y0, rw, rh) in rects:
            box = (int(x0 * w), int(y0 * h), int((x0 + rw) * w), int((y0 + rh) * h))
            buf = io.BytesIO()
            with src.crop(box) as crop:
                with crop.convert("RGB") as rgb:
                    rgb.save(buf, format="JPEG", quality=_TILE_QUALITY)
            pieces.append(buf.getvalue())
    return pieces, rects


def data_url(png_or_jpeg: bytes) -> str:
    return f"data:{_TILE_MIME};base64," + base64.b64encode(png_or_jpeg).decode()


# ---------------------------------------------------------------------------
# 三、坐标还原与结果合并
# ---------------------------------------------------------------------------

def remap_bbox(bbox: list[float], rect: list[float]) -> list[float] | None:
    """子图内的 0~1 框 → 整图的 0~1 框（``rect`` 是那片在整图里的 ``[x0, y0, 宽, 高]``）。

    模型只知道自己手里那张子图，回的比例是相对那一片的。乘回那片的宽高、再加上那片的左上角
    就是整图坐标；越界一律夹到 0~1，因为夹之前那条框已经过 ``core.bbox_to_unit`` 的形状校验，
    越界只可能来自切片比例的四位小数舍入，不值得为它丢掉一个真目标。
    """
    if not (isinstance(bbox, list) and len(bbox) == 4
            and all(isinstance(v, (int, float)) for v in bbox)):
        return None
    x0, y0, rw, rh = rect
    bx1, by1, bx2, by2 = bbox
    out = [x0 + bx1 * rw, y0 + by1 * rh, x0 + bx2 * rw, y0 + by2 * rh]
    return [round(min(max(v, 0.0), 1.0), 4) for v in out]


def place_label(idx: int, rows: int, cols: int) -> str:
    """第 idx 片在哪儿，给人看的词：上下叠加说「上半/下半」，比「第 2 片」更容易核对。"""
    r, c = divmod(idx, cols)
    if rows == 1 and cols == 2:
        return ["左半", "右半"][c]
    if cols == 1 and rows == 2:
        return ["上半", "下半"][r]
    if rows == 2 and cols == 2:
        return ["左上", "右上", "左下", "右下"][idx]
    return f"第 {idx + 1} 片"


def merge_tiles(perceptions: list[dict], rects: list[list[float]],
                rows: int, cols: int) -> dict:
    """几片的感知结果 → 一份和单画面同形的感知结果（字段一个不多、一个不少）。

    合并规则都是「按片如实汇总」，不做任何跨片判断：
      * ``scene``：出现最多的那个非「其他」场景，打平按片的先后 —— 认得出哪一片算哪片；
      * ``has_valuable_target`` / ``detected_events`` / ``dropped_events``：有一片算有、
        并集按片序去重。标签值域清洗在每片里已经做过（``core.perceive`` 内），这里不重做；
      * ``targets``：框还原到整图后按片序接起来，不跨片去重 —— 同一个人在两片里都出现是
        设备视野重叠的事，程序按框猜「是不是同一个」只会把两个真目标并成一个假目标；
      * ``summary`` / ``rationale``：每片原话前面冠一个位置词再用分号接起来。不重写成一句
        通顺的话：那是又一次模型调用，而且改写了模型的原话，核对依据就断了。
    """
    scenes = [p.get("scene") for p in perceptions if p.get("scene") not in (None, "", "其他")]
    events: list[str] = []
    dropped: list[str] = []
    targets: list[dict] = []
    summaries: list[str] = []
    rationales: list[str] = []
    has_target = False
    for i, p in enumerate(perceptions):
        for key, bucket in (("detected_events", events), ("dropped_events", dropped)):
            for e in p.get(key) or []:
                if e not in bucket:
                    bucket.append(e)
        for t in p.get("targets") or []:
            box = remap_bbox(t.get("bbox"), rects[i])
            if box is None:
                continue
            targets.append({"label": t.get("label", ""), "bbox": box,
                            "confidence": t.get("confidence", 0.5)})
        if p.get("has_valuable_target"):
            has_target = True
        if p.get("summary"):
            summaries.append(f"{place_label(i, rows, cols)}：{p['summary']}")
        if p.get("rationale"):
            rationales.append(f"{place_label(i, rows, cols)}：{p['rationale']}")
    return {
        "scene": max(scenes, key=scenes.count) if scenes else "其他",
        "has_valuable_target": has_target,
        "detected_events": events,
        "dropped_events": dropped,
        "targets": targets,
        "summary": "；".join(summaries),
        "rationale": "；".join(rationales),
    }


# ---------------------------------------------------------------------------
# 四、编排：下载 → 切片 → 逐片调用 → 还原合并
# ---------------------------------------------------------------------------

async def perceive_stitched(image_url: str, image_file_id: str, grid: tuple[int, int], *,
                            perceive: Callable[..., Awaitable[dict]],
                            region: str | None = None,
                            usage_out: dict | None = None,
                            **llm: Any) -> dict:
    """拼接图 → 一份整图口径的感知结果。异常一律用 :class:`common.error_codes.AlarmError` 出去。

    ``perceive`` 由调用方注入（流程那一步传进来的是 ``alarm_core.perceive``）：这个模块
    不 import 视觉核心，切片与还原的测线和真模型测线因此都能各自把桩打在合适的那一层。

    逐片**并发**调用：一条报警的时延预算和单画面一样（纪要里宏视要的是「70% 请求 10 秒内」），
    串行四片就变成四次模型耗时相加。并发不把 worker 槽位乘 N —— 一条任务占一个槽，
    多占的是同一档位上的视觉请求数，容量口径由 ``TILE_LIMIT`` 和请求里的布局决定。

    有一片出事就整条判失败，不返回「其余片都看了」的半成品：宏视按结果决定提不提醒，
    少一片等于对那一半画面下了「没有异常」的结论，而那份结论是假的（确认单里
    ``AI_PARSE_FAILED`` 那一条写的就是「当这条没结论处理，别当画面里没有异常」）。
    失败前发出的其余调用照样花钱，账记在 ``usage_out`` 那个桶里，步骤的失败信封带得出去。
    """
    rows, cols = grid
    data = await frame_bytes(image_url, image_file_id)
    pieces, rects = await asyncio.to_thread(slice_frame, data, rows, cols)
    bucket: dict = usage_out if usage_out is not None else {}

    async def one(piece: bytes) -> dict:
        # 每片一次完整感知：值域清洗、Schema 回灌重试、换备用档，全都复用 core.perceive
        # 那一套，不在这里另写一份——两处各写一遍的话，「切片路径」和「单画面路径」的
        # 判定口径迟早分家，而宏视看到的字段是同一份。
        return await perceive(data_url(piece), region=region, usage_out=bucket, **llm)

    got = await asyncio.gather(*(one(p) for p in pieces), return_exceptions=True)
    bad = next((g for g in got if isinstance(g, BaseException)), None)
    if bad is not None:
        if isinstance(bad, ec.AlarmError):
            raise bad
        raise ec.classify_exc(bad) if isinstance(bad, Exception) else bad
    merged = merge_tiles(list(got), rects, rows, cols)
    models = [g.get("model") for g in got if g.get("model")]
    merged["model"] = "/".join(dict.fromkeys(models))
    merged["usage"] = bucket
    merged["tiles"] = {"rows": rows, "cols": cols, "calls": len(pieces)}
    return merged
