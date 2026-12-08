# -*- coding: utf-8 -*-
"""上传件的取件尺子：存件在 api/upload.py，取回显示与内联送模型共用这一份。

``uploads/`` 是一个目录混着放的地方 —— PIA 的 xlsx/docx、ASR 的录音、模拟页选的抓图都
写在这儿，而后台口令存在服务同源浏览器的 localStorage 里。所以「哪些后缀能被读走」只在
这里写一次：取回给浏览器看、base64 内联送给视觉模型，都先过 find_image 这一关，松一次
就是上传即 XSS。

网络地址的抓图也收在这一份里（:func:`frame_bytes`）：单画面路径把 URL 交给视觉网关、由
**网关**下载，而 11-20 起宏视给的是我方取不到的内网端点，取图改由**我方**做 —— 下载这一
刀和上传件走的是同一把字节尺子（:data:`MAX_IMAGE_BYTES`），分开写迟早两套上限。
"""
import asyncio
import base64
import re
from pathlib import Path

import httpx

from common import error_codes as ec
from common import outbound

# 上传保存目录（生产建议放配置/环境变量，或换 OSS）
UPLOAD_DIR = Path(__file__).resolve().parent.parent / "uploads"

SERVE_TYPES = {  # 只有这几种后缀能被取回去看，其余一律当作「不是图片」
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp",
}

#: 原图超过这个数就不送给模型：base64 后请求体还要再大 1/3，而 ``/api/upload`` 收的是
#: 50MB —— 手机原图直接选上来会先在这里炸成一句网关错误，不如当场说清尺寸超限。
MAX_IMAGE_BYTES = 8 * 1024 * 1024

_FILE_ID_RE = re.compile(r"\A[0-9a-f]{32}\Z")

#: 取整图的超时。比模型调用短得多：下载不到图属于「图片无法获取」，不该拖满一次视觉调用的额度。
DOWNLOAD_TIMEOUT = httpx.Timeout(15.0, connect=5.0)

#: 边读边封顶的分块：一次最多占这么多内存，累计过 :data:`MAX_IMAGE_BYTES` 当场断。
_DOWNLOAD_CHUNK = 256 * 1024


def looks_like_file_id(file_id: str) -> bool:
    """是不是 uuid4 那 32 位十六进制 —— 拼路径之前先过这一关，也挡住 glob 元字符。"""
    return bool(_FILE_ID_RE.match(file_id or ""))


def find_image(file_id: str) -> tuple[Path, str] | None:
    """uploads/ 里这个上传件 → ``(路径, MIME)``；id 不合法、不是图片后缀、或没这个件回 ``None``。"""
    if not looks_like_file_id(file_id):
        return None
    hit = next((p for p in sorted(UPLOAD_DIR.glob(f"{file_id}.*"))
                if p.suffix.lower() in SERVE_TYPES), None)
    return (hit, SERVE_TYPES[hit.suffix.lower()]) if hit else None


async def image_data_url(file_id: str) -> str | None:
    """上传件 → 视觉接口认的 base64 内联图片；没这个件回 ``None``，超限抛 IMAGE_UNAVAILABLE。

    上传件没有公网地址：把 ``http://127.0.0.1:8000/api/upload/<id>`` 发给视觉网关只会得到
    「图片无法获取」，所以送模型这一路必须读字节内联。读盘走线程，几 MB 的图不卡事件循环。
    """
    hit = find_image(file_id)
    if hit is None:
        return None
    path, mime = hit
    size = path.stat().st_size
    if size > MAX_IMAGE_BYTES:
        raise ec.AlarmError(ec.IMAGE_UNAVAILABLE,
                            f"图片 {size // 1024} KB 超过 {MAX_IMAGE_BYTES // 1024 // 1024}MB，"
                            "先压到 1~2MB 再选（识别不需要原始分辨率）")
    data = await asyncio.to_thread(path.read_bytes)
    return f"data:{mime};base64," + base64.b64encode(data).decode()


async def fetch_image_bytes(image_url: str, image_file_id: str = "") -> bytes:
    """要送模型的那张图 → 原始字节：本地上传件从 ``uploads/`` 读，公网地址由我方下载。

    取不到一律 ``IMAGE_UNAVAILABLE``，不静默重试、也不降级成「没看到图」。错误文案按状态码
    分四类写在下载这一步，不交给 ``classify_exc``：那一套是给模型网关的异常归类的，拿它判
    我方自己的下载，403 会变成「模型调用失败」，宏视按码分支就去查模型侧了，而这里该查的是取图。
    """
    if image_file_id:
        hit = find_image(image_file_id)
        if hit is None:
            raise ec.AlarmError(ec.IMAGE_UNAVAILABLE,
                                f"uploads/ 里没有这个 file_id 的图片件（{image_file_id}）")
        path, _mime = hit
        if path.stat().st_size > MAX_IMAGE_BYTES:
            raise ec.AlarmError(ec.IMAGE_UNAVAILABLE,
                                f"整图超过 {MAX_IMAGE_BYTES // 1024 // 1024}MB，切片要先解像素，"
                                "先压到 1~2MB 再推")
        return await asyncio.to_thread(path.read_bytes)
    # 出站闸：地址是调用方给的，而我方这台机器在云上带实例角色 —— 元数据端点回的就是这台
    # 机器的临时凭证。判据里**不禁** CGNAT 100.64/10，因为宏视的抓图就是 OSS 内网端点
    # （100.118.28.x），只点杀 100.100.0.0/16，见 common/outbound.py 顶部那段实测。
    problem = await outbound.check(image_url)
    if problem:
        raise ec.AlarmError(ec.IMAGE_UNAVAILABLE, f"抓图地址不取：{problem}")
    try:
        # 不跟随重定向：一个公网地址回 302 到元数据端点，就把上面那道闸绕过去了。
        async with httpx.AsyncClient(timeout=DOWNLOAD_TIMEOUT,
                                     follow_redirects=False) as client:
            async with client.stream("GET", image_url) as resp:
                code = resp.status_code
                if 300 <= code < 400:
                    raise ec.AlarmError(
                        ec.IMAGE_UNAVAILABLE,
                        f"抓图地址回了 {code} 重定向，我方不代跟：请直接给最终地址")
                resp.raise_for_status()
                # 边读边封顶：先把整个 body 读进内存再比长度，等于让人用一个超大响应顶我方内存。
                chunks: list[bytes] = []
                total = 0
                async for chunk in resp.aiter_bytes(_DOWNLOAD_CHUNK):
                    total += len(chunk)
                    if total > MAX_IMAGE_BYTES:
                        raise ec.AlarmError(
                            ec.IMAGE_UNAVAILABLE,
                            f"抓图超过 {MAX_IMAGE_BYTES // 1024 // 1024}MB（已收 {total // 1024} KB 就断了）")
                    chunks.append(chunk)
                body = b"".join(chunks)
    except ec.AlarmError:
        raise
    except httpx.HTTPStatusError as e:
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
    return body


#: 图片文件头 → (规范扩展名, mime)。只认这五种，视觉接口才收；其余一律不当图。
_IMAGE_MAGIC: tuple[tuple[bytes, str, str], ...] = (
    (b"\xff\xd8\xff", "jpg", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", "png", "image/png"),
    (b"GIF87a", "gif", "image/gif"),
    (b"GIF89a", "gif", "image/gif"),
    (b"BM", "bmp", "image/bmp"),
)


def sniff_image(data: bytes) -> tuple[str, str] | None:
    """从**文件头**认这张图的真格式，回 ``(扩展名, mime)``；认不出回 ``None``。

    为什么放在这里而不是上传口自己写一份：抓取那一路（:func:`fetch`）已经按内容判过，
    上传口以前只看扩展名 —— 于是空文件、`not an image` 改名 .jpg、纯 .txt 全被收下并
    拿到 ``file_id``（12-08 DEV 用例 TC-IFC-040 实测三个都 ``ok=true``）。坏图落盘之后
    才在识别那一步炸，钱已经花了、盘也占了，而调用方拿到的是一个"成功"的 file_id。
    WebP 不在内：它要求 ``RIFF....WEBP`` 八个字节两头都算，单独走下面那条分支。
    """
    head = bytes(data or b"")[:12]
    for magic, ext, mime in _IMAGE_MAGIC:
        if head.startswith(magic):
            return ext, mime
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp", "image/webp"
    return None


def data_url(jpeg_bytes: bytes, mime: str = "image/jpeg") -> str:
    """字节 → 视觉接口认的 base64 内联图片（切片那层送每片时也用它）。"""
    return f"data:{mime};base64," + base64.b64encode(jpeg_bytes).decode()


def measure_data_url(data_url: str) -> tuple[int, int] | None:
    """内联那张图的**真实宽高**（读文件头，不解码像素）；读不出就回 ``None``。

    为什么要有这一格：``pixel_bbox`` 以前只在调用方自己声明 ``image_width/height`` 时才给，
    而图是**我方下载**的 —— 尺寸本来就是我们手里的事实，不该等对方补。对方不声明也能给像素框；
    对方声明错了（拼接图、缩放后再推）也能当场看出来差在哪。
    ``Image.open`` 只看文件头就返回 ``size``，代价是微秒级，不碰 :func:`slice_frame`
    那条「先按像素拒再解码」的闸门。
    """
    import io

    from PIL import Image

    raw = str(data_url or "")
    if not raw.startswith("data:") or "," not in raw:
        return None
    try:
        data = base64.b64decode(raw.split(",", 1)[1])
        with Image.open(io.BytesIO(data)) as src:
            w, h = src.size
    except Exception:  # noqa: BLE001 - 读不出尺寸不是失败理由，回 None 让对方那份继续走
        return None
    return (int(w), int(h)) if w and h else None
