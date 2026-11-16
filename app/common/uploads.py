# -*- coding: utf-8 -*-
"""上传件的取件尺子：存件在 api/upload.py，取回显示与内联送模型共用这一份。

``uploads/`` 是一个目录混着放的地方 —— PIA 的 xlsx/docx、ASR 的录音、模拟页选的抓图都
写在这儿，而后台口令存在服务同源浏览器的 localStorage 里。所以「哪些后缀能被读走」只在
这里写一次：取回给浏览器看、base64 内联送给视觉模型，都先过 find_image 这一关，松一次
就是上传即 XSS。
"""
import asyncio
import base64
import re
from pathlib import Path

from common import error_codes as ec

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