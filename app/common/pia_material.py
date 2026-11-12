# -*- coding: utf-8 -*-
"""OA 传上来的附件 → 一份能送进模型、也能逐段查回去的材料。

这一段是 :mod:`common.pia_docs` 和流程之间的那半截：``pia_docs`` 收的是
``(bytes, filename)``，而 OA 那边给的是一串形态各异的引用 —— 有的给上传后的 ``file_id``，
有的直接给内网下载地址，挡板阶段还有人只把文件名贴上来。这半截不办就得每个流程各写一份，
而两份的差别最后都会变成「材料明明传了，这一条却说没读到」。

四种引用形态，各对应一种真实来路
--------------------------------
``file_id``
    :post ``/api/upload`` 回来的那个 uuid 十六进制。文件在 ``uploads/`` 下，
    按 ``<file_id><扩展名>`` 找；扩展名保留是因为 :func:`pia_docs.kind_of` 认它。
``path``
    服务端本地路径（同机部署时 OA 直接落盘）。**必须落在 ``uploads/`` 里** ——
    ``/api/upload`` 会把 uuid 名和原始名都记下来，但流程收到的可能是调用方自己拼的
    路径，不做这层收口就等于开一个任意文件读。
``url``
    内网下载地址，首期 OA 就是这条路。只认 http/https，限大小、限超时；不拦内网主机
    （拦了这条链路就没法走），代价是这一格必须由后台配的地址而不是由终端用户填。
只给文件名
    挡板期最常见：人在 Excel 里写了「名单.xlsx」，内容没传。这种情况**不报错**，
    记一条「只给了文件名，没读到内容」继续往下走 —— 一份没传到不影响其余五十八问，
    而整单打回去会让业务以为链路坏了。

刻意不做的事
------------
不落库、不缓存材料正文：材料正文进任务表就已经够了（步骤表按行存、保留窗口在收），
这一层再造一份缓存会多出一份「材料换了但读到的还是旧的」，而那种错查起来最难。
"""
from __future__ import annotations

import asyncio
import base64
import binascii
from pathlib import Path
from typing import Any, Iterable

from common import pia_docs as pdocs

#: 和 ``/api/upload`` 同一个目录；两边不一致时上传的文件流程就找不到。
UPLOAD_DIR = Path(__file__).resolve().parent.parent / "uploads"

#: 单个附件的字节上限。``/api/upload`` 限 50MB，这里跟着它，只是多一道保险：
#: URL 那条路没人限过，一份 800MB 的 PDF 会把 worker 的内存吃掉。
MAX_ITEM_BYTES = 50 * 1024 * 1024

#: URL 下载的超时（秒）。OA 内网正常是几百毫秒，给 20 秒是把它当成「对方系统在慢」
#: 而不是「我们在等」—— 超时会记进这条附件的失败原因，不会把整单挂住。
DOWNLOAD_TIMEOUT = 20.0

_FILE_ID_CHARS = set("0123456789abcdef")


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _looks_like_url(text: str) -> bool:
    return text[:8].lower().startswith("http://") or text[:9].lower().startswith("https://")


def _is_file_id(text: str) -> bool:
    stem = Path(text).stem.lower()
    return len(stem) == 32 and all(c in _FILE_ID_CHARS for c in stem)


def _inside_uploads(path: Path) -> bool:
    """路径收口：只读 ``uploads/`` 里面的东西。

    先 ``resolve()`` 再比 —— ``..`` 在字符串上看不出来，但拼出来就是 ``../../`` 读
    ``.env``。目录不存在时 ``resolve()`` 不报错，所以这条判断本身不依赖它存不存在。
    """
    try:
        return path.resolve().is_relative_to(UPLOAD_DIR.resolve())
    except (OSError, ValueError):           # 卷标不同、路径非法（Windows 上会抛）
        return False


def name_of(ref: Any) -> str:
    """一条引用**给人看**的名字。

    事实卡片的 ``attachments`` 那一格要的是文件名（业务写的条件是「附件里有没有同意书」，
    :meth:`~common.pia_knowledge` 的 ``op=contains`` 比的就是这一格）。直接把整条引用塞进
    去会得到 ``{'filename': '名单.xlsx', ...}`` 这样的 repr：``contains`` 侥幸还能比中，
    而页面上那份附件清单读起来像坏了。
    """
    if isinstance(ref, dict):
        got = _clean(ref.get("filename") or ref.get("name"))
        if got:
            return got
        for key in ("file_id", "path", "url"):
            if _clean(ref.get(key)):
                return name_of(ref[key])
        return ""
    text = _clean(ref)
    if _looks_like_url(text):
        return Path(text.split("?")[0].split("#")[0]).name
    return Path(text.replace("\\", "/")).name if ("/" in text or "\\" in text) else text


def _fail(name: str, why: str) -> dict[str, Any]:
    return {"name": name or "未命名", "ok": False, "why": why, "bytes": 0}


def _ok(name: str, payload: bytes, *, via: str) -> dict[str, Any]:
    return {"name": name, "ok": True, "why": "", "bytes": len(payload),
            "via": via, "item": {"filename": name, "payload": payload}}


async def _from_url(url: str, name: str) -> dict[str, Any]:
    import httpx

    try:
        async with httpx.AsyncClient(timeout=DOWNLOAD_TIMEOUT,
                                     follow_redirects=True) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            body = resp.content
    except Exception as exc:                              # noqa: BLE001
        return _fail(name, f"下载地址取不到（{type(exc).__name__}: {str(exc)[:120]}）")
    if len(body) > MAX_ITEM_BYTES:
        return _fail(name, f"下载地址回的内容超过 {MAX_ITEM_BYTES // 1024 // 1024}MB")
    return _ok(name, body, via="url")


async def _from_ref(text: str, name: str) -> dict[str, Any]:
    """一个字符串引用 → 内容。URL / file_id / 本地路径 / 纯文件名四种判型都在这里。"""
    name = name or name_of(text)
    if not text:
        return _fail(name, "空的附件引用")
    if _looks_like_url(text):
        return await _from_url(text, name or "远程文件")

    if _is_file_id(text):
        stem = Path(text).stem
        hits = sorted(UPLOAD_DIR.glob(f"{stem}*")) if UPLOAD_DIR.exists() else []
        if not hits:
            return _fail(name, f"uploads/ 里找不到 file_id={stem} 的文件")
        chosen, via = hits[0], "file_id"
        # 引用里只写了那串 32 位编号时（顶层 ``file_id`` 那种写法），换成磁盘上那个真名：
        # 事实卡片和附件清单要的是「aaa….txt」这种能看出格式的名字，一串十六进制
        # 在页面上跟报错代码没区别。调用方自己写了名字（含带扩展名那种）就不覆盖。
        name = name if name != stem else chosen.name
    elif Path(text.replace("\\", "/")).is_file():
        chosen, via = Path(text.replace("\\", "/")), "path"
        name = name or chosen.name
        if not _inside_uploads(chosen):
            return _fail(name, "路径不在 uploads/ 目录里，按安全收口拒绝读取")
    else:
        # 纯文件名：挡板期的常态。不报错，但要写清楚「没读到」而不是「读到了空的」
        return _fail(text, "只给了文件名，没给内容（附件没上传或地址没填）")

    try:
        size = chosen.stat().st_size
        if size > MAX_ITEM_BYTES:
            return _fail(name, f"文件 {size} 字节，超过 {MAX_ITEM_BYTES // 1024 // 1024}MB 上限")
        body = await asyncio.to_thread(chosen.read_bytes)
    except OSError as exc:
        return _fail(name, f"本地文件读不到（{exc.strerror or exc}）")
    return _ok(name, body, via=via)


async def resolve_one(ref: Any) -> dict[str, Any]:
    """一条引用 → ``{name, ok, why, bytes, via, item}``；**不抛**。

    不许抛的理由：一次评估带七八个附件，其中一个地址挂了是常态。这一层抛出去就是整单红，
    而正确形态是「这六份读到了、那一份没读到（原因如下）」—— :func:`load` 汇总那份账。
    """
    if not isinstance(ref, dict):
        return await _from_ref(_clean(ref), "")

    name = name_of(ref)
    payload = ref.get("payload")
    if isinstance(payload, (bytes, bytearray)) and payload:
        return _ok(name or "未命名附件", bytes(payload), via="inline")
    text = _clean(ref.get("base64") or ref.get("content_b64"))
    if text:
        try:
            return _ok(name or "未命名附件",
                       base64.b64decode(text, validate=False), via="base64")
        except (binascii.Error, ValueError) as exc:
            return _fail(name, f"base64 解不开（{exc}）")
    for key in ("file_id", "path", "url"):
        if _clean(ref.get(key)):
            return await _from_ref(_clean(ref[key]), name)
    return _fail(name, "这条附件既没给内容也没给位置"
                       "（payload/base64/file_id/path/url 全是空的）")


async def load(refs: Iterable[Any], *, name: str = "材料合集",
               model: str | None = None,
               usage_out: dict | None = None) -> dict[str, Any]:
    """一批引用 → ``{"doc", "items", "counts"}``。

    ``doc`` 是 :func:`common.pia_docs.read_all` 那份合并片段表（读不到任何一份时它抛
    ``DocError``，那才是真事故：说明附件根本没跟着任务进来）。``items`` 是每条引用的落点，
    给人看的那一句「这六份读到了、那一份没读到」从这里拼。
    """
    refs = [r for r in refs if r not in (None, "", [], {})]
    items = list(await asyncio.gather(*(resolve_one(r) for r in refs)))
    docs = [i for i in items if i["ok"]]
    if not docs:
        raise pdocs.DocError(
            "没收到任何可读附件" +
            ("：" + "；".join(f"{i['name']}：{i['why']}" for i in items[:5]) if items else ""))
    doc = await pdocs.read_all([i["item"] for i in docs], name=name,
                               model=model, usage_out=usage_out)
    return {"doc": doc, "items": items,
            "counts": {"asked": len(items), "resolved": len(docs),
                       "missing": len(items) - len(docs),
                       "bytes": sum(i["bytes"] for i in docs),
                       "segments": len(doc.get("segments") or [])}}
