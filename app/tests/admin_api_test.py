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
from common import admin_accounts, admin_sessions, code_stamp, result_refs, retention, settings, task_db, task_repo, tenants, worker  # noqa: E402
from common.task_db import utcnow  # noqa: E402

API_KEY = "***"
PASSCODE = "admin-1234"
#: 第一个超管叫什么：``admin_accounts.bootstrap_admin_name()`` 没配 env 时给 ``admin``。
#: 登录名必填之后，每条「拿口令换会话」的用例都要连它一起写，否则只是 422。
ADMIN_USER = "admin"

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
        # 登录失败按来源 IP 记账（进程内），这套里几条「故意登错」的用例不清零的话，
        # 同一进程里后面的用例会在毫不知情的情况下撞上 429。
        gate.reset()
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
            settings.validate("ADMIN_PASSCODE", "123456")     # 已不是配置项：写它=未知项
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
        # 还没有超管账号时，登录这一格不认任何密码（也不说「为什么」：那是一扇枚举口）
        resp = await self.api("GET", "/api/admin/session")
        self.assertFalse(resp.json()["data"]["passcode_set"])
        resp = await self.api("POST", "/api/admin/login",
                              json_body={"username": ADMIN_USER, "passcode": "whatever"})
        self.assertEqual(resp.status_code, 401, resp.text)
        # 登录名必填：只剩口令那一格的旧写法不再被接受，界面也没有那一格
        resp = await self.api("POST", "/api/admin/login", json_body={"passcode": "whatever"})
        self.assertEqual(resp.status_code, 422, "缺 username 就该当场拒，不进门再猜")

        token = await self.bootstrapped()
        resp = await self.api("GET", "/api/admin/session")
        self.assertTrue(resp.json()["data"]["passcode_set"])

        resp = await self.api("POST", "/api/admin/login",
                              json_body={"username": ADMIN_USER, "passcode": "wrong-pass"})
        self.assertEqual(resp.status_code, 401)
        resp = await self.api("POST", "/api/admin/login",
                              json_body={"username": ADMIN_USER, "passcode": PASSCODE})
        self.assertTrue(resp.json()["ok"], resp.text)
        self.assertTrue(resp.json()["data"]["token"])
        # 登进来的那个人落在会话行上（一家多个账号之后「谁登着」要能指到人）
        self.assertEqual(resp.json()["data"]["username"], ADMIN_USER)
        self.assertEqual(resp.json()["data"]["role"], "admin")

        # 库里只有哈希，明文密码不能以任何形式出现在响应里
        body = resp.text
        self.assertNotIn(PASSCODE, body)
        acct = await admin_accounts.lookup_for_login(ADMIN_USER)
        self.assertIn("pbkdf2$", acct["passcode_hash"])
        # 超管口令不再留在 flow_settings 那一格：迁移/引导之后只有账号表这一份真相
        self.assertNotIn("ADMIN_PASSCODE", settings.current_overrides())
        # 会话号是新前缀（旧的是 admin.<exp>.<HMAC> 无状态串，已经删掉了），
        # 浏览器拿的是 HttpOnly cookie，脚本用的是这里回的一次性明文。
        self.assertTrue(token.startswith("as_"), token)
        again = resp.json()["data"]["token"]
        self.assertEqual(resp.cookies.get(admin_sessions.COOKIE_NAME), again)

    async def test_login_name_is_case_insensitive(self) -> None:
        """登录名在人脑子里不区分大小写：``Admin`` 和 ``admin`` 是同一个账号。"""
        await self.bootstrapped()
        for typed in ("ADMIN", "Admin", "  admin  "):
            resp = await self.api("POST", "/api/admin/login",
                                  json_body={"username": typed, "passcode": PASSCODE})
            self.assertTrue(resp.json()["ok"], f"{typed!r}: {resp.text[:120]}")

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
        """换密码 = 换钥匙：同一个人的其余设备当场失效，别人（别家、别的超管）不受影响。"""
        await self.bootstrapped()
        acct = await admin_accounts.get_by_username(ADMIN_USER)
        bystander = "as-still-on-old-passcode"
        # 「同一账号的另一台设备」要带 account_id：真人登录那一次就是这么落的行
        await admin_sessions.create(bystander, role="admin", username=ADMIN_USER,
                                    account_id=acct["account_id"])
        # 另一个超管账号的会话：改张三的密码不该把李四踢下线
        other_acc = await admin_accounts.create("ops-other-1121", "other-1234",
                                                role=admin_accounts.ROLE_ADMIN)
        other_box = "as-another-admin"
        await admin_sessions.create(other_box, role="admin",
                                    username=other_acc["username"],
                                    account_id=other_acc["account_id"])
        # 用「已登录」这条路改密码，且不带上别人手里那把旧钥匙
        resp = await self.api("POST", "/api/admin/passcode", token=self.token,
                              json_body={"new": "second-4567"})
        self.assertTrue(resp.json()["ok"], resp.text)
        self.assertGreaterEqual(resp.json()["data"]["revoked_others"], 1)

        # 旧会话在换过密码之后还能用 = 这条改动没起作用
        resp = await self.api("GET", "/api/admin/sessions", token=bystander)
        self.assertEqual(resp.status_code, 401, resp.text)
        resp = await self.api("GET", "/api/admin/sessions", token=other_box)
        self.assertEqual(resp.status_code, 200, "别人的密码没改，别人的登录就不该断")

        # 正在操作的那一台被留在里面，否则改完立刻掉回登录页，看不出改成功了
        resp = await self.api("GET", "/api/admin/session", token=self.token)
        self.assertTrue(resp.json()["data"]["logged_in"], resp.text)
        resp = await self.api("POST", "/api/admin/login",
                              json_body={"username": ADMIN_USER, "passcode": "second-4567"})
        self.assertTrue(resp.json()["ok"], resp.text)

    async def test_an_admin_cannot_lock_everyone_out(self) -> None:
        """最后一个启用的超管停不掉、正在用的这个删不掉 —— 否则下一次只能靠库凭证进。"""
        await self.bootstrapped()
        acct = await admin_accounts.get_by_username(ADMIN_USER)
        aid = acct["account_id"]

        resp = await self.api("PATCH", f"/api/admin/accounts/{aid}", token=self.token,
                              json_body={"enabled": False})
        self.assertFalse(resp.json()["ok"], resp.text)
        self.assertIn("最后一个", resp.json()["error"])

        resp = await self.api("DELETE", f"/api/admin/accounts/{aid}", token=self.token,
                              json_body=None)
        self.assertFalse(resp.json()["ok"], "不能删掉自己正在用的这个账号")
        self.assertIn("自己", resp.json()["error"])

        # 有了第二个超管，停掉第一个就允许了（但仍在用的那台不能被自己停）
        second = await admin_accounts.create("ops-second-1121", "second123",
                                             role=admin_accounts.ROLE_ADMIN)
        resp = await self.api("PATCH", f"/api/admin/accounts/{aid}", token=self.token,
                              json_body={"enabled": False})
        self.assertFalse(resp.json()["ok"], "正在登录的这一台还是不能自己停自己")
        resp = await self.api("PATCH", f"/api/admin/accounts/{second['account_id']}",
                              token=self.token, json_body={"enabled": False})
        self.assertTrue(resp.json()["ok"], resp.text)
        resp = await self.api("DELETE", f"/api/admin/accounts/{second['account_id']}",
                              token=self.token)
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
        # 旧密码仍然可用，说明没有改成功
        resp = await self.api("POST", "/api/admin/login",
                              json_body={"username": ADMIN_USER, "passcode": PASSCODE})
        self.assertTrue(resp.json()["ok"], resp.text)

        # 带对原密码可以改（没登录时 username 指认改的是哪个名字）
        resp = await self.api("POST", "/api/admin/passcode",
                              json_body={"old": PASSCODE, "new": "second-4567",
                                         "username": ADMIN_USER})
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

    async def test_tenant_settings_lists_only_that_tenants_batch(self) -> None:
        """这一家的页面只摆「这一家改得动」的那几格，且没配过时与平台逐字同值。"""
        info, _ = await tenants.create("宏视科技")
        tid = info["tenant_id"]
        token = await self.bootstrapped()

        resp = await self.api("GET", f"/api/admin/tenants/{tid}/settings", token=token)
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()["data"]
        keys = [i["key"] for i in data["items"]]
        self.assertEqual(len(keys), len(settings.tenant_keys()))
        self.assertIn("TIER_HIGH_MODEL", keys)
        self.assertNotIn("FLOW_WORKER_CONCURRENCY", keys)   # 进程级的那几格不许出现在这儿
        self.assertEqual(data["overridden"], [])

        platform = {i["key"]: i for i in (await self.api(
            "GET", "/api/admin/settings", token=token)).json()["data"]["items"]}
        for it in data["items"]:
            self.assertEqual(it["value"], platform[it["key"]]["value"], it["key"])
            self.assertEqual(it["platform_value"], platform[it["key"]]["value"], it["key"])

    async def test_tenant_settings_write_revoke_and_reject(self) -> None:
        """写一格立刻生效、留空撤掉、名单外整批拒、没有这家拒、没 token 拒。"""
        info, _ = await tenants.create("第二家")
        tid = info["tenant_id"]
        url = f"/api/admin/tenants/{tid}/settings"
        token = await self.bootstrapped()

        r = await self.api("PUT", url, token=token, json_body={"values": {
            "TIER_HIGH_MODEL": "qwen-tenant-high", "ALARM_CROWD_MIN": "5"}})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["data"]["written"],
                         {"TIER_HIGH_MODEL": "qwen-tenant-high", "ALARM_CROWD_MIN": "5"})
        self.assertEqual(settings.get_str("TIER_HIGH_MODEL", tid), "qwen-tenant-high")

        data = (await self.api("GET", url, token=token)).json()["data"]
        self.assertEqual(sorted(data["overridden"]),
                         ["ALARM_CROWD_MIN", "TIER_HIGH_MODEL"])
        # 平台那一份不能被这一家改动：只有这家看到的是新值
        self.assertEqual(settings.get_str("TIER_HIGH_MODEL", ""),
                         settings.SPEC["TIER_HIGH_MODEL"]["default"])
        # 密钥类只回掩码：这一格的真值不许从后台读口出去
        secret = next(i for i in data["items"] if i["key"] == "DASHSCOPE_API_KEY")
        self.assertTrue(secret["masked"])

        r = await self.api("PUT", url, token=token,
                           json_body={"values": {"TIER_HIGH_MODEL": ""}})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(settings.get_str("TIER_HIGH_MODEL", tid),
                         settings.SPEC["TIER_HIGH_MODEL"]["default"])
        self.assertNotIn("TIER_HIGH_MODEL",
                         (await self.api("GET", url, token=token)).json()["data"]["overridden"])

        for bad, why in (({"FLOW_WORKER_CONCURRENCY": "1"}, "不按租户设"),
                         ({"TIER_HIGH_MODEL": "最高档那个"}, "不像合法取值"),
                         ({"ALARM_CROWD_MIN": "99"}, "应在")):
            r = await self.api("PUT", url, token=token, json_body={"values": bad})
            self.assertEqual(r.json()["ok"], False, f"{bad} 竟然收了")
            self.assertIn(why, r.json()["error"], f"{bad} 的拒绝理由不对")
        self.assertEqual(
            (await self.api("PUT", "/api/admin/tenants/tn_none/settings", token=token,
                            json_body={"values": {"TIER_HIGH_MODEL": "qwen-x"}})
             ).json()["ok"], False, "没有这家也收了")
        self.assertEqual((await self.client.request("PUT", url,
                                                    json={"values": {}})).status_code,
                         401, "不带后台会话也能写这一家的参数")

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

    async def test_pagination_bounds_are_refused_not_crashed(self) -> None:
        """11-26 报告第 9 条：越界的分页参数要 400，不能走到库里炸 500。

        ``limit`` 的负数与超量仍按现行为钳掉并回显（页面在吃这个行为），所以这里钉的是
        **超界**那一头：``offset=10^20`` 以前透传给 MySQL 才报错，回的是裸 500 文本。
        """
        r = await self.api("GET", "/api/admin/tasks?offset=999999999999999999999&limit=1")
        self.assertIn(r.status_code, (400, 422), r.text[:200])
        self.assertNotEqual(r.status_code, 500, "超界不许再走到库里炸")
        r = await self.api("GET", "/api/admin/tasks?offset=-5")
        self.assertIn(r.status_code, (400, 422), "负 offset 也一样：形状不对就当场说")
        r = await self.api("GET", "/api/admin/tasks?limit=-5")
        self.assertEqual(r.status_code, 200, "limit 的钳制是页面在用的行为，不改成拒绝")
        self.assertEqual(r.json()["data"]["limit"], 1)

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

    async def test_stale_awaiting_is_closed_not_dropped(self) -> None:
        """挂起等过 ``FLOW_AWAIT_EXPIRE_DAYS`` 关成 canceled，不是删行。

        「不占 worker，所以可以等几天」在没有窗口时就变成了「等到天荒地老」：那条挂起行
        一直占着 session，客户三天后再说同一句话，续跑的是当初那份草稿 —— 他早换需求了。
        关成终态之后它既不再占会话，也能被终态窗口正常清理，单条删除也允许了。
        """
        fid = await self.drive("del-stale", outcome="awaiting")
        async with task_db.session() as s:
            row = await s.get(task_db.FlowTaskRow, fid)
            row.created_at = utcnow() - timedelta(days=4)
            await s.commit()

        self.assertEqual((await retention.plan())["awaiting_closed"], 1)
        self.assertEqual((await retention.apply())["awaiting_closed"], 1)

        after = await task_repo.get(fid)
        self.assertEqual(after.status, task_db.CANCELED)
        self.assertIn("没等到", after.error or "")
        self.assertIsNotNone(after, "关的是状态，不是把行删掉 —— 会话史还得查得到")
        # 已经是终态，单条删除这道门就该放行了
        token = await self.bootstrapped()
        self.assertTrue((await self.api("DELETE", f"/api/admin/tasks/{fid}",
                                        token=token)).json()["ok"])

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
            r = await self.client.post("/api/admin/login",
                                       json={"username": ADMIN_USER, "passcode": f"nope-{i}"})
            codes.append(r.status_code)
        self.assertEqual(codes, [401] * gate.FAIL_LIMIT, "锁之前每次都该是 401")

        r = await self.client.post("/api/admin/login",
                                   json={"username": ADMIN_USER, "passcode": "right-123456"})
        self.assertEqual(r.status_code, 429, r.text)
        self.assertIn("Retry-After", r.headers, "要说清是暂时的、等多久")
        self.assertLessEqual(int(r.headers["Retry-After"]), gate.LOCK_SECS)

    async def test_a_success_clears_the_counter(self) -> None:
        await self._set_passcode("right-123456")
        for i in range(gate.FAIL_LIMIT - 1):
            await self.client.post("/api/admin/login",
                                   json={"username": ADMIN_USER, "passcode": f"nope-{i}"})
        ok = await self.client.post("/api/admin/login",
                                    json={"username": ADMIN_USER, "passcode": "right-123456"})
        self.assertTrue(ok.json()["ok"], "差一次就锁，中间登成过一次就该清零")
        again = await self.client.post("/api/admin/login",
                                       json={"username": ADMIN_USER, "passcode": "wrong-again"})
        self.assertEqual(again.status_code, 401, "清零后不该接着把下一轮直接判锁")

    async def test_login_by_tenant_name_is_counted_too(self) -> None:
        """限流这一账不再只算超管那条路：拿各家登录名慢慢试同样会被锁。"""
        from common import tenants as _t

        await self._set_passcode("right-123456")
        info, _ = await _t.create("限流那家")
        await admin_accounts.create("gate.ops-1121", "ops-pass-123",
                                    role=admin_accounts.ROLE_TENANT,
                                    tenant_id=info["tenant_id"])
        codes = []
        for i in range(gate.FAIL_LIMIT):
            r = await self.client.post("/api/admin/login",
                                       json={"username": "gate.ops-1121",
                                             "passcode": f"nope-{i}"})
            codes.append(r.status_code)
        self.assertEqual(codes, [401] * gate.FAIL_LIMIT)
        r = await self.client.post("/api/admin/login",
                                   json={"username": "gate.ops-1121",
                                         "passcode": "ops-pass-123"})
        self.assertEqual(r.status_code, 429, "对的路也被上一条锁住了才对")

    async def test_scattered_names_lock_the_ip_but_one_name_does_not(self) -> None:
        """11-26 报告第 2 条：换着名字试要把整段锁住，只试一个名字不该顺手锁死同出口的人。

        上一版只按 IP 计，于是「22 次不同用户名」和「22 次同一个用户名」是同一个后果 ——
        前者该锁（散号撞库），后者把同一 NAT 后面的同事一起关在门外（对管理员是 DoS）。
        """
        await self._set_passcode("right-123456")
        for i in range(gate.NAME_LIMIT):
            r = await self.client.post("/api/admin/login",
                                       json={"username": f"nobody-{i}", "passcode": "x"})
            self.assertEqual(r.status_code, 401, f"第 {i + 1} 个名字当场不该被锁")
        r = await self.client.post("/api/admin/login",
                                   json={"username": "nobody-again", "passcode": "x"})
        self.assertEqual(r.status_code, 429, f"试过 {gate.NAME_LIMIT} 个不同名字就该整段锁")
        # 整段锁期间，连正确口令的超管也被挡住（这就是 IP 级的语义）
        r = await self.client.post("/api/admin/login",
                                   json={"username": ADMIN_USER, "passcode": "right-123456"})
        self.assertEqual(r.status_code, 429, r.text)

    async def test_one_name_failing_to_the_limit_locks_only_that_name(self) -> None:
        """账号级：一个名字试满 10 次只锁它自己，同来源换别的名字照样进得来。"""
        await self._set_passcode("right-123456")
        from common import tenants as _t
        info, _ = await _t.create("只锁一个名字那家")
        await admin_accounts.create("gate.other-1126", "other-pass-123",
                                    role=admin_accounts.ROLE_TENANT,
                                    tenant_id=info["tenant_id"])
        for i in range(gate.FAIL_LIMIT):
            r = await self.client.post("/api/admin/login",
                                       json={"username": ADMIN_USER, "passcode": f"nope-{i}"})
            self.assertEqual(r.status_code, 401, r.text)
        r = await self.client.post("/api/admin/login",
                                   json={"username": ADMIN_USER, "passcode": "right-123456"})
        self.assertEqual(r.status_code, 429, "这个名字自己试满了，该锁它")
        r = await self.client.post("/api/admin/login",
                                   json={"username": "gate.other-1126", "passcode": "other-pass-123"})
        self.assertEqual(r.status_code, 200, f"同 IP 的另一个账号不该被牵连：{r.text}")
        r = await self.client.post("/api/admin/login",
                                   json={"username": ADMIN_USER, "passcode": "right-123456"})
        self.assertEqual(r.status_code, 429, "上一个登成功也不该把锁着的名字顺手解开")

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


class LegacyAccountMigrationTest(IsolatedAsyncioTestCase):
    """老库那两份口令真相搬进 flow_login_accounts：``scripts/migrate_login_accounts.py`` 走的那段。

    2026-11-22 起这段不在 ``start_runtime`` 里了（运行期不该再认识 ``flow_admin_accounts``
    和 ``ADMIN_PASSCODE`` 那一格），所以这里直接调 ``admin_accounts.migrate_legacy``，
    和脚本走的是同一个函数。老表也不再由映射类建 —— 测试里用裸 SQL 造它，
    正好把「代码里已经没有这个类了」这件事一起钉住。
    """

    BOOT = "引导串-abc-1119"

    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="mig_accounts_")
        db_path = os.path.join(self.tmpdir, "mig.db").replace("\\", "/")
        self._saved = {k: os.environ.get(k)
                       for k in ("FLOW_DB_URL", "API_KEY", "FLOW_RUNTIME", "ADMIN_USERNAME")}
        os.environ["FLOW_DB_URL"] = f"sqlite+aiosqlite:///{db_path}"
        os.environ["API_KEY"] = API_KEY
        os.environ["FLOW_RUNTIME"] = "off"
        os.environ.pop("ADMIN_USERNAME", None)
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

    async def _make_legacy_table(self) -> None:
        from sqlalchemy import text

        async with task_db.session() as s:
            await s.execute(text(
                "create table flow_admin_accounts ("
                "tenant_id varchar(32) not null primary key,"
                "username varchar(64) null,"
                "passcode_hash varchar(160) not null,"
                "enabled integer not null default 1,"
                "updated_by varchar(64) null)"))
            await s.commit()

    async def _put_legacy_row(self, tid, username, plain, enabled=1):
        from sqlalchemy import text

        async with task_db.session() as s:
            await s.execute(text(
                "insert into flow_admin_accounts (tenant_id, username, passcode_hash,"
                " enabled, updated_by) values (:t, :u, :h, :e, 'admin')"),
                {"t": tid, "u": username, "h": settings.hash_passcode(plain),
                 "e": enabled})
            await s.commit()

    async def _put_admin_passcode(self, plain):
        from sqlalchemy import text

        async with task_db.session() as s:
            await s.execute(text(
                "insert into flow_settings (cfg_key, cfg_value, updated_by, updated_at)"
                " values ('ADMIN_PASSCODE', :h, 'admin', :at)"),
                {"h": settings.hash_passcode(plain), "at": utcnow()})
            await s.commit()

    async def _login_ok(self, username, plain):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),
                                     base_url="http://svc",
                                     headers={"X-API-Key": API_KEY}, timeout=15) as one:
            r = await one.post("/api/admin/login",
                               json={"username": username, "passcode": plain})
        return bool(r.json().get("ok"))

    async def test_legacy_tenant_rows_keep_their_names_and_passwords(self) -> None:
        """有名字的照名字搬；没名字的现取一个；哈希原样带过去，所以旧口令照样登得进。"""
        await self._make_legacy_table()
        a = (await tenants.create("南网"))[0]["tenant_id"]
        b = (await tenants.create("宏视科技"))[0]["tenant_id"]
        await self._put_legacy_row(a, "nanwang-old", "named-pass-1")
        await self._put_legacy_row(b, None, "nameless-pass-1")

        moved = await admin_accounts.migrate_legacy()
        self.assertEqual(moved["tenant_accounts"], 2, moved)
        self.assertEqual([x["username"] for x in await admin_accounts.list_by_tenant(a)],
                         ["nanwang-old"])
        by_name = await admin_accounts.list_by_tenant(b)
        self.assertEqual(len(by_name), 1, "没名字的那家也要有一个能登的入口")
        self.assertTrue(by_name[0]["username"], "登录名不能是空串 —— 空串就是没有入口")
        self.assertTrue(await self._login_ok("nanwang-old", "named-pass-1"),
                        "哈希被重算了：迁移不该让别人的旧口令作废")
        self.assertTrue(await self._login_ok(by_name[0]["username"], "nameless-pass-1"))

        # 幂等：再搬一次是 0 个（判据是「这一家在新表里有没有行」）
        again = await admin_accounts.migrate_legacy()
        self.assertEqual(again["tenant_accounts"], 0, again)

    async def test_legacy_disabled_account_stays_disabled(self) -> None:
        await self._make_legacy_table()
        tid = (await tenants.create("停用那家"))[0]["tenant_id"]
        await self._put_legacy_row(tid, "mig.off", "off-pass-1", enabled=0)
        await admin_accounts.migrate_legacy()
        acct = await admin_accounts.get_by_username("mig.off")
        self.assertFalse(acct["enabled"], "停用跟着搬过来，否则「停用」这一格成了装饰")
        self.assertFalse(await self._login_ok("mig.off", "off-pass-1"))

    async def test_admin_hash_moves_and_the_settings_row_disappears(self) -> None:
        """超管哈希搬成账号行，flow_settings 那一格随之删掉 —— 不留第二份真相。"""
        await self._put_admin_passcode(self.BOOT)
        self.assertEqual(await admin_accounts.list_admins(), [])

        moved = await admin_accounts.migrate_legacy()
        self.assertEqual(moved["admin_accounts"], 1, moved)
        self.assertEqual(moved["legacy_settings_rows_dropped"], 1, moved)
        self.assertEqual([a["username"] for a in await admin_accounts.list_admins()],
                         ["admin"], "没配 ADMIN_USERNAME 时搬出 admin 这一个名字")
        self.assertTrue(await self._login_ok("admin", self.BOOT))

        # 缓存也要跟着刷：库里已经没有这一行，进程里还留着旧值就是「一份真、一份影」
        from sqlalchemy import text

        async with task_db.session() as s:
            self.assertIsNone((await s.execute(text(
                "select cfg_value from flow_settings where cfg_key='ADMIN_PASSCODE'"))).first())
        self.assertNotIn("ADMIN_PASSCODE", settings.current_overrides())

        # 再跑一次不该凭空多出第二个超管
        again = await admin_accounts.migrate_legacy()
        self.assertEqual(again["admin_accounts"], 0, again)
        self.assertEqual(len(await admin_accounts.list_admins()), 1)

    async def test_admin_username_env_names_the_migrated_admin(self) -> None:
        """``ADMIN_USERNAME`` 定的是搬家那一次的名字，不是改名。"""
        await self._put_admin_passcode(self.BOOT)
        os.environ["ADMIN_USERNAME"] = "qc.bootstrap-admin"
        await admin_accounts.migrate_legacy()
        self.assertEqual([a["username"] for a in await admin_accounts.list_admins()],
                         ["qc.bootstrap-admin"])
        self.assertTrue(await self._login_ok("qc.bootstrap-admin", self.BOOT))

    async def test_ui_bootstrap_uses_the_same_name_source(self) -> None:
        """界面首次引导和迁移共用 ``bootstrap_admin_name`` —— 两处各自数默认值迟早漂。"""
        os.environ["ADMIN_USERNAME"] = "qc.ui-admin"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),
                                     base_url="http://svc",
                                     headers={"X-API-Key": API_KEY}, timeout=15) as one:
            r = await one.post("/api/admin/passcode", json={"new": "ui-pass-123"})
        self.assertTrue(r.json().get("ok"), r.text[:160])
        self.assertEqual(r.json()["data"]["username"], "qc.ui-admin")
        self.assertEqual([a["username"] for a in await admin_accounts.list_admins()],
                         ["qc.ui-admin"])

    async def test_no_legacy_table_is_not_an_error(self) -> None:
        """新库根本没有 flow_admin_accounts（映射类已删，表也不再由代码建）：预演和真搬都得是 0。"""
        plan = await admin_accounts.plan_legacy_migration()
        self.assertEqual(plan["tenant_accounts"], [])
        self.assertEqual(plan["legacy_rows"], 0)
        self.assertEqual(await admin_accounts.migrate_legacy(),
                         {"tenant_accounts": 0, "admin_accounts": 0,
                          "legacy_settings_rows_dropped": 0})


class TenantAdminRoleTest(IsolatedAsyncioTestCase):
    """两种身份登进来，看到的接口边界不一样：租户管理员只是一家、且只读。

    钉的是服务端那层，不是前端菜单：直接 curl 这些路径也必须 403。
    """

    SUPER = "super-role-1119"
    TENANT = "tenant-role-1119"
    SUPER_USER = "role-admin-1121"
    TENANT_USER = "nanwang-ops"

    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="role_admin_")
        db_path = os.path.join(self.tmpdir, "role.db").replace("\\", "/")
        self._saved = {k: os.environ.get(k) for k in
                       ("FLOW_DB_URL", "API_KEY", "FLOW_RUNTIME", "ADMIN_USERNAME")}
        os.environ["FLOW_DB_URL"] = f"sqlite+aiosqlite:///{db_path}"
        os.environ["API_KEY"] = API_KEY
        os.environ["FLOW_RUNTIME"] = "off"
        await task_db.init_db()
        gate.reset()
        # 超管现在也是 flow_login_accounts 上的一行，不再是 flow_settings 里那一格哈希
        await admin_accounts.create(self.SUPER_USER, self.SUPER,
                                    role=admin_accounts.ROLE_ADMIN)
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
        info, _ = await tenants.create("南网测试租户")
        await admin_accounts.create(self.TENANT_USER, self.TENANT,
                                    role=admin_accounts.ROLE_TENANT,
                                    tenant_id=info["tenant_id"])
        return info["tenant_id"]

    async def test_login_by_username_without_tenant_id(self) -> None:
        """登录名登录：不用填 tn_xxx，也不用填公司名 —— 名字背后归谁由账号行说。"""
        tid = await self._make_tenant()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://svc",
            headers={"X-API-Key": API_KEY}, timeout=15) as c:
            r = await c.post("/api/admin/login",
                             json={"passcode": self.TENANT, "username": self.TENANT_USER})
            self.assertTrue(r.json().get("ok"), r.text[:160])
            d = r.json()["data"]
            self.assertEqual(d["role"], "tenant")
            self.assertEqual(d["tenant_id"], tid)
            self.assertEqual(d["username"], self.TENANT_USER)
            # 登录名记进会话行：一家多人之后「谁登着」和「踢掉他」都要有个对象
            rec = await admin_sessions.verify(d["token"])
            self.assertEqual(rec["username"], self.TENANT_USER)
            self.assertEqual(rec["account_id"],
                             (await admin_accounts.get_by_username(self.TENANT_USER))["account_id"])
            # 口令错 → 与「登录名不存在」同一句话：不能让人拿这个口枚举哪些登录名存在
            wrong = await c.post("/api/admin/login",
                                 json={"passcode": "nope", "username": self.TENANT_USER})
            ghost = await c.post("/api/admin/login",
                                 json={"passcode": "nope", "username": "no-such-name"})
            self.assertEqual(wrong.status_code, 401)
            self.assertEqual(ghost.status_code, 401)
            self.assertEqual(wrong.json()["detail"], ghost.json()["detail"])

    async def test_one_tenant_can_have_several_login_names(self) -> None:
        """一家多个登录名：各自独立密码，停一个不影响另一个，机器密钥完全不受影响。"""
        tid = await self._make_tenant()
        second = await admin_accounts.create("nanwang.bi", "bi-pass-123",
                                             role=admin_accounts.ROLE_TENANT,
                                             tenant_id=tid)
        # 每个身份一个不带 cookie 罐的客户端：cookie 的优先级在 X-Admin-Token 之上
        # （``admin_sessions.raw_from_request``），复用同一个客户端时上一个登录留下的
        # cookie 会把这次显式带的那把 token 盖掉，测出来的 403 就不是它要测的那件事。
        async with await self._client() as ops, await self._client() as bi, \
                await self._client() as sup_c:
            tok_ops = await self._login({"username": self.TENANT_USER, "passcode": self.TENANT})
            tok_bi = await self._login({"username": "nanwang.bi", "passcode": "bi-pass-123"})
            sup = await self._login({"username": self.SUPER_USER, "passcode": self.SUPER})

            # 门户那一面：两个名字各自登得进，读到的都是这一家
            for tok in (tok_ops, tok_bi):
                me = (await ops.get("/api/tenant/me",
                                    headers={"X-Admin-Token": tok})).json()
                self.assertTrue(me.get("ok"), str(me)[:160])
                self.assertEqual(me["data"]["tenant_id"], tid)

            # 超管停掉 bi 那一个：ops 那个照常登得进
            r = await sup_c.patch(f"/api/admin/accounts/{second['account_id']}",
                                  json={"enabled": False},
                                  headers={"X-Admin-Token": sup})
            self.assertTrue(r.json().get("ok"), r.text[:160])
            self.assertEqual(r.json()["data"]["revoked_sessions"], 1,
                             "只踢掉被停的那一个人的设备")
            off = await bi.post("/api/admin/login",
                                json={"username": "nanwang.bi", "passcode": "bi-pass-123"})
            self.assertEqual(off.status_code, 401, "停用的账号不该还能登进来")
            gone = await bi.get("/api/tenant/me", headers={"X-Admin-Token": tok_bi})
            # 403 而不是 401：那把 X-API-Key 仍然是合法凭证（第一道门过），丢的是
            # 「哪一家」这个身份 —— 会话被撤销后没人能替它填上租户，正是这一屏要的回答。
            self.assertEqual(gone.status_code, 403, gone.text[:160])
            self.assertIn("登录", gone.json()["detail"])
            on = await ops.post("/api/admin/login",
                                json={"username": self.TENANT_USER, "passcode": self.TENANT})
            self.assertTrue(on.json().get("ok"), "同家另一个不受影响")
            still = await ops.get("/api/tenant/tasks", headers={"X-Admin-Token": tok_ops})
            self.assertTrue(still.json().get("ok"), still.text[:160])
            # 停用/启用都不动这一家本身：租户还在、状态还是启用
            info = await tenants.get(tid)
            self.assertIsNotNone(info)
            self.assertEqual(info["status"], "enabled")

    async def test_username_is_unique_across_tenants(self) -> None:
        """两个租户抢同一个登录名要当场拒 —— 抢成功就是「登进甲家读到乙家」。"""
        a = await self._make_tenant()
        b_info, _ = await tenants.create("第二家")
        try:
            await admin_accounts.create(self.TENANT_USER, "shared-pass-2",
                                        role=admin_accounts.ROLE_TENANT,
                                        tenant_id=b_info["tenant_id"])
            self.fail("同名登录名不该被两家接受")
        except admin_accounts.AccountError as exc:
            self.assertIn("已经存在", str(exc))
        # 撞名被拒之后，原来那家的账号还在、密码没动
        view = await admin_accounts.get_by_username(self.TENANT_USER)
        self.assertEqual(view["tenant_id"], a)
        # 改名要能改，且改完旧名字立刻不再认
        renamed = await admin_accounts.update(view["account_id"], username="nanwang.ops2")
        self.assertEqual(renamed["username"], "nanwang.ops2")
        self.assertIsNone(await admin_accounts.get_by_username(self.TENANT_USER))

    async def test_two_identities_and_scoped_lists(self) -> None:
        from common import task_repo

        tid = await self._make_tenant()
        await task_repo.submit("tag_extract", input={"text": "x"},
                               biz_key="tag_extract:k1", tenant_id=tid)
        # 别家的一条（无归属=后台跑的）：租户管理员拿它的 flow_id 读 trace 必须被拦。
        # biz_key 必须按看板那套 ``{流程}:{flow_id}`` 拼，否则查不到行、测不到判定。
        await task_repo.submit("alarm_config", input={"text": "y"},
                               biz_key="alarm_config:TC-OTHER-TENANT", tenant_id="tn_other")
        sup = await self._login({"username": self.SUPER_USER, "passcode": self.SUPER})
        ten = await self._login({"username": self.TENANT_USER, "passcode": self.TENANT})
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
            # 门户那一面反过来：租户会话就是「这一家」，能读；超管会话没有「哪家」这个概念，拒
            me = await c.get("/api/tenant/me", headers=ht)
            self.assertEqual(me.status_code, 200, me.text[:160])
            self.assertEqual(me.json()["data"]["tenant_id"], tid)
            self.assertEqual(me.json()["data"]["login_name"], self.TENANT_USER,
                             "门户头顶要能说出是哪个登录名在看")
            self.assertEqual((await c.get("/api/tenant/me", headers=hs)).status_code, 403)
            # 列表是账号绑定的：不带任何参数也只回这一家
            rows = (await c.get("/api/tenant/tasks", headers=ht)).json()["data"]
            self.assertEqual(rows["total"], 1)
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

class TenantFeatureTest(IsolatedAsyncioTestCase):
    """功能位：一家能用控制台的哪几格，收权在服务端而不是菜单上。

    三条规矩各钉一组：

    1. **只约束人的会话**。``qk-`` 钥匙那一路是已经写进对接文档、在客户生产代码里跑着的
       机器调用，勾一下开关把它打挂不是「配置」，是事故。
    2. **没开就是 403**，而且话说清「找我方开」，不让人对着空白页猜。
    3. **租户会话读业务面只看得到自己家**（11-22 之前这条是漏的：``/api/ai/tasks`` 按
       ``tenant_of`` 过滤，而那时租户会话推不出归属，于是能列出全平台、再拿列出的 ID
       读详情；同一漏法也让他们的任务落进「后台/未登记」那一档，账少一笔）。
    """

    SUPER = "feat-admin-1122"
    OPS = "feat.ops"
    OPS_PASS = "feat-ops-pass-1"

    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="tenant_feature_")
        db_path = os.path.join(self.tmpdir, "feat.db").replace("\\", "/")
        self._saved = {k: os.environ.get(k) for k in
                       ("FLOW_DB_URL", "API_KEY", "FLOW_RUNTIME")}
        os.environ["FLOW_DB_URL"] = f"sqlite+aiosqlite:///{db_path}"
        os.environ["API_KEY"] = API_KEY
        os.environ["FLOW_RUNTIME"] = "off"
        await task_db.init_db()
        await settings.load(force=True)
        gate.reset()
        await admin_accounts.create("feat.admin", self.SUPER,
                                    role=admin_accounts.ROLE_ADMIN)
        self.app = _build_app()
        a = await self._tenant("甲科技", self.OPS, "ops-pass-1")
        b = await self._tenant("乙科技", "other.ops", "other-pass-1")
        self.a, self.b = a, b
        # 三家各一条 + 后台自己一条：越权读与归属两条判据都要有对比对象
        for tid, key in ((a["tenant_id"], "a-1"), (a["tenant_id"], "a-2"),
                         (b["tenant_id"], "b-1"), (None, "ops-1")):
            await task_repo.submit("tag_extract", input={"text": "x"},
                                   biz_key=f"tag_extract:{key}", tenant_id=tid)

    async def asyncTearDown(self) -> None:
        for key, saved in self._saved.items():
            if saved is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = saved
        await task_db.dispose_db()
        settings.invalidate()
        admin_sessions.forget()
        tenants.invalidate()
        gate.reset()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def _tenant(self, name, username, password):
        info, key = await tenants.create(name)
        await admin_accounts.create(username, password, role=admin_accounts.ROLE_TENANT,
                                    tenant_id=info["tenant_id"])
        return {"tenant_id": info["tenant_id"], "key": key, "username": username}

    async def _login(self, username, password):
        """一个身份一个客户端：cookie 的优先级在 X-Admin-Token 之上，
        共用一个客户端时后一次登录会把前一次的判定污染掉（上一版就是这么读错身份的）。"""
        c = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),
                              base_url="http://svc", headers={"X-API-Key": API_KEY},
                              timeout=20)
        r = (await c.post("/api/admin/login",
                          json={"username": username, "passcode": password})).json()
        assert r.get("ok"), r
        return c

    async def _open(self, tid, caps):
        """超管在界面上勾那一格，走的就是 PATCH /api/admin/tenants 这条路。"""
        c = await self._login("feat.admin", self.SUPER)
        return c, (await c.patch(f"/api/admin/tenants/{tid}",
                                 json={"capabilities": caps})).json()

    async def test_sim_paths_are_closed_until_the_bit_is_on(self) -> None:
        from common import tenant_features

        ops = await self._login(self.a["username"], "ops-pass-1")
        try:
            for path in ("/api/ai/sim/scripts", "/api/ai/sim/times", "/api/ai/intent",
                         "/api/ai/recognize", "/api/upload"):
                key = tenant_features.path_key(path)
                self.assertEqual(key, "sim", f"{path} 该归 sim 这一格，注册表漏了")
                r = await (ops.get(path) if path.endswith("times") or path.endswith("scripts")
                           else ops.post(path))
                self.assertEqual(r.status_code, 403, f"{path} 没开位就该 403：{r.text[:120]}")
                self.assertIn("还没对", r.json()["detail"])
        finally:
            await ops.aclose()

    async def test_opening_the_bit_lets_the_tenant_in(self) -> None:
        admin, res = await self._open(self.a["tenant_id"], "sim")
        try:
            self.assertTrue(res.get("ok"), res)
            self.assertEqual(res["data"]["capabilities"], "sim")
            tenants.invalidate()          # 钥匙与功能位的缓存都要立刻跟上
            await admin.aclose()
            ops = await self._login(self.a["username"], "ops-pass-1")
            try:
                r = await ops.get("/api/ai/sim/scripts")
                self.assertEqual(r.status_code, 200, r.text[:120])
                # 花钱口：过了鉴权门、停在入参校验（空 body 422），说明门是开的而钱没花
                r = await ops.post("/api/ai/recognize", json={})
                self.assertNotEqual(r.status_code, 403, "这一格开完了还 403 = 收权没跟着放")
                self.assertEqual(r.status_code, 422, r.text[:120])
            finally:
                await ops.aclose()
        finally:
            await admin.aclose()

    async def test_machine_keys_are_never_gated(self) -> None:
        """``qk-`` 钥匙不看功能位：勾一下开关就把客户线上打挂不是配置，是事故。"""
        other = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),
                                  base_url="http://svc", timeout=20)
        try:
            r = await other.get("/api/ai/sim/scripts", headers={"X-API-Key": self.b["key"]})
            self.assertEqual(r.status_code, 200, r.text[:160])
            r = await other.post("/api/ai/intent", headers={"X-API-Key": self.b["key"]},
                                 json={})
            self.assertNotEqual(r.status_code, 403, "乙家钥匙没开任何位，也不该被功能位拦")
        finally:
            await other.aclose()

    async def test_superadmin_is_not_gated(self) -> None:
        admin = await self._login("feat.admin", self.SUPER)
        try:
            self.assertEqual((await admin.get("/api/ai/sim/scripts")).status_code, 200)
            self.assertEqual((await admin.get("/api/admin/session")).json()["data"]["features"]
                             [0]["key"], "sim", "超管那份 features 要给全量")
        finally:
            await admin.aclose()

    async def test_tenant_session_sees_only_its_own_tasks(self) -> None:
        """这条是 11-22 补的洞：租户会话读业务面时推不出归属，于是一口气看到全平台。"""
        ops = await self._login(self.a["username"], "ops-pass-1")
        try:
            rows = (await ops.get("/api/ai/tasks", params={"limit": 50})).json()["data"]
            self.assertEqual(rows["total"], 2, "甲家会话只该看到自己那两条")
            self.assertEqual({i["biz_key"] for i in rows["items"]},
                             {"tag_extract:a-1", "tag_extract:a-2"})
            # 列表筛干净了，按 ID 硬读也要 404（不是 403：不替别人确认这个 ID 存在）
            other_id = await self._task_id_of(self.b["tenant_id"])
            for path in (f"/api/ai/tasks/{other_id}", f"/api/ai/tasks/{other_id}/result",
                         f"/api/ai/tasks/{other_id}/steps"):
                r = await ops.get(path)
                self.assertEqual(r.status_code, 404, f"{path} 读到了别家的东西")
            mine = await self._task_id_of(self.a["tenant_id"])
            self.assertEqual((await ops.get(f"/api/ai/tasks/{mine}")).status_code, 200)
        finally:
            await ops.aclose()

    async def test_tenant_session_submissions_land_on_their_own_row(self) -> None:
        """归属：租户账号在控制台里起的任务要落进这家，不再混进「后台/未登记」。"""
        ops = await self._login(self.a["username"], "ops-pass-1")
        try:
            r = (await ops.post("/api/ai/tasks", json={
                "type": "tag_extract", "biz_key": "tag_extract:by-session",
                "priority": 100})).json()
            self.assertTrue(r.get("ok"), r)
            tid = r["data"]["task_id"]
            row = await task_repo.get(tid)
            self.assertEqual(row.tenant_id, self.a["tenant_id"],
                             "落 NULL 就等于这家的账少一笔、后台那档多一笔")
            listed = (await ops.get("/api/ai/tasks", params={"limit": 50})).json()["data"]
            self.assertEqual(listed["total"], 3)
        finally:
            await ops.aclose()

    async def test_capabilities_are_normalised(self) -> None:
        """未知位丢掉、大小写不敏感、空串是「一格都不开」。"""
        admin, res = await self._open(self.a["tenant_id"], " SIM , no-such-bit , SIM ")
        try:
            self.assertTrue(res.get("ok"), res)
            self.assertEqual(res["data"]["capabilities"], "sim",
                             "未知位要静默丢掉：库里不能躺着一行代码不认识的权限")
            res2 = (await admin.patch(f"/api/admin/tenants/{self.a['tenant_id']}",
                                      json={"capabilities": ""})).json()
            self.assertEqual(res2["data"]["capabilities"], "")
        finally:
            await admin.aclose()

    async def test_tenant_list_carries_the_feature_defs(self) -> None:
        """清单由后端给：前端不再抄一份 key 表，抄的那份迟早和注册表漂开。"""
        admin = await self._login("feat.admin", self.SUPER)
        try:
            d = (await admin.get("/api/admin/tenants")).json()["data"]
            self.assertEqual([f["key"] for f in d["feature_defs"]], ["sim", "tenantcfg"])
            self.assertIn("label", d["feature_defs"][0])
            hit = next(i for i in d["items"] if i["tenant_id"] == self.a["tenant_id"])
            self.assertEqual(hit["capabilities"], "")
        finally:
            await admin.aclose()

    async def test_self_settings_need_the_bit(self) -> None:
        """没勾「租户参数」这一位：self 那两口 403，话说清「找我方开」，与 sim 同一判据。"""
        ops = await self._login(self.a["username"], "ops-pass-1")
        try:
            r = await ops.get("/api/admin/tenant/self/settings")
            self.assertEqual(r.status_code, 403, r.text[:160])
            self.assertIn("租户参数", r.json()["detail"])
            r = await ops.put("/api/admin/tenant/self/settings", json={"values": {
                "CALLBACK_URL_DEFAULT": "https://api.hongshi.test/cb"}})
            self.assertEqual(r.status_code, 403, "读拦了写也要拦，否则界面只缺一半")
        finally:
            await ops.aclose()

    async def test_self_settings_read_and_write_the_logged_in_tenant(self) -> None:
        """勾了位：号来自会话、写的落在这家、别家不动，而按号那一口照旧只认超管。"""
        admin, res = await self._open(self.a["tenant_id"], "tenantcfg")
        try:
            self.assertTrue(res.get("ok"), res)
            tenants.invalidate()
            await admin.aclose()
            ops = await self._login(self.a["username"], "ops-pass-1")
            try:
                r = (await ops.get("/api/admin/tenant/self/settings")).json()
                self.assertTrue(r.get("ok"), r)
                self.assertEqual(r["data"]["tenant_id"], self.a["tenant_id"],
                                 "这一口的号只能由会话给，调用方说不出别人的号")
                self.assertEqual(len(r["data"]["items"]), len(settings.tenant_keys()),
                                 "名单外的格子不该出现在这一屏上")
                w = (await ops.put("/api/admin/tenant/self/settings", json={"values": {
                    "CALLBACK_URL_DEFAULT": "https://api.hongshi.test/cb"}})).json()
                self.assertTrue(w.get("ok"), w)
                await settings.load(force=True)
                val, src = settings.scoped_value("CALLBACK_URL_DEFAULT",
                                                 self.a["tenant_id"])
                self.assertEqual((val, src), ("https://api.hongshi.test/cb", "tenant"))
                other_val, other_src = settings.scoped_value("CALLBACK_URL_DEFAULT",
                                                              self.b["tenant_id"])
                self.assertIsNone(other_val)
                self.assertEqual(other_src, "default",
                                 "甲家自己改的一格不该变成乙家的来源（tenant/db/env 都不该出现）")
                # 按号那一口是超管的：租户会话就算勾了位也进不去（跨家读写的那道门）
                self.assertEqual((await ops.get(
                    f"/api/admin/tenants/{self.b['tenant_id']}/settings")).status_code, 403)
            finally:
                await ops.aclose()
        finally:
            await admin.aclose()

    async def test_self_models_feed_the_tenant_dropdown(self) -> None:
        """租户屏那几格模型框的候选：没位 403，有位回一份不带台账说法的清单。

        12-01 走查查出来的：ModelSelect 打的是超管只读口 ``/api/flow/config/models``
        （挂 ``reject_tenant_admin``），租户会话拿到 403，于是「模型调用」那一组 7 格里
        5 格底下摊着一句「清单没读到：Request failed with status code 403」。
        """
        ops = await self._login(self.a["username"], "ops-pass-1")
        try:
            self.assertEqual(
                (await ops.get("/api/admin/tenant/self/models")).status_code, 403,
                "候选口和功能位同一道门：没勾位连下拉的候选都不给")
        finally:
            await ops.aclose()

        admin, res = await self._open(self.a["tenant_id"], "tenantcfg")
        self.assertTrue(res.get("ok"), res)
        await admin.aclose()
        tenants.invalidate()
        from common import models

        ops = await self._login(self.a["username"], "ops-pass-1")
        try:
            r = await ops.get("/api/admin/tenant/self/models")
            self.assertEqual(r.status_code, 200, r.text[:160])
            items = r.json()["data"]["items"]
            self.assertTrue(items, "一行都没登记的新环境也要有候选（平台在跑的名字算进去）")
            self.assertEqual([x["name"] for x in items],
                             [x["name"] for x in await models.choices()],
                             "行与序跟超管那一份一致，只是说法收成候选")
            for x in items:
                self.assertTrue(x["registered"],
                                "「还没登记」是台账说法，对租户只剩噪音（那一屏他们看不见）")
                self.assertTrue(set(x) <= {"name", "label", "purpose_label",
                                           "thinking_label", "status", "registered"},
                                f"多给了我方台账字段：{sorted(x)}")
        finally:
            await ops.aclose()

    async def test_superadmin_has_no_self_tenant(self) -> None:
        """超管手里没有「自己那一家」：self 口 403，并指回按号那一口。"""
        admin = await self._login("feat.admin", self.SUPER)
        try:
            r = await admin.get("/api/admin/tenant/self/settings")
            self.assertEqual(r.status_code, 403, r.text[:160])
            self.assertIn("超管", r.json()["detail"])
        finally:
            await admin.aclose()

    async def test_machine_keys_cannot_reach_the_admin_self_endpoint(self) -> None:
        """``qk-`` 钥匙不看功能位，但 ``/api/admin`` 前缀照旧拦：这一口不能变成机器改配置。"""
        other = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),
                                  base_url="http://svc", timeout=20)
        try:
            r = await other.get("/api/admin/tenant/self/settings",
                                headers={"X-API-Key": self.b["key"]})
            self.assertEqual(r.status_code, 403, r.text[:160])
        finally:
            await other.aclose()

    async def test_login_and_session_report_the_name_and_the_entry(self) -> None:
        """菜单画哪一格、那一屏说「你在改哪家」，全靠回参里这两格。"""
        admin, res = await self._open(self.a["tenant_id"], "tenantcfg")
        self.assertTrue(res.get("ok"), res)
        await admin.aclose()
        tenants.invalidate()
        c = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),
                              base_url="http://svc", headers={"X-API-Key": API_KEY},
                              timeout=20)
        try:
            r = (await c.post("/api/admin/login", json={
                "username": self.a["username"], "passcode": "ops-pass-1"})).json()
            self.assertTrue(r.get("ok"), r)
            self.assertEqual(r["data"]["tenant_name"], "甲科技",
                             "少了这一格，租户那一屏只能显示一个 tn_xxx")
            self.assertIn("#/settings/tenantcfg",
                          [f["entry"] for f in r["data"]["features"]])
            s = (await c.get("/api/admin/session")).json()["data"]
            self.assertEqual(s["tenant_name"], "甲科技")
            self.assertIn("#/settings/tenantcfg", [f["entry"] for f in s["features"]])
        finally:
            await c.aclose()

    async def test_self_paths_are_owned_by_the_tenantcfg_bit(self) -> None:
        """注册表要真盖住那两口（与 sim 五条路径同一判据），漏了就是菜单画了而门没开。"""
        from common import tenant_features

        self.assertEqual(tenant_features.path_key("/api/admin/tenant/self/settings"),
                         "tenantcfg")
        self.assertEqual(tenant_features.path_key("/api/admin/tenant/self/models"),
                         "tenantcfg")
        self.assertEqual(tenant_features.path_key("/api/admin/tenants/tn_1/settings"), "",
                         "按号那一口归超管（require_superadmin），不归功能位")

    async def _task_id_of(self, tenant_id: str) -> str:
        """取这一家的一条任务 ID，用来试「按 ID 硬读别家」。"""
        from sqlalchemy import select

        from common.task_db import FlowTaskRow

        async with task_db.session() as s:
            row = (await s.execute(select(FlowTaskRow)
                                   .where(FlowTaskRow.tenant_id == tenant_id)
                                   .limit(1))).scalars().first()
        return row.task_id

if __name__ == "__main__":
    unittest.main(verbosity=2)
