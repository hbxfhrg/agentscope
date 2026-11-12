# -*- coding: utf-8 -*-
"""``GET /api/flow/config/api`` 的测试：接口示例那一屏的字段是不是从接口声明现读的。

跑法::

    python app/tests/flow_api_doc_test.py

这一屏要说的那句话是「接口只收业务文本，其它都有默认值」，而这句话由三份真值拼出来：
路由的请求体声明（``/openapi.json``）、参数页上配了预设值的入参字段、流程代码真读得到的
ctx 键。测试守的就是「这三份变了，例子跟着变」：

1. **必填只有一个**：标签提取的例子里只有 ``text``，可省字段（等待秒数、回调地址）一个都不塞；
2. **字段说明是接口自己写的**：``wait_secs`` 那句「0 = 提交即返回」必须出现在回参里 ——
   它出现就说明读的是声明，抄一份常量表迟早跟接口各说各话；
3. **吃什么决定例子里那个字段叫什么**：文件类流程给 ``file_id``、不吃内容的流程只给 ``type``；
4. **预设值同源于参数页**：在参数页建一行入参默认值，这一屏的「哪些不用传」就得出现它；
5. **没声明专用入口就回 null**，不硬编一条路径；未知流程回错误而不是 500。
"""
import os
import sys
import tempfile
import unittest
from unittest.async_case import IsolatedAsyncioTestCase

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from common import flow_params as fpr  # noqa: E402


class ApiDocTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from httpx import ASGITransport, AsyncClient

        from common import task_db

        fpr._rows.clear()
        db_path = os.path.join(tempfile.mkdtemp(prefix="api_doc_"), "ad.db")
        os.environ["FLOW_DB_URL"] = "sqlite+aiosqlite:///" + db_path.replace("\\", "/")
        os.environ["FLOW_RUNTIME"] = "off"
        await task_db.init_db()
        await fpr.load(force=True)

        from fastapi import FastAPI

        from api import routers

        app = FastAPI()
        for r in routers:
            app.include_router(r)
        self.app = app
        self.client = AsyncClient(transport=ASGITransport(app=app),
                                  base_url="http://svc", timeout=30)

    async def asyncTearDown(self):
        from common import task_db

        await self.client.aclose()
        await task_db.dispose_db()
        fpr._rows.clear()
        await fpr.load(force=True)
        os.environ.pop("FLOW_DB_URL", None)
        os.environ.pop("FLOW_RUNTIME", None)

    async def get(self, type_: str) -> dict:
        resp = await self.client.get("/api/flow/config/api", params={"type": type_})
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    async def test_direct_example_carries_only_the_required_field(self):
        out = await self.get("tag_extract")
        self.assertTrue(out["ok"], out)
        data = out["data"]
        direct = data["direct"]
        self.assertEqual(direct["path"], "/api/ai/tags")
        self.assertTrue(direct["resolved"], "入口声明和路由表对不上，例子会 404")
        self.assertEqual(direct["example"], {"text": direct["example"]["text"]})
        self.assertIn("对话", direct["example"]["text"])
        # 占位那句取自接口的 desc，截断必须落在完整的一段话上：掐在括号中间会留下
        # 一个没关上的引号，界面看着像例子本身写坏了。
        placeholder = direct["example"]["text"]
        self.assertNotIn("（", placeholder, "占位句掐在括号中间了")
        self.assertEqual(placeholder.count("「"), placeholder.count("」"))
        required = {f["name"] for f in direct["fields"] if f["required"]}
        self.assertEqual(required, {"text"})

    async def test_field_notes_come_from_the_endpoint_declaration(self):
        fields = {f["name"]: f for f in (await self.get("tag_extract"))["data"]["direct"]["fields"]}
        self.assertIn("提交即返回", fields["wait_secs"]["desc"])
        self.assertEqual(fields["wait_secs"]["default"], 0)
        self.assertFalse(fields["callback_url"]["required"])
        # 提示词变量走 params，不占请求体的必填 —— 这一栏是「接口只收文本」的另一半依据
        self.assertEqual(fields["params"]["type"], "object")

    async def test_input_kind_decides_which_field_the_example_fills(self):
        data = (await self.get("badge_qc"))["data"]
        self.assertIsNone(data["direct"], "工牌质检没声明专用入口，就不该凭空造一条")
        self.assertEqual(data["input_key"], "file_id")
        self.assertEqual(data["task"]["example"]["type"], "badge_qc")
        self.assertIn("file_id", data["task"]["example"])
        # 吃文件的流程别在例子里写「业务文本」—— 第一眼就是错的字段名
        self.assertIn("文件", data["task"]["example"]["file_id"])
        self.assertNotIn("文本", data["task"]["example"]["file_id"])

        bare = (await self.get("passenger_flow"))["data"]
        self.assertEqual(bare["task"]["example"], {"type": "passenger_flow"},
                         "不吃调用方内容的流程，例子里不该冒出一个内容字段")

    async def test_presets_come_from_the_params_page(self):
        await fpr.set_one("tag_extract", "门店名", kind="input", value="浦东店")
        data = (await self.get("tag_extract"))["data"]
        self.assertEqual(data["preset_input"], {"门店名": "浦东店"})
        await fpr.delete("tag_extract", "门店名")

    async def test_read_back_lists_the_task_routes(self):
        data = (await self.get("tag_extract"))["data"]
        paths = [r["path"] for r in data["read_back"]]
        self.assertIn("/api/ai/tasks/{task_id}", paths)
        self.assertIn("/api/ai/tasks/{task_id}/stream", paths)
        self.assertTrue(all(p.startswith("/api/ai/tasks/{task_id}") for p in paths))

    async def test_unknown_flow_answers_instead_of_crashing(self):
        out = await self.get("没有这条流程")
        self.assertFalse(out["ok"])
        self.assertIn("找不到流程", out["error"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
