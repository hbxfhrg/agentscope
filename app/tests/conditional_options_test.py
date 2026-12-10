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
from common import alarm_core as core  # noqa: E402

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
        """模型没填 nearest = 不许回一排**具体写法**；这一排由「改哪儿」三条兜着出。

        12-09 他拍的「没依据就不给按钮」照旧有效，它管的是凭空摆「人员出现」「物品出现」
        这种我方起的写法。12-10 他把屏上那一排定成**每轮必出**：换成问一句「要改哪儿」
        不是假按钮 —— 那三问本来就能问、点下去真会问（见 ``test_tapping_an_edit_entry_*``）。
        """
        self.script_chat(_intent_json(focus_events=["人员跌倒"], mute_events=[],
                                      time_range={"start": "22:00", "end": "08:00"},
                                      inferred_events=["人员跌倒"], nearest=[], gap=""))
        d = await self._one("有人摔倒在走道", "sess-cond-2")
        opts = (d.get("clarify") or {}).get("options") or []
        self.assertNotIn("人员跌倒", opts, f"没有出路时不许把原写法当降级选项回：{opts}")
        self.assertTrue(set(opts) <= set(core.EDIT_ASKS),
                        f"这一排只能是要改哪儿那三个入口：{opts}")

    async def test_plain_event_gets_no_downgrade_row(self) -> None:
        """标准事件不挂降级写法：「人员出现」本身就是能直接认的，摆写法是噪音。"""
        self.script_chat(_intent_json(focus_events=["人员出现"], mute_events=[],
                                      time_range={"start": "22:00", "end": "08:00"},
                                      inferred_events=[], nearest=["人员出现"], gap=""))
        d = await self._one("有人出现就提醒我", "sess-cond-3")
        self.assertEqual(d.get("status"), "pending_confirm", d)
        opts = (d.get("clarify") or {}).get("options") or []
        self.assertNotIn("人员出现", opts, f"没标推断类却挂了降级写法：{opts}")
        self.assertEqual(list(core.EDIT_ASKS), opts,
                         "没有异议时这一排给的就是那三个入口（每轮必出）")

    async def test_ask_screen_keeps_its_own_options_and_parks_the_way_out(self) -> None:
        """追问屏那一排是当前这个问题的答案；只有**没并进那一排**的出路才另走顶层。

        「换成哪种说法」那一问（12-10：我方起的取值要先让他点头）里，出路本身就是候选 ——
        顶层再挂一遍就是同一事实两个出处。时段/区域那一问的候选是「全天」「门口」这类，
        出路并进那排才会出现两个意思并排，所以那一支仍走顶层 ``alternatives``。
        """
        self.script_chat(_intent_json(focus_events=["人员结账"], mute_events=[],
                                      time_range=None,
                                      inferred_events=["人员结账"],
                                      nearest=["人员出现"], gap="结账要判断动作目的"))
        d = await self._one("有人在结账", "sess-cond-4")
        self.assertEqual(d.get("status"), "clarify", d)
        asked = (d.get("clarify") or {}).get("options") or []
        self.assertTrue(asked, "追问屏一排是空的：出路既没进候选也没进顶层")
        self.assertNotIn("alternatives", d,
                         f"出路在候选里已经点得到，顶层不该再挂一遍：{d.get('alternatives')}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
