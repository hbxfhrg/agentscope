# -*- coding: utf-8 -*-
"""「说一下要盯什么」那一屏的两处话术（12-13 他点的：「和客户的原话有啥关系，套路吧」）。

12-14 从 guide-gaps-1213 的 `d38101d7` 摘移植，与 main 上「兜默认那条只能来自模型联想」
合成一处判据：这一屏只决定**说什么**，不决定**要不要停**（要不要停在对象那一格由
`_object_stop` 一处判，见 invented_whole_list_test / no_object_stop_test）。

* 能贴客户那句就让模型写：``say`` 传 :func:`no_event_reason`（先 unsupported_reason 再 gap），
  仍过 `model_say_ok` 六道闸，过不了回落模板 —— 宁可不贴，也不能把没核过的一句发出去；
* 模板不许拿客户那句话当例子回举：示范的字有七成出现在他那句里时换不举例那一版。
"""
import os
import sys
import unittest

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from common import alarm_core as core  # noqa: E402

# 12-13 真模型给的那句（原样抄，改一个字这条测线就失去依据）
MODEL_SAY = ("画面识别需要明确对象，「动静」没有说清是人、车还是其他东西，也可能指声音；"
             "建议改成「晚上有人出现就提醒我」。")
EXAMPLE = "比如「有人进店里就提醒我」"


class ModelSayChannelTest(unittest.TestCase):
    """模型那句过闸才用；过不了回落模板。"""

    def test_a_passing_sentence_is_used_verbatim(self) -> None:
        self.assertEqual(core.no_event_text("晚上有动静就提醒我", "", MODEL_SAY), MODEL_SAY)

    def test_the_cycle_note_still_attaches(self) -> None:
        """12-12 那句周期调度的说破是独立事实，换成模型句也不能丢。"""
        got = core.no_event_text("隔周一次有人就提醒", "", MODEL_SAY)
        self.assertIn(MODEL_SAY, got)
        self.assertIn("生效日只按每天", got)

    def test_bad_sentences_fall_back_to_the_template(self) -> None:
        for label, say in (
                ("承诺词", core.SAY_PROMISE_WORDS[1] + "认出来，说一下要盯什么就行"),
                ("超长", "说" * (core.SAY_MAX_CHARS_CJK + 1)),
                ("内部记号", "说一下要盯什么，比如[[住址#1]]"),
                ("空", ""), (None, None), ("整格没给", None)):
            with self.subTest(case=label):
                got = core.no_event_text("晚上有动静就提醒我", "", say or "")
                self.assertIn("这句没说要盯什么", got, "回落后仍是那句原因版")

    def test_a_hanzi_sentence_is_refused_on_a_foreign_screen(self) -> None:
        self.assertIn("这句没说要盯什么", core.no_event_text("有情况通知我", "th", MODEL_SAY),
                      "泰语屏不能发一句汉字模型句")

    def test_reason_prefers_the_full_sentence(self) -> None:
        self.assertEqual(core.no_event_reason({"unsupported_reason": MODEL_SAY,
                                               "gap": "没对象"}), MODEL_SAY)
        self.assertEqual(core.no_event_reason({"unsupported_reason": "这边一定能认出来",
                                               "gap": "没说出要盯的对象或事件，说一下就行"}),
                         "没说出要盯的对象或事件，说一下就行")
        self.assertEqual(core.no_event_reason({"unsupported_reason": "保证没问题",
                                               "gap": "泛泛"}), "", "两句都不合格就回空")


class NoSelfEchoTest(unittest.TestCase):
    """模板不许把客户刚说的那句当「例子」再念一遍。"""

    def test_example_equal_to_his_sentence_is_not_requoted(self) -> None:
        got = core.no_event_text("有人进店里就提醒我")
        self.assertNotIn(EXAMPLE, got, "把他自己的话当例子举回去，读着就是没听懂")
        self.assertIn("画面里认得出的对象与状态都能设", got)
        self.assertIn("说一下要盯什么", got, "换了版本，动作还得在")

    def test_near_copy_counts_as_echo_too(self) -> None:
        """不是全等才算：示范那些字基本都在他那句里就是同一句（换了语序也算）。"""
        self.assertTrue(core._echoes("进店里有人就提醒我", core._NO_EVENT_EXAMPLE))
        self.assertFalse(core._echoes("晚上有动静就提醒我", core._NO_EVENT_EXAMPLE),
                         "只有结尾「就提醒我」相同不算重复 —— 那样例子永远举不出来")

    def test_other_sentences_are_byte_identical(self) -> None:
        """没传模型句、又不重合时，这一屏与改动前逐字相同（不顺手改别的屏的话术）。"""
        want = ("「晚上有动静就提醒我」这句没说要盯什么 —— 是人、车，还是包裹？"
                "说一下要盯什么就行，比如「有人进店里就提醒我」，我就给您配上。")
        self.assertEqual(core.no_event_text("晚上有动静就提醒我"), want)
        self.assertEqual(core.no_event_text(), core.no_event_text(""))


class GuidanceActionTest(unittest.TestCase):
    """这一屏的每一版都必须留着一个做得动的动作（与 turn_stop_wording 那把尺子同一口径）。"""

    def test_every_variant_offers_a_doable_action(self) -> None:
        for text in ("有人进店里就提醒我", "晚上有动静就提醒我", "？？？", ""):
            for lang in ("cn", "en"):
                got = core.no_event_text(text, lang)
                self.assertTrue(core.SAY_ACTION_WORDS and any(
                    w in got.lower() for w in core.SAY_ACTION_WORDS), "%s/%s：%s" % (text, lang, got[:50]))


if __name__ == "__main__":
    unittest.main()
