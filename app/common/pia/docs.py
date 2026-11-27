# -*- coding: utf-8 -*-
"""把 OA 附件（Word / Excel / PDF / 图片）归一成**带位置标记的文本**。

为什么这一层不能退化成「读出一个大字符串」
------------------------------------------
预填写的每条理由都要能回指「材料第几页 / 表 2 第 3 行 / 「名单」表第 8 行」，而位置
是解析那一刻就丢掉的元数据 —— 纯文本里事后再也捞不回来。所以这一层的产物是一串带
``loc`` 的片段（segment），拼装正文、给前端展示出处、写进留痕，三处吃同一份。

第二件必须留在这层的事：**逐字出处校验的归一口径只有一份**。校验闸判的是「模型引的
这句在不在材料里」，判据是 :func:`norm` 之后的包含关系。如果解析侧保留了段首空格和
全角逗号、校验侧又各自剥一遍，一条真证据会因为「，」和「,」被判成编造 —— 这种误报
比漏报更难解释，因为报告上写着「材料里找不到」。所以 :func:`locate` 和解析共用同一
份片段，谁都不许自己再切一遍文本。

边界
----
**本地读得动的才本地读**。扫描件、截图这类像素里没有字的，本机不装 PaddleOCR（它要
拖整个 paddlepaddle 运行库），走 :func:`read_image` 的视觉大模型兜底 —— 方案里本来
就写了这条退路。真要给本机装 OCR，用 :func:`set_ocr` 挂进来，不必改这个模块。

**读不动要说清读不动**。一个 5 万行的表只取前 800 行、一份 300 页的 PDF 只取前 120
页、一份 PDF 的第 3 页是图片 —— 全部进 ``warnings`` 并标 ``truncated``。把「没读到」
伪装成「读到的是空的」是漏报的源头，这一层的每条警告都是给人看的。

**缺依赖是部署问题，话要说清装哪个包**，不许抛 ``ImportError`` 让人去猜。
"""
from __future__ import annotations

import base64
import difflib
import io
import json
import re
import unicodedata
from datetime import date, datetime, time as _dtime
from pathlib import Path
from typing import Any, Callable

# 上限与知识层同源：解析出来的正文最后要落进 pia_cases.text / 任务留痕，两处用两个
# 数字迟早撞在一起（材料层截到 30 万、落库时校验上限 20 万 → 任务当场失败）。
from common.pia.knowledge import MAX_TEXT_CHARS

MAX_CHARS = MAX_TEXT_CHARS
MAX_SEGMENTS = 4000          # 单份材料的片段数上限：docx 一段一片，四千段已是几十页正文
MAX_ROWS_PER_SHEET = 800     # Excel 每个工作表取前 800 行
MAX_COLS = 40                # Excel 每行最多看 40 列
MAX_SHEETS = 12              # Excel 最多读前 12 个工作表
MAX_PAGES = 120              # PDF 最多读前 120 页
MIN_QUOTE_CHARS = 6          # 短于这个数的引用不足以判「逐字」，交给「没找到」分支
GRAM = 6                     # 近似匹配的前缀筛选用 n-gram 长度
MIME_BY_EXT = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".bmp": "image/bmp", ".webp": "image/webp", ".tif": "image/tiff",
    ".tiff": "image/tiff",
}

_KW = {
    ".docx": "docx", ".xlsx": "xlsx", ".xlsm": "xlsx", ".pdf": "pdf",
    ".txt": "text", ".md": "text",
    **{e: "image" for e in MIME_BY_EXT},
}
# 首期不覆盖的格式：撞上了要给出路，不能只说「不支持」
_NO = {
    ".doc": "这是 Word 97-2003 的老 .doc，本机读不了：请在 Word 里另存为 .docx 再传",
    ".xls": "这是 Excel 97-2003 的老 .xls：请在 Excel 里另存为 .xlsx 再传",
    ".ppt": "方案首期不含 PPT 材料，请导出成 PDF 再传",
    ".pptx": "方案首期不含 PPT 材料，请导出成 PDF 再传",
    ".zip": "压缩包不解包读不了：请把里面的文件单独上传",
    ".rar": "压缩包不解包读不了：请把里面的文件单独上传",
}


class DocError(ValueError):
    """材料读不出来（格式不认识、文件损坏、加了口令）。"""


def _missing(pkg: str, what: str) -> str:
    return (f"读{what}需要 {pkg}，当前环境没装：pip install {pkg}"
            '（rag extra 里已声明，一次装齐用 pip install -e ".[rag]"）')


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------

VIA_NONE = "none"   # 还没读出来 / 根本读不动：汇总「用了哪些读法」时它不是一种读法


def _doc(name: str, kind: str, via: str) -> dict[str, Any]:
    """片段表的固定形状。每个键都在：读没读到是两种界面状态，键在不在不该跟着分叉。"""
    return {"name": name or "", "kind": kind, "via": via, "readable": False,
            "needs_ocr": False, "segments": [], "chars": 0, "pages": 0,
            "counts": {}, "truncated": False, "warnings": [], "usage": {},
            "unreadable": []}


def _seg(loc: str, text: str, type_: str = "text") -> dict[str, str]:
    return {"loc": loc, "text": text, "type": type_}


def _cell(value: Any) -> str:
    """Excel / docx 表格单元格 → 一个可读的字。

    日期时间要显式格式化：``str(datetime)`` 会拖出 ``00:00:00``，业务同学表格里本来
    只写了「2024-05-01」；整数型浮点要收成整数，否则「人数=12.0」会进出处。
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, datetime):
        return value.isoformat(sep=" ") if (value.hour or value.minute) \
            else value.date().isoformat()
    if isinstance(value, (date, _dtime)):
        return value.isoformat()
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return " ".join(str(value).split())


def _one_line(text: Any) -> str:
    return " ".join(str(text or "").replace("\u3000", " ").split())


# ---------------------------------------------------------------------------
# 分派
# ---------------------------------------------------------------------------

def kind_of(filename: str = "", payload: bytes = b"") -> str:
    """按扩展名认格式；没扩展名（OA 转存常见）再按文件头嗅。

    扩展名先于文件头：一个真身为 zip 的 .doc 应当听到「另存为 .docx」，而不是
    「认不出来」—— 前者是能照做的出路，后者只能重传。
    """
    ext = (Path(filename or "").suffix or "").lower()
    if ext in _KW:
        return _KW[ext]
    if ext in _NO:
        return "refused"
    head = (payload or b"")[:8]
    if head[:4] == b"%PDF":
        return "pdf"
    if head[:8] == b"\x89PNG\r\n\x1a\n" or head[:3] == b"\xff\xd8\xff" \
            or head[:6] in (b"GIF87a", b"GIF89a") or head[1:5] == b"EXIF":
        return "image"
    if head[:4] == b"RIFF" and (payload or b"")[8:12] == b"WEBP":
        return "image"
    if head[:2] == b"BM":
        return "image"
    if head[:4] == b"PK\x03\x04":
        return _zip_kind(payload)
    return "unknown"


def _zip_kind(payload: bytes) -> str:
    """docx / xlsx 都是 zip：看包里有 word/ 还是 xl/。"""
    try:
        import zipfile

        with zipfile.ZipFile(io.BytesIO(payload)) as z:
            names = z.namelist()
    except Exception:
        return "unknown"
    if any(n.startswith("word/") for n in names):
        return "docx"
    if any(n.startswith("xl/") for n in names):
        return "xlsx"
    return "unknown"


def _mime(payload: bytes, filename: str = "") -> str:
    """图片的 MIME：数据 URL 前缀写错了，网关会按错的解码器去解，报回来的是一句
    「文件格式不支持」。OA 传上来的文件名常常没有扩展名，所以还是先看文件头。"""
    head = (payload or b"")[:12]
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if head[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head[:2] == b"BM":
        return "image/bmp"
    return MIME_BY_EXT.get((Path(filename or "").suffix or "").lower(), "image/png")


def parse(payload: bytes, filename: str = "", *, max_chars: int = MAX_CHARS) -> dict[str, Any]:
    """同步解析一份材料 → 片段表。图片例外：只标 ``needs_ocr``，不读字。

    读不出内容一律 :class:`DocError`（格式不认识、文件坏了、加密），不返回空片段表
    —— 空片段表在下游长得和「这份材料是空的」一模一样。图片是唯一「先认出来、回头
    再兜底」的分支：它的正文要靠视觉模型或 OCR，那是另一次花钱的调用，得由调用方
    显式发起（:func:`read_image` / :func:`read`）。
    """
    if not payload:
        raise DocError(f"「{filename or '未命名'}」是空文件，没内容可读")
    kind = kind_of(filename, payload)
    name = Path(filename or "").name or "未命名"
    if kind == "docx":
        doc = _doc(name, "docx", "python-docx")
        _from_docx(payload, doc)
    elif kind == "xlsx":
        doc = _doc(name, "xlsx", "openpyxl")
        _from_xlsx(payload, doc)
    elif kind == "pdf":
        doc = _doc(name, "pdf", "pypdf")
        _from_pdf(payload, doc)
    elif kind == "text":
        doc = _doc(name, "text", "plain")
        _from_text(payload, doc)
    elif kind == "image":
        doc = _doc(name, "image", VIA_NONE)
        doc["needs_ocr"] = True
        doc["warnings"].append(
            "图片/扫描件本机不读字：走视觉大模型兜底（read_image，按 视觉档 计费），"
            "或给本机装 OCR 后用 set_ocr 挂进来")
    elif kind == "refused":
        raise DocError(_NO[(Path(filename or "").suffix or "").lower()])
    else:
        raise DocError(f"「{name}」这个格式认不出来（支持 Word/.docx、Excel/.xlsx、"
                       "PDF、txt/md、图片；图片只认格式，正文走视觉大模型）")
    _finish(doc, max_chars)
    return doc


def _finish(doc: dict[str, Any], max_chars: int) -> dict[str, Any]:
    """按字数截尾、统计、判定「有没有读到字」。"""
    kept: list[dict[str, str]] = []
    total = 0
    for seg in doc["segments"]:
        total += len(seg["text"])
        if total > max_chars:
            doc["truncated"] = True
            doc["warnings"].append(
                f"正文超过 {max_chars} 字，第 {len(kept) + 1} 个片段起没送进模型"
                f"（材料共 {len(doc['segments'])} 个片段）")
            break
        kept.append(seg)
    doc["segments"] = kept
    doc["chars"] = sum(len(s["text"]) for s in kept)
    doc["readable"] = bool(kept)
    doc["counts"] = {
        "片段": len(kept),
        "段落": sum(1 for s in kept if s["type"] == "text"),
        "标题": sum(1 for s in kept if s["type"] == "heading"),
        "表格行": sum(1 for s in kept if s["type"] == "table"),
    }
    return doc


# ---------------------------------------------------------------------------
# Word
# ---------------------------------------------------------------------------

_HEADING_RE = re.compile(r"(heading|标题)\s*\d*", re.I)


def _from_docx(payload: bytes, doc: dict[str, Any]) -> None:
    try:
        from docx import Document
        from docx.oxml.ns import qn
        from docx.table import Table
        from docx.text.paragraph import Paragraph
    except ImportError:  # pragma: no cover - 部署问题
        raise DocError(_missing("python-docx", " Word/.docx")) from None
    try:
        d = Document(io.BytesIO(payload))
    except Exception as e:
        raise DocError(f"「{doc['name']}」打不开（不是有效的 .docx 或已损坏）："
                       f"{type(e).__name__}: {e}") from None
    p_no = t_no = 0
    for child in d.element.body.iterchildren():
        if len(doc["segments"]) >= MAX_SEGMENTS:
            doc["truncated"] = True
            doc["warnings"].append(f"正文片段超过 {MAX_SEGMENTS} 个，后面没读")
            return
        if child.tag == qn("w:p"):
            para = Paragraph(child, d)
            text = _one_line(para.text)
            if not text:
                continue      # 空行不带信息，也不会成为出处
            p_no += 1
            doc["segments"].append(_seg(f"正文 第{p_no}段", text,
                                        "heading" if _is_heading(para) else "text"))
        elif child.tag == qn("w:tbl"):
            t_no += 1
            table = Table(child, d)
            for r_i, row in enumerate(table.rows, start=1):
                cells: list[str] = []
                for cell in row.cells:
                    v = _one_line(cell.text)
                    # 合并单元格会把同一个值回给你 N 次，出处里重复读不出新信息
                    if v and (not cells or cells[-1] != v):
                        cells.append(v)
                if cells:
                    doc["segments"].append(_seg(f"表{t_no} 第{r_i}行", " ｜ ".join(cells),
                                                "table"))


def _is_heading(para: Any) -> bool:
    """段落是不是标题。样式名读不到就按正文处理 —— 这个标记只影响展示，不判合规。"""
    try:
        style = getattr(para, "style", None)
        return bool(style) and bool(_HEADING_RE.search(str(getattr(style, "name", "") or "")))
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Excel
# ---------------------------------------------------------------------------

def _from_xlsx(payload: bytes, doc: dict[str, Any]) -> None:
    try:
        from openpyxl import load_workbook
    except ImportError:  # pragma: no cover - 部署问题
        raise DocError(_missing("openpyxl", " Excel/.xlsx")) from None
    try:
        wb = load_workbook(io.BytesIO(payload), data_only=True, read_only=True)
    except Exception as e:
        raise DocError(f"「{doc['name']}」打不开（不是有效的 .xlsx 或已损坏）："
                       f"{type(e).__name__}: {e}") from None
    try:
        names = list(wb.sheetnames)
        for s_no, title in enumerate(names[:MAX_SHEETS], start=1):
            if len(doc["segments"]) >= MAX_SEGMENTS:
                doc["truncated"] = True
                doc["warnings"].append(f"正文片段超过 {MAX_SEGMENTS} 个，"
                                       f"第 {s_no} 个表起没读")
                return
            rows = _sheet_rows(wb[title], title, doc)
            if not rows:
                doc["warnings"].append(f"工作表「{title}」是空的")
                continue
            # 表头 = 第一条「有两格以上」的非空行。第一行常常是压在大表上面的标题
            # （「XX 公司个人信息清单」居中一格），把它当列名会让整表第一列都叫标题。
            at = next((i for i, (_, v) in enumerate(rows)
                       if sum(1 for c in v if c) >= 2), -1)
            if at < 0:
                doc["warnings"].append(f"工作表「{title}」每行只有一格，认不出表头，"
                                       "整表按内容逐行读")
            header = rows[at][1] if at >= 0 else []
            for idx, (r_i, values) in enumerate(rows):
                # 表头之上的行（大标题那种）原样出，表头之下的行才配列名；
                # 片段严格按表格顺序排，正文读下来才是人眼里的那张表
                cells = []
                for c_i, v in enumerate(values):
                    if not v:
                        continue
                    named = (at >= 0 and idx > at and c_i < len(header)
                             and header[c_i])
                    cells.append(f"{header[c_i]}={v}" if named else v)
                if not cells:
                    continue
                loc = (f"「{title}」表头" if idx == at
                       else f"「{title}」第 {r_i} 行")
                doc["segments"].append(_seg(loc, " ｜ ".join(cells), "table"))
        if len(names) > MAX_SHEETS:
            doc["truncated"] = True
            doc["warnings"].append(f"这个表有 {len(names)} 个工作表，只读了前 {MAX_SHEETS} 个")
    finally:
        wb.close()


def _sheet_rows(ws: Any, title: str, doc: dict[str, Any]) -> list[tuple[int, list[str]]]:
    """非空行（带原始行号）—— 出处要指回人眼里的那一行，不是解析顺序。"""
    rows: list[tuple[int, list[str]]] = []
    for r_i, raw in enumerate(ws.iter_rows(values_only=True), start=1):
        values = [_cell(c) for c in (raw or ())[:MAX_COLS]]
        if not any(values):
            continue
        rows.append((r_i, values))
        if len(rows) >= MAX_ROWS_PER_SHEET:
            doc["truncated"] = True
            doc["warnings"].append(f"工作表「{title}」超过 {MAX_ROWS_PER_SHEET} 行，"
                                   f"第 {r_i} 行起没读")
            break
    return rows


# ---------------------------------------------------------------------------
# PDF
# ---------------------------------------------------------------------------

def _from_pdf(payload: bytes, doc: dict[str, Any]) -> None:
    try:
        from pypdf import PdfReader
    except ImportError:  # pragma: no cover - 部署问题
        raise DocError(_missing("pypdf", " PDF")) from None
    try:
        reader = PdfReader(io.BytesIO(payload))
    except Exception as e:
        raise DocError(f"「{doc['name']}」打不开（不是有效的 PDF 或已损坏）："
                       f"{type(e).__name__}: {e}") from None
    # 「加了口令」和「文件坏了」必须分开报：pypdf 对前者不抛异常，decrypt('') 回一个
    # 假值就继续往下走，等到读页时才炸出一个 FileNotDecryptedError —— 不在这儿拦下来，
    # 用户看到的会是「这个 PDF 已损坏」，然后去重新导出，而真正要做的是去掉口令。
    if getattr(reader, "is_encrypted", False):
        try:
            opened = bool(reader.decrypt(""))
        except Exception:
            opened = False
        if not opened:
            raise DocError(f"「{doc['name']}」加了打开口令，读不了："
                           "请在 Acrobat/WPS 里去掉口令后重新导出")
    total = len(reader.pages)
    for i, page in enumerate(reader.pages[:MAX_PAGES], start=1):
        try:
            text = page.extract_text() or ""
        except Exception as e:
            doc["warnings"].append(f"第 {i} 页抽取失败（{type(e).__name__}），"
                                   "这一页的内容没进模型")
            continue
        body = " ".join(filter(None, (_one_line(l) for l in text.splitlines())))
        if not body:
            doc["warnings"].append(f"第 {i} 页没有文字层：可能是扫描件，"
                                   "要么给本机装 OCR，要么这一页单独走视觉大模型")
            continue
        doc["segments"].append(_seg(f"第 {i} 页", body))
    doc["pages"] = total
    if total > MAX_PAGES:
        doc["truncated"] = True
        doc["warnings"].append(f"这份 PDF 有 {total} 页，只读了前 {MAX_PAGES} 页")


# ---------------------------------------------------------------------------
# 纯文本
# ---------------------------------------------------------------------------

def _from_text(payload: bytes, doc: dict[str, Any]) -> None:
    for enc in ("utf-8", "gb18030"):
        try:
            text = payload.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        text = payload.decode("utf-8", "replace")
        doc["warnings"].append("这份文本既不是 UTF-8 也不是 GB18030，按 UTF-8 强解，"
                               "个别字可能是乱码")
    for n, line in enumerate(text.splitlines(), start=1):
        body = _one_line(line)
        if body:
            doc["segments"].append(_seg(f"第 {n} 行", body))


# ---------------------------------------------------------------------------
# 图片：本机 OCR 可插拔 + 视觉大模型兜底
# ---------------------------------------------------------------------------

_OCR: Callable[[bytes], list[tuple[str, str]]] | None = None


def set_ocr(fn: Callable[[bytes], list[tuple[str, str]]] | None) -> None:
    """挂一个本机 OCR：``fn(payload) -> [(位置, 原文), ...]``；传 None 摘掉。

    首期不装 PaddleOCR（它要拖整个 paddlepaddle），但方案里那一步迟早要来，所以留
    这个口而不是留一段没法验的胶水代码：装上依赖后写一个十几字的适配函数就能接上，
    接上之前一律走视觉大模型。
    """
    global _OCR
    _OCR = fn


def ocr_attached() -> bool:
    return _OCR is not None


async def read_image(payload: bytes, filename: str = "", *, model: str | None = None,
                     usage_out: dict | None = None,
                     max_chars: int = MAX_CHARS) -> dict[str, Any]:
    """图片/扫描件 → 文字。先本机 OCR（挂了才用），否则走视觉大模型转写。

    转写口径是「原样抄下来」：不总结、不补全、读不清的字用「□」占位。理由和标签
    提取里「取值必须逐字来自材料」是同一件事 —— 兜底环节一旦允许模型自己组织语言，
    出处校验闸就没有可比对的原句了。
    """
    doc = parse(payload, filename, max_chars=max_chars)
    if doc["kind"] != "image":
        return doc
    # 「本机不读字」那句是给 parse() 单独用时看的出路提示；这里马上就要读了，留着它
    # 反而会在报告里和真正的失败原因并列，读的人分不清到底走没走。
    doc["warnings"] = [w for w in doc["warnings"] if "本机不读字" not in w]
    if _OCR is not None:
        try:
            for n, (where, text) in enumerate(_OCR(payload) or [], start=1):
                body = _one_line(text)
                if body:
                    doc["segments"].append(_seg(f"图片 {where or f'第{n}块'}", body))
            doc["via"] = "本机 OCR"
            if doc["segments"]:
                return _finish(doc, max_chars)
            doc["warnings"].append("挂了本机 OCR，但这一张没读出字，改走视觉大模型")
        except Exception as e:
            doc["warnings"].append(f"本机 OCR 失败（{type(e).__name__}: {e}），改走视觉大模型")
    from common import llm_client    # 延迟导入：本模块被单测离线跑，不该在导入期要网络栈

    data_url = f"data:{_mime(payload, filename)};base64," + base64.b64encode(payload).decode()
    bucket: dict[str, Any] = {}
    try:
        raw = await llm_client.vl_completion(_VL_SYSTEM, _VL_USER, data_url,
                                             model=model, usage_out=bucket)
    except Exception as e:
        raise DocError(
            f"「{doc['name']}」是图片，本机没装 OCR、视觉大模型也没调用成："
            f"{type(e).__name__}: {e}。出路：配 DASHSCOPE_API_KEY、装 OCR 后 set_ocr，"
            "或把这张图的内容整理成文字随表单一起传") from None
    doc["segments"] = _vl_segments(raw)
    doc["via"] = str(bucket.get("model") or model or "视觉大模型")
    if not doc["segments"]:
        doc["warnings"].append("视觉大模型回了话但没拆出可读的块，按「没读到内容」处理")
    if usage_out is not None:
        llm_client.merge_usage(usage_out, bucket)
    doc["usage"] = bucket
    return _finish(doc, max_chars)


_VL_SYSTEM = (
    "你是合规材料录入助手。用户给一张与个人信息保护评估相关的图片（表单截图、扫描件、"
    "照片），你的任务是把图里的文字**原样转写**出来："
    "不总结、不补全、不翻译、不推测，图上没有的话一个字都不要写。"
    "只回一个 JSON 对象，形如 "
    '{"blocks":[{"where":"表格 第2行","text":"原样文字"}]}。'
    "where 用人在图上肉眼能指的位置（标题区 / 表格 第N行 / 第N条 / 右下角落款）；"
    "看不清的字用「□」占位，不要猜；分块按图上的自然段落或表格行，不要整张图合成一块。")
_VL_USER = "把这张图里的文字原样转写出来，按系统提示的 JSON 形状回。"


def _vl_segments(raw: Any) -> list[dict[str, str]]:
    """视觉模型的回复 → 片段。形状不对就退回整段，别把已经抄下来的字丢掉。"""
    text = str(raw or "").strip()
    if not text:
        return []
    body = text
    if body.startswith("```"):
        body = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", body)
    try:
        data = json.loads(body)
    except Exception:
        start, end = body.find("{"), body.rfind("}")
        data = None
        if 0 <= start < end:
            try:
                data = json.loads(body[start:end + 1])
            except Exception:
                data = None
    if isinstance(data, dict):
        blocks = data.get("blocks")
        if isinstance(blocks, list):
            out = []
            for n, blk in enumerate(blocks, start=1):
                if not isinstance(blk, dict):
                    continue
                value = _one_line(blk.get("text"))
                if value:
                    out.append(_seg(f"图片 {blk.get('where') or f'第{n}块'}", value))
            if out:
                return out
    return [_seg("图片 全文", text)]


# ---------------------------------------------------------------------------
# 对外入口：读一份 / 读一批
# ---------------------------------------------------------------------------

async def read(payload: bytes, filename: str = "", *, model: str | None = None,
               usage_out: dict | None = None,
               max_chars: int = MAX_CHARS) -> dict[str, Any]:
    """带图片兜底的解析。文本类格式等价于 :func:`parse`。"""
    if kind_of(filename, payload) == "image":
        return await read_image(payload, filename, model=model,
                                usage_out=usage_out, max_chars=max_chars)
    return parse(payload, filename, max_chars=max_chars)


async def read_all(items: list[dict[str, Any]], *, name: str = "材料合集",
                   model: str | None = None,
                   usage_out: dict | None = None) -> dict[str, Any]:
    """一次传上来的多份附件 → 合成一份片段表。

    ``items`` 是 ``[{"filename": ..., "payload": bytes}, ...]``。一份坏了不许整批失败：
    OA 附件里混一个 .zip 或一份加口令的 PDF 是常态，那种情况应当是「这三份读到了、
    那两份没读到（原因如下）」，而不是任务红掉。全部读不到才抛 —— 那是真的没材料。
    """
    docs: list[dict[str, Any]] = []
    for item in items:
        payload = item.get("payload") or b""
        filename = str(item.get("filename") or item.get("name") or "")
        try:
            docs.append(await read(payload, filename, model=model, usage_out=usage_out))
        except DocError as e:
            docs.append(_failed_doc(Path(filename or "未命名").name, str(e)))
    if not docs:
        raise DocError("没收到任何材料附件")
    if not any(d["readable"] for d in docs):
        detail = "；".join(f"{d['name']}：{' / '.join(d['warnings']) or '没读到内容'}"
                          for d in docs)
        raise DocError(f"{len(docs)} 份附件一份都没读出内容 —— {detail}")
    return merge(docs, name=name)


def _failed_doc(name: str, why: str) -> dict[str, Any]:
    doc = _doc(name, "unreadable", VIA_NONE)
    doc["warnings"].append(why)
    return doc


def merge(docs: list[dict[str, Any]], *, name: str = "材料合集",
          max_chars: int = MAX_CHARS) -> dict[str, Any]:
    """合成：片段的位置前缀上文件名，出处因此自带「哪一份材料」。

    每份各自按上限截过，合起来仍可能大到没法送（三份 20 万字），所以合并后再截一次
    并记账 —— 宁可明说「第四份起没进模型」，也不要让拼装层去撞模型的上下文长度。
    """
    vias = [d["via"] for d in docs if d["via"] and d["via"] != VIA_NONE]
    out = _doc(name, "merged", "+".join(dict.fromkeys(vias)) or VIA_NONE)
    from common import llm_client

    for d in docs:
        prefix = d["name"] or "未命名"
        for seg in d["segments"]:
            out["segments"].append(_seg(f"{prefix} · {seg['loc']}", seg["text"], seg["type"]))
        for w in d["warnings"]:
            out["warnings"].append(f"{prefix}：{w}")
        out["pages"] += d.get("pages") or 0
        out["truncated"] = out["truncated"] or d["truncated"]
        out["needs_ocr"] = out["needs_ocr"] or d.get("needs_ocr", False)
        if d.get("usage"):
            llm_client.merge_usage(out["usage"], d["usage"])
        if not d["readable"]:
            out["unreadable"].append(d["name"] or "未命名")
    total = 0
    kept: list[dict[str, str]] = []
    for seg in out["segments"]:
        total += len(seg["text"])
        if total > max_chars:
            out["truncated"] = True
            out["warnings"].append(
                f"合起来的正文超过 {max_chars} 字，后面 {len(out['segments']) - len(kept)} "
                "个片段没送进模型")
            break
        kept.append(seg)
    out["segments"] = kept
    out["chars"] = sum(len(s["text"]) for s in kept)
    out["counts"] = {
        "文件": len(docs),
        "片段": len(kept),
        "段落": sum(1 for s in kept if s["type"] == "text"),
        "标题": sum(1 for s in kept if s["type"] == "heading"),
        "表格行": sum(1 for s in kept if s["type"] == "table"),
    }
    out["readable"] = bool(kept)
    return out


# ---------------------------------------------------------------------------
# 正文拼装
# ---------------------------------------------------------------------------

def flat_text(doc: dict[str, Any], *, max_chars: int | None = None) -> str:
    """片段表 → 送进模型的正文。每行前缀 ``[位置]``，模型引用出处时才有东西可抄。

    位置写在行首而不是单独给一张索引表：后者要靠模型自己回查，实测它会开始编页码。

    默认不再截一遍 —— :func:`parse` 已按同一个上限截过并记了警告，这里再截一次会出现
    「警告说截到 400 段、正文其实到 380 段」这种对不上的账。真要更小（分组扇出每问只
    带相关片段）由调用方显式传 ``max_chars``。
    """
    lines: list[str] = []
    total = 0
    for seg in doc["segments"]:
        line = f"[{seg['loc']}] {seg['text']}"
        if max_chars is not None and total + len(line) > max_chars:
            lines.append(f"……（正文超过 {max_chars} 字，后面的片段没送进模型）")
            break
        lines.append(line)
        total += len(line)
    if doc.get("warnings"):
        lines.append("[材料说明] " + "；".join(doc["warnings"]))
    return "\n".join(lines)


def stats(docs: list[dict[str, Any]]) -> dict[str, Any]:
    """留痕用的一小坨数字：几份材料、多少字、哪几份没读到、走了哪种读法。

    只汇总，不再 :func:`merge` 一遍：合并是为了给模型读正文，这里要的只是统计，
    把几千个片段复制一份只为数个数，在一次几十问的任务里是白烧的内存。
    """
    return {
        "files": len(docs),
        "readable_files": sum(1 for d in docs if d.get("readable")),
        "unreadable": [d["name"] for d in docs if not d.get("readable")],
        "segments": sum(len(d["segments"]) for d in docs),
        "chars": sum(d["chars"] for d in docs),
        "pages": sum(d["pages"] for d in docs),
        "truncated": any(d.get("truncated") for d in docs),
        "via": sorted({d["via"] for d in docs if d["via"] and d["via"] != VIA_NONE}),
        "warnings": [f"{d['name']}：{w}" for d in docs for w in d["warnings"]],
    }


# ---------------------------------------------------------------------------
# 逐字出处校验
# ---------------------------------------------------------------------------

_PUNCT = set("、。，；：？！“”‘’『』「」〈〉【】〔〕（）《》—－…·．,.;:?!\"'()<>/\\|＿_~～&*$#@%+=-`^{}")
_WS_RE = re.compile(r"\s+")


def norm(text: Any) -> str:
    """比对用的归一形：全角折半角、小写、去标点、去空白。

    这是解析侧和校验侧唯一的口径。刻意**不**做简繁、数字汉字互转、同义词替换 ——
    那已经不是「逐字」，一旦允许就会把「不予公开」和「予以公开」判成同一句。
    """
    s = unicodedata.normalize("NFKC", str(text or ""))
    s = s.lower()
    s = "".join(ch for ch in s if ch not in _PUNCT)
    return _WS_RE.sub("", s)


def locate(doc: dict[str, Any], quote: str, *, limit: int = 3) -> dict[str, Any]:
    """模型引的那句在不在材料里 → ``{"found", "how", "hits", "note"}``。

    ``how`` 三档，只有「逐字」算 found：
    - 逐字：某个片段归一后包含引用归一后的全部 —— 出处是真的，给人看位置。
    - 近似：没逐字命中，但和最像的那块重合度不低 —— 结论上仍当编造处理（方案要求
      逐字），只是把「最像的位置」带出来，人一眼能看出是模型抄错了还是真没有。
    - 没有：材料里找不到相关片段。

    近似只在不命中时才算，且先用 6-gram 筛一遍候选。逐字包含是 O(片段数)，而
    最长公共子串是 O(引用长 × 片段长)：58 问 × 每问 1~2 条引用 × 一页 3000 字，
    不筛就是每次任务多烧几秒 CPU 只为一个不改变结论的提示。
    """
    q = norm(quote)
    if len(q) < MIN_QUOTE_CHARS:
        return {"found": False, "how": "太短", "hits": [],
                "note": f"引用不足 {MIN_QUOTE_CHARS} 个字，判不了逐字，先当没出处看"}
    exact = [s for s in doc["segments"] if q in norm(s["text"])]
    if exact:
        return {"found": True, "how": "逐字",
                "hits": [_hit(s, quote) for s in exact[:limit]],
                "note": f"共 {len(exact)} 处逐字命中，只报前 {min(len(exact), limit)} 处"
                        if len(exact) > limit else ""}
    grams = {q[i:i + GRAM] for i in range(max(1, len(q) - GRAM + 1))}
    scored: list[tuple[float, dict[str, Any]]] = []
    for s in doc["segments"]:
        t = norm(s["text"])
        if not t or not any(g in t for g in grams):
            continue
        sm = difflib.SequenceMatcher(None, q, t, autojunk=False)
        size = sm.find_longest_match(0, len(q), 0, len(t)).size
        ratio = size / len(q)
        if ratio >= 0.6:
            scored.append((ratio, s))
    if scored:
        scored.sort(key=lambda r: -r[0])
        hits = []
        for ratio, s in scored[:limit]:
            hit = _hit(s, quote)
            hit["ratio"] = round(ratio, 2)
            hits.append(hit)
        return {"found": False, "how": "近似", "hits": hits,
                "note": "没有逐字一致的位置，最接近的在这里（结论仍按「出处不成立」处理）"}
    return {"found": False, "how": "没有", "hits": [],
            "note": "材料里找不到与这句相关的片段"}


def _hit(seg: dict[str, str], quote: str) -> dict[str, Any]:
    return {"loc": seg["loc"], "type": seg["type"], "snippet": _snip(seg["text"], quote)}


def _snip(text: str, quote: str, span: int = 120) -> str:
    """把引用周围的原句切出来给人看：只回整段等于没标出处。"""
    needle = _one_line(quote)[:12]
    at = text.find(needle)
    if at < 0:
        for cut in (8, 5, 3):
            at = text.find(_one_line(quote)[:cut])
            if at >= 0:
                break
    if at < 0:
        return text[:span] + ("……" if len(text) > span else "")
    left = max(0, at - span // 3)
    right = min(len(text), at + span)
    return ("……" if left else "") + text[left:right] + ("……" if right < len(text) else "")


# ---------------------------------------------------------------------------
# 给界面/接口用的格式清单
# ---------------------------------------------------------------------------

def formats() -> list[dict[str, str]]:
    """支持哪些附件、分别怎么读 —— 上传页那一屏的说明文案与它同源。"""
    return [
        {"ext": ".docx", "kind": "docx", "label": "Word 文档", "how": "python-docx 本地读"},
        {"ext": ".xlsx", "kind": "xlsx", "label": "Excel 表格", "how": "openpyxl 本地读"},
        {"ext": ".pdf", "kind": "pdf", "label": "PDF", "how": "pypdf 读文字层"},
        {"ext": ".txt/.md", "kind": "text", "label": "纯文本", "how": "本地读"},
        {"ext": ".png/.jpg/.webp/.tif", "kind": "image", "label": "图片 / 扫描件",
         "how": ("本机 OCR 已挂载" if ocr_attached() else
                 "视觉大模型转写（本机未装 PaddleOCR）")},
    ]
