# -*- coding: utf-8 -*-
"""五格逐条确认（`ALARM_SLOT_FLOW`）：一问一屏是否真的换格、进度对不对。

为什么走进程内 ASGI 而不是打本机 :8000（12-11 夜）：
本机那台服务被别的进程共用、会自己重启，开关写库还要过 5 秒缓存，
同一条句子三次跑出三种结果 —— 那种证据会把人带偏（我今晚就被它带偏过两次：
一次误判"游标不通"，一次误判"设置缓存是根因"）。这里跑真实步骤 + 真实 resume 语义，
不打网络不打模型，结论可重复。

判据钉三件事：
1. 开着开关时，第一问是游标点的那一格，且**每答一屏换一格**（不是把五格一次铺满）；
2. 每屏都带 `slot` / `slot_total`，`slot_total` 按 B 口径数（这句提过 / 我方填了非默认值）；
3. 格子问完才进确认屏；关着开关时第一问仍是时段那一问（今天的形状，逐字节不变）。
"""
import os  # noqa: F401  （基类要改环境变量，这里保持导入顺序一致）
import sys
import unittest
from unittest.async_case import IsolatedAsyncioTestCase

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)
_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from alarm_api_test import API_KEY, _AlarmBase, _intent_json  # noqa: E402
from common import alarm_core as core  # noqa: E402


class _SlotBase(_AlarmBase):
    """把开关按用例需要打开/关掉，其余与接口测线同一套壳。"""

    def _flow_on(self, on: bool) -> None:
        # 服务侧读设置要过缓存，直接钉这个判据比写库再等 TTL 干净：
        # 测线要验的是"开着以后流程怎么走"，不是设置层的缓存
        self.addCleanup(setattr, core, "slot_flow_on", core.slot_flow_on)
        core.slot_flow_on = lambda tenant_id=None: on


class SlotFlowScreensTest(_SlotBase):
    async def test_each_screen_asks_the_next_slot(self) -> None:
        """开着开关：事件 → 生效日 → 勿扰 一屏一格，最后才进确认屏。"""
        self._flow_on(True)
        self.script_chat(_intent_json(focus_events=["有人出现"], mute_events=["宠物出现"],
                                      time_range=None))
        sid = "slotflow-1"
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "周末有人出现，宠物不要提醒", "session_id": sid}))
        self.assertEqual(d.get("status"), "clarify", d)
        self.assertEqual(d.get("slot"), "events", f"第一问该是事件格：{d}")
        # 第几项由后端数：页面自己按固定五格顺序数，只问两格时会显示「第 3 / 2 项」
        self.assertEqual(d.get("slot_index"), 0, f"第一问的序号应是 0：{d}")
        self.assertEqual(d.get("slot_total"), 3,
                         "这句提过 事件/生效日/勿扰 三格（B 口径），时间没提不算")

        asked = [d.get("slot")]
        for _ in range(4):
            opts = ((d.get("clarify") or {}).get("options") or [])
            pick = next((o for o in opts if o != core.NO_QUESTION), None)
            if not pick:
                break
            d = self.data(await self.client.post("/api/ai/intent", json={
                "message": pick, "session_id": sid}))
            if d.get("status") != "clarify":
                break
            asked.append(d.get("slot"))
            if d.get("slot") is not None:
                # 每往下一格，序号要 +1（页面那颗按钮靠它决定写「下一项」还是「确认」）
                self.assertEqual(d.get("slot_index"), len(asked) - 1,
                                 f"第 {len(asked)} 屏的序号不对：{d.get('slot_index')}")
        self.assertEqual(["events", "days", "mute"], asked,
                         f"每屏没换格或顺序不对：{asked}")
        self.assertEqual(d.get("status"), "pending_confirm", d)

    @unittest.expectedFailure
    async def test_the_spoken_days_and_mute_survive_to_the_end(self) -> None:
        """客户说的「周末」「宠物不要提醒」必须一路带到末屏，不能被答案顶掉后丢掉。

        **当前已知缺陷（标 expectedFailure 记账，不是通过）**：`said_text` 修好后
        这条仍然红 —— 末屏 `days=None`。丢的不是原话，是**会话草稿里的 days**：
        每一轮 `understand` 从 `ctx["draft"]` 起，而续跑那一轮的 seed 没把上一轮
        展开出来的 `days=["周六","周日"]` 带回来（`周末` 只在第一句里，答案轮没有它，
        展开这一动作就再没发生）。下一刀修草稿的跨轮携带，修好把这个装饰器摘掉。

        12-11 真点实测：`understand` 每轮把 `said_text` 写成当轮 text，
        答题那轮 text 是「人员进入」这种答案 → 下一轮数不出他提过 生效日/勿扰 →
        末屏 `days=[]`、`mute=[]`，客户说的话整条丢了。
        """
        self._flow_on(True)
        self.script_chat(
            _intent_json(focus_events=["有人出现"], mute_events=["宠物出现"], time_range=None),
            _intent_json(focus_events=["有人出现"], mute_events=["宠物出现"], time_range=None),
            _intent_json(focus_events=["有人出现"], mute_events=["宠物出现"], time_range=None),
            _intent_json(focus_events=["有人出现"], mute_events=["宠物出现"], time_range=None),
        )
        sid = "slotflow-keep"
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "周末有人出现，宠物不要提醒", "session_id": sid}))
        self.assertEqual(d.get("slot_total"), 3,
                         f"这句提过 事件/生效日/勿扰 三格，进度数错了：{d.get('slot_total')}")
        for _ in range(4):
            opts = ((d.get("clarify") or {}).get("options") or [])
            pick = next((o for o in opts if o != core.NO_QUESTION), None)
            if d.get("status") != "clarify" or not pick:
                break
            d = self.data(await self.client.post("/api/ai/intent", json={
                "message": pick, "session_id": sid}))
        self.assertEqual(d.get("status"), "pending_confirm", d)
        cfg = d.get("config") or {}
        self.assertEqual(cfg.get("days"), ["周六", "周日"],
                         f"客户说的「周末」丢了：{cfg.get('days')}")
        self.assertIn("宠物出现", core.rule_labels(cfg.get("mute_events") or []),
                      f"客户说的「宠物不要提醒」丢了：{cfg.get('mute_events')}")

    async def test_switch_off_keeps_today_shape(self) -> None:
        """关着开关（默认）：第一问仍是时段那一问，且不额外占屏。"""
        self._flow_on(False)
        self.script_chat(_intent_json(focus_events=["人员出现"], mute_events=[],
                                      time_range=None))
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "周末有人出现，宠物不要提醒", "session_id": "slotflow-2"}))
        self.assertEqual(d.get("status"), "clarify", d)
        self.assertIn(core.TIME_ASK_ALL_DAY,
                      ((d.get("clarify") or {}).get("options") or []), d)

    async def test_the_time_slot_is_not_asked_when_the_cursor_points_elsewhere(self) -> None:
        """游标还指着别的格时，时段那一问不许抢屏（12-10 他照出来的「第 2/2 项是监控时间」）。"""
        self._flow_on(True)
        self.script_chat(_intent_json(focus_events=["有人出现"], mute_events=[],
                                      time_range=None))
        sid = "slotflow-3"
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "门口有人出现提醒我", "session_id": sid}))
        self.assertEqual(d.get("slot"), "events", d)
        opts = ((d.get("clarify") or {}).get("options") or [])
        self.assertNotIn(core.TIME_ASK_ALL_DAY, opts,
                         f"事件那一屏混进了时段的候选：{opts}")
        d2 = self.data(await self.client.post("/api/ai/intent", json={
            "message": opts[0], "session_id": sid}))
        self.assertEqual(d2.get("slot"), "area",
                         f"第二屏该轮到区域，实际：{d2.get('slot')} / {d2.get('status')}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
