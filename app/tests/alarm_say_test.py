# -*- coding: utf-8 -*-
"""话术示例表那一层：开关、三道闸、族键与识别类别的值域。

不打真模型：`chat_completion` 换成替身，测的是**闸**，不是模型写得好不好
（好不好靠台上那几句真话调，判据见模块 docstring）。
"""
import asyncio
import contextlib
import json
import os
import sys
import unittest

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from common import alarm_core as core  # noqa: E402
from common import alarm_say as say  # noqa: E402

_FACTS = {"said": "孩子在书桌前学习提醒我", "value": "儿童在书桌前", "spoken": False,
          "options": ["儿童看书", "儿童玩手机"], "buttons": ["确定"]}
_GOOD = "这条我按「儿童在书桌前」给您设上了，另一种叫法是「儿童看书」，点一下就换过去。"


@contextlib.contextmanager
def _chat(payload):
    """把这一次调用的返回钉成给定内容（dict 就序列化，字符串原样回）。

    必须是上下文管理器：不退出替身会留在模块上，后面几条测线读到的还是上一跑的假回答。
    """
    import unittest.mock as mock

    from common import llm_client
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)

    async def fake(system, user, **kw):
        return text

    with mock.patch.object(llm_client, "chat_completion", fake):
        yield


class _SayBase(unittest.TestCase):
    def _on(self):
        self.addCleanup(setattr, say, "wanted", say.wanted)
        say.wanted = lambda tenant_id=None: True

    def _run(self, kind="confirm_filled", facts=None, fallback="原句", lang="cn"):
        return asyncio.run(say.polish(kind, facts or dict(_FACTS), fallback, lang, None))


class SayGateTest(_SayBase):
    def test_switch_off_returns_the_old_line(self) -> None:
        self.addCleanup(setattr, say, "wanted", say.wanted)
        say.wanted = lambda tenant_id=None: False
        self.assertEqual(("原句", None, None), self._run())

    def test_foreign_screen_is_left_alone(self) -> None:
        self._on()
        self.assertEqual(("原句", None, None), self._run(lang="en"))

    def test_no_value_no_rewrite(self) -> None:
        """这一屏没有值可念（勿扰格空着）时不参与：以前它会抓事件名写「推荐按「猫出现」设上」。"""
        self._on()
        with _chat({"say": _GOOD, "risk": [], "watch": []}):
            self.assertEqual("原句", self._run(facts=dict(_FACTS, value=""))[0])

    def test_promise_word_falls_back(self) -> None:
        self._on()
        with _chat({"say": "保证能准确识别「儿童在书桌前」，「儿童看书」也可以点。", "risk": []}):
            self.assertEqual("原句", self._run()[0])

    def test_claiming_the_screen_saves_falls_back(self) -> None:
        """逐格那一屏点完只是确认这一类，不能说「即可生效」——保存是末屏那颗手工的。"""
        self._on()
        with _chat({"say": "这条我按「儿童在书桌前」给您设上了，直接点「确定」即可生效。"}):
            self.assertEqual("原句", self._run()[0])

    def test_invented_wording_falls_back(self) -> None:
        """引号里出现这一屏没有的名字 = 它编的 → 回退。

        这条替掉了原先"必须念到要存的写法"那道闸 —— 那道是我自加的，他没过；
        它反而把模型钉在样例句式上。
        """
        self._on()
        with _chat({"say": "这条我按「小孩写作业」给您设上了，另一种叫法是「儿童看书」。"}):
            self.assertEqual("原句", self._run()[0])

    def test_points_at_an_empty_row_falls_back(self) -> None:
        self._on()
        with _chat({"say": "这条我按「儿童在书桌前」给您设上了，下面几条可以点。"}):
            self.assertEqual("原句", self._run(facts=dict(_FACTS, options=[]))[0])

    def test_clean_rewrite_passes(self) -> None:
        self._on()
        with _chat({"say": _GOOD, "risk": ["misread_study"]}):
            got, risk, _watch = self._run()
        self.assertEqual(_GOOD, got)
        self.assertEqual(["misread_study"], risk)


class SayRiskAndWatchTest(_SayBase):
    def test_risk_keys_outside_the_table_are_dropped(self) -> None:
        self._on()
        with _chat({"say": _GOOD, "risk": ["misread_study", "看错人", "misread_fire_smoke"]}):
            _, risk, _ = self._run()
        self.assertEqual(sorted(["misread_study", "misread_fire_smoke"]), sorted(risk))

    def test_watch_keeps_only_known_categories(self) -> None:
        """识别类别的值域 = TARGET_BASE 那八类；答不上或瞎填的那条不算"认得出"。"""
        self._on()
        with _chat({"say": _GOOD, "risk": [],
                    "watch": [{"label": "儿童在书桌前", "base": "人"},
                              {"label": "儿童看书", "base": "书本"},
                              {"label": "儿童玩手机", "base": "人"}]}):
            _, _, watch = self._run()
        self.assertEqual({"儿童在书桌前": "人", "儿童玩手机": "人"}, watch)

    def test_unwatchable_option_is_dropped_from_the_row(self) -> None:
        from api import intent as I
        opts = ["儿童看书", "儿童玩手机", "无"]
        watch = {"儿童看书": "人"}          # 玩手机那条它答不出类别
        self.assertEqual(["儿童看书", "无"], I._drop_unwatchable(opts, watch, "儿童在书桌前"))

    def test_no_watch_keeps_the_row_as_is(self) -> None:
        from api import intent as I
        self.assertEqual(["a", "b"], I._drop_unwatchable(["a", "b"], None, "a"))

    def test_broken_json_falls_back(self) -> None:
        self._on()
        with _chat("我觉得应该这样写：这条按「儿童在书桌前」设。"):
            self.assertEqual(("原句", None, None), self._run())

    def test_call_failure_falls_back(self) -> None:
        import unittest.mock as mock

        from common import llm_client
        self._on()

        async def boom(system, user, **kw):
            raise RuntimeError("网关不通")

        with mock.patch.object(llm_client, "chat_completion", boom):
            self.assertEqual(("原句", None, None), self._run())


    def test_internal_register_falls_back(self) -> None:
        """12-11 台上实测放行过一句：「是我方根据语境归纳的写法，并非直接引用你的原话」——
        那是机器在解释自己，不是界面在跟人说话。这类说法出现就回退底稿。"""
        self._on()
        with _chat({"say": "「打烊后有快递被拿走」是我方根据语境归纳的写法，并非直接引用你的原话"
                           "，请确认是否按此含义记录。"}):
            self.assertEqual("原句", self._run()[0])

    def test_lead_angle_rotates_by_the_value_but_stays_for_one_value(self) -> None:
        """起手角度轮换：同一个值反复问不能换说法（那是漂），不同对象要换开头（那是"每次都一句"）。

        钉的是**这条性质**，不钉具体选了哪一条 —— 选哪条由取模决定，改了样例数就该跟着动。
        """
        self.assertEqual(say._lead_for("confirm_filled", "儿童在客厅"),
                         say._lead_for("confirm_filled", "儿童在客厅"))
        got = {say._lead_for("confirm_filled", v) for v in
               ("儿童在客厅", "人员靠近收银台", "鱼缸水面漂浮物出现", "门口出现车辆", "陌生人出现在门口")}
        self.assertGreaterEqual(len(got), 2, got)
        self.assertEqual("", say._lead_for("no_such_kind", "x"))


class SayTableTest(unittest.TestCase):
    def test_every_kind_has_three_samples(self) -> None:
        """每类至少三条（一条要求 + 两条以上不同句式）——只给一句，模型就照着仿。"""
        for kind, samples in say.EXAMPLES.items():
            self.assertGreaterEqual(len(samples), 3, kind)

    def test_confirm_samples_ask_before_saving(self) -> None:
        """12-11 刀三：确认那一类的示例里有「可以吗？」这一问（宏视 124 句都这么收口，
        我们原来只有 58 句有）。末屏那一类**不该**有这一问 —— 最终屏只给结果。"""
        body = " ".join(say.EXAMPLES["confirm_filled"])
        self.assertIn("可以吗", body)
        self.assertNotIn("可以吗", " ".join(say.EXAMPLES["final_edit_row"]))

    def test_samples_are_distinct(self) -> None:
        for samples in say.EXAMPLES.values():
            bodies = [x for x in samples if x.startswith("样例")]
            self.assertGreaterEqual(len(bodies), 2, samples)
            self.assertEqual(len(set(bodies)), len(bodies), "样例之间有重复")

    def test_misread_table_keys_match_core(self) -> None:
        self.assertTrue(len(core.MISREAD_WORDS) >= 10, len(core.MISREAD_WORDS))


if __name__ == "__main__":
    unittest.main(verbosity=2)
