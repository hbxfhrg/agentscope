# -*- coding: utf-8 -*-
"""双目/多目拼接图的切片适配层（:mod:`flows.alarm_recognize.tiles`）。

跑法::

    NO_PROXY= no_proxy= python app/tests/alarm_tiles_test.py

出处是 11-12 调研会议纪要技术接口段「多镜头处理：存在双目/多目摄像头，图片为多个画面
拼接（如上下叠加），比例固定，需 AI 侧按规则裁剪或识别」，配套要宏视给的是同一份纪要
任务第 8 项「提供多镜头（双目/三目等）的样例图片」。样张没到位，所以这里测的是我们自己
定的那把尺子（等分行列），不是某台设备的实测画面 —— 真样张到位后要改的是 ``slice_frame``
的切法，本文件的断言里凡是写「等分」的都应跟着换，写「整图口径」的都不该动。

盯五件事：

1. **布局参数的边界**：``1×1``、没传、传空 = 单画面（一次调用、字段一个不多）；写法不合
   约定或片数超上限 = 当场拒，不能当没传。后者尤其要紧：静默按整图跑一次，回给宏视的是
   「这条认过了」，而它其实只看了一眼挤在一起的两个画面。
2. **切分不丢像素**：除不尽时余数给最后一片，接缝中间不留谁都没看过的带子 —— 那正是
   「明明有人却报没事件」的形态。所以断言按面积收口（几片相加等于整图）。
3. **坐标还是同一把尺子**：子图内的 0~1 还原到整图的 0~1，``targets[].bbox`` 的含义一个字
   不变，宏视乘 ``image_width/height`` 就是像素框。
4. **合并只做汇总、不做判断**：场景取众数、事件并集去重、目标不跨片去重、文案加位置词。
   程序按框猜「两片里是不是同一个人」会把两个真目标并成一个假目标。
5. **不传 frame_layout 时逐字节沿用现路径**：一次模型调用、对外字段集合与值都不变。
   切片那条路多出来的是内部诊断键（``tiles``/``model`` 拼接），不进对外契约。
"""
import asyncio
import io
import json
import os
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

# 出站闸（common/outbound.py）默认不连「解析不了的主机名」；这一份里的 ``img`` 是替身主机名，
# 得列进白名单才轮得到替身客户端（闸本身由 tests/outbound_test.py 钉）。写成并集而不是
# setdefault：全量跑时别的测线可能已经先写过这一格，覆盖掉就把人家那批主机名弄丢了。
_hosts = {x.strip() for x in os.environ.get("OUTBOUND_ALLOW_HOSTS", "").split(",") if x.strip()}
os.environ["OUTBOUND_ALLOW_HOSTS"] = ",".join(sorted(_hosts | {"img"}))

from common import alarm_core as core            # noqa: E402
# 基类的取图桩在 setUp 里已经把 core.inline_image 换掉了，这里必须在打桩之前
# 就把真函数绑住，否则「换回真函数」换到的还是那个桩。
from common.alarm_core import inline_image as real_inline_image  # noqa: E402
from flows.alarm_recognize import tiles             # noqa: E402
from common import error_codes as ec             # noqa: E402
from common import task_db, task_repo, uploads   # noqa: E402
from flows.alarm_recognize import steps as st    # noqa: E402

from tests.alarm_api_test import _AlarmBase, _perception_json  # noqa: E402


def _frame(rows: int, cols: int, tile_w: int = 200, tile_h: int = 100) -> bytes:
    """合成一张等分拼接图：每片填一种可区分的纯色，切完能核对片序。"""
    from PIL import Image

    src = Image.new("RGB", (tile_w * cols, tile_h * rows))
    for r in range(rows):
        for c in range(cols):
            shade = 30 + 70 * (r * cols + c)
            src.paste((shade, 255 - shade, 128),
                      (c * tile_w, r * tile_h, (c + 1) * tile_w, (r + 1) * tile_h))
    buf = io.BytesIO()
    src.save(buf, format="JPEG", quality=95)
    return buf.getvalue()


def _size(data: bytes) -> tuple[int, int]:
    from PIL import Image

    with Image.open(io.BytesIO(data)) as im:
        return im.size


# ---------------------------------------------------------------------------
# 一、布局参数：什么算单画面、什么必须当场拒
# ---------------------------------------------------------------------------

class GridLayoutTest(unittest.TestCase):
    def test_absent_and_one_by_one_are_the_single_frame_path(self):
        """没传、传空、1×1 都是「这张图就一个画面」，不该为它多下载一次整图再原样切回去。"""
        for raw in (None, "", {}, {"rows": 1, "cols": 1}):
            self.assertIsNone(tiles.grid_of(raw), repr(raw))

    def test_declared_grids_come_back_as_rows_by_cols(self):
        self.assertEqual(tiles.grid_of({"rows": 2, "cols": 1}), (2, 1))
        self.assertEqual(tiles.grid_of({"rows": 1, "cols": 2}), (1, 2))
        self.assertEqual(tiles.grid_of({"rows": 2, "cols": 2}), (2, 2))

    def test_a_spoken_layout_is_understood(self):
        """看板直投 JSON 时有人写 "2x1"：口语写法收，顺序按「行×列」。"""
        self.assertEqual(tiles.grid_of("2x1"), (2, 1))
        self.assertEqual(tiles.grid_of(" 2 X 2 "), (2, 2))
        self.assertRaises(ec.AlarmError, tiles.grid_of, "2")
        self.assertRaises(ec.AlarmError, tiles.grid_of, "上下")

    def test_non_positive_or_non_integer_counts_are_refused(self):
        """0、负数、"2.0"、缺 cols 一律拒：这些写法落进 rows*cols 就是零片或错片。

        首尾空格收（" 2" 和 2 是同一个意思，为这种写法回一句拒只会多一轮对接往返），
        小数点写法拒（"2.0" 说不清是两行还是一行的零点几）。
        """
        for raw in ({"rows": 0, "cols": 1}, {"rows": -2, "cols": 1}, {"rows": "2.0", "cols": 1},
                    {"rows": " 2x", "cols": 1}, {"rows": 2}, {"rows": "a", "cols": 1},
                    ["rows", "cols"], 7):
            with self.subTest(raw=raw), self.assertRaises(ec.AlarmError) as ctx:
                tiles.grid_of(raw)
            self.assertIn(ec.FIELD_MISSING, ctx.exception.as_text())
        self.assertEqual(tiles.grid_of({"rows": " 2 ", "cols": "1"}), (2, 1))

    def test_over_the_tile_limit_is_refused_before_any_download(self):
        """3×3 = 9 片 = 一条报警九次视觉调用。上限只有一个来源（TILE_LIMIT），
        拒在登记之前，宏视看到的回执不会是「已受理」。"""
        with self.assertRaises(ec.AlarmError) as ctx:
            tiles.grid_of({"rows": 3, "cols": 3})
        self.assertIn(str(tiles.TILE_LIMIT), ctx.exception.as_text())
        self.assertEqual(tiles.grid_of({"rows": 1, "cols": tiles.TILE_LIMIT}), (1, 4))


# ---------------------------------------------------------------------------
# 二、切法：等分、余数给最后一片、一个像素都不丢
# ---------------------------------------------------------------------------

class RectsTest(unittest.TestCase):
    def test_even_split_is_exact_fractions(self):
        self.assertEqual(tiles.tile_rects(400, 200, 2, 1),
                         [[0.0, 0.0, 1.0, 0.5], [0.0, 0.5, 1.0, 0.5]])
        self.assertEqual(tiles.tile_rects(400, 200, 1, 2),
                         [[0.0, 0.0, 0.5, 1.0], [0.5, 0.0, 0.5, 1.0]])

    def test_remainder_goes_to_the_last_piece_and_nothing_is_lost(self):
        """除不尽时宁可某片比别人宽一个像素，也不能让接缝中间留出一条谁都没看过的带子。"""
        rects = tiles.tile_rects(5, 5, 2, 2)
        self.assertEqual(rects, [[0.0, 0.0, 0.4, 0.4], [0.4, 0.0, 0.6, 0.4],
                                 [0.0, 0.4, 0.4, 0.6], [0.4, 0.4, 0.6, 0.6]])
        for (x0, y0, rw, rh) in rects:                # 每片都在图内
            self.assertTrue(0 <= x0 < 1 and 0 <= y0 < 1 and 0 < rw <= 1 and 0 < rh <= 1)
        self.assertEqual(sum(rw for (x0, y0, rw, rh) in rects[0:2]), 1.0)
        self.assertEqual(sum(rh for (x0, y0, rw, rh) in rects[1::2]), 1.0)

    def test_slice_areas_add_up_to_the_whole_frame(self):
        from PIL import Image as _Image

        for (rows, cols, w, h) in ((2, 1, 401, 299), (1, 2, 640, 481), (2, 2, 333, 333)):
            with self.subTest(rows=rows, cols=cols):
                rects = tiles.tile_rects(w, h, rows, cols)
                pixels = sum((int((x0 + rw) * w) - int(x0 * w))
                             * (int((y0 + rh) * h) - int(y0 * h))
                             for (x0, y0, rw, rh) in rects)
                self.assertEqual(pixels, w * h, f"{rows}x{cols} 切片丢了 {w * h - pixels} 像素")
                self.assertEqual(len(rects), rows * cols)


class SliceFrameTest(unittest.TestCase):
    def test_pieces_are_the_right_size_in_the_right_order(self):
        data = _frame(2, 1, 200, 100)
        pieces, rects = tiles.slice_frame(data, 2, 1)
        self.assertEqual(len(pieces), 2)
        self.assertEqual(len(rects), 2)
        for p in pieces:
            self.assertEqual(_size(p), (200, 100))
            self.assertTrue(p[:2] == b"\xff\xd8", "切片存的是 JPEG，网关才解得开")

    def test_each_piece_carries_its_own_tile_not_its_neighbour(self):
        """片序按行主序：第一片是左上。回错了序，位置词和框就全对不上画面。

        不比精确色值：JPEG 是有损的，纯色往返会差一两个数；这里要比的是「四片各不相同、
        且顺序和贴进去的深浅一致」，这一点在编码之后仍然成立。
        """
        from PIL import Image

        pieces, _ = tiles.slice_frame(_frame(2, 2, 120, 90), 2, 2)
        seen = [tuple(Image.open(io.BytesIO(p)).convert("RGB").getpixel((60, 45)))
                for p in pieces]
        self.assertEqual(len(set(seen)), 4, seen)
        self.assertLess(seen[0][0], seen[1][0])
        self.assertLess(seen[2][0], seen[3][0])
        self.assertEqual([s[0] for s in seen], sorted(s[0] for s in seen))

    def test_a_frame_bigger_than_the_pixel_gate_is_refused_before_decode(self):
        """字节合规、像素超限：必须在看文件头时就拒掉，不能解完才发现吃了几百 MB。

        造一张 0.3 MB 左右的纯色 PNG（10000×10000 = 1 亿像素，实测解码占 286 MB）——
        字节闸门对它毫无办法。这一条钉的就是「内存被一条报文撑满」那个形态。
        """
        from PIL import Image

        im = Image.new("RGB", (10000, 10000), (9, 9, 9))
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        data = buf.getvalue()
        self.assertLess(len(data), tiles.MAX_FRAME_BYTES, "字节上它是合规的，才说明问题在像素")
        with self.assertRaises(ec.AlarmError) as ctx:
            tiles.slice_frame(data, 3, 1)
        self.assertIn(ec.IMAGE_UNAVAILABLE, ctx.exception.as_text())
        self.assertIn("超过切片上限", str(ctx.exception))

    def test_the_pixel_gate_is_hot(self):
        """上限是设置中心那一格，改完立刻生效（真三目样张 0.69M 像素，卡在它两侧试）。"""
        data = _frame(3, 1, 640, 360)          # 640×1080 = 691,200 px
        self.assertEqual(len(tiles.slice_frame(data, 3, 1)[0]), 3)
        os.environ["ALARM_MAX_FRAME_PIXELS"] = "500000"
        try:
            with self.assertRaises(ec.AlarmError) as ctx:
                tiles.slice_frame(data, 3, 1)
            self.assertIn("超过切片上限", str(ctx.exception))
        finally:
            os.environ.pop("ALARM_MAX_FRAME_PIXELS", None)
        self.assertEqual(len(tiles.slice_frame(data, 3, 1)[0]), 3, "摘掉 env 就该回到默认档")

    def test_repeated_slicing_leaves_no_image_objects_behind(self):
        """切片不累积内存：几百次之后不该有 PIL 图像对象还挂在引用链上。

        ``slice_frame`` 里所有图像对象都在 with 块内；这条把「回收」这件事钉成回归，
        以后谁把 with 改回裸 Image.open（栅格释放交给 GC 时机），这里会红。
        """
        import gc

        from PIL import Image

        data = _frame(3, 1, 640, 360)
        for _ in range(300):
            pieces, _rects = tiles.slice_frame(data, 3, 1)
            urls = [uploads.data_url(x) for x in pieces]
            del pieces, urls
        gc.collect()
        live = [o for o in gc.get_objects() if isinstance(o, Image.Image)]
        self.assertEqual(live, [], f"残留 {len(live)} 个 PIL 图像对象")

    def test_png_with_alpha_still_survives_the_slice(self):
        """PNG 带 alpha、灰度图存不回 JPEG；不 convert("RGB") 的话网关只回一句图片无法解析，
        而原因出在我们这一步。"""
        from PIL import Image as _Image

        src = _Image.new("RGBA", (200, 200), (10, 20, 30, 128))
        buf = io.BytesIO()
        src.save(buf, format="PNG")
        pieces, _ = tiles.slice_frame(buf.getvalue(), 2, 1)
        self.assertEqual(_size(pieces[0]), (200, 100))
        self.assertEqual(pieces[0][:2], b"\xff\xd8")


# ---------------------------------------------------------------------------
# 三、坐标还原：尺子还是那把整图的 0~1
# ---------------------------------------------------------------------------

class RemapTest(unittest.TestCase):
    def test_a_box_inside_a_tile_becomes_a_box_inside_the_frame(self):
        self.assertEqual(tiles.remap_bbox([0.1, 0.2, 0.3, 0.4], [0.0, 0.5, 1.0, 0.5]),
                         [0.1, 0.6, 0.3, 0.7])
        self.assertEqual(tiles.remap_bbox([0.5, 0.5, 1.0, 1.0], [0.5, 0.5, 0.5, 0.5]),
                         [0.75, 0.75, 1.0, 1.0])

    def test_the_four_decimals_of_the_slice_never_lose_a_real_target(self):
        """切片比例是四位小数外的除法，框可能压到 1.0000000002；越界夹回来而不是丢掉整条目标。"""
        self.assertEqual(tiles.remap_bbox([0.0, 0.0, 1.5, 1.5], [0.5, 0.5, 0.5, 0.5]),
                         [0.5, 0.5, 1.0, 1.0])

    def test_a_malformed_box_is_refused_not_guessed(self):
        for bad in (None, [0.1, 0.2, 0.3], "0.1,0.2,0.3,0.4", [0.1, 0.2, "x", 0.4]):
            self.assertIsNone(tiles.remap_bbox(bad, [0.0, 0.0, 1.0, 0.5]), repr(bad))

    def test_place_words_are_what_a_person_would_say(self):
        self.assertEqual([tiles.place_label(i, 2, 1) for i in (0, 1)], ["上半", "下半"])
        self.assertEqual([tiles.place_label(i, 1, 2) for i in (0, 1)], ["左半", "右半"])
        self.assertEqual([tiles.place_label(i, 2, 2) for i in range(4)],
                         ["左上", "右上", "左下", "右下"])
        self.assertEqual(tiles.place_label(2, 1, 4), "第 3 片")


# ---------------------------------------------------------------------------
# 四、合并：按片如实汇总，不做跨片判断
# ---------------------------------------------------------------------------

class MergeTest(unittest.TestCase):
    def _p(self, **over):
        base = {"scene": "商铺/门店", "has_valuable_target": True,
                "detected_events": ["人员进入"],
                "targets": [{"label": "人", "bbox": [0.1, 0.1, 0.2, 0.2], "confidence": 0.9}],
                "summary": "上半画面有一名人员", "rationale": "跨入门槛"}
        base.update(over)
        return base

    def test_scene_is_the_mode_and_other_is_not_a_scene(self):
        merged = tiles.merge_tiles([self._p(scene="家庭"), self._p(scene="商铺/门店"),
                                    self._p(scene="商铺/门店"), self._p(scene="其他")],
                                   tiles.tile_rects(4, 4, 2, 2), 2, 2)
        self.assertEqual(merged["scene"], "商铺/门店")
        merged = tiles.merge_tiles([self._p(scene=None), self._p(scene="鱼塘")],
                                   tiles.tile_rects(4, 4, 2, 1), 2, 1)
        self.assertEqual(merged["scene"], "鱼塘")
        self.assertEqual(tiles.merge_tiles([self._p(scene="其他")], [[0, 0, 1, 1]], 1, 1)
                         ["scene"], "其他")

    def test_events_are_the_union_in_tile_order_without_duplicates(self):
        merged = tiles.merge_tiles(
            [self._p(detected_events=["人员进入", "快递送达"]),
             self._p(detected_events=["车辆出现", "人员进入"])],
            tiles.tile_rects(4, 4, 2, 1), 2, 1)
        self.assertEqual(merged["detected_events"], ["人员进入", "快递送达", "车辆出现"])
        self.assertNotIn("dropped_events", merged, "那一格已从契约下掉，合并层也不该再造一个")

    def test_one_tile_with_a_target_is_enough_to_have_a_target(self):
        merged = tiles.merge_tiles([self._p(has_valuable_target=False),
                                    self._p(has_valuable_target=True)],
                                   tiles.tile_rects(4, 4, 2, 1), 2, 1)
        self.assertTrue(merged["has_valuable_target"])
        merged = tiles.merge_tiles([self._p(has_valuable_target=False),
                                    self._p(has_valuable_target=False)],
                                   tiles.tile_rects(4, 4, 2, 1), 2, 1)
        self.assertFalse(merged["has_valuable_target"])

    def test_boxes_are_remapped_and_kept_separate_across_tiles(self):
        """两片各有一个框 → 整图上两个框，位置不同。不跨片去重：同一个人在两片里都出现是
        设备视野重叠的事，程序按框猜「是不是同一个」只会把两个真目标并成一个假目标。"""
        merged = tiles.merge_tiles(
            [self._p(), self._p(targets=[{"label": "人", "bbox": [0.1, 0.1, 0.2, 0.2]}])],
            tiles.tile_rects(4, 4, 2, 1), 2, 1)
        self.assertEqual([t["bbox"] for t in merged["targets"]],
                         [[0.1, 0.05, 0.2, 0.1], [0.1, 0.55, 0.2, 0.6]])
        self.assertEqual([t["label"] for t in merged["targets"]], ["人", "人"])

    def test_a_bad_box_from_one_tile_does_not_take_the_others_down(self):
        merged = tiles.merge_tiles([self._p(targets=[{"label": "人", "bbox": [1, 2, 3]}]),
                                    self._p()], tiles.tile_rects(4, 4, 2, 1), 2, 1)
        self.assertEqual(len(merged["targets"]), 1)

    def test_text_is_the_model_s_own_words_with_a_place_word_on_front(self):
        """不重写成一句通顺的话：那是又一次模型调用，而且改写了模型原话，核对依据就断了。"""
        merged = tiles.merge_tiles([self._p(summary="有一名人员", rationale="跨入门槛"),
                                    self._p(summary="画面静止", rationale="没有目标")],
                                   tiles.tile_rects(4, 4, 2, 1), 2, 1)
        self.assertEqual(merged["summary"], "上半：有一名人员；下半：画面静止")
        self.assertEqual(merged["rationale"], "上半：跨入门槛；下半：没有目标")


# ---------------------------------------------------------------------------
# 五、取整图：多目那条路是我方下载，不是网关下载
# ---------------------------------------------------------------------------

class _FakeResp:
    def __init__(self, content: bytes, status: int = 200):
        self.content, self.status = content, status
        self.status_code = status          # 下载侧读的是这一格（流式那一版没有 .status）

    def raise_for_status(self):
        if self.status != 200:
            import httpx
            raise httpx.HTTPStatusError(
                f"HTTP {self.status}", request=httpx.Request("GET", "http://img/1.jpg"),
                response=httpx.Response(self.status))

    async def aiter_bytes(self, chunk_size: int | None = None):
        # 一次吐完：这些用例测的是「取到哪些字节 / 取不到时归哪个码」，不是分块本身
        if self.content:
            yield self.content


class _FakeStreamCtx:
    """``client.stream(...)`` 回的那个异步上下文。"""

    def __init__(self, resp):
        self.resp = resp

    async def __aenter__(self):
        return self.resp

    async def __aexit__(self, *exc):
        return False


class _FakeClient:
    """替掉 httpx.AsyncClient：测的是「取到字节 / 取不到时归哪个码」，不是真下载。

    12-04 起下载侧是 ``client.stream(...)`` + 边读边封顶（不再 ``await client.get()``
    一次性把 body 读进内存），替身跟着换成流式那一套形状。
    """

    def __init__(self, resp=None, exc=None):
        self.resp, self.exc = resp, exc
        self.urls: list = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def stream(self, method, url):
        self.urls.append(url)
        if self.exc is not None:
            raise self.exc
        return _FakeStreamCtx(self.resp)


class FrameBytesTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="alarm_tiles_")
        self.updir = Path(self.tmpdir) / "uploads"
        self.updir.mkdir(parents=True, exist_ok=True)
        patch = mock.patch.object(uploads, "UPLOAD_DIR", self.updir)
        patch.start()
        self.addCleanup(patch.stop)

    async def test_public_url_bytes_come_back(self):
        client = _FakeClient(_FakeResp(b"abc"))
        with mock.patch.object(uploads.httpx, "AsyncClient", lambda *a, **kw: client):
            self.assertEqual(await uploads.fetch_image_bytes("http://img/1.jpg"), b"abc")
        self.assertEqual(client.urls, ["http://img/1.jpg"])

    async def test_an_unreachable_or_empty_capture_is_IMAGE_UNAVAILABLE(self):
        """取不到图是「图片无法获取」，不是「模型调用失败」：码表分错类，宏视的兜底就走错支。"""
        import httpx

        for resp_or_exc in (_FakeResp(b"", 200), _FakeResp(b"x", 403),
                             httpx.ConnectError("name resolution failed")):
            client = _FakeClient(resp_or_exc) if not isinstance(resp_or_exc, Exception) \
                else _FakeClient(exc=resp_or_exc)
            with self.subTest(case=str(resp_or_exc)), \
                    mock.patch.object(uploads.httpx, "AsyncClient", lambda *a, **kw: client):
                got = await self._expect(uploads.fetch_image_bytes("http://img/x.jpg"))
                self.assertIn(ec.IMAGE_UNAVAILABLE, got.as_text())

    async def test_each_fetch_failure_names_its_own_cause(self):
        """失败文案一句只说一个原因：宏视按文案就能判断该改签名、改地址还是改大小。

        原来 403 与「出口 IP 没加白」并列写在同一句里，而 OSS 内网端点根本不是靠
        公网 IP 白名单解决的 —— 并列的那半句会让人去查一件与本问题无关的事。
        """
        import httpx

        cases = [
            (_FakeResp(b"x", 403), "预签名已过期"),
            (_FakeResp(b"x", 401), "签名缺失或已失效"),
            (_FakeResp(b"x", 404), "对象不存在"),
            (_FakeResp(b"x", 503), "回 HTTP 503"),
            (_FakeClient(exc=httpx.ConnectError("no route to host")), "同地域"),
            (_FakeClient(exc=httpx.ReadTimeout("read timed out")), "超时"),
        ]
        for item, want in cases:
            client = item if isinstance(item, _FakeClient) else _FakeClient(item)
            with self.subTest(case=want), \
                    mock.patch.object(uploads.httpx, "AsyncClient", lambda *a, **kw: client):
                got = await self._expect(uploads.fetch_image_bytes("http://img/x.jpg"))
                text = got.as_text()
                self.assertIn(ec.IMAGE_UNAVAILABLE, text)
                self.assertIn(want, text)
                self.assertNotIn("加白", text, f"文案还在并列两个原因：{text}")

    async def test_a_frame_bigger_than_the_budget_is_refused_not_decoded(self):
        """切片要先解像素，超大图在解码那一步就把 worker 线程占住几秒，不如当场说清超限。"""
        with mock.patch.object(uploads, "MAX_IMAGE_BYTES", 2):
            client = _FakeClient(_FakeResp(b"abcdef"))
            with mock.patch.object(uploads.httpx, "AsyncClient", lambda *a, **kw: client):
                got = await self._expect(uploads.fetch_image_bytes("http://img/big.jpg"))
            self.assertIn(ec.IMAGE_UNAVAILABLE, got.as_text())
            self.assertIn("MB", got.as_text())

    async def test_local_upload_is_read_from_disk(self):
        fid = uuid.uuid4().hex
        (self.updir / f"{fid}.jpg").write_bytes(b"jpegbytes")
        self.assertEqual(await uploads.fetch_image_bytes("", fid), b"jpegbytes")
        got = await self._expect(uploads.fetch_image_bytes("", "0" * 32))
        self.assertIn(ec.IMAGE_UNAVAILABLE, got.as_text())

    async def test_oversized_upload_is_refused_before_the_decode(self):
        fid = uuid.uuid4().hex
        (self.updir / f"{fid}.jpg").write_bytes(b"0" * 100)
        with mock.patch.object(uploads, "MAX_IMAGE_BYTES", 10):
            got = await self._expect(uploads.fetch_image_bytes("", fid))
        self.assertIn(ec.IMAGE_UNAVAILABLE, got.as_text())

    async def _expect(self, coro) -> ec.AlarmError:
        try:
            await coro
        except ec.AlarmError as e:
            return e
        self.fail("取图失败必须抛 AlarmError，不能把裸异常交给引擎重试")


# ---------------------------------------------------------------------------
# 六、编排：下载 → 切片 → 逐片并发 → 还原合并
# ---------------------------------------------------------------------------

class _FakePerceive:
    """注入给 ``perceive_stitched`` 的感知替身：记录每片吃到什么，返回可脚本化的结果。

    桩打在这一层而不是 ``vl_completion``，是因为切片层不该 import 视觉核心 —— 它只管
    「把 N 张子图各送一次、把回来的 N 份结果并成一份」，值域清洗和回灌重试归 core。
    """

    def __init__(self, *results):
        self.results = list(results) or [None]
        self.calls: list = []

    async def __call__(self, image_url, *, region=None, usage_out=None, **kw):
        self.calls.append({"image_url": image_url, "region": region, "kw": kw})
        if usage_out is not None:
            usage_out.setdefault("calls", 0)
            usage_out["calls"] += 1
        n = len(self.calls) - 1
        got = self.results[min(n, len(self.results) - 1)]
        if isinstance(got, BaseException):
            raise got
        return got if got is not None else {
            "scene": "商铺/门店", "has_valuable_target": True,
            "detected_events": ["人员进入"], "targets": [
                {"label": "人", "bbox": [0.1, 0.2, 0.3, 0.4], "confidence": 0.9}],
            "summary": "有一名人员", "rationale": "跨入门槛", "model": "stub-vl"}


class PerceiveStitchedTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # 取图这一刀替掉：本类测的是「切片 → 逐片送 → 还原合并」的编排，字节从哪儿来不归它管
        patch = mock.patch.object(tiles.uploads, "fetch_image_bytes",
                                  mock.AsyncMock(return_value=_frame(2, 1, 200, 100)))
        patch.start()
        self.addCleanup(patch.stop)

    async def test_n_pieces_are_sent_and_inlined_as_jpeg_data_urls(self):
        fake = _FakePerceive()
        merged = await tiles.perceive_stitched("http://img/1.jpg", "", (2, 1), perceive=fake)
        self.assertEqual(len(fake.calls), 2)
        for c in fake.calls:
            self.assertTrue(c["image_url"].startswith("data:image/jpeg;base64,"))
        self.assertEqual(len({c["image_url"] for c in fake.calls}), 2, "两片内容必须不同")
        self.assertEqual(merged["tiles"], {"rows": 2, "cols": 1, "calls": 2})
        self.assertEqual(len(merged["targets"]), 2)

    async def test_the_tiles_run_concurrently_not_one_after_another(self):
        """纪要里宏视要的是「70% 请求 10 秒内」：串行四片就是四次模型耗时相加。

        每片都要等到「四片都进来了」才回，所以串行跑第一片就等不到第二片，五秒超时；
        并发跑则第四片进来时闸门一起开。
        """
        arrived: list = []
        gate = asyncio.Event()

        async def barrier(image_url, **kw):
            arrived.append(image_url)
            if len(arrived) == 4:
                gate.set()
            await asyncio.wait_for(gate.wait(), 5)
            return {"summary": "有一名人员", "rationale": "跨入门槛"}

        merged = await tiles.perceive_stitched("http://img/1.jpg", "", (2, 2),
                                               perceive=barrier)
        self.assertEqual(len(arrived), 4)
        self.assertEqual(merged["tiles"]["calls"], 4)

    async def test_region_and_model_args_reach_every_piece(self):
        """区域附加句和档位是每次感知都要吃的：漏给某一片，那一片就按无区域口径判。"""
        fake = _FakePerceive()
        await tiles.perceive_stitched("http://img/1.jpg", "", (1, 2), perceive=fake,
                                      region="门口", model="qwen4-max", enable_thinking=False)
        self.assertEqual({c["region"] for c in fake.calls}, {"门口"})
        self.assertEqual({c["kw"]["model"] for c in fake.calls}, {"qwen4-max"})
        self.assertEqual({c["kw"]["enable_thinking"] for c in fake.calls}, {False})

    async def test_the_usage_bucket_is_shared_so_the_bill_survives_a_failure(self):
        """失败前发出的其余调用照样花钱，账记在调用方手里的那个桶里。"""
        fake = _FakePerceive({"summary": "s", "rationale": "r"},
                             ec.AlarmError(ec.RESULT_INVALID, "第三片没出合规结果"))
        bucket: dict = {}
        with self.assertRaises(ec.AlarmError) as ctx:
            await tiles.perceive_stitched("http://img/1.jpg", "", (2, 2), perceive=fake,
                                          usage_out=bucket)
        self.assertIn("第三片", ctx.exception.as_text())
        self.assertGreaterEqual(bucket.get("calls", 0), 1)

    async def test_one_bad_tile_fails_the_whole_alarm(self):
        """不返回「其余片都看了」的半成品：少一片等于对那一半画面下了「没有异常」的假结论。"""
        for exc in (ec.AlarmError(ec.IMAGE_UNAVAILABLE, "抓图取不到"), ValueError("意外异常")):
            with self.subTest(exc=exc):
                fake = _FakePerceive(exc)
                got = await self._expect(tiles.perceive_stitched(
                    "http://img/1.jpg", "", (2, 1), perceive=fake))
                self.assertIsInstance(got, ec.AlarmError)

    async def test_models_are_reported_as_one_field_deduped(self):
        fake = _FakePerceive(*[{"summary": "s", "rationale": "r", "model": "a"},
                               {"summary": "s", "rationale": "r", "model": "b"}])
        merged = await tiles.perceive_stitched("http://img/1.jpg", "", (2, 1), perceive=fake)
        self.assertEqual(merged["model"], "a/b")

    async def _expect(self, coro):
        try:
            await coro
        except ec.AlarmError as e:
            return e
        self.fail("一片出事必须整条判失败")


# ---------------------------------------------------------------------------
# 七、11-23 起整张图算一次：第一步照收 ``frame_layout``，不切也不再拒
# ---------------------------------------------------------------------------

class ReceiveAlarmTest(unittest.IsolatedAsyncioTestCase):
    """这一组以前钉的是「坏布局在第一步就拒」。口径改了，拒的理由没了。

    留下的两条规矩：① ``frame_layout`` 原样带进任务行（排障要看对方传了什么）；
    ② 任何写法都不拦，也不改变处理 —— 一条报警一次视觉调用，双目三目四目都一样。
    切图机制本身还在 :mod:`flows.alarm_recognize.tiles`，上面那几组单元测试钉的就是它；
    真要回摆，先回摆的是那几组，不是这一组。
    """
    async def _run(self, payload: dict):
        return await st.receive_alarm({"text": json.dumps(payload, ensure_ascii=False)})

    async def test_every_layout_is_carried_through_untouched(self) -> None:
        for raw in ({"rows": 2, "cols": 1}, {"rows": 3, "cols": 1},
                    {"rows": 2, "cols": 2}, {"rows": 3, "cols": 3}):
            with self.subTest(raw=raw):
                got = await self._run({"image_url": "http://img/1.jpg", "frame_layout": raw})
                self.assertTrue(got.ok, got.error)
                self.assertEqual(got.data["frame_layout"], raw)
                self.assertNotIn("frame_grid", got.data,
                                 "又去解布局、准备切图 —— 这条口径已经关了")

    async def test_absent_layout_is_the_same_path(self) -> None:
        got = await self._run({"image_url": "http://img/1.jpg"})
        self.assertTrue(got.ok, got.error)
        self.assertIsNone(got.data["frame_layout"])

    async def test_nonsense_layout_is_no_longer_refused(self) -> None:
        """垃圾写法也照收：不做事的字段不能拒人，那样只剩「传了不做事还挨一顿」。"""
        for raw in ("2", {"rows": 0, "cols": 1}, {"rows": "x", "cols": 1}):
            with self.subTest(raw=raw):
                got = await self._run({"image_url": "http://img/1.jpg", "frame_layout": raw})
                self.assertTrue(got.ok, got.error)
                self.assertEqual(got.data["frame_layout"], raw)


class TriLensTest(unittest.TestCase):
    """三目：等分三片这一路。

    11-20 那次 A/B 只跑了双目，三目当时靠的是「双目样张证实了等分假设」这一层推理。
    盘上的三目样张（``室内-委外\\三目``，54 张）尺寸清一色 640×1080，而单目是 640×360
    —— 1080 = 3×360，等分成立，且每片右上角各自带时间水印，所以「切片不丢水印」这条
    对三目同样成立。这一类把那条路从推理改成钉住的：以后谁动 `tile_rects` 的取整、
    动 `TILE_LIMIT`、动片序，这里会当场红，而不是等宏视报「第三片画面没结论」。
    """

    def test_three_tiles_are_accepted_by_the_layout_gate(self) -> None:
        """3×1（上下三片）与 1×3（左右三片）都合法：三片没超 4 片上限。"""
        self.assertEqual(tiles.grid_of({"rows": 3, "cols": 1}), (3, 1))
        self.assertEqual(tiles.grid_of({"rows": 1, "cols": 3}), (1, 3))
        self.assertEqual(tiles.grid_of("3x1"), (3, 1))       # 口语写法照收

    def test_thirds_covers_the_frame_with_no_seam_left_over(self) -> None:
        """三等分不留缝：片框高度和正好 1.0，除不尽时余数归最后一片。"""
        rects = tiles.tile_rects(640, 1080, 3, 1)
        self.assertEqual(len(rects), 3)
        self.assertEqual([round(r[1], 4) for r in rects], [0.0, 0.3333, 0.6667])
        self.assertEqual(round(sum(r[3] for r in rects), 10), 1.0)
        # 除不尽的那一档：1081 高切三行，像素必须一个不丢
        odd = tiles.tile_rects(640, 1081, 3, 1)
        pixels = sum(int((y0 + rh) * 1081) - int(y0 * 1081) for (_, y0, _, rh) in odd)
        self.assertEqual(pixels, 1081)

    def test_a_real_trilens_frame_splits_into_three_single_lens_tiles(self) -> None:
        """真三目尺寸 640×1080 切完就是三张 640×360，和单目机同一形状。"""
        pieces, _ = tiles.slice_frame(_frame(3, 1, 640, 360), 3, 1)
        self.assertEqual([_size(p) for p in pieces], [(640, 360)] * 3)
        # 片序按行主序：上 → 中 → 下，深浅一致递增（回错序位置词和框就全对不上画面）
        from PIL import Image

        seen = [Image.open(io.BytesIO(p)).convert("RGB").getpixel((320, 180))[0]
                for p in pieces]
        self.assertEqual(seen, sorted(seen), seen)
        self.assertEqual(len(set(seen)), 3, "三片必须是三种不同内容，切重了就算不过")

    def test_boxes_from_the_third_tile_land_in_the_bottom_third(self) -> None:
        """第三片（最下面那片）里模型说的「整片」，还原回整图要落在下三分之一。"""
        rects = tiles.tile_rects(640, 1080, 3, 1)
        box = tiles.remap_bbox([0.0, 0.0, 1.0, 1.0], rects[2])
        self.assertEqual([round(v, 3) for v in box], [0.0, 0.667, 1.0, 1.0])

    def test_place_words_for_three_tiles_say_the_number_not_a_direction(self) -> None:
        """三片的给人看的词目前是「第 1/2/3 片」，不是「上/中/下」。

        钉的是今天真实的样子，不是我认为应该的样子：双目说「上半/下半」、四目说「左上/
        右下」，三目还没有对应的词表。要不要换成「上/中/下」是改文案，改了得同步确认单
        里 summary 那句话的口径，所以这里先如实记下来。
        """
        self.assertEqual([tiles.place_label(i, 3, 1) for i in (0, 1, 2)],
                         ["第 1 片", "第 2 片", "第 3 片"])


class TriLensStitchedTest(unittest.IsolatedAsyncioTestCase):
    """三目走完整编排：三片各送一次、并发、合并成一份整图口径。"""

    async def test_three_pieces_are_sent_and_merged_as_one_frame_result(self) -> None:
        with mock.patch.object(tiles.uploads, "fetch_image_bytes",
                               mock.AsyncMock(return_value=_frame(3, 1, 640, 360))):
            fake = _FakePerceive()
            merged = await tiles.perceive_stitched("http://img/1.jpg", "", (3, 1),
                                                   perceive=fake)
        self.assertEqual(len(fake.calls), 3, "三目就该打三次视觉调用")
        self.assertEqual(len({c["image_url"] for c in fake.calls}), 3, "三片内容必须各不相同")
        self.assertEqual(merged["tiles"], {"rows": 3, "cols": 1, "calls": 3})
        # 用量按次记账：一条三目报警 = 三次调用，容量与钱都按三倍算
        self.assertEqual(merged["usage"]["calls"], 3)
        self.assertEqual(len(merged["targets"]), 3, "每片一个目标，合并后三个、不跨片去重")

    async def test_the_three_tiles_run_concurrently(self) -> None:
        """三片并发：串行三片就是把一次报警的时延乘成三倍，宏视要的是 70% 十秒内。"""
        arrived: list = []
        gate = asyncio.Event()

        async def barrier(image_url, **kw):
            arrived.append(image_url)
            if len(arrived) == 3:
                gate.set()
            try:
                await asyncio.wait_for(gate.wait(), timeout=5)
            except asyncio.TimeoutError:
                raise AssertionError("三片没凑齐 = 在串行跑") from None
            return {"scene": "客厅", "has_valuable_target": True,
                    "detected_events": ["人员进入"],
                    "targets": [{"label": "人", "bbox": [0.1, 0.1, 0.4, 0.4],
                                 "confidence": 0.8}],
                    "summary": "有人", "rationale": "画面里有人", "model": "m"}

        with mock.patch.object(tiles.uploads, "fetch_image_bytes",
                               mock.AsyncMock(return_value=_frame(3, 1, 640, 360))):
            merged = await tiles.perceive_stitched("http://img/1.jpg", "", (3, 1),
                                                   perceive=barrier)
        self.assertEqual(len(arrived), 3)
        self.assertEqual(merged["tiles"]["calls"], 3)


# ---------------------------------------------------------------------------
# 八、接口契约：不传 = 现路径逐字节不变；传了 = 只多花模型调用，不多发字段
# ---------------------------------------------------------------------------

class TilesContractTest(_AlarmBase):
    """真接口 + 真流程 + 真切片，只在 ``vl_completion`` 和「取图那一次下载」两处打桩。

    切片那条路是**我方**下载整图，单画面那趟是视觉网关下载；这一层区别只能靠桩看见，所以
    下面几条除了数字段和调用次数，还数 ``self.dl.urls`` —— 该下的下一条没少下，不该下的
    一条都没多下。整图用 Pillow 现合成的上下叠加双目图，不依赖仓库里的二进制素材。
    """

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        # 切片那条路是**我方**下载整图（单画面那趟是视觉网关下载）。替掉 httpx.AsyncClient
        # 而不是走本地上传件：这样测的是真接口 + 真下载接线，且能看见「我方到底下没下这张图」。
        self.frame = _frame(2, 1, 320, 240)
        self.dl = _FakeClient(_FakeResp(self.frame))
        patch = mock.patch.object(uploads.httpx, "AsyncClient", lambda *a, **kw: self.dl)
        patch.start()
        self._patches.append(patch)
        # 这一组测的就是「谁去取这张图」，所以把基类那层取图桩换回真函数；
        # 下载本身仍由 _FakeClient 接管，不出网、也数得清下了几次。
        back = mock.patch("common.alarm_core.inline_image", new=real_inline_image)
        back.start()
        self._patches.append(back)

    async def _recognize(self, body: dict) -> dict:
        return self.data(await self.client.post("/api/ai/recognize", json=body))

    async def test_without_frame_layout_we_fetch_and_inline_once(self):
        """单画面也由我方取图：甲方给的是 OSS 内网端点的预签名地址，视觉网关在他们的 VPC 外
        取不到（11-20 实测：同地域 ECS 0.006 秒拿到 403、公网侧连接超时），所以地址先由我们
        下载、再转 base64 内联送模型。对外字段、调用次数与账都不变，变的只有「谁去取图」。"""
        vl = self.script_vl(_perception_json(detected_events=["人员进入"]))
        data = await self._recognize({"image_url": "http://img/plain.jpg",
                                      "event_id": "ev-plain",
                                      "config": {"focus_events": ["人员进入"]}})
        self.assertEqual(vl.n, 1)
        self.assertEqual(self.dl.urls, ["http://img/plain.jpg"], "整图由我方下载一次")
        sent = vl.calls[0][0][2]
        self.assertTrue(sent.startswith("data:image/"),
                        f"送模型的必须是内联字节，不是那个内网地址：{sent[:48]}")
        self.assertNotIn("http://img/plain.jpg", sent)
        self.assertEqual(data["targets"][0]["bbox"], [0.1, 0.2, 0.3, 0.6])
        self.assertEqual(data["summary"], "一名人员进入店内")
        self.assertNotIn("tiles", data)

    async def test_a_retry_reuses_the_bytes_it_already_downloaded(self):
        """回灌重试与换备用档都不重新取图：一次报警只下载一次，重试多的是模型调用。"""
        vl = self.script_vl("不是 JSON", "还不是 JSON",
                            _perception_json(detected_events=["人员进入"]))
        data = await self._recognize({"image_url": "http://img/retry.jpg",
                                      "event_id": "ev-retry",
                                      "config": {"focus_events": ["人员进入"]}})
        self.assertEqual(data["detected_events"], ["人员进入"])
        self.assertEqual(len(self.dl.urls), 1, f"下载应只做一次，实际 {self.dl.urls}")
        self.assertGreaterEqual(vl.n, 3, "内容不合约定的回灌照样打满三遍")

    async def test_a_stereo_layout_now_costs_one_call(self) -> None:
        """11-23 起拼接图也按一张算：带 ``frame_layout`` 就是一次调用、一份模型原话。

        改造前这一条钉的是「上下两片各认一次、摘要拼成『上半：…；下半：…』」。现在宏视要的是
        「AI 分析后只有一个唯一的结果」，所以两片那种写法连同 ``llm_calls=2`` 一起作废；
        留下的规矩是：字段集不变、整图仍只下载一次、摘要就是模型那一句。
        """
        from flows import FLOW_REGISTRY
        declared = set(FLOW_REGISTRY["alarm_recognize"]["output"]["fields"])
        vl = self.script_vl(_perception_json(detected_events=["人员进入"]))
        data = await self._recognize({"image_url": "http://img/stereo.jpg",
                                      "event_id": "ev-stereo",
                                      "frame_layout": {"rows": 2, "cols": 1},
                                      "config": {"focus_events": ["人员进入"]}})
        self.assertEqual(vl.n, 1, "整张一次；切片的时代过去了")
        self.assertEqual(self.dl.urls, ["http://img/stereo.jpg"], "整图仍只下载一次")
        self.assertEqual(set(data), (declared - {"display", "business_reason_display",
                                                 "days_in_range", "days_configured",
                                                 "events_in_region",
                                                 "events_outside_region", "region_check",
                                                 "watch_targets", "standard_events",
                                                 "custom_events"})
                         | {"task_id", "elapsed_ms", "usage",
                            "queue_pending", "queue_running", "throttle"},
                         "不切之后对外字段一条不多一条不少"
                         "（display 与 business_reason_display 只在带 lang 时出现，"
                         "区域那三格只在带 regions 时出现，"
                         "watch_targets 只在带了点名对象时出现）")
        self.assertNotIn("tiles", data)
        self.assertTrue(data["suggest_alarm"])
        self.assertEqual(data["focus_hit"], ["人员进入"])
        # 模型给的就是整图坐标，不再有「还原到整图」这一步，读数与直接认一次逐字相同
        self.assertEqual([t["bbox"] for t in data["targets"]], [[0.1, 0.2, 0.3, 0.6]])
        self.assertEqual(data["summary"], "一名人员进入店内")

    async def test_an_unreachable_capture_is_a_picture_problem_not_a_model_one(self):
        """预签名过期 → HTTP 403：按码表该回「图片无法获取」（补图再重推），
        不是「模型调用失败」（去查模型侧）。宏视是按码分支的，码错了兜底就走错支。"""
        self.dl.resp = _FakeResp(b"<Error>AccessDenied</Error>", 403)
        vl = self.script_vl(_perception_json())
        body = self.body_of(await self.client.post("/api/ai/recognize", json={
            "image_url": "http://img/403.jpg", "event_id": "ev-403",
            "frame_layout": {"rows": 2, "cols": 1}}))
        self.assertFalse(body["ok"], body)
        self.assertEqual(body["code"], ec.IMAGE_UNAVAILABLE, body["error"])
        self.assertIn("预签名已过期", body["error"])
        self.assertEqual(vl.n, 0, "取图失败不该惊动模型")
        row = await task_repo.get_by_biz_key("alarm_recognize", "ev-403")
        self.assertEqual(row.status, task_db.FAILED, row.error)

    async def test_an_over_limit_layout_is_taken_in_and_still_costs_one_call(self) -> None:
        """11-23 起连 3×3 都不拒了：这一格既然不参与处理，拒它就是「传了不做事还挨一顿」。

        以前这条钉的是「9 片的布局在登记前 400，一次下载都不发生，也不留任务行」——那个理由
        （悄悄烧九次调用）随着切片停用一起没了。今天要看的是反面：照收、照样只下一次、只打一次，
        并且任务行里留着这一格，排障时能看出对方到底传了什么。
        """
        vl = self.script_vl(_perception_json())
        data = await self._recognize({"image_url": "http://img/9.jpg", "event_id": "ev-9-grid",
                                      "frame_layout": {"rows": 3, "cols": 3}})
        self.assertTrue(data["suggest_alarm"], data["business_reason"])
        self.assertEqual(vl.n, 1, "整张一次，与 rows×cols 写什么无关")
        self.assertEqual(self.dl.urls, ["http://img/9.jpg"])
        row = await task_repo.get_by_biz_key("alarm_recognize", "ev-9-grid")
        self.assertEqual(row.status, task_db.SUCCEEDED, row.error)
        # 照收就要照存 —— 任务行存的是 ``input.text`` 那段 JSON（排障时按这一段回看对方传了
        # 什么），布局在里面而不是单独的键，所以要解开再比，按字符串找会被转义骗过。
        stored = json.loads(((row.input or {}).get("text")) or "{}")
        self.assertEqual(stored.get("frame_layout"), {"rows": 3, "cols": 3})

    async def test_a_tier_and_a_layout_combine_without_one_losing_the_other(self):
        """宏视点档 + 声明双目：档照样生效，但只打一次 —— 少接一处就是「以为按高档付了钱」。"""
        vl = self.script_vl(_perception_json())
        await self._recognize({"image_url": "http://img/tier.jpg", "event_id": "ev-tier-tiles",
                               "model_tier": "high",
                               "frame_layout": {"rows": 2, "cols": 1}})
        self.assertEqual(vl.n, 1)
        self.assertEqual({c[1]["model"] for c in vl.calls}, {"qwen4-max"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
