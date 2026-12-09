# -*- coding: utf-8 -*-
"""到轮次上限那句收口话术（12-07 宏视调试台照出来的）。

原话是「有人在结账」，收到的是一句写死的「比如『晚上10点到早上8点，有人进店里就提醒我』」——
跟客户说的话一点关系都没有，而且这一步明明知道还差的是「要盯哪一类事件」。
判据钉三件事：**带回原话**、**点名还差哪一格并给能照着说的写法**、**有具体出路时不再摆通用例子**。
"""
import os
import re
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
from common import settings  # noqa: E402

GENERIC = "晚上10点到早上8点，有人进店里就提醒我"


class StopTextTest(unittest.TestCase):
    def test_names_the_users_own_words_and_the_missing_field(self) -> None:
        got = core.stop_text("有人在结账", 7, core.ASK_EVENTS, "")
        self.assertIn("有人在结账", got)
        self.assertIn("第 7 轮", got)
        self.assertIn("要盯哪一类事件", got)
        self.assertIn("人员出现", got, "该给出能照着说的写法，而不是让人「说具体一点」")
        self.assertIn("先不设", got, "结束的说法永远要在")
        self.assertNotIn(GENERIC, got, "有具体出路时那句通用例子该整段去掉")

    def test_no_event_dead_end_also_quotes_the_user(self) -> None:
        """同族的另一句（答完还是落不到事件上）也一样：整句写死的话，谁问都是那一句。"""
        got = core.no_event_text("有人在结账")
        self.assertIn("有人在结账", got)
        self.assertIn("说一下要盯什么", got, "12-09 他拍的：兜底那句不念清单，给一个能直接说的动作")
        for word in core.supported_events():
            self.assertNotIn(word, got, f"清单里那个「{word}」不该被念出来")
        self.assertEqual(core.no_event_text(), core.no_event_text(""), "没原话时与今天逐字相同")

    def test_generic_example_only_when_nothing_is_known(self) -> None:
        got = core.stop_text("有人在结账", 7, "", "")
        self.assertIn(GENERIC, got)
        self.assertIn("有人在结账", got)

    def test_each_pending_field_gets_its_own_way_out(self) -> None:
        self.assertIn("在哪一块画面", core.stop_text("看好收银台这个区域", 6, core.ASK_REGION, ""))
        self.assertIn("你指哪一块", core.stop_text("通道那块", 6, core.ASK_REGION_MULTI, ""))
        self.assertIn("哪一段时间", core.stop_text("晚上有人进店", 6, "time", ""))
        self.assertIn("全天", core.stop_text("晚上有人进店", 6, "time", ""))

    def test_long_sentences_are_cut_not_repeated(self) -> None:
        long = "晚上十点以后如果有人进入店里就提醒我宠物出现就不要提醒我再有车辆进入也提醒"
        got = core.stop_text(long, 8, core.ASK_EVENTS, "")
        self.assertIn("…", got, "原话只用来让他认出自己说的哪句，不是复述需求")
        self.assertNotIn(long, got)

    def test_foreign_screen_gets_the_english_sentence(self) -> None:
        got = core.stop_text("someone is checking out", 7, core.ASK_EVENTS, "en")
        self.assertIn("someone is checking out", got)
        self.assertIn("which event to watch", got)
        self.assertNotIn("先不设", got, "外语屏上不该夹结束说法的汉字")


class StopAtApiTest(_AlarmBase):
    """接口上真走到上限那一支：收口那句要带原话。"""

    async def test_cap_sentence_quotes_the_user(self) -> None:
        """上限只咬在「又新说一句」那一路：回答追问那一路上不该收口（那是在答它）。

        12-07 起这一条要先把替身准备好再发第一句：距离那句不再"抽取前当场拒"，
        它也会跑一次抽取去拿出路，拿不到才回做不到 —— 所以两轮都真打替身。
        """
        await settings.set_many({"ALARM_TURNS_MAX": "1"})
        sid = "sess-stop-1"
        self.script_chat(
            # 第 1 轮：距离那句，且模型没给出路 → 回做不到，会话里留下一行（不挂起）
            _intent_json(supported=False, focus_events=[], mute_events=[], nearest=[], gap=""),
            # 第 2 轮：又新说一句，抽不出事件 → 该到收口，而不是再追问一次
            _intent_json(focus_events=[], mute_events=[]),
            _events_none())
        first = await self._ask("离货架两米内有人就提醒", sid)
        self.assertEqual(first.get("status"), "unsupported", first)
        # 第 2 轮：又新说一句，抽不出事件 → 该到收口，而不是再追问一次
        # 例句 12-08 从「结账」换成「值班」：结账那一句现在命中交易尺子，走的是「做不到 +
        # 出路」那一路，到不了收口；这一条要钉的是「抽不出事件时收口那句带谁的话」，
        # 得用一句不踩任何尺子的。
        second = await self._ask("有人值班就提醒我", sid)
        self.assertEqual(second.get("status"), "unsupported", second)
        said = str(second.get("reply") or "")
        self.assertIn("值班", said, f"收口那句没带回客户说的话：{said}")
        self.assertIn("第 2 轮", said, f"那句该说清聊到第几轮：{said}")
        self.assertIn("要盯哪一类事件", said, f"那句该点名还差哪一格：{said}")
        self.assertNotIn(GENERIC, said, "有具体出路时不该再摆通用例子")
        await settings.set_many({"ALARM_TURNS_MAX": "0"})

    async def _ask(self, msg, sid):
        return self.data(await self.client.post("/api/ai/intent", json={
            "message": msg, "wait_secs": 60, "session_id": sid}))


def _events_none() -> str:
    import json
    return json.dumps({"understood": True, "supported": True, "unsupported_reason": "",
                       "scene": "未提及", "focus_events": [], "mute_events": [],
                       "mute_abstract": False, "time_range": None, "region": None,
                       "nearest": [], "gap": "", "summary": "这句没落到事件上"},
                      ensure_ascii=False)


class GuidanceActionTest(unittest.TestCase):
    """提示要能落地，否则不叫引导（12-08 他定的口径）。

    一把可复核的尺子：凡是**告诉用户下一步怎么做**的那几句，句子里必须出现一个做得动的动作
    —— 说一句什么、点哪条、回哪个词、去界面做什么、找客服。只给方向不给动作的不算（
    「请另配一条规则」原来就是这种：方向对，但用户在这儿就能说完，得给一句照着说的写法）。

    不在这张名单里的句子是**判定依据说明**（接口二 business_reason 那一族：命中了什么、
    为什么没报），它们本来不该带动作，硬塞一句"你可以怎么做"反而像广告。
    """

    ACTION = re.compile(
        r"说一句|说一声|再说一句|回一句|直接说|点一下|点下面|点这一条|点选|点确认|点「|可点|回「|"
        r"先在画面|框出|框一块|改成|换成|切换|找客服|重说|照这句|换个说法|比如「|例如「|"
        r"e\.g\.|for example|say something like|just say|just name|check with support|"
        r"switch to|name the field|name it|approve|reject|tap", re.IGNORECASE)
    # 每一句都该有动作的引导格（新增引导句时往这里加，别只改文案）
    GUIDANCE = ("time_cycle_only", "time_overflow", "holiday_note", "distance_unsupported",
                "frame_order_note", "ask_count", "ask_count_manual", "ask_stop_generic",
                "ask_stop_end", "retract_nothing", "lang_note", "ask_confirm",
                # 12-08 补：疑似类那句提示必须带「点下面一条」这个动作（有按钮时才会拼上）
                "caveat_action",
                # 12-08 补：拦下「快打烊」那一族时，问句本身要给出做得动的下一步
                "ask_time_hedged")

    def test_every_guidance_sentence_offers_a_doable_action(self) -> None:
        missing = []
        for key in self.GUIDANCE:
            val = core.UI_TEXTS.get(key) or {}
            for lang in ("zh", "en"):
                text = val.get(lang) or ""
                if text and not self.ACTION.search(text):
                    missing.append("%s/%s：%s" % (key, lang, text[:60]))
        self.assertEqual(missing, [], "这些引导句没给出做得动的下一步：\n  " + "\n  ".join(missing))

    def test_the_three_rewritten_ones_now_end_with_an_action(self) -> None:
        """12-08 改的那三条，逐条钉住"动作"这一格到底补上了什么。"""
        cyc = core.ui_text("time_cycle_only", "cn", days="周六、周日")
        self.assertIn("再说一句", cyc)
        self.assertIn("早上9点到11点", cyc, "要给出照着说的写法，不是只说「可以说钟点」")
        over = core.ui_text("time_overflow", "cn", max=3, extra=1)
        self.assertIn("再说一句", over)
        self.assertNotIn("另配一条规则", over, "方向话留着等于没给动作")
        hol = core.ui_text("holiday_note", "cn", said="国庆节假日", window="每天")
        self.assertIn("建议找客服确认", hol)
        self.assertNotIn("请给一份日历", hol, "让用户交日历是拿开发者的受众写用户的话")


if __name__ == "__main__":
    unittest.main(verbosity=2)
