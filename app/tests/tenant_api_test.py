# -*- coding: utf-8 -*-
# pylint: disable=protected-access
"""租户鉴权 + 隔离的接口层测试（HTTP 面，sqlite 临时库，不启 worker）。

跑法::

    cd app && ../.venv/Scripts/python.exe -m unittest tests.tenant_api_test

:mod:`tests.tenant_test` 验的是身份层本身的四把尺子；这一份验的是**接线**：

  1. 租户密钥能不能认出来、认出后 ``flow_tasks.tenant_id`` 有没有落上（这是「谁调的」
     唯一的来源，body 里填的 user_id 不算）；
  2. 全局 API_KEY 这条路还通不通（后台自己的任务继续是 NULL），以及它走租户面时是不是
     被明确拒掉；
  3. 一家看不到另一家：详情 / 结果 / 步骤 / 事件 / 重跑 全部 404，不是 403；
  4. 租户密钥进不了编排台和后台（改判定口径、起花钱的解析任务都在那边）；
  5. 发 key / 停用 / 轮换要不要 ``X-Admin-Token``，明文是不是只回一次；
  6. 门户那四个接口给的形状里，有没有混进步骤正文与诊断字段。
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

from common import admin_sessions, settings, task_db, task_repo, tenants  # noqa: E402

API_KEY = "***"
PASSCODE = "admin-1234"


def _build_app():
    from fastapi import FastAPI

    from api import routers

    app = FastAPI()
    for r in routers:
        app.include_router(r)
    return app


class TenantApiTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="tenant_api_test_")
        db_path = os.path.join(self.tmpdir, "t.db").replace("\\", "/")
        # 同 admin_api_test 那条口径：这把临时钥匙和指向临时库的连接串必须原样还，
        # 否则后面那套靠「没配钥匙 = 放行」的匿名用例整屏 401。
        self._env_keys = ("FLOW_DB_URL", "API_KEY", "FLOW_RUNTIME")
        self._saved_env = {k: os.environ.get(k) for k in self._env_keys}
        os.environ["FLOW_DB_URL"] = f"sqlite+aiosqlite:///{db_path}"
        os.environ["API_KEY"] = API_KEY
        os.environ["FLOW_RUNTIME"] = "off"

        await task_db.init_db()
        await settings.load(force=True)
        self.app = _build_app()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="http://svc", timeout=30)
        # 全局密钥（后台）和「没带钥匙」两条路都要能发请求
        self.admin = {"X-API-Key": API_KEY}
        self.token = await self._login()
        self.a = await self._tenant("甲科技")
        self.b = await self._tenant("乙科技")

    async def asyncTearDown(self) -> None:
        for key, saved in self._saved_env.items():
            if saved is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = saved
        await self.client.aclose()
        await task_db.dispose_db()
        settings.invalidate()
        tenants.invalidate()
        # 这套的登录会话留在缓存里走到下一套（另一个库）= 下一套看到不该看到的登录态
        admin_sessions.forget()

    # ------------------------------------------------------------------ 工具
    async def _login(self) -> str:
        """引导口令并拿回会话号明文，且不让那枚 cookie 落到 self.client 上。

        ``/api/admin/passcode`` 首次引导会顺手发一次登录：cookie 进了 self.client 的
        jar，之后每个请求都是「已登录的浏览器」，「不带钥匙就该 401」那类判据就测不到了。
        引导出来的登录名跟着返回值一起记在 ``self.admin_user`` 上 —— 那格由
        ``ADMIN_USERNAME`` 定，测试进程里 env 有没有设过都不该影响判据。
        """
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),
                                    base_url="http://svc", timeout=30) as one:
            resp = await one.post("/api/admin/passcode",
                                  json={"new": PASSCODE}, headers=self.admin)
            self.assertEqual(resp.status_code, 200, resp.text)
            self.admin_user = resp.json()["data"].get("username") or "admin"
            return resp.json()["data"]["token"]

    async def _tenant(self, name: str) -> dict:
        """经后台接口发一家租户，返回 ``{tenant_id, api_key, headers}``。"""
        resp = await self.client.post("/api/admin/tenants",
                                      json={"name": name, "contact": "张三"},
                                      headers={**self.admin,
                                               "X-Admin-Token": self.token})
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()["data"]
        return {"tenant_id": data["tenant_id"], "api_key": data["api_key"],
                "headers": {"X-API-Key": data["api_key"]}}

    async def _submit(self, who: dict | None, *, biz_key: str,
                      flow_type: str = "badge_qc", priority: int = 100) -> str:
        resp = await self.client.post(
            "/api/ai/tasks",
            json={"type": flow_type, "biz_key": biz_key, "priority": priority},
            headers=who["headers"] if who else self.admin)
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()["data"]["task_id"]

    # ------------------------------------------------------------------ 归属
    async def test_tenant_key_identifies_and_lands_on_the_row(self) -> None:
        tid = await self._submit(self.a, biz_key="a-1")
        row = await task_repo.get(tid)
        self.assertEqual(row.tenant_id, self.a["tenant_id"])
        # 携带方式二选一：query 那一条是给 EventSource 用的（它不能自定义请求头）
        resp = await self.client.get(f"/api/ai/tasks/{tid}",
                                     params={"api_key": self.a["api_key"]})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["data"]["tenant_id"], self.a["tenant_id"])

    async def test_global_key_task_stays_unassigned(self) -> None:
        tid = await self._submit(None, biz_key="ops-1")
        self.assertIsNone((await task_repo.get(tid)).tenant_id)

    async def test_body_user_id_is_not_the_owner(self) -> None:
        """调用方在 body 里写谁都没用：归属只认钥匙，否则账单能挂到别人头上。"""
        resp = await self.client.post(
            "/api/ai/tasks",
            json={"type": "badge_qc", "biz_key": "spoof", "user_id": "别家公司"},
            headers=self.a["headers"])
        self.assertEqual(resp.status_code, 200, resp.text)
        row = await task_repo.get(resp.json()["data"]["task_id"])
        self.assertEqual(row.tenant_id, self.a["tenant_id"])
        self.assertEqual(row.user_id, "别家公司")   # 原样留着，但不参与归属

    async def test_bad_or_missing_key_is_401(self) -> None:
        for headers in ({}, {"X-API-Key": "qk-" + "0" * 32}, {"X-API-Key": "nope"}):
            resp = await self.client.get("/api/ai/tasks", headers=headers)
            self.assertEqual(resp.status_code, 401, f"{headers} 竟然过了")

    async def test_non_ascii_key_is_401_not_500(self) -> None:
        """入口密钥只要含非 ASCII，比较那一步以前直接抛 TypeError。

        两条路都要钉，因为出事的两侧不一样：

        1. **配错的那一侧**（``API_KEY`` 被填成带中文的值）。这是真会瘫痪服务的那条 ——
           钥匙比对是每个请求都要过的门，所以后果不是「这把不对」，而是**整站每请求 500**，
           连带着正确钥匙的调用一起打死。
        2. **送错的那一侧**（``?api_key=`` 里带非 ASCII）。请求头那条路 httpx 在客户端就
           拒了（头部值按 ASCII 编），查询参数这条路才通得到服务端。

        钉的是 401 这个码，不是「别报错」：非 ASCII 只是不相等，凭证语义和别的错钥匙一样。
        """
        saved = os.environ.get("API_KEY")
        try:
            # 1) 服务端配了一把非 ASCII 密钥：拿正常钥匙去调，不该 500，也不该过。
            os.environ["API_KEY"] = "后台填成了中文的密钥"
            await settings.load(force=True)
            for headers in ({"X-API-Key": API_KEY}, {"X-API-Key": "nope"}, {}):
                resp = await self.client.get("/api/ai/tasks", headers=headers)
                self.assertEqual(resp.status_code, 401,
                                 f"服务端非 ASCII 密钥 + {headers} 期望 401，"
                                 f"实为 {resp.status_code}")

            # 2) 客户端从查询参数送非 ASCII：同样是「不相等」，不是崩。
            os.environ["API_KEY"] = saved or ""
            await settings.load(force=True)
            for value in ("密钥带中文", "🔑-not-a-real-key", "ｆｕｌｌ－ｗｉｄｔｈ"):
                resp = await self.client.get("/api/ai/tasks", params={"api_key": value})
                self.assertEqual(resp.status_code, 401,
                                 f"api_key={value!r} 期望 401，实为 {resp.status_code}")
        finally:
            os.environ["API_KEY"] = saved or ""
            await settings.load(force=True)

    async def test_disabled_key_stops_immediately(self) -> None:
        await self._submit(self.b, biz_key="b-1")
        resp = await self.client.patch(
            f"/api/admin/tenants/{self.b['tenant_id']}",
            json={"status": tenants.STATUS_DISABLED},
            headers={**self.admin, "X-Admin-Token": self.token})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["data"]["status"], tenants.STATUS_DISABLED)
        got = await self.client.get("/api/ai/tasks", headers=self.b["headers"])
        self.assertEqual(got.status_code, 401, "停用的钥匙还在用")

    async def test_dev_mode_does_not_resurrect_a_dead_key(self) -> None:
        """没配全局密钥时，作废的租户钥匙不许变成「匿名调用」。

        开发模式放行的是看板那种「不带钥匙」的请求；带着一把 ``qk-`` 开头的钥匙却认
        不出来，只能是停用过或压根不是我发的，两种都得当场拒。少了这一道，停用的钥匙
        会顺着放行分支走进业务面，连「租户密钥不许进内部面」那道拦截都绕开了（那道只
        在认出租户时才生效）。
        """
        resp = await self.client.patch(
            f"/api/admin/tenants/{self.b['tenant_id']}",
            json={"status": tenants.STATUS_DISABLED},
            headers={**self.admin, "X-Admin-Token": self.token})
        self.assertEqual(resp.status_code, 200, resp.text)
        saved = os.environ.pop("API_KEY")
        try:
            for path in ("/api/tenant/me", "/api/ai/tasks", "/api/flow/config/nodes"):
                got = await self.client.get(path, headers=self.b["headers"])
                self.assertEqual(got.status_code, 401,
                                 f"{path} 放行了停用的租户钥匙")
            # 不带钥匙仍然直通：看板自己走的就是这条路
            self.assertEqual((await self.client.get("/api/ai/tasks")).status_code, 200)
        finally:
            os.environ["API_KEY"] = saved

    # ------------------------------------------------------------------ 隔离
    async def test_one_tenant_cannot_see_the_other(self) -> None:
        tid = await self._submit(self.a, biz_key="a-2")
        for path in (f"/api/ai/tasks/{tid}", f"/api/ai/tasks/{tid}/result"):
            resp = await self.client.get(path, headers=self.b["headers"])
            self.assertEqual(resp.status_code, 404, f"{path} 竟然读到了别人的任务")
        # 404 而不是 403：403 等于替别人确认「这个 ID 确实存在」
        for path in (f"/api/ai/tasks/{tid}/steps", f"/api/ai/tasks/{tid}/events",
                     f"/api/ai/tasks/{tid}/steps/assemble"):
            # 这三条现在先在鉴权那道门就被拒（钥匙根本不许读排障面），所以是 403 不是 404。
            # 换成 403 不构成可猜性反馈：这一句判的是**路径**，任务号存在与否回的一模一样
            # —— 下面那半条断言就是钉这个的，别把它当成「403 泄漏了存在性」改回去。
            resp = await self.client.get(path, headers=self.b["headers"])
            self.assertEqual(resp.status_code, 403, f"{path} 钥匙竟然读得到别人的排障面")
        bogus = (await self.client.get("/api/ai/tasks/" + "0" * 32 + "/steps",
                                       headers=self.b["headers"])).status_code
        self.assertEqual(bogus, 403, "不存在的那条也回 403，否则 403/404 差值就成了存在性 oracle")
        resp = await self.client.post(f"/api/ai/tasks/{tid}/resume",
                                      json={"decision": "确认"},
                                      headers=self.b["headers"])
        self.assertEqual(resp.status_code, 404)
        self.assertIsNone((await task_repo.get(tid)).decision, "越权重跑改到了别人的行")

    async def test_list_only_shows_own_rows(self) -> None:
        await self._submit(self.a, biz_key="a-3")
        await self._submit(self.b, biz_key="b-3")
        await self._submit(None, biz_key="ops-3")
        for who, expect in ((self.a, 1), (self.b, 1)):
            resp = await self.client.get("/api/ai/tasks", headers=who["headers"])
            data = resp.json()["data"]
            self.assertEqual(data["total"], expect, resp.text)
            self.assertEqual({i["biz_key"] for i in data["items"]},
                             {("a-3" if who is self.a else "b-3")})
            # 列表上的状态数也该是自己的盘子，不是全库
            self.assertEqual(sum(data["counts"].values()), expect)
        # 后台那份列表看得见全部三家
        resp = await self.client.get("/api/ai/tasks", headers=self.admin)
        self.assertEqual(resp.json()["data"]["total"], 3)

    async def test_tenant_key_blocked_from_console(self) -> None:
        """编排台/后台/演示是控制台：改口径、读源码、起花钱的解析任务都在那边。"""
        for path in ("/api/flow/list", "/api/flow/config/prompt/docs",
                     "/api/admin/tasks", "/api/admin/tenants", "/api/demo"):
            resp = await self.client.get(path, headers=self.a["headers"])
            self.assertEqual(resp.status_code, 403, f"{path} 租户密钥竟然能读")
            self.assertIn("后台侧的控制台", resp.json()["detail"])

    async def test_task_console_routes_blocked_for_keys(self) -> None:
        """任务口里那四条排障面，`qk-` 钥匙读不到；编排台（超管）照读。

        为什么要单独一道门而不是整片 `/api/ai/tasks` 一起关：`/tasks`、`/tasks/{id}`、
        `/result` 回的是这一家自己的状态与契约结果，本来就该他们读（对客文档现在也写了这四条）；
        而 `/steps`、`/steps/{name}`、`/events`、`/stream`、`/api/ai/runtime` 回的是**我方流程
        的内部步骤名**与 worker 运行时（主机名、DB 驱动、并发计数）。写进对客稿就成了契约，
        以后改一个步骤名或挪一台 worker，都算我们把兼容打破。
        """
        tid = await self._submit(self.a, biz_key="own-1")
        for path in (f"/api/ai/tasks/{tid}/steps", f"/api/ai/tasks/{tid}/steps/understand",
                     f"/api/ai/tasks/{tid}/events", f"/api/ai/tasks/{tid}/stream",
                     "/api/ai/runtime"):
            resp = await self.client.get(path, headers=self.a["headers"])
            self.assertEqual(resp.status_code, 403, f"{path} 租户密钥竟然读得到")
            self.assertIn("不在对接契约里", resp.json()["detail"], path)
        # 同一条任务的「该读的那三条」照旧通
        for path in (f"/api/ai/tasks/{tid}", f"/api/ai/tasks/{tid}/result"):
            resp = await self.client.get(path, headers=self.a["headers"])
            self.assertEqual(resp.status_code, 200, f"{path} 这一家自己的任务读不到：{resp.text[:90]}")
        # 编排台那一侧没被这道门误伤（它走超管凭证）
        for path in (f"/api/ai/tasks/{tid}/steps", "/api/ai/runtime"):
            resp = await self.client.get(path, headers=self.admin)
            self.assertEqual(resp.status_code, 200, f"{path} 超管竟然读不到")

    async def test_task_routes_carry_the_same_envelope(self) -> None:
        """任务口的成功回包也要有 `code`：客户端只需要一套判据。

        以前这里用的是 ``common.result`` 那份信封（步骤结果内部用的，故意不多出 `code`），
        于是同一个服务里两种形状并存：两个业务口有 `code`，任务口四条没有。宏视按
        「每次返回都读 code」写分支的话，任务口拿到的是空值，看着像「服务答了但没分类」。
        """
        tid = await self._submit(self.a, biz_key="own-2")
        cases = [("/api/ai/tasks", None),
                 (f"/api/ai/tasks/{tid}", None),
                 (f"/api/ai/tasks/{tid}/result", None)]
        for path, _ in cases:
            body = (await self.client.get(path, headers=self.a["headers"])).json()
            self.assertEqual(body.get("code"), "SUCCESS", f"{path} 没有 code：{sorted(body)}")
            self.assertEqual({"ok", "valuetype", "data", "error", "code"}, set(body), path)
        cancelled = (await self.client.post(f"/api/ai/tasks/{tid}/cancel",
                                            headers=self.a["headers"])).json()
        self.assertEqual(cancelled.get("code"), "SUCCESS", cancelled)

    async def test_task_detail_is_trimmed_for_tenants(self) -> None:
        """同一份任务档案，超管看全、租户那一侧只看状态与账。

        裁掉的是 ``input``（他们自己发来的正文的回显）、``result``（按**我方步骤名**组织：
        ``extract``/``qc_score`` 这些）、``background``/``trace``/``payload_keys``（排障用）。
        留着的是状态、尝试次数、耗时、模型账、回调投递结果 —— 对账要的就是这几格。
        """
        tid = await self._submit(self.a, biz_key="own-3")
        mine = (await self.client.get(f"/api/ai/tasks/{tid}",
                                       headers=self.a["headers"])).json()["data"]
        full = (await self.client.get(f"/api/ai/tasks/{tid}", headers=self.admin)).json()["data"]
        for key in ("input", "result", "background", "trace", "payload_keys"):
            self.assertIn(key, full, f"编排台那一侧 {key} 被误伤了")
            self.assertNotIn(key, mine, f"租户那一侧还是看得到 {key}")
        for key in ("task_id", "status", "usage", "callback_status", "elapsed_ms"):
            self.assertIn(key, mine, f"对账要的那格 {key} 不该被裁掉")
            self.assertEqual(mine[key], full[key], f"{key} 两份答案不一样，迟早漂")

    # ------------------------------------------------------------------ 后台面
    async def test_issue_writes_and_rotates(self) -> None:
        self.assertTrue(self.a["api_key"].startswith(tenants.KEY_PREFIX))
        listed = (await self.client.get("/api/admin/tenants",
                                        headers=self.admin)).json()["data"]
        mine = next(i for i in listed["items"]
                    if i["tenant_id"] == self.a["tenant_id"])
        self.assertNotIn("api_key", mine)
        self.assertNotIn("key_hash", mine)
        self.assertEqual(mine["key_hint"], self.a["api_key"][:11])
        self.assertEqual(mine["usage"]["tasks"], 0)

        rot = await self.client.post(
            f"/api/admin/tenants/{self.a['tenant_id']}/rotate_key",
            headers={**self.admin, "X-Admin-Token": self.token})
        self.assertEqual(rot.status_code, 200, rot.text)
        new_key = rot.json()["data"]["api_key"]
        self.assertNotEqual(new_key, self.a["api_key"])
        self.assertEqual((await self.client.get("/api/ai/tasks",
                                                headers={"X-API-Key": new_key})
                          ).status_code, 200)
        self.assertEqual((await self.client.get(
            "/api/ai/tasks", headers=self.a["headers"])).status_code, 401,
            "轮换后旧钥匙还能用")

    async def test_admin_writes_need_token(self) -> None:
        resp = await self.client.post("/api/admin/tenants", json={"name": "丙科技"},
                                      headers=self.admin)
        self.assertEqual(resp.status_code, 401, resp.text)
        self.assertIn("后台登录", resp.json()["detail"])

    async def test_duplicate_name_rejected_with_a_readable_reason(self) -> None:
        resp = await self.client.post("/api/admin/tenants", json={"name": "甲科技"},
                                      headers={**self.admin,
                                               "X-Admin-Token": self.token})
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertFalse(body["ok"], body)
        self.assertIn("甲科技", body["error"])
        self.assertEqual(
            len((await self.client.get("/api/admin/tenants",
                                       headers=self.admin)).json()["data"]["items"]), 2)

    async def test_admin_tasks_lists_who_called(self) -> None:
        await self._submit(self.a, biz_key="a-4")
        await self._submit(None, biz_key="ops-4")
        data = (await self.client.get("/api/admin/tasks",
                                      headers=self.admin)).json()["data"]
        names = {i["biz_key"]: i.get("tenant_name") for i in data["items"]}
        self.assertEqual(names["a-4"], "甲科技", "列表上没标出是谁调的")
        self.assertIsNone(names["ops-4"])
        only_a = (await self.client.get(
            "/api/admin/tasks", params={"tenant": self.a["tenant_id"]},
            headers=self.admin)).json()["data"]
        self.assertEqual([i["biz_key"] for i in only_a["items"]], ["a-4"])
        un = (await self.client.get("/api/admin/tasks", params={"tenant": "unassigned"},
                                    headers=self.admin)).json()["data"]
        self.assertEqual([i["biz_key"] for i in un["items"]], ["ops-4"])

    # ------------------------------------------------------------------ 门户面
    async def test_admin_and_portal_report_the_same_flows(self) -> None:
        """后台列表和门户的「调的哪个方法」要同一份视图，不许两屏各拼各的。

        ``usage_by_tenant`` 给的是 ``{流程: 条数}``，页面按 ``[{flow_type, name, tasks}]``
        读。后台那屏曾经直接透传字典，前端 ``flows.length`` 拿到 undefined，于是同一行上
        「调用条数 1」和「还没调过」同时成立（2026-11-06 走查就是这么撞见的）。
        """
        tid = await self._submit(self.a, biz_key="a-9")
        await self._drive(tid, outcome="succeeded")

        listed = (await self.client.get("/api/admin/tenants",
                                        headers=self.admin)).json()["data"]
        mine = next(i for i in listed["items"]
                    if i["tenant_id"] == self.a["tenant_id"])
        portal = (await self.client.get("/api/tenant/me",
                                        headers=self.a["headers"])
                  ).json()["data"]["usage"]["flows"]
        self.assertEqual(mine["usage"]["flows"], portal, "两屏的 flows 形状分叉了")
        self.assertTrue(all(f["name"] for f in portal), "方法名没现算出来")
        # 「后台/未登记」那一档也是同一个视图：页面目前只读它的条数，但形状不能是第二份
        self.assertIsInstance(listed["unassigned"]["flows"], list)

    async def test_portal_me_and_usage_are_scoped(self) -> None:
        tid = await self._submit(self.a, biz_key="a-5", priority=1)
        await self._drive(tid, outcome="succeeded")
        await self._submit(self.b, biz_key="b-5")

        me = (await self.client.get("/api/tenant/me",
                                    headers=self.a["headers"])).json()["data"]
        self.assertEqual(me["name"], "甲科技")
        self.assertNotIn("api_key", me)
        self.assertEqual(me["usage"]["tasks"], 1)
        self.assertEqual(me["usage"]["succeeded"], 1)
        self.assertEqual(me["usage"]["success_rate"], 1.0)
        self.assertEqual([f["flow_type"] for f in me["usage"]["flows"]], ["badge_qc"])

        tasks = (await self.client.get("/api/tenant/tasks",
                                       headers=self.a["headers"])).json()["data"]
        self.assertEqual(tasks["total"], 1)
        self.assertEqual([i["biz_key"] for i in tasks["items"]], ["a-5"])

        b_me = (await self.client.get("/api/tenant/me",
                                      headers=self.b["headers"])).json()["data"]
        self.assertEqual(b_me["usage"]["tasks"], 1)
        self.assertEqual(b_me["usage"]["succeeded"], 0)
        # 一条都没跑完时成功率是「尚无」而不是 0%
        self.assertIsNone(b_me["usage"]["success_rate"])

        # 后台的钥匙没有「哪家」这个概念：明确拒，不给一份看着像答案的空表
        self.assertEqual((await self.client.get("/api/tenant/me",
                                                headers=self.admin)).status_code, 403)

    async def test_portal_reads_through_a_login_session(self) -> None:
        """门户改成「登录名 + 密码」之后，这一面的身份来自会话，不再要人粘 qk- 钥匙。

        钉三件事：租户会话能填上 ``request.state.tenant``（填不上就是 403「要租户密钥」，
        客户会登进来却看不到任何东西）；超管会话填不上（那没有「哪家」这个概念）；
        同一家的机器钥匙照旧能用（对接代码不会因为界面改了而全线断）。
        """
        from common import admin_accounts

        tid = await self._submit(self.a, biz_key="a-11", priority=1)
        await self._drive(tid, outcome="succeeded")
        acct = await admin_accounts.create("hongshi.portal", "portal-pass-1",
                                           role=admin_accounts.ROLE_TENANT,
                                           tenant_id=self.a["tenant_id"])

        # 用一次性的客户端登进来：cookie 落到 self.client 的罐子里会把后面几条
        # 「没带钥匙就该 401」的判据污染掉（这个文件开头那条规矩）。
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),
                                     base_url="http://svc", timeout=30) as portal:
            r = await portal.post("/api/admin/login",
                                  json={"username": acct["username"],
                                        "passcode": "portal-pass-1"})
            self.assertTrue(r.json().get("ok"), r.text[:160])
            me = (await portal.get("/api/tenant/me")).json()
            self.assertTrue(me.get("ok"), str(me)[:200])
            self.assertEqual(me["data"]["tenant_id"], self.a["tenant_id"])
            self.assertEqual(me["data"]["login_name"], acct["username"])
            rows = (await portal.get("/api/tenant/tasks")).json()["data"]
            self.assertEqual([i["biz_key"] for i in rows["items"]], ["a-11"])
            # 登进来的是这一家，不是整台机器：后台那几面照样不放开
            self.assertEqual((await portal.get("/api/admin/settings")).status_code, 403)
            # 门户那个「退出」按钮走的是同一枚 cookie：撤掉之后这一家什么都读不到
            out = await portal.post("/api/admin/logout")
            self.assertTrue(out.json().get("ok"), out.text[:120])
            self.assertEqual((await portal.get("/api/tenant/me")).status_code, 401,
                             "退出后这一台连第一道门都过不了（它没有后台密钥可带）")

        # 超管会话没有「哪家」这个概念：门户那一面对它永远是 403
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),
                                     base_url="http://svc", timeout=30) as sup_portal:
            r = await sup_portal.post("/api/admin/login",
                                      json={"username": self.admin_user,
                                            "passcode": PASSCODE})
            self.assertTrue(r.json().get("ok"), r.text[:160])
            self.assertEqual((await sup_portal.get("/api/tenant/me")).status_code, 403)

        # 机器钥匙那条路一点没动
        me_keyed = (await self.client.get("/api/tenant/me",
                                          headers=self.a["headers"])).json()["data"]
        self.assertEqual(me_keyed["tenant_id"], self.a["tenant_id"])
        self.assertEqual(me_keyed["login_name"], "", "钥匙调用没有登录名")

    async def test_portal_detail_has_no_step_bodies(self) -> None:
        tid = await self._submit(self.a, biz_key="a-6", priority=1)
        await self._drive(tid, outcome="succeeded")
        for url in (f"/api/tenant/tasks/{tid}", f"/api/tenant/tasks/{tid}/steps"):
            resp = await self.client.get(url, headers=self.a["headers"])
            # 门户没有步骤面：中间正文里有提示词指纹、token 记账和整段对话回显
            self.assertEqual(resp.status_code, 404 if "steps" in url else 200, resp.text)
        data = (await self.client.get(f"/api/tenant/tasks/{tid}",
                                      headers=self.a["headers"])).json()["data"]
        self.assertNotIn("trace", data)
        self.assertNotIn("background", data)
        self.assertNotIn("input", data)

    async def test_portal_rejects_reversed_range(self) -> None:
        resp = await self.client.get(
            "/api/tenant/usage",
            params={"created_from": "2026-11-05", "created_to": "2026-11-01"},
            headers=self.a["headers"])
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.json()["ok"], resp.json())
        self.assertIn("反了", resp.json()["error"])

    # ------------------------------------------------------------------ 驱动
    async def _drive(self, task_id: str, *, outcome: str = "succeeded") -> None:
        """认领 → 收尾，让这条任务进到终态（账目里的成功率/耗时只数终态任务）。

        ``claim_next`` 按 (priority, created_at) 升序取，所以提交时要给这条一个更小的
        priority —— 别把同一次测试里留在 pending 的样本任务顺手收尾掉。
        """
        row = await task_repo.claim_next("node-a", 60)
        self.assertIsNotNone(row, f"{task_id} 没被认领")
        self.assertEqual(row.task_id, task_id)
        if outcome == "succeeded":
            await task_repo.finish_succeeded(row.task_id, "node-a", {"ok": 1})
        else:
            await task_repo.finish_failed(row.task_id, "node-a", "boom", permanent=True)


if __name__ == "__main__":
    unittest.main()
