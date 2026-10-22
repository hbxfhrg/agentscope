"""POST /api/upload — 文件上传，保存到本地 uploads/ 目录。

模板要点：
    - 参数用 UploadFile + File(...)，multipart/form-data 表单上传；
    - 文件名用 uuid 重命名，防重名 + 防路径穿越（不信任客户端文件名）；
    - 保留原始扩展名，方便下游按类型处理；
    - 返回统一信封（common.result）。
"""
import asyncio
import uuid
from pathlib import Path

from fastapi import APIRouter, File, UploadFile

from common.result import ok_envelope, fail_envelope

router = APIRouter()

# 上传保存目录（生产建议放配置/环境变量，或换 OSS）
UPLOAD_DIR = Path(__file__).resolve().parent.parent / "uploads"
MAX_SIZE = 50 * 1024 * 1024  # 50MB 上限


@router.post("/api/upload")
async def upload(file: UploadFile = File(...)) -> dict:
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

    data = await file.read()
    if len(data) > MAX_SIZE:
        return fail_envelope(f"文件过大（>50MB）: {len(data)} bytes")

    # 不信任客户端文件名：uuid 重命名，仅保留安全扩展名
    suffix = Path(file.filename or "").suffix[:16]  # 扩展名也限长
    file_id = uuid.uuid4().hex
    save_path = UPLOAD_DIR / f"{file_id}{suffix}"

    # 异步写盘，不阻塞事件循环
    await asyncio.to_thread(save_path.write_bytes, data)

    return ok_envelope({
        "file_id": file_id,
        "filename": file.filename,      # 原始文件名（仅记录用）
        "size": len(data),
        "content_type": file.content_type,
        "saved_path": str(save_path),
    }, valuetype="json")
