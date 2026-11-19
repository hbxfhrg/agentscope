# -*- coding: utf-8 -*-
# pylint: disable=protected-access
"""设置中心 + 后台管理接口的测试。

跑法::

    python app/tests/admin_api_test.py

覆盖三块：
  1. ``common/settings.py`` —— 优先级（DB > env > 默认）、校验、批量原子性、掩码、热生效；
  2. 后台鉴权 —— 口令引导/修改、登录换 token、token 才能写、token 过期；
  3. 后台读接口 —— 任务检索、回调重投、保留窗口 plan/apply、health 的密钥掩码与代码指纹；
  4. 驱动兼容 —— MySQL 建库前把 aiomysql 断掉的 bytes 转义补上（步骤正文是 bytes）。

用 sqlite 临时文件库，不启 worker（FLOW_RUNTIME=off），也不碰开发 MySQL。
"""
import asyncio
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.async_case import IsolatedAsyncioTestCase

import httpx

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from api import _gate as gate
from common import admin_sessions, code_stamp, result_refs, retention, settings, task_db, task_repo, tenants, worker  # noqa: E402
from common.task_db import utcnow  # noqa: E402

API_KEY = "***"
PASSCODE = "admin-1234"

# 这些 env 会干扰「默认值」断言，测试里统一清掉
_ENV_NOISE = (
    "FLOW_STEP_GZIP_MIN", "FLOW_STEP_PREVIEW_CHARS", "FLOW_RESULT_INLINE_MAX",
    "FLOW_WORKER_CONCURRENCY", "FLOW_SWEEP_INTERVAL", "FLOW_RETRY_BACKOFF",
    "CALLBACK_MAX_ATTEMPTS", "CALLBACK_RETRY_BACKOFF",
    "FLOW_EVENT_RETENTION_SECS", "FLOW_STEP_RETENTION_DAYS", "FLOW_TASK_RETENTION_DAYS",
)


def _build_app():
    from fastapi import FastAPI

    from api import routers

    app = FastAPI()
    for r in routers:
        app.include_router(r)
    return app


class AdminApiTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="admin_api_test_")
        db_path = os.path.join(self.tmpdir, "admin.db").replace("\\", "/")
        # 这里写了几个变量，就得原样还几个 —— 见 asyncTearDown 那段。
        self._saved_env = {k: os.environ.get(k)
                           for k in ("FLOW_DB_URL", "API_KEY", "FLOW_RUNTIME")}
        os.environ["FLOW_DB_URL"] = f"sqlite+aiosqlite:///{db_path}"
        os.environ["API_KEY"] = API_KEY
        os.environ["FLOW_RUNTIME"] = "off"
        for key in _ENV_NOISE:
            os.environ.pop(key, None)

        await task_db.init_db()
        await settings.load(force=True)          # 空表 → 缓存清空，回到 env/默认
        self.app = _build_app()
        transport = httpx.ASGITransport(app=self.app)
        self.client = httpx.AsyncClient(
            transport=transport, base_url="http://svc",
            headers={"X-API-Key": API_KEY}, timeout=30,
        )

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        # 「没配钥匙 = 开发模式放行」是同进程后面每个模块的默认前提：这把临时钥匙不还，
        # 它们那些匿名请求就全部 401（各跑各的绿、拼一起红，且红的看着像别人的 bug）。
        for key, saved in self._saved_env.items():
            if saved is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = saved
        await task_db.dispose_db()
        settings.invalidate()
        # 会话缓存跟着这套的临时库一起走：留到下一套（另一个库、另一个 API_KEY）就是
        # 「上一个库发的会话在这个库还认」，那一红看着像鉴权坏了。
        admin_sessions.forget()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    # ------------------------------------------------------------------ 工具
    async def api(self, method: str, url: str, *, token: str | None = None,
                  json_body: dict | None = None):
        headers = {"X-Admin-Token": token} if token else {}
        return await self.client.request(method, url, json=json_body, headers=headers)

    async def bootstrapped(self) -> str:
        """设好口令并登进来一次，返回会话号明文（同时存 self.token / self.ref）。

        这里用一个一次性的客户端：口令引导那一步顺手发的那枚 cookie 不该落到
        ``self.client`` 上 —— 落了的话，之后每个请求都变成「已经登录的浏览器」，
        「不带 token 就该 401」那几条断言测的就不再是它们要测的那件事了。
        """
        transport = httpx.ASGITransport(app=self.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://svc",
                                    headers={"X-API-Key": API_KEY},
                                    timeout=10) as one:
            resp = await one.post("/api/admin/passcode", json={"new": PASSCODE})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.token = resp.json()["data"]["token"]
        self.ref = resp.json()["data"]["ref"]
        return self.token

    async def drive(self, biz_key: str, *, flow_type: str = "badge_qc",
                    callback_url: str | None = None, outcome: str = "succeeded",
                    priority: int = 1) -> str:
        """提交 → 认领 → 刷进度 → 收尾，造一条后台会看到的任务，返回 task_id。

        收尾必须建立在「本节点持有租约」上（``_finish`` 会做 CAS 校验），所以这里
        先 claim 再 finish —— 跟 worker 的真实顺序一致。``priority`` 默认 1：
        ``claim_next`` 按 (priority, created_at) 升序取，样本里刻意留在 pending 的
        任务（默认 priority=100）不会被误认领。
        """
        await task_repo.submit(flow_type, biz_key=biz_key, priority=priority,
                               callback_url=callback_url)
        row = await task_repo.claim_next("node-a", 60)
        self.assertIsNotNone(row, f"{biz_key} 没被认领")
        self.assertEqual(row.biz_key, biz_key)
        await task_repo.save_progress(
            row.task_id, "node-a",
            trace=[{"step": "asr", "status": "done"}],
            events=[{"task_id": row.task_id, "step": "asr", "status": "start"},
                    {"task_id": row.task_id, "step": "asr", "status": "done"}])
        if outcome == "succeeded":
            await task_repo.finish_succeeded(row.task_id, "node-a", {"ok": 1})
        elif outcome == "failed":
            await task_repo.finish_failed(row.task_id, "node-a", "boom", permanent=True)
        elif outcome == "awaiting":
            await task_repo.finish_awaiting(row.task_id, "node-a", step="step-2", index=1)
        return row.task_id

    async def seed_step(self, task_id: str, *, created_at=None,
                        size: int = 4000) -> str:
        """往步骤表塞一行正文，模拟「跑过的大步骤」（保留窗口按 created_at 扫）。"""
        from common.task_db import FlowTaskStepRow

        body = "转写正文" * (size // 12 + 1)
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        async with task_db.session() as s:
            s.add(FlowTaskStepRow(
                task_id=task_id, step_name="asr", valuetype="text", encoding="json",
                data=raw, raw_bytes=len(raw), stored_bytes=len(raw),
                preview=body[:60], truncated=1,
                created_at=created_at or utcnow(), updated_at=created_at or utcnow()))
            await s.commit()
        return body

    # ================================================================== 1 设置中心
    async def test_spec_is_self_consistent(self) -> None:
        """每一项都有分组/类型/是否热生效，kind 必须是已支持的几种。"""
        kinds = {"int", "float", "bool", "text", "ints", "secret", "passcode"}
        groups = set()
        for key, spec in settings.SPEC.items():
            self.assertTrue(key.replace("_", "").isupper(), f"{key} 应是环境变量名")
            self.assertIn(spec["kind"], kinds, key)
            self.assertTrue(spec.get("label"), key)
            self.assertIn("hot", spec, key)
            groups.add(spec["group"])
        self.assertTrue({"存储", "执行", "回调", "保留", "鉴权"} <= groups)
        # 密钥类一律不可回读，页面上只能是掩码
        for it in settings.list_all():
            if it["kind"] in ("secret", "passcode"):
                self.assertTrue(it["masked"], it["key"])

    async def test_priority_db_over_env_over_default(self) -> None:
        key = "FLOW_STEP_PREVIEW_CHARS"
        self.assertEqual(settings.raw_value(key), (None, "default"))
        self.assertEqual(settings.get_int(key), 4096)

        os.environ[key] = "2000"
        self.assertEqual(settings.raw_value(key), ("2000", "env"))

        await settings.set_many({key: "1500"})
        self.assertEqual(settings.raw_value(key), ("1500", "db"))
        self.assertEqual(settings.get_int(key), 1500)

        n = await settings.reset([key])
        self.assertEqual(n, 1)
        self.assertEqual(settings.raw_value(key), ("2000", "env"))
        os.environ.pop(key, None)
        self.assertEqual(settings.get_int(key), 4096)

    async def test_validate_normalizes_and_rejects(self) -> None:
        self.assertEqual(settings.validate("FLOW_RUNTIME", "yes"), "true")
        self.assertEqual(settings.validate("FLOW_RUNTIME", "off"), "false")
        self.assertEqual(settings.validate("FLOW_RETRY_BACKOFF", "30, 120 ,600"),
                         "30,120,600")

        with self.assertRaises(settings.SpecError):
            settings.validate("NOT_A_KEY", "1")           # 未知项
        with self.assertRaises(settings.SpecError):
            settings.validate("FLOW_DB_URL", "sqlite:///x")   # 只读项
        with self.assertRaises(settings.SpecError):
            settings.validate("ADMIN_PASSCODE", "123456")     # 走专用接口
        with self.assertRaises(settings.SpecError):
            settings.validate("FLOW_WORKER_CONCURRENCY", "999")  # 越界
        with self.assertRaises(settings.SpecError):
            settings.validate("FLOW_WORKER_CONCURRENCY", "abc")  # 类型不对
        with self.assertRaises(settings.SpecError):
            settings.validate("FLOW_RETRY_BACKOFF", "30,abc")

    async def test_bad_value_in_batch_writes_nothing(self) -> None:
        """整批校验过了才落库，避免改一半留下混合配置。"""
        with self.assertRaises(settings.SpecError):
            await settings.set_many({
                "FLOW_STEP_PREVIEW_CHARS": "100",
                "FLOW_WORKER_CONCURRENCY": "999",
            })
        self.assertEqual(settings.raw_value("FLOW_STEP_PREVIEW_CHARS"),
                         (None, "default"))
        self.assertEqual(settings.current_overrides(), {})

    async def test_hot_value_reaches_the_reader_without_restart(self) -> None:
        """热项：写完立刻被读侧看到（引用化阈值是同步读的）。"""
        before = result_refs.inline_max()
        await settings.set_many({"FLOW_RESULT_INLINE_MAX": "128"})
        self.assertEqual(result_refs.inline_max(), 128)
        self.assertNotEqual(result_refs.inline_max(), before)
        # 关掉引用化 = 0，走 env 都没有时回默认
        await settings.set_many({"FLOW_RESULT_INLINE_MAX": "0"})
        self.assertEqual(result_refs.inline_max(), 0)
        await settings.reset(["FLOW_RESULT_INLINE_MAX"])
        self.assertEqual(result_refs.inline_max(), before)

    async def test_worker_helper_reads_settings(self) -> None:
        """worker 的取值助手改成走设置中心了 —— 池大小要重启才吃新值，但读侧口径要对。"""
        await settings.set_many({"FLOW_SWEEP_INTERVAL": "45"})
        self.assertEqual(worker._int_env("FLOW_SWEEP_INTERVAL", 30), 45)
        self.assertFalse(settings.SPEC["FLOW_SWEEP_INTERVAL"]["hot"])
        await settings.reset(["FLOW_SWEEP_INTERVAL"])
        self.assertEqual(worker._int_env("FLOW_SWEEP_INTERVAL", 30), 30)

    async def test_secrets_are_masked_and_write_only(self) -> None:
        await settings.set_many({"CALLBACK_SIGN_SECRET": "sk-abcdefghijklmnop"})
        item = next(i for i in settings.list_all()
                    if i["key"] == "CALLBACK_SIGN_SECRET")
        self.assertTrue(item["masked"])
        self.assertTrue(item["has_value"])
        self.assertNotIn("sk-abcdefghijklmnop", str(item["value"]))
        self.assertEqual(settings.get_secret("CALLBACK_SIGN_SECRET"),
                         "sk-abcdefghijklmnop")
        await settings.reset(["CALLBACK_SIGN_SECRET"])

    # ================================================================== 2 后台鉴权
    async def test_admin_api_key_is_still_required(self) -> None:
        # 另开一个不带默认 X-API-Key 的客户端：self.client 每次都带 key
        transport = httpx.ASGITransport(app=self.app)
        async with httpx.AsyncClient(transport=transport,
                                     base_url="http://svc", timeout=10) as anon:
            resp = await anon.get("/api/admin/settings")
            self.assertEqual(resp.status_code, 401)
            resp = await anon.get("/api/admin/settings", params={"api_key": API_KEY})
            self.assertEqual(resp.status_code, 200, "SSE 兜底的 query 传 key 也要能用")

    async def test_login_flow(self) -> None:
        # 口令没设之前，登录接口只提示去设置，不接受任何口令
        resp = await self.api("GET", "/api/admin/session")
        self.assertFalse(resp.json()["data"]["passcode_set"])
        resp = await self.api("POST", "/api/admin/login",
                              json_body={"passcode": "whatever"})
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.json()["ok"])

        token = await self.bootstrapped()
        resp = await self.api("GET", "/api/admin/session")
        self.assertTrue(resp.json()["data"]["passcode_set"])

        resp = await self.api("POST", "/api/admin/login",
                              json_body={"passcode": "wrong-pass"})
        self.assertEqual(resp.status_code, 401)
        resp = await self.api("POST", "/api/admin/login",
                              json_body={"passcode": PASSCODE})
        self.assertTrue(resp.json()["ok"], resp.text)
        self.assertTrue(resp.json()["data"]["token"])

        # 库里只有哈希，明文口令不能以任何形式出现在响应里
        body = resp.text
        self.assertNotIn(PASSCODE, body)
        self.assertIn("pbkdf2$", settings.passcode_hash())
        # 会话号是新前缀（旧的是 admin.<exp>.<HMAC> 无状态串，已经删掉了），
        # 浏览器拿的是 HttpOnly cookie，脚本用的是这里回的一次性明文。
        self.assertTrue(token.startswith("as_"), token)
        again = resp.json()["data"]["token"]
        self.assertEqual(resp.cookies.get(admin_sessions.COOKIE_NAME), again)

    async def test_cookie_session_without_api_key_header(self) -> None:
        """登录过的浏览器不该再被要求粘一把全局密钥 —— 每个请求都自动带 cookie。"""
        await self.bootstrapped()
        transport = httpx.ASGITransport(app=self.app)
        # 钥匙留在本机：这一台只带 cookie，X-API-Key 一个都不带。
        async with httpx.AsyncClient(transport=transport, base_url="http://svc",
                                   cookies={admin_sessions.COOKIE_NAME: self.token},
                                   timeout=10) as ck:
            resp = await ck.get("/api/admin/sessions")
            self.assertEqual(resp.status_code, 200, resp.text)
            self.assertTrue(resp.json()["ok"])

            resp = await ck.put("/api/admin/settings",
                                json={"values": {"FLOW_STEP_PREVIEW_CHARS": "321"}})
            self.assertEqual(resp.status_code, 200, resp.text)
            self.assertEqual(settings.get_int("FLOW_STEP_PREVIEW_CHARS"), 321)

    async def test_cookie_write_from_other_origin_blocked(self) -> None:
        """cookie 会自动带上，所以写类方法要同源；X-Admin-Token 是显式带的，不受这条约束。"""
        await self.bootstrapped()
        transport = httpx.ASGITransport(app=self.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://svc",
                                   cookies={admin_sessions.COOKIE_NAME: self.token},
                                   timeout=10) as ck:
            resp = await ck.put("/api/admin/settings",
                                 json={"values": {"FLOW_STEP_PREVIEW_CHARS": "111"}},
                                 headers={"Origin": "https://evil.example"})
            self.assertEqual(resp.status_code, 403, resp.text)
            self.assertIn("跨站", resp.json()["detail"])
            # 不带 Origin/Referer 的请求不是浏览器发的（脚本、探针），照旧放行
            resp = await ck.put("/api/admin/settings",
                                 json={"values": {"FLOW_STEP_PREVIEW_CHARS": "112"}})
            self.assertEqual(resp.status_code, 200, resp.text)

    async def test_sessions_list_and_revoke(self) -> None:
        """「现在谁登着」+「把某一台踢掉」：列表只给编号，撤销之后那一台立刻 401。"""
        await self.bootstrapped()
        other = await admin_sessions.create("as-others-device", ua="Mozilla/5.0 (Other)",
                                                 ip="10.1.2.3")
        resp = await self.api("GET", "/api/admin/sessions", token=self.token)
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()["data"]
        refs = {it["ref"]: it for it in data["items"]}
        self.assertIn(other["ref"], refs)
        self.assertTrue(refs[self.ref]["current"], "自己那一行要标出来")
        self.assertEqual(refs[other["ref"]]["ua"], "Mozilla/5.0 (Other)")
        # 会话号明文永远不出现在列表里，拿到列表也复制不出一次登录
        self.assertNotIn("as-others-device", resp.text)

        resp = await self.api("DELETE", f"/api/admin/sessions/{other['ref']}",
                               token=self.token)
        self.assertTrue(resp.json()["ok"], resp.text)
        resp = await self.api("PUT", "/api/admin/settings", token="as-others-device",
                               json_body={"values": {"FLOW_STEP_PREVIEW_CHARS": "55"}})
        self.assertEqual(resp.status_code, 401, "被撤销的那台不该还能写设置")
        # 同一编号再撤一次：那行已经不算数了，回的是业务错误不是 500
        resp = await self.api("DELETE", f"/api/admin/sessions/{other['ref']}",
                               token=self.token)
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.json()["ok"])

    async def test_logout_revokes_only_this_device(self) -> None:
        await self.bootstrapped()
        await admin_sessions.create("as-another-box")
        resp = await self.api("POST", "/api/admin/logout", token=self.token)
        self.assertEqual(resp.json()["data"]["revoked"], 1, resp.text)
        # 退出只撤自己这一台；那一行在库里已经是 revoked_at
        self.assertIsNone(await admin_sessions.verify(self.token))
        self.assertIsNotNone(await admin_sessions.verify("as-another-box"))

        resp = await self.api("GET", "/api/admin/sessions", token="as-another-box")
        self.assertEqual(resp.status_code, 200, "别人的会话不受这台退出影响")

    async def test_passcode_change_revokes_others_keeps_operator(self) -> None:
        """换口令 = 换钥匙：除正在操作的这一台，其余登录当场失效。"""
        await self.bootstrapped()
        bystander = "as-still-on-old-passcode"
        await admin_sessions.create(bystander)
        # 用「已登录」这条路改口令，且不带上别人手里那把旧钥匙
        resp = await self.api("POST", "/api/admin/passcode", token=self.token,
                              json_body={"new": "second-4567"})
        self.assertTrue(resp.json()["ok"], resp.text)
        self.assertGreaterEqual(resp.json()["data"]["revoked_others"], 1)

        # 旧会话在换过口令之后还能用 = 这条改动没起作用
        resp = await self.api("GET", "/api/admin/sessions", token=bystander)
        self.assertEqual(resp.status_code, 401, resp.text)

        # 正在操作的那一台被留在里面，否则改完立刻掉回登录页，看不出改成功了
        resp = await self.api("GET", "/api/admin/session", token=self.token)
        self.assertTrue(resp.json()["data"]["logged_in"], resp.text)
        resp = await self.api("POST", "/api/admin/login", json_body={"passcode": "second-4567"})
        self.assertTrue(resp.json()["ok"], resp.text)

    async def test_token_gates_writes(self) -> None:
        token = await self.bootstrapped()
        resp = await self.api("PUT", "/api/admin/settings",
                              json_body={"values": {"FLOW_STEP_PREVIEW_CHARS": "999"}})
        self.assertEqual(resp.status_code, 401, "没有 admin token 不该能写设置")

        resp = await self.api("PUT", "/api/admin/settings", token=token,
                              json_body={"values": {"FLOW_STEP_PREVIEW_CHARS": "999"}})
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()["data"]
        self.assertEqual(data["written"]["FLOW_STEP_PREVIEW_CHARS"], "999")
        self.assertEqual(settings.get_int("FLOW_STEP_PREVIEW_CHARS"), 999)
        self.assertIn("全部热生效", data["note"])

        # 冷项要在响应里明确说「要重启」
        resp = await self.api("PUT", "/api/admin/settings", token=token,
                              json_body={"values": {"FLOW_WORKER_CONCURRENCY": "8"}})
        self.assertIn("FLOW_WORKER_CONCURRENCY",
                      resp.json()["data"]["needs_restart"])

        # 校验失败返回业务错误，不是 500
        resp = await self.api("PUT", "/api/admin/settings", token=token,
                              json_body={"values": {"FLOW_WORKER_CONCURRENCY": "999"}})
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.json()["ok"])

    async def test_expired_and_forged_tokens_rejected(self) -> None:
        await self.bootstrapped()
        # 过期：库里真有一行，但 expires_at 在过去（旧写法是靠 HMAC 串里编个过去的时间戳，
        # 那个函数已经删了 —— 会话认的是库里的行，不是串上写的数）
        expired = "as-expired-row"
        await admin_sessions.create(expired, ttl_secs=-10)
        forged = "as-" + "0" * 32          # 库里没有这一行，格式对也进不来
        for bad in (expired, forged, "nonsense", self.token[:-2]):
            resp = await self.api("PUT", "/api/admin/settings", token=bad,
                                  json_body={"values": {"FLOW_STEP_PREVIEW_CHARS": "1"}})
            self.assertEqual(resp.status_code, 401, bad)

    async def test_passcode_change_needs_old_or_token(self) -> None:
        token = await self.bootstrapped()
        # 已有口令：既不带对原口令也不带会话 → 拒绝
        resp = await self.api("POST", "/api/admin/passcode",
                              json_body={"old": "bad", "new": "another-123"})
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.json()["ok"])
        # 旧口令仍然可用，说明没有改成功
        resp = await self.api("POST", "/api/admin/login",
                              json_body={"passcode": PASSCODE})
        self.assertTrue(resp.json()["ok"], resp.text)

        # 带对原口令可以改
        resp = await self.api("POST", "/api/admin/passcode",
                              json_body={"old": PASSCODE, "new": "second-4567"})
        self.assertTrue(resp.json()["ok"], resp.text)
        # 只带 API_KEY、没有会话也没带原口令：这条是首次引导那扇门，口令已经设过了，
        # 所以要拒 —— 否则拿到密钥的人能直接把口令提走。
        transport = httpx.ASGITransport(app=self.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://svc",
                                   headers={"X-API-Key": API_KEY}, timeout=10) as keyed:
            resp = await keyed.post("/api/admin/passcode",
                                    json={"old": "", "new": "third-7890"})
            self.assertFalse(resp.json()["ok"], resp.text)

    # ================================================================== 3 读接口
    async def test_settings_list_shape(self) -> None:
        resp = await self.api("GET", "/api/admin/settings")
        data = resp.json()["data"]
        self.assertEqual(len(data["items"]), len(settings.SPEC))
        self.assertTrue(data["groups"])
        self.assertEqual(
            sum(len(v) for v in data["by_group"].values()), len(settings.SPEC))
        self.assertNotIn("FLOW_DB_URL", [i["key"] for i in data["items"]
                                        if i["editable"]])

    async def test_task_search_and_pagination(self) -> None:
        for i in range(3):
            await task_repo.submit("badge_qc", biz_key=f"demo-{i}", priority=100 + i)
        await self.drive("recog-1", flow_type="ai_recognize", outcome="failed")

        resp = await self.api("GET", "/api/admin/tasks")
        data = resp.json()["data"]
        self.assertEqual(data["total"], 4)
        self.assertEqual(len(data["items"]), 4)

        resp = await self.api("GET", "/api/admin/tasks?type=badge_qc")
        self.assertEqual(resp.json()["data"]["total"], 3)

        resp = await self.api("GET", "/api/admin/tasks?status=failed")
        self.assertEqual(resp.json()["data"]["total"], 1)

        resp = await self.api("GET", "/api/admin/tasks?keyword=recog")
        d = resp.json()["data"]
        self.assertEqual(d["total"], 1)
        self.assertEqual(d["items"][0]["flow_type"], "ai_recognize")

        resp = await self.api("GET", "/api/admin/tasks?limit=2&offset=2")
        d = resp.json()["data"]
        self.assertEqual((d["total"], len(d["items"]), d["limit"]), (4, 2, 2))

        resp = await self.api("GET", "/api/admin/tasks?limit=9999")
        self.assertEqual(resp.json()["data"]["limit"], 200)

    async def test_created_range_picks_whole_local_days(self) -> None:
        """起止日期筛的是「本地日历日」：右开，所以「止」那一天含当天最后一秒。

        库里那一列是 UTC naive，页面选的是日历上的两天 —— 这两者之间必须换算一次，
        换算错一格的方向是「查出来少一天」，在页面上看着像「那天没跑过」，最难发现。
        所以这里钉三件事：整天含进来、边界归谁、回显的那两条边和筛出来的行是同一份口径。
        """
        stamps = {
            "d1-last": task_db.when_to_utc("2026-10-01T23:59:59"),
            "d2-first": task_db.when_to_utc("2026-10-02T00:00:00"),
            "d2-last": task_db.when_to_utc("2026-10-02T23:59:59"),
        }
        from common.task_db import FlowTaskRow

        for biz_key, when in stamps.items():
            row, created = await task_repo.submit("badge_qc", biz_key=biz_key)
            self.assertTrue(created)
            # 走 ORM 而不是裸 UPDATE：SQLite 那一列是字符串存的，裸绑 datetime 会写成
            # 「2026-10-01 16:00:00」（不带微秒），和查询侧带微秒的格式做字符串比较时
            # 「整边界那一行」会被判成更小 —— 只有正好压在边界上的用例会踩到。
            async with task_db.session() as s:
                target = await s.get(FlowTaskRow, row.task_id)
                target.created_at = when
                await s.commit()

        async def total(qs: str) -> int:
            resp = await self.api("GET", f"/api/admin/tasks?{qs}")
            self.assertTrue(resp.json()["ok"], resp.text)
            return resp.json()["data"]["total"]

        self.assertEqual(await total("created_from=2026-10-01&created_to=2026-10-01"), 1)
        self.assertEqual(await total("created_to=2026-10-01"), 1)       # 只给止：更早的全算进来
        self.assertEqual(await total("created_from=2026-10-02"), 2)     # 只给起：那天起往后
        self.assertEqual(await total("created_from=2026-10-01&created_to=2026-10-02"), 3)
        self.assertEqual(await total("created_from=2026-10-03"), 0)

        # 回显的就是查询实际用的那两条 UTC 边（和上面的换算同一入口，不是页面自己猜的）
        resp = await self.api("GET", "/api/admin/tasks?created_from=2026-10-02&created_to=2026-10-02")
        rng = resp.json()["data"]["range"]
        self.assertEqual(rng["created_from"],
                         task_db.when_to_utc("2026-10-02").isoformat(timespec="seconds") + "Z")
        self.assertEqual(rng["created_to"],
                         task_db.when_to_utc("2026-10-02", end=True).isoformat(timespec="seconds") + "Z")
        self.assertEqual(rng["service_offset_minutes"], task_db.service_offset_minutes())

        resp = await self.api("GET", "/api/admin/tasks?created_from=2026-10-05&created_to=2026-10-02")
        self.assertFalse(resp.json()["ok"])
        self.assertIn("反了", resp.json()["error"])
        resp = await self.api("GET", "/api/admin/tasks?created_from=2026/10/02")
        self.assertFalse(resp.json()["ok"])
        self.assertIn("格式", resp.json()["error"])

    async def test_replay_callback(self) -> None:
        task_id = await self.drive(
            "cb-1", callback_url="http://127.0.0.1:9/receive")
        token = await self.bootstrapped()

        resp = await self.api("POST", f"/api/admin/tasks/{task_id}/replay_callback")
        self.assertEqual(resp.status_code, 401, "重投是写操作")

        resp = await self.api("POST", f"/api/admin/tasks/{task_id}/replay_callback",
                              token=token)
        self.assertTrue(resp.json()["ok"], resp.text)
        again = await task_repo.get(task_id)
        self.assertEqual(again.callback_status, task_repo.CALLBACK_PENDING)

        running, _ = await task_repo.submit(
            "badge_qc", biz_key="cb-2", callback_url="http://127.0.0.1:9/other")
        resp = await self.api("POST", f"/api/admin/tasks/{running.task_id}/replay_callback",
                              token=token)
        self.assertFalse(resp.json()["ok"])
        self.assertIn("终态", resp.json()["error"])

        resp = await self.api("POST", "/api/admin/tasks/nope/replay_callback", token=token)
        self.assertEqual(resp.status_code, 404)

    async def test_cleanup_plan_then_apply(self) -> None:
        old = utcnow() - timedelta(days=400)
        stale = await self.drive("stale-1")
        fresh = await self.drive("fresh-1")
        await self.seed_step(stale, created_at=old)
        fresh_body = await self.seed_step(fresh)

        # 只把老任务这一条推到 400 天前。注意终态窗口看的是 finished_at
        # （「跑完多久了」），不是 created_at —— 一个跑了 3 天的任务不该按提交时间被删。
        from sqlalchemy import text

        async with task_db.session() as s:
            await s.execute(text("UPDATE flow_tasks SET created_at=:t, updated_at=:t, "
                                 "finished_at=:t WHERE task_id=:i"), {"t": old, "i": stale})
            await s.execute(text("UPDATE flow_task_events SET created_at=:t "
                                 "WHERE task_id=:i"), {"t": old, "i": stale})
            await s.commit()
        self.assertGreater(await task_repo.max_event_id(stale), 0,
                           "跑过的任务要有事件，不然这测的是空表")

        token = await self.bootstrapped()
        plan = (await self.api("GET", "/api/admin/cleanup/plan")).json()["data"]
        self.assertEqual(plan["tasks"], 1, "只有 stale 落在 30 天窗口外")
        self.assertGreaterEqual(plan["events_rows"], 1)
        self.assertEqual(plan["steps_rows"], 1, "正文窗口 7 天：只有 stale 那步该被清")
        self.assertGreater(plan["steps_stored_bytes"], 0)
        self.assertGreater(plan["freed_bytes_est"], 0)

        resp = await self.api("POST", "/api/admin/cleanup", token=token,
                              json_body={"dry_run": True})
        self.assertTrue(resp.json()["data"]["dry_run"])
        self.assertIsNotNone(await task_repo.get(stale), "dry_run 不该删东西")

        resp = await self.api("POST", "/api/admin/cleanup", token=token,
                              json_body={"dry_run": False})
        data = resp.json()["data"]
        self.assertEqual(data["deleted"]["tasks"], 1)
        self.assertIsNone(await task_repo.get(stale))
        self.assertIsNotNone(await task_repo.get(fresh))
        self.assertEqual(await task_repo.max_event_id(stale), 0,
                         "任务删了，事件要跟着删干净")
        self.assertGreater(await task_repo.max_event_id(fresh), 0,
                           "新任务的事件不能跟着老任务一起被删")
        self.assertEqual(await task_repo.step_full(fresh, "asr"), fresh_body,
                         "新任务的步骤正文要留下")
        self.assertEqual((await retention.plan())["events_rows"], 0)
        self.assertLess(data["after"]["tasks"], data["before"]["tasks"])

    async def test_cleanup_needs_token(self) -> None:
        resp = await self.api("POST", "/api/admin/cleanup", json_body={"dry_run": True})
        self.assertEqual(resp.status_code, 401)

    # ================================================================== 单条删除
    async def test_delete_a_terminal_task_takes_its_body_and_events(self) -> None:
        """点名删一条：主表、步骤正文、事件行一起走，返回体把删了几行说清楚。

        「数据可删除」在 P1 里是一条权利（个人行使删除权、宏视误推了一条测试设备号、
        某条抓图后来证明是内部演练），三种要的都是「就这一条没有」。所以断言不止
        ``get() is None``：孤儿步骤行和孤儿事件行都算没删干净 —— 三张表之间没有外键，
        漏一张就是库里永远留着的一份正文，而下一次窗口清理按 ``task_id`` 已经找不到它了。
        """
        fid = await self.drive("del-1")
        await self.seed_step(fid)
        events = await task_repo.max_event_id(fid)
        self.assertGreater(events, 0, "跑过的任务要有事件，不然这测的是空表")

        token = await self.bootstrapped()
        resp = await self.api("DELETE", f"/api/admin/tasks/{fid}", token=token)
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()["data"]
        self.assertTrue(data["ok"])
        self.assertEqual(data["task"], 1)
        self.assertEqual(data["steps"], 1)
        self.assertEqual(data["events"], events)
        self.assertIn("token 记账", data["note"], "账跟着行一起消失，这件事要在返回体里说明白")

        self.assertIsNone(await task_repo.get(fid))
        self.assertEqual(await task_repo.step_summaries(fid), [], "正文不能留成孤儿行")
        self.assertEqual(await task_repo.max_event_id(fid), 0, "事件行也不能留")
        self.assertEqual((await self.api("GET", f"/api/admin/tasks?keyword={fid}"))
                         .json()["data"]["total"], 0, "后台列表里不该再看得见")
        self.assertEqual((await self.api("GET", f"/api/ai/tasks/{fid}")).status_code, 404,
                         "门户侧查询同样 404，和「这个 ID 不存在」同一个答案")

    async def test_delete_refuses_every_state_that_is_still_alive(self) -> None:
        """pending/running/awaiting 都不删：删掉等于让这条报警无声消失。

        宏视按「没回调就是还在跑」等着，而我方连「跑过」的凭据都没了 —— 比留一条失败记录
        更糟。所以这一句要指的是出路（先取消，落成 canceled 之后就是终态、能删），
        不是干巴巴一句「不允许」。
        """
        token = await self.bootstrapped()
        # 两条各停在一种活动态：priority 默认 100 的那条不会被认领，抢活只认领 1 的那条
        # （``claim_next`` 按 (priority, created_at) 升序），所以两条能同时留着。
        pending, _ = await task_repo.submit("badge_qc", biz_key="del-pending")
        live, _ = await task_repo.submit("badge_qc", biz_key="del-running", priority=1)
        claimed = await task_repo.claim_next("node-a", 60)
        self.assertIsNotNone(claimed, "抢不到活就测不到 running")
        self.assertEqual(claimed.task_id, live.task_id)
        await task_repo.finish_awaiting(claimed.task_id, "node-a", step="step-2", index=1)

        for fid, want in ((pending.task_id, "pending"), (claimed.task_id, "awaiting")):
            with self.subTest(state=want):
                body = (await self.api("DELETE", f"/api/admin/tasks/{fid}",
                                       token=token)).json()
                self.assertFalse(body["ok"])
                self.assertIn(want, body["error"], "要说清是哪一种活动状态")
                self.assertIn("取消", body["error"])
                self.assertIsNotNone(await task_repo.get(fid), f"{want} 的行不该被删掉")

    async def test_both_entries_use_the_same_terminal_rule(self) -> None:
        """两个入口对同一条任务必须给同一个答案，否则页面和运维对不上账。"""
        fid = await self.drive("del-await", outcome="awaiting")
        self.assertEqual((await retention.plan())["tasks"], 0, "窗口清理不碰 awaiting")
        token = await self.bootstrapped()
        self.assertFalse((await self.api("DELETE", f"/api/admin/tasks/{fid}",
                                         token=token)).json()["ok"],
                         "单条删除也不能碰 awaiting")

    async def test_delete_needs_the_admin_token(self) -> None:
        fid = await self.drive("del-noauth")
        for kw in ({}, {"token": "forged"}):
            resp = await self.api("DELETE", f"/api/admin/tasks/{fid}", **kw)
            self.assertEqual(resp.status_code, 401,
                             "没登录也能删，等于把删除权挂在 API Key 上 —— 那把钥匙在前端产物里翻得到")
        self.assertIsNotNone(await task_repo.get(fid))

    async def test_delete_an_unknown_task_is_404(self) -> None:
        token = await self.bootstrapped()
        resp = await self.api("DELETE", "/api/admin/tasks/00000000deadbeef", token=token)
        self.assertEqual(resp.status_code, 404)

    async def test_deleting_a_task_takes_its_usage_row_with_it(self) -> None:
        """账是主表列：删一条就是这一条的钱从 SUM 里消失，别人一分不少。

        这一条不是「顺手加的」：``usage_*`` 四格和 ``callback_*`` 六格都挂在主表行上，
        没有单独的账本表可留着 —— 所以删除权落到库里必然删掉一段账。页面上要能看见这个
        后果，不然「用量怎么少了 3 次调用」只能靠猜。
        """
        from sqlalchemy import func, select

        from common.task_db import FlowTaskRow

        keep = await self.drive("del-keep")
        gone = await self.drive("del-gone")
        async with task_db.session() as s:
            for tid in (keep, gone):
                row = await s.get(FlowTaskRow, tid)
                row.usage_prompt_tokens, row.usage_completion_tokens = 1000, 200
                row.usage_calls = 3
            await s.commit()

        token = await self.bootstrapped()
        await self.api("DELETE", f"/api/admin/tasks/{gone}", token=token)
        async with task_db.session() as s:
            sums = (await s.execute(select(func.sum(FlowTaskRow.usage_prompt_tokens),
                                            func.sum(FlowTaskRow.usage_calls)))).one()
        self.assertEqual((sums[0], sums[1]), (1000, 3), "只剩 keep 那一条的账")
        self.assertIsNotNone(await task_repo.get(keep))

    async def test_overview_reports_without_starting_runtime(self) -> None:
        await self.drive("ov-1", outcome="awaiting")
        data = (await self.api("GET", "/api/admin/overview")).json()["data"]
        self.assertEqual(data["task_counts"].get("awaiting"), 1)
        self.assertEqual(data["awaiting_sample"][0]["suspend_step"], "step-2")
        self.assertIsNone(data["runtime"], "FLOW_RUNTIME=off 时不该假装有池")
        self.assertIn("windows", data["retention"])
        self.assertIn("tasks", data["storage"])

    async def test_health_exposes_sources_and_masks_db_url(self) -> None:
        data = (await self.api("GET", "/api/admin/health")).json()["data"]
        self.assertEqual(set(data["settings_source"]), set(settings.SPEC))
        self.assertEqual(data["dialect"], "sqlite")
        self.assertNotIn(API_KEY, str(data))
        # sqlite 路径本来就没有密码可抹；带凭证的 URL 必须只留用户名
        masked = task_db._masked_url(
            "mysql+aiomysql://demo:SuperSecret@rm-x.mysql.rds.aliyuncs.com:3306/db")
        self.assertEqual(masked,
                         "mysql+aiomysql://demo:***@rm-x.mysql.rds.aliyuncs.com:3306/db")

    def test_aiomysql_bytes_escape_shim(self) -> None:
        """bytes 绑定参数在 aiomysql 0.3.2 + PyMySQL 1.2.x 上是坏的，建库前要补好。

        不补的现场是「流程第一步只发了一个 start 事件就没下文」，看着像业务坏了；
        真原因是 PyMySQL 把 ``escape_bytes_prefixed`` 换成了字符串常量，而 aiomysql
        遇到 bytes 参数还在调用它。这里不依赖本机装的是哪一版驱动：先把名字改回
        坏的样子，再验补丁之后能把 bytes 转成 MySQL 认的 ``_binary X'<hex>'``。
        """
        try:
            import aiomysql.connection as amc
        except ImportError:
            self.skipTest("没装 aiomysql（这台机器只用 SQLite）")
        original = amc.escape_bytes_prefixed
        try:
            amc.escape_bytes_prefixed = "DO NOT IMPORT THIS!!!"
            self.assertTrue(task_db._patch_aiomysql_bytes_escape(), "坏样子该触发补丁")
            self.assertTrue(callable(amc.escape_bytes_prefixed))
            self.assertEqual(amc.escape_bytes_prefixed(b"\x01\x02"), "_binary X'0102'")
            self.assertFalse(task_db._patch_aiomysql_bytes_escape(), "已经好了不该再补一次")
        finally:
            amc.escape_bytes_prefixed = original

    async def test_health_reports_which_code_it_loaded(self) -> None:
        """Windows 上入口不开 reload：改了 .py 不重启，服务里还是旧那一版。

        以前只有等某个接口 404 才发现对不上，而那条红看着像代码坏了。指纹一进一出，
        探针一比就知道差在哪一块，于是「重启一下」从口头约定变成当场能说的话。
        """
        data = (await self.api("GET", "/api/admin/health")).json()["data"]
        code = data["code"]
        self.assertEqual(code["stamp"], code_stamp.compute()["stamp"],
                         "同一份仓库两次算必须得同一个值")
        self.assertEqual(set(code["parts"]), {"main.py", "api", "common", "flows"})
        self.assertGreater(code["files"], 40)
        self.assertRegex(code["loaded_at"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

    def test_fingerprint_follows_content_not_mtime(self) -> None:
        """指纹要认「内容变了」，不认「被碰过」，也不把改了不用重启的东西算进来。"""
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "api").mkdir()
            (root / "flows").mkdir()
            (root / "tests").mkdir()
            (root / "tmp").mkdir()
            (root / "main.py").write_text("a = 1\n", encoding="utf-8")
            (root / "api" / "x.py").write_text("x = 1\n", encoding="utf-8")
            (root / "tests" / "t.py").write_text("t = 1\n", encoding="utf-8")
            (root / "tmp" / "s.py").write_text("s = 1\n", encoding="utf-8")
            (root / "flows" / "__pycache__").mkdir()
            (root / "flows" / "__pycache__" / "stale.py").write_text("o = 1\n",
                                                                    encoding="utf-8")

            first = code_stamp.compute(root)
            self.assertEqual(first["files"], 2,
                             "只有入口 + api/ 算进指纹：tests/、tmp/、__pycache__ 都该跳过")

            (root / "api" / "x.py").touch()      # git checkout / 编辑器原地保存都会碰 mtime
            self.assertEqual(code_stamp.compute(root)["stamp"], first["stamp"])

            (root / "api" / "x.py").write_text("x = 2\n", encoding="utf-8")
            second = code_stamp.compute(root)
            self.assertNotEqual(second["stamp"], first["stamp"])
            self.assertNotEqual(second["parts"]["api"], first["parts"]["api"])
            self.assertEqual(second["parts"]["main.py"], first["parts"]["main.py"],
                             "旧在哪一块要能单独说清，不然只有一句「不一致」")
            self.assertEqual(second["files"], first["files"])

    async def test_ints_override_is_hot(self) -> None:
        await settings.set_many({"FLOW_RETRY_BACKOFF": "5, 10,15"})
        self.assertEqual(settings.get_ints("FLOW_RETRY_BACKOFF"), (5, 10, 15))
        self.assertEqual(task_repo.retry_delay(1), 5)   # attempt 从 1 开始
        self.assertEqual(task_repo.retry_delay(2), 10)
        self.assertEqual(task_repo.retry_delay(9), 15)  # 超出表长用最后一档
        await settings.reset(["FLOW_RETRY_BACKOFF"])
        self.assertEqual(settings.get_ints("FLOW_RETRY_BACKOFF"),
                         (30, 120, 600, 1800, 7200))


class LoginGateTest(IsolatedAsyncioTestCase):
    """登录那道门：连错要被限，匿名不许读出口令配置状态。

    渗透报告第 9 条的「77 次尝试零惩罚」和第 10 条「/api/admin/session 无条件回答
    口令设过没有」都在这一套里钉住。限流按来源 IP 计（ASGITransport 下来源固定是
    testserver），所以每条用例开头都要把账清一遍，别互相污染。
    """

    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="login_gate_")
        db_path = os.path.join(self.tmpdir, "gate.db").replace("\\", "/")
        self._saved = {k: os.environ.get(k) for k in ("FLOW_DB_URL", "API_KEY", "FLOW_RUNTIME")}
        os.environ["FLOW_DB_URL"] = f"sqlite+aiosqlite:///{db_path}"
        os.environ["API_KEY"] = API_KEY
        os.environ["FLOW_RUNTIME"] = "off"
        await task_db.init_db()
        await settings.load(force=True)
        gate.reset()
        self.app = _build_app()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://svc",
            headers={"X-API-Key": API_KEY}, timeout=10)

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        for key, saved in self._saved.items():
            if saved is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = saved
        await task_db.dispose_db()
        settings.invalidate()
        admin_sessions.forget()
        gate.reset()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def _set_passcode(self, value: str) -> None:
        r = await self.client.post("/api/admin/passcode", json={"old": None, "new": value})
        self.assertTrue(r.json()["ok"], r.text)

    async def test_repeated_failures_get_locked_out(self) -> None:
        await self._set_passcode("right-123456")
        codes = []
        for i in range(gate.FAIL_LIMIT):
            r = await self.client.post("/api/admin/login", json={"passcode": f"nope-{i}"})
            codes.append(r.status_code)
        self.assertEqual(codes, [401] * gate.FAIL_LIMIT, "锁之前每次都该是 401")

        r = await self.client.post("/api/admin/login", json={"passcode": "right-123456"})
        self.assertEqual(r.status_code, 429, r.text)
        self.assertIn("Retry-After", r.headers, "要说清是暂时的、等多久")
        self.assertLessEqual(int(r.headers["Retry-After"]), gate.LOCK_SECS)

    async def test_a_success_clears_the_counter(self) -> None:
        await self._set_passcode("right-123456")
        for i in range(gate.FAIL_LIMIT - 1):
            await self.client.post("/api/admin/login", json={"passcode": f"nope-{i}"})
        ok = await self.client.post("/api/admin/login", json={"passcode": "right-123456"})
        self.assertTrue(ok.json()["ok"], "差一次就锁，中间登成过一次就该清零")
        again = await self.client.post("/api/admin/login", json={"passcode": "wrong-again"})
        self.assertEqual(again.status_code, 401, "清零后不该接着把下一轮直接判锁")

    async def test_anonymous_cannot_read_passcode_state(self) -> None:
        """没带钥匙也没会话时，只看得到自己没登进来，看不到「口令设过没有」。"""
        await self._set_passcode("right-123456")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://svc",
            timeout=10) as anon:
            body = (await anon.get("/api/admin/session")).json()["data"]
        self.assertIsNone(body["passcode_set"], "匿名不许回布尔，回 null")
        self.assertFalse(body["logged_in"], "logged_in 照旧给 —— 那是调用方自己的状态")

        keyed = (await self.client.get("/api/admin/session")).json()["data"]
        self.assertTrue(keyed["passcode_set"], "带对钥匙的部署侧探针要能读到真值")


class PasscodeFromEnvTest(IsolatedAsyncioTestCase):
    """.env 里的引导口令必须在新库上真的种下去。

    这台机器上踩到的形状：宏视那台是全新库，``.env`` 明明写了 ``ADMIN_PASSCODE``，
    打开后台却仍是「首次使用」那一屏 —— 因为 ``settings.ensure_passcode()`` 写好了
    却没人调用。现在由 ``runtime.start_runtime()`` 在 ``settings.load`` 之后调它，
    两条规矩要钉住：库里没有口令时种下并让 ``passcode_set`` 变 true；
    库里已有口令时 env 一概不动（改了 ``.env`` 不该把已设过的口令顶掉）。
    """

    BOOT = "引导串-abc-1119"

    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="passcode_env_")
        db_path = os.path.join(self.tmpdir, "pc.db").replace("\\", "/")
        self._saved = {k: os.environ.get(k)
                       for k in ("FLOW_DB_URL", "API_KEY", "FLOW_RUNTIME", "ADMIN_PASSCODE")}
        os.environ["FLOW_DB_URL"] = f"sqlite+aiosqlite:///{db_path}"
        os.environ["API_KEY"] = API_KEY
        os.environ["FLOW_RUNTIME"] = "off"       # 引导口令和跑不跑 worker 无关
        os.environ["ADMIN_PASSCODE"] = self.BOOT
        await task_db.init_db()
        await settings.load(force=True)
        self.app = _build_app()

    async def asyncTearDown(self) -> None:
        for key, saved in self._saved.items():
            if saved is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = saved
        await task_db.dispose_db()
        settings.invalidate()
        admin_sessions.forget()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def _session_flag(self) -> bool:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://svc",
            headers={"X-API-Key": API_KEY}, timeout=10,
        ) as one:
            r = await one.get("/api/admin/session")
        return bool((r.json().get("data") or {}).get("passcode_set"))

    async def test_env_bootstraps_a_fresh_database(self) -> None:
        from common import runtime

        self.assertFalse(settings.passcode_hash(), "这套临时库本来就该没口令")
        self.assertFalse(await self._session_flag())

        await runtime.start_runtime()            # 幂等；off 模式也要走完引导

        self.assertTrue(settings.passcode_hash(), "start_runtime 没把 env 引导口令种进库")
        self.assertTrue(await self._session_flag(), "登录页该摆「后台口令」而不是「首次使用」")
        # 种下去的是哈希，且那串原文真能登进来
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://svc",
            headers={"X-API-Key": API_KEY}, timeout=10,
        ) as one:
            r = await one.post("/api/admin/login", json={"passcode": self.BOOT})
            self.assertTrue(r.json().get("ok"), r.text[:120])
            wrong = await one.post("/api/admin/login", json={"passcode": self.BOOT + "x"})
            self.assertFalse(wrong.json().get("ok"))

    async def test_existing_passcode_is_not_overridden_by_env(self) -> None:
        from common import runtime

        await runtime.start_runtime()
        first = settings.passcode_hash()
        self.assertTrue(first)

        os.environ["ADMIN_PASSCODE"] = "另一串-1119"
        settings.invalidate()
        await settings.load(force=True)
        await runtime.start_runtime()

        self.assertEqual(settings.passcode_hash(), first, "env 改动把已设过的口令顶掉了")
        # 旧口令仍然登得进、新写进 env 的那串登不进 —— 这就是「以库里那份为准」
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://svc",
            headers={"X-API-Key": API_KEY}, timeout=10,
        ) as one:
            self.assertTrue((await one.post("/api/admin/login",
                                            json={"passcode": self.BOOT})).json().get("ok"))
            self.assertFalse((await one.post("/api/admin/login",
                                             json={"passcode": "另一串-1119"})).json().get("ok"))


class TenantAdminRoleTest(IsolatedAsyncioTestCase):
    """两种身份登进来，看到的接口边界不一样：租户管理员只是一家、且只读。

    钉的是服务端那层，不是前端菜单：直接 curl 这些路径也必须 403。
    """

    SUPER = "super-role-1119"
    TENANT = "tenant-role-1119"

    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="role_admin_")
        db_path = os.path.join(self.tmpdir, "role.db").replace("\\", "/")
        self._saved = {k: os.environ.get(k) for k in
                       ("FLOW_DB_URL", "API_KEY", "FLOW_RUNTIME", "ADMIN_PASSCODE")}
        os.environ["FLOW_DB_URL"] = f"sqlite+aiosqlite:///{db_path}"
        os.environ["API_KEY"] = API_KEY
        os.environ["FLOW_RUNTIME"] = "off"
        await task_db.init_db()
        await settings.set_passcode(self.SUPER)
        self.app = _build_app()
        # 每次登录用一次性客户端：cookie 罐会把最后一次登录的会话带到后面所有请求上，
        # 那样「超管带着租户会话」测出来的 403 会被读成「超管也没权限」。
        self.tokens = {}

    async def asyncTearDown(self) -> None:
        for key, saved in self._saved.items():
            if saved is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = saved
        await task_db.dispose_db()
        settings.invalidate()
        admin_sessions.forget()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def _login(self, body: dict) -> str:
        transport = httpx.ASGITransport(app=self.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://svc",
                                     headers={"X-API-Key": API_KEY}, timeout=10) as one:
            r = await one.post("/api/admin/login", json=body)
            self.assertTrue(r.json().get("ok"), r.text[:160])
            return r.json()["data"]["token"]

    async def _client(self):
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://svc",
            headers={"X-API-Key": API_KEY}, timeout=15)

    async def _make_tenant(self) -> str:
        from common import admin_accounts, tenants

        info, _ = await tenants.create("南网测试租户")
        await admin_accounts.set_passcode(info["tenant_id"], self.TENANT)
        return info["tenant_id"]

    async def test_login_by_username_without_tenant_id(self) -> None:
        """登录名登录：不用填 tn_xxx，也不用填公司名。"""
        from common import admin_accounts

        tid = await self._make_tenant()
        await admin_accounts.set_passcode(tid, "login-name-1119", username="nanwang-ops")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://svc",
            headers={"X-API-Key": API_KEY}, timeout=15) as c:
            r = await c.post("/api/admin/login",
                             json={"passcode": "login-name-1119", "username": "nanwang-ops"})
            self.assertTrue(r.json().get("ok"), r.text[:160])
            d = r.json()["data"]
            self.assertEqual(d["role"], "tenant")
            self.assertEqual(d["tenant_id"], tid)
            self.assertEqual(d["username"], "nanwang-ops")
            # 口令错 → 与「登录名不存在」同一句话：不能让人拿这个口枚举哪些登录名存在
            wrong = await c.post("/api/admin/login",
                                 json={"passcode": "nope", "username": "nanwang-ops"})
            ghost = await c.post("/api/admin/login",
                                 json={"passcode": "nope", "username": "no-such-name"})
            self.assertEqual(wrong.status_code, 401)
            self.assertEqual(ghost.status_code, 401)
            self.assertEqual(wrong.json()["detail"], ghost.json()["detail"])

    async def test_username_is_unique_across_tenants(self) -> None:
        """两个租户抢同一个登录名要当场拒 —— 抢成功就是「登进甲家读到乙家」。"""
        from common import admin_accounts

        a = await self._make_tenant()
        b_info, _ = await tenants.create("第二家")
        await admin_accounts.set_passcode(a, "shared-pass-1", username="ops-shared")
        try:
            await admin_accounts.set_passcode(b_info["tenant_id"], "shared-pass-2",
                                              username="ops-shared")
            self.fail("同名登录名不该被两家接受")
        except admin_accounts.AccountError as exc:
            self.assertIn("已经属于另一家租户", str(exc))
        # 重置口令不传 username 时，原来的登录名不能被抹掉
        view = await admin_accounts.set_passcode(a, "shared-pass-9")
        self.assertEqual(view["username"], "ops-shared")

    async def test_two_identities_and_scoped_lists(self) -> None:
        from common import task_repo

        tid = await self._make_tenant()
        await task_repo.submit("tag_extract", input={"text": "x"},
                               biz_key="tag_extract:k1", tenant_id=tid)
        # 别家的一条（无归属=后台跑的）：租户管理员拿它的 flow_id 读 trace 必须被拦。
        # biz_key 必须按看板那套 ``{流程}:{flow_id}`` 拼，否则查不到行、测不到判定。
        await task_repo.submit("alarm_config", input={"text": "y"},
                               biz_key="alarm_config:TC-OTHER-TENANT", tenant_id="tn_other")
        sup = await self._login({"passcode": self.SUPER})
        ten = await self._login({"passcode": self.TENANT, "tenant": tid})
        # 按名称登和按 ID 登必须是同一个身份，否则「记住公司名」这条路会登进另一个会话
        by_name = await self._login({"passcode": self.TENANT, "tenant": "南网测试租户"}); del by_name
        async with await self._client() as c:
            hs = {"X-Admin-Token": sup}
            ht = {"X-Admin-Token": ten}
            self.assertEqual((await c.get("/api/admin/session", headers=ht)).json()["data"]["role"], "tenant")
            self.assertEqual((await c.get("/api/admin/session", headers=hs)).json()["data"]["role"], "admin")
            for path in ("/api/admin/settings", "/api/admin/tenants", "/api/admin/models",
                         "/api/admin/health", "/api/admin/cleanup/plan", "/api/admin/sessions",
                         "/api/flow/config/nodes?type=tag_extract", "/api/flow/dag?type=tag_extract"):
                self.assertEqual((await c.get(path, headers=hs)).status_code, 200, path)
                self.assertEqual((await c.get(path, headers=ht)).status_code, 403, path)
            # 流程清单：超管全量，租户只有跑过的那一条
            n_sup = len((await c.get("/api/flow/list", headers=hs)).json()["data"])
            rows = (await c.get("/api/flow/list", headers=ht)).json()["data"]
            self.assertEqual([f["key"] for f in rows], ["tag_extract"])
            self.assertGreater(n_sup, len(rows))
            # 任务列表：传什么都不算，服务端按会话覆盖
            t1 = (await c.get("/api/admin/tasks", headers=ht)).json()["data"]
            t2 = (await c.get("/api/admin/tasks?tenant=unassigned", headers=ht)).json()["data"]
            self.assertEqual(t1["total"], 1)
            self.assertEqual(t2["total"], 1, "tenant 参数不许由调用方决定")
            # 概览：租户口径没有整台机器的存储与保留窗口数字
            ov = (await c.get("/api/admin/overview", headers=ht)).json()["data"]
            self.assertEqual(ov["scope"], "tenant")
            self.assertIsNone(ov["storage"])
            self.assertIsNone(ov["retention"])
            ovs = (await c.get("/api/admin/overview", headers=hs)).json()["data"]
            self.assertEqual(ovs["scope"], "all")
            self.assertIsNotNone(ovs["storage"])
            # 编排台那些口对租户会话一律 403，但**纯钥匙调用照旧**（脚本与自动化不许被改坏）
            for editor in ("/api/flow/dag?type=tag_extract",
                           "/api/flow/config/nodes?type=tag_extract",
                           "/api/flow/config/params?type=tag_extract",
                           "/api/flow/symbols?type=tag_extract"):
                self.assertEqual((await c.get(editor, headers=ht)).status_code, 403, editor)
            plain = await c.get("/api/flow/dag?type=tag_extract")   # 只有 X-API-Key，无会话
            self.assertEqual(plain.status_code, 200, plain.text[:120])

            # 运行时口：trace 按归属收 —— 别家 flow_id 读不到，自己家的能读
            other = await c.get("/api/flow/trace?type=alarm_config&flow_id=TC-OTHER-TENANT",
                                headers=ht)
            self.assertTrue(other.json()["ok"] is False or other.status_code == 403,
                            other.text[:120])
            mine = await c.get("/api/flow/trace?type=tag_extract&flow_id=k1", headers=ht)
            self.assertTrue(mine.json().get("ok"), mine.text[:120])

            # 写操作：删除与重投是超管面
            self.assertEqual((await c.delete("/api/admin/tasks/x", headers=ht)).status_code, 403)
            self.assertEqual((await c.post("/api/admin/tasks/x/replay_callback", headers=ht)).status_code, 403)
            self.assertEqual((await c.put("/api/admin/settings", json={"values": {"API_KEY": "z"}},
                                          headers=ht)).status_code, 403)

if __name__ == "__main__":
    unittest.main(verbosity=2)
