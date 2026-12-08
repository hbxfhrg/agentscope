# -*- coding: utf-8 -*-
"""多目拼接图「第几格」的几何层（12-08 与宏视对定的口径）。

客户说的「第 3 个画面」不是一块区域，而是**几幅整图里的第几幅**：双目=竖向两格、
三目=竖向三格、四目=2×2，格号**行优先**（每行从左到右、行与行从上到下）。
素材对得上：640×720=2×1、640×1080=3×1，每格正好 640×360，等分、无黑边无间距。

所以这里只做等分算术，不做"猜布局"；不等分的机型真遇到再补每格矩形。
"""
import os
import sys
import unittest

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from common import alarm_core as core  # noqa: E402


class PanelLayoutTest(unittest.TestCase):
    def test_the_three_shapes_we_agreed_on(self) -> None:
        self.assertEqual(core.panel_layout({"rows": 2, "cols": 1}), (2, 1))
        self.assertEqual(core.panel_layout({"rows": 3, "cols": 1}), (3, 1))
        self.assertEqual(core.panel_layout({"rows": 2, "cols": 2}), (2, 2))

    def test_single_frame_and_nonsense_are_no_layout(self) -> None:
        # 单画面没有"第几格"可说；超过四格不是同一台设备的拼接图
        for raw in (None, {}, {"rows": 1, "cols": 1}, {"rows": 5, "cols": 1},
                    {"rows": 0, "cols": 2}, {"rows": "x", "cols": 1}, "第3格"):
            with self.subTest(raw=raw):
                self.assertIsNone(core.panel_layout(raw))

    def test_row_major_numbering(self) -> None:
        """四目：1=左上、2=右上、3=左下、4=右下（客户对定的数法，不是我推的）。"""
        rects = [core.panel_rect(2, 2, i) for i in range(1, 5)]
        self.assertEqual(rects, [[0.0, 0.0, 0.5, 0.5], [0.5, 0.0, 1.0, 0.5],
                                 [0.0, 0.5, 0.5, 1.0], [0.5, 0.5, 1.0, 1.0]])
        self.assertIsNone(core.panel_rect(2, 2, 5), "越界的格号不给框")
        self.assertIsNone(core.panel_rect(2, 2, 0))

    def test_vertical_shapes_split_the_frame(self) -> None:
        self.assertEqual(core.panel_regions(3, 1),
                         [{"name": "第1格", "bbox": [0.0, 0.0, 1.0, round(1 / 3, 4)]},
                          {"name": "第2格", "bbox": [0.0, round(1 / 3, 4), 1.0,
                                                     round(2 / 3, 4)]},
                          {"name": "第3格", "bbox": [0.0, round(2 / 3, 4), 1.0, 1.0]}])
        self.assertEqual([r["name"] for r in core.panel_regions(2, 2)],
                         ["第1格", "第2格", "第3格", "第4格"])

    def test_a_target_belongs_to_exactly_one_panel(self) -> None:
        # 中心点落哪格就是哪格：一个目标只属于一幅画面，不存在"相邻两格各算一次"
        self.assertEqual(core.panel_of_bbox([0.05, 0.05, 0.2, 0.2], 2, 2), 1)
        self.assertEqual(core.panel_of_bbox([0.7, 0.1, 0.9, 0.3], 2, 2), 2)
        self.assertEqual(core.panel_of_bbox([0.1, 0.6, 0.3, 0.9], 2, 2), 3)
        self.assertIsNone(core.panel_of_bbox(None, 2, 2))
        self.assertIsNone(core.panel_of_bbox([0.1, 0.1, 0.2, 0.2], 0, 0))


class PanelSizeTest(unittest.TestCase):
    """布局从图片尺寸自动推（12-08 他拍 (a)：不让宏视多传一格）。"""

    def test_the_sizes_in_their_material_map_to_the_agreed_shapes(self) -> None:
        # 素材实测每格都是 640×360：640×720=双目上下、640×1080=三目上中下、1280×720=四目 2×2
        self.assertEqual(core.panel_layout_from_size(640, 720), (2, 1))
        self.assertEqual(core.panel_layout_from_size(640, 1080), (3, 1))
        self.assertEqual(core.panel_layout_from_size(1280, 720), (2, 2))

    def test_sizes_that_do_not_divide_evenly_are_no_layout(self) -> None:
        """推不出唯一布局就当没有：猜错一次，客户说的第 3 格就是另一幅画面。"""
        for w, h in [(640, 360), (480, 480), (1672, 941), (1182, 1330),
                     (2560, 720), (0, 0), (640, 721)]:
            with self.subTest(size="%dx%d" % (w, h)):
                self.assertIsNone(core.panel_layout_from_size(w, h))

    def test_an_explicit_layout_wins_over_the_size(self) -> None:
        self.assertEqual(core.panel_layout_of({"frame_layout": {"rows": 2, "cols": 1}},
                                              [640, 1080]), (2, 1))
        self.assertEqual(core.panel_layout_of({}, [640, 1080]), (3, 1))
        self.assertEqual(core.panel_layout_of({}, {"width": 640, "height": 720}), (2, 1))
        self.assertIsNone(core.panel_layout_of({}, None))
        self.assertIsNone(core.panel_layout_of({}, "640x720"), "形状不对就当没给")


class FrameNumberTest(unittest.TestCase):
    def test_the_ways_customers_point_at_a_panel(self) -> None:
        for said, want in [("第3个画面不用提醒", 3), ("第2路有人就报", 2),
                           ("第3格有人就提醒", 3), ("第3画面有人", 3),
                           ("第2通道别吵我", 2), ("第3镜头有人提醒", 3)]:
            with self.subTest(said=said):
                self.assertEqual(core.frame_index_said(said), want)

    def test_these_are_not_a_panel_reference(self) -> None:
        # 「第3个人」是数量那一族，不能被当成格号（量词「个」必须真跟画面类名词）
        for said in ("第3个人出现就提醒", "那个角两个屏都看得到", "有人出现就提醒",
                     "第9格", "第三个"):
            with self.subTest(said=said):
                self.assertIsNone(core.frame_index_said(said))


if __name__ == "__main__":
    unittest.main()
