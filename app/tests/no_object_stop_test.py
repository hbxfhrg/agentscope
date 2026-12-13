# -*- coding: utf-8 -*-
"""对象没认出来 → 屏上停在那一问、不填兜底事件、不推进 ②③（12-13 现场复现）。

现场：H5「AI 值守 · 真实接口」输入「单双号轮流」，对象根本拆不出来，回包里却是
`config.focus_events=["车辆出现"]` + 问句「这条规则我推荐按「车辆出现」给您设上」，
`unconfirmed` 还把 生效时间 / 检测区域 一起列出来。用户这句是规则本身：
**识别不出对象就让他补** —— 对象没定，②③ 是在给一条没根的规则填参数。

判据三条形状（见 :func:`common.alarm_core.object_unresolved`）：模型自己答 `subject_base=无`、
给出的写法与他那句连一个字都不重合、且不是"要全部/可开合/指了一处"那三种另有归属的句子。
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


def _ext(labels, base="无", **it_kw) -> dict:
    it = {"subject": "", "subject_base": base, "subject_scope": "single",
          "openable": False, "place": "", "evidence": {"subject": "unknown"}}
    it.update(it_kw)
    return {"understood": True, "supported": True, "focus_events": list(labels),
            "mute_events": [], "nearest": list(labels), "intent": it}


class ObjectUnresolvedTest(unittest.TestCase):
    """判据本身：半识别（模型只兜出一条猜测写法）也要算没认出来。"""

    def test_guessed_label_counts_as_unresolved(self) -> None:
        # 现场那句：客户没说出任何对象，模型给了一条「车辆出现」
        self.assertTrue(core.object_unresolved(_ext(["车辆出现"]), "单双号轮流"))
        # 一个写法都没给，同样算没定（不是"空对象才拦、有猜测就放"）
        self.assertTrue(core.object_unresolved(_ext([]), "晚上有动静就提醒我"))

    def test_label_with_the_customers_own_word_passes(self) -> None:
        for labels, said in ((["货物倒塌"], "有货物倒塌就提醒我"),
                             (["儿童在书桌前学习"], "孩子在学习时通知我"),
                             (["人员进入"], "有人进店里就提醒我"),
                             (["狗出现"], "有狗出现就提醒我")):
            with self.subTest(said=said):
                self.assertFalse(core.object_unresolved(_ext(labels), said), said)

    def test_yield_rules(self) -> None:
        for label, ext, said in (
                ("那一格没答（空串）", _ext(["车辆出现"], base=""), "单双号轮流"),
                ("认得出是车那一类", _ext(["车辆出现"], base="车"), "路边有车就提醒"),
                ("可开合那一族", _ext(["灯亮着"], base="无", openable=True), "灯亮着就提醒我"),
                ("他要的是全部", _ext(["人员出现"], base="无", subject_scope="all"), "所有事件都报"),
                ("这句指了一处", _ext(["人员出现"], base="无", place="那边"), "看看那边"),
                ("原话里有指示词", _ext(["人员出现"], base="无"), "那块有人就提醒我"),
                ("没答第 10 条", {"understood": True, "focus_events": ["车辆出现"]}, "单双号轮流")):
            with self.subTest(case=label):
                self.assertFalse(core.object_unresolved(ext, said), label)


class CursorStopsTest(unittest.TestCase):
    """记号接在游标与兜底那三处：只占对象那一格，一颗写法都不补。"""

    def _draft(self, **kw) -> dict:
        d = core.draft_default()
        d["object_pending"] = True
        d.update(kw)
        return d

    def test_unconfirmed_keeps_only_the_object_slot(self) -> None:
        self.assertEqual(core.unconfirmed_slots(self._draft()), ["object"])
        # 对照：没有这一格时四类照旧都列（回归保护）
        self.assertEqual(core.unconfirmed_slots(core.draft_default()),
                         list(core.CONFIRM_KINDS))

    def test_slots_to_confirm_occupies_only_events(self) -> None:
        self.assertEqual(core.slots_to_confirm(self._draft(), "晚上10点后单双号轮流"), ["events"])
        self.assertIn("time", core.slots_to_confirm(core.draft_default(), "晚上10点后有人就提醒"))

    def test_no_default_event_is_seeded(self) -> None:
        """对象没认出来时不替客户定一条默认，但那份清单留着让他点着补。"""
        said = "晚上10点后单双号轮流"      # 时段说了、只缺对象 —— 正是「给一条默认再征询」那一档
        q, opts = core.slot_prompt("object", "cn", self._draft(), said)
        self.assertNotIn("给您设上", q, "不许出现「这条按 X 给您设上」那种替他定的说法")
        self.assertIn("说一下要盯什么", q)
        self.assertTrue(opts, "常见清单仍是「点一下就能补齐」的入口，不该一起抹掉")
        self.assertGreaterEqual(len(opts), 5, "候选得是那份清单（12-13 验收第二遍只回了 1 条兜底写法）")
        self.assertEqual(opts, list(core.supported_events())[:len(opts)],
                         "候选只能是清单原词，不许冒出程序现编的那条默认")
        q2 = core.ask_question(core.ASK_EVENTS, "cn", self._draft(), said)
        self.assertNotIn("给您设上", q2)

    def test_the_marker_is_not_a_client_field(self) -> None:
        d = self._draft()
        self.assertNotIn("object_pending", core.outward_config(d))
        self.assertNotIn("object_pending", core._prompt_draft(d))

    def test_merge_carries_the_marker_to_every_exit(self) -> None:
        """understand 有八九个出口各自从 base 派生草稿；记号写在 base 上才每条出口都带得住。

        验收第一遍就是漏在这里：走了转写那条早出口，标记没跟上，屏上照旧列 ②③。
        """
        b = core.draft_default()
        b["object_pending"] = True
        merged = core.merge_draft(b, {"focus_events": ["人员出现"], "mute_events": [],
                                      "scene": "未提及"}, "晚上有动静就提醒我")
        self.assertTrue(merged.get("object_pending"), "merge 把这一格抹了，早出口就全漏")


class FlowWiringTest(unittest.TestCase):
    """接线：understand → clarify_scope 两步真跑（替身不打模型），屏上必须停住。"""

    def _run(self, text, payload):
        from flows.alarm_config import steps
        ctx = {"text": text, "lang": "", "turn": 1, "tenant_id": None}

        async def fake(system, user, **kw):
            return json.dumps(payload, ensure_ascii=False)

        with mock.patch.object(core, "chat_completion", fake), \
                mock.patch.object(core, "intent_v2_on", lambda t=None: True):
            u = asyncio.run(steps.understand(ctx))
            if not u.ok:
                return u, None
            ctx["understand"] = u.data
            try:
                return u, asyncio.run(steps.clarify_scope(ctx))
            except Exception as e:                       # FlowSuspend 就是那一屏
                return u, e

    def test_the_field_sentence_stops_at_the_object_question(self) -> None:
        u, second = self._run("单双号轮流", _ext(["车辆出现"]))
        self.assertTrue(u.ok, getattr(u, "error", None))
        draft = (u.data or {}).get("draft") or {}
        self.assertEqual(core.rule_labels(draft.get("focus_events")), [],
                         "兜底那条「车辆出现」不许落进草稿")
        self.assertTrue(draft.get("object_pending"))
        self.assertEqual(core.unconfirmed_slots(draft), ["object"], "②③ 不再列出")
        self.assertEqual(core.next_slot(draft, "单双号轮流", tuple(core.SLOT_ORDER)), "events")

    def test_a_resolved_sentence_still_advances(self) -> None:
        """反面对照：认得出对象的句子一格都不少（不能把这条闸变成"什么都问三遍"）。"""
        u, second = self._run("有人进店里就提醒我",
                              _ext(["人员进入"], base="人", subject="人"))
        self.assertTrue(u.ok, getattr(u, "error", None))
        draft = (u.data or {}).get("draft") or {}
        self.assertFalse(draft.get("object_pending"))
        self.assertEqual(core.rule_labels(draft.get("focus_events")), ["人员进入"])
        self.assertEqual(len(core.unconfirmed_slots(draft)), len(core.CONFIRM_KINDS))


if __name__ == "__main__":
    unittest.main()
