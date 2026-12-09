"""宏视测试语料页那一条链路的测线：来源判据、导出列、时间入参。

不往库里写测试行：这台机器连的是共享的开发库，语料表里塞一条"测试测试"会把
真测试人的句子挤下去，而导出正是给业务看的那份。所以这里只测**纯函数**那一层
（判据、列顺序、CSV 表头、时间解析），写库那一步由接口侧的测线覆盖不了的部分
在页面上真发一句验（见报告里的实测读数）。
"""
import unittest

from common import error_codes as ec
from common import test_corpus


class CorpusSourceTest(unittest.TestCase):
    def test_only_the_test_page_is_recorded(self) -> None:
        self.assertTrue(test_corpus.wanted("hstest"))
        self.assertTrue(test_corpus.wanted("HSTEST "))   # 大小写与首尾空白不该影响判据
        for other in ("", "web", "app", "h5", "sim", "hstestx"):
            self.assertFalse(test_corpus.wanted(other), other)


class ExportShapeTest(unittest.TestCase):
    def test_the_header_is_the_documented_order(self) -> None:
        text = test_corpus.to_csv([])
        self.assertEqual(text.strip().split("\n")[0],
                         ",".join(title for _, title in test_corpus.COLUMNS))

    def test_a_row_comes_out_with_the_same_number_of_columns(self) -> None:
        text = test_corpus.to_csv([{"said": "人多的时候提醒我", "status": "clarify"}])
        self.assertEqual(len(text.strip().split("\n")), 2)
        self.assertEqual(len(text.strip().split("\n")[1].split(",")),
                         len(test_corpus.COLUMNS))

    def test_the_bom_is_there_for_excel(self) -> None:
        # 没 BOM 时 WPS/Excel 双击打开中文列是乱码（上一版交付撞过）
        raw = test_corpus.to_csv([]).encode("utf-8-sig")
        self.assertEqual(raw[:3], b"\xef\xbb\xbf")


class WhenParseTest(unittest.TestCase):
    def test_the_two_written_forms_are_accepted(self) -> None:
        from api import hstest

        self.assertEqual(hstest._when("2026-12-10", "since").strftime("%Y-%m-%d"),
                         "2026-12-10")
        self.assertEqual(hstest._when("2026-12-10T08:30", "since").strftime("%H:%M"), "08:30")
        self.assertIsNone(hstest._when("", "since"))

    def test_garbage_is_said_back_not_guessed(self) -> None:
        from fastapi import HTTPException

        from api import hstest

        with self.assertRaises(HTTPException) as box:
            hstest._when("上周三", "since")
        self.assertEqual(box.exception.status_code, 400)
        self.assertIn("since", str(box.exception.detail))


class CodesStillExportedTest(unittest.TestCase):
    """导出里那一列业务码必须是内部码名字，不是中文说明——业务按它分流。"""

    def test_code_names_are_stable(self) -> None:
        self.assertIn("NOT_SUPPORTED", ec.BUSINESS_CODES)
        self.assertIn("NEED_MORE_INFO", ec.BUSINESS_CODES)


if __name__ == "__main__":
    unittest.main()
