# -*- coding: utf-8 -*-
"""模型档位公共解析层的测试：一次调用到底打给谁，六层回落要说得出口。

跑法::

    python app/tests/runtime_nodes_test.py

这层是 2026-10-28 从 ``flows/tag_extract`` 里抽出来的。抽出来之前「按节点换档」只有
标签提取一条流程有，其余流程的调用点连 ``model=`` 都不传，业务想在页面上把某一步换
便宜档，改不动。用例盯的是四件事：

1. **回落链**：本节点 → 公共段 → 流程专属设置项 → 设置中心·默认大模型 → ``.env`` →
   代码兜底，每一层都要能在 ``model_from`` 上说出是谁给的（把两层设置都报成「网关
   默认」正是上一轮修掉的那个「我设了怎么没效果」）；
2. **不表态 ≠ 表态成 False**：模型名留空、思考选 follow，都必须继续往下落，尤其是
   没有专属设置项的流程 —— follow 的语义是「别发这个键」，压成 False 会改变请求体；
3. **runtime-only 流程的清单契约**：只列 model/thinking 两段，正文分段一个都不许冒出来
   （否则页面让人改一段程序根本不读的正文）；
4. **调用点真的吃到档位**：把 ``chat_completion`` 替掉，看传进去的 kwargs，而不是只看
   解析函数自己算得对不对。
"""
import os
import sys
import unittest
from unittest import mock

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from common import node_runtime as nr          # noqa: E402
from common import models as md                # noqa: E402
from common import prompt_overrides as po      # noqa: E402
from common import settings as st              # noqa: E402
from flows.badge_qc import prompt_parts as badge_pp  # noqa: E402
from flows.alarm_config import prompt_parts as alarm_pp  # noqa: E402
from flows.text_qc import prompt_parts as text_pp      # noqa: E402


class _Clean(unittest.TestCase):
    """进程缓存清空再用：档位读数只该由这一条用例写进去的东西决定。"""

    def setUp(self):
        self._po = dict(po._vals)
        self._st = dict(st._vals)
        po._vals.clear()
        st._vals.clear()

        def restore():
            po._vals.clear()
            po._vals.update(self._po)
            st._vals.clear()
            st._vals.update(self._st)

        self.addCleanup(restore)


# ---------------------------------------------------------------------------
# 1. 六层回落
# ---------------------------------------------------------------------------

class ModelLayerTest(_Clean):
    def test_node_wins_and_is_named_as_the_source(self):
        with mock.patch.dict(os.environ, {"DASHSCOPE_MODEL": "qwen-max"}):
            name, src = nr.model_layers("qwen3.7-plus", "node", "TAG_LLM_MODEL")
        self.assertEqual((name, src), ("qwen3.7-plus", "node"))

    def test_segment_level_beats_everything_below_it(self):
        st._vals["TAG_LLM_MODEL"] = "qwen3.8-flash"
        name, src = nr.model_layers("qwen3.7-plus", "flow", "TAG_LLM_MODEL")
        self.assertEqual((name, src), ("qwen3.7-plus", "flow"))

    # ---- 请求级档位（宏视在报警报文里点名的 high/mid/low）----

    def test_request_tier_lands_between_segment_and_pinned_model(self):
        """客户点的档在「本节点/公共段」之下、在钉死档之上。

        往下压过 ``DASHSCOPE_VL_MODEL`` 是这条链路的业务口径：那条格是「没点名时吃什么」，
        点名了就不该再吃它。往上让编排台那一格赢是运维口径：页面上写死一个名字是当场
        点名「这一调就发它」，排障与验收时要能压住客户的选择，否则只能改客户的报文。
        """
        st._vals["TIER_HIGH_MODEL"] = "qwen4-max"
        st._vals["DASHSCOPE_VL_MODEL"] = "qwen3.6-plus"
        got = nr.model_layers("", "", "DASHSCOPE_VL_MODEL", vl=True,
                              request_model=nr.tier_model("high"))
        self.assertEqual(got, ("qwen4-max", "request"))
        # 节点/公共段自己表了态，请求里的词就让位
        self.assertEqual(nr.model_layers("qwen3.7-plus", "node", "DASHSCOPE_VL_MODEL",
                                         vl=True, request_model="qwen4-max"),
                         ("qwen3.7-plus", "node"))

    def test_tier_word_without_a_name_is_no_declaration(self):
        """没带档位词时，这一层一个字都不写：识别流程照旧吃钉死档。

        三档对照表的默认名写在 SPEC 里（不在运行时才现编），所以「带了词」和「没带」
        是这条链上唯一的分岔点 —— 没带就往下落，这一层不会把谁挡在后面。
        """
        with mock.patch.dict(os.environ, {"DASHSCOPE_VL_MODEL": "qwen3.6-plus"},
                             clear=True):
            rt = nr.resolve_runtime(model_key="DASHSCOPE_VL_MODEL", vl=True)
            self.assertEqual((rt["model"], rt["model_from"]), ("qwen3.6-plus", "env"))
            # 设了 TIER_HIGH_MODEL 也不会被读到：没带 model_tier 就等于没进这一层
            st._vals["TIER_HIGH_MODEL"] = "qwen4-max"
            self.assertEqual(nr.resolve_runtime(model_key="DASHSCOPE_VL_MODEL", vl=True),
                             rt)

    def test_unknown_tier_word_is_dropped_not_forwarded(self):
        """认不出这三个词就当没带档位：词是客户写的，程序不许拿它当模型名发出去。"""
        self.assertEqual(nr.norm_tier("ultra"), "")
        self.assertEqual(nr.norm_tier("  HIGH "), "high")
        self.assertEqual(nr.norm_tier(None), "")

    def test_tier_is_reported_with_the_settings_key_that_gave_it(self):
        """页面那句「来自 …」要说得出对照表的键，否则改 TIER_HIGH_MODEL 没人信它在跑。"""
        st._vals["TIER_LOW_MODEL"] = "qwen3.8-flash"
        rt = nr.resolve_runtime(model_key="DASHSCOPE_VL_MODEL", vl=True, tier="LOW")
        self.assertEqual((rt["model"], rt["model_from"], rt["model_from_key"], rt["tier"]),
                         ("qwen3.8-flash", "request", "TIER_LOW_MODEL", "low"))

    def test_an_empty_override_is_not_a_declaration(self):
        """节点存了空串 = 「这一层明确说要跟随」，来源不能还算本节点。

        存储层里空串是一次真实覆盖（不是「没写」），但它表达的内容就是往下落；把它
        报成「本节点给的」，页面上就会出现「档位来自本节点，值却是设置中心那个」。
        """
        st._vals["TAG_LLM_MODEL"] = "qwen3.8-flash"
        name, src = nr.model_layers("", "node", "TAG_LLM_MODEL")
        self.assertEqual((name, src), ("qwen3.8-flash", "settings"))

    def test_flow_specific_settings_key_is_named_apart(self):
        st._vals["TAG_LLM_MODEL"] = "qwen3.8-flash"
        st._vals["DASHSCOPE_MODEL"] = "qwen3.7-plus"
        with_key = nr.model_layers("", "", "TAG_LLM_MODEL")
        without_key = nr.model_layers("", "", "")
        self.assertEqual(with_key, ("qwen3.8-flash", "settings"))
        # 没有专属设置项的流程直接落「默认大模型」那一层，不会冒充标签提取那一档
        self.assertEqual(without_key, ("qwen3.7-plus", "global"))

    def test_flow_specific_key_written_in_env_is_that_layer(self):
        """专属键写在 ``.env`` 就说成 .env 那一层，不说成「设置中心」。

        ``.env.example`` 就教人写 ``DASHSCOPE_VL_MODEL=qwen3.8-flash``；把它报成设置中心
        给的，等于把回落链上那一层 ``.env`` 藏起来 —— 业务会去设置中心找一个只写在启动
        文件里的键，然后认定「页面上说的落点没用」。
        """
        with mock.patch.dict(os.environ, {"TAG_LLM_MODEL": "qwen3.8-flash"}):
            name, src = nr.model_layers("", "", "TAG_LLM_MODEL")
        self.assertEqual((name, src), ("qwen3.8-flash", "env"))
        # 写在设置中心仍然算设置中心，两层同时有时设置中心优先
        st._vals["TAG_LLM_MODEL"] = "qwen-max"
        with mock.patch.dict(os.environ, {"TAG_LLM_MODEL": "qwen3.8-flash"}):
            self.assertEqual(nr.model_layers("", "", "TAG_LLM_MODEL"),
                             ("qwen-max", "settings"))

    def test_the_env_layer_names_which_key_it_read(self):
        """落到 .env 时还要说是**哪个** .env 键：识别流程读的是 DASHSCOPE_VL_MODEL。

        页面上那行「来自 .env 的 xxx」只有键名跟着档位一起回，才不至于把视觉档说成
        文本档 —— 回落链上明明写着 ``.env DASHSCOPE_VL_MODEL``，来源却报 DASHSCOPE_MODEL
        的话，业务照着去找就找错那一格。
        """
        with mock.patch.dict(os.environ, {"DASHSCOPE_VL_MODEL": "qwen3.6-plus"},
                             clear=True):
            rt = nr.resolve_runtime(model_key="DASHSCOPE_VL_MODEL", vl=True)
        self.assertEqual((rt["model_from"], rt["model_from_key"]),
                         ("env", "DASHSCOPE_VL_MODEL"))
        self.assertEqual(rt["model"], "qwen3.6-plus")
        with mock.patch.dict(os.environ, {"DASHSCOPE_MODEL": "qwen3.8-flash"},
                             clear=True):
            rt2 = nr.resolve_runtime(model_key="TAG_LLM_MODEL")
        self.assertEqual((rt2["model_from"], rt2["model_from_key"]),
                         ("env", "DASHSCOPE_MODEL"))

    def test_env_is_a_layer_of_its_own(self):
        with mock.patch.dict(os.environ, {"DASHSCOPE_MODEL": "qwen3.8-flash"}):
            name, src = nr.model_layers("", "", "")
        self.assertEqual((name, src), ("qwen3.8-flash", "env"))

    def test_the_last_resort_is_named_default_not_env(self):
        """三层都没有 = 代码兜底，要说成「代码兜底」，不能说成 .env 里配的。"""
        with mock.patch.dict(os.environ, {}, clear=True):
            name, src = nr.model_layers("", "", "")
        self.assertEqual((name, src), ("qwen-max", "default"))

    def test_blank_db_row_does_not_shadow_env(self):
        """设置中心留空是一次删除，不是把 .env 挡在后面的一次空值。"""
        st._vals["DASHSCOPE_MODEL"] = ""
        with mock.patch.dict(os.environ, {"DASHSCOPE_MODEL": "qwen3.8-flash"}):
            name, src = nr.model_layers("", "", "")
        self.assertEqual((name, src), ("qwen3.8-flash", "env"))

    def test_the_settings_layer_names_which_key_it_was(self):
        """两个专属键同名一族，来源里必须带键名。

        标签提取在设置中心有 TAG_LLM_MODEL 和 TAG_LLM_THINKING 两档；页面上只写
        「设置中心」，思考那行就会被读成模型那档。别的流程没有专属键，这两个字段
        留空，来源也就到「默认大模型 / .env / 代码兜底」为止。
        """
        st._vals["TAG_LLM_MODEL"] = "qwen3.8-flash"
        st._vals["TAG_LLM_THINKING"] = "false"
        rt = nr.resolve_runtime(model_key="TAG_LLM_MODEL",
                                thinking_key="TAG_LLM_THINKING")
        self.assertEqual((rt["model_from"], rt["model_from_key"]),
                         ("settings", "TAG_LLM_MODEL"))
        self.assertEqual((rt["thinking_from"], rt["thinking_from_key"]),
                         ("settings", "TAG_LLM_THINKING"))
        own = nr.resolve_runtime(declared_model="qwen3.8-flash", model_source="node")
        self.assertEqual(own["model_from_key"], "")
        self.assertEqual(own["thinking_from_key"], "")


class ThinkingLayerTest(_Clean):
    def test_model_family_that_does_not_accept_the_switch_gets_none(self):
        """qwen-max 收到 enable_thinking 实测会拖到 210 秒并返回非法 JSON：不发。"""
        st._vals["TAG_LLM_THINKING"] = "true"
        sent, src = nr.thinking_layers(True, "node", "qwen-max", "TAG_LLM_THINKING")
        self.assertIsNone(sent)
        # 值不发，但来源照说 —— 账上看得懂「配了思考却没生效」
        self.assertEqual(src, "node")

    def test_explicit_on_off_for_qwen3(self):
        self.assertEqual(nr.thinking_layers(True, "node", "qwen3.8-flash"), (True, "node"))
        self.assertEqual(nr.thinking_layers(False, "flow", "qwen3.8-flash"), (False, "flow"))

    def test_follow_falls_to_the_flow_settings_key(self):
        st._vals["TAG_LLM_THINKING"] = "true"
        sent, src = nr.thinking_layers(None, "default", "qwen3.8-flash",
                                       "TAG_LLM_THINKING")
        self.assertEqual((sent, src), (True, "settings"))

    def test_follow_without_a_settings_key_does_not_send_the_key(self):
        """没有专属思考设置项的流程：follow 就是不发这个键，保持接线前的行为。

        这一条守的是「接线的这一步不许顺手改业务结果」—— 想关思考要在页面上写 off。
        """
        sent, src = nr.thinking_layers(None, "default", "qwen3.8-flash", "")
        self.assertIsNone(sent)
        self.assertEqual(src, "default")

    def test_settings_silence_is_reported_as_default_not_settings(self):
        """设置中心没这一行和「写了关」是两回事，来源要说得出差别。"""
        sent, src = nr.thinking_layers(None, "default", "qwen3.8-flash",
                                       "TAG_LLM_THINKING")
        self.assertFalse(sent)          # SPEC 默认就是关
        self.assertEqual(src, "default")
        st._vals["TAG_LLM_THINKING"] = "false"
        self.assertEqual(nr.thinking_layers(None, "default", "qwen3.8-flash",
                                            "TAG_LLM_THINKING")[1], "settings")


class ModelNameCheckTest(unittest.TestCase):
    def test_empty_is_legal_and_short_names_pass(self):
        self.assertEqual(nr.check_model_name(""), "")
        self.assertEqual(nr.check_model_name(" qwen3.8-flash "), "qwen3.8-flash")

    def test_prose_and_spaces_are_rejected_at_write_time(self):
        for bad in ("通义千问", "qwen max", "qwen-plus, qwen-max"):
            with self.assertRaises(po.PromptConfigError) as got:
                nr.check_model_name(bad)
            self.assertIn("不是模型名", str(got.exception))

    def test_overlong_is_rejected_with_the_length_in_the_message(self):
        with self.assertRaises(po.PromptConfigError) as got:
            nr.check_model_name("qwen" + "x" * 80)
        self.assertIn("超过上限", str(got.exception))

    def test_length_cap_is_the_same_one_the_registry_and_settings_use(self):
        """三处上限必须是同一条，否则清单里登记得进去的名字在编排台选得到、存不进去。

        候选下拉就是从 ``common/models`` 那份清单来的，设置项那六格用的是
        ``settings.MODEL_NAME_PATTERN``。这里以前写死 60，比另外两处窄 4 个字：
        接上候选之前没人碰得到，接上之后就是一条能走通再撞墙的路。
        """
        import re

        cap = md.MAX_NAME_CHARS
        ok = "m" * cap
        too_long = "m" * (cap + 1)
        self.assertEqual(nr.check_model_name(ok), ok)
        self.assertEqual(md.check_name(ok), ok)
        self.assertTrue(re.match(st.MODEL_NAME_PATTERN, ok))
        for check, err in ((nr.check_model_name, po.PromptConfigError),
                           (md.check_name, md.ModelError)):
            with self.assertRaises(err):
                check(too_long)
        self.assertIsNone(re.match(st.MODEL_NAME_PATTERN, too_long))
        # 四条流程各声明各的档位：tag_extract 那两份是自己写的表，不走公共层的默认值，
        # 所以逐条扫，别只验公共层那一处。
        from flows.tag_extract import prompt_parts as tag_pp
        for pp in (text_pp, badge_pp, alarm_pp, tag_pp):
            for n in pp.nodes():
                for r in pp.parts_of(n["node"]):
                    if r.get("kind") == "model":
                        self.assertEqual(r["max_chars"], cap,
                                         f"{pp.__name__} / {n['node']} 的模型名上限和清单不一致")


# ---------------------------------------------------------------------------
# 2. runtime-only 流程的清单契约
# ---------------------------------------------------------------------------

class RuntimeNodesContractTest(_Clean):
    CFG = text_pp._cfg
    TYPE = "text_qc"
    NODES = {"llm.*", "extract", "sensitive_check"}

    def test_node_list_is_the_flow_llm_nodes_plus_a_segment_level(self):
        got = {n["node"] for n in self.CFG.nodes()}
        self.assertEqual(got, self.NODES)
        for n in self.CFG.nodes():
            self.assertTrue(n["label"] and n["desc"], n["node"])
            self.assertEqual(n["kind"], "llm")
            self.assertTrue(n["applies_label"], n["node"])

    def test_only_the_two_runtime_parts_are_offered(self):
        rows = self.CFG.parts_of("extract")
        self.assertEqual([r["key"] for r in rows], ["model", "thinking"])
        for r in rows:
            self.assertTrue(r["runtime"], r["key"])
            self.assertEqual(r["scope"], "runtime")
            self.assertTrue(r["follow_label"], f"{r['key']} 没说跟随落到哪一层")
        self.assertNotIn("persona", [r["key"] for r in rows])

    def test_follow_label_differs_between_the_two_parts(self):
        """模型名往下落还有层，思考不表态是「不发这个键」：一句话不能通用。

        给 thinking 也标「跟随默认大模型」，业务会以为选了 follow 就等于关思考 ——
        实际这一档压根不进请求体。
        """
        rows = {r["key"]: r for r in self.CFG.parts_of("extract")}
        self.assertEqual(rows["model"]["follow_label"], "跟随设置中心 · 默认大模型")
        self.assertIn("不发这个键", rows["thinking"]["follow_label"])

    def test_chain_skips_the_layer_this_flow_does_not_have(self):
        got = self.CFG.runtime_chain()
        self.assertEqual(got[0], "本节点")
        self.assertNotIn("设置中心 TAG_LLM_MODEL", got)   # 这条流程没有专属键
        self.assertIn("设置中心 DASHSCOPE_MODEL（默认大模型）", got)
        self.assertEqual(len(got), 5)
        self.assertEqual(self.CFG.runtime_note(), "")     # 没实测过就别在页面上编

    def test_a_flow_with_its_own_settings_key_has_one_more_layer(self):
        cfg = nr.RuntimeNodes("demo", [{"node": "a", "label": "A"}],
                              model_key="DEMO_MODEL", thinking_key="DEMO_THINKING",
                              runtime_note="这条流程实测换档省一半钱。")
        self.assertIn("设置中心 DEMO_MODEL", cfg.runtime_chain())
        self.assertEqual(len(cfg.runtime_chain()), 6)
        self.assertEqual(cfg.runtime_note(), "这条流程实测换档省一半钱。")
        rows = {r["key"]: r for r in cfg.parts_of("a")}
        self.assertEqual(rows["model"]["follow_label"], "跟随设置中心 DEMO_MODEL")
        self.assertEqual(rows["thinking"]["follow_label"], "跟随设置中心 DEMO_THINKING")

    def test_unknown_node_is_rejected_not_ignored(self):
        with self.assertRaises(KeyError):
            self.CFG.parts_of("qc_score")        # 这一步不打模型，不在清单里
        with self.assertRaises(po.PromptConfigError):
            self.CFG.validate("qc_score", "model", "qwen3.8-flash")

    def test_unknown_part_is_rejected(self):
        with self.assertRaises(po.PromptConfigError) as got:
            self.CFG.validate("extract", "persona", "你是质检员")
        self.assertIn("没有「persona」这一段", str(got.exception))

    def test_write_read_round_trip_through_the_override_cache(self):
        po._vals[(self.TYPE, "llm.*", "model")] = "qwen3.7-plus"
        self.assertEqual(self.CFG.node_model("extract"), "qwen3.7-plus")
        row = {r["key"]: r for r in self.CFG.parts_of("extract")}["model"]
        self.assertEqual(row["source"], "flow")
        self.assertEqual(row["inherited_from"], "llm.*")
        # 本节点那一份压过公共段
        po._vals[(self.TYPE, "extract", "model")] = "qwen3.8-flash"
        self.assertEqual(self.CFG.node_model("extract"), "qwen3.8-flash")
        self.assertEqual(self.CFG.resolved_runtime("extract")["model_from"], "node")

    def test_unspecified_node_falls_to_env_default(self):
        """用户要的那条规则：这一段没指定过任何东西 → 落 .env 的默认大模型。"""
        with mock.patch.dict(os.environ, {"DASHSCOPE_MODEL": "qwen3.8-flash"}):
            rt = self.CFG.resolved_runtime("extract")
        self.assertEqual((rt["model"], rt["model_from"]), ("qwen3.8-flash", "env"))

    def test_preview_says_there_is_no_editable_body(self):
        with mock.patch.dict(os.environ, {"DASHSCOPE_MODEL": "qwen3.8-flash"}):
            p = self.CFG.preview("extract")
        self.assertEqual(p["system"], "")
        self.assertEqual(p["overridden"], [])
        self.assertIn("没有可改的分段", p["note"])
        self.assertEqual(p["runtime"]["model"], "qwen3.8-flash")
        with self.assertRaises(KeyError):
            self.CFG.preview("qc_score")

    def test_validate_normalises_and_rejects(self):
        self.assertEqual(self.CFG.validate("extract", "model", " qwen3.8-flash "),
                         "qwen3.8-flash")
        self.assertEqual(self.CFG.validate("extract", "model", ""), "")
        self.assertEqual(self.CFG.validate("extract", "thinking", "off"), "off")
        with self.assertRaises(po.PromptConfigError):
            self.CFG.validate("extract", "thinking", "maybe")


class OtherFlowsDeclarationTest(unittest.TestCase):
    """另外两条流程各自的节点名必须和步骤名一致，否则编排台点不到。"""

    def test_badge_qc_declares_its_only_llm_step(self):
        self.assertEqual({n["node"] for n in badge_pp.nodes()}, {"llm.*", "extract"})

    def test_alarm_config_declares_the_two_llm_steps(self):
        self.assertEqual({n["node"] for n in alarm_pp.nodes()},
                         {"llm.*", "semantic", "understand", "clarify_time"})

    def test_flow_type_matches_the_package_name(self):
        """flow_type 就是表里的 flow_type 列，写错了覆盖行永远读不到（静默失效）。"""
        self.assertEqual(text_pp.FLOW_TYPE, "text_qc")
        self.assertEqual(badge_pp.FLOW_TYPE, "badge_qc")
        self.assertEqual(alarm_pp.FLOW_TYPE, "alarm_config")

    def test_every_flow_can_answer_the_chains_question(self):
        """接口按约定名字找 ``runtime_chain`` / ``runtime_note``；缺一个页面就说错话。

        页面不再自己写「本节点 → 公共段 → TAG_LLM_MODEL → …」那串字：三条新流程根本
        没有 TAG_LLM_MODEL 这一层，照抄就是把业务往一个不存在的设置项上引。
        """
        for mod in (text_pp, badge_pp, alarm_pp):
            self.assertTrue(callable(mod.runtime_chain), mod.FLOW_TYPE)
            self.assertTrue(callable(mod.runtime_note), mod.FLOW_TYPE)
            self.assertGreaterEqual(len(mod.runtime_chain()), 5, mod.FLOW_TYPE)


class TagExtractChainStillSaysItsOwnLayers(unittest.TestCase):
    """标签提取委托公共层以后，那条链上多出来的两层专属设置项仍要说得出名字。"""

    def test_six_layers_and_a_measured_note(self):
        from flows.tag_extract import prompt_parts as tag_pp

        chain = tag_pp.runtime_chain()
        self.assertEqual(len(chain), 6)
        self.assertIn("设置中心 TAG_LLM_MODEL", chain)
        self.assertIn("设置中心 DASHSCOPE_MODEL（默认大模型）", chain)
        self.assertIn("实测", tag_pp.runtime_note())


# ---------------------------------------------------------------------------
# 3. 调用点真的吃到档位
# ---------------------------------------------------------------------------

class _CaptureCall(_Clean):
    """替掉 ``chat_completion``，看 kwargs；不打模型、不花钱。

    替的名字只有一个，替的位置有两种：流程自己直接调 ``chat_completion`` 的，替流程模块
    里那个名字；经公共层 ``model_json`` 调的（文本质检 / 工牌质检 —— 那段「调 → 解析 →
    降级」以前两条流程各抄一份，现在并成一份），流程模块里已经没有 ``chat_completion``
    了，得替 ``common.llm_client`` 里的。这类事正是接线之后最容易悄悄失效的地方，所以
    两种位置都留在这一个 harness 里，而不是各写一套。
    """

    MODULE = None
    CALL = "chat_completion"
    VIA_CLIENT = False      # True = 这一条流程经公共层 model_json 打模型

    def capture(self, coro):
        import asyncio

        from common import llm_client

        seen: dict = {}

        async def fake(system, user, **kw):
            seen.update(kw)
            seen["system"] = system
            return "{}"

        target = llm_client if self.VIA_CLIENT else self.MODULE
        with mock.patch.object(target, self.CALL, fake), \
                mock.patch.dict(os.environ, {"DASHSCOPE_API_KEY": "k"}):
            asyncio.run(coro)
        return seen


class TextQcWiringTest(_CaptureCall):
    MODULE = None      # 延迟到 setUp：顶层 import 流程模块会把发现流程的动作提前
    VIA_CLIENT = True

    def setUp(self):
        super().setUp()
        from flows.text_qc import steps
        type(self).MODULE = steps

    def test_extract_takes_the_node_tier(self):
        po._vals[("text_qc", "extract", "model")] = "qwen3.7-plus"
        with mock.patch.dict(os.environ, {"DASHSCOPE_MODEL": "qwen3.8-flash"}):
            seen = self.capture(self.MODULE.extract({"receive_text": "客户：看看GL8"}))
        self.assertEqual(seen["model"], "qwen3.7-plus")

    def test_two_steps_can_take_two_different_tiers(self):
        """整条流程一起吃一档 → 逐步各吃一档，是这次改动唯一要证明的事。"""
        po._vals[("text_qc", "extract", "model")] = "qwen3.7-plus"
        po._vals[("text_qc", "sensitive_check", "model")] = "qwen3.8-flash"
        ctx = {"receive_text": "客户：看看GL8",
               "extract": {"participants": [], "topics": [], "summary": "x"}}
        with mock.patch.dict(os.environ, {"DASHSCOPE_MODEL": "qwen-max"}):
            a = self.capture(self.MODULE.extract(ctx))
            b = self.capture(self.MODULE.sensitive_check(ctx))
        self.assertEqual(a["model"], "qwen3.7-plus")
        self.assertEqual(b["model"], "qwen3.8-flash")

    def test_unspecified_falls_to_env_and_thinks_nothing(self):
        """没配过的步骤：模型落 .env，且不发 enable_thinking（接线前后请求体一致）。"""
        with mock.patch.dict(os.environ, {"DASHSCOPE_MODEL": "qwen3.8-flash"}):
            seen = self.capture(self.MODULE.extract({"receive_text": "客户：看看GL8"}))
        self.assertEqual(seen["model"], "qwen3.8-flash")
        self.assertIsNone(seen["enable_thinking"])

    def test_explicit_off_on_the_segment_reaches_the_client(self):
        po._vals[("text_qc", "llm.*", "thinking")] = "off"
        with mock.patch.dict(os.environ, {"DASHSCOPE_MODEL": "qwen3.8-flash"}):
            seen = self.capture(self.MODULE.extract({"receive_text": "客户：看看GL8"}))
        self.assertIs(seen["enable_thinking"], False)


class BadgeQcWiringTest(_CaptureCall):
    MODULE = None
    VIA_CLIENT = True

    def setUp(self):
        super().setUp()
        from flows.badge_qc import steps
        type(self).MODULE = steps

    def test_extract_takes_the_node_tier(self):
        po._vals[("badge_qc", "extract", "model")] = "qwen3.7-plus"
        with mock.patch.dict(os.environ, {"DASHSCOPE_MODEL": "qwen3.8-flash"}):
            seen = self.capture(self.MODULE.extract({"asr": "客服: 您好"}))
        self.assertEqual(seen["model"], "qwen3.7-plus")


class AlarmConfigWiringTest(_CaptureCall):
    """alarm_core 同时被流程和同步接口用：档位只能由流程这一侧传进来。

    这里替的是 ``alarm_core.chat_completion``（步骤自己不直接打模型，中间隔着一层共享
    核心），所以不用 :meth:`_CaptureCall.capture` 那套按模块替的写法。
    """

    def _run(self, coro, model: str = "qwen-max"):
        import asyncio

        from common import alarm_core

        seen: dict = {}

        async def fake(system, user, **kw):
            seen.update(kw)
            return ('{"understood": true, "supported": true, '
                    '"scene": "家庭", "summary": "s"}')

        # ALARM_LLM_THINKING 在这里显式留空：这台机器的 .env 万一写着 true，
        # 「默认关」那两条断言会红在环境上而不是红在代码上。
        with mock.patch.object(alarm_core, "chat_completion", fake), \
                mock.patch.dict(os.environ, {"DASHSCOPE_API_KEY": "k",
                                             "DASHSCOPE_MODEL": model,
                                             "ALARM_LLM_THINKING": ""}):
            asyncio.run(coro)
        return seen

    @staticmethod
    def _box_env(model: str):
        """把这两格钉死在环境上：这台机器的 .env 可能写着别的模型，读数就跟着漂。"""
        return mock.patch.dict(os.environ, {"DASHSCOPE_MODEL": model,
                                            "ALARM_LLM_THINKING": ""})

    def test_understand_passes_the_tier_into_alarm_core(self):
        from flows.alarm_config import steps

        po._vals[("alarm_config", "understand", "model")] = "qwen3.7-plus"
        seen = self._run(steps.understand({"text": "家里有宠物就提醒我"}))
        self.assertEqual(seen["model"], "qwen3.7-plus")

    def test_alarm_core_defaults_keep_the_old_request(self):
        """接口 /api/ai/intent 那条路不传档位：两个键都留在默认上。"""
        import asyncio

        from common import alarm_core

        seen: dict = {}

        async def fake(system, user, **kw):
            seen.update(kw)
            return '{"understood": true, "supported": true, "summary": "s"}'

        with mock.patch.object(alarm_core, "chat_completion", fake), \
                mock.patch.dict(os.environ, {"DASHSCOPE_API_KEY": "k",
                                             "DASHSCOPE_MODEL": "qwen3.8-flash"}):
            st._vals.pop("DASHSCOPE_MODEL", None)
            asyncio.run(alarm_core.extract_intent("晚上10点后提醒我有人进门"))
        self.assertIsNone(seen.get("model"))
        self.assertIsNone(seen.get("enable_thinking"))

    # ---- 12-08：配置链路那两步必须**明确说关**思考 ----------------------------
    #
    # 慢的根因不是排队（台上量的排队 P90=1 秒），是这个键压根没发：qwen3.8-flash 的默认
    # 就是开思考，同一句「周六周日全天，出现陌生人就叫人，别管猫狗和车辆」先想 5,134 个
    # token、60.9 秒，而真正答题的正文只有 261 个。识别链路早就关了（ALARM_VL_THINKING），
    # 这两条断言钉的是「配置链路不再吃模型默认」。

    def test_understand_declares_thinking_off_without_any_setting(self):
        from flows.alarm_config import steps

        seen = self._run(steps.understand({"text": "家里有宠物就提醒我"}),
                         model="qwen3.8-flash")
        self.assertIs(seen["enable_thinking"], False, seen)

    def test_both_llm_steps_read_that_box(self):
        # 调用点吃的是 llm_args 那一份，两步都得关上；漏一步等于那一半时间还在
        with self._box_env("qwen3.8-flash"):
            self.assertIs(alarm_pp.llm_args("understand")["enable_thinking"], False)
            self.assertIs(alarm_pp.llm_args("clarify_time")["enable_thinking"], False)

    def test_the_box_can_turn_it_back_on(self):
        with self._box_env("qwen3.8-flash"):
            st._vals["ALARM_LLM_THINKING"] = "true"
            rt = alarm_pp.resolved_runtime("understand")
        self.assertIs(rt["thinking"], True, rt)
        self.assertEqual(rt["thinking_from"], "settings", rt)
        self.assertEqual(rt["thinking_from_key"], "ALARM_LLM_THINKING", rt)

    def test_the_node_override_beats_the_box(self):
        with self._box_env("qwen3.8-flash"):
            po._vals[("alarm_config", "understand", "thinking")] = "on"
            self.assertIs(alarm_pp.llm_args("understand")["enable_thinking"], True)
            self.assertIs(alarm_pp.llm_args("clarify_time")["enable_thinking"], False)

    def test_a_model_that_ignores_the_switch_still_gets_no_key(self):
        """qwen-max 收到这个参数实测拖到 210 秒并回非法 JSON：不认就一个字都不发。"""
        with self._box_env("qwen-max"):
            self.assertIsNone(alarm_pp.llm_args("understand")["enable_thinking"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
