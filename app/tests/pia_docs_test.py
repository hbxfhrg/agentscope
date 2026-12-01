# -*- coding: utf-8 -*-
"""PIA 材料解析（common/pia/docs.py）单测。

跑法（和仓库里其它测试一样，从 ``app/`` 目录起）::

    cd app && ../.venv/Scripts/python.exe -m unittest tests.pia_docs_test

全离线：不出网、不碰库、不调大模型。图片那一路把视觉调用顶掉，只验「形状怎么切、
成本怎么记、失败怎么说」；转写质量属于实测那一层，不该由单测冒充。

七块对着七件真会出的错写：

1. **位置必须是人在材料里指得到的那一个**：Excel 跳了空行、PDF 只读了前 120 页、
   表格上面压了一行大标题 —— 这三种情况下报出来的「第 5 行 / 第 3 页」如果按解析
   顺序数，人翻材料时对不上，出处就等于没有；
2. **逐字比对不许被标点和全半角绊倒**：模型抄回来的是「,」而材料里是「，」，判成
   编造是最难解释的一种误报；
3. **认不出的格式要有出路**：老 .doc 说「另存为 .docx」，加密 PDF 说「去掉口令」，
   说「不支持」或「文件损坏」都会让人往错的方向重试；
4. **一份坏了不许整批红**：OA 附件里混一个压缩包是常态；
5. **截断必须留痕**：读了一部分伪装成读完了，是漏报的源头；
6. **图片和文本类同一形状**：下游按固定键取值，键在不在跟着格式分叉就是运行时的
   ``KeyError``；
7. **上限只说一次**：材料层的字数上限和落库上限必须同源，否则撞在任务中途。
"""
import asyncio
import io
import os
import sys
import unittest
from unittest import mock
from unittest.async_case import IsolatedAsyncioTestCase

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from common import llm_client                                   # noqa: E402
from common.pia import docs as pd                                # noqa: E402
from common.pia import knowledge as pk                           # noqa: E402


# ---------------------------------------------------------------------------
# 造材料：全部在内存里，测试跑完不留文件
# ---------------------------------------------------------------------------

def docx_bytes(*, merged: bool = False) -> bytes:
    from docx import Document

    d = Document()
    d.add_heading("个人信息保护影响评估申请", level=1)
    d.add_paragraph("")                       # 空段不该成为出处
    d.add_paragraph("本次拟在 APP-01 中新增人脸登录功能。")
    t = d.add_table(rows=2, cols=3)
    t.cell(0, 0).text = "处理目的"
    t.cell(0, 1).text = "处理系统"
    t.cell(0, 2).text = "是否单独同意"
    t.cell(1, 0).text = "身份核验"
    t.cell(1, 1).text = "APP-01"
    t.cell(1, 2).text = "否"
    if merged:
        t.cell(1, 0).merge(t.cell(1, 1))      # 合并单元格：python-docx 会把值回两次
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def xlsx_bytes(rows=None, *, sheets: int = 1, title: str = "名单") -> bytes:
    from openpyxl import Workbook

    wb = Workbook()
    wb.active.title = title
    for r in (rows if rows is not None else []):
        wb.active.append(r)
    for i in range(1, sheets):
        wb.create_sheet(f"表{i + 1}")
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def pdf_bytes(pages) -> bytes:
    """手写一个最小可用的 PDF：元素是 ``str``（有文字层）或 ``None``（图片型一页）。

    不引额外依赖造 fixture，也不让测试依赖解析库能写出多复杂的文件；带 xref 是因为
    pypdf 对没有 ``%%EOF`` 的裸对象流会直接报错，而不是宽容地往下读。
    """
    n = len(pages)
    font_id = 3 + n * 2
    kids = " ".join(f"{3 + i * 2} 0 R" for i in range(n))
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>",
            f"<< /Type /Pages /Kids [{kids}] /Count {n} >>".encode()]
    for i, text in enumerate(pages):
        cid = 4 + i * 2
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                    f"{'/Contents %d 0 R ' % cid if text is not None else ''}"
                    f"/Resources << /Font << /F1 {font_id} 0 R >> >> >>".encode())
        if text is None:
            objs.append(b"<< /Length 0 >>\nstream\nendstream")
        else:
            body = f"BT /F1 12 Tf 72 700 Td ({text}) Tj ET".encode()
            objs.append(f"<< /Length {len(body)} >>\nstream\n".encode() + body
                        + b"\nendstream")
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objs, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n".encode() + b"0000000000 65535 f \n"
    for off in offsets:
        out += b"%010d 00000 n \n" % off
    out += (f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref}\n%%EOF\n").encode()
    return bytes(out)


def encrypted_pdf_bytes() -> bytes:
    from pypdf import PdfWriter

    writer = PdfWriter(clone_from=io.BytesIO(pdf_bytes(["only for the owner"])))
    writer.encrypt("user-pass")
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 40


# ---------------------------------------------------------------------------
# 1. 格式认谁、认不出时怎么说
# ---------------------------------------------------------------------------

class FormatRecognitionTest(unittest.TestCase):
    def test_extension_wins_and_magic_backfills(self):
        """OA 转存常把扩展名弄丢：认不出扩展名时按文件头嗅，别让人重传。"""
        self.assertEqual(pd.kind_of("评估说明.docx"), "docx")
        self.assertEqual(pd.kind_of("", docx_bytes()), "docx")
        self.assertEqual(pd.kind_of("", xlsx_bytes()), "xlsx")
        self.assertEqual(pd.kind_of("附件", pdf_bytes(["x"])), "pdf")
        self.assertEqual(pd.kind_of("扫描件", PNG), "image")
        self.assertEqual(pd.kind_of("photo.jpg", b""), "image")

    def test_uncovered_formats_are_told_apart_from_a_broken_file(self):
        for name, why in (("旧版.doc", "另存为 .docx"), ("旧版.xls", ".xlsx"),
                          ("汇报.pptx", "首期不含 PPT"), ("材料.zip", "单独上传")):
            with self.subTest(name=name):
                with self.assertRaises(pd.DocError) as ctx:
                    pd.parse(b"whatever bytes here", name)
                self.assertIn(why, str(ctx.exception))

    def test_unknown_and_empty_say_what_is_supported(self):
        with self.assertRaises(pd.DocError) as ctx:
            pd.parse(b"plain words without any extension at all", "说明")
        self.assertIn(".docx", str(ctx.exception))
        with self.assertRaises(pd.DocError) as ctx2:
            pd.parse(b"", "空的文件.docx")
        self.assertIn("空文件", str(ctx2.exception))


# ---------------------------------------------------------------------------
# 2. Word
# ---------------------------------------------------------------------------

class DocxTest(unittest.TestCase):
    def test_positions_are_paragraphs_and_table_rows(self):
        doc = pd.parse(docx_bytes(), "评估说明.docx")
        self.assertEqual([(s["loc"], s["type"]) for s in doc["segments"]], [
            ("正文 第1段", "heading"),
            ("正文 第2段", "text"),
            ("表1 第1行", "table"),
            ("表1 第2行", "table"),
        ], "空段不占位置，表格按「表N 第N行」报")
        self.assertEqual(doc["counts"], {"片段": 4, "段落": 1, "标题": 1, "表格行": 2})
        self.assertTrue(doc["readable"])
        self.assertEqual(doc["name"], "评估说明.docx")

    def test_merged_cells_are_read_once(self):
        doc = pd.parse(docx_bytes(merged=True), "m.docx")
        row = [s for s in doc["segments"] if s["loc"] == "表1 第2行"][0]
        self.assertEqual(row["text"], "身份核验 APP-01 ｜ 否",
                         "合并单元格 python-docx 会把整块文本回两次，出处里只留一遍")

    def test_a_file_that_is_not_really_docx_is_refused_plainly(self):
        with self.assertRaises(pd.DocError) as ctx:
            pd.parse(b"PK\x03\x04not a zip at all", "坏了.docx")
        self.assertIn("打不开", str(ctx.exception))


# ---------------------------------------------------------------------------
# 3. Excel
# ---------------------------------------------------------------------------

class XlsxTest(unittest.TestCase):
    def test_row_numbers_are_the_ones_in_the_spreadsheet(self):
        """空行跳过之后行号不许跟着挪：人按数字去表里找，找错一行就是错一条出处。"""
        rows = [["员工信息系统账号清单", None, None],
                ["姓名", "手机号", "是否已告知"],
                ["张三", 13800000000, "是"],
                [None, None, None],
                ["李四", 13900000001, "否"]]
        doc = pd.parse(xlsx_bytes(rows), "名单.xlsx")
        self.assertEqual([s["loc"] for s in doc["segments"]], [
            "「名单」第 1 行", "「名单」表头", "「名单」第 3 行", "「名单」第 5 行"])
        self.assertEqual(doc["segments"][0]["text"], "员工信息系统账号清单",
                         "压在表头上的大标题也是内容，不许被当表头吃掉")
        self.assertIn("手机号=13900000001", doc["segments"][3]["text"])

    def test_cells_render_the_way_a_person_reads_the_sheet(self):
        import datetime as dt

        rows = [["事项", "日期", "时间点", "人数", "开关"],
                ["留存", dt.date(2024, 5, 1), dt.datetime(2024, 5, 1, 9, 30),
                 12.0, True]]
        doc = pd.parse(xlsx_bytes(rows), "d.xlsx")
        self.assertEqual(doc["segments"][1]["text"],
                         "事项=留存 ｜ 日期=2024-05-01 ｜ 时间点=2024-05-01 09:30:00 "
                         "｜ 人数=12 ｜ 开关=是")

    def test_single_column_sheet_says_it_could_not_find_a_header(self):
        doc = pd.parse(xlsx_bytes([["第一条 已公示"], ["第二条 已告知"]]), "s.xlsx")
        self.assertEqual([s["text"] for s in doc["segments"]],
                         ["第一条 已公示", "第二条 已告知"])
        self.assertIn("认不出表头", "；".join(doc["warnings"]))

    def test_caps_are_reported_not_silent(self):
        with mock.patch.object(pd, "MAX_SHEETS", 1):
            doc = pd.parse(xlsx_bytes([["a", "b"], ["1", "2"]], sheets=3), "多表.xlsx")
        self.assertIn("只读了前 1 个", "；".join(doc["warnings"]))
        self.assertTrue(doc["truncated"])
        with mock.patch.object(pd, "MAX_ROWS_PER_SHEET", 2):
            doc2 = pd.parse(xlsx_bytes([["列"], ["1"], ["2"], ["3"], ["4"]]), "长.xlsx")
        self.assertIn("超过 2 行", "；".join(doc2["warnings"]))

    def test_empty_sheet_and_broken_file(self):
        doc = pd.parse(xlsx_bytes([]), "空表.xlsx")
        self.assertFalse(doc["readable"])
        self.assertIn("是空的", "；".join(doc["warnings"]))
        with self.assertRaises(pd.DocError):
            pd.parse(b"%PDF-1.4 not excel", "冒充.xlsx")


# ---------------------------------------------------------------------------
# 4. PDF
# ---------------------------------------------------------------------------

class PdfTest(unittest.TestCase):
    def test_pages_are_located_and_a_page_without_text_says_why(self):
        doc = pd.parse(pdf_bytes(["Access log kept 180 days", None]), "政策.pdf")
        self.assertEqual([(s["loc"], s["text"]) for s in doc["segments"]],
                         [("第 1 页", "Access log kept 180 days")])
        self.assertEqual(doc["pages"], 2)
        self.assertIn("没有文字层", "；".join(doc["warnings"]))
        self.assertIn("OCR", "；".join(doc["warnings"]))

    def test_password_protected_is_not_reported_as_corrupted(self):
        """pypdf 对加密文件不抛异常，只回一个假值；不拦下来会让人误报「文件坏了」。"""
        with self.assertRaises(pd.DocError) as ctx:
            pd.parse(encrypted_pdf_bytes(), "加口令.pdf")
        self.assertIn("口令", str(ctx.exception))
        self.assertNotIn("损坏", str(ctx.exception))

    def test_page_cap_is_reported(self):
        with mock.patch.object(pd, "MAX_PAGES", 1):
            doc = pd.parse(pdf_bytes(["one", "two"]), "两页.pdf")
        self.assertEqual(doc["pages"], 2)
        self.assertTrue(doc["truncated"])
        self.assertIn("只读了前 1 页", "；".join(doc["warnings"]))


# ---------------------------------------------------------------------------
# 5. 纯文本
# ---------------------------------------------------------------------------

class TextTest(unittest.TestCase):
    def test_line_numbers_count_the_blank_ones_too(self):
        doc = pd.parse("第一行\n\n第三行\n".encode("utf-8"), "说明.txt")
        self.assertEqual([(s["loc"], s["text"]) for s in doc["segments"]],
                         [("第 1 行", "第一行"), ("第 3 行", "第三行")])

    def test_gb18030_old_excel_export_still_reads(self):
        doc = pd.parse("处理目的：身份核验".encode("gb18030"), "老导出.txt")
        self.assertEqual(doc["segments"][0]["text"], "处理目的：身份核验")
        self.assertEqual(doc["warnings"], [])


# ---------------------------------------------------------------------------
# 6. 图片：本机 OCR 可插拔 + 视觉兜底
# ---------------------------------------------------------------------------

class _NoOcrCase(unittest.TestCase):
    """每个用例都把 OCR 钩子擦干净：进程级全局不该在测试之间串味。"""

    def setUp(self):
        pd.set_ocr(None)
        self.addCleanup(pd.set_ocr, None)


class ImageTest(_NoOcrCase):
    def test_parse_recognises_the_shape_without_reading_it(self):
        doc = pd.parse(PNG, "现场照片.jpg")
        self.assertEqual(doc["kind"], "image")
        self.assertTrue(doc["needs_ocr"])
        self.assertFalse(doc["readable"])
        self.assertEqual(doc["segments"], [])
        self.assertIn("视觉大模型", "；".join(doc["warnings"]))

    def test_attached_local_ocr_runs_before_the_network(self):
        pd.set_ocr(lambda payload: [("表格 第2行", "是否单独同意：否"), ("", "落款 2024")])
        doc = asyncio.run(pd.read_image(PNG, "扫描件.png"))
        self.assertEqual(doc["via"], "本机 OCR")
        self.assertEqual([(s["loc"], s["text"]) for s in doc["segments"]],
                         [("图片 表格 第2行", "是否单独同意：否"), ("图片 第2块", "落款 2024")])
        self.assertEqual(doc["warnings"], [], "走通了就不该再留着「本机不读字」那句")

    def test_broken_local_ocr_falls_through_to_vision(self):
        pd.set_ocr(lambda payload: (_ for _ in ()).throw(RuntimeError("模型没加载")))
        seen = {}

        async def fake(system, user, image_url, model=None, temperature=0.1,
                       usage_out=None):
            seen["url"] = image_url
            llm_client.add_usage(usage_out, {"model": "qwen3.8-flash",
                                             "usage": {"total_tokens": 700}})
            return '{"blocks":[{"where":"标题区","text":"个人信息授权书"}]}'

        with mock.patch.object(llm_client, "vl_completion", fake):
            used: dict = {}
            doc = asyncio.run(pd.read_image(PNG, "授权书.png", usage_out=used))
        self.assertTrue(seen["url"].startswith("data:image/png;base64,"),
                        "本地上传的截图没有 URL，只能走 base64 数据串")
        self.assertEqual(doc["segments"][0]["text"], "个人信息授权书")
        self.assertEqual(doc["via"], "qwen3.8-flash")
        self.assertEqual(used["total"], 700, "转写一张图的钱要记在调用方那本账上")
        self.assertIn("本机 OCR 失败", "；".join(doc["warnings"]))

    def test_no_vision_no_ocr_names_every_way_out(self):
        async def boom(*a, **kw):
            raise RuntimeError("DASHSCOPE_API_KEY 未设置")

        with mock.patch.object(llm_client, "vl_completion", boom):
            with self.assertRaises(pd.DocError) as ctx:
                asyncio.run(pd.read_image(PNG, "x.png"))
        msg = str(ctx.exception)
        for way in ("DASHSCOPE_API_KEY", "set_ocr", "整理成文字"):
            self.assertIn(way, msg)

    def test_visual_reply_shapes_all_end_up_as_segments(self):
        cases = {
            '{"blocks":[{"where":"第1条","text":"甲"}]}': [("图片 第1条", "甲")],
            '```json\n{"blocks":[{"where":"第1条","text":"甲"}]}\n```': [("图片 第1条", "甲")],
            '图上是：甲、乙': [("图片 全文", "图上是：甲、乙")],
            '{"blocks":"不是数组"}': [("图片 全文", '{"blocks":"不是数组"}')],
            '': [],
        }
        for raw, want in cases.items():
            with self.subTest(raw=raw[:16]):
                got = pd._vl_segments(raw)
                self.assertEqual([(s["loc"], s["text"]) for s in got], want,
                                 "模型偶尔不按形状回，已抄下来的字不许因此丢掉")


# ---------------------------------------------------------------------------
# 7. 逐字出处
# ---------------------------------------------------------------------------

class LocateTest(unittest.TestCase):
    def setUp(self):
        self.doc = pd.parse(docx_bytes(), "评估说明.docx")

    def test_punctuation_and_width_do_not_break_a_real_quote(self):
        """模型抄回来的是半角逗号，材料里是全角 —— 这必须仍算逐字命中。"""
        for quote in ("身份核验,APP-01,否", "身份核验 ｜ APP-01 ｜ 否",
                      "本次拟在APP-01中新增人脸登录功能"):
            with self.subTest(quote=quote):
                out = pd.locate(self.doc, quote)
                self.assertTrue(out["found"], out)
                self.assertEqual(out["how"], "逐字")

    def test_one_char_off_is_approx_but_still_not_found(self):
        out = pd.locate(self.doc, "本次拟在 APP-01 中新增人脸登陆功能")
        self.assertFalse(out["found"], "近似不算出处：方案要求逐字")
        self.assertEqual(out["how"], "近似")
        self.assertEqual(out["hits"][0]["loc"], "正文 第2段")
        self.assertGreaterEqual(out["hits"][0]["ratio"], 0.6)

    def test_a_quote_that_is_not_there_is_called_out_without_a_hint(self):
        out = pd.locate(self.doc, "本方案已通过董事会决议并对外公示满三十日")
        self.assertFalse(out["found"])
        self.assertEqual(out["how"], "没有")
        self.assertEqual(out["hits"], [])

    def test_a_three_char_quote_is_not_evidence(self):
        out = pd.locate(self.doc, "是")
        self.assertEqual(out["how"], "太短")
        self.assertFalse(out["found"])

    def test_snippet_shows_the_neighbourhood_and_hits_are_capped(self):
        body = "前言。\n" + "本次拟在 APP-01 中新增人脸登录功能。\n" * 3
        long_text = pd.parse(body.encode("utf-8"), "重复.txt")
        out = pd.locate(long_text, "本次拟在 APP-01 中新增人脸登录功能", limit=2)
        self.assertEqual(len(out["hits"]), 2)
        self.assertIn("共 3 处逐字命中", out["note"])
        self.assertIn("新增人脸登录功能", out["hits"][0]["snippet"])


# ---------------------------------------------------------------------------
# 8. 合并、拼装、留痕
# ---------------------------------------------------------------------------

class MergeTest(unittest.TestCase):
    def docs(self):
        return [pd.parse(docx_bytes(), "评估说明.docx"),
                pd.parse(xlsx_bytes([["姓名", "同意"], ["张三", "否"]]), "名单.xlsx")]

    def test_loc_carries_which_attachment_it_came_from(self):
        merged = pd.merge(self.docs())
        self.assertEqual(merged["kind"], "merged")
        self.assertEqual(merged["segments"][0]["loc"], "评估说明.docx · 正文 第1段")
        self.assertEqual(merged["counts"]["文件"], 2)
        self.assertEqual(merged["counts"]["表格行"], 4)   # Word 两行 + Excel 表头与一行
        self.assertEqual(merged["unreadable"], [])

    def test_warnings_are_attributed_to_the_file(self):
        a, b = self.docs()
        b["warnings"].append("第 2 页没有文字层")
        merged = pd.merge([a, b])
        self.assertIn("名单.xlsx：第 2 页没有文字层", merged["warnings"])

    def test_merge_caps_the_total_and_says_so(self):
        a, b = self.docs()
        merged = pd.merge([a, b], max_chars=20)
        self.assertTrue(merged["truncated"])
        self.assertIn("没送进模型", "；".join(merged["warnings"]))
        self.assertLessEqual(merged["chars"], 20)

    def test_flat_text_puts_positions_first(self):
        merged = pd.merge(self.docs())
        text = pd.flat_text(merged)
        self.assertTrue(text.startswith("[评估说明.docx · 正文 第1段] 个人信息保护影响评估申请"))
        self.assertIn("\n[", text)
        self.assertEqual(len(text.splitlines()), len(merged["segments"]))

    def test_flat_text_can_cut_smaller_and_admits_it(self):
        doc = pd.parse(docx_bytes(), "评估说明.docx")
        text = pd.flat_text(doc, max_chars=25)
        self.assertIn("后面的片段没送进模型", text)

    def test_stats_is_the_shape_the_task_record_wants(self):
        docs = self.docs()
        docs.append(pd._failed_doc("坏.zip", "压缩包不解包读不了"))
        s = pd.stats(docs)
        self.assertEqual(s["files"], 3)
        self.assertEqual(s["readable_files"], 2)
        self.assertEqual(s["unreadable"], ["坏.zip"])
        self.assertEqual(s["via"], ["openpyxl", "python-docx"])
        self.assertIn("坏.zip：压缩包不解包读不了", s["warnings"])


class ReadAllTest(unittest.TestCase):
    def test_one_bad_attachment_does_not_kill_the_batch(self):
        items = [{"filename": "评估说明.docx", "payload": docx_bytes()},
                 {"filename": "材料.zip", "payload": b"PK\x03\x04zipzipzip"}]
        doc = asyncio.run(pd.read_all(items))
        self.assertEqual(doc["counts"]["文件"], 2)
        self.assertEqual(doc["unreadable"], ["材料.zip"])
        self.assertIn("单独上传", "；".join(doc["warnings"]))
        self.assertTrue(any("正文 第1段" in s["loc"] for s in doc["segments"]))

    def test_all_bad_raises_with_every_reason(self):
        items = [{"filename": "a.zip", "payload": b"PK\x03\x04zipzip"},
                 {"filename": "b.doc", "payload": b"old word file"}]
        with self.assertRaises(pd.DocError) as ctx:
            asyncio.run(pd.read_all(items))
        msg = str(ctx.exception)
        self.assertIn("一份都没读出内容", msg)
        for name in ("a.zip", "b.doc"):
            self.assertIn(name, msg)

    def test_no_attachment_at_all(self):
        with self.assertRaises(pd.DocError):
            asyncio.run(pd.read_all([]))


# ---------------------------------------------------------------------------
# 9. 形状与契约
# ---------------------------------------------------------------------------

class ShapeContractTest(unittest.TestCase):
    def test_every_format_returns_the_same_keys(self):
        """下游按固定键取值；键跟着格式分叉就是运行时的 KeyError。"""
        docs = [pd.parse(docx_bytes(), "a.docx"), pd.parse(xlsx_bytes(), "b.xlsx"),
                pd.parse(pdf_bytes(["x"]), "c.pdf"), pd.parse("一行".encode(), "d.txt"),
                pd.parse(PNG, "e.png")]
        want = set(docs[0])
        for d in docs:
            with self.subTest(kind=d["kind"]):
                self.assertEqual(set(d), want)
        self.assertEqual(set(pd.merge(docs)), want)
        self.assertEqual(set(pd._failed_doc("x", "y")), want)

    def test_formats_lists_every_recognised_kind(self):
        listed = {f["kind"] for f in pd.formats()}
        self.assertEqual(listed, set(pd._KW.values()),
                         "上传页的说明和实际认的格式必须是同一份清单")
        self.assertTrue(all(f["label"] and f["how"] for f in pd.formats()))

    def test_char_cap_is_declared_once(self):
        """材料正文最终要落进案例表/留痕，两处上限迟早撞。"""
        self.assertIs(pd.MAX_CHARS, pk.MAX_TEXT_CHARS)

    def test_norm_is_stable_and_conservative(self):
        self.assertEqual(pd.norm(pd.norm("ＡＰＰ，登录 ")), pd.norm("APP，登录"))
        self.assertEqual(pd.norm("ＡＰＰ-01"), "app01")
        self.assertNotEqual(pd.norm("不予公开"), pd.norm("予以公开"),
                            "归一不许把意思相反的两个词折成同一个")
        self.assertEqual(pd.norm(None), "")

    def test_truncation_is_counted_at_segment_boundary(self):
        big = "\n".join(f"第{i}条 处理个人信息应当取得个人同意" for i in range(200))
        doc = pd.parse(big.encode(), "长文本.txt", max_chars=300)
        self.assertTrue(doc["truncated"])
        self.assertLessEqual(doc["chars"], 300)
        self.assertEqual(len(doc["segments"]), doc["counts"]["片段"])
        self.assertIn("没送进模型", "；".join(doc["warnings"]))


if __name__ == "__main__":
    unittest.main()
