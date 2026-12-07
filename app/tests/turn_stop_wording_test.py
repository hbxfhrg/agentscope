# -*- coding: utf-8 -*-
"""到轮次上限那句收口话术（12-07 宏视调试台照出来的）。

原话是「有人在结账」，收到的是一句写死的「比如『晚上10点到早上8点，有人进店里就提醒我』」——
跟客户说的话一点关系都没有，而且这一步明明知道还差的是「要盯哪一类事件」。
判据钉三件事：**带回原话**、**点名还差哪一格并给能照着说的写法**、**有具体出路时不再摆通用例子**。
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
        self.assertIn("未识别到需要关注或勿扰的事件", got, "清单那句照旧要在，别把可挑的写法弄丢")
        self.assertIn("、".join(core.supported_events()), got)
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
        second = await self._ask("有人在结账", sid)
        self.assertEqual(second.get("status"), "unsupported", second)
        said = str(second.get("reply") or "")
        self.assertIn("结账", said, f"收口那句没带回客户说的话：{said}")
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
