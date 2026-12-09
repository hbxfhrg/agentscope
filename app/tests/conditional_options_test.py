# -*- coding: utf-8 -*-
"""「有条件能」那一支的可点降级（12-07 他拍：建议 + 点选，不自动落）。

现状是判成不支持时给可点替代、判成「有条件能」时只存标签 + 一句提醒。这一族补上出路：
模型在标 `inferred_events` 的同时给 `nearest`（改成什么说法就能直接认），程序把它做成可点的一排。
两条红线：**没标推断类不许挂**（等于替客户把需求改窄）、**模型没给 nearest 就不给空数组**。
"""
import os
import sys
import unittest

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)
_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from alarm_api_test import _AlarmBase, _intent_json  # noqa: E402

DRAFT = {"scene": "未提及", "focus_events": [], "mute_events": [], "mute_abstract": False,
         "time_range": None, "region": None, "regions": [], "days": []}


class ConditionalOptionsApiTest(_AlarmBase):
    async def _one(self, msg, sid):
        return self.data(await self.client.post("/api/ai/intent", json={
            "message": msg, "wait_secs": 60, "current": DRAFT, "session_id": sid}))

    async def test_inferred_rule_offers_a_pickable_downgrade(self) -> None:
        """确认屏上：推断类那句带可点的「人员出现」，同时原来那句提醒照旧在。

        例句 12-08 从「结账」换成「跌倒」：结账归到交易那一族（画面里没有"这笔钱付了没有"
        这个事实，不入库）；跌倒还是姿态推断 —— 入库 + 挂精度提示 + 给可点降级这套命题没变，
        变的只是哪句归哪一档。
        """
        self.script_chat(_intent_json(focus_events=["人员跌倒"], mute_events=[],
                                      time_range={"start": "22:00", "end": "08:00"},
                                      inferred_events=["人员跌倒"],
                                      nearest=["人员出现", "人员进入"],
                                      gap="倒地姿态看得见，是否受伤要人看"))
        d = await self._one("有人摔倒在走道", "sess-cond-1")
        self.assertEqual(d.get("status"), "pending_confirm", d)
        opts = ((d.get("clarify") or {}).get("options")) or []
        self.assertIn("人员出现", opts, f"可点降级没带出去：{d}")
        self.assertIn("可能看错", str(d.get("note") or ""), "那句提醒不能因为多了选项就丢掉")
        cfg = d.get("config") or {}
        self.assertEqual(cfg.get("focus_events"), ["人员跌倒"],
                         "点选之前照客户原话存 —— 「建议 + 点选」不是自动降级")

    async def test_no_options_when_the_model_gave_no_way_out(self) -> None:
        """模型没填 nearest = 没有就不给，不许回一排空按钮。"""
        self.script_chat(_intent_json(focus_events=["人员跌倒"], mute_events=[],
                                      time_range={"start": "22:00", "end": "08:00"},
                                      inferred_events=["人员跌倒"], nearest=[], gap=""))
        d = await self._one("有人摔倒在走道", "sess-cond-2")
        self.assertIsNone((d.get("clarify") or {}).get("options") or None,
                          f"没有出路时这一格该整格不给：{d}")

    async def test_plain_event_gets_no_downgrade_row(self) -> None:
        """标准事件不挂降级：「人员出现」本身就是能直接认的，挂一排选项是噪音。"""
        self.script_chat(_intent_json(focus_events=["人员出现"], mute_events=[],
                                      time_range={"start": "22:00", "end": "08:00"},
                                      inferred_events=[], nearest=["人员出现"], gap=""))
        d = await self._one("有人出现就提醒我", "sess-cond-3")
        self.assertEqual(d.get("status"), "pending_confirm", d)
        self.assertIsNone(d.get("clarify"), f"没标推断类却挂了降级选项：{d}")

    async def test_ask_screen_keeps_its_own_options_and_parks_the_way_out(self) -> None:
        """追问屏那一排仍是当前这个问题的答案；降级写法另走顶层 alternatives，不并排混。"""
        self.script_chat(_intent_json(focus_events=["人员结账"], mute_events=[],
                                      time_range=None,
                                      inferred_events=["人员结账"],
                                      nearest=["人员出现"], gap="结账要判断动作目的"))
        d = await self._one("有人在结账", "sess-cond-4")
        self.assertEqual(d.get("status"), "clarify", d)
        asked = (d.get("clarify") or {}).get("options") or []
        self.assertTrue(asked and "人员出现" not in asked,
                        f"追问屏的选项被降级写法混进去了：{asked}")
        alt = (d.get("alternatives") or {}).get("options") or []
        self.assertIn("人员出现", alt, f"降级写法该在顶层 alternatives：{d}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
