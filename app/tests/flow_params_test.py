# -*- coding: utf-8 -*-
"""流程预设参数（``flow_params``）的测试：一个变量值，能不能同时到 prompt 和校验器。

跑法::

    python app/tests/flow_params_test.py

这一层守的是一条底线：**变量是可选的，没配就等于没改**。业务一个变量都没建时，13 个
结点拼出来的 prompt 必须和评审过的那份逐字节一样 —— 这条要是守不住，加这层功能本身就
是一次全量改 prompt 的风险。其余用例都围着它转：

1. **替换的形状**：只替已定义的 ``{名字}``；正文里当例子写的 JSON 花括号不许被误伤；
   没定义的引用原样留着（空操作），而不是让 ``str.format`` 抛 KeyError 炸掉跑了一半的任务；
2. **同源**：值域里写 ``{品牌名}`` → 合并视图和 group prompt 拿到的是同一个填过值的字符串；
3. **覆盖**：单次任务的 ``params`` 盖过预设，且盖值不同的并发任务不会共用一份维度缓存；
4. **写侧护栏**：撞程序占位符、值里再套占位符、别名指向不存在／密钥类，都在保存时被拒；
5. **删除守卫与状况播报**：还有正文引用就不许删；引用了却没定义的变量必须在接口里报出来。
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
from common import prompt_overrides as po  # noqa: E402
from common import settings as st  # noqa: E402
from flows.tag_extract import prompt_parts as pp  # noqa: E402
from flows.tag_extract import rules  # noqa: E402

FT = pp.FLOW_TYPE


class _Mem(unittest.TestCase):
    """直接写进程缓存，不碰 DB —— 读侧的四个入口（``of`` / ``prompt_values`` /
    ``input_defaults`` / ``effective_prompt_values``）读的都是这一份。"""

    def setUp(self):
        self._saved = dict(fpr._rows)
        fpr._rows.clear()
        pp._DIM_CACHE.clear()
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        fpr._rows.clear()
        fpr._rows.update(self._saved)
        pp._DIM_CACHE.clear()
        fpr.invalidate()

    def put(self, name, value="", kind="prompt", binds_to="", label="", note=""):
        fpr._rows[(FT, name)] = {"kind": kind, "value": value, "label": label,
                                 "note": note, "binds_to": binds_to}
        fpr._bump()
        pp._DIM_CACHE.clear()


# ---------------------------------------------------------------------------
# 1. 替换的形状
# ---------------------------------------------------------------------------

class SubstituteTest(unittest.TestCase):
    def test_no_variable_is_a_noop(self):
        """没定义任何变量时，替换必须原样返回同一个字符串对象。"""
        raw = "取值范围：{未提及} 或 {GL8陆尊车主}，例子 {\"id\": \"x\"}"
        self.assertIs(pp.substitute(raw, {}), raw)

    def test_only_defined_names_are_filled(self):
        got = pp.substitute("{品牌名}｜{门店名}｜{未提及}", {"品牌名": "GL8陆尊"})
        self.assertEqual(got, "GL8陆尊｜{门店名}｜{未提及}")

    def test_json_examples_are_not_refs(self):
        """提示词里的 JSON 例子（带引号、冒号、空格）不算变量引用，别被当变量替掉。"""
        raw = '{"items": [{"id": "1669", "value": "GL8"}]}'
        self.assertEqual(pp.substitute(raw, {"items": "X", "id": "Y"}), raw)


# ---------------------------------------------------------------------------
# 2. 三类参数的读侧语义
# ---------------------------------------------------------------------------

class ReadSideTest(_Mem):
    def test_kinds_do_not_leak_into_each_other(self):
        self.put("品牌名", "GL8陆尊")
        self.put("order_id", "PRESET-1", kind="input")
        self.put("cur_model", kind="alias", binds_to="runtime:extract.*.model")
        self.assertEqual(fpr.prompt_values(FT), {"品牌名": "GL8陆尊"})
        self.assertEqual(fpr.input_defaults(FT), {"order_id": "PRESET-1"})
        self.assertEqual(fpr.prompt_names(FT), ("品牌名",))
        # 别名和入参都不进 prompt：它们没有「值要填进正文」这层含义
        self.assertNotIn("cur_model", fpr.effective_prompt_values(FT))
        self.assertNotIn("order_id", fpr.effective_prompt_values(FT))

    def test_of_groups_by_kind_then_by_name(self):
        self.put("门店名", "人民广场店")
        self.put("品牌名", "GL8陆尊")
        self.put("biz_key", "K1", kind="input")
        self.assertEqual([(r["name"], r["kind"]) for r in fpr.of(FT)],
                         [("品牌名", "prompt"), ("门店名", "prompt"), ("biz_key", "input")])


# ---------------------------------------------------------------------------
# 3. 覆盖与缓存版本
# ---------------------------------------------------------------------------

class OverrideTest(_Mem):
    def test_request_override_wins_and_reset_restores(self):
        self.put("品牌名", "预设值")
        token = fpr.set_request_params({"品牌名": "本次值"}, FT)
        try:
            self.assertEqual(fpr.effective_prompt_values(FT)["品牌名"], "本次值")
        finally:
            fpr.reset_request_params(token)
        self.assertEqual(fpr.effective_prompt_values(FT)["品牌名"], "预设值")

    def test_strict_drops_undefined_names(self):
        """严格口径（跑任务用）把没定义的键滤掉：传了也不会有任何一段引用它，
        留着只会让人以为「传了就生效」。"""
        self.put("品牌名", "预设值")
        token = fpr.set_request_params({"品牌名": "本次值", "没这个变量": "X"}, FT)
        try:
            self.assertEqual(fpr.request_params(), {"品牌名": "本次值"})
        finally:
            fpr.reset_request_params(token)

    def test_lenient_keeps_everything(self):
        """预览口径（试还没保存的值）必须留着未知键，否则「填了个和没填一样」。"""
        token = fpr.set_request_params({"还没建的变量": "X"}, FT, strict=False)
        try:
            self.assertEqual(fpr.request_params(), {"还没建的变量": "X"})
        finally:
            fpr.reset_request_params(token)

    def test_digest_follows_the_override(self):
        """同一进程里两条任务带不同覆盖值时，维度缓存的键必须不同 ——
        不然后跑的那条会读到前一条的值域。"""
        self.put("品牌名", "预设值")
        base = fpr.params_digest(FT)
        t1 = fpr.set_request_params({"品牌名": "甲"}, FT)
        d1 = fpr.params_digest(FT)
        fpr.reset_request_params(t1)
        t2 = fpr.set_request_params({"品牌名": "乙"}, FT)
        d2 = fpr.params_digest(FT)
        fpr.reset_request_params(t2)
        self.assertEqual(len({base, d1, d2}), 3)


# ---------------------------------------------------------------------------
# 4. 渲染接线：变量真的进了 prompt，且没配时逐字节不变
# ---------------------------------------------------------------------------

class RenderTest(_Mem):
    def setUp(self):
        super().setUp()
        self._saved_po = dict(po._vals)
        po._vals.clear()
        self.addCleanup(self._restore_po)

    def _restore_po(self):
        po._vals.clear()
        po._vals.update(self._saved_po)
        pp._DIM_CACHE.clear()

    def test_baseline_prompt_untouched_without_variables(self):
        """一条变量都没建时，拼装结果必须还是业务评审过的那份文本。"""
        system, user = rules.build_group_prompt("need", "[1] 客户：贵")
        self.assertIn("你是绝对客观的文本分析机器", system)
        self.assertIn("【维度定义】", user)
        self.assertNotIn("{品牌名}", system + user)

    def test_text_part_variable_reaches_prompt(self):
        self.put("品牌名", "GL8陆尊")
        po._vals[(FT, "extract.*", "red_lines")] = "只谈{品牌名}，别的一概不提。"
        pp._DIM_CACHE.clear()
        system, _ = rules.build_group_prompt("need", "[1] 客户：贵")
        self.assertIn("只谈GL8陆尊", system)

    def test_dim_values_and_validator_share_one_filled_string(self):
        """值域里写 ``{品牌名}``：prompt 的「取值要求」和校验器判的是同一份填完的文本。
        这里用的是 money 组 —— 1672 这个维度只在那一组的 prompt 里出现。"""
        self.put("品牌名", "GL8陆尊")
        po._vals[(FT, "dim:1672", "values")] = "未提及|{品牌名}车主|其他品牌"
        pp._DIM_CACHE.clear()
        got = pp.get_dim("1672")
        self.assertEqual(got["values"], ["未提及", "GL8陆尊车主", "其他品牌"])
        _system, user = rules.build_group_prompt("money", "[1] 客户：贵")
        self.assertIn("GL8陆尊车主", user)

    def test_unfilled_ref_is_reported_not_swallowed(self):
        """正文引用了参数页上没有的变量：替换是空操作，必须能从接口口径里看见它，
        不然模型收到的就是字面的花括号，而没人知道。"""
        po._vals[(FT, "extract.*", "red_lines")] = "只谈{门店名}。"
        pp._DIM_CACHE.clear()
        names = {w["name"] for w in pp.unresolved_refs()}
        self.assertIn("门店名", names)


# ---------------------------------------------------------------------------
# 5. 写侧护栏
# ---------------------------------------------------------------------------

class GuardTest(unittest.TestCase):
    RESERVED = ("dialogue", "ids")

    def test_name_reserves_program_placeholders(self):
        self.assertIn("程序要往里填内容", fpr.name_error("dialogue", self.RESERVED))
        self.assertEqual(fpr.name_error("品牌名", self.RESERVED), "")

    def test_name_shape(self):
        for bad in ("1品牌", "_x", "__decision__", "", "带 空格", "a" * 33):
            self.assertNotEqual(fpr.name_error(bad, self.RESERVED), "", bad)

    def test_value_shape(self):
        self.assertIn("超过上限", fpr.value_error("prompt", "字" * (fpr.MAX_VALUE_CHARS + 1)))
        self.assertIn("只有别名类才有指向",
                      fpr.value_error("prompt", "v", binds_to="settings:X"))
        self.assertIn("必须指明指向", fpr.value_error("alias", ""))
        self.assertIn("settings:键名", fpr.value_error("alias", "", binds_to="bogus"))

    def test_value_cannot_contain_program_placeholder(self):
        """变量的值是最终文本，不参与二次替换；值里写 ``{dialogue}`` 只会让人以为能填对话。"""
        self.assertIn("程序的占位符",
                      fpr.value_error("prompt", "看 {dialogue} 这一段", reserved=self.RESERVED))

    def test_var_ref_regex_is_the_shape_used_everywhere(self):
        """名字形状、引用扫描、值里占位符检测三处共用一个形状，写法漂了会当场暴露。"""
        self.assertEqual(fpr.VAR_REF_RE.findall("用{品牌名}谈 {\"id\": 1}"), ["品牌名"])


API_KEY = "***"


class ParamsApiTest(IsolatedAsyncioTestCase):
    """/api/flow/config/params 全链路（sqlite 临时库，不打模型）。"""

    async def asyncSetUp(self):
        from httpx import ASGITransport, AsyncClient

        from common import task_db

        self._saved = dict(fpr._rows)
        self._saved_po = dict(po._vals)
        fpr._rows.clear()
        po._vals.clear()
        pp._DIM_CACHE.clear()
        db_path = os.path.join(tempfile.mkdtemp(prefix="fp_api_"), "fp.db")
        os.environ["FLOW_DB_URL"] = "sqlite+aiosqlite:///" + db_path.replace("\\", "/")
        os.environ["API_KEY"] = API_KEY
        os.environ["FLOW_RUNTIME"] = "off"
        await task_db.init_db()
        await fpr.load(force=True)
        await po.load(force=True)

        from fastapi import FastAPI

        from api import routers

        app = FastAPI()
        for r in routers:
            app.include_router(r)
        self.client = AsyncClient(transport=ASGITransport(app=app),
                                  base_url="http://svc",
                                  headers={"X-API-Key": API_KEY}, timeout=30)

    async def asyncTearDown(self):
        from common import task_db

        await self.client.aclose()
        await task_db.dispose_db()
        fpr._rows.clear()
        fpr._rows.update(self._saved)
        po._vals.clear()
        po._vals.update(self._saved_po)
        pp._DIM_CACHE.clear()
        os.environ.pop("FLOW_DB_URL", None)
        os.environ.pop("API_KEY", None)
        await fpr.load(force=True)
        await po.load(force=True)

    async def put(self, body: dict) -> dict:
        resp = await self.client.put("/api/flow/config/params", json=body)
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    async def put_prompt(self, body: dict) -> dict:
        """提示词段走另一个接口（``/api/flow/config/prompt``）：变量名能不能出现在那段
        正文里，是那次保存的校验之一。"""
        resp = await self.client.put("/api/flow/config/prompt", json=body)
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    async def get(self, url: str) -> dict:
        resp = await self.client.get(url)
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    async def test_round_trip_and_reference_count(self):
        r = await self.put({"type": FT, "name": "品牌名", "kind": "prompt",
                            "value": "GL8陆尊", "label": "主推车型"})
        self.assertTrue(r["ok"], r.get("error"))
        # 默认正文里没有 {品牌名}，所以刚建上时引用数是 0、且出现在「没人用」清单里
        self.assertEqual(r["data"]["refs"], 0)
        listed = (await self.get(f"/api/flow/config/params?type={FT}"))["data"]
        self.assertEqual([p["name"] for p in listed["params"]], ["品牌名"])
        self.assertEqual(listed["vars"], ["品牌名"])
        self.assertEqual(listed["unreferenced"], ["品牌名"])
        # 有一段真引用了它 → 引用数由后端现算，页面不自己数
        await self.put_prompt({"type": FT, "node": "extract.*", "part": "red_lines",
                               "content": "只谈{品牌名}，别的一概不提。"})
        again = (await self.get(f"/api/flow/config/params?type={FT}"))["data"]
        self.assertGreater(again["params"][0]["refs"], 0)
        self.assertEqual(again["unreferenced"], [])

    async def test_reserved_name_rejected_on_write(self):
        r = await self.put({"type": FT, "name": "dialogue", "kind": "prompt", "value": "x"})
        self.assertFalse(r["ok"])
        self.assertIn("占位符", r["error"])

    async def test_alias_to_missing_node_rejected(self):
        """别名指到不存在的节点上，页面永远是一行空值 —— 在写侧就拒。"""
        r = await self.put({"type": FT, "name": "cur_model", "kind": "alias",
                            "binds_to": "runtime:no_such_node.model"})
        self.assertFalse(r["ok"])
        self.assertIn("没有节点", r["error"])

    async def test_alias_resolves_and_never_stores_a_copy(self):
        """别名落库后 value 恒为空，页面上那个值每次现取 —— 存副本就是第二份事实。"""
        r = await self.put({"type": FT, "name": "cur_model", "kind": "alias",
                            "binds_to": "runtime:extract.*.model"})
        self.assertTrue(r["ok"], r.get("error"))
        self.assertEqual(r["data"]["value"], "")
        self.assertNotEqual(r["data"]["resolved"]["value"], "")
        listed = (await self.get(f"/api/flow/config/params?type={FT}"))["data"]
        self.assertEqual(listed["params"][0]["resolved"]["source"],
                         r["data"]["resolved"]["source"])

    async def test_alias_to_secret_key_rejected(self):
        """密钥只写不读：别名指过去也只能回显一句「已配置」，放在候选里像在诱导抄密钥。"""
        secret = next(k for k, v in st.SPEC.items() if v.get("kind") == "secret")
        r = await self.put({"type": FT, "name": "k", "kind": "alias",
                            "binds_to": f"settings:{secret}"})
        self.assertFalse(r["ok"])
        self.assertIn("密钥", r["error"])
        listed = (await self.get(f"/api/flow/config/params?type={FT}"))["data"]
        self.assertNotIn(f"settings:{secret}", [t["binds_to"] for t in listed["alias_targets"]])

    async def test_input_default_is_registered_without_a_flow_field(self):
        """入参默认值只登记字段名和默认值；字段本身是不是这条流程认的，对着 steps.py
        现扫出来的清单说 —— 扫不出来的（比如步骤自己的输出名）不能当成提交入参。"""
        listed = (await self.get(f"/api/flow/config/params?type={FT}"))["data"]
        self.assertIn("text", listed["input_fields"])
        self.assertNotIn("merge_extraction", listed["input_fields"])

    async def test_delete_guard_and_release(self):
        await self.put({"type": FT, "name": "门店名", "kind": "prompt", "value": "人民广场店"})
        await self.put_prompt({"type": FT, "node": "extract.*", "part": "red_lines",
                               "content": "只谈{门店名}，别的一概不提。"})
        resp = await self.client.delete(f"/api/flow/config/params?type={FT}&name=门店名")
        j = resp.json()
        self.assertFalse(j["ok"])
        self.assertIn("引用", j["error"])
        # 把那几段改成不带变量的写法之后才能删：删掉之后替换是空操作，
        # 正文会原样留着 {门店名}，这种「静默少一块」要在写侧拦住。
        await self.put_prompt({"type": FT, "node": "extract.*", "part": "red_lines",
                               "content": "只谈预设车型，别的一概不提。"})
        resp = await self.client.delete(f"/api/flow/config/params?type={FT}&name=门店名")
        self.assertTrue(resp.json()["ok"], resp.json().get("error"))

    async def test_dangling_reported_in_nodes_and_params(self):
        """正文写了没定义的变量：nodes 和 params 两个接口报的是同一份，说法只有一处来源。

        直接往进程缓存塞这一行，模拟「护栏上线前就存下的覆盖」—— 新建那段现在会被
        :meth:`test_text_part_with_unknown_brace_rejected_on_write` 那条路当场拒掉。
        """
        po._vals[(FT, "extract.*", "red_lines")] = "只谈{门店名}，别的一概不提。"
        pp._DIM_CACHE.clear()
        nodes = (await self.get(f"/api/flow/config/nodes?type={FT}"))["data"]["params"]
        listed = (await self.get(f"/api/flow/config/params?type={FT}"))["data"]
        self.assertEqual({w["name"] for w in nodes["dangling"]},
                         {w["name"] for w in listed["dangling"]})
        self.assertIn("门店名", {w["name"] for w in listed["dangling"]})

    async def test_text_part_with_unknown_brace_rejected_on_write(self):
        """文本段保存时就知道「这个名字还没建」：当场给说法，而不是等业务跑一条任务
        发现模型收到了字面的花括号。"""
        r = await self.put_prompt({"type": FT, "node": "extract.*", "part": "red_lines",
                                   "content": "只谈{门店名}。"})
        self.assertFalse(r["ok"], "未定义变量的文本段应当被拒")
        self.assertIn("门店名", r["error"])
        # 建上变量之后，同一段就能存了
        await self.put({"type": FT, "name": "门店名", "kind": "prompt", "value": "人民广场店"})
        r2 = await self.put_prompt({"type": FT, "node": "extract.*", "part": "red_lines",
                                    "content": "只谈{门店名}。"})
        self.assertTrue(r2["ok"], r2.get("error"))

    async def test_preview_accepts_unsaved_value(self):
        """预览允许试还没保存的值 —— 否则「先看看填进去长什么样」这个动作做不了。"""
        await self.put({"type": FT, "name": "门店名", "kind": "prompt", "value": "人民广场店"})
        await self.put_prompt({"type": FT, "node": "extract.*", "part": "red_lines",
                               "content": "只谈{门店名}，别的一概不提。"})
        resp = await self.client.post("/api/flow/config/prompt/preview",
                                      json={"type": FT, "node": "extract_base",
                                            "params": {"门店名": "徐家汇店"}})
        j = resp.json()
        self.assertTrue(j["ok"], j.get("error"))
        self.assertIn("只谈徐家汇店", j["data"]["system"])
        self.assertNotIn("人民广场店", j["data"]["system"])
        # 不带 params 时读的就是落库那份
        plain = (await self.client.post("/api/flow/config/prompt/preview",
                                        json={"type": FT, "node": "extract_base"})).json()
        self.assertIn("只谈人民广场店", plain["data"]["system"])

    async def test_slots_are_the_anchor_of_the_screen(self):
        """参数那一屏的主轴是「正文里留了哪些空」，不是参数表里有几行。

        判据反过来的后果实测过：一条变量都没建的业务看到三栏「0 个」，读不出这一屏跟
        自己的流程有什么关系。所以 ``slots`` 由生效正文现算，且形状固定到这几点：
        名字、建没建、现在填的值、用在哪几段。
        """
        await self.put({"type": FT, "name": "品牌名", "kind": "prompt", "value": "GL8陆尊"})
        await self.put_prompt({"type": FT, "node": "extract.*", "part": "red_lines",
                               "content": "只谈{品牌名}，别的一概不提。"})
        listed = (await self.get(f"/api/flow/config/params?type={FT}"))["data"]
        hit = [s for s in listed["slots"] if s["name"] == "品牌名"]
        self.assertEqual(len(hit), 1, listed["slots"])
        self.assertTrue(hit[0]["defined"])
        self.assertEqual(hit[0]["value"], "GL8陆尊")
        # 公共段一改，每个提取结点的生效正文都带上这个空：引用清单是逐个结点现读的，
        # 「用在 N 段」里的 N 因此会比业务想的大，但那是事实而不是重复计数。
        self.assertIn(("extract.*", "red_lines"), [(r["node"], r["part"]) for r in hit[0]["refs"]])
        self.assertTrue(all(r["node"].startswith("extract") for r in hit[0]["refs"]),
                        [r["node"] for r in hit[0]["refs"]])
        # 引用它的段被改写掉之后，这个空自己就消失了：清单跟着正文走，不留残行
        await self.put_prompt({"type": FT, "node": "extract.*", "part": "red_lines",
                               "content": "只谈预设车型。"})
        after = (await self.get(f"/api/flow/config/params?type={FT}"))["data"]
        self.assertNotIn("品牌名", [s["name"] for s in after["slots"]])
        # 但这一行还建着，所以得单独列进 orphans：不列出来，「1 个」和空位清单就对不上
        self.assertEqual(after["orphans"], ["品牌名"])

    async def test_program_placeholders_never_appear_as_slots(self):
        """``{对话}`` ``{值域}`` 那批由程序运行时覆盖回去，列成空位等于骗人去填。"""
        listed = (await self.get(f"/api/flow/config/params?type={FT}"))["data"]
        self.assertTrue(listed["reserved"], "默认正文里就该有程序占位符")
        self.assertFalse(set(listed["reserved"]) & {s["name"] for s in listed["slots"]})

    async def test_slot_written_but_undefined_reads_back_as_undefined(self):
        """正文写了空、参数页还没建这一行：slots 里 ``defined=False``，值取空串。

        前端靠这个区分「要填值」和「先建一行」两种提示，后端不留第二种说法。
        """
        po._vals[(FT, "extract.*", "red_lines")] = "只谈{门店名}，别的一概不提。"
        pp._DIM_CACHE.clear()
        listed = (await self.get(f"/api/flow/config/params?type={FT}"))["data"]
        hit = [s for s in listed["slots"] if s["name"] == "门店名"]
        self.assertEqual(len(hit), 1, listed["slots"])
        self.assertFalse(hit[0]["defined"])
        self.assertEqual(hit[0]["value"], "")
        # 和 dangling 报的同一个事实，两处不能各说各话
        self.assertIn("门店名", {w["name"] for w in listed["dangling"]})

    async def test_slots_of_a_flow_without_any_prompt_config_is_empty(self):
        """没开放提示词的流程：slots 回空清单而不是报错（前端靠这个空态引导去提示词）。"""
        listed = (await self.get("/api/flow/config/params?type=text_qc"))["data"]
        self.assertEqual(listed["slots"], [])
        self.assertEqual(listed["orphans"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
