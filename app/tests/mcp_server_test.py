# -*- coding: utf-8 -*-
"""MCP 反向发布层的测试：壳的形状、四条映射、钥匙透传、壳内零业务。

跑法::

    python app/tests/mcp_server_test.py

分四类，各管一段边界：

* ``ImportGuardTest`` —— 壳里不许 import 业务模块（判定口径抄第二份就是在这儿挡的）。
* ``ShellTest`` —— 受理接口换成记录器，只盯「工具参数怎么拼成请求体、回参只留哪几格」。
  受理接口自己对不对有 ``flow_api_test`` 盯着，这里不重复审。
* ``SurfaceTest`` —— 真 HTTP 面 + 真受理接口 + 真 worker：握手、``tools/list`` 形状、
  钥匙透传、错误原文、Host 门禁。跑三条打桩流程，不碰大模型、不花真钱。
* ``SelfCallTest`` —— 那只手对信封和错误体的读法。
"""
import ast
import asyncio
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import asynccontextmanager
from unittest.async_case import IsolatedAsyncioTestCase

import httpx
from fastapi import FastAPI, Response

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from flows import FLOW_REGISTRY, Flow, StepResult, step  # noqa: E402
from mcp_server import (  # noqa: E402
    MOUNT_PATH,
    TOOL_NAMES,
    BareMountPath,
    attach,
    build_mcp_app,
    mcp_lifespan,
)
from mcp_server import tools as tools_mod  # noqa: E402
from mcp_server.selfcall import SelfCallError, _detail_of, call_json  # noqa: E402

#: 全局钥匙的「对的那把」和「错的那把」：值本身没有语义，只要两把不一样、都不带租户
#: 前缀（``qk-``）—— 那种前缀的判法在 ``tenant_api_test`` 里盯着。写成一行元组是被
#: 现实教过：两条单独的赋值在落盘时被抹成了同一个串（脱敏），「错的钥匙该 401」那条
#: 就悄悄变成「404 任务不存在」，红了也不红在点上。
RIGHT, WRONG = "alpha-one", "beta-two"
_PROT = {"protocolVersion": "2025-06-18", "capabilities": {},
         "clientInfo": {"name": "test", "version": "0"}}

#: 裸 httpx 客户端不会自己带这两个头，而 Streamable HTTP 两个都认。
_HEADERS = {"Accept": "application/json, text/event-stream",
            "Content-Type": "application/json"}


def _mcp_host(mcp_app, routers: tuple = ()) -> FastAPI:
    """把裸 MCP 应用挂到 ``/mcp`` 上（``main.py`` 那套接线的手工版）。

    lifespan 得自己包：Starlette 不替被 mount 的子应用跑，漏了它握手就炸成
    「Session manager is not running」。
    """
    host = FastAPI()
    for r in routers:
        host.include_router(r)
    host.add_middleware(BareMountPath, path=MOUNT_PATH)
    host.mount(MOUNT_PATH, mcp_app, name="mcp")
    inner = host.router.lifespan_context

    @asynccontextmanager
    async def lifespan(a):
        async with inner(a):
            async with mcp_lifespan(mcp_app):
                yield

    host.router.lifespan_context = lifespan
    return host


# ---------------------------------------------------------------------------
# 打桩流程：一条 PIA 能力 = 一步给结论 + 一步只该留在任务表里的诊断
# ---------------------------------------------------------------------------
def _make_stub(answer: str):
    @step(desc="给结论")
    async def conclude(ctx: dict) -> StepResult:
        return StepResult.success({"answer": answer,
                                   "scenario": ctx.get("scenario") or ""},
                                  valuetype="json")

    @step(desc="内部诊断", requires=["conclude"])
    async def diagnose(ctx: dict) -> StepResult:
        return StepResult.success({"trace": "这一格只该在步骤表里"},
                                  valuetype="json")

    return lambda: Flow("MCP 打桩").add(conclude).add(diagnose)


#: 三条能力各自的桩。``output`` 声明 = 对外只给 conclude 那一步的 answer 一格。
_STUBS = {
    "pia_necessity": ("必要性：是", {"node": "conclude", "fields": ["answer"]}),
    "pia_prefill": ("预填写：21 项", {"node": "conclude", "fields": ["answer"]}),
    "pia_prereview": ("预审：2 条红线", {"node": "conclude", "fields": ["answer"]}),
}


class _SurfaceCase(IsolatedAsyncioTestCase):
    """两类共用的那点外壳：起一个挂着 MCP 面的 app，握一次手，发裸 JSON-RPC。"""

    routers: tuple = ()

    async def _start(self) -> None:
        self.app = _mcp_host(build_mcp_app(), self.routers)
        # lifespan 必须由同一个 task 进和出：SDK 的会话管理器里面是 anyio 的
        # task group，在 setUp 里 __aenter__、在 tearDown 里 __aexit__ 会炸成
        # 「Attempted to exit cancel scope in a different task」。所以起一个专门
        # 的后台 task 把它包住，起停都发生在这个 task 里。
        self._ready = asyncio.Event()
        self._halt = asyncio.Event()
        self._task = asyncio.create_task(self._run_lifespan())
        await self._ready.wait()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="http://127.0.0.1:8000", headers=_HEADERS, timeout=30)

    async def _run_lifespan(self) -> None:
        async with self.app.router.lifespan_context(self.app):
            self._ready.set()
            await self._halt.wait()

    async def _stop(self) -> None:
        await self.client.aclose()
        self._halt.set()
        await asyncio.wait_for(self._task, timeout=10)

    async def _rpc(self, payload: dict, *, headers: dict | None = None,
                   query: str = "") -> httpx.Response:
        return await self.client.post(f"{MOUNT_PATH}/{query}", json=payload,
                                      headers=headers or {})

    async def _open(self, *, headers: dict | None = None, query: str = "") -> None:
        """握一次手，并把这次带的钥匙记下来 —— 后面每一趟都得用同一种带法。"""
        self.hdr, self.qry = headers or {}, query
        init = await self._rpc(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": _PROT},
            headers=self.hdr, query=self.qry)
        self.assertEqual(init.status_code, 200, init.text[:300])
        self.assertEqual(init.json()["result"]["serverInfo"]["name"], "pia-compliance")
        note = await self._rpc(
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            headers=self.hdr, query=self.qry)
        # 通知没有回执体，SDK 按 JSON-RPC 惯例给 202 Accepted，不是 200。
        self.assertIn(note.status_code, (200, 202), note.text[:300])

    async def _check(self, resp: httpx.Response) -> dict:
        self.assertEqual(resp.status_code, 200, resp.text[:300])
        return resp.json()

    async def _call(self, name: str, arguments: dict) -> dict:
        body = await self._check(await self._rpc(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": name, "arguments": arguments}},
            headers=self.hdr, query=self.qry))
        return body["result"]

    async def _text(self, name: str, arguments: dict) -> str:
        return (await self._call(name, arguments))["content"][0]["text"]

    async def _payload(self, name: str, arguments: dict) -> dict:
        return json.loads(await self._text(name, arguments))


# ===========================================================================
# 一、壳内零业务
# ===========================================================================
#: 壳里出现这些 import 就等于把判定口径抄了第二份。
_FORBIDDEN = {"common", "flows", "api", "agentscope"}


def _imported_modules(path: str) -> set[str]:
    with open(path, encoding="utf-8") as fp:
        tree = ast.parse(fp.read(), filename=os.path.basename(path))
    hits: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            hits |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            # 函数体里的 ``from common import ...`` 也要抓到，所以只看模块名。
            hits.add(node.module.split(".")[0])
    return hits


class ImportGuardTest(unittest.TestCase):
    def test_the_shell_imports_no_business_modules(self) -> None:
        root = os.path.join(_APP_ROOT, "mcp_server")
        dirty = {}
        for name in sorted(os.listdir(root)):
            if name.endswith(".py"):
                hits = _imported_modules(os.path.join(root, name)) & _FORBIDDEN
                if hits:
                    dirty[name] = hits
        self.assertEqual(dirty, {}, f"壳里 import 了业务模块：{dirty}")

    def test_the_four_tools_are_what_the_service_publishes(self) -> None:
        self.assertEqual(TOOL_NAMES, ("judge_pia_necessity", "prefill_pia_form",
                                      "prereview_compliance", "get_task_result"))
        self.assertEqual(MOUNT_PATH, "/mcp")

    def test_this_deployment_does_not_mount_it(self) -> None:
        """壳发四条照旧，但本部署不挂 /mcp —— PIA 三条本项目不接，对客只有接口一/二。

        钉的是「挂载」这一格：``app/mcp_server/`` 包本身、上面这些用例、三条 PIA 流程和
        历史任务都保留，撤掉的是服务上的可达性（``main.py`` 那四行装配）。哪天要接外部
        Agent，装配装回来时这一条会红 —— 那是提醒，不是拦人。

        判据用手上的真握手而不是路由表：这版 fastapi 把 ``include_router`` 收成了
        ``_IncludedRouter``，路由表里看不见业务路径，而 ``/mcp`` 那一格恰好被上游那个
        同名接口占着（``GET /mcp`` → 400、``POST`` → 405），只有「握手能不能拿到
        ``tools/list``」这句话是干净的。
        """
        import main

        mounts = [getattr(r, "path", "") for r in main.app.routes
                  if type(r).__name__ == "Mount"]
        self.assertNotIn(MOUNT_PATH, mounts, "main.py 又把 /mcp 挂回来了")

        async def _handshake(path: str) -> int:
            import httpx

            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app),
                                         base_url="http://svc", timeout=10) as c:
                resp = await c.post(path, json={"jsonrpc": "2.0", "id": 1,
                                                "method": "initialize", "params": {}})
                return resp.status_code

        for path in (MOUNT_PATH, MOUNT_PATH + "/"):
            code = asyncio.run(_handshake(path))
            self.assertNotEqual(code, 200, f"{path} 还回得来 MCP 会话")


# ===========================================================================
# 二、参数映射与回参裁剪（受理接口换成记录器）
# ===========================================================================
class ShellTest(_SurfaceCase):
    async def asyncSetUp(self) -> None:
        self.calls: list[dict] = []
        self.script: dict[str, object] = {}
        await self._start()
        await self._open()
        # 打桩放在最后一步：asyncSetUp 一旦半路炸了，unittest 就不跑 tearDown，
        # 这个补丁会一路漏给后面的测试类（SurfaceTest 拿到假回执，红成一片）。
        self._real = tools_mod.call_json
        tools_mod.call_json = self._recorder

    async def asyncTearDown(self) -> None:
        tools_mod.call_json = self._real
        await self._stop()

    async def _recorder(self, method, path, *, json_body=None, api_key="",
                        timeout=30.0) -> dict:
        self.calls.append({"method": method, "path": path, "body": json_body,
                           "api_key": api_key, "timeout": timeout})
        canned = self.script.get(path)
        if isinstance(canned, Exception):
            raise canned
        return canned or {"task_id": "T1", "flow_type": "pia_necessity",
                          "status": "succeeded", "reused": False,
                          "attempt": 3, "priority": 100,
                          "result": {"answer": "是"}}

    # ------------------------------------------------------------------ 判断
    async def test_judge_waits_then_asks_for_the_result(self) -> None:
        out = await self._payload("judge_pia_necessity", {
            "form": {"form_id": "OA-1", "scenario": "刷脸登录"},
            "wait_secs": 7, "dedupe_key": "OA-1@v3"})
        submit, result = self.calls
        self.assertEqual((submit["method"], submit["path"]), ("POST", "/api/ai/tasks"))
        self.assertEqual(submit["body"], {
            "type": "pia_necessity",
            "input": {"form_id": "OA-1", "scenario": "刷脸登录"},
            "wait_secs": 7, "dedupe_key": "OA-1@v3"})
        # 自调用的超时跟着等待时间放大，否则「等 90 秒」被 30 秒的默认值掐断。
        self.assertEqual(submit["timeout"], 37)
        self.assertEqual((result["method"], result["path"]),
                         ("GET", "/api/ai/tasks/T1/result"))
        self.assertEqual(out["result"], {"answer": "是"})

    async def test_judge_hints_the_same_way_whatever_the_status(self) -> None:
        """「这趟没结果」只有一句提示：还在跑和已经炸了不许在壳里分叉。"""
        hints = []
        for round_no, status in enumerate(("running", "failed"), start=1):
            self.script["/api/ai/tasks/T1/result"] = {
                "task_id": "T1", "flow_type": "pia_necessity",
                "status": status, "result": {}}
            out = await self._payload("judge_pia_necessity", {"form": {}})
            self.assertEqual(out["status"], status)
            self.assertEqual(len(self.calls), 2 * round_no)  # 不重试、不代替调用方等
            hints.append(out["hint"])
        self.assertEqual(hints[0], hints[1])
        self.assertIn("get_task_result", hints[0])

    async def test_dedupe_key_is_absent_when_not_given(self) -> None:
        await self._payload("judge_pia_necessity", {"form": {}, "wait_secs": 5})
        self.assertNotIn("dedupe_key", self.calls[0]["body"])

    # ------------------------------------------------------------------ 提交
    async def test_submit_tools_keep_only_the_receipt_keys(self) -> None:
        out = await self._payload("prefill_pia_form", {"form": {"scenario": "S"}})
        self.assertEqual(self.calls[0]["body"], {
            "type": "pia_prefill", "input": {"scenario": "S"}, "wait_secs": 0})
        self.assertEqual(len(self.calls), 1)  # 不等结果，也就不多打一次
        self.assertEqual(set(out), {"task_id", "flow_type", "status", "reused", "hint"})
        self.assertNotIn("attempt", out)
        self.assertNotIn("priority", out)

    async def test_prereview_puts_base_task_id_into_the_input(self) -> None:
        await self._payload("prereview_compliance", {
            "form": {"form_id": "OA-9"}, "base_task_id": "T-上一单",
            "dedupe_key": "OA-9@v2"})
        self.assertEqual(self.calls[0]["body"], {
            "type": "pia_prereview",
            "input": {"form_id": "OA-9", "base_task_id": "T-上一单"},
            "wait_secs": 0, "dedupe_key": "OA-9@v2"})

    async def test_prereview_without_a_base_leaves_the_key_out(self) -> None:
        await self._payload("prereview_compliance", {"form": {"form_id": "OA-9"}})
        self.assertEqual(self.calls[0]["body"]["input"], {"form_id": "OA-9"})

    # ------------------------------------------------------------------ 取件
    async def test_get_task_result_only_hits_the_result_endpoint(self) -> None:
        out = await self._payload("get_task_result", {"task_id": "T1"})
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0]["path"], "/api/ai/tasks/T1/result")
        self.assertEqual(out["result"], {"answer": "是"})

    # ------------------------------------------------------------------ 钥匙
    async def test_the_callers_key_is_forwarded_verbatim(self) -> None:
        await self._payload("get_task_result", {"task_id": "T1"})
        self.assertEqual(self.calls[0]["api_key"], "")
        await self._rpc({"jsonrpc": "2.0", "id": 9, "method": "tools/call",
                         "params": {"name": "get_task_result",
                                    "arguments": {"task_id": "T2"}}},
                        headers={"X-API-Key": RIGHT})
        self.assertEqual(self.calls[1]["api_key"], RIGHT)

    async def test_the_key_alone_can_come_from_the_query(self) -> None:
        """EventSource 那类不能自定义请求头的客户端走 ``?api_key=``。"""
        await self._rpc({"jsonrpc": "2.0", "id": 9, "method": "tools/call",
                         "params": {"name": "get_task_result",
                                    "arguments": {"task_id": "T3"}}},
                        query=f"?api_key={RIGHT}")
        self.assertEqual(self.calls[0]["api_key"], RIGHT)

    # ------------------------------------------------------------------ 失败
    async def test_an_http_error_reaches_the_model_as_text(self) -> None:
        self.script["/api/ai/tasks/T9/result"] = SelfCallError(404, "任务不存在")
        result = await self._call("get_task_result", {"task_id": "T9"})
        self.assertTrue(result["isError"])
        text = result["content"][0]["text"]
        # SDK 把「没预料的异常」收成一句 Error executing tool <名字>，原文只留在服务端
        # 日志里 —— 那对 Agent 等于什么都没说。所以壳主动翻成 ToolError。
        self.assertIn("HTTP 404", text)
        self.assertIn("任务不存在", text)

    async def test_a_network_failure_reaches_the_model_as_text_too(self) -> None:
        self.script["/api/ai/tasks/T9/result"] = httpx.ConnectError("连接被拒绝")
        self.assertIn("连接被拒绝",
                      (await self._call("get_task_result",
                                        {"task_id": "T9"}))["content"][0]["text"])


# ===========================================================================
# 三、真 HTTP 面 + 真受理接口 + 真 worker
# ===========================================================================
class SurfaceTest(_SurfaceCase):
    #: 这一类要改的环境变量。写完必须还原：``API_KEY`` 留在进程里，同一次运行里后面的
    #: 模块就都拿着这把临时钥匙当默认值 —— 「没配钥匙 = 开发模式放行」那条路被顶掉，
    #: admin/tenant 那几套各跑各的全绿、和这一类拼一起红六条 401。
    _ENV = ("FLOW_DB_URL", "API_KEY", "FLOW_WORKER_CONCURRENCY", "FLOW_POLL_INTERVAL",
            "FLOW_PROGRESS_FLUSH", "FLOW_RUNTIME")

    async def asyncSetUp(self) -> None:
        from api import routers
        from common import runtime, settings, task_db, task_repo

        self.routers = tuple(routers)
        self.tmpdir = tempfile.mkdtemp(prefix="mcp_surface_")
        db_path = os.path.join(self.tmpdir, "mcp.db").replace("\\", "/")
        self._saved_env = {k: os.environ.get(k) for k in self._ENV}
        os.environ["FLOW_DB_URL"] = f"sqlite+aiosqlite:///{db_path}"
        os.environ["API_KEY"] = RIGHT
        os.environ["FLOW_WORKER_CONCURRENCY"] = "2"
        os.environ["FLOW_POLL_INTERVAL"] = "0.05"
        os.environ["FLOW_PROGRESS_FLUSH"] = "0.05"
        os.environ.pop("FLOW_RUNTIME", None)
        # 设置中心那份 5 秒进程缓存里可能还躺着上一个类那份库的值，鉴权读的就是它。
        settings.invalidate()

        self._saved = {k: FLOW_REGISTRY.get(k) for k in _STUBS}
        for key, (answer, output) in _STUBS.items():
            FLOW_REGISTRY[key] = {
                "key": key, "name": key, "description": "mcp surface fixture",
                "input": "json", "api": "", "output": output,
                "build": _make_stub(answer),
            }

        self.rt = await runtime.start_runtime()
        self.task_db, self.task_repo = task_db, task_repo
        await self._start()
        attach(self.app)          # 工具自调用要打的就是这个 app

    async def asyncTearDown(self) -> None:
        from common import runtime, settings

        await self._stop()
        await runtime.stop_runtime(drain_secs=2)
        for key, saved in self._saved.items():
            if saved is None:
                FLOW_REGISTRY.pop(key, None)
            else:
                FLOW_REGISTRY[key] = saved
        for key, saved in self._saved_env.items():
            if saved is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = saved
        settings.invalidate()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def _wait_terminal(self, task_id: str, timeout: float = 15.0):
        row = None
        for _ in range(int(timeout / 0.05)):
            row = await self.task_repo.get(task_id)
            if row is not None and row.status in self.task_db.TERMINAL:
                return row
            await asyncio.sleep(0.05)
        raise AssertionError(f"任务 {task_id} 未在 {timeout}s 内到终态"
                             f"（最后状态 {getattr(row, 'status', None)}）")

    # ------------------------------------------------------------------ 形状
    async def test_the_surface_answers_json_not_a_stream(self) -> None:
        await self._open()
        resp = await self._rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
        self.assertEqual(resp.status_code, 200)
        ctype = resp.headers["content-type"]
        self.assertTrue(ctype.startswith("application/json"), ctype)
        self.assertNotIn("event-stream", ctype)

    async def test_the_mount_path_works_without_the_trailing_slash(self) -> None:
        """客户端配的地址就写到 ``/mcp`` 为止，这一格得是握手而不是 404/405。

        主服务上真量到的是 ``POST /mcp`` → 405：``Mount("/mcp")`` 不收不带斜杠的那一个，
        请求顺着路由表掉到别处去了。对 MCP 客户端而言 405 和「服务没起」长得一模一样。
        """
        resp = await self.client.post(
            MOUNT_PATH,
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": _PROT})
        self.assertEqual(resp.status_code, 200, resp.text[:300])
        self.assertEqual(resp.json()["result"]["serverInfo"]["name"], "pia-compliance")
        # 带斜杠那一格是原来的写法，不能因为补了改写就坏掉。
        await self._open()

    async def test_tools_list_publishes_exactly_four_tools(self) -> None:
        await self._open()
        tools = (await self._check(await self._rpc(
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list"})))["result"]["tools"]
        self.assertEqual([t["name"] for t in tools], list(TOOL_NAMES))
        by_name = {t["name"]: t for t in tools}
        for name, tool in by_name.items():
            self.assertTrue(tool["description"].strip(), name)
            self.assertTrue(tool["title"].strip(), name)
            # 开了 structured_output 会把同一份回执写两遍（text + structuredContent）；
            # 一次预审核回执几十张卡，翻倍的不是字节是钱。
            self.assertNotIn("outputSchema", tool, name)
        self.assertEqual(by_name["judge_pia_necessity"]["inputSchema"]["required"],
                         ["form"])
        self.assertEqual(
            sorted(by_name["judge_pia_necessity"]["inputSchema"]["properties"]),
            ["dedupe_key", "form", "wait_secs"])
        self.assertEqual(
            sorted(by_name["prereview_compliance"]["inputSchema"]["properties"]),
            ["base_task_id", "dedupe_key", "form"])
        self.assertEqual(by_name["get_task_result"]["inputSchema"]["required"],
                         ["task_id"])
        # 表单字段只能写在描述里：那是 Agent 唯一可读的一格。
        self.assertIn("form_id", by_name["judge_pia_necessity"]["description"])

    async def test_a_non_loopback_host_still_gets_through(self) -> None:
        """内网 IP / 域名直连不许被 DNS rebinding 门禁判成非法请求。"""
        resp = await self.client.post(
            f"{MOUNT_PATH}/",
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": _PROT},
            headers={**_HEADERS, "Origin": "http://10.20.30.40:8000",
                     "Host": "10.20.30.40:8000"})
        self.assertEqual(resp.status_code, 200, resp.text[:300])
        self.assertEqual(resp.json()["result"]["serverInfo"]["name"], "pia-compliance")

    # ------------------------------------------------------------------ 往返
    async def test_judge_answers_on_the_spot_with_a_trimmed_result(self) -> None:
        await self._open(headers={"X-API-Key": RIGHT})
        result = await self._call("judge_pia_necessity", {
            "form": {"form_id": "OA-77", "scenario": "员工人脸识别登录"},
            "wait_secs": 10})
        self.assertFalse(result.get("isError"), result)
        payload = json.loads(result["content"][0]["text"])
        self.assertEqual(payload["status"], "succeeded")
        # 对外只给声明过的那一格：诊断步的正文、连同一份 scenario 都不许跟着发。
        self.assertEqual(payload["result"], {"answer": "必要性：是"})
        self.assertNotIn("hint", payload)

    async def test_a_task_id_from_the_surface_is_a_real_task(self) -> None:
        await self._open(headers={"X-API-Key": RIGHT})
        submitted = await self._payload("prefill_pia_form",
                                        {"form": {"scenario": "会员画像"}})
        self.assertEqual(submitted["flow_type"], "pia_prefill")
        self.assertEqual(submitted["status"], self.task_db.PENDING)
        row = await self._wait_terminal(submitted["task_id"])
        self.assertEqual(row.status, self.task_db.SUCCEEDED)

        picked = await self._payload("get_task_result",
                                     {"task_id": submitted["task_id"]})
        self.assertEqual(picked["status"], "succeeded")
        self.assertEqual(picked["result"], {"answer": "预填写：21 项"})
        self.assertNotIn("hint", picked)

    async def test_prereview_carries_the_base_task_into_the_flow_input(self) -> None:
        await self._open(headers={"X-API-Key": RIGHT})
        out = await self._payload("prereview_compliance", {
            "form": {"form_id": "OA-5", "scenario": "客服录音质检"},
            "base_task_id": "T-上一单"})
        row = await self._wait_terminal(out["task_id"])
        # 增量重审那一格是流程入参：搬运由壳做，怎么用它全在流程里。
        self.assertEqual(row.input.get("base_task_id"), "T-上一单")
        self.assertEqual(row.flow_type, "pia_prereview")

    # ------------------------------------------------------------------ 钥匙
    async def test_a_bad_key_surfaces_the_401_from_the_auth_layer(self) -> None:
        await self._open(headers={"X-API-Key": WRONG})
        result = await self._call("get_task_result", {"task_id": "T0"})
        self.assertTrue(result["isError"])
        text = result["content"][0]["text"]
        self.assertIn("HTTP 401", text)
        self.assertIn("Invalid or missing API key", text)

    async def test_anonymous_is_rejected_the_same_way(self) -> None:
        await self._open()
        self.assertIn("HTTP 401", await self._text("get_task_result",
                                                   {"task_id": "T0"}))

    async def test_the_key_can_travel_in_the_query(self) -> None:
        await self._open(query=f"?api_key={RIGHT}")
        text = await self._text("get_task_result", {"task_id": "T0"})
        # 通到了 404 而不是 401 —— 说明这把钥匙确实被转给受理接口认过了。
        self.assertIn("HTTP 404", text)
        self.assertNotIn("401", text)

    async def test_an_unknown_task_says_so(self) -> None:
        await self._open(headers={"X-API-Key": RIGHT})
        result = await self._call("get_task_result", {"task_id": "0" * 32})
        self.assertTrue(result["isError"])
        self.assertIn("HTTP 404", result["content"][0]["text"])


# ===========================================================================
# 四、那只手本身
# ===========================================================================
class SelfCallTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        from mcp_server import selfcall

        self._mod = selfcall
        self._saved_app = selfcall._app

    async def asyncTearDown(self) -> None:
        self._mod._app = self._saved_app

    def _serve(self, status: int, body) -> None:
        app = FastAPI()

        @app.get("/x")
        async def handler():
            return Response(content=json.dumps(body), status_code=status,
                            media_type="application/json")

        self._mod._app = app

    async def test_it_reads_the_envelope_not_just_the_status_code(self) -> None:
        self._serve(200, {"ok": True, "valuetype": "json",
                          "data": {"answer": "是"}, "error": None})
        self.assertEqual(await call_json("GET", "/x"), {"answer": "是"})

    async def test_a_non_object_payload_is_wrapped_not_dropped(self) -> None:
        self._serve(200, {"ok": True, "valuetype": "text", "data": "跑完了"})
        self.assertEqual(await call_json("GET", "/x"), {"data": "跑完了"})

    async def test_200_with_ok_false_is_a_failure(self) -> None:
        self._serve(200, {"ok": False, "valuetype": "object", "data": None,
                          "error": "材料一份都没解析出正文"})
        with self.assertRaises(SelfCallError) as caught:
            await call_json("GET", "/x")
        self.assertIn("材料一份都没解析出正文", str(caught.exception))

    async def test_a_4xx_carries_the_status_and_the_detail(self) -> None:
        self._serve(404, {"detail": "任务不存在"})
        with self.assertRaises(SelfCallError) as caught:
            await call_json("GET", "/x")
        self.assertEqual(caught.exception.status, 404)
        self.assertEqual(caught.exception.detail, "任务不存在")

    async def test_an_unattached_shell_says_what_is_missing(self) -> None:
        self._mod._app = None
        with self.assertRaises(SelfCallError) as caught:
            await call_json("GET", "/x")
        self.assertEqual(caught.exception.status, 0)
        self.assertIn("attach", str(caught.exception))

    def test_the_detail_is_read_from_every_shape_we_actually_get(self) -> None:
        self.assertEqual(_detail_of({"detail": "a"}), "a")
        self.assertEqual(_detail_of({"message": "b"}), "b")
        self.assertEqual(_detail_of({"error": {"msg": "c"}}), "c")
        self.assertIn("other", _detail_of({"other": 1}))  # 认不出的形状兜底成原文


if __name__ == "__main__":
    unittest.main(verbosity=2)
