# -*- coding: utf-8 -*-
"""「把整份常见清单铺回来」这一形状（12-13 移植，12-14 重挂在段1 机制上）。

形状长这样（真模型 12-13 实测）：客户说「有情况通知我」「晚上有动静」，段2 回
`focus_events=["人员出现","车辆出现","宠物出现","包裹出现","人员进入","人员离开","人员出现"]`
且 `supported=true` —— 一句模糊话被落成六条规则，每条都会响，比空规则更坏。

12-13 那一版用「写法与原话有没有字面重合」判，外语屏上不成立（客户说英文、写法是中文规范值，
永远零重合）；12-14 这版改成只比 `supported_events()` 那份清单的**覆盖形状**，
与语言无关，也不新增词表、不加映射类型。
出口与 `object_unresolved` 合并在同一个判据处（steps 的 `_object_stop`），屏上不写第二份。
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

CAT = [str(x) for x in core.supported_events() if str(x).strip()]


def _ext(labels, named=True, scope="single", **over) -> dict:
    ext = {"understood": True, "supported": True, "unsupported_reason": "",
           "scene": "未提及", "focus_events": list(labels), "mute_events": [],
           "mute_abstract": False, "time_range": None, "region": None,
           "nearest": list(labels), "gap": "", "summary": ""}
    ext["intent"] = {"subject": "情况", "subject_base": "无", "direction": "present",
                     "place": "", "subject_scope": scope, "openable": False,
                     "subject_named": named, "evidence": {"subject": "情况"}}
    ext.update(over)
    return ext


class WholeListAnswerTest(unittest.TestCase):
    """:func:`whole_list_answer`：铺满才算，三条不收的形状各自钉住。"""

    def test_full_dump_is_caught_even_when_the_model_claims_an_object(self) -> None:
        """模型嘴上答"说出东西名了"、手上正好铺满清单 —— 这种自相矛盾代码不替它认。"""
        self.assertTrue(core.whole_list_answer(_ext(CAT)))
        self.assertTrue(core.whole_list_answer(_ext(CAT[:5])))   # ≥5 且占清单六成

    def test_the_all_events_sentence_is_not_this_shape(self) -> None:
        self.assertFalse(core.whole_list_answer(_ext(CAT, scope="all")),
                         "「所有事件都报」那一档走追问，不是照抄")

    def test_fewer_than_the_floor_passes(self) -> None:
        self.assertFalse(core.whole_list_answer(_ext(CAT[:4])),
                         "客户自己点三四样对象是正常说法（「有人有车有狗有包裹」）")

    def test_any_label_outside_the_list_passes(self) -> None:
        mixed = CAT[:5] + ["货架旁三轮车出现"]
        self.assertFalse(core.whole_list_answer(_ext(mixed)),
                         "写法里带客户原词就不是照抄")

    def test_the_mute_side_uses_the_same_shape(self) -> None:
        ext = {"focus_events": [], "mute_events": list(CAT), "intent": {"subject_scope": "single"}}
        self.assertTrue(core.whole_list_answer(ext))

    def test_the_two_sides_are_not_added_together(self) -> None:
        """关注四条 + 勿扰三条 = 七条，但不是"某一栏铺满"，不许算照抄。"""
        ext = {"focus_events": CAT[:4], "mute_events": CAT[4:],
               "intent": {"subject_scope": "single"}}
        self.assertFalse(core.whole_list_answer(ext))


class OneExitForBothRulersTest(unittest.TestCase):
    """两条判据、一条出口：`_object_stop` 是唯一汇合点，屏上那一步只有一份。"""

    def _stop(self, ext, text, base=None):
        from flows.alarm_config.steps import _object_stop
        return _object_stop(ext, text, base if base is not None else core.draft_default())

    def test_named_false_stops(self) -> None:
        self.assertTrue(self._stop(_ext(["车辆出现"], named=False), "单双号轮流"))

    def test_full_dump_stops_even_with_named_true(self) -> None:
        self.assertTrue(self._stop(_ext(CAT, named=True), "有情况通知我"))

    def test_a_normal_sentence_does_not_stop(self) -> None:
        self.assertFalse(self._stop(_ext(["人员进入"], named=True, scope="single",
                                        intent=None) if False else
                                   dict(_ext(["人员进入"], named=True),
                                        intent={**_ext([], named=True)["intent"],
                                                "subject": "人", "subject_base": "人",
                                                "evidence": {"subject": "有人"}}),
                                   "有人进店里就提醒我"))

    def test_an_answer_turn_never_stops(self) -> None:
        """客户在回答时段那一问：base 里已有规则，判据再对也不能立记号、不能抹规则。"""
        base = core.draft_default()
        base["focus_events"] = ["人员进入"]
        self.assertFalse(self._stop(_ext(CAT), "晚上10点后", base))


class FlowWiringTest(unittest.TestCase):
    """接线：铺满清单那一句走完 understand 后，事件一条不落、游标只剩对象。"""

    def _run(self, text, payload):
        from flows.alarm_config import steps
        from flows.engine import FlowSuspend
        ctx = {"text": text, "lang": "", "turn": 1, "tenant_id": None}

        async def fake(system, user, **kw):
            return json.dumps(payload, ensure_ascii=False)

        with mock.patch.object(core, "chat_completion", fake), \
                mock.patch.object(core, "intent_v2_on", lambda t=None: True):
            try:
                u = asyncio.run(steps.understand(ctx))
            except FlowSuspend as s:
                return {"draft": s.state or {}, "屏上": str(s.reason), "asked": s.asked}
            if not u.ok:
                return {"error": str(u.error), "data": u.data or {}}
            ctx["understand"] = u.data
            try:
                c = asyncio.run(steps.clarify_scope(ctx))
                return {"draft": (c.data or {}).get("draft") or {}, "屏上": "", "asked": ""}
            except FlowSuspend as s:
                return {"draft": (s.state or {}), "屏上": str(s.reason), "asked": s.asked}

    def test_the_dump_never_lands_and_the_cursor_stops(self) -> None:
        r = self._run("有情况通知我", _ext(CAT, named=True))
        draft = r.get("draft") or {}
        self.assertEqual(core.rule_labels(draft.get("focus_events")), [],
                         "那六条一条都不许落进草稿")
        self.assertTrue(draft.get("object_pending"), "记号要立上")
        self.assertEqual(core.unconfirmed_slots(draft), ["object"], "②③④ 不再列出")
        self.assertNotIn("给您设上", r.get("屏上", ""), "屏上不许再兜一条对象")
        self.assertIn("说一下要盯什么", r.get("屏上", ""))


if __name__ == "__main__":
    unittest.main()
