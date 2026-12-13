# -*- coding: utf-8 -*-
"""摆给客户的候选，必须是识别侧给得出依据的那几条（12-13 补的第二笔）。

漏口是这样长出来的：12-09 把「绝对距离 / 要靠前后两帧 / 持续行为 / 主观意图 / 没给准数的数量」
这五族挡在出路那一屏（``way_out_candidate``，当时注释写着"收在这一处，四条读它的路上都漏不掉"）；
12-10 又把逐条确认那一屏的候选改成「模型按客户那句联想」（``slot_choices``），而那一行抄的是
模型**原始** ``nearest`` —— 没接那道闸。于是同一批标签两种命运：出路屏拦掉，候选屏成按钮，
客户点一下还直接落进 ``focus_events``。

这一笔把闸挪到**写入那一处**（一把尺子一个出处），并钉住三条：
① 被拦的那几条既不在出路句子里，也不在候选按钮里；
② 点它落不进草稿（回 None → 交自由文本那条路，程序不替客户猜）；
③ 客户自己那条规则不受影响 —— 这道闸只管我方**推荐**的写法，替他改需求是另一码事
   （「深夜有人徘徊」照旧入库、挂精度提示，判据见 :func:`suspicious_labels` 那一路）。
"""
import asyncio
import json
import os
import sys
import unittest
from unittest import mock

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)
_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from common import alarm_core as core  # noqa: E402

# 五族各挑一条（每条都实测过 way_out_candidate 回 False）；右边那批是一条都不许误伤的，
# 含「门开着」这一族 —— 可开合物件按**状态**放行是 12-12 定的，别被这道闸顺手摘掉
_REJECTED = ["人员徘徊", "门口逗留", "人员尾随", "离货架两米有人",
             "有人在踩点", "3-5个人出现", "钱箱被拿走"]
_ACCEPTED = ["门口出现人员", "车辆进入", "包裹出现", "狗出现", "门开着"]


class SlotCandidatesUnitTest(unittest.TestCase):
    """:func:`slot_candidates`：形状 + 能不能设，两把现成尺子，不新立名单。"""

    def test_rejects_the_five_families_and_keeps_the_rest(self) -> None:
        got = core.slot_candidates(_REJECTED + _ACCEPTED)
        self.assertEqual(got, _ACCEPTED, got)

    def test_a_string_instead_of_a_list_does_not_split_into_characters(self) -> None:
        """模型把 ``nearest`` 写成一个字符串（老版常见）：整条判，不能拆成字。"""
        self.assertEqual(core.slot_candidates("人员出现"), ["人员出现"])
        self.assertEqual(core.slot_candidates("人员徘徊"), [])
        self.assertEqual(core.slot_candidates(None), [])
        self.assertEqual(core.slot_candidates([{"label": "人员出现"}]), [])

    def test_dedupe_and_shape(self) -> None:
        got = core.slot_candidates(["门口出现人员", "门口出现人员 ",
                                    "这条规则请写成一句完整的话而不是一个标签所以肯定超了",
                                    "车辆进入"])
        self.assertEqual(got, ["门口出现人员", "车辆进入"], got)

    def test_one_ruler_for_both_screens(self) -> None:
        """出路那句念的几条与候选按钮那几条必须是同一份（同一事实只准有一个出处）。"""
        nearest = _REJECTED + _ACCEPTED
        ext = {"nearest": nearest, "gap": ""}
        way_labels, _ = core._nearest_way_out(ext, "cn")
        self.assertEqual(way_labels, core.slot_candidates(nearest)[:core.NEAREST_MAX])


class CandidateScreenTest(unittest.TestCase):
    """逐条确认那一屏与「这句只缺对象」那一屏：被拦的写法摆不出来也点不动。"""

    def _draft(self) -> dict:
        d = core.draft_default()
        d["focus_events"] = []
        d["slot_choices"] = core.slot_candidates(_REJECTED + _ACCEPTED)
        return d

    def test_options_never_carry_an_unjudgeable_label(self) -> None:
        opts = core.ask_options(core.ASK_EVENTS, self._draft(), "看好门口")
        self.assertTrue(opts)
        for bad in _REJECTED:
            self.assertNotIn(bad, opts)

    def test_clicking_a_rejected_label_does_not_write_it_into_the_rule(self) -> None:
        """点不中就不落草稿（回 None → 交模型那一路），不能"客户点了就当他要"。"""
        d = self._draft()
        for bad in _REJECTED:
            with self.subTest(bad=bad):
                self.assertIsNone(core.apply_choice(core.ASK_EVENTS, bad, d))

    def test_the_object_default_sentence_follows_the_gated_list(self) -> None:
        """「这句只缺对象」那一屏默认那条与问句里念的，都从过完闸的名单出。"""
        d = self._draft()
        d["time_ranges"] = [{"start": "22:00", "end": "08:00"}]
        d["time_said"] = True
        q = core.ask_question(core.ASK_EVENTS, "cn", d, "晚上10点后盯着门口")
        for bad in _REJECTED:
            self.assertNotIn(bad, q)


class UnderstandWiringTest(unittest.TestCase):
    """接线：模型原始 ``nearest`` 带着被拦的那几条进 understand，草稿里只剩过闸的。"""

    @staticmethod
    def _reply(nearest) -> str:
        return json.dumps({"understood": True, "supported": True, "unsupported_reason": "",
                           "scene": "商铺/门店", "focus_events": ["人员出现"],
                           "mute_events": [], "mute_abstract": False, "time_range": None,
                           "region": None, "nearest": nearest, "gap": "要判在不在，一张画面看得到",
                           "summary": ""}, ensure_ascii=False)

    def _draft(self, nearest) -> dict:
        from flows.alarm_config import steps
        ctx = {"text": "看好门口那块", "lang": "", "turn": 1, "tenant_id": None}

        async def fake(system, user, **kw):
            return self._reply(nearest)

        with mock.patch.object(core, "chat_completion", fake), \
                mock.patch.object(core, "intent_v2_on", lambda tenant_id=None: True):
            out = asyncio.run(steps.understand(ctx))
        self.assertTrue(out.ok, getattr(out, "error", None))
        return (out.data or {}).get("draft") or {}

    def test_the_gate_runs_at_the_write_point(self) -> None:
        d = self._draft(["人员徘徊", "门口出现人员"])
        self.assertEqual(d.get("slot_choices"), ["门口出现人员"])

    def test_the_customers_own_rule_survives_the_gate(self) -> None:
        """闸只吃候选：客户那句抽出来的规则一条不少（替他改需求不是这道闸的活儿）。"""
        d = self._draft(["人员徘徊"])
        self.assertEqual(core.rule_labels(d.get("focus_events")), ["人员出现"])
        self.assertFalse(d.get("slot_choices"),
                         "候选一条都不摆（没剩下合规的就整格不写），但客户那条规则照原样留着")


if __name__ == "__main__":
    unittest.main()
