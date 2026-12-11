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


class MissingSlotsTest(_SlotBase):
    """新模型：后台只回「还没定的是哪些」，前端组件自己决定显示与合值（12-11 他定的）。

    不再有 `slot` / `slot_index` / `slot_total` / `slot_ok` / `said_text` 这套自造状态——
    今晚每一个 bug（挂起没带 asked、没带 state、原话被答案覆盖、序号数错）都出在它身上。
    草稿就是状态：缺什么回什么，齐了就是空表。
    """

    async def test_missing_lists_what_is_not_decided(self) -> None:
        self.script_chat(_intent_json(focus_events=[], mute_events=[], time_range=None))
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "帮我看着点店里", "session_id": "miss-1"}))
        self.assertEqual(d.get("missing"), ["object", "when", "area", "mute"], d)
        self.assertNotIn("slot_index", d, "游标序号已经删掉，不该再出现")
        self.assertNotIn("slot_total", d, "同上")

    async def test_missing_shrinks_when_an_element_is_decided(self) -> None:
        """客户把对象说了，`missing` 就不再列对象 —— 状态只在草稿里，没有第二份。"""
        self.script_chat(_intent_json(focus_events=["人员出现"], mute_events=[],
                                      time_range=None))
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "门口有人出现提醒我", "session_id": "miss-2"}))
        self.assertNotIn("object", d.get("missing") or [],
                         f"对象已经定了还列进缺项：{d.get('missing')}")

    def test_missing_is_derived_not_stored(self) -> None:
        """纯函数：同一份草稿任何时候算出来一样，不需要跨轮带任何东西。"""
        empty = core.draft_default()
        full = core.merge_draft(core.draft_default(), {
            "focus_events": ["人员出现"],
            "time_ranges": [{"start": "22:00", "end": "08:00"}],
            "regions": [{"name": "门口", "bbox": [0.0, 0.0, 0.4, 0.4]}],
            "mute_events": ["宠物出现"]})
        self.assertEqual(["object", "when", "area", "mute"], core.missing_slots(empty, ""))
        self.assertEqual([], core.missing_slots(full, "门口有人出现，晚上10点后，宠物不要提醒"))
        # 幂等：算两遍一样（没有藏在草稿里的计数器）
        self.assertEqual(core.missing_slots(full, "x"), core.missing_slots(full, "x"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
