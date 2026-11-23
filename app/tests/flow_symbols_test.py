# -*- coding: utf-8 -*-
"""节点相关方法解析测试：清单对不对、行号能不能直接替换、越界文件拦不拦得住。

跑法::

    python app/tests/flow_symbols_test.py

分两块：
  * 纯解析（``common.flow_symbols``）—— 拿真实流程（badge_qc / alarm_recognize）当样本，
    不碰接口也不碰数据库；
  * 接口往返（``/api/flow/symbols`` + ``/api/flow/save_code``）—— 用临时流程包
    ``flows/_fs_probe_tmp/``，改的是这个临时文件，仓库里真实的 steps.py 一个字节都不动。
"""
import ast
import os
import shutil
import sys
import tempfile
import unittest
from unittest.async_case import IsolatedAsyncioTestCase

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from common import flow_symbols  # noqa: E402
from flows import FLOW_REGISTRY, get_flow  # noqa: E402

TMP_KEY = "_fs_probe_tmp"
TMP_DIR = os.path.join(_APP_ROOT, "flows", TMP_KEY)
TMP_REL = f"flows/{TMP_KEY}/steps.py"

TMP_SRC = '''"""临时探针流程：只为验证「节点相关方法逐个保存」。"""
from flows.engine import Flow, StepResult, step

_HINT_WORDS = ["探针", "临时"]


def _hint() -> str:
    return "/".join(_HINT_WORDS)


@step(desc="探针步骤：引用同文件 helper 与常量")
async def probe(ctx: dict) -> StepResult:
    return StepResult.success({"hint": _hint(), "words": _HINT_WORDS})


def build_flow() -> Flow:
    return Flow("探针流程").add(probe)
'''


def _names(items: list[dict]) -> set[str]:
    return {it["name"] for it in items}


def _of(type_: str, step_name: str) -> list[dict]:
    return flow_symbols.node_symbols(get_flow(type_)().find_step(step_name))["items"]


def _ensure_tmp_pkg() -> None:
    """临时探针流程落盘（editable_file 要求文件真实存在）。"""
    os.makedirs(TMP_DIR, exist_ok=True)
    with open(os.path.join(TMP_DIR, "__init__.py"), "w", encoding="utf-8") as f:
        f.write("from .steps import build_flow\n")
    with open(os.path.join(TMP_DIR, "steps.py"), "w", encoding="utf-8") as f:
        f.write(TMP_SRC)


class SymbolsParseTest(unittest.TestCase):
    """真实流程的清单：该列的都在，不该列的别混进来。"""

    def test_step_itself_comes_first(self) -> None:
        items = _of("alarm_recognize", "receive_alarm")
        self.assertEqual(items[0]["role"], "step")
        self.assertEqual(items[0]["name"], "receive_alarm")
        self.assertEqual(items[0]["depth"], 0)

    def test_same_file_helper_and_const(self) -> None:
        items = _of("badge_qc", "extract")
        names = _names(items)
        self.assertIn("_mock_extract", names)      # 同文件私有 helper
        self.assertIn("EXTRACT_SYSTEM", names)     # 同文件常量（提示词）
        self.assertIn("MOCK_EXTRACT", names)       # 隔一层的常量（_mock_extract 用的）
        by_name = {it["name"]: it for it in items}
        self.assertFalse(by_name["_mock_extract"]["external"])
        self.assertEqual(by_name["_mock_extract"]["via"], ["extract"])

    def test_cross_file_dependency(self) -> None:
        items = _of("alarm_recognize", "perceive_image")
        by_name = {it["name"]: it for it in items}
        self.assertIn("perceive", by_name)
        dep = by_name["perceive"]
        self.assertTrue(dep["external"])
        self.assertEqual(dep["file"], "common/alarm_core.py")
        self.assertEqual(dep["role"], "dependency")
        self.assertEqual(dep["via"], ["perceive_image"])
        # 外部文件里的常量不能叫「同文件常量」：风险提示的写法全靠这个分类
        # 11-23 之前这里钉的是 SUPPORTED_EVENTS —— 那份清单被 validate_perception/match 引用，
        # 所以在这条链上。事件值域放开之后这条链不再读它（只剩 supported_events() 给提示词填
        # 写法示例），落进来的是同一文件里的 EVENT_MAX_COUNT：**这个变化本身就是验收点** ——
        # 识别链里再没有一处拿清单削标签。
        self.assertEqual(by_name["EVENT_MAX_COUNT"]["role"], "external_const")
        self.assertTrue(by_name["EVENT_MAX_COUNT"]["external"])
        self.assertNotIn("SUPPORTED_EVENTS", by_name,
                         "感知链重新引用那份清单，就是有人把值域又装回去了")

    def test_framework_and_stdlib_not_listed(self) -> None:
        for type_, step_name in (("alarm_recognize", "receive_alarm"), ("badge_qc", "asr")):
            files = {it["file"] for it in _of(type_, step_name)}
            self.assertNotIn("flows/engine.py", files)
            self.assertNotIn("common/result.py", files)
            self.assertTrue(all(f.startswith(("flows/", "common/")) for f in files))
            names = _names(_of(type_, step_name))
            self.assertNotIn("StepResult", names)
            self.assertNotIn("json", names)

    def test_assembly_is_listed(self) -> None:
        for type_, step_name in (("alarm_recognize", "match_rules"), ("badge_qc", "qc_score")):
            items = _of(type_, step_name)
            assembly = [it for it in items if it["role"] == "assembly"]
            self.assertEqual([it["name"] for it in assembly], ["build_flow"])
            self.assertEqual(assembly[0]["file"], f"flows/{type_}/steps.py")

    def test_ranges_match_the_source_on_disk(self) -> None:
        """行号范围必须能整段取回源码，且装饰器算在范围内：save_code 靠这个区间替换。"""
        for type_, step_name in (("badge_qc", "extract"), ("alarm_recognize", "perceive_image"),
                                 ("text_qc", "sensitive_check"), ("alarm_config", "understand")):
            for it in _of(type_, step_name):
                lines = it["code"].split("\n")
                head = lines[0].strip()
                if it["kind"] == "const":
                    self.assertTrue(head and not head.startswith(("@", "def ")), it["key"])
                else:
                    # 取回的那一段必须真的含定义那一行。判据不写「装饰器的下一行就是 def」：
                    # desc 一长就得换行，装饰器本来可以写好几行，那条判据会把合法写法当成损坏。
                    node = next(n for n in ast.parse(it["code"]).body
                            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)))
                    self.assertTrue(
                        lines[node.lineno - 1].strip().startswith(
                            ("def ", "async def ", "class ")),
                        f'{it["name"]} 范围内没取到定义那一行: {lines[:3]}')
                    self.assertTrue(head.startswith(("@", "def ", "async def ", "class ")),
                                    f'{it["name"]} 范围起点不是装饰器也不是定义: {head}')
                with open(os.path.join(_APP_ROOT, it["file"]), encoding="utf-8-sig") as fp:
                    disk = fp.read().split("\n")
                self.assertEqual(disk[it["lineno"] - 1: it["end"]], lines, it["key"])
                compile(it["code"], it["file"], "exec")

    def test_shared_with_marks_common_files(self) -> None:
        items = _of("alarm_recognize", "perceive_image")
        dep = next(it for it in items if it["name"] == "perceive")
        self.assertEqual(dep["shared_with"], ["alarm_config", "alarm_recognize"])
        step_it = items[0]
        self.assertEqual(step_it["shared_with"], ["alarm_recognize"])

    def test_unknown_step_returns_error(self) -> None:
        out = flow_symbols.node_symbols(get_flow("badge_qc")().find_step("不存在的步骤"))
        self.assertEqual(out["items"], [])
        self.assertIn("error", out)

    def test_editable_file_guards(self) -> None:
        self.assertIsNotNone(flow_symbols.editable_file("flows/badge_qc/steps.py"))
        self.assertIsNotNone(flow_symbols.editable_file("common/alarm_core.py"))
        for bad in ("", "api/flow.py", "flows/engine.py", "common/task_db.py",
                    "flows/badge_qc/__init__.py", "flows/__init__.py",
                    "../app/common/alarm_core.py", "common/alarm_core.txt",
                    "common/not_here.py", "flows/../common/alarm_core.py",
                    "/etc/passwd", "common/__pycache__/alarm_core.py"):
            self.assertIsNone(flow_symbols.editable_file(bad), bad)
        self.assertEqual(flow_symbols.module_of_file("common/alarm_core.py"), "common.alarm_core")

    def test_reload_order_puts_dependency_first(self) -> None:
        order = flow_symbols.reload_order("common.llm_client")
        self.assertEqual(order[0], "common.llm_client")
        self.assertLess(order.index("common.alarm_core"),
                        order.index("flows.alarm_recognize.steps"))
        self.assertNotIn("flows", order)  # 包 __init__ 不能刷：重跑会按缓存盖回旧 build
        self.assertTrue(all(not m.startswith("api.") for m in order))

    def test_consumers_split_reloadable_and_restart(self) -> None:
        got = flow_symbols.consumers_of("common.alarm_core")
        self.assertIn("flows.alarm_recognize.steps", got["reloadable"])
        self.assertTrue(all(m.startswith("api.") for m in got["other"]))
        # 流程包 __init__ 由注册表回绑兜住，不能混进「需要重启」那桶里吓用户
        steps = flow_symbols.consumers_of("flows.alarm_config.steps")
        self.assertEqual(steps["packages"], ["flows.alarm_config"])
        self.assertEqual(steps["other"], [])
        self.assertEqual(steps["reloadable"], [])


class SymbolsApiTest(IsolatedAsyncioTestCase):
    """接口往返：临时流程包当靶子，验证「按符号定位 → 保存 → 热重载」这条链。"""

    async def asyncSetUp(self) -> None:
        import httpx

        from common import runtime

        self.tmpdir = tempfile.mkdtemp(prefix="flow_symbols_api_")
        os.environ["FLOW_DB_URL"] = "sqlite+aiosqlite:///" + os.path.join(
            self.tmpdir, "s.db").replace("\\", "/")
        os.environ.pop("API_KEY", None)  # 没配密钥 = 鉴权直通，测试不关心门

        _ensure_tmp_pkg()
        import importlib

        mod = importlib.import_module(f"flows.{TMP_KEY}.steps")
        FLOW_REGISTRY[TMP_KEY] = {
            "key": TMP_KEY, "name": TMP_KEY, "description": "probe",
            "input": "text", "api": "", "build": mod.build_flow,
        }
        self.rt = await runtime.start_runtime()

        from fastapi import FastAPI

        from api import routers

        app = FastAPI()
        for r in routers:
            app.include_router(r)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://svc", timeout=30,
        )

    async def asyncTearDown(self) -> None:
        import importlib

        await self.client.aclose()
        from common import runtime

        await runtime.stop_runtime(drain_secs=2)
        FLOW_REGISTRY.pop(TMP_KEY, None)
        for name in (f"flows.{TMP_KEY}.steps", f"flows.{TMP_KEY}"):
            sys.modules.pop(name, None)
        shutil.rmtree(TMP_DIR, ignore_errors=True)
        importlib.invalidate_caches()

    @staticmethod
    def _read_src() -> str:
        with open(os.path.join(TMP_DIR, "steps.py"), encoding="utf-8") as f:
            return f.read()

    async def _items(self) -> list[dict]:
        resp = await self.client.get(f"/api/flow/symbols?type={TMP_KEY}&step=probe")
        body = resp.json()
        assert body.get("ok"), body
        return body["data"]["items"]

    async def test_symbols_lists_helper_const_and_assembly(self) -> None:
        items = await self._items()
        self.assertEqual(_names(items), {"probe", "_hint", "_HINT_WORDS", "build_flow"})
        self.assertEqual(items[0]["role"], "step")
        self.assertTrue(all(it["file"] == TMP_REL for it in items))

    async def test_save_one_symbol_only_touches_its_range(self) -> None:
        items = {it["name"]: it for it in await self._items()}
        hint = items["_hint"]
        new_code = 'def _hint() -> str:\n    return "改过的探针"'
        resp = await self.client.post("/api/flow/save_code", json={
            "type": TMP_KEY, "step": "probe", "file": hint["file"],
            "symbol": "_hint",
            "lineno": hint["lineno"], "end": hint["end"], "code": new_code,
        })
        body = resp.json()
        self.assertTrue(body.get("ok"), body)
        src = self._read_src()
        self.assertIn("改过的探针", src)
        # 只换 _hint 这一段：步骤、常量、装配函数都还在原处
        for keep in ("async def probe", "_HINT_WORDS = ", "def build_flow"):
            self.assertIn(keep, src)
        self.assertIn("probe", body["data"]["file"])

    async def test_reload_picks_up_the_new_helper(self) -> None:
        items = {it["name"]: it for it in await self._items()}
        step_it = items["probe"]
        resp = await self.client.post("/api/flow/save_code", json={
            "type": TMP_KEY, "step": "probe", "file": TMP_REL, "symbol": "probe",
            "lineno": step_it["lineno"], "end": step_it["end"],
            "code": '@step(desc="探针步骤：换了返回值")\n'
                    'async def probe(ctx: dict) -> StepResult:\n'
                    '    return StepResult.success({"hint": "新helper"})\n'
                    '\n\nasync def probe_alias(ctx: dict) -> StepResult:\n'
                    '    return probe(ctx)',
        })
        self.assertTrue(resp.json().get("ok"), resp.json())
        fn = FLOW_REGISTRY[TMP_KEY]["build"]().find_step("probe")
        out = await fn({})
        self.assertEqual(out.data["hint"], "新helper")

    async def test_bad_file_and_range_are_rejected(self) -> None:
        items = {it["name"]: it for it in await self._items()}
        for bad in ("api/flow.py", "flows/engine.py", "../../etc/passwd"):
            resp = await self.client.post("/api/flow/save_code", json={
                "type": TMP_KEY, "step": "probe", "file": bad,
                "lineno": 1, "end": 2, "code": "x = 1",
            })
            self.assertFalse(resp.json()["ok"], bad)
        resp = await self.client.post("/api/flow/save_code", json={
            "type": TMP_KEY, "step": "probe", "file": TMP_REL,
            "lineno": items["probe"]["lineno"], "end": 9999, "code": "def probe(ctx): ...",
        })
        self.assertIn("行号越界", resp.json()["error"])
        self.assertNotIn("def probe(ctx): ...", self._read_src())

    async def test_syntax_error_is_rejected_before_writing(self) -> None:
        items = {it["name"]: it for it in await self._items()}
        before = self._read_src()
        resp = await self.client.post("/api/flow/save_code", json={
            "type": TMP_KEY, "step": "probe", "file": TMP_REL,
            "lineno": items["_hint"]["lineno"], "end": items["_hint"]["end"],
            "code": "def _hint( :\n    pass",
        })
        self.assertIn("语法错误", resp.json()["error"])
        self.assertEqual(self._read_src(), before)

    async def test_symbol_check_blocks_stale_range(self) -> None:
        """带 symbol 时双向核对：区间不是它的定义 / 新代码没定义它，都不许写。"""
        items = {it["name"]: it for it in await self._items()}
        before = self._read_src()
        wrong_slot = {
            "type": TMP_KEY, "step": "probe", "file": TMP_REL,
            "lineno": items["_hint"]["lineno"], "end": items["_hint"]["end"],
            "symbol": "_HINT_WORDS", "code": '_HINT_WORDS = ["x"]',
        }
        resp = await self.client.post("/api/flow/save_code", json=wrong_slot)
        self.assertIn("不是 _HINT_WORDS 的定义", resp.json()["error"])
        resp = await self.client.post("/api/flow/save_code", json={
            **wrong_slot, "symbol": "_hint", "code": "def other(): ...",
        })
        self.assertIn("没有定义 _hint", resp.json()["error"])
        self.assertEqual(self._read_src(), before)

    async def test_unknown_step_gives_clear_error(self) -> None:
        resp = await self.client.get(f"/api/flow/symbols?type={TMP_KEY}&step=没这一步")
        body = resp.json()
        self.assertFalse(body["ok"])
        self.assertIn("没这一步", body["error"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
