# -*- coding: utf-8 -*-
"""「第N格」接进配置链路（12-08 他拍 (a)：布局按图片尺寸自动推，不让宏视多传一格）。

客户说的「第3个画面」是**几幅整图里的第几幅**，不是拼接图上的一块几何区域。所以我方把那一格
按等分布局算成一块**临时**检测区域，只绑这句带来的那几条规则；判定链路一行都不改。

三条护栏都在这份测线里（这条链路已经出过三次"静默丢东西"）：不碰客户原有绑定、
算出来的块不残留、客户自己圈的同名块不被覆盖。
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

# 双目那张：640×720 → 2×1，第2格 = 下半幅
SIZE2 = [640, 720]


def cur(**over):
    base = {"scene": "未提及", "focus_events": [], "mute_events": [], "mute_abstract": False,
            "time_ranges": [], "region": None, "regions": [], "image_size": SIZE2}
    base.update(over)
    return base


class PanelBindingApiTest(_AlarmBase):
    async def _ask(self, msg, sid, current=None):
        return self.data(await self.client.post("/api/ai/intent", json={
            "message": msg, "wait_secs": 60, "session_id": sid,
            **({"current": current} if current is not None else {"current": cur()})}))

    async def test_a_panel_mention_becomes_a_bound_block(self) -> None:
        self.script_chat(_intent_json(focus_events=["人员出现"], time_range=None))
        d = await self._ask("第2格有人出现就提醒我", "sess-pan-1")
        cfg = d.get("config") or {}
        blocks = {r["name"]: r["bbox"] for r in cfg.get("regions") or []}
        self.assertIn("第2格", blocks, cfg)
        self.assertEqual(blocks["第2格"], [0.0, 0.5, 1.0, 1.0], "第2格应是下半幅")
        labels = {(i.get("label") if isinstance(i, dict) else i): (i.get("regions") if isinstance(i, dict) else [])
                  for i in cfg.get("focus_events") or []}
        self.assertEqual(labels.get("人员出现"), ["第2格"], f"这句的规则没绑上那一格：{cfg}")
        self.assertIn("不是你在画面上圈的框", str(d.get("note") or ""),
                      f"算出来的格没和圈过的框分清：{d.get('note')}")

    async def test_the_temporary_block_does_not_outlive_the_sentence(self) -> None:
        """下一句没再点格号：那块算出来的区域要撤，不能留在客户的区域清单里。

        第一轮给足时间（不然它挂在时段那一问上，第二轮就是**回答**而不是改一句，
        撤块那条路根本走不到 —— 上一版这条测线红就红在这里）。
        """
        sid = "sess-pan-2"
        night = {"start": "22:00", "end": "08:00"}
        self.script_chat(_intent_json(focus_events=["人员出现"], time_range=night),
                         _intent_json(focus_events=["车辆出现"], time_range=night))
        first = await self._ask("第2格有人出现就提醒我", sid)
        self.assertEqual(first.get("status"), "pending_confirm", first)
        self.assertIn("第2格", [r["name"] for r in (first.get("config") or {}).get("regions") or []])
        second = await self._ask("改成车辆出现就提醒", sid)
        names = [r["name"] for r in (second.get("config") or {}).get("regions") or []]
        self.assertNotIn("第2格", names, f"上一句算出来的临时块留下来了：{names}")
        # 撤的是我方那一块，规则也不再挂着它
        for item in (second.get("config") or {}).get("focus_events") or []:
            self.assertNotIn("第2格", (item or {}).get("regions") or []
                             if isinstance(item, dict) else [], second)

    async def test_a_block_the_user_drew_wins_over_the_computed_one(self) -> None:
        """客户自己圈过一块也叫「第2格」：以他圈的为准，不拿算出来的矩形覆盖，也不撤它。"""
        drew = [0.1, 0.1, 0.9, 0.4]
        self.script_chat(_intent_json(focus_events=["人员出现"], time_range=None))
        d = await self._ask("第2格有人出现就提醒我", "sess-pan-3",
                            cur(regions=[{"name": "第2格", "bbox": drew}]))
        blocks = {r["name"]: r["bbox"] for r in (d.get("config") or {}).get("regions") or []}
        self.assertEqual(blocks.get("第2格"), drew, f"客户圈的框被算出来的覆盖了：{blocks}")

    async def test_a_size_that_does_not_divide_keeps_the_old_sentence(self) -> None:
        """尺寸推不出等分布局（鱼眼 480×480）：什么都不接，那句「这一层还没接上」照旧发。"""
        self.script_chat(_intent_json(focus_events=["人员出现"], time_range=None))
        d = await self._ask("第2格有人出现就提醒我", "sess-pan-4", cur(image_size=[480, 480]))
        self.assertNotIn("第2格", [r["name"] for r in (d.get("config") or {}).get("regions") or []], d)
        self.assertIn("这次没接上", str(d.get("note") or ""), f"格号那层没接上却没说：{d.get('note')}")

    async def test_mute_is_never_bound_to_a_panel(self) -> None:
        """勿扰只到标签级（11-23 定的口径）：客户说「第2格有人出现就提醒」不该把勿扰也收进那一格。"""
        self.script_chat(_intent_json(focus_events=["人员出现"], mute_events=["宠物出现"],
                                      time_range=None))
        d = await self._ask("第2格有人出现就提醒我，宠物不要管", "sess-pan-7")
        cfg = d.get("config") or {}
        for item in cfg.get("mute_events") or []:
            self.assertNotIsInstance(item, dict,
                                     f"勿扰被绑到那一格上了（勿扰只到标签级）：{cfg}")

    async def test_the_internal_keys_never_leave_the_house(self) -> None:
        """image_size / panel_* 是我方内部事实：不进对客 config、不进提示词、不跟着存。"""
        self.script_chat(_intent_json(focus_events=["人员出现"], time_range=None))
        d = await self._ask("第2格有人出现就提醒我", "sess-pan-5")
        for k in ("image_size", "panel_bound", "panel_layout", "panel_derived"):
            self.assertNotIn(k, d.get("config") or {}, k)

    async def test_no_current_still_costs_nothing(self) -> None:
        """不带 current 的老报文：键集与今天逐字节相同（这一层不该出现在老形状里）。"""
        self.script_chat(_intent_json(focus_events=["人员出现"], time_range=None))
        d = await self._ask("有人出现就提醒我", "sess-pan-6", current=None)
        self.assertNotIn("regions", d.get("config") or {}, d)
        self.assertNotIn("image_size", d.get("config") or {}, d)


class PanelUnitTest(unittest.TestCase):
    def test_bindings_of_other_rules_are_untouched(self) -> None:
        """只绑这句带来的那几条：客户原来绑在别处的规则一个字不动。"""
        base = core.merge_draft(dict(core.draft_default(), image_size=SIZE2),
                                {"focus_events": ["宠物出现", "人员出现"]})
        # 客户上一句已经把宠物绑在「院子」那一块上（绑定形状按现有对象写法直接摆）
        d = dict(base, focus_events=[{"label": "宠物出现", "regions": ["院子"]}, "人员出现"],
                 regions=[{"name": "院子", "bbox": [0.0, 0.0, 0.5, 0.5]}])
        r = core.bind_panel(d, "第2格有人出现就提醒我", ["人员出现"])
        by = {(i.get("label") if isinstance(i, dict) else i):
              (i.get("regions") if isinstance(i, dict) else None)
              for i in r["focus_events"]}
        self.assertEqual(by.get("宠物出现"), ["院子"], f"原有绑定被动了：{by}")
        self.assertEqual(by.get("人员出现"), ["第2格"], by)
        # 「院子」那块是客户圈的，撤临时块时不能连它一起撤
        r2 = core.bind_panel(r, "改成车辆出现就提醒", ["车辆出现"])
        names = [x["name"] for x in r2["regions"]]
        self.assertIn("院子", names, r2["regions"])
        self.assertNotIn("第2格", names, "临时块没撤掉")


if __name__ == "__main__":
    unittest.main()
