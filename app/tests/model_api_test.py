# -*- coding: utf-8 -*-
# pylint: disable=protected-access
"""大模型清单的接口层测试（HTTP 面，sqlite 临时库，不启 worker）。

跑法::

    cd app && ../.venv/Scripts/python.exe -m unittest tests.model_api_test

:mod:`tests.models_test` 验的是清单本身；这一份验的是**接线**，五件事：

1. 读不要管理口令、写要（和租户那一屏同一口径），租户钥匙两边都进不来；
2. 删之前先拒并把「谁正在用」摆出来，``force=true`` 才真删 —— 确认框弹出之后
   别人可能刚把某个档位指过来，只信前端那一次快照等于让人盲删；
3. 改能力声明之后，**同一个进程**的 ``accepts_thinking_switch`` 当场跟着变
   （同步读侧不会自己查库，写侧只标过期就会出现「页面改了、调用还按旧的走」）；
4. 档位下拉那份候选不带 refs / 时间戳这些清单屏才用的字段；
5. 设置中心那几格标了 ``is_model``，ASR 两档不标（它们打的是另一个端点）。
"""
import os
import sys
import tempfile
import unittest
from unittest.async_case import IsolatedAsyncioTestCase

import httpx

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from common import llm_client as ll  # noqa: E402
from common import admin_sessions, models, settings, task_db, tenants  # noqa: E402

API_KEY = "***"
PASSCODE = "admin-1234"


def _build_app():
    from fastapi import FastAPI

    from api import routers
    from api._errors import install as install_error_shape

    app = FastAPI()
    for r in routers:
        app.include_router(r)
    install_error_shape(app)
    return app


class ModelApiTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="model_api_test_")
        db_path = os.path.join(self.tmpdir, "m.db").replace("\\", "/")
        # 四个变量都先存一份：同一进程里接着跑别的模块时，别把这里的临时库和
        # test-key 留给人家（flow_api_doc_test 那类用例假定环境里没有 API_KEY）。
        self._env = {k: os.environ.get(k)
                     for k in ("FLOW_DB_URL", "API_KEY", "FLOW_RUNTIME",
                               "DASHSCOPE_MODEL")}
        os.environ["FLOW_DB_URL"] = f"sqlite+aiosqlite:///{db_path}"
        os.environ["API_KEY"] = API_KEY
        os.environ["FLOW_RUNTIME"] = "off"
        # 兜底那一层的断言要的是「登记行删光后仍发 qwen-max」，而开发机 .env 通常给
        # DASHSCOPE_MODEL 钉了别的档 —— 不先摘掉，这条测的就是本机配置而不是代码。
        os.environ.pop("DASHSCOPE_MODEL", None)

        await task_db.init_db()
        await settings.load(force=True)
        models._cache.clear()
        models._loaded_at = 0.0
        self.app = _build_app()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="http://svc", timeout=30)
        self.admin = {"X-API-Key": API_KEY}
        # 引导口令用一个一次性的客户端：服务端随登录下发的那枚会话 cookie 一旦落进
        # self.client 的 jar，这个 client 之后每个请求都变成「已经登录的浏览器」，
        # 「不带密钥就该 401」「写接口要登录态」那两条判据要测的东西就测不到了。
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),
                                    base_url="http://svc", timeout=30) as one:
            resp = await one.post("/api/admin/passcode",
                                  json={"new": PASSCODE}, headers=self.admin)
            self.assertEqual(resp.status_code, 200, resp.text)
            issued = resp.json()["data"]["token"]
        self.write = {**self.admin, "X-Admin-Token": issued}

    async def asyncTearDown(self) -> None:
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        await self.client.aclose()
        await task_db.dispose_db()
        settings.invalidate()
        tenants.invalidate()
        # 这套的登录会话留在缓存里走到下一套（另一个库）= 下一套看到不该看到的登录态
        admin_sessions.forget()
        models._cache.clear()
        models._loaded_at = 0.0

    # ------------------------------------------------------------------ 工具
    async def _create(self, name: str, **kw) -> dict:
        resp = await self.client.post("/api/admin/models",
                                      json={"name": name, **kw}, headers=self.write)
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertTrue(body["ok"], body)
        return body["data"]

    async def _board(self) -> dict:
        resp = await self.client.get("/api/admin/models", headers=self.admin)
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()["data"]

    # ------------------------------------------------------------------ 门
    async def test_read_needs_no_admin_token_but_write_does(self) -> None:
        self.assertEqual((await self.client.get("/api/admin/models",
                                                headers=self.admin)).status_code, 200)
        for method, url, body in (
            ("POST", "/api/admin/models", {"name": "qwen-max"}),
            ("PATCH", "/api/admin/models/qwen-max", {"label": "x"}),
            ("DELETE", "/api/admin/models/qwen-max", None),
        ):
            resp = await self.client.request(method, url, json=body, headers=self.admin)
            self.assertEqual(resp.status_code, 401, f"{method} {url}: {resp.text}")

    async def test_no_api_key_at_all_is_401(self) -> None:
        self.assertEqual((await self.client.get("/api/admin/models")).status_code, 401)
        self.assertEqual((await self.client.get("/api/flow/config/models")).status_code, 401)

    async def test_tenant_key_cannot_reach_either_side(self) -> None:
        resp = await self.client.post("/api/admin/tenants", json={"name": "甲科技"},
                                      headers=self.write)
        self.assertEqual(resp.status_code, 200, resp.text)
        key = resp.json()["data"]["api_key"]
        for url in ("/api/admin/models", "/api/flow/config/models"):
            got = await self.client.get(url, headers={"X-API-Key": key})
            self.assertEqual(got.status_code, 403, f"{url}: {got.text}")

    # ------------------------------------------------------------------ 清单屏
    async def test_board_shape_and_the_in_use_but_unregistered_rows(self) -> None:
        data = await self._board()
        for field in ("items", "total", "registered", "unregistered",
                      "purposes", "thinking_choices", "note"):
            self.assertIn(field, data)
        self.assertEqual(data["registered"], 0)
        self.assertGreater(data["unregistered"], 0)      # 代码兜底那两档一定在用
        by = {r["name"]: r for r in data["items"]}
        self.assertIn(ll.FALLBACK_MODEL, by)
        self.assertFalse(by[ll.FALLBACK_MODEL]["registered"])
        self.assertTrue(by[ll.FALLBACK_MODEL]["refs"])
        self.assertEqual(by[ll.FALLBACK_MODEL]["purpose_label"], "待确认")
        self.assertIsNone(by[ll.FALLBACK_MODEL]["created_at"])
        self.assertEqual(await models.list_models(), [])  # 看一屏不该往库里写种子

    async def test_create_then_it_shows_up_as_registered_with_refs(self) -> None:
        row = await self._create(ll.FALLBACK_MODEL, label="千问上一代", thinking="off")
        self.assertTrue(row["registered"])
        self.assertEqual(row["label"], "千问上一代")
        self.assertTrue(row["refs"])                      # 兜底那一层算引用
        self.assertIsNotNone(row["created_at"])
        data = await self._board()
        self.assertEqual(data["registered"], 1)
        self.assertEqual(sum(1 for r in data["items"] if r["name"] == ll.FALLBACK_MODEL), 1)

    async def test_duplicate_and_bad_shape_are_refused_with_a_reason(self) -> None:
        await self._create("qwen-max")
        for body in ({"name": "qwen-max"}, {"name": "中文 模型"},
                     {"name": "ok-name", "purpose": "audio"},
                     {"name": "ok-name", "thinking": "maybe"}):
            resp = await self.client.post("/api/admin/models", json=body, headers=self.write)
            self.assertEqual(resp.status_code, 200, resp.text)
            self.assertFalse(resp.json()["ok"], body)
            self.assertTrue(resp.json()["error"], body)
        # 空名字连业务层都到不了：和租户接口同一条规矩，由 schema 挡下来
        # （11-16 起这一挡不再吐框架那份 422，而是同一套五键信封 + 400，见 api/_errors.py）
        resp = await self.client.post("/api/admin/models", json={"name": ""},
                                      headers=self.write)
        self.assertEqual(resp.status_code, 400, resp.text)
        self.assertFalse(resp.json()["ok"])
        self.assertEqual(len(await models.list_models()), 1)

    async def test_patch_changes_the_capability_in_this_process(self) -> None:
        """这一格真会改调用：改完同一个进程就得按新的走，不能等下一次重启。"""
        await self._create("deepseek-v3", thinking="auto")
        self.assertIs(ll.accepts_thinking_switch("deepseek-v3"), False)
        resp = await self.client.patch("/api/admin/models/deepseek-v3",
                                       json={"thinking": "on"}, headers=self.write)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertTrue(resp.json()["ok"])
        self.assertIs(ll.accepts_thinking_switch("deepseek-v3"), True)
        resp = await self.client.patch("/api/admin/models/deepseek-v3",
                                       json={"thinking": "off"}, headers=self.write)
        self.assertTrue(resp.json()["ok"])
        self.assertIs(ll.accepts_thinking_switch("deepseek-v3"), False)

    async def test_patch_status_and_empty_patch(self) -> None:
        await self._create("qwen-max")
        resp = await self.client.patch("/api/admin/models/qwen-max", json={},
                                       headers=self.write)
        self.assertFalse(resp.json()["ok"])
        self.assertIn("至少给一个", resp.json()["error"])
        resp = await self.client.patch("/api/admin/models/qwen-max",
                                       json={"status": "disabled"}, headers=self.write)
        self.assertTrue(resp.json()["ok"], resp.text)
        self.assertEqual(resp.json()["data"]["status"], "disabled")
        self.assertIsNotNone(resp.json()["data"]["disabled_at"])
        # 停用不改能力声明，也不改已经在跑的档位
        resp = await self.client.patch("/api/admin/models/qwen-max",
                                       json={"status": "enabled", "label": ""},
                                       headers=self.write)
        self.assertTrue(resp.json()["ok"])
        self.assertIsNone(resp.json()["data"]["disabled_at"])
        self.assertEqual(resp.json()["data"]["label"], "")

    async def test_patch_and_delete_need_a_registered_row(self) -> None:
        for method, url, body in (
            ("PATCH", "/api/admin/models/没这家", {"label": "x"}),
            ("DELETE", "/api/admin/models/没这家", None),
        ):
            resp = await self.client.request(method, url, json=body, headers=self.write)
            self.assertEqual(resp.status_code, 200, resp.text)
            self.assertFalse(resp.json()["ok"])
            self.assertIn("没登记", resp.json()["error"])

    # ------------------------------------------------------------------ 删
    async def test_delete_with_refs_is_refused_until_forced(self) -> None:
        await self._create(ll.FALLBACK_MODEL)
        resp = await self.client.delete(f"/api/admin/models/{ll.FALLBACK_MODEL}",
                                        headers=self.write)
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertFalse(body["ok"])
        self.assertIn("force=true", body["error"])
        self.assertIn("代码兜底", body["error"])          # 拒的时候要说清谁在用
        self.assertEqual(len(await models.list_models()), 1)

        resp = await self.client.delete(f"/api/admin/models/{ll.FALLBACK_MODEL}",
                                        params={"force": "true"}, headers=self.write)
        self.assertTrue(resp.json()["ok"], resp.text)
        self.assertTrue(resp.json()["data"]["deleted"])
        self.assertTrue(resp.json()["data"]["refs_at_delete"])
        self.assertEqual(await models.list_models(), [])
        # 删的是登记行，不是那一层兜底：调用照旧发这个名字
        self.assertEqual(ll.default_model(), ll.FALLBACK_MODEL)

    async def test_delete_without_refs_needs_no_force(self) -> None:
        await self._create(" nobody-points-here ")      # 前后空格该被清掉
        resp = await self.client.delete("/api/admin/models/nobody-points-here",
                                        headers=self.write)
        self.assertTrue(resp.json()["ok"], resp.text)
        self.assertEqual(resp.json()["data"]["refs_at_delete"], [])

    # ------------------------------------------------------------------ 下拉候选
    async def test_choices_carry_labels_and_leave_out_the_board_only_fields(self) -> None:
        await self._create("a-disabled", thinking="off")
        await self._create("b-enabled", label="乙", thinking="on")
        resp = await self.client.patch("/api/admin/models/a-disabled",
                                       json={"status": "disabled"}, headers=self.write)
        self.assertTrue(resp.json()["ok"])
        resp = await self.client.get("/api/flow/config/models", headers=self.admin)
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()["data"]
        self.assertEqual([p["key"] for p in data["purposes"]], ["text", "vision"])
        self.assertEqual([t["key"] for t in data["thinking_choices"]], ["auto", "on", "off"])
        items = data["items"]
        for it in items:
            self.assertEqual(set(it), {"name", "label", "purpose", "thinking", "status",
                                       "registered", "purpose_label", "thinking_label"})
        names = [it["name"] for it in items]
        by = {it["name"]: it for it in items}
        self.assertEqual(by["b-enabled"]["thinking_label"], models.THINKING_LABEL["on"])
        self.assertLess(names.index("b-enabled"), names.index("a-disabled"))

    async def test_settings_items_say_which_cells_are_model_names(self) -> None:
        resp = await self.client.get("/api/admin/settings", headers=self.admin)
        self.assertEqual(resp.status_code, 200, resp.text)
        items = {it["key"]: it for it in resp.json()["data"]["items"]}
        for key in ("DASHSCOPE_MODEL", "DASHSCOPE_VL_MODEL", "PROMPT_PARSE_MODEL",
                    "TAG_LLM_MODEL"):
            self.assertTrue(items[key]["is_model"], key)
        for key in ("ASR_MODEL", "ASR_PARAFORMER_MODEL", "ASR_PROVIDER",
                    "DASHSCOPE_API_KEY", "LLM_TIMEOUT_SECS", "API_KEY"):
            self.assertFalse(items[key]["is_model"], key)
        # 新收进来的那两格：热生效、可写，钥匙只写不读
        self.assertTrue(items["DASHSCOPE_VL_MODEL"]["hot"])
        self.assertTrue(items["DASHSCOPE_VL_MODEL"]["editable"])
        self.assertTrue(items["DASHSCOPE_API_KEY"]["masked"])
        secret = os.environ.get("DASHSCOPE_API_KEY") or ""
        if secret:                      # 环境里真配了钥匙时，整份响应里不许出现它
            self.assertNotIn(secret, resp.text)


if __name__ == "__main__":
    unittest.main(verbosity=2)