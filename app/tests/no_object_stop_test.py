# -*- coding: utf-8 -*-
"""对象没说出来 → 屏上停在那一问：不兜底事件、不推进 ②③（12-13 现场复现）。

现场：H5「AI 值守 · 真实接口」输入「单双号轮流」，回包里 `config.focus_events=["车辆出现"]`、
问句「这条规则我推荐按「车辆出现」给您设上」，`unconfirmed` 还把 生效时间 / 检测区域 一起列出。
用户的规则原话：**识别不出对象就让他补** —— 对象没定，后面每一格都是在给一条没根的规则填参数。

判据只认段1 那一格 `subject_named`（「客户有没有说出一个能画框的东西名」）。刻意**不用**
"写法与原话有没有字面重合"那种尺子：外语屏里客户说英文、写法是中文规范值，永远零重合，
第一版就是这么把「alert me when someone enters」误拦的（复测当场照出来，见 alarm_lang_test）。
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
from flows.engine import FlowSuspend  # noqa: E402


class _Raised:
    """把 understand 自己抛出的挂起伪装成 StepResult，测试里统一按"屏上那一屏"断言。"""

    def __init__(self, s):
        self._s = s
        self.ok = True
        self.data = {"draft": s.state or {}}

    @property
    def question(self):
        return str(self._s.reason)


def steps_object_stop(ext, text, base):
    from flows.alarm_config.steps import _object_stop
    return _object_stop(ext, text, base)


def _ext(labels=(), named=False, **it_kw) -> dict:
    it = {"subject": "", "subject_base": "无", "subject_scope": "single",
          "openable": False, "place": "", "subject_named": named,
          "evidence": {"subject": "unknown"}}
    it.update(it_kw)
    return {"understood": True, "supported": True, "focus_events": list(labels),
            "mute_events": [], "nearest": list(labels), "intent": it}


class ObjectUnresolvedTest(unittest.TestCase):
    """判据本身：客户没说东西名、模型却兜出一条写法，这种半识别也算没认出来。"""

    def test_unnamed_subject_counts(self) -> None:
        self.assertTrue(core.object_unresolved(_ext(["车辆出现"]), "单双号轮流"))
        self.assertTrue(core.object_unresolved(_ext(), "晚上有动静就提醒我"))

    def test_named_subject_passes_even_with_a_rewritten_label(self) -> None:
        """客户说了东西名就算有对象 —— 写法被归一或换成另一种语言都不影响。"""
        for labels, said in ((["人员进入"], "alert me when someone enters"),
                             (["人员进入"], "有人进店里就提醒我"),
                             (["货物倒塌"], "有货物倒塌就提醒我"),
                             (["羊不在"], "羊不见了告诉我")):
            with self.subTest(said=said):
                self.assertFalse(core.object_unresolved(_ext(labels, named=True), said), said)

    def test_the_cell_not_answered_means_no_intervention(self) -> None:
        """这一格没答（老覆盖、段1 漏答）时不动客户的句子；只有明确 false 才算。"""
        for named in (None, True, "false", 0):
            with self.subTest(named=named):
                self.assertFalse(core.object_unresolved(_ext(["车辆出现"], named=named),
                                                        "单双号轮流"))
        self.assertFalse(core.object_unresolved({"understood": True,
                                                 "focus_events": ["车辆出现"]}, "单双号轮流"))

    def test_yield_rules(self) -> None:
        for label, ext, said in (
                ("他要的是全部", _ext(["车辆出现"], subject_scope="all"), "所有事件都报"),
                ("可开合那一族", _ext(["灯亮着"], openable=True), "灯亮着就提醒我"),
                ("这句指了一处", _ext(["人员出现"], place="那边"), "看看那边"),
                ("原话里有指示词", _ext(["人员出现"]), "那块有人就提醒我")):
            with self.subTest(case=label):
                self.assertFalse(core.object_unresolved(ext, said), label)


class CursorStopsTest(unittest.TestCase):
    """记号接在游标与兜底那几处：只占对象那一格，不替客户定事件。"""

    def _draft(self, **kw) -> dict:
        d = core.draft_default()
        d["object_pending"] = True
        d.update(kw)
        return d

    def test_unconfirmed_keeps_only_the_object_slot(self) -> None:
        self.assertEqual(core.unconfirmed_slots(self._draft()), ["object"])
        # 12-14 改成按事实判（内部键过不了 `outward_config` 那道剥除，接口层重算时看不见）：
        # **一句要盯/要勿扰的事件都没有** → 待确认只剩对象那一格，不必等段1 的记号传过来
        self.assertEqual(core.unconfirmed_slots(core.draft_default()), ["object"])
        with_rule = core.draft_default()
        with_rule["focus_events"] = ["人员进入"]
        self.assertEqual(core.unconfirmed_slots(with_rule), list(core.CONFIRM_KINDS),
                         "有事件时四类照旧列着 —— 这条闸不许顺手把正常句也收窄")

    def test_slots_to_confirm_occupies_only_events(self) -> None:
        self.assertEqual(core.slots_to_confirm(self._draft(), "晚上10点后单双号轮流"), ["events"])
        self.assertIn("time", core.slots_to_confirm(core.draft_default(), "晚上10点后有人就提醒"))

    def test_no_default_event_is_seeded(self) -> None:
        """对象没认出来时不补「人员出现」那条默认，但清单留着让他点着补。"""
        said = "晚上10点后单双号轮流"      # 只说了时段 —— 正是「给一条默认再征询」那一档
        q, opts = core.slot_prompt("object", "cn", self._draft(), said)
        self.assertNotIn("给您设上", q, "不许出现「这条按 X 给您设上」那种替他定的说法")
        self.assertIn("说一下要盯什么", q)
        self.assertGreaterEqual(len(opts), 5, "候选得是那份清单（第一版只回了 1 条兜底写法）")
        self.assertEqual(opts, list(core.supported_events())[:len(opts)],
                         "候选只能是清单原词，不许冒出程序现编的那条默认")

    def test_the_marker_is_internal_only(self) -> None:
        d = self._draft()
        self.assertNotIn("object_pending", core.outward_config(d))
        self.assertNotIn("object_pending", core._prompt_draft(d))

    def test_merge_carries_the_marker_to_every_exit(self) -> None:
        """understand 有八九个出口各自从 base 派生草稿，记号写在 base 上才每条出口都带得住。"""
        b = core.draft_default()
        b["object_pending"] = True
        merged = core.merge_draft(b, {"focus_events": ["人员出现"], "mute_events": [],
                                      "scene": "未提及"}, "晚上有动静就提醒我")
        self.assertTrue(merged.get("object_pending"), "merge 把这一格抹了，早出口就全漏")


class FlowWiringTest(unittest.TestCase):
    """接线：现场那句走到挂起屏时，问句与候选都不许再替客户定事件。"""

    def _suspend(self, text, payload, seed=None):
        from flows.alarm_config import steps
        from flows.engine import FlowSuspend
        ctx = {"text": text, "lang": "", "turn": 1, "tenant_id": None}
        if seed is not None:
            ctx["draft"] = seed

        async def fake(system, user, **kw):
            return json.dumps(payload, ensure_ascii=False)

        with mock.patch.object(core, "chat_completion", fake),                 mock.patch.object(core, "intent_v2_on", lambda t=None: True):
            try:
                u = asyncio.run(steps.understand(ctx))
            except FlowSuspend as s0:
                return s0
            if not u.ok:
                return None
            ctx["understand"] = u.data
            try:
                asyncio.run(steps.clarify_scope(ctx))
                return None
            except FlowSuspend as s1:
                return s1

    def test_the_field_sentence_stops_without_seeding_an_event(self) -> None:
        s = self._suspend("单双号轮流", _ext(["车辆出现"]))
        self.assertIsNotNone(s, "这一句应当停在某一问")
        self.assertEqual(s.asked, core.ASK_EVENTS)
        self.assertNotIn("给您设上", str(s.reason), "不许再用「先按 X 给您设上」替他定对象")
        self.assertIn("说一下要盯什么", str(s.reason))
        self.assertEqual(list(s.options), list(core.supported_events())[:len(s.options)],
                         "候选只能是那份清单（客户点着补），不许冒出兜底写法")

    def test_the_answer_turn_is_not_swept_up(self) -> None:
        """答题那一轮（草稿里已有规则）：判据不成立，已有的规则一个字都不能少。"""
        base = core.draft_default()
        base["focus_events"] = ["人员进入"]
        self.assertFalse(steps_object_stop(_ext(["车辆出现"]), "晚上10点后", base))
        self.assertTrue(steps_object_stop(_ext(["车辆出现"]), "单双号轮流", core.draft_default()))

    def test_a_named_sentence_still_advances(self) -> None:
        """反面对照：认得出对象的句子不立记号，也不停在对象那一格。"""
        self.assertFalse(steps_object_stop(_ext(["人员进入"], named=True, subject="人",
                                                subject_base="人"),
                                          "有人进店里就提醒我", core.draft_default()))


if __name__ == "__main__":
    unittest.main()
