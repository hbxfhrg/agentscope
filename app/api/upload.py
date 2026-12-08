"""POST /api/upload — 文件上传，保存到本地 uploads/ 目录。

模板要点：
    - 参数用 UploadFile + File(...)，multipart/form-data 表单上传；
    - 文件名用 uuid 重命名，防重名 + 防路径穿越（不信任客户端文件名）；
    - 保留原始扩展名，方便下游按类型处理；
    - 返回统一信封（common.result）。

GET /api/upload/{file_id} 把上传件回给浏览器显示，四条约束都是收口：

    1. file_id 只认 uuid4 那 32 位十六进制，不接受客户端给的文件名 —— 拼路径这一步
       没有可注入的余地；
    2. 只放图片后缀。PIA 和 ASR 往同一个目录里塞过 xlsx / docx / wav，如果把整个
       uploads/ 静态挂出去，某天传进来的 .html 或 .svg 就会以本服务同源的身份被当页面
       执行 —— 上传即 XSS，而后台管理页把口令存在同源 localStorage 里，一执行就读走了；
    3. 不进 /openapi.json。对外契约里上传那条只有 POST /api/upload，交付给宏视的那份
       接口文档（现生成，仓库里不留）不该因为模拟页取图多一个口；
    4. 带凭证才给（:func:`require_identified`）。件本身是**系统级共享**的：登录进来的
       账号都能读别人上传的件，这是定的口径，不做按家隔离。不收这一条的是「匿名」——
       没配全局密钥的部署上，父路由那道门是直通的，等于任何路人拿个 id 就能读客户材料。

写入侧（POST）跟着收两处（11-26 报告第 8 条）：不再回显服务器绝对路径，字节边读边封顶，
而不是先把整个请求体读进内存再比长度；脚本/可执行类后缀当场拒 —— 读侧那表白名单只管
图片，客户真要传的是 xlsx/docx/录音/图，这两类之外没有留下来的理由。
"""
import asyncio
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, File, Request, Response, UploadFile

from ._auth import require_feature, require_identified
from . import _rate as rate
from common import uploads
from common.result import ok_envelope, fail_envelope

router = APIRouter()

MAX_SIZE = 50 * 1024 * 1024  # 50MB 上限
#: 边读边封顶时的分块大小：一次最多占这么多内存。
_CHUNK = 1024 * 1024

#: 后缀里「声称是图片」的那些 —— 只有这些要走文件头校验（判据见 uploads.sniff_image）。
#: 名单外的一律当材料件：`.txt`/`.docx`/录音是 pia_docs 与 ASR 真在收的，不能按图片标准拒。
_IMAGE_SUFFIXES = {"jpg", "jpeg", "png", "gif", "bmp", "webp"}

#: 落盘侧的后缀黑名单。判据不是「危险后缀大全」，而是「这条链路上没有任何一环会读它」：
#: pia_docs 收 office/文本/图片，ASR 收录音，模拟页收图片 —— 下面这些一个都不在里面，
#: 而 uploads/ 与服务同源，落一个 .html 进去就是给 XSS 备好的料。
REFUSED_SUFFIXES = {
    ".html", ".htm", ".xhtml", ".svg", ".js", ".mjs", ".jsx", ".ts", ".tsx",
    ".php", ".phtml", ".asp", ".aspx", ".jsp", ".cgi", ".pl",
    ".exe", ".dll", ".com", ".bat", ".cmd", ".ps1", ".vbs", ".jar", ".sh",
}


def _refuse_suffix(suffix: str) -> str | None:
    """后缀落在黑名单里 → 回一句给人看的话；否则 ``None``。双后缀按**最后一段**判（``a.png.html`` 拒）。"""
    low = (suffix or "").lower()
    if low in REFUSED_SUFFIXES:
        return f"这种后缀的文件不落 uploads/（收到 {low}）：这里只存材料类文件"
    return None


@router.post("/api/upload", dependencies=[Depends(require_feature("sim")),
                                          Depends(require_identified)])
async def upload(request: Request, file: UploadFile = File(...)) -> dict:
    # 先问额度：一张图最高 50 MB，挡在落盘之前才省得下盘和之后的模型调用。
    blocked = rate.guard(request, "config")
    if blocked is not None:
        return blocked
    uploads.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

    # 不信任客户端文件名：uuid 重命名，仅保留安全扩展名
    suffix = Path(file.filename or "").suffix[:16]  # 扩展名也限长
    refused = _refuse_suffix(suffix)
    if refused:
        return fail_envelope(refused)

    # 边读边封顶：上一版 ``await file.read()`` 先把整个请求体吃进内存再比长度，
    # 于是「50MB 上限」只挡住了落盘，没挡住有人用大 body 顶内存。
    buf = bytearray()
    while True:
        chunk = await file.read(_CHUNK)
        if not chunk:
            break
        buf += chunk
        if len(buf) > MAX_SIZE:
            return fail_envelope(f"文件过大（>{MAX_SIZE // 1024 // 1024}MB）")
    data = bytes(buf)

    # 内容校验在落盘之前（12-08 DEV 用例 TC-IFC-040 备注：「空文件/伪装扩展名被接受，
    # 服务端未做文件校验」）。坏图一旦落盘就拿到一个「成功」的 file_id，等到识别那步才炸
    # —— 钱花了、盘占了、调用方还以为传对了。
    # 范围按用例期望收：**只在后缀声称是图片时**才查文件头。.txt / .docx / 录音是
    # pia_docs 与 ASR 真要收的材料件，拒掉就是拿一条用例把另一条链路砸了；
    # 读侧本来就只白名单图片，材料件落在那儿也读不出来。
    if not data:
        return fail_envelope("文件是空的（0 字节）：空件不落 uploads/，链路上没有一环会读它")
    claims_image = (suffix or "").lower().lstrip(".") in _IMAGE_SUFFIXES
    if claims_image:
        sniffed = uploads.sniff_image(data)
        if sniffed is None:
            return fail_envelope("后缀写的是图片，文件头却不是：这里只收 jpg / png / gif / "
                                 "bmp / webp（改扩展名不算，请按真实格式命名后再传）")
        real_ext = sniffed[0]
        want = (suffix or "").lower().lstrip(".")
        want = "jpg" if want == "jpeg" else want
        if want != real_ext:
            # 不「好心」替他改名：他以为传的是 .jpg、实际是 png 这件事本来就该他自己知道，
            # 下游按扩展名挑解码器的地方会错
            return fail_envelope(f"扩展名写的是 .{want}，文件头实际是 .{real_ext}："
                                 f"请按真实格式命名后再传")
        suffix = f".{real_ext}"

    file_id = uuid.uuid4().hex
    save_path = uploads.UPLOAD_DIR / f"{file_id}{suffix}"

    # 异步写盘，不阻塞事件循环
    await asyncio.to_thread(save_path.write_bytes, data)

    return ok_envelope({
        "file_id": file_id,
        "filename": file.filename,      # 原始文件名（仅记录用）
        "size": len(data),
        "content_type": file.content_type,
    }, valuetype="json")


@router.get("/api/upload/{file_id}", include_in_schema=False,
            dependencies=[Depends(require_identified)])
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
