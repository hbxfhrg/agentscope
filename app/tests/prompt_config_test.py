# -*- coding: utf-8 -*-
"""提示词分段覆盖配置的测试：改了这一段，prompt 和校验器是不是真的同时跟上。

跑法::

    python app/tests/prompt_config_test.py

这一层要守住的只有一件事：**业务方改一次，两下游同生效**。当初把 3.1 万字 prompt 拆成
流程，就是因为「写给人看的规则」和「程序据以判定的规则」是两份东西，改一边、忘一边
就出现「我明明加了取值，它非说不符合取值范围」。现在两份并成一份（生效维度视图），
所以用例全部围绕这条主线：

1. **优先级**：节点 > 段级（``extract.*``）> 代码默认；空串是一次真实覆盖，删除才回落；
2. **写入校验**：模板少占位符、值域漏「未提及」、同义词归到值域外，都在保存时被拒 ——
   这些错留到跑任务时才发现，一次是 13 个模型调用、几毛钱、十几分钟；
3. **同源**：改值域 → prompt 的「取值要求」和 ``repair_items`` 的判定一起变；改条数上限
   → 「条数要求」和裁剪一起变；改 1669 车型清单 → 竞品禁词跟着变；
4. **指纹**：``quality`` 里能看到这一组是按哪版 prompt 跑的、哪些段被谁改过；
5. **接口**：nodes / 取段 / 保存 / 预览 / 回落 全链路（sqlite 临时库，不打模型）。
"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock
from unittest.async_case import IsolatedAsyncioTestCase

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from common import prompt_overrides as po  # noqa: E402
from common import prompt_template as pt  # noqa: E402
from common import settings as st  # noqa: E402
from common.llm_client import FALLBACK_VL_MODEL  # noqa: E402
from flows.tag_extract import prompt_parts as pp  # noqa: E402
from flows.tag_extract import rules  # noqa: E402

DIALOG = """
客户：我想看看GL8，预算大概二十多万吧。
员工：我们有GL8陆尊和全新GL8陆尊，您是要燃油的还是新能源的？
客户：我在考虑插混，另外也看了腾势D9，那个便宜些。
员工：插混我们现在没有现车，增程的倒是有。
客户：增程也行，另外君越和君威我都想比比看。
""".strip()


class _Cache(unittest.TestCase):
    """直接往进程缓存里塞覆盖，不碰 DB —— 纯规则用例这样最快也最干净。"""

    def setUp(self):
        self._saved = dict(po._vals)
        po._vals.clear()
        pp._DIM_CACHE.clear()
        self.addCleanup(self._restore)

    def _restore(self):
        po._vals.clear()
        po._vals.update(self._saved)
        pp._DIM_CACHE.clear()

    def put(self, node: str, part: str, content: str) -> None:
        po._vals[(pp.FLOW_TYPE, node, part)] = content
        pp._DIM_CACHE.clear()


# ---------------------------------------------------------------------------
# 1. 优先级与回落
# ---------------------------------------------------------------------------

class ResolveTest(_Cache):
    def test_defaults_reproduce_the_reviewed_prompt(self):
        """没配置时，拼装结果必须还是业务评审过的那份文本。"""
        system, user = rules.build_group_prompt("need", "[1] 客户：贵")
        self.assertIn("你是绝对客观的文本分析机器", system)
        self.assertIn("【红线】以下三条是硬性要求", system)
        self.assertIn('"items": [{"id": "维度编号"', system)
        self.assertIn("refs 只放一个编号", system)     # 一条取值一句证据，不是一大堆
        self.assertIn("【维度定义】", user)
        self.assertIn("【销售对话】", user)
        # 说明的字数只在提示词里要求，程序不按它截（截出来是半句，比长更莫名）
        self.assertIn(f"不超过 {pp.REMARK_MAX_CHARS} 字", system)
        self.assertIn("不要论证为什么没提到", system)
        self.assertEqual(rules.skeleton_chars(), 830)   # 字数预算按它扣，漂了要说

    def test_extract_default_puts_the_dialogue_first(self):
        """对话必须在最前面：六组的 system 段 + 这段对话是公共前缀，隐式缓存按前缀命中。

        放在维度定义后面 = 每次请求的开头都不一样，实测占单次输入 87~93% 的那 1.2 万
        token 就付六遍原价。这一条钉的是顺序，不是内容。
        """
        _system, user = rules.build_group_prompt("need", "[1] 客户：贵")
        self.assertLess(user.index("【销售对话】"), user.index("要提取的维度编号"))
        self.assertLess(user.index("【销售对话】"), user.index("【维度定义】"))
        for g in pp.GROUPS:
            self.assertTrue(rules.build_group_prompt(g["key"], "D")[1]
                            .startswith("【销售对话】\nD"), g["key"])

    def test_flow_level_part_applies_to_every_group(self):
        self.put("extract.*", "red_lines", "【红线】只有一条：别编。")
        for g in pp.GROUPS:
            self.assertIn("只有一条：别编",
                          rules.build_group_prompt(g["key"], "x")[0])

    def test_node_beats_flow_level(self):
        self.put("extract.*", "red_lines", "【红线】公共版。")
        self.put("extract_need", "red_lines", "【红线】need 专用版。")
        self.assertIn("need 专用版", rules.build_group_prompt("need", "x")[0])
        self.assertIn("公共版", rules.build_group_prompt("base", "x")[0])

    def test_empty_string_is_a_real_override_not_a_reset(self):
        """空串=「这段就是要空着」，跟删除回落是两回事：红线可以被业务关掉。"""
        self.put("extract.*", "red_lines", "")
        system = rules.build_group_prompt("need", "x")[0]
        self.assertNotIn("红线", system)
        self.assertIn("你是绝对客观的文本分析机器", system)   # 其余段照旧
        self.assertNotIn("\n\n\n", system)                   # 空段不留下空洞

    def test_summary_default_does_not_carry_the_dialogue(self):
        """总结默认不带对话原文：七个标签各背一份 1.5 万字是实测整条链路一半的输入量。

        它们判的是已校验的 21 项取值，输出按业务口径就是一段通顺的话（不标编号、不贴
        原话）—— 所以删掉这一段不改变任何结论，只改账单。
        """
        self.assertNotIn("{dialogue}", pp.SUMMARY_USER_SCAFFOLD)
        tag = pp.get_tag("核心需求")
        _system, user = rules.build_summary_prompt(tag, "- 1721 关注点：价格", "[1] 客户：贵")
        self.assertNotIn("客户：贵", user)
        self.assertIn("已提取维度取值", user)

    def test_summary_can_write_the_dialogue_back(self):
        """{dialogue} 声明成可选 = 业务想把原文还给模型核对，改一段文字就行，不用改代码。"""
        scaffold = pp.SUMMARY_USER_SCAFFOLD + "\n【对话原文（仅供核对编号，不要照抄）】\n{dialogue}\n"
        clean = pp.validate("summary.*", "user_scaffold", scaffold)
        self.put("summary.*", "user_scaffold", clean)
        tag = pp.get_tag("核心需求")
        _system, user = rules.build_summary_prompt(tag, "- 1721 关注点：价格", "[1] 客户：贵")
        self.assertIn("客户：贵", user)

    def test_dim_field_override_reaches_group_prompt(self):
        self.put("dim:1672", "values", "10万内\n10-15万\n15-20万\n20-30万\n20万以上\n未提及")
        user = rules.build_group_prompt("money", "[1] 客户：二十二万")[1]
        self.assertIn("20-30万", user)
        self.assertNotIn("20-30万", rules.build_group_prompt("need", "x")[1])


# ---------------------------------------------------------------------------
# 1b. 零覆盖正文的冻结基线
# ---------------------------------------------------------------------------

class PromptBaselineTest(_Cache):
    """13 个结点在「一条覆盖都没存」时的正文，逐字节钉死在这一版。

    ``test_defaults_reproduce_the_reviewed_prompt`` 守的是关键词在不在，这里守的是**没有
    多余的字节变化**：把编排骨架抽到公共层（``common/tag_pipeline``）那一次改造，验收
    证据就是这张表 —— 13 个 sha1 一个都不许动。以后谁挪动拼装代码、改一处默认措辞，
    契约层当场红，而不是等跑任务时看结果不像再倒查。

    数字是 ``prompt_parts.preview()`` 在 sqlite 空库 + 清掉进程缓存下算出来的，所以它
    和共享开发库上的分段覆盖（业务在页面上改过的那 12 段）无关：那条路另有
    ``PreviewTest`` 的用例在管。

    2026-11-03 重冻结一次：输出契约改成「一条取值一句证据」（``refs`` 只放最能佐证的那
    一个编号，其余进 ``supporting_refs``），六个提取分组的 system 段各多 133 字，
    ``user`` 段一个字节没动 —— 所以这六个 sha 变了、六组字数还是老的。总结那七个结点的
    契约没改，整行照旧。

    2026-11-04 再冻结一次：``remarks`` 加了「一句结论、不超过 50 字、不复述原文、不夹
    [编号]」这条硬约束（程序那边同时有 50 字兜底截）。提取六个结点 687→768 字、总结七个
    结点 272→321 字，13 个 ``user`` 段仍一个字节没动 —— 改的只有输出契约那一句。

    同日又冻结一次：50 字兜底截撤了（截出来是半句被劈开的话，业务读着比长更莫名），
    字数只留在提示词里，并补上「未提及就直说没提到、不要论证为什么没提到」。提取 768→830
    字、总结 321→394 字，``user`` 段照旧一个字节没动。
    """

    FROZEN = {
        "extract_base": ("39d10a6ebcc5", 830, 1927),
        "extract_intent": ("58dd0eeb55f3", 830, 1994),
        "extract_money": ("d61a70556e69", 830, 1460),
        "extract_need": ("bada4f5b727e", 830, 1300),
        "extract_rival": ("d38bfc282d6d", 830, 777),
        "extract_action": ("c0c6c810f356", 830, 1301),
        "summary_base": ("1bcccd42082f", 394, 151),
        "summary_intent": ("9d907778c6f5", 394, 132),
        "summary_money": ("53e0f3d658f2", 394, 134),
        "summary_need": ("8f0213a799d7", 394, 87),
        "summary_rival": ("abeec836cde1", 394, 99),
        "summary_decision": ("0af1dcfe7ec2", 394, 111),
        "summary_service": ("10bacd5ba484", 394, 92),
    }

    def test_thirteen_nodes_match_the_frozen_bytes(self):
        from flows.tag_extract import dimensions as dm
        want = [f"extract_{g['key']}" for g in dm.GROUPS]
        want += [dm.summary_node(t) for t in dm.SUMMARY_TAGS]
        self.assertEqual(sorted(self.FROZEN), sorted(want))   # 结点清单也得齐
        drifted = []
        for node in want:
            got = pp.preview(node)
            sha, sys_chars, user_chars = self.FROZEN[got["node"]]
            if (got["sha1"], got["system_chars"], got["user_chars"]) != (sha, sys_chars, user_chars):
                drifted.append(f"{got['node']}: {got['sha1']} ≠ {sha}"
                               f"（{got['system_chars']}+{got['user_chars']} 字 vs {sys_chars}+{user_chars}）")
        self.assertEqual(drifted, [], "零覆盖正文漂了：\n  " + "\n  ".join(drifted))


# ---------------------------------------------------------------------------
# 2. 写入校验
# ---------------------------------------------------------------------------

class ValidateTest(_Cache):
    def _reject(self, node: str, part: str, content: str, *needles: str,
                **kw) -> None:
        with self.assertRaises(po.PromptConfigError) as ctx:
            pp.validate(node, part, content, **kw)
        for n in needles:
            self.assertIn(n, str(ctx.exception))

    def test_template_must_keep_required_placeholder(self):
        self._reject("extract_base", "user_scaffold", "要提取：{ids}\n{dim_defs}",
                     "用户消息（整份）", "dialogue")

    def test_template_rejects_unknown_placeholder(self):
        self._reject("extract_base", "user_scaffold", "{ids}\n{dim_defs}\n{dialogue}\n{oops}",
                     "不认识占位符", "oops")

    def test_template_cannot_be_emptied(self):
        self._reject("extract_base", "retry_hint", "", "不能清空")

    def test_literal_braces_must_be_doubled(self):
        self._reject("extract_base", "user_scaffold",
                     "{ids}\n{dim_defs}\n{dialogue}\n格式是 {a: 1}", "落单的花括号")

    def test_optional_placeholder_may_be_removed(self):
        """可选占位符：总结模板里的 {dialogue} 允许整段不写，其余照旧必填。"""
        got = pp.validate("summary.*", "user_scaffold",
                          "标签名称：{name}\n{desc}\n{facts}\n")
        self.assertIn("{facts}", got)
        self.assertNotIn("{dialogue}", got)

    def test_whole_template_must_keep_every_block_slot(self):
        """整份模板少一个必填槽位 = 那一块再也不进正文，当场拒。"""
        self._reject("extract_base", "system_template", "只有一句：{persona}",
                     "系统消息（整份）", "red_lines")

    def test_whole_template_rejects_unknown_slot(self):
        self._reject("extract_base", "system_template",
                     "{persona}\n\n{red_lines}\n\n{output_shape}\n\n{common_sense}",
                     "不认识占位符", "common_sense")

    def test_whole_template_may_materialize_a_slot_only_when_said(self):
        """把槽位换成自己写的文字 = 这一从此不跟随公共段：不声明就拦，声明了才放行。"""
        tpl = pp.system_default_template("extract_base").replace(
            "{output_shape}", pt.escape("只回 JSON，不要解释。"))
        self._reject("extract_base", "system_template", tpl, "materialize",
                     "output_shape")
        self.assertEqual(
            pp.validate("extract_base", "system_template", tpl, materialize=True), tpl)

    def test_materialized_defs_must_keep_every_dim_id(self):
        """{dim_defs} 展开成文字后，本组每个维度编号都得在正文里 —— 少一维就是那一维
        从此不存在，而模型照样返回、校验器照样过。"""
        defs = rules.defs_text("base")
        gone = pp.group_dim_ids("base")[-1]
        scaffold = pp.EXTRACT_USER_SCAFFOLD.replace(
            "{dim_defs}", defs.replace(gone, "×"))
        self._reject("extract_base", "user_scaffold", scaffold, gone, "{dim_defs}",
                     materialize=True)
        self.assertEqual(
            pp.validate("extract_base", "user_scaffold",
                        pp.EXTRACT_USER_SCAFFOLD.replace("{dim_defs}", defs),
                        materialize=True),
            pp.EXTRACT_USER_SCAFFOLD.replace("{dim_defs}", defs))

    def test_shared_template_covers_every_group_when_materialized(self):
        """公共段的字面化管理的是全部结点：只抄一个分组的定义，别的组就没了定义段。"""
        scaffold = pp.EXTRACT_USER_SCAFFOLD.replace(
            "{dim_defs}", rules.defs_text("base"))
        other = pp.group_dim_ids(pp.GROUPS[-1]["key"])[0]
        self.assertNotIn(other, rules.defs_text("base"))
        self._reject("extract.*", "user_scaffold", scaffold, other, materialize=True)

    def test_closed_values_must_contain_missing_value(self):
        self._reject("dim:1672", "values", "10万内\n15-20万", "未提及")

    def test_dim_with_fallback_may_omit_missing_value(self):
        """1730 的兜底是「无法判定」，值域里没有「未提及」是文档本意，不该拦。"""
        got = pp.validate("dim:1730", "values", "积极|消极|无法判定")
        self.assertEqual(got, "积极\n消极\n无法判定")

    def test_values_accepts_pipe_notation_and_dedupes(self):
        got = pp.validate("dim:1672", "values", "[10万内|10-15万|10万内|15-20万|20万以上|未提及]")
        self.assertEqual(got.count("10万内"), 1)
        self.assertIn("未提及", got.split("\n"))

    def test_cap_range_and_mode_choices(self):
        self._reject("dim:1669", "cap", "99", "1~10")
        self._reject("dim:1669", "mode", "any", "single")
        self.assertEqual(pp.validate("dim:1669", "cap", " 6 "), "6")

    def test_alias_target_must_be_in_domain(self):
        self._reject("dim:1672", "aliases", "预算不限=>三十万", "不在值域里")

    def test_text_over_budget_is_refused(self):
        """红线写回 1.7 万字正是当初少维度的病因，超长直接拒。"""
        self._reject("extract.*", "red_lines", "长" * 3001, "超过上限")

    def test_unknown_node_or_part_is_refused(self):
        self._reject("extract_nothere", "red_lines", "x", "没有这个节点")
        self._reject("extract_base", "nonsense", "x", "没有「nonsense」")
        self._reject("summary.*", "desc", "x", "没有公共值")
        self._reject("dim:9999", "spec", "x", "维度要写成")

    def test_normalised_text_is_what_gets_stored(self):
        self.assertEqual(pp.validate("dim:1669", "aliases", " 陆尊 => 全新GL8陆尊 "),
                         "陆尊=>全新GL8陆尊")

    def test_model_name_accepts_real_names_and_empty(self):
        """模型名这段：空串是「跟随设置中心」，也是一次有效配置，不能当成没填。"""
        for v in ("", "  ", "qwen3.8-flash", "qwen-max", "anthropic/claude-x"):
            self.assertEqual(pp.validate("extract.*", "model", v), v.strip())

    def test_bogus_model_name_is_refused_at_save(self):
        """存进去要等跑一次任务才报 model not found 的写法，这里一次字符串检查就拦住。"""
        self._reject("extract.*", "model", "换成 flash 吧，便宜", "不是模型名")
        self._reject("summary_need", "model", "qwen flash", "不是模型名")

    def test_thinking_only_takes_three_choices(self):
        self.assertEqual(pp.validate("extract.*", "thinking", "on"), "on")
        self.assertEqual(pp.validate("extract.*", "thinking", ""), "")
        self._reject("extract.*", "thinking", "maybe", "只能是")
        self._reject("extract.*", "thinking", "ON", "只能是")   # 大小写也照候选值来

    def test_dim_node_has_no_runtime_parts(self):
        """维度节点只是一组取值定义，它不对应一次调用，不该有模型/思考段。"""
        self._reject("dim:1672", "model", "qwen3.8-flash", "没有「model」")
        self._reject("dim:1672", "thinking", "on", "没有「thinking」")


# ---------------------------------------------------------------------------
# 2b. 运行参数：模型与思考开关的取值链
# ---------------------------------------------------------------------------

class RuntimeTest(_Cache):
    """``node_model`` / ``node_thinking`` 的优先级：节点 > 段级 > 空（= 设置中心）。"""

    def test_unset_falls_through_to_the_settings_center(self):
        """本节点和段级都没表态时返回空串 / None，由调用方去读设置中心。"""
        self.assertEqual(pp.node_model("extract_need"), "")
        self.assertIsNone(pp.node_thinking("extract_need"))

    def test_flow_level_reaches_every_group(self):
        self.put("extract.*", "model", "qwen3.8-flash")
        self.put("extract.*", "thinking", "on")
        for g in pp.GROUPS:
            node = f"extract_{g['key']}"
            self.assertEqual(pp.node_model(node), "qwen3.8-flash", node)
            self.assertIs(pp.node_thinking(node), True, node)

    def test_node_beats_flow_level_and_off_is_not_follow(self):
        self.put("extract.*", "model", "qwen3.8-flash")
        self.put("extract.*", "thinking", "on")
        self.put("extract_money", "model", "qwen-max")
        self.put("extract_money", "thinking", "off")
        self.assertEqual(pp.node_model("extract_money"), "qwen-max")
        self.assertIs(pp.node_thinking("extract_money"), False)
        self.assertEqual(pp.node_model("extract_need"), "qwen3.8-flash")

    def test_empty_model_override_is_a_real_reset_to_settings_center(self):
        self.put("extract.*", "model", "qwen3.8-flash")
        self.put("extract_money", "model", "")
        self.assertEqual(pp.node_model("extract_money"), "")
        self.assertEqual(pp.node_model("extract_need"), "qwen3.8-flash")

    def test_unknown_node_says_nothing_instead_of_raising(self):
        """维度节点不对应一次调用；步骤名之外的字符串也不该把流程带崩。"""
        self.assertEqual(pp.node_model("dim:1672"), "")
        self.assertIsNone(pp.node_thinking("dim:1672"))
        self.assertEqual(pp.node_model(""), "")
        self.assertIsNone(pp.node_thinking(""))


# ---------------------------------------------------------------------------
# 3. 同源：一次改动，prompt 与校验器一起变
# ---------------------------------------------------------------------------

class OneSourceTest(_Cache):
    def _repair(self, group_key: str, payload, text: str = DIALOG):
        return rules.repair_items(payload, group_key, rules.split_turns(text))

    def test_new_value_in_domain_is_accepted_by_both(self):
        """给 1675 加一档：模型看得见（取值要求）、程序判得下（不再当非法丢掉）。"""
        before = self._repair("base", [{"id": "1675", "value": "多次到店", "refs": [1]}])
        self.assertEqual(before[0], [])                     # 先证明旧值域判非法
        self.assertIn("1675", before[2])
        self.put("dim:1675", "values", "首次到店\n复访\n转介绍\n多次到店\n未提及")
        items, notes, missing = self._repair(
            "base", [{"id": "1675", "value": "多次到店", "refs": [1]}])
        self.assertEqual([i["value"] for i in items], ["多次到店"])
        self.assertNotIn("1675", missing)
        self.assertFalse([n for n in notes if n["action"] == "drop"])
        self.assertIn("多次到店", rules.defs_text("base"))   # prompt 那行同步跟上

    def test_value_removed_from_domain_starts_getting_dropped(self):
        """反过来也成立：从值域删掉一档，旧写法立刻判非法 —— 同源不是只加不减。"""
        self.put("dim:1672", "values", "10万内\n未提及")
        items, notes, _missing = self._repair(
            "money", [{"id": "1672", "value": "20万以上", "refs": [1]}])
        self.assertEqual(items, [])
        self.assertIn("已经不在当前值域", notes[0]["why"])

    def test_budget_rule_follows_the_configured_domain(self):
        """预算的数字归位按文档边界算档名，档名却必须落在改过的值域里。"""
        items, _notes, _m = self._repair(
            "money", [{"id": "1672", "value": "22万", "refs": [1]}])
        self.assertEqual([i["value"] for i in items], ["20万以上"])  # 默认四档：22 万归这一档
        self.put("dim:1672", "values", "10万内\n10-15万\n15-20万\n20-30万\n30万以上\n未提及")
        items, notes, _m = self._repair(
            "money", [{"id": "1672", "value": "22万", "refs": [1]}])
        self.assertEqual(items, [])              # 旧边界算出的档名没了，宁可回炉也不猜
        self.assertIn("20万以上", notes[0]["why"])

    def test_cap_override_changes_prompt_line_and_trimming(self):
        payload = [{"id": "1669", "value": v, "refs": [1]}
                   for v in ("君越", "君威", "威朗Pro")]
        items, _n, _m = self._repair("intent", payload)
        self.assertEqual(len(items), 3)                      # 默认上限 5，全留
        self.put("dim:1669", "cap", "2")
        items, notes, _m = self._repair("intent", payload)
        self.assertEqual([i["value"] for i in items], ["君越", "君威"])
        self.assertIn("按上限留前 2 个", [n["why"] for n in notes if n["action"] == "trim"][0])
        self.assertIn("最多 2 个对象", rules.defs_text("intent"))

    def test_mode_single_to_multi_changes_both(self):
        payload = [{"id": "1672", "value": "10-15万", "refs": [1]},
                   {"id": "1672", "value": "15-20万", "refs": [1]}]
        items, notes, _m = self._repair("money", payload)
        self.assertEqual(len(items), 1)                      # 单值：只留一个
        self.assertIn("单值维度", [n["why"] for n in notes if n["action"] == "dedupe"][0])
        self.put("dim:1672", "mode", "multi")
        items, _n2, _m = self._repair("money", payload)
        self.assertEqual(len(items), 2)
        self.assertIn("最多", rules.defs_text("money"))

    def test_spec_override_lands_verbatim(self):
        self.put("dim:1672", "spec", "提取规则改写成：只按客户说出口的整数万位归档。")
        user = rules.build_group_prompt("money", "x")[1]
        self.assertIn("只按客户说出口的整数万位归档", user)

    def test_values_override_reaches_the_spec_sentence_too(self):
        """业务文档在规则原文里又抄了一遍合法取值 —— 那一串现在跟着值域格现算。

        钉住的是走查抓到的那条：只改「值域」、不勾「提取规则原文」，落库以后正文里那句
        「取值限制在[10万内|10-15万|…]」还停在旧四档，人和模型各改一半，谁也不知道信哪份。
        """
        self.assertIn("取值限制在[10万内|10-15万|15-20万|20万以上|未提及]范围内",
                      rules.defs_text("money"))
        self.put("dim:1672", "values",
                 "10万内\n10-15万\n15-20万\n20-30万\n30万以上\n未提及")
        line = next(ln for ln in rules.defs_text("money").splitlines() if "取值限制在" in ln)
        self.assertEqual(line.strip(),
                         "提取客户购车预算区间。取值限制在"
                         "[10万内|10-15万|15-20万|20-30万|30万以上|未提及]范围内")

    def test_no_slot_left_in_prompt_but_still_visible_on_the_page(self):
        """模型收到的那一段不该有花括号；页面上的格子偏要留着，人才看得出它是现算的。"""
        got = rules.defs_text("money")
        self.assertNotIn(pp.VALUES_SLOT, got)
        self.assertIn(pp.VALUES_SLOT, pp.default_text("dim:1672", "spec"))
        self.assertIn(pp.VALUES_SLOT, pp.raw_text("dim:1672", "spec",
                                                  pp.default_text("dim:1672", "spec")))

    def test_own_spec_may_use_the_values_slot(self):
        """自己重写这段时也能写 {值域}：保存不拦（它在程序槽位里），取值时一样填上。"""
        clean = pp.validate("dim:1672", "spec",
                            "预算只看客户说出口的整数万。取值限制在[{值域}]范围内。")
        self.put("dim:1672", "spec", clean)
        self.assertIn("取值限制在[10万内|10-15万|15-20万|20万以上|未提及]范围内",
                      rules.defs_text("money"))
        self.assertIn("值域", pp.reserved_placeholder_names())  # 参数页不能占用这个名字

    def test_alias_override_changes_normalisation(self):
        self.put("dim:1672", "aliases", "预算不设上限=>20万以上")
        items, notes, _m = self._repair(
            "money", [{"id": "1672", "value": "预算不设上限", "refs": [1]}])
        self.assertEqual([i["value"] for i in items], ["20万以上"])
        self.assertIn("同义词", [n["why"] for n in notes if n["action"] == "repair"][0])

    def test_own_model_domain_drives_the_rival_ban(self):
        """竞品维度禁本品车型，禁词表就是从 1669 的值域反查的：删掉一个车型，它就不再是禁词。"""
        items, _n, _m = self._repair("rival", [{"id": "1683", "value": "君越", "refs": [1]}])
        self.assertEqual(items, [])                          # 本品车型，拦掉
        vals = [v for v in pp.default_dim("1669")["values"] if v != "君越"]
        self.put("dim:1669", "values", "\n".join(vals))
        items, _n, _m = self._repair("rival", [{"id": "1683", "value": "君越", "refs": [1]}])
        self.assertEqual([i["value"] for i in items], ["君越"])

    def test_color_domain_override_follows(self):
        self.put("dim:1720", "colors", "黑\n白\n灰\n红")
        items, _n, _m = self._repair("intent", [{"id": "1720", "value": "红", "refs": [1]}])
        self.assertEqual([i["value"] for i in items], ["红"])   # 不再被迫写成「其他(红)」

    def test_summary_desc_override_reaches_prompt(self):
        self.put("summary_need", "desc", "只讲客户自己说出口的在意点，别替客户总结。")
        tag = pp.get_tag("核心需求")
        _s, user = rules.build_summary_prompt(tag, "- 1721 关注点：价格", "x")
        self.assertIn("别替客户总结", user)

    def test_fallback_override_used_by_checklist(self):
        self.put("dim:1730", "fallback", "态度不明")
        d = pp.get_dim("1730")
        self.assertEqual(d["fallback"], "态度不明")
        self.assertEqual(pp.default_dim("1730")["fallback"], "无法判定")


# ---------------------------------------------------------------------------
# 4. 指纹与账本
# ---------------------------------------------------------------------------

class AuditTest(_Cache):
    def test_sha1_moves_when_a_part_changes(self):
        a = pp.prompt_audit("s", "u", "extract_need")
        self.put("extract.*", "red_lines", "【红线】换了。")
        s, u = rules.build_group_prompt("need", "x")
        b = pp.prompt_audit(s, u, "extract_need")
        self.assertNotEqual(a["sha1"], b["sha1"])
        self.assertEqual(b["overridden"][0]["from"], "extract.*")

    def test_overridden_lists_node_flow_and_dim_sources(self):
        self.put("extract.*", "persona", "改过的角色。")
        self.put("extract_money", "red_lines", "本组红线。")
        self.put("dim:1672", "values", "10万内\n未提及")
        got = {(o["part"], o["from"]) for o in pp.overridden_parts("extract_money")}
        self.assertIn(("persona", "extract.*"), got)
        self.assertIn(("red_lines", "extract_money"), got)
        self.assertIn(("values(1672)", "dim:1672"), got)

    def test_runtime_parts_are_not_prompt_segments(self):
        """换模型、开思考都不该出现在「这一组是按哪版提示词跑的」里。

        指纹的作用是分辨提示词动没动；把运行参数算进去，业务改一次档位就看到一次
        「overridden: model」，真正被改过的那一段反而被淹没了。
        """
        self.put("extract.*", "model", "qwen3.8-flash")
        self.put("extract_need", "thinking", "on")
        got = {o["part"] for o in pp.overridden_parts("extract_need")}
        self.assertNotIn("model", got)
        self.assertNotIn("thinking", got)
        s, u = rules.build_group_prompt("need", "x")
        before = pp.prompt_audit(s, u, "extract_need")
        self.put("extract.*", "red_lines", "【红线】换了。")
        s2, u2 = rules.build_group_prompt("need", "x")
        after = pp.prompt_audit(s2, u2, "extract_need")
        self.assertNotEqual(before["sha1"], after["sha1"])   # 正文段才改得动指纹
        parts = {o["part"] for o in after["overridden"]}
        self.assertIn("red_lines", parts)
        self.assertNotIn("model", parts)

    def test_group_result_carries_prompt_fingerprint(self):
        import asyncio

        seen = {}

        async def fake_call(system, user, *, validate, attempts, node):
            seen["node"] = node
            seen["attempts"] = attempts
            return {"ok": True, "attempts": 1,
                    "usage": {"prompt": 100, "completion": 20, "total": 120,
                              "calls": 1, "model": "qwen3.8-flash-2026"},
                    "result": {"items": [
                        {"id": did, "value": "未提及", "refs": []}
                        for did in pp.group_dim_ids("rival")]}}

        real = rules._call
        rules._call = fake_call
        try:
            prepared = rules.load_dialogue(DIALOG)
            out = asyncio.run(rules.extract_group(
                "rival", prepared["turns"], prepared["turns_text"]))
        finally:
            rules._call = real
        self.assertTrue(out["prompt"]["sha1"])
        self.assertEqual(out["prompt"]["node"], "extract_rival")
        self.assertNotIn("retry_prompt", out)          # 一次过，没有定向追问
        self.assertEqual(seen["node"], "extract_rival")     # 调用是按节点取参数的
        self.assertEqual(out["usage"]["prompt"], 100)       # 真 token 收回来了
        self.assertEqual(out["model"], "qwen3.8-flash-2026")  # 以服务端回的名字为准


class PreviewTest(_Cache):
    """页面那个「预览拼好的 prompt」按钮走的是哪条分支：四类节点都得拼对自己。

    这块原先是盲区 —— 探针只拿 ``extract_base`` 跑，段级 ``summary.*`` 被当成提取
    分组拼（页面上看到的是六组维度定义，真打的却是总结），而真标签节点直接
    ``UnboundLocalError`` 崩在算 ``dim_defs_chars`` 那行。预览和实际调用拼的不是
    同一份正文时，业务改完段看不出问题，跑一次任务才发现 —— 一次是 13 个调用。
    """

    def test_summary_flow_level_previews_a_tag_not_a_group(self):
        pv = pp.preview("summary.*")
        self.assertEqual(pv["kind"], "summary")
        self.assertTrue(pv["representative"], "段级节点要说明自己是拿谁当代表")
        self.assertIn("【已提取维度取值】", pv["user"])
        self.assertNotIn("【销售对话】", pv["user"])
        self.assertNotIn("【维度定义】", pv["user"])
        self.assertEqual(pv["dim_defs_chars"], 0)

    def test_every_summary_node_can_be_previewed(self):
        for t in pp.SUMMARY_TAGS:
            node = f"summary_{pp.SUMMARY_STEP_NAMES[t['key']]}"
            pv = pp.preview(node)
            self.assertIn(f"标签名称：{t['name']}", pv["user"], node)
            self.assertEqual(pv["user"].count("【已提取维度取值】"), 1, node)

    def test_writing_the_dialogue_back_shows_up_in_the_preview(self):
        """「总结不带原文」是默认值不是死规矩：改回去要立刻看得见，也要立刻算得清。"""
        pv = pp.preview("summary.*")
        self.assertNotIn("【销售对话】", pv["user"])
        self.put("summary.*", "user_scaffold",
                 pp.SUMMARY_USER_SCAFFOLD + "\n【销售对话】\n{dialogue}\n")
        back = pp.preview("summary.*")
        self.assertIn("【销售对话】", back["user"])
        self.assertGreater(back["user_chars"], pv["user_chars"] + pv["dialogue_chars"] // 2)

    def test_extract_and_dim_previews_keep_their_own_shape(self):
        pv = pp.preview("extract_base")
        self.assertTrue(pv["user"].startswith("【销售对话】"), pv["user"][:40])
        self.assertGreater(pv["dim_defs_chars"], 0)
        one = pp.preview("dim:1672")
        self.assertIn("1672", one["user"])
        self.assertNotIn("1683", one["user"], "定向预览只该问这一维")

    def test_preview_reports_the_runtime_that_the_next_call_will_use(self):
        """预览说「正文全部用代码默认值」时，档位得另外报出来 —— 否则存了模型也看不出来。

        这两段故意不进正文指纹（换档不改一个字），所以如果预览只报指纹，业务在页面上
        存好模型名以后看到的仍是「全部用代码默认值」，就会当成没保存。
        """
        with mock.patch.dict(os.environ, {"DASHSCOPE_MODEL": "qwen-max"}):
            saved_st = dict(st._vals)
            st._vals.pop("TAG_LLM_MODEL", None)
            st._vals.pop("DASHSCOPE_MODEL", None)
            self.addCleanup(lambda: (st._vals.clear(), st._vals.update(saved_st)))
            base = pp.preview("extract_base")
            self.assertEqual(base["runtime"]["model"], "qwen-max")
            # 谁给的档位要说得出口：这时是 .env 那一层，不是「压根没配」
            self.assertEqual(base["runtime"]["model_from"], "env")
            # qwen-max 不认 enable_thinking：报了「不发这个参数」才算说实话
            self.assertIsNone(base["runtime"]["thinking"])
            before = base["sha1"]

            self.put("extract_base", "model", "qwen3.8-flash")
            got = pp.preview("extract_base")
            self.assertEqual(got["runtime"]["model"], "qwen3.8-flash")
            self.assertEqual(got["runtime"]["model_from"], "node")
            self.assertIs(got["runtime"]["thinking"], False)   # 认这个参数，设置中心是关
            # 换档不动正文：不然业务每调一次档位，正文指纹就跳一次，
            # 「这一组按哪版提示词跑的」就没法比了
            self.assertEqual(got["sha1"], before)
            self.assertEqual(got["overridden"], base["overridden"])

            self.put("extract.*", "model", "qwen3.8-flash")
            self.put("extract.*", "thinking", "on")
            self.assertIs(pp.preview("extract_base")["runtime"]["thinking"], True)
            # 本节点写过思考时以本节点为准，公共段那份管不到它
            self.put("extract_base", "thinking", "off")
            self.assertIs(pp.preview("extract_base")["runtime"]["thinking"], False)
            # 别的分组没配过思考，吃的还是公共段那一份（模型也是公共段那一份）
            self.assertIs(pp.preview("extract_money")["runtime"]["thinking"], True)
            self.assertEqual(pp.preview("extract_money")["runtime"]["model_from"], "flow")
            # 落回 qwen-max 那种不认参数的模型时，thinking 报 None 而不是 False
            self.put("extract_money", "model", "qwen-max")
            self.assertIsNone(pp.preview("extract_money")["runtime"]["thinking"])

    def test_the_settings_center_layer_is_named_as_the_source(self):
        """设置中心给的档位要写成「设置中心」，不能被段落清单里的 default 盖掉。

        段落行的 source 只有 node / flow / default 三种取值，「没在覆盖表里写过」也是
        default —— 照抄它，设置中心换了档、页面上仍写「网关默认 DASHSCOPE_MODEL」，
        业务只会认为改动没生效（这正是这轮要修的读侧）。
        """
        saved = dict(st._vals)
        st._vals.clear()
        self.addCleanup(lambda: (st._vals.clear(), st._vals.update(saved)))
        with mock.patch.dict(os.environ, {"DASHSCOPE_MODEL": "qwen-max"}):
            st._vals["TAG_LLM_MODEL"] = "qwen3.8-flash"
            got = pp.preview("extract_base")["runtime"]
            self.assertEqual(got["model"], "qwen3.8-flash")
            self.assertEqual(got["model_from"], "settings")
            # 来源是设置中心时必须把键名也说出去：标签提取在这层有两个键，页面只写
            # 「设置中心」就会把思考那一档显示成「标签提取模型」那一档
            self.assertEqual(got["model_from_key"], "TAG_LLM_MODEL")
            # 维度节点没有本节点那两行运行参数，吃的就是设置中心这一档
            self.assertEqual(pp.preview("dim:1672")["runtime"]["model"], "qwen3.8-flash")
            self.assertEqual(pp.preview("dim:1672")["runtime"]["model_from"], "settings")
            # 思考：设置中心没表态时来源仍是 default；表了态（哪怕表态「关」）就写设置中心
            self.assertEqual(got["thinking_from"], "default")
            self.assertEqual(got["thinking_from_key"], "")
            st._vals["TAG_LLM_THINKING"] = "off"
            rt = pp.preview("extract_base")["runtime"]
            self.assertEqual(rt["thinking_from"], "settings")
            self.assertEqual(rt["thinking_from_key"], "TAG_LLM_THINKING")
            # 本节点/公共段永远压过设置中心，来源也跟着换
            self.put("extract.*", "model", "qwen-max")
            self.assertEqual(pp.preview("extract_base")["runtime"]["model_from"], "flow")
            self.put("extract_base", "model", "qwen3.7-plus")
            self.assertEqual(pp.preview("extract_base")["runtime"]["model_from"], "node")


class PreviewRuntimeGuardTest(_Cache):
    """维度节点没有运行参数段：预览不能因为「找不到 model」而崩。"""

    def test_dim_preview_runtime_falls_back_instead_of_raising(self):
        saved = dict(st._vals)
        st._vals.pop("TAG_LLM_MODEL", None)
        st._vals.pop("DASHSCOPE_MODEL", None)
        self.addCleanup(lambda: (st._vals.clear(), st._vals.update(saved)))
        # .env 里有 DASHSCOPE_MODEL → 档位来自 env，不是「代码兜底」
        with mock.patch.dict(os.environ, {"DASHSCOPE_MODEL": "qwen-max"}):
            rt = pp.preview("dim:1672")["runtime"]
            self.assertEqual(rt["model"], "qwen-max")
            self.assertEqual(rt["model_from"], "env")
            # 设置中心的「默认大模型」压过 .env，但要和标签提取那一档分清名字
            st._vals["DASHSCOPE_MODEL"] = "qwen3.7-plus"
            rt2 = pp.preview("dim:1672")["runtime"]
            self.assertEqual(rt2["model"], "qwen3.7-plus")
            self.assertEqual(rt2["model_from"], "global")
            # 三层都没有 → 代码兜底
        with mock.patch.dict(os.environ, {}, clear=True):
            st._vals.pop("DASHSCOPE_MODEL", None)
            rt3 = pp.preview("dim:1672")["runtime"]
            self.assertEqual(rt3["model"], "qwen-max")
            self.assertEqual(rt3["model_from"], "default")


class CallWiringTest(_Cache):
    """``_call`` 真的把节点的模型/思考参数传下去了，也真的把 usage 收回来。"""

    def _capture(self, node: str, **overrides):
        import asyncio

        seen = {}

        async def fake_retry(system, user, **kw):
            seen.update(kw)
            seen["system"] = system
            seen["user"] = user
            return {"ok": True, "result": {"items": []}, "attempts": 1,
                    "usage": kw.get("usage_out") or {}}

        real = rules.chat_with_retry
        rules.chat_with_retry = fake_retry
        try:
            asyncio.run(rules._call("S", "U", validate=lambda p: True,
                                    attempts=2, node=node))
        finally:
            rules.chat_with_retry = real
        return seen

    def test_node_model_and_thinking_reach_the_client(self):
        self.put("extract_money", "model", "qwen3.8-flash")
        self.put("extract_money", "thinking", "on")
        seen = self._capture("extract_money")
        self.assertEqual(seen["model"], "qwen3.8-flash")
        self.assertIs(seen["enable_thinking"], True)
        self.assertEqual(seen["max_retries"], 2)
        self.assertIsInstance(seen["usage_out"], dict)   # 空桶传进去，账从里面拿

    def test_follow_defers_to_the_settings_center(self):
        """节点不表态 = 不发号施令，设置中心说什么是什么（模型名也一样落回全局档）。"""
        from common import settings

        seen = self._capture("extract_need")
        # 期望值要按代码那条回落链现算：标签提取模型（库 → .env）→ 默认大模型（库 → .env）
        # → qwen-max。只写两段的话，开发机 .env 里钉了 DASHSCOPE_MODEL 就必红 ——
        # 那条断言测的会是本机配置，不是回落链。
        self.assertEqual(seen["model"],
                         settings.get_str("TAG_LLM_MODEL")
                         or settings.get_str("DASHSCOPE_MODEL") or "qwen-max")
        self.assertIs(seen["enable_thinking"], settings.get_bool("TAG_LLM_THINKING"))

    def test_thinking_recorded_only_when_the_model_actually_accepts_it(self):
        """账上记的是「真发出去了没有」：qwen-max 配了思考也等于没配，得记成 None。"""
        self.put("extract.*", "model", "qwen-max")
        self.put("extract.*", "thinking", "on")
        self.assertIsNone(rules._thinking_sent("extract_need", "qwen-max"))
        self.assertIs(rules._thinking_sent("extract_need", "qwen3.8-flash"), True)
        self.put("extract_need", "thinking", "off")
        self.assertIs(rules._thinking_sent("extract_need", "qwen3.8-flash"), False)

    def test_usage_ledger_adds_up_and_splits_by_model(self):
        """混档跑的时候（六组 flash + 七标签强一档）总数没法算钱，按模型再分一份。"""
        ledger = rules.usage_ledger([
            {"model": "qwen3.8-flash", "usage": {"prompt": 100, "completion": 10,
                                                 "total": 110, "cached": 80, "calls": 1,
                                                 "model": "qwen3.8-flash"}},
            {"model": "qwen3.8-flash", "usage": {"prompt": 50, "completion": 5,
                                                 "total": 55, "cached": 0, "calls": 1}},
            {"model": "qwen-plus", "usage": {"prompt": 200, "completion": 40,
                                             "total": 240, "cached": 150, "calls": 2}},
            {"model": "跳过的那个标签", "usage": {}},          # 无取值标签：不花钱也不占位
        ])
        self.assertEqual(ledger["prompt"], 350)
        self.assertEqual(ledger["calls"], 4)
        self.assertEqual(ledger["cached"], 230)
        self.assertEqual(ledger["cached_ratio"], round(230 / 350, 3))
        self.assertEqual(set(ledger["by_model"]), {"qwen3.8-flash", "qwen-plus"})
        self.assertEqual(ledger["by_model"]["qwen3.8-flash"]["prompt"], 150)
        self.assertEqual(ledger["by_model"]["qwen-plus"]["calls"], 2)

    def test_missing_cached_field_is_said_not_zero(self):
        """网关没回 cached_tokens 和回了 0 是两回事：前者别说「命中率 0%」。"""
        ledger = rules.usage_ledger([{"model": "m", "usage": {"prompt": 100, "calls": 1}}])
        self.assertFalse(ledger["cached_seen"])
        self.assertIsNone(ledger["cached_ratio"])
        self.assertNotIn("cached", ledger["by_model"]["m"])


# ---------------------------------------------------------------------------
# 5. 接口
# ---------------------------------------------------------------------------

API_KEY = "***"


class ApiTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from httpx import ASGITransport, AsyncClient

        from common import task_db

        self._saved_vals = dict(po._vals)
        po._vals.clear()
        pp._DIM_CACHE.clear()
        db_path = os.path.join(tempfile.mkdtemp(prefix="pc_api_"), "pc.db")
        os.environ["FLOW_DB_URL"] = "sqlite+aiosqlite:///" + db_path.replace("\\", "/")
        os.environ["API_KEY"] = API_KEY
        os.environ["FLOW_RUNTIME"] = "off"
        await task_db.init_db()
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
        po._vals.clear()
        po._vals.update(self._saved_vals)
        pp._DIM_CACHE.clear()
        os.environ.pop("FLOW_DB_URL", None)
        os.environ.pop("API_KEY", None)
        await po.load(force=True)

    async def get(self, url: str) -> dict:
        resp = await self.client.get(url)
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    async def put(self, body: dict) -> dict:
        resp = await self.client.put("/api/flow/config/prompt", json=body)
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    async def test_put_model_override_is_live_for_the_next_call(self):
        """换档位走的是同一套写入：存进去，下一次调用就用它，不用重启服务。"""
        out = await self.put({"type": "tag_extract", "node": "extract.*",
                              "part": "model", "content": "qwen3.8-flash"})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["data"]["stored"], "qwen3.8-flash")
        self.assertEqual(pp.node_model("extract_money"), "qwen3.8-flash")
        body = (await self.get("/api/flow/config/prompt"
                               "?type=tag_extract&node=extract_money&part=model"))["data"]
        self.assertEqual(body["source"], "flow")
        self.assertEqual(body["scope"], "runtime")
        # 预览拼的是 prompt 正文，运行参数不该出现在「被覆盖的段」里
        pv = (await self.get("/api/flow/config/prompt/preview"
                             "?type=tag_extract&node=extract_money"))["data"]
        self.assertNotIn("model", {o["part"] for o in pv["overridden"]})
        await self.client.delete("/api/flow/config/prompt"
                                 "?type=tag_extract&node=extract.*&part=model")
        await po.load(force=True)
        self.assertEqual(pp.node_model("extract_money"), "")

    async def test_put_bogus_model_name_never_reaches_the_db(self):
        out = await self.put({"type": "tag_extract", "node": "extract.*",
                              "part": "model", "content": "便宜的那个模型"})
        self.assertFalse(out["ok"])
        self.assertIn("不是模型名", out["error"])
        self.assertIsNone(po.get(pp.FLOW_TYPE, "extract.*", "model"))

    async def test_flows_lists_what_is_configurable(self):
        data = (await self.get("/api/flow/config/flows"))["data"]
        row = next(f for f in data["flows"] if f["key"] == "tag_extract")
        self.assertTrue(row["configurable"])
        self.assertEqual(row["nodes"], 36)          # 2 段级 + 6 组 + 7 标签 + 21 维度

    async def test_nodes_exposes_parts_with_defaults(self):
        data = (await self.get("/api/flow/config/nodes?type=tag_extract"))["data"]
        base = next(n for n in data["nodes"] if n["node"] == "extract_base")
        keys = {p["key"] for p in base["parts"]}
        self.assertEqual(keys, {"system_template", "persona", "red_lines", "output_shape",
                               "user_scaffold", "retry_hint", "unmarked_speakers",
                               "model", "thinking"})
        self.assertTrue(all(p["override"] is None for p in base["parts"]))
        # 运行参数两段要能被页面认出来单独归栏（它们不进 prompt 正文）
        runtime = {p["key"] for p in base["parts"] if p["scope"] == "runtime"}
        self.assertEqual(runtime, {"model", "thinking"})
        # 整份模板两段：默认值是块清单推导出来的（不能是表里那个空串，否则页面显示成
        # 「这条流程没正文」），槽位要列全，页面才知道哪些花括号是程序填的。
        sysrow = next(p for p in base["parts"] if p["key"] == "system_template")
        userr = next(p for p in base["parts"] if p["key"] == "user_scaffold")
        for row in (sysrow, userr):
            self.assertTrue(row["whole"])
            self.assertTrue(row["slots"])
            self.assertEqual(row["detached"], [])
        self.assertEqual(sysrow["default_chars"],
                         len(pp.system_default_template("extract_base")))
        self.assertTrue(sysrow["default_chars"])   # 推导出来的默认模板不许是空串
        self.assertIn("dialogue", userr["slots"])
        money = next(n for n in data["nodes"] if n["node"] == "dim:1672")
        self.assertIn("values", {p["key"] for p in money["parts"]})
        self.assertNotIn("colors", {p["key"] for p in money["parts"]})   # 非颜色维度不露

    async def test_whole_template_round_trip(self):
        """存整份模板 → 预览立刻按它拼 → 删掉回到逐段拼装，两头正文必须一样。

        这一段走的是真接口（PUT/GET/DELETE），因为它要保证的是「页面上那一大框写进去
        的东西，就是下一次真调用用的东西」，中间任何一层偷换了都不算。
        """
        url = "/api/flow/config/prompt/preview?type=tag_extract&node=extract_base"
        before = (await self.get(url))["data"]
        self.assertEqual(before["detached"], [])
        tpl = pp.system_default_template("extract_base")
        out = await self.put({"type": "tag_extract", "node": "extract_base",
                              "part": "system_template",
                              "content": "### 核心执行逻辑\n只按字面判。\n\n" + tpl})
        self.assertTrue(out["ok"], out)
        mid = (await self.get(url))["data"]
        self.assertTrue(mid["system"].startswith("### 核心执行逻辑"), mid["system"][:40])
        self.assertEqual(mid["system"], "### 核心执行逻辑\n只按字面判。\n\n" + before["system"])
        # 把 {output_shape} 展开成固定文字：不声明就拦，声明了才存，并且预览要记账
        lit_body = {"type": "tag_extract", "node": "extract_base",
                    "part": "system_template",
                    "content": tpl.replace("{output_shape}", pt.escape("只回 JSON。"))}
        refused = await self.put(dict(lit_body))
        self.assertFalse(refused["ok"], refused)
        self.assertIn("materialize", refused["error"])
        bad = await self.put({**lit_body, "materialize": True})
        self.assertTrue(bad["ok"], bad)
        self.assertEqual(bad["data"]["detached"], ["output_shape"])
        lit = (await self.get(url))["data"]
        self.assertEqual(
            [(d["part"], d["slots"], d["source"]) for d in lit["detached"]],
            [("system_template", ["output_shape"], "node")])
        self.assertIn("只回 JSON。", lit["system"])
        resp = await self.client.delete(
            "/api/flow/config/prompt?type=tag_extract&node=extract_base&part=system_template")
        self.assertEqual(resp.status_code, 200, resp.text)
        after = (await self.get(url))["data"]
        self.assertEqual(after["system"], before["system"])
        self.assertEqual(after["sha1"], before["sha1"])

    async def test_panel_contract_fields_are_present(self):
        """编排台「提示词」页签靠这些字段渲染，少一个页面就显示 undefined。

        UI 那边走不通（登录要后台口令），所以把「接口给的形状」钉在契约层里：
        段行、单段详情、预览三处用到的键都得在。
        """
        data = (await self.get("/api/flow/config/nodes?type=tag_extract"))["data"]
        row = next(n for n in data["nodes"] if n["node"] == "extract_base")
        self.assertEqual({"node", "kind", "label", "desc", "dims"} - set(row), set())
        part = row["parts"][0]
        self.assertEqual({"key", "label", "kind", "scope", "source", "default_chars",
                          "effective", "overridden", "hint", "placeholders", "choices",
                          "max_chars", "whole", "slots", "detached", "runtime",
                          "follow_label"} - set(part), set())
        body = (await self.get("/api/flow/config/prompt"
                               "?type=tag_extract&node=extract_base&part=red_lines"))["data"]
        self.assertEqual({"default", "effective", "override", "source", "inherited_from",
                          "overridden", "hint", "kind", "max_chars", "choices",
                          "placeholders", "optional", "runtime", "sha1", "effective_sha1",
                          "label"} - set(body), set())
        pv = (await self.get("/api/flow/config/prompt/preview"
                             "?type=tag_extract&node=extract_base"))["data"]
        self.assertEqual({"system", "user", "system_chars", "user_chars", "dialogue_chars",
                          "dim_defs_chars", "sha1", "overridden", "node", "kind"} - set(pv), set())
        self.assertIsInstance(pv["overridden"], list)
        # 覆盖过之后 overridden 里要能报出「哪一段、来自哪个节点」，页签上那行字靠它
        await self.put({"type": "tag_extract", "node": "dim:1672", "part": "cap", "content": "3"})
        pv2 = (await self.get("/api/flow/config/prompt/preview"
                              "?type=tag_extract&node=extract_money"))["data"]
        hit = next(o for o in pv2["overridden"] if o["part"] == "cap(1672)")
        self.assertEqual(hit["from"], "dim:1672")
        self.assertEqual(hit["chars"], 1)

    async def test_overview_layer_reads_the_same_account(self):
        """流程级「提示词」总览那一屏的分类、顺序、字数全部来自回参，前端不自己猜。

        钉住的是「换一条流程页面会不会说假话」：那一屏把节点按公共段 → 调用步 → 维度
        排开，每行说它有几份整份正文、现在是谁说了算。前端要是按 node 名前缀自己分，
        text_qc 的 ``llm.*``（只有档位、正文还在代码里）就会被说成「有整份模板可改」，
        业务照着这句话去找一个不存在的框。
        """
        data = (await self.get("/api/flow/config/nodes?type=tag_extract"))["data"]
        rows = data["nodes"]
        # 顺序就是页面编号的顺序：公共段（.* 结尾）在最前，维度在最后，中间是调用步
        self.assertTrue(all(n["node"].endswith(".*") for n in rows[:2]), rows[:2])
        first_dim = next(i for i, n in enumerate(rows) if n["kind"] == "dim")
        self.assertEqual({n["kind"] for n in rows[first_dim:]}, {"dim"})
        self.assertTrue(all(not n["node"].endswith(".*") and n["kind"] != "dim"
                             for n in rows[2:first_dim]))
        for n in rows:
            # 「管到几个下游」这句话在数据里，页面不用写死「六个分组」
            self.assertEqual({"node", "kind", "label", "desc", "applies_label"} - set(n), set())
        for n in rows[2:first_dim]:
            wholes = [p for p in n["parts"] if p["whole"]]
            self.assertEqual(sorted(p["scope"] for p in wholes), ["system", "user"], n["node"])
            for p in wholes:
                self.assertIsInstance(p["effective"], str)
                self.assertIn(p["source"], ("default", "flow", "node"))
                self.assertIsInstance(p["detached"], list)
        # 维度行管的是取值口径，不出整份正文——否则第三段那句话说「值域/上限/同义词」就假了
        self.assertEqual({p["key"] for p in rows[first_dim]["parts"] if p["whole"]}, set())
        # 自检那份：这一屏只在报问题时出现，标签提取现在讲得圆
        self.assertEqual([data["self_check"]["ok"], len(data["self_check"]["errors"])],
                         [True, 0])

        # 只有档位的流程：一个整份模板也没有，那一屏必须走「正文在代码里」那句
        other = (await self.get("/api/flow/config/nodes?type=text_qc"))["data"]
        self.assertEqual([p["whole"] for n in other["nodes"] for p in n["parts"]],
                         [False] * sum(len(n["parts"]) for n in other["nodes"]))
        self.assertEqual(other["self_check"], {})
        self.assertTrue(all(n["runtime"] for n in other["nodes"][0]["parts"]), other["nodes"][0])

        # 卡片上「提示词 · N 项」那个入口：能配的给条数，没开放的要明说不然页面会点出个空层
        flows = (await self.get("/api/flow/config/flows"))["data"]["flows"]
        by_key = {f["key"]: f for f in flows}
        self.assertEqual({"key", "name", "configurable", "nodes"} - set(by_key["tag_extract"]),
                         set())
        self.assertEqual(by_key["tag_extract"]["nodes"], len(rows))
        self.assertTrue(by_key["text_qc"]["configurable"])
        # 识别流程只有一次视觉调用，补上清单以后卡片上就要给入口：两条数进来是
        # 「公共段 + perceive_image」，缺一个就是清单和流程步骤对不上。
        self.assertTrue(by_key["alarm_recognize"]["configurable"])
        self.assertEqual(by_key["alarm_recognize"]["nodes"], 2)
        self.assertFalse(by_key["asr_transcribe"]["configurable"])

    async def test_get_one_prompt_returns_default_and_effective(self):
        body = (await self.get("/api/flow/config/prompt"
                               "?type=tag_extract&node=extract_base&part=red_lines"))["data"]
        self.assertEqual(body["source"], "default")
        self.assertIn("三条是硬性要求", body["default"])
        self.assertFalse(body["overridden"])

    async def test_put_stores_and_effective_follows(self):
        out = await self.put({"type": "tag_extract", "node": "extract.*",
                              "part": "red_lines", "content": "【红线】就一条：别编。"})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["data"]["stored"], "【红线】就一条：别编。")
        body = (await self.get("/api/flow/config/prompt"
                               "?type=tag_extract&node=extract_need&part=red_lines"))["data"]
        self.assertEqual(body["source"], "flow")
        self.assertEqual(body["effective"], "【红线】就一条：别编。")
        self.assertIn("就一条", rules.build_group_prompt("need", "x")[0])

    async def test_put_rejects_bad_content_and_stores_nothing(self):
        out = await self.put({"type": "tag_extract", "node": "dim:1672",
                              "part": "values", "content": "10万内\n15-20万"})
        self.assertFalse(out["ok"])
        self.assertIn("未提及", out["error"])
        self.assertIsNone(po.get(pp.FLOW_TYPE, "dim:1672", "values"))

    async def test_put_dim_cap_is_live_in_the_validator(self):
        await self.put({"type": "tag_extract", "node": "dim:1669",
                        "part": "cap", "content": "1"})
        items, _n, _m = rules.repair_items(
            [{"id": "1669", "value": "君越", "refs": [1]},
             {"id": "1669", "value": "君威", "refs": [1]}],
            "intent", rules.split_turns(DIALOG))
        self.assertEqual([i["value"] for i in items], ["君越"])

    async def test_preview_shows_sizes_without_calling_the_model(self):
        resp = await self.client.post("/api/flow/config/prompt/preview",
                                      json={"type": "tag_extract", "node": "extract_base"})
        data = resp.json()["data"]
        self.assertIn("你是绝对客观的文本分析机器", data["system"])
        self.assertGreater(data["dialogue_chars"], 0)
        self.assertTrue(data["sha1"])
        get_version = await self.get("/api/flow/config/prompt/preview"
                                     "?type=tag_extract&node=dim:1672")
        self.assertEqual(get_version["data"]["node"], "extract_money")

    async def test_delete_falls_back_and_node_reset_works(self):
        await self.put({"type": "tag_extract", "node": "extract_base",
                        "part": "red_lines", "content": "【红线】本组版。"})
        await self.put({"type": "tag_extract", "node": "extract_base",
                        "part": "persona", "content": "本组角色。"})
        resp = await self.client.delete("/api/flow/config/prompt"
                                        "?type=tag_extract&node=extract_base")
        self.assertEqual(resp.json()["data"]["deleted"], 2)
        self.assertNotIn("本组版", rules.build_group_prompt("base", "x")[0])

    async def test_unknown_flow_and_node_are_reported_not_500(self):
        out = await self.get("/api/flow/config/nodes?type=no_such_flow")
        self.assertFalse(out["ok"])
        self.assertIn("找不到流程", out["error"])
        out = await self.get("/api/flow/config/prompt/preview"
                             "?type=tag_extract&node=extract_nothere")
        self.assertFalse(out["ok"])
        self.assertIn("没有这个节点", out["error"])

    async def test_flow_without_parts_module_says_not_open(self):
        """还没声明档位清单的流程：要说「未开放」，不能给一个空壳让人以为能改。

        这条用例换过两次探针：2026-10-28 之前拿 badge_qc 写，那天它确实没有清单；
        工牌质检有了运行参数段以后换成 alarm_recognize（那时识别流程只有一次视觉调用，
        档位还只读 ``DASHSCOPE_VL_MODEL``）；识别流程补上清单以后换成 asr_transcribe ——
        它的模型调用在 ASR 厂商层（``ASR_MODEL`` 那一档），今天没有大模型档位可配。
        """
        out = await self.get("/api/flow/config/nodes?type=asr_transcribe")
        self.assertFalse(out["ok"])
        self.assertIn("未开放提示词配置", out["error"])

    async def test_runtime_only_flows_are_now_configurable(self):
        """档位解析升成公共能力以后，各条流程都有自己的节点清单。

        2026-11-17 之前这条用例是「每条流程都只有运行参数两段」，盯的是别把正文分段
        漏声明。AI 值守两条链路把正文搬进编排台（D3）之后，这句话对它们不再成立，
        于是拆成两边各钉一边：

        * 文本质检、工牌质检 —— 正文仍写在流程代码里，清单里**不许**冒出非运行参数段
          （冒出来就是页面在让人改一段程序根本不读的正文）；
        * AI 值守两条 —— 结点名不变（改结点名会让页面上已经配好的档位找不到家），
          正文段一格不多一格不少，且程序真的读每一格：那件事由
          ``app/tests/alarm_prompts_test.py`` 用替掉的 ``vl_completion`` /
          ``chat_completion`` 逐格证，这里不重复。
        """
        for type_, expect_nodes in (("text_qc", {"llm.*", "extract", "sensitive_check"}),
                                    ("badge_qc", {"llm.*", "extract"})):
            out = await self.get(f"/api/flow/config/nodes?type={type_}")
            self.assertTrue(out["ok"], type_ + ": " + str(out.get("error")))
            got = out["data"]["nodes"]
            self.assertEqual({n["node"] for n in got}, expect_nodes, type_)
            for n in got:
                self.assertEqual({p["key"] for p in n["parts"]},
                                 {"model", "thinking"}, f"{type_}/{n['node']}")
                self.assertTrue(all(p["runtime"] for p in n["parts"]),
                                f"{type_}/{n['node']} 出现非运行参数段")

        from common import alarm_prompts as ap

        flows = (await self.get("/api/flow/config/flows"))["data"]["flows"]
        for type_, expect_nodes in (
                ("alarm_config", {"llm.*", "semantic", "understand", "clarify_time"}),
                ("alarm_recognize", {"vl.*", "perceive_image"})):
            out = await self.get(f"/api/flow/config/nodes?type={type_}")
            self.assertTrue(out["ok"], type_ + ": " + str(out.get("error")))
            self.assertTrue([f for f in flows if f["key"] == type_][0]["editable_text"],
                            type_)
            got = out["data"]["nodes"]
            self.assertEqual({n["node"] for n in got}, expect_nodes, type_)
            for n in got:
                body = [p for p in n["parts"] if not p["runtime"]]
                self.assertEqual({p["key"] for p in body},
                                 {s["key"] for s in ap.parts_for(type_, n["node"])},
                                 f"{type_}/{n['node']}")
                for p in body:
                    self.assertIn(p["scope"], ("system", "user"), p["key"])
                    self.assertTrue(p["hint"], f"{type_}/{n['node']}/{p['key']} 没说这格是干什么的")

    async def test_the_panel_reads_the_chain_from_the_flow(self):
        """页签上那行回落链、那句「留空跟随到哪」都由接口给，前端不再写死标签提取的说法。

        钉成定值的原因和分段覆盖同源那批用例一样：换一条流程就说错话（给文本质检报
        一层 TAG_LLM_MODEL，业务会去设置中心找一个只管标签提取的键）。
        """
        tag = (await self.get("/api/flow/config/nodes?type=tag_extract"))["data"]
        self.assertEqual(tag["runtime_chain"],
                         ["本节点", "公共段", "设置中心 TAG_LLM_MODEL",
                          "设置中心 DASHSCOPE_MODEL（默认大模型）", ".env",
                          "代码兜底 qwen-max"])
        self.assertIn("实测", tag["runtime_note"])

        qc = (await self.get("/api/flow/config/nodes?type=text_qc"))["data"]
        self.assertEqual(qc["runtime_chain"],
                         ["本节点", "公共段", "设置中心 DASHSCOPE_MODEL（默认大模型）",
                          ".env", "代码兜底 qwen-max"])
        self.assertEqual(qc["runtime_note"], "")      # 没测过就别在页面上编代价
        self.assertTrue(all(n.get("applies_label") for n in qc["nodes"]),
                        "公共段那句「一次管几个」要靠节点自己说")

        row = (await self.get("/api/flow/config/prompt"
                              "?type=text_qc&node=extract&part=model"))["data"]
        self.assertEqual(row["follow_label"], "跟随设置中心 · 默认大模型")
        th = (await self.get("/api/flow/config/prompt"
                             "?type=text_qc&node=extract&part=thinking"))["data"]
        self.assertIn("不发这个键", th["follow_label"])
        trow = (await self.get("/api/flow/config/prompt"
                               "?type=tag_extract&node=extract_need&part=model"))["data"]
        self.assertIn("TAG_LLM_MODEL", trow["follow_label"])

        # 识别流程那一条链必须是视觉档：文本的「默认大模型」存的是对话模型名，
        # 发给视觉接口只会回「模型不存在」。链上少一层或多一层，页面就会把人往
        # 一个不存在的设置项上引。请求级档位那一层只有声明了它的流程（识别）会出现，
        # 上面 text_qc 那条链里没有它 —— 这两份清单各说各的才对。
        rec = (await self.get("/api/flow/config/nodes?type=alarm_recognize"))["data"]
        self.assertEqual(rec["runtime_chain"],
                         ["本节点", "公共段",
                          "本次请求的 model_tier（high/mid/low → 设置中心三档对照表）",
                          "设置中心 DASHSCOPE_VL_MODEL",
                          ".env DASHSCOPE_VL_MODEL", f"代码兜底 {FALLBACK_VL_MODEL}"])
        self.assertEqual(rec["runtime_note"], "")
        rrow = (await self.get("/api/flow/config/prompt"
                               "?type=alarm_recognize&node=perceive_image&part=model"))["data"]
        # 留空的第一落点是请求里那个词，不是钉死档：页面说错一层，运维就会拿着
        # DASHSCOPE_VL_MODEL 去解释一条明明带了 model_tier 的调用。
        self.assertIn("model_tier", rrow["follow_label"])
        pv = (await self.get("/api/flow/config/prompt/preview"
                             "?type=alarm_recognize&node=perceive_image"))["data"]
        rt = pv["runtime"]
        # 视觉档不许在任何一层冒充文本档：报「默认大模型」就是把对话模型名发给了视觉接口。
        self.assertNotEqual(rt["model_from"], "global", rt)
        self.assertNotEqual(rt["model_from_key"], "DASHSCOPE_MODEL", rt)
        self.assertEqual(rt["model"], FALLBACK_VL_MODEL, rt)
        # 这一档必须是「明确关思考」，不能是不发这个键：三档默认开思考，
        # 不表态等于把每次调用从 5~9 秒换成几十秒，钱也多花一倍以上。
        self.assertIs(rt["thinking"], False, rt)
        throw = (await self.get("/api/flow/config/prompt"
                                "?type=alarm_recognize&node=perceive_image&part=thinking")
                 )["data"]
        self.assertIn("ALARM_VL_THINKING", throw["follow_label"])

        # 配置链路那两步 12-08 也接上了同一格：以前压根不发 enable_thinking，
        # 而 qwen3.8-flash 的默认是开思考 —— 台上实测一句难句先想 5,134 个 token、60.9 秒。
        with mock.patch.dict(os.environ, {"DASHSCOPE_MODEL": "qwen3.8-flash",
                                          "ALARM_LLM_THINKING": ""}):
            st._vals.pop("ALARM_LLM_THINKING", None)
            cpv = (await self.get("/api/flow/config/prompt/preview"
                                  "?type=alarm_config&node=understand"))["data"]
            crow = (await self.get("/api/flow/config/prompt"
                                   "?type=alarm_config&node=understand&part=thinking"))["data"]
        self.assertIs(cpv["runtime"]["thinking"], False, cpv["runtime"])
        self.assertIn("ALARM_LLM_THINKING", crow["follow_label"])

    async def test_the_data_self_check_travels_with_the_node_list(self):
        """清单接口顺带回一份「这份数据现在讲不讲得圆」，页面不用另开接口。

        这条用例同时钉住三件事：自检没有 error；节点清单的**形状**等于那份数据
        （每个分组一个节点、每个标签一个节点、每个维度一个节点，外加两段公共段）；
        公共段那句「一次管几个」用的是现算的数 —— 加一维时如果哪里还写着 21，
        这三个断言里至少有一个会红。
        """
        tag = (await self.get("/api/flow/config/nodes?type=tag_extract"))["data"]
        sc = tag["self_check"]
        self.assertTrue(sc["ok"], sc["errors"])
        self.assertEqual(sc["errors"], [])
        nodes = tag["nodes"]
        self.assertEqual(sc["dimensions"], len([n for n in nodes if n["kind"] == "dim"]))
        self.assertEqual(sc["groups"], len([n for n in nodes if n["kind"] == "extract"]) - 1)
        self.assertEqual(sc["summary_tags"],
                         len([n for n in nodes if n["kind"] == "summary"]) - 1)
        self.assertEqual(len(nodes), 2 + sc["groups"] + sc["summary_tags"] + sc["dimensions"])
        self.assertEqual(nodes[0]["applies_label"], f"{sc['groups']} 个提取分组")
        self.assertEqual(nodes[1]["applies_label"], f"{sc['summary_tags']} 个总结标签")
        # 没有维度清单这种数据的流程不硬造一层：回空字典，页面按「没有这一层」处理
        qc = (await self.get("/api/flow/config/nodes?type=text_qc"))["data"]
        self.assertEqual(qc["self_check"], {})

    async def test_written_override_survives_a_process_cache_reload(self):
        """模拟另一个进程：缓存被清空后从库里重新读出来，值还得是改过的那版。"""
        await self.put({"type": "tag_extract", "node": "dim:1669",
                        "part": "cap", "content": "4"})
        po._vals.clear()
        await po.load(force=True)
        self.assertEqual(po.get(pp.FLOW_TYPE, "dim:1669", "cap"), "4")
        self.assertEqual(pp.get_dim("1669")["max"], 4)

    async def test_who_and_when_reaches_the_page(self):
        """改一格要留下「谁、什么时候」：界面上那枚「已改过」以前只说得出改过。"""
        await self.put({"type": "tag_extract", "node": "extract.*", "part": "model",
                        "content": "qwen3.8-flash", "updated_by": "业务-张三"})
        stamps = (await self.get("/api/flow/config/nodes?type=tag_extract"))["data"]["stamps"]
        self.assertEqual(stamps["extract.*"]["model"]["by"], "业务-张三")
        self.assertRegex(stamps["extract.*"]["model"]["at"], r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$")
        one = (await self.get("/api/flow/config/prompt"
                              "?type=tag_extract&node=extract.*&part=model"))["data"]
        self.assertEqual(one["changed_by"]["by"], "业务-张三")
        # 没改过的段不硬造一个空壳，页面按「没有归因」处理
        self.assertEqual(stamps.get("extract_base", {}).get("model", {}), {})

    async def test_second_write_keeps_the_first_version_reachable(self):
        """覆盖表只存现在这一版，第二次写不能把第一次冲掉 —— 否则改坏了只能凭记忆重打。"""
        await self.put({"type": "tag_extract", "node": "dim:1669", "part": "cap",
                        "content": "4", "updated_by": "李四"})
        await self.put({"type": "tag_extract", "node": "dim:1669", "part": "cap",
                        "content": "9", "updated_by": "王五"})
        rows = (await self.get("/api/flow/config/prompt/history"
                               "?type=tag_extract&node=dim:1669&part=cap"))["data"]["history"]
        self.assertEqual([r["new"] for r in rows], ["9", "4"])       # 新的在前
        self.assertEqual([r["by"] for r in rows], ["王五", "李四"])
        self.assertIsNone(rows[-1]["old"])                           # 第一次之前吃默认值
        self.assertEqual(rows[0]["old"], "4")
        # 「回到那一版」就是把它 PUT 回去：不另开一条绕过校验的路
        await self.put({"type": "tag_extract", "node": "dim:1669", "part": "cap",
                        "content": rows[0]["old"], "updated_by": "李四"})
        self.assertEqual(pp.get_dim("1669")["max"], 4)
        self.assertEqual(len((await self.get("/api/flow/config/prompt/history"
                                             "?type=tag_extract&node=dim:1669"))["data"]
                             ["history"]), 3)

    async def test_reset_to_default_is_recorded_too(self):
        """「恢复默认」本身是一次改动：不记这一笔，删掉的那一版就彻底找不回来。"""
        await self.put({"type": "tag_extract", "node": "dim:1669", "part": "cap",
                        "content": "4", "updated_by": "赵六"})
        await self.client.delete("/api/flow/config/prompt"
                                 "?type=tag_extract&node=dim:1669&part=cap"
                                 "&updated_by=赵六")
        await po.load(force=True)
        self.assertIsNone(po.get(pp.FLOW_TYPE, "dim:1669", "cap"))
        rows = (await self.get("/api/flow/config/prompt/history"
                               "?type=tag_extract&node=dim:1669&part=cap"))["data"]["history"]
        self.assertEqual(rows[0]["action"], "delete")
        self.assertEqual(rows[0]["old"], "4")
        self.assertIsNone(rows[0]["new"])
        self.assertEqual(rows[0]["revert_to"], "4")                  # 还能一键捞回来
        self.assertEqual((await self.get("/api/flow/config/nodes?type=tag_extract"))
                         ["data"]["stamps"].get("dim:1669", {}), {})

    async def test_flows_says_whether_text_is_editable(self):
        """入口判据是「有没有能改的正文」，不是「有没有段落清单」：文本质检只有档位，
        入口若还写成「提示词」，点进去第一屏就说改不到正文。"""
        data = (await self.get("/api/flow/config/flows"))["data"]["flows"]
        tag = next(f for f in data if f["key"] == "tag_extract")
        qc = next(f for f in data if f["key"] == "text_qc")
        self.assertTrue(tag["editable_text"])
        self.assertFalse(qc["editable_text"])
        self.assertTrue(qc["configurable"])          # 清单是有的，能改的只是档位
        self.assertEqual(tag["overridden"], 0)       # 用例跑在空库上
        await self.put({"type": "tag_extract", "node": "dim:1669", "part": "cap",
                        "content": "4"})
        after = next(f for f in (await self.get("/api/flow/config/flows"))["data"]["flows"]
                     if f["key"] == "tag_extract")
        self.assertEqual(after["overridden"], 1)

    async def test_last_run_is_reported_without_breaking_the_list(self):
        """最近一次运行只是配置屏角上的一句对照话，查不到就回空，不能带走整份清单。"""
        data = (await self.get("/api/flow/config/nodes?type=tag_extract"))["data"]
        self.assertEqual(data["last_run"], {})       # 空库里没跑过
        from common import task_repo

        await task_repo.submit("tag_extract", input={"text": "x"})
        row = await task_repo.latest_for_flow("tag_extract")
        self.assertIsNotNone(row)
        again = (await self.get("/api/flow/config/nodes?type=tag_extract"))["data"]
        self.assertEqual(again["last_run"]["task_id"], row.task_id)
        self.assertEqual(again["last_run"]["status"], row.status)


if __name__ == "__main__":
    unittest.main(verbosity=2)
