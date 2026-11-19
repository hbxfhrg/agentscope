# -*- coding: utf-8 -*-
"""流程自动发现 / 重扫测试：新加的流程目录能不能不重启就挂进看板。

跑法::

    python app/tests/flow_discovery_test.py

背景：Windows 上 uvicorn 的 reload 是关的，而流程发现过去只在 import ``flows`` 时
跑一次 —— 「新增一个流程」和「重启服务」被绑死，编排台下拉里就一直看不见它
（tag_extract 上线时就是这么踩空的）。现在发现动作抽进 ``flows.discover_flows()``，
接口 ``POST /api/flow/rescan`` 随时再跑一次。

测的是那三条规矩：只增不删、已有 key 不动实现、坏目录只炸自己。
探针流程写在 ``flows/zz_probe_flow/``，tearDown 连目录带注册表一起还原。
"""
import importlib
import os
import shutil
import sys
import unittest
from unittest.async_case import IsolatedAsyncioTestCase

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from flows import FLOW_REGISTRY, discover_flows, get_flow, list_flows  # noqa: E402

PROBE_KEY = "zz_probe_flow"
PROBE_DIR = os.path.join(_APP_ROOT, "flows", PROBE_KEY)
QUIET_KEY = "_zz_quiet_probe"          # 下划线开头的目录不算流程
QUIET_DIR = os.path.join(_APP_ROOT, "flows", QUIET_KEY)

PROBE_INIT = '''"""临时探针流程：验证「服务不重启也能把新流程挂进来」。"""
from .steps import build_flow

FLOW_META = {"name": "探针流程", "description": "临时探针", "input": "text"}

__all__ = ["build_flow", "FLOW_META"]
'''

PROBE_STEPS = '''from flows.engine import Flow, StepResult, step


@step(desc="探针节点")
async def probe(ctx: dict) -> StepResult:
    return StepResult.success({"echo": ctx.get("text", "")}, valuetype="text")


def build_flow() -> Flow:
    return Flow("探针流程").add(probe)
'''

# 故意在 import 阶段炸掉：模拟「新流程代码没写完就放进目录」
BROKEN_INIT = '''from .steps import build_flow  # noqa: F401

raise RuntimeError("探针流程故意炸给你看")
'''

QUIET_INIT = '''from .steps import build_flow

__all__ = ["build_flow"]
'''


def _write_pkg(directory: str, init_src: str, steps_src: str = PROBE_STEPS) -> None:
    """把一个探针流程包落盘（清掉字节码缓存，否则新目录可能扫不到）。"""
    os.makedirs(directory, exist_ok=True)
    for name, src in (("__init__.py", init_src), ("steps.py", steps_src)):
        with open(os.path.join(directory, name), "w", encoding="utf-8") as f:
            f.write(src)
    importlib.invalidate_caches()


class DiscoverFlowsTest(unittest.TestCase):
    """``discover_flows()`` 的规矩：增补、不动旧的、失败隔离。"""

    def setUp(self) -> None:
        # 注册表是进程级全局，其它测试模块也在往里塞假流程，逐个用例前后快照还原
        self._registry = dict(FLOW_REGISTRY)

    def tearDown(self) -> None:
        for d in (PROBE_DIR, QUIET_DIR):
            shutil.rmtree(d, ignore_errors=True)
        importlib.invalidate_caches()
        FLOW_REGISTRY.clear()
        FLOW_REGISTRY.update(self._registry)
        for name in [k for k in sys.modules
                     if k.startswith(f"flows.{PROBE_KEY}") or k.startswith(f"flows.{QUIET_KEY}")]:
            sys.modules.pop(name, None)

    # ------------------------------------------------------------------ 新增
    def test_new_package_is_registered_by_rescan(self) -> None:
        self.assertNotIn(PROBE_KEY, FLOW_REGISTRY)
        _write_pkg(PROBE_DIR, PROBE_INIT)

        report = discover_flows()

        self.assertIn(PROBE_KEY, report["added"])
        entry = FLOW_REGISTRY[PROBE_KEY]
        self.assertEqual(entry["name"], "探针流程")       # FLOW_META 生效
        self.assertEqual(entry["description"], "临时探针")
        self.assertEqual(entry["input"], "text")          # 不写 input 才默认 file
        self.assertEqual(entry["api"], "")
        # 挂进来就能立刻用：编排台点它是同一份 build_flow，不用重启
        self.assertIsNotNone(get_flow(PROBE_KEY)().find_step("probe"))

    def test_meta_defaults_when_package_exposes_no_meta(self) -> None:
        _write_pkg(PROBE_DIR, "from .steps import build_flow\n")
        discover_flows()
        entry = FLOW_REGISTRY[PROBE_KEY]
        self.assertEqual(entry["name"], PROBE_KEY)        # 没写 FLOW_META 就用目录名
        self.assertEqual(entry["input"], "file")          # 默认需要文件

    def test_underscore_package_is_not_a_flow(self) -> None:
        """下划线开头的目录留给内部/临时包（flow_symbols_test 的探针就在这类里）。"""
        _write_pkg(QUIET_DIR, QUIET_INIT)
        report = discover_flows()
        self.assertNotIn(QUIET_KEY, FLOW_REGISTRY)
        self.assertNotIn(QUIET_KEY, report["added"] + report["kept"] + report["skipped"])

    # ------------------------------------------------------------------ 幂等
    def test_second_scan_adds_nothing(self) -> None:
        _write_pkg(PROBE_DIR, PROBE_INIT)
        first = discover_flows()
        self.assertIn(PROBE_KEY, first["added"])

        before = dict(FLOW_REGISTRY)
        again = discover_flows()

        self.assertEqual(again["added"], [])
        self.assertIn(PROBE_KEY, again["kept"])
        self.assertEqual(FLOW_REGISTRY, before)           # 扫第二遍一个字节都不该变

    def test_existing_entry_is_not_rebound(self) -> None:
        """已有流程的实现不能被重扫换掉 —— 改代码走 save_code，那条路有占用检查。"""
        build = FLOW_REGISTRY["badge_qc"]["build"]
        discover_flows()
        self.assertIs(FLOW_REGISTRY["badge_qc"]["build"], build)

    def test_ghost_key_survives_rescan(self) -> None:
        """目录里已经没有、但注册表里有的 key 不许被扫掉（只增不删）。"""
        FLOW_REGISTRY["ghost_flow"] = {
            "key": "ghost_flow", "name": "ghost", "description": "",
            "input": "text", "api": "", "build": lambda: None,
        }
        discover_flows()
        self.assertIn("ghost_flow", FLOW_REGISTRY)

    # ------------------------------------------------------------------ 失败隔离
    def test_broken_package_fails_only_itself(self) -> None:
        _write_pkg(PROBE_DIR, BROKEN_INIT)

        report = discover_flows()

        self.assertIn(PROBE_KEY, report["failed"])
        self.assertIn("RuntimeError", report["failed"][PROBE_KEY])
        self.assertNotIn(PROBE_KEY, report["added"])
        self.assertNotIn(PROBE_KEY, FLOW_REGISTRY)
        # 半成品流程不该拖垮注册表：别的流程一个都没少
        self.assertTrue({"badge_qc", "text_qc"} <= set(FLOW_REGISTRY))

        # 修好之后点一次重扫就能补上（失败没进注册表，所以每次都重试）
        _write_pkg(PROBE_DIR, PROBE_INIT)
        second = discover_flows()
        self.assertIn(PROBE_KEY, second["added"])
        self.assertNotIn(PROBE_KEY, second["failed"])

    def test_shipped_flows_are_all_discovered(self) -> None:
        """仓库自带的流程必须个个能导入 —— 有一个炸了，看板就少一个入口。"""
        report = discover_flows()
        self.assertEqual(report["failed"], {}, "有流程目录导入失败")
        for key in ("badge_qc", "text_qc", "alarm_config", "alarm_recognize",
                    "passenger_flow", "tag_extract", "asr_transcribe",
                    "pia_necessity", "pia_prefill", "pia_prereview"):
            self.assertIn(key, FLOW_REGISTRY)

    def test_unshipped_flows_lose_only_the_board_entry(self) -> None:
        """PIA 三条本项目不接：入口清单里不该有，但提交和执行照旧。

        隐藏动的是 ``list_flows()`` 这一份，不是 ``FLOW_REGISTRY`` —— 任务表里跑过的
        行、worker 认领、``app/mcp_server/`` 那三个工具（本部署不挂 /mcp，包还在）都按
        注册表查，把目录删掉等于连账一起切。
        """
        keys = {f["key"] for f in list_flows()}
        for pia in ("pia_necessity", "pia_prefill", "pia_prereview"):
            self.assertIn(pia, FLOW_REGISTRY, "流程本体还在，历史任务才查得到")
            self.assertNotIn(pia, keys, "看板入口该撤下来")
            self.assertIsNotNone(get_flow(pia), "撤的是入口，不是 build_flow")

    def test_text_input_flows_each_say_what_to_paste(self) -> None:
        """吃文本的流程每条自己说「贴什么」：这几条要贴的东西根本不一样。

        以前运行台写死一句「粘贴待质检文本」，报警那条（要 JSON 报文）和标签提取那条
        （要整段对话）读到的都是别家的话。
        """
        hinted = {f["key"]: f.get("input_hint", "") for f in list_flows()
                  if f["input"] == "text"}
        self.assertTrue(hinted, "清单里没有吃文本的流程了？")
        for key, hint in hinted.items():
            self.assertTrue(hint.strip(), f"{key} 没写 input_hint")
        self.assertGreater(len(set(hinted.values())), 1, "几条流程共用一句话，等于没分")


class RescanApiTest(IsolatedAsyncioTestCase):
    """接口往返：``POST /api/flow/rescan`` 给前端的那份账对不对。

    只挂 ``api.flow`` 这一个 router（鉴权那层在 flow_api_test 里覆盖），
    也不启动 worker —— 重扫不碰任务表。
    """

    async def asyncSetUp(self) -> None:
        import httpx
        from fastapi import FastAPI

        from api import flow as flow_api

        self._registry = dict(FLOW_REGISTRY)
        app = FastAPI()
        app.include_router(flow_api.router)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://svc", timeout=10,
        )

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        shutil.rmtree(PROBE_DIR, ignore_errors=True)
        importlib.invalidate_caches()
        FLOW_REGISTRY.clear()
        FLOW_REGISTRY.update(self._registry)
        for name in [k for k in sys.modules if k.startswith(f"flows.{PROBE_KEY}")]:
            sys.modules.pop(name, None)

    async def test_rescan_returns_the_new_list(self) -> None:
        self.assertNotIn(PROBE_KEY, FLOW_REGISTRY)
        _write_pkg(PROBE_DIR, PROBE_INIT)

        resp = await self.client.post("/api/flow/rescan")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["ok"], body.get("error"))
        data = body["data"]

        self.assertIn(PROBE_KEY, data["added"])
        self.assertEqual(data["total"], len(FLOW_REGISTRY))
        # 前端拿 flows 直接刷下拉，不用再请求一次 /api/flow/list
        self.assertIn(PROBE_KEY, [f["key"] for f in data["flows"]])

    async def test_rescan_twice_over_http_is_quiet(self) -> None:
        _write_pkg(PROBE_DIR, PROBE_INIT)
        await self.client.post("/api/flow/rescan")

        data = (await self.client.post("/api/flow/rescan")).json()["data"]

        self.assertEqual(data["added"], [])
        self.assertEqual(data["failed"], {})
        self.assertIn(PROBE_KEY, data["kept"])
        self.assertIn(PROBE_KEY, [f["key"] for f in data["flows"]])


if __name__ == "__main__":
    unittest.main(verbosity=2)
