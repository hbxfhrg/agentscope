# -*- coding: utf-8 -*-
"""12-07 DEV 测试记录里那两类**我方问题**的判据。

一类是「绝对距离被当成能设的规则存下来」（离货架两米内 → 标签「货架两米内人员出现」），
一类是「取消门口的勿扰」被回成「还没听出你要盯哪一类事件」—— 把撤销当成了新增。
两类的共同点：不是口径分歧，是回的东西不对，所以判据钉的是**回什么**而不是**该不该回**。
"""
import os
import sys
import unittest
from unittest.async_case import IsolatedAsyncioTestCase

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)
# 测试目录本身也要在路径上：单独跑 `python -m unittest retraction_test` 时，
# 下面那行 `from alarm_api_test import ...` 找得到兄弟模块（发现模式下则由 discover 负责）。
_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from alarm_api_test import _AlarmBase, _intent_json  # noqa: E402
from common import alarm_core as core  # noqa: E402

CUR = {
    "scene": "商铺/门店",
    "focus_events": [{"label": "人员出现", "regions": ["门口"]}],
    "mute_events": ["人员在门口徘徊", "宠物出现"],
    "mute_abstract": False,
    "time_range": {"start": "22:00", "end": "08:00"},
    "region": None,
    "regions": [{"name": "门口", "bbox": [0.1, 0.1, 0.5, 0.5]}],
    "days": ["周六"],
}
EMPTY = {"scene": "未提及", "focus_events": [], "mute_events": [], "mute_abstract": False,
         "time_range": None, "region": None, "regions": [], "days": []}


class DistanceRulerTest(unittest.TestCase):
    """绝对距离那一刀：认字面，且不许误伤时段与位置说法。"""

    HIT = ["离货架两米内有人就提醒", "全景里离柱子三米就报", "门口5米内有车就通知我",
           "离大门不超过10米的人提醒我"]
    MISS = ["等三分钟再提醒我", "晚上10点到早上8点有人进店", "货架旁边有人就提醒",
            "门口那块有人出现提醒我", "半小时后有人进来说一声"]

    def test_absolute_distances_are_caught(self) -> None:
        for s in self.HIT:
            with self.subTest(text=s):
                self.assertTrue(core.distance_said(s), f"这句该拦下来：{s}")

    def test_time_and_region_phrases_are_not_distances(self) -> None:
        for s in self.MISS:
            with self.subTest(text=s):
                self.assertEqual(core.distance_said(s), "",
                                 f"误伤：这句里没有绝对距离 {s}")


class RetractionRulerTest(unittest.TestCase):
    """撤销那一格：三种语序都要认到限定词，且不许把新增句/设备控制句判成撤销。"""

    def test_word_orders_all_yield_the_qualifier(self) -> None:
        for text, want in [
            ("取消门口的勿扰", ("勿扰", "门口")),
            ("把门口的勿扰去掉", ("勿扰", "门口")),
            ("门口的勿扰取消掉", ("勿扰", "门口")),
            ("取消时间段", ("时间段", "")),
            ("把生效日取消", ("生效日", "")),
            ("把检测区域去掉", ("检测区域", "")),
            ("取消关注", ("关注", "")),
            # 12-10：客气话不该混进"名字"里。台上照出来的是「现在没有能不能把的勿扰」——
            # 那句里的 {what} 取的就是限定词，前缀没剥干净等于我方把「能不能把」当成了地名。
            ("能不能把勿扰关掉", ("勿扰", "")),
            ("能把夜里的勿扰去掉吗", ("勿扰", "夜")),
            ("麻烦把时间段取消", ("时间段", "")),
        ]:
            with self.subTest(text=text):
                self.assertEqual(core.retract_slot(text), want)

    def test_these_are_not_retractions(self) -> None:
        """撤销之外的四种句子：新增句、只说「别提醒」、设备控制、驳回当前那一问。"""
        for text in ["有人进入就提醒我，把门口的勿扰取消",   # 半撤半增：宁可不接
                     "宠物不要提醒了",                  # 这是设勿扰，不是撤某格
                     "把摄像头关掉",                    # 设备控制，我方没这一层
                     "有人进店提醒我"]:
            with self.subTest(text=text):
                self.assertIsNone(core.retract_slot(text))

    def test_apply_retract_touches_only_that_slot(self) -> None:
        d, n = core.apply_retract(CUR, "勿扰", "门口")
        self.assertEqual((n, d["mute_events"]), (1, ["宠物出现"]))
        self.assertEqual(d["focus_events"], CUR["focus_events"], "关注那一格不许动")
        self.assertEqual(d["time_range"], CUR["time_range"], "时段不许动")
        self.assertEqual(d["days"], ["周六"], "生效日不许动")

        d2, n2 = core.apply_retract(CUR, "勿扰", "")
        self.assertEqual((n2, d2["mute_events"]), (2, []), "没点限定词 = 整格撤")

        d3, n3 = core.apply_retract(CUR, "时间段", "")
        self.assertIsNone(d3["time_range"])
        self.assertEqual(core.windows_of(d3), [], "读回来还必须有窗：windows_of 会退回单数那格")
        self.assertEqual((n3, core.windows_of(d3)), (1, []))
        # 只存在 ``time_range`` 的老配置（12-07 之前入库的那些）也要撤得掉，且不多出一键
        legacy = {"focus_events": [], "mute_events": [],
                  "time_range": {"start": "22:00", "end": "08:00"}}
        d7, n7 = core.apply_retract(legacy, "时间段", "")
        self.assertEqual((n7, core.windows_of(d7)), (1, []), legacy)
        self.assertNotIn("time_range", core.apply_retract({"focus_events": []}, "时间段", "")[0],
                         "原本没这一格的草稿不该被这一撤多出一键")
        d4, n4 = core.apply_retract(CUR, "生效日", "")
        self.assertEqual((n4, d4["days"]), (1, []))
        d5, n5 = core.apply_retract(CUR, "检测区域", "")
        self.assertEqual(d5["regions"], [])
        # 撤不动的那一格：条数 0，草稿原样（回包要据此说「现在没有这一项」）
        d6, n6 = core.apply_retract(EMPTY, "勿扰", "门口")
        self.assertEqual((n6, d6["mute_events"]), (0, []))


class RetractionApiTest(_AlarmBase):
    """两条出口在接口上长什么样：撤销零调用、距离当场拒。"""

    async def post(self, message, current):
        return await self.client.post("/api/ai/intent", json={
            "message": message, "wait_secs": 60, "current": current,
            "session_id": "sess-retr"})

    async def test_retraction_removes_only_that_entry(self) -> None:
        """「取消门口的勿扰」：撤那一条、其余原样，且不花模型钱。"""
        resp = await self.post("取消门口的勿扰", CUR)
        d = self.data(resp)
        self.assertEqual(d.get("status"), "pending_confirm", d)
        self.assertIn("已把门口的勿扰撤掉", str(d.get("reply") or ""))
        cfg = d.get("config") or {}
        self.assertEqual(cfg.get("mute_events"), ["宠物出现"])
        self.assertEqual(cfg.get("focus_events"), CUR["focus_events"])
        self.assertEqual(cfg.get("days"), ["周六"])
        self.assertEqual((d.get("usage") or {}).get("calls", 0), 0,
                         "撤销这一路一步模型都不该打")
        self.assertLess(d.get("elapsed_ms") or 0, 1000, "零调用路径不该慢")

    async def test_retraction_with_nothing_to_remove_says_so(self) -> None:
        d = self.data(await self.post("取消门口的勿扰", EMPTY))
        self.assertEqual(d.get("status"), "clarify", d)
        self.assertIn("不用撤", str(d.get("reply") or ""))

    async def test_absolute_distance_is_refused_before_extraction(self) -> None:
        """距离那句：拒，并给唯一真能落地的出路（按区域框选），且没把标签存下来。"""
        self.script_chat(_intent_json(focus_events=["货架两米内人员出现"]))
        d = self.data(await self.post("离货架两米内有人就提醒", EMPTY))
        self.assertEqual(d.get("status"), "unsupported", d)
        said = str(d.get("reply") or "")
        self.assertIn("按米数的距离", said)
        self.assertIn("标定", said)
        self.assertEqual((d.get("config") or {}).get("focus_events") or [], [],
                         "这句一个标签都不该存下来")

    async def test_region_phrasing_still_works(self) -> None:
        """对照组：同样那句去掉米数就该正常走（别把区域说法一起挡在门外）。"""
        self.script_chat(_intent_json(focus_events=["人员出现"], mute_events=[]))
        d = self.data(await self.post("货架那块里有人就提醒我", EMPTY))
        self.assertNotEqual(d.get("status"), "unsupported", d)


if __name__ == "__main__":
    unittest.main(verbosity=2)
