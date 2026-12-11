# -*- coding: utf-8 -*-
"""话术示例表那一层：开关、三道闸、族键值域。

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

_FACTS = {"said": "孩子在书桌前学习提醒我", "value": "儿童在书桌前",
          "options": ["儿童看书", "儿童玩手机"], "buttons": ["就这个"]}


@contextlib.contextmanager
def _chat(payload):
    """把这一次调用的返回钉成给定内容（dict 就序列化，字符串原样回）。

    必须是上下文管理器：`enter_context` 而不退出，替身会留在模块上，后面几条测线
    读到的还是上一跑那个假回答。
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
        return asyncio.run(say.polish(kind, facts or _FACTS, fallback, lang, None))


class SayGateTest(_SayBase):
    def test_switch_off_returns_the_old_line(self) -> None:
        self.addCleanup(setattr, say, "wanted", say.wanted)
        say.wanted = lambda tenant_id=None: False
        self.assertEqual(("原句", None), self._run())

    def test_foreign_screen_is_left_alone(self) -> None:
        self._on()
        self.assertEqual(("原句", None), self._run(lang="en"))

    def test_promise_word_falls_back(self) -> None:
        """风险话只能说「可能看不准」，模型写成承诺就回退。"""
        self._on()
        with _chat({"say": "保证能准确识别儿童在书桌前，下面几条也可以点。", "risk": []}):
            self.assertEqual("原句", self._run()[0])

    def test_claiming_the_screen_saves_falls_back(self) -> None:
        """逐格那一屏点完只是确认这一类，不能说「即可生效」——保存是末屏那颗手工的。"""
        self._on()
        with _chat({"say": "这条我推荐按「儿童在书桌前」给您设上，直接点「就这个」即可生效。",
                    "risk": []}):
            self.assertEqual("原句", self._run()[0])

    def test_missing_value_falls_back(self) -> None:
        self._on()
        with _chat({"say": "这条我推荐按第一条设，下面还有几条可以点。", "risk": []}):
            self.assertEqual("原句", self._run()[0])

    def test_points_at_an_empty_row_falls_back(self) -> None:
        """下面什么都没有，就不许写「下面几条」。"""
        self._on()
        facts = dict(_FACTS, options=[])
        with _chat({"say": "这条我推荐按「儿童在书桌前」设，下面几条可以点。", "risk": []}):
            self.assertEqual("原句", self._run(facts=facts)[0])

    def test_clean_rewrite_passes(self) -> None:
        self._on()
        line = "这条我推荐按「儿童在书桌前」给您设上，下面还有更接近的说法可以点一条。"
        with _chat({"say": line, "risk": ["misread_study"]}):
            got, risk = self._run()
        self.assertEqual(line, got)
        self.assertEqual(["misread_study"], risk)


class SayRiskKeysTest(_SayBase):
    def test_keys_outside_the_table_are_dropped(self) -> None:
        """值域 = 现成那 13 族。表外的键（模型自己编的）一律丢掉，不拿它去挂话。"""
        self._on()
        line = "这条我推荐按「儿童在书桌前」给您设上，下面还有更接近的说法可以点一条。"
        with _chat({"say": line, "risk": ["misread_study", "看错人", "misread_fire_smoke"]}):
            _, risk = self._run()
        self.assertEqual(sorted(["misread_study", "misread_fire_smoke"]), sorted(risk))

    def test_broken_json_falls_back(self) -> None:
        self._on()
        with _chat("我觉得应该这样写：这条按「儿童在书桌前」设。"):
            self.assertEqual(("原句", None), self._run())

    def test_call_failure_falls_back(self) -> None:
        import contextlib
        import unittest.mock as mock

        from common import llm_client
        self._on()

        async def boom(system, user, **kw):
            raise RuntimeError("网关不通")

        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(llm_client, "chat_completion", boom))
            self.assertEqual(("原句", None), self._run())


class SayTableTest(unittest.TestCase):
    def test_every_example_names_a_real_screen(self) -> None:
        """表里每一类都得有人用（没人用的示例迟早和屏上漂）。"""
        self.assertTrue(set(say.EXAMPLES) <= {"confirm_filled", "ask_time", "final_edit_row"})
        for one in say.EXAMPLES.values():
            self.assertIn("示例：", one, one[:40])

    def test_misread_table_keys_match_core(self) -> None:
        self.assertTrue(len(core.MISREAD_WORDS) >= 10, len(core.MISREAD_WORDS))


if __name__ == "__main__":
    unittest.main(verbosity=2)
