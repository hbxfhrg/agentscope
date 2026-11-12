# -*- coding: utf-8 -*-
"""对外结果这一层的测试：调用方收到的 JSON 里只该有流程声明要的字段。

跑法::

    python app/tests/outward_test.py

:mod:`common.outward` 切的是「这一步跑了什么」和「客户该收到什么」这两件事的界。标签
提取一次跑 17 步，收尾那步 14,305 字里 6,379 字是诊断（生效提示词指纹、每组每标签的
token、程序改动记账），改造前这些连同另外 16 步的正文（合计 109,833 字节）一起跟着
回调发出去。测试守四条：

1. **声明就是那两块**：``tag_extract`` 的 output 落在 ``assemble_result`` 的
   ``detailed_extraction`` + ``summary_tags``，注册表把它带在运行期；
2. **没声明的流程一个字都不变**：``passenger_flow`` 这类照旧给全部步骤全文，回调体里
   还是 ``result.steps.<步骤名>``；
3. **引用要回表**：主表里那格是引用时取到全文再摘字段，取不到（步骤行被清）给空结果，
   不凭空造字段；
4. **白名单漏了的键不补**：声明里写了个输出节点没有的字段，那份对外结果里就没有它，
   而不是冒出个 ``null`` 让调用方以为是业务值。
"""
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock
from unittest.async_case import IsolatedAsyncioTestCase

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from common import outward, result_refs  # noqa: E402

# 收尾节点的真实形状（诊断那两块故意放进来，看它们会不会漏出去）
NODE_OUTPUT = {
    "detailed_extraction": [{"id": "1672", "value": "15-20 万", "evidence_ref": 3}],
    "summary_tags": {"预算与购车方式标签": [{"id": "t1", "value": "客户预算 15-20 万"}]},
    "quality": {"tokens": {"total": 99999}, "prompts": {"base": {"sha1": "b970d14e689b"}}},
    "meta": {"dimensions": 21, "model_calls": 13},
}


class DeclarationTest(unittest.TestCase):
    def test_tag_extract_declares_two_blocks(self):
        d = outward.declaration("tag_extract")
        self.assertEqual(d["node"], "assemble_result")
        self.assertEqual(d["fields"], ["detailed_extraction", "summary_tags"])
        self.assertTrue(outward.is_declared("tag_extract"))

    def test_flows_without_the_declaration_are_not_marked(self):
        self.assertFalse(outward.is_declared("passenger_flow"))
        self.assertFalse(outward.is_declared("根本没有这条流程"))


class FromCtxTest(unittest.TestCase):
    """同步直调那条路：引擎 ctx 里的每步输出都在内存，摘字段不用回表。"""

    def test_only_declared_fields_survive(self):
        ctx = {"assemble_result": NODE_OUTPUT, "split_turns": {"turns": 7}, "_fid": "t1"}
        sent = outward.from_ctx("tag_extract", ctx)
        self.assertEqual(set(sent), {"detailed_extraction", "summary_tags"})
        self.assertNotIn("quality", sent)
        self.assertNotIn("meta", sent)

    def test_undeclared_flow_keeps_every_step(self):
        ctx = {"match_rules": {"x": 1}, "notify": {"y": 2}, "_fid": "t1", "_status": "ok"}
        self.assertEqual(outward.from_ctx("passenger_flow", ctx),
                         {"match_rules": {"x": 1}, "notify": {"y": 2}})

    def test_declared_field_missing_from_the_node_stays_missing(self):
        d = {"node": "assemble_result", "fields": ["detailed_extraction", "summary_report"]}
        with mock.patch.object(outward, "declaration", return_value=d):
            sent = outward.from_ctx("tag_extract",
                                    {"assemble_result": {"detailed_extraction": []}})
        self.assertEqual(sent, {"detailed_extraction": []})

    def test_node_output_that_is_not_a_dict_gives_empty(self):
        ctx = {"assemble_result": "一句话正文"}
        self.assertEqual(outward.from_ctx("tag_extract", ctx), {})


class _StubStore:
    """内存版步骤表：``get`` 给 StepResult 那层，取不到按 KeyError（和真 store 一致）。"""

    def __init__(self, stored=None):
        self._stored = stored

    async def get(self, task_id: str, step_name: str):
        if self._stored is None:
            raise KeyError(f"{task_id}/{step_name}")
        return self._stored


def _row(flow_type: str, steps: dict) -> SimpleNamespace:
    return SimpleNamespace(task_id="t-outward", flow_type=flow_type,
                           result={"steps": steps, "elapsed_ms": 12})


class PublicResultTest(IsolatedAsyncioTestCase):
    async def test_inline_node_output_is_filtered(self):
        sent = await outward.public_result(_row("tag_extract", {"assemble_result": NODE_OUTPUT}))
        self.assertEqual(list(sent), ["detailed_extraction", "summary_tags"])

    async def test_ref_is_resolved_from_the_step_table(self):
        ref = {result_refs.REF_KEY: "assemble_result", "data_bytes": 40000}
        with mock.patch("common.flow_store.get_store",
                        return_value=_StubStore({"ok": True, "data": NODE_OUTPUT})):
            sent = await outward.public_result(_row("tag_extract", {"assemble_result": ref}))
        self.assertEqual(sent["summary_tags"], NODE_OUTPUT["summary_tags"])

    async def test_purged_step_gives_an_empty_result_instead_of_fabrication(self):
        ref = {result_refs.REF_KEY: "assemble_result", "data_bytes": 40000}
        with mock.patch("common.flow_store.get_store", return_value=_StubStore(None)):
            sent = await outward.public_result(_row("tag_extract", {"assemble_result": ref}))
        self.assertEqual(sent, {})

    async def test_undeclared_flow_still_gets_all_steps_expanded(self):
        """没声明 output 的流程，回调体一个字节都不该变 —— 别的通知方在读 result.steps。"""
        steps = {"transcribe": {result_refs.REF_KEY: "transcribe", "data_bytes": 9},
                 "summarize": {"chars": 3}}
        with mock.patch("common.flow_store.get_store",
                        return_value=_StubStore({"ok": True, "data": {"text": "全文"}})):
            sent = await outward.public_result(_row("demo_big", steps))
        self.assertEqual(sent["steps"]["transcribe"], {"text": "全文"})
        self.assertEqual(sent["steps"]["summarize"], {"chars": 3})
        self.assertEqual(sent["elapsed_ms"], 12)


if __name__ == "__main__":
    unittest.main(verbosity=2)
