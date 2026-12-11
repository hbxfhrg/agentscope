# -*- coding: utf-8 -*-
"""S3c：方向那一族的否决权换到 `intent` 查表上（进程内直调 `understand`，替身不打模型）。

为什么单独一个文件：这条出口的开关在 `ALARM_INTENT_V2`，关着时走的是今天那三把正则 ——
两态各钉一条才看得出"换的是判据、不是结果形状"。昨天那把正则（`label_polarity_ok` /
`negative_change_said`）上线时 0 条测线，这一把不许再犯同一个错。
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

from common import alarm_core as core  # noqa: E402
from flows.alarm_config import steps  # noqa: E402


def _reply(focus, intent=None, **over):
    base = {"understood": True, "supported": True, "unsupported_reason": "",
            "scene": "商铺/门店", "focus_events": list(focus), "mute_events": [],
            "mute_abstract": False, "time_range": None, "region": None, "summary": ""}
    if intent is not None:
        base["intent"] = intent
    base.update(over)
    return json.dumps(base, ensure_ascii=False)


class _FlowBase(unittest.TestCase):
    def _run(self, text, payload, v2):
        """跑一遍 `understand`：替身只顶那一次调用，开关按参数钉；ctx 留着读那一格出口。"""
        ctx = {"text": text, "lang": "", "turn": 1, "tenant_id": None}
        self.ctx = ctx

        async def fake(system, user, **kw):
            return payload

        with mock.patch.object(core, "chat_completion", fake), \
                mock.patch.object(core, "intent_v2_on", lambda tenant_id=None: v2):
            return asyncio.run(steps.understand(ctx))


class DirectionFromTableTest(_FlowBase):
    SAID = "门口有快递被拿走提醒我"
    _INTENT = {"subject": "快递", "subject_base": "包裹",
               "direction": "absent", "place": "门口",
               "place_regions": [], "subject_scope": "single",
               "evidence": {"subject": "快递", "direction": "被拿走", "place": "门口"}}

    def test_the_opposite_rule_is_stopped_when_it_arrives_late(self) -> None:
        """今天真正的漏口：模型这句的 `focus_events` 是空的，「门口出现人员」是后面从
        ``nearest`` 降级进来的 —— 昨天那把正则看的是 `focus_events`，所以**一次都没跑**（12-11
        真模型探针照出来的：`v2=关 → ok=True，落库 ['门口出现人员']`）。
        查表这一路看的是那句的方向本身，写法从哪儿来都拦得住。
        """
        late = _reply([], {"subject": "快递", "direction": "absent", "place": "门口",
                           "evidence": {"subject": "快递", "direction": "被拿走", "place": "门口"}},
                      nearest=["门口出现人员"])
        off = self._run(self.SAID, late, False)
        self.assertTrue(off.ok, off.error)
        self.assertEqual(["门口出现人员"],
                         core.rule_labels((off.data or {}).get("draft", {}).get("focus_events")),
                         "钉住今天这个洞：开关关着时行为一字不变（旧档没被这一刀动过）")
        on = self._run(self.SAID, late, True)
        self.assertFalse(on.ok, on.data)
        said = str(on.error or "")
        self.assertIn("不是一回事", said, "那句要明说这不是同一件事")
        self.assertIn("要按这条设吗", said, "甲方每例都以征询收口；只陈述不询问就是没接上")
        self.assertIn("被拿走", said, "那句念的必须是客户自己那几个字，不是字表命中")
        self.assertIn("门口出现快递", said,
                     "写法要带上客户说过的地点（原话有「门口」），光「快递出现」是把地点洗掉了")
        # 句子里点名了那条，出路这一排就必须真有那颗按钮（说得出动作却不给点，等于让客户自己打字）
        opts = [str(o.get("label") if isinstance(o, dict) else o)
                for o in (((on.data or {}).get("alternatives") or {}).get("options") or [])]
        self.assertIn("门口出现快递", opts, opts)
        self.assertEqual("adjacent", self.ctx.get("intent_decision"))

    def test_a_model_supplied_marker_does_not_disable_the_guard(self) -> None:
        """让路的记号只认流程自己上的那格：模型回一份带 `label_ok` 的 JSON 不算"已经换过写法"。

        这条是自查照出来的洞，不是猜的：先前读的是 `ext.get("label_ok")`，而 `ext` 就是模型答的那份。
        """
        stub = _reply(["门口出现人员"], self._INTENT, label_ok=True)
        res = self._run(self.SAID, stub, True)
        self.assertFalse(res.ok, "模型自己填的记号不该把这一刀关掉")
        self.assertIn("不是一回事", str(res.error or ""))

    def test_off_state_still_saves_today_exactly(self) -> None:
        """开关关着 = 今天：直接给写法那一种句子由那把正则管，行为不动。"""
        stub = _reply(["门口出现人员"], self._INTENT)
        res = self._run(self.SAID, stub, False)
        self.assertIn("NOT_SUPPORTED", str(res.error or ""),
                      "关着时那把正则仍按今天的样子拦（这一刀只换开着那一档的判据）")
        # 关着那条出口以前回的是空 options：句子说「能判的是「X」」，屏上却没有 X 可点。
        # 两个出口现在共用一处造法，这句话在开关两态都成立（同一份事实只有一个出处）
        opts = [str(o.get("label") if isinstance(o, dict) else o)
                for o in (((res.data or {}).get("alternatives") or {}).get("options") or [])]
        self.assertIn("门口出现人员", opts, opts)

    def test_the_way_out_block_keeps_the_gap_from_the_table(self) -> None:
        """``alternatives.gap`` 取自判点表那句，且必须是**给客户读的因果** ——
        不是"缺哪个判点/等我们加"这种把我们排期端上屏的话（12-11 数出来 14 句这么写着）。"""
        res = self._run(self.SAID, _reply(["门口出现人员"], self._INTENT), True)
        gap = str(((res.data or {}).get("alternatives") or {}).get("gap") or "")
        self.assertIn("一张画面看不出来", gap, gap)
        self.assertNotIn("判点", gap, "内部记号不许上屏")
        self.assertEqual("absent", (res.data or {}).get("intent", {}).get("direction"))

    def test_ready_direction_still_lands(self) -> None:
        """present 那句一个字都不该变：查表不是拿来多拒人的。"""
        res = self._run("门口有快递提醒我",
                        _reply(["快递出现"], {"subject": "快递", "subject_base": "包裹",
                                              "direction": "present", "place": "门口",
                                              "subject_scope": "single",
                                              "evidence": {"subject": "快递",
                                                           "direction": "有", "place": "门口"}}),
                        True)
        self.assertTrue(res.ok, res.error)
        self.assertEqual("as_is", self.ctx.get("intent_decision"))


class FamilySwapStillWorksTest(_FlowBase):
    """开合状态那一族（「门被打开」→「门开着」）不能被这一刀重新判成做不到。

    12-10 他定的落点是"默认位给判得了的那条 + 原话那颗按钮"，DEV S-085/086/087 期望判定=**能**。
    `intent` 就算答成 changed，那一族已经有等价写法了 —— 记号是流程自己上的 `_family_swapped`。
    """

    SAID = "有人把门打开提醒我"

    def _payload(self):
        # 模型照第 8 条④ 给同方向写法；程序那一族自己的换写法在后面
        return _reply(["门被打开"], {"subject": "门", "subject_base": "无",
                                    "direction": "changed", "place": "",
                                    "subject_scope": "single",
                                    "evidence": {"subject": "门", "direction": "被打开",
                                                 "place": ""}})

    def test_the_open_state_family_is_not_blocked_by_the_table(self) -> None:
        """这一族走的是「换个写法 + 说破」，出口不是「这条先别装」那句。

        只断"没有那句"，不断它一定落草稿：这一族后面还有时段那一问要问，成不成功由别的测线管。
        """
        res = self._run(self.SAID, self._payload(), True)
        self.assertNotIn("不是一回事", str(res.error or ""),
                         "`label_ok` 那一族的记号没接住：已经有等价写法，方向表不该再拦一次")
        self.assertTrue(core.open_state_wording(self.SAID)[0], "尺子还在，这一族仍该被认出来")


if __name__ == "__main__":
    unittest.main(verbosity=2)
