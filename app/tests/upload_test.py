# -*- coding: utf-8 -*-
"""上传接口的契约测试：POST 存件、GET 取件、取件那一条的安全收口，以及拿上传件认区域。

跑法::

    python app/tests/upload_test.py

为什么要专门盯 GET：``uploads/`` 是一个目录混着放的地方 —— PIA 的 xlsx/docx、ASR 的
录音、模拟 H5 页选的抓图都写在这儿，而后台口令存在服务同源浏览器的 localStorage 里。
整目录静态挂出去的话，哪天传上来一个 ``.html``，浏览器就会以本服务同源的身份执行它 ——
上传即 XSS。所以取件这一条只认 uuid 那 32 位十六进制、只放图片后缀，而且不写进
``/openapi.json``：对外契约里上传那条只有 POST，已交付的快照不该因为模拟页取图多一个口。

``POST /api/ai/regions`` 也放在这一份里：它的入参就是这里的 ``file_id``，认不出图时
「取件取不到」和「没打模型」是同一个前提，两个用例共用一套临时目录与替身。

用例只往临时目录写，不碰运行时那一份 ``app/uploads/``；跑完把改过的环境变量还原回原样，
不留给同进程的后一个套件（这一条在 flow_api_test 那边已经欠过一次）。
"""
import base64
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from common import runtime  # noqa: E402

API_KEY = "***"

# 1x1 的 PNG：够浏览器和类型判断认成图片，不必往仓库里塞二进制素材
_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def _build_app():
    from fastapi import FastAPI

    from api import routers

    app = FastAPI()
    for r in routers:
        app.include_router(r)
    return app


class _UploadBase(unittest.IsolatedAsyncioTestCase):
    """鉴权依赖要设置中心、设置中心要库 —— 所以这一份也得起临时 sqlite + runtime。"""

    _TOUCH = ("FLOW_DB_URL", "API_KEY", "FLOW_WORKER_CONCURRENCY", "FLOW_RUNTIME")

    async def asyncSetUp(self) -> None:
        from common import uploads as up

        self._env_backup = {k: os.environ.get(k) for k in self._TOUCH}
        self.tmpdir = Path(tempfile.mkdtemp(prefix="upload_test_"))
        db = os.path.join(self.tmpdir, "upload.db").replace("\\", "/")
        os.environ["FLOW_DB_URL"] = f"sqlite+aiosqlite:///{db}"
        os.environ["API_KEY"] = API_KEY
        os.environ["FLOW_WORKER_CONCURRENCY"] = "1"
        # 这一份只验「存进去取得回来」，不跑任务：关掉运行时就只连库、不拉 worker
        # 和回调分发（回调客户端会去解析代理环境，测试里没必要趟这一趟）。
        os.environ["FLOW_RUNTIME"] = "off"

        self.up = up
        self.updir = self.tmpdir / "uploads"
        # 存件路由与取件尺子都读 common/uploads.UPLOAD_DIR，换掉它等于换掉落盘位置
        self._patch = mock.patch.object(up, "UPLOAD_DIR", self.updir)
        self._patch.start()

        await runtime.start_runtime()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_build_app()),
            base_url="http://svc",
            headers={"X-API-Key": API_KEY},
            timeout=30,
        )

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        await runtime.stop_runtime(drain_secs=2)
        self._patch.stop()
        for k, v in self._env_backup.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    async def _post(self, filename: str, data: bytes, ctype: str) -> dict:
        r = await self.client.post(
            "/api/upload", files={"file": (filename, data, ctype)}
        )
        return r.json()


class TestUploadContentGate(_UploadBase):
    """12-08 DEV 用例 TC-IFC-040 的备注：「空文件/伪装扩展名被接受，服务端未做文件校验」。

    范围按那条用例的期望收：只在**后缀声称是图片**时查文件头。材料件（.txt/.docx/录音）
    是 pia_docs 与 ASR 真在收的，不能拿图片标准拒 —— 那是一条用例砸掉另一条链路。
    """

    async def test_empty_file_is_refused(self) -> None:
        body = await self._post("抓图.jpg", b"", "image/jpeg")
        self.assertFalse(body["ok"], body)
        self.assertIn("空", str(body.get("error") or ""))

    async def test_non_image_bytes_named_as_image_are_refused(self) -> None:
        body = await self._post("抓图.jpg", b"this is not an image at all", "image/jpeg")
        self.assertFalse(body["ok"], body)
        self.assertIn("文件头", str(body.get("error") or ""))

    async def test_suffix_lying_about_the_format_is_refused(self) -> None:
        """真 PNG 内容改名 .jpg：不替他改成 .png，也不放过 —— 他自己得知道传的是什么。"""
        body = await self._post("抓图.jpg", _PNG, "image/jpeg")
        self.assertFalse(body["ok"], body)
        err = str(body.get("error") or "")
        self.assertIn("png", err, err)
        self.assertIn("jpg", err, err)

    async def test_material_files_are_not_held_to_the_image_rule(self) -> None:
        """.txt 是材料件：按用例期望它不在拒的范围里（读侧本来也不serve 非图片）。"""
        body = await self._post("说明.txt", b"hello", "text/plain")
        self.assertTrue(body["ok"], body)

    async def test_real_image_still_gets_a_file_id(self) -> None:
        body = await self._post("抓图.png", _PNG, "image/png")
        self.assertTrue(body["ok"], body)
        self.assertRegex(body["data"]["file_id"], r"\A[0-9a-f]{32}\Z")


class TestUploadFetch(_UploadBase):
    async def test_image_roundtrip_is_byte_identical(self) -> None:
        """传进去的图和取回来的图一模一样，且只带图片该有的类型。"""
        body = await self._post("抓图.png", _PNG, "image/png")
        self.assertTrue(body["ok"], body)
        fid = body["data"]["file_id"]
        self.assertRegex(fid, r"\A[0-9a-f]{32}\Z")

        r = await self.client.get(f"/api/upload/{fid}")
        self.assertEqual(r.content, _PNG)
        self.assertEqual(r.headers["content-type"], "image/png")
        self.assertEqual(r.headers["x-content-type-options"], "nosniff")

    async def test_saved_inside_uploads_dir(self) -> None:
        """客户端文件名不参与拼接，只留后缀：件必须落在 uploads/ 里那一个 uuid 名下。

        11-26 报告第 8 条之后响应不再回显 ``saved_path``（那是部署路径泄露），所以这一条
        改成直接看盘 —— 判据没变，只是不再借响应体当证据。
        """
        body = await self._post("../../evil.png", _PNG, "image/png")
        self.assertTrue(body["ok"], body)
        self.assertNotIn("saved_path", body["data"], "响应里不该再出现服务器绝对路径")
        fid = body["data"]["file_id"]
        hit = self.up.find_image(fid)
        self.assertIsNotNone(hit, f"{fid} 没落到 uploads/ 里")
        self.assertTrue(hit[0].resolve().is_relative_to(self.updir.resolve()), str(hit[0]))
        self.assertEqual(hit[0].name, f"{fid}.png")

    async def test_anonymous_cannot_read_or_write_a_file(self) -> None:
        """11-26 报告第 5 条：上传件是系统级共享，但共享给的是「带凭证的人」，不是路人。

        没配全局密钥的部署上父路由是直通的，所以这一条必须单独钉：不带任何凭证时，
        取件和存件都要 401，而不是照旧 200。
        """
        body = await self._post("抓图.png", _PNG, "image/png")
        fid = body["data"]["file_id"]
        bare = httpx.AsyncClient(transport=httpx.ASGITransport(app=_build_app()),
                                 base_url="http://svc", timeout=10)
        try:
            r = await bare.get(f"/api/upload/{fid}")
            self.assertEqual(r.status_code, 401, r.text)
            r = await bare.post("/api/upload", files={"file": ("a.png", _PNG, "image/png")})
            self.assertEqual(r.status_code, 401, r.text)
            r = await bare.post("/api/ai/regions", json={"file_id": fid})
            self.assertEqual(r.status_code, 401, r.text)
        finally:
            await bare.aclose()

    async def test_script_like_suffix_is_refused_on_write(self) -> None:
        """11-26 报告第 8 条：可执行/脚本类后缀压根不落盘，而不是「落进去再指望读侧拦住」。

        双后缀按最后一段判 —— ``a.png.html`` 和单写 ``.html`` 是同一件事。
        """
        for name in ("x.html", "a.png.html", "run.exe", "top.svg"):
            body = await self._post(name, b"<script>alert(1)</script>", "text/html")
            self.assertFalse(body["ok"], f"{name} 居然存进去了：{body}")
        self.assertEqual(list(self.updir.glob("*.html")), [], "被拒的后缀不该留下文件")

    async def test_material_suffixes_still_get_through(self) -> None:
        """黑名单只挡脚本/可执行：客户真要传的材料（表格、文档、录音、图）不能跟着一起被挡。"""
        for name in ("规则表.xlsx", "方案.docx", "现场录音.wav", "说明.md"):
            body = await self._post(name, b"payload", "application/octet-stream")
            self.assertTrue(body["ok"], f"{name} 被误拒：{body}")
        # 图片件走的是另一道闸（12-08 DEV TC-IFC-040：后缀说是图、文件头不是图要拒），
        # 所以这里必须用真图字节，不能跟着材料件一起塞假 payload
        body = await self._post("抓图.png", _PNG, "image/png")
        self.assertTrue(body["ok"], f"抓图.png 被误拒：{body}")

    async def test_non_image_upload_is_not_served(self) -> None:
        """非图片后缀的上传件不许被当内容取回 —— 这条一松就是上传即 XSS。

        office 材料仍要能存（客户靠它走 PIA 那条链），所以这一条留着盯**读侧**那道闸：
        能存 ≠ 能被任何人当页面取走。
        """
        body = await self._post("notes.md", b"# heading <b>x</b>", "text/markdown")
        self.assertTrue(body["ok"], body)
        fid = body["data"]["file_id"]
        self.assertTrue((self.updir / f"{fid}.md").exists())

        r = await self.client.get(f"/api/upload/{fid}")
        env = r.json()
        self.assertFalse(env["ok"])
        self.assertEqual(env["code"], "FILE_NOT_FOUND")
        self.assertNotIn("<b>", r.text)

    async def test_missing_file_id_reports_not_found(self) -> None:
        env = (await self.client.get(f"/api/upload/{'0' * 32}")).json()
        self.assertFalse(env["ok"])
        self.assertEqual(env["code"], "FILE_NOT_FOUND")

    async def test_weird_file_id_never_reads_a_file(self) -> None:
        """只认 32 位十六进制：带点、带斜杠、编码过的都不许吐字节。

        编码过的 ``../..`` 到底落在取件路由还是 404 由 ASGI 的路径解码决定，两种都算挡在
        门外 —— 断言只看一件事：拿不到任何文件内容。
        """
        await self._post("抓图.png", _PNG, "image/png")
        for bad in ("not-a-hex-id", "Z" * 32, "0" * 31, "0" * 33,
                    "%2e%2e%2f%2e%2e%2fapp%2fmain"):
            r = await self.client.get(f"/api/upload/{bad}")
            self.assertNotIn(_PNG, r.content, bad)
            self.assertNotIn("image/png", r.headers.get("content-type", ""), bad)
            if r.status_code == 200:
                self.assertEqual(r.json()["code"], "INVALID_FILE_ID", bad)
            else:
                self.assertIn(r.status_code, (404, 405), bad)

    async def test_fetch_route_stays_out_of_openapi(self) -> None:
        """对外契约快照里没有取件这一条：POST /api/upload 才是交付出去的那个口。"""
        paths = (await self.client.get("/openapi.json")).json()["paths"]
        self.assertIn("/api/upload", paths)
        self.assertNotIn("/api/upload/{file_id}", paths)


class _RegionBase(_UploadBase):
    """候选区域这一条只打桩最下面那层：清洗闸、重试、换档、错误码全照真跑。"""

    async def asyncSetUp(self) -> None:
        from common import alarm_core as core

        await super().asyncSetUp()
        self.core = core
        self.vl = _ScriptedVl()
        patch = mock.patch.object(core, "vl_completion", self.vl)
        patch.start()
        self.addCleanup(patch.stop)

    async def _upload(self, data: bytes = _PNG, name: str = "抓图.png") -> str:
        body = await self._post(name, data, "image/png")
        self.assertTrue(body["ok"], body)
        return body["data"]["file_id"]

    async def _regions(self, fid: str, lang: str | None = None):
        body = {"file_id": fid}
        if lang:
            body["lang"] = lang
        return await self.client.post("/api/ai/regions", json=body)


class _ScriptedVl:
    def __init__(self, *replies) -> None:
        self.replies = list(replies) or [_OK_REGIONS]
        self.calls = []

    async def __call__(self, system, user, image_url, **kwargs):  # noqa: ARG002
        self.calls.append({"system": system, "user": user, "image_url": image_url})
        item = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(item, Exception):
            raise item
        return item

    @property
    def n(self) -> int:
        return len(self.calls)


_OK_REGIONS = json.dumps({"regions": [
    {"name": "店门口", "bbox": [0.36, 0.05, 0.76, 0.23]},
    {"name": "电动车停放区", "bbox": [380, 800, 700, 990]},
]}, ensure_ascii=False)

class TestRegionRecognition(_RegionBase):
    async def test_regions_are_cleaned_before_they_reach_the_page(self) -> None:
        """脏输出从接口上就得是干净的：越界（写成大数）与同名剔除、条数截到上限。"""
        self.vl.replies = [json.dumps({"regions": [
            {"name": "店门口", "bbox": [0.1, 0.1, 0.5, 0.4]},
            {"name": "人行通道", "bbox": [0.1, 0.24, 0.35, 0.42]},
            {"name": "框反了", "bbox": [0.9, 0.1, 0.2, 0.5]},
            {"name": "越界大数", "bbox": [0, 0, 3000, 3000]},
            {"name": "店门口", "bbox": [0.6, 0.6, 0.8, 0.9]},
            {"name": "", "bbox": [0.1, 0.6, 0.3, 0.9]},
            {"name": "没框"},
        ] + [{"name": f"凑数{i}", "bbox": [0.01 * i, 0.9, 0.01 * i + 0.05, 0.99]}
             for i in range(1, 8)]}, ensure_ascii=False)]
        env = (await self._regions(await self._upload())).json()
        self.assertTrue(env["ok"], env)
        got = env["data"]["regions"]
        names = [r["name"] for r in got]
        self.assertEqual(names[:2], ["店门口", "人行通道"], got)
        self.assertEqual(len(got), self.core.REGION_LIMIT, got)
        self.assertNotIn("框反了", names)
        self.assertNotIn("越界大数", names)
        self.assertNotIn("没名字", names)
        self.assertEqual(got[1]["bbox"], [0.1, 0.24, 0.35, 0.42], got[1])

    async def test_the_image_goes_inline_as_base64(self) -> None:
        """上传件没有公网地址：送出去的必须是 data: 内联，而不是 127.0.0.1 那条取件地址。"""
        await self._regions(await self._upload())
        sent = self.vl.calls[-1]["image_url"]
        self.assertTrue(sent.startswith("data:image/png;base64,"), sent[:40])
        self.assertIn(base64.b64encode(_PNG).decode(), sent)
        self.assertNotIn("127.0.0.1", sent)

    async def test_envelope_carries_only_the_contract_fields(self) -> None:
        """data 里只有 regions、耗时、这一单的 token 账：实际出结果的是哪一档属排障，不跟回去。

        ``usage`` 是这一路唯一的记账出口 —— 配置时的区域识别既不落任务行也不落步骤行，
        账不跟着响应回去就等于没记。几次尝试各扣多少、备用档那笔怎么算见
        :mod:`tests.alarm_usage_account_test`；这里替身不写桶，所以读到的是空 dict
        （空 = 打了模型但网关没回 usage，跟「没打模型」的 ``{"calls": 0}`` 分得开）。
        """
        env = (await self._regions(await self._upload())).json()
        # 尺寸那两格 11-30 起跟着回来：像素框要有个可对账的出处，前端不必再自己量
        self.assertEqual(sorted(env["data"]),
                         ["elapsed_ms", "image_height", "image_width", "regions", "usage"],
                         env["data"])
        self.assertGreaterEqual(env["data"]["elapsed_ms"], 0)

    async def test_empty_regions_is_a_success_not_an_error(self) -> None:
        """模型说「这张图切不出功能区」是合法回答，页面据此提示用户自己画。"""
        self.vl.replies = [json.dumps({"regions": []}, ensure_ascii=False)]
        env = (await self._regions(await self._upload())).json()
        self.assertTrue(env["ok"], env)
        self.assertEqual(env["data"]["regions"], [])

    async def test_unknown_file_id_does_not_burn_a_call(self) -> None:
        env = (await self._regions("0" * 32)).json()
        self.assertFalse(env["ok"])
        # 这一口写在给宏视的稿里，所以码只能取那张表里的值：「图没传进服务」归
        # IMAGE_UNAVAILABLE。上面 GET /api/upload/{file_id} 是我们自己 H5 取图用的，
        # 不进那张表，仍回更精确的 FILE_NOT_FOUND。
        self.assertEqual(env["code"], "IMAGE_UNAVAILABLE")
        self.assertIn("uploads/", env["error"])
        self.assertEqual(self.vl.n, 0)

    async def test_oversized_image_is_refused_before_the_call(self) -> None:
        from common import uploads

        with mock.patch.object(uploads, "MAX_IMAGE_BYTES", len(_PNG) - 1):
            env = (await self._regions(await self._upload())).json()
        self.assertFalse(env["ok"])
        self.assertEqual(env["code"], "IMAGE_UNAVAILABLE")
        self.assertIn("MB", env["error"])
        self.assertEqual(self.vl.n, 0)

    async def test_transport_failure_keeps_the_seven_codes(self) -> None:
        self.vl.replies = [httpx.TimeoutException("too slow")]
        env = (await self._regions(await self._upload())).json()
        self.assertFalse(env["ok"])
        self.assertEqual(env["code"], "MODEL_TIMEOUT")

    async def test_garbage_reply_is_feeded_back_three_times(self) -> None:
        """回灌三遍才认输，且最后一遍的错误码是「解析不出来」而不是被吞成成功。"""
        self.vl.replies = ["这不是 JSON"]
        env = (await self._regions(await self._upload())).json()
        self.assertFalse(env["ok"])
        self.assertEqual(env["code"], "AI_PARSE_FAILED")
        self.assertEqual(self.vl.n, 3, self.vl.n)
        self.assertIn("上次输出不符合约定 Schema", self.vl.calls[-1]["user"])


    async def test_the_naming_line_without_lang_is_byte_for_byte_today(self) -> None:
        """不带 lang 时，模型收到的正文与今天**逐字节相同**。

        这一口以前只有中文那一句，新加的 ``lang`` 若把默认值一起改了，H5 与现有调用方
        拿到的区域名会跟着漂，而这份正文没有基线钉子钉着 —— 所以「不变」必须由测线钉，
        不能靠读代码确认。
        """
        self.vl.replies = [_OK_REGIONS]
        env = (await self._regions(await self._upload())).json()
        self.assertTrue(env["ok"], env)
        system = self.vl.calls[0]["system"]
        self.assertIn("不超过 8 个汉字的中文功能区名称", system)
        self.assertIn("没有信息量的名字；\n3. bbox", system,
                      "第 2 条换了行尾就把第 3 条挤动了，那就不叫逐字节不变")
        self.assertEqual(self.vl.n, 1, "不带 lang 不该多问一遍")

    async def test_lang_changes_only_the_naming_line(self) -> None:
        """带 lang=th：正文里只换第 2 条那一句，坐标与条数那几条一个字不动。"""
        self.vl.replies = [json.dumps({"regions": [
            {"name": "หน้าร้าน", "bbox": [0.36, 0.05, 0.76, 0.23]},
            {"name": "ที่จอดรถจักรยานยนต์", "bbox": [0.5, 0.6, 0.8, 0.9]}]},
            ensure_ascii=False)]
        fid = await self._upload()
        env = (await self._regions(fid, "th")).json()
        self.assertTrue(env["ok"], env)
        system = self.vl.calls[0]["system"]
        self.assertIn("ไทย", system, "语言名没进正文，模型凭什么知道要写泰文")
        self.assertNotIn("不超过 8 个汉字的中文功能区名称", system)
        self.assertIn("用 0~1 的小数表示", system, "坐标那一条不许跟着语言漂")
        self.assertIn("最多 8 个区域", system)
        got = [r["name"] for r in env["data"]["regions"]]
        self.assertEqual(got, ["หน้าร้าน", "ที่จอดรถจักรยานยนต์"], env["data"])
        self.assertEqual(self.vl.n, 1, "名字合闸就不该重问")

    async def test_a_chinese_name_on_a_foreign_request_is_reasked_then_still_returned(
            self) -> None:
        """要泰文名却回了中文：重问，最多三遍；三遍都不合**也照发**，不报错。

        后半句是这条测线真正钉的东西：那种情况报错等于让客户的设置页开不了 ——
        一份读不太懂的区域名还有用（他本来就能就地改名），一个 500 没有。
        """
        self.vl.replies = [_OK_REGIONS]          # 三遍都是中文名
        env = (await self._regions(await self._upload(), "th")).json()
        self.assertTrue(env["ok"], env)
        # 那份替身里第二条的 bbox 写成大数，本来就会被形状闸门丢掉 —— 这里要看的不是它
        self.assertEqual([r["name"] for r in env["data"]["regions"]],
                         ["店门口"], "发出去的是最后一份，不是空表")
        self.assertEqual(self.vl.n, 3, "不合文字系统要重问，最多三遍")
        self.assertIn("不是用", self.vl.calls[1]["user"], "重问那句要说是语言问题，不是 Schema 问题")

    async def test_an_unknown_lang_code_is_not_measured_by_a_ruler_we_do_not_have(self) -> None:
        """码表外的语言没有尺子可拿：一律放过，不拿没校对过的标准去拦别人。"""
        self.vl.replies = [_OK_REGIONS]
        env = (await self._regions(await self._upload(), "yue")).json()
        self.assertTrue(env["ok"], env)
        self.assertEqual(self.vl.n, 1, "表外码不该因为「文字系统不合」多烧两遍")


class RegionPixelBoxTest(_RegionBase):
    """候选区域也要还原像素坐标（11-30）。

    识别接口的目标框已经给 ``pixel_bbox`` 了，这一口还给的是纯 0~1、把换算推给前端 ——
    两个口一套给一套不给，前端就得记住哪边乘哪边不乘。尺寸是**我方量到的**（图就在
    我方盘上），不等调用方声明。
    """

    @staticmethod
    def _png(w: int, h: int) -> bytes:
        import io

        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (w, h)).save(buf, "PNG")
        return buf.getvalue()

    async def _got(self, w: int = 640, h: int = 720):
        fid = await self._upload(self._png(w, h))
        env = (await self._regions(fid)).json()
        self.assertTrue(env["ok"], env)
        return env["data"]

    async def test_pixel_box_uses_the_size_we_measured_ourselves(self) -> None:
        d = await self._got()
        self.assertEqual((d.get("image_width"), d.get("image_height")), (640, 720))
        first = d["regions"][0]
        self.assertEqual(first["bbox"], [0.36, 0.05, 0.76, 0.23],
                         "归一值照给：判定与比对用它，像素框只是同一件事的另一种写法")
        self.assertEqual(first["pixel_bbox"], [230, 36, 486, 166])

    async def test_a_model_reply_in_big_numbers_is_dropped_not_guessed(self) -> None:
        """模型写成 0~1000 的大数区域：这一路是**剔掉**，不是折回 0~1。

        与目标框那条不同（``bbox_to_unit`` 会把大数折回），区域清洗走的是"越界即弃"。
        这条差异先按现状钉住，要不要统一另说——两边都还原成像素以后，前端少一处要记的规矩。
        """
        d = await self._got()
        self.assertEqual([x["name"] for x in d["regions"]], ["店门口"])
        self.assertEqual(d["regions"][0]["pixel_bbox"], [230, 36, 486, 166])

    async def test_a_different_size_gives_different_pixels(self) -> None:
        """换一张别的尺寸，像素框跟着变——量的是真图，不是写死的 640×720。"""
        d = await self._got(800, 600)
        self.assertEqual(d["regions"][0]["pixel_bbox"], [288, 30, 608, 138])


if __name__ == "__main__":
    unittest.main(verbosity=2)
