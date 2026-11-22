"""POST /api/upload — 文件上传，保存到本地 uploads/ 目录。

模板要点：
    - 参数用 UploadFile + File(...)，multipart/form-data 表单上传；
    - 文件名用 uuid 重命名，防重名 + 防路径穿越（不信任客户端文件名）；
    - 保留原始扩展名，方便下游按类型处理；
    - 返回统一信封（common.result）。

GET /api/upload/{file_id} 把上传件回给浏览器显示，三条约束都是收口：

    1. file_id 只认 uuid4 那 32 位十六进制，不接受客户端给的文件名 —— 拼路径这一步
       没有可注入的余地；
    2. 只放图片后缀。PIA 和 ASR 往同一个目录里塞过 xlsx / docx / wav，如果把整个
       uploads/ 静态挂出去，某天传进来的 .html 或 .svg 就会以本服务同源的身份被当页面
       执行 —— 上传即 XSS，而后台管理页把口令存在同源 localStorage 里，一执行就读走了；
    3. 不进 /openapi.json。对外契约里上传那条只有 POST /api/upload，交付给宏视的那份
       接口文档（现生成，仓库里不留）不该因为模拟页取图多一个口。
"""
import asyncio
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, File, Response, UploadFile

from ._auth import require_feature
from common import uploads
from common.result import ok_envelope, fail_envelope

router = APIRouter()

MAX_SIZE = 50 * 1024 * 1024  # 50MB 上限


@router.post("/api/upload", dependencies=[Depends(require_feature("sim"))])
async def upload(file: UploadFile = File(...)) -> dict:
    uploads.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

    data = await file.read()
    if len(data) > MAX_SIZE:
        return fail_envelope(f"文件过大（>50MB）: {len(data)} bytes")

    # 不信任客户端文件名：uuid 重命名，仅保留安全扩展名
    suffix = Path(file.filename or "").suffix[:16]  # 扩展名也限长
    file_id = uuid.uuid4().hex
    save_path = uploads.UPLOAD_DIR / f"{file_id}{suffix}"

    # 异步写盘，不阻塞事件循环
    await asyncio.to_thread(save_path.write_bytes, data)

    return ok_envelope({
        "file_id": file_id,
        "filename": file.filename,      # 原始文件名（仅记录用）
        "size": len(data),
        "content_type": file.content_type,
        "saved_path": str(save_path),
    }, valuetype="json")


@router.get("/api/upload/{file_id}", include_in_schema=False)
async def fetch_uploaded(file_id: str):
    """按 file_id 把上传件取回来给浏览器显示（模拟 H5 页选的本地图走这条）。

    读不到就回 JSON 信封：`<img>` 解不出图会打 error，前端那句「uploads/ 里已经不在了」
    就是拿这个当信号，不用在这里编一个假状态码。
    """
    if not uploads.looks_like_file_id(file_id):
        return fail_envelope("file_id 不是 32 位十六进制", code="INVALID_FILE_ID")
    hit = uploads.find_image(file_id)
    if hit is None:
        return fail_envelope(f"uploads/ 里没有 file_id={file_id} 的图片件",
                             code="FILE_NOT_FOUND")
    path, mime = hit
    data = await asyncio.to_thread(path.read_bytes)
    return Response(
        content=data,
        media_type=mime,
        headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"},
    )
