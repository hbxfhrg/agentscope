# -*- coding: utf-8 -*-
"""数量没给准数时追问那一问（12-07 他拍：追问一次 + 候选阈值 + 手工输入）。

以前「3-5 个人」按下限落一个阈值并说出来（11-26 那条「不拆、不新加一问」）。
现在问一次：候选阈值摆出来，同时给一句「也可以直接回一句」——
点选与打字必须走同一条路，否则点选能用、打字就废，那种洞在界面上看不出来。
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


class CountQuestionUnitTest(unittest.TestCase):
    def test_explicit_headcount_lands_in_the_count_field(self) -> None:
        """12-13 F-3：「门口超过5个人」那个准数必须落进契约里现有的 count 格，不能只剩「人员出现」。"""
        ec = core.explicit_count("门口超过5个人提醒我")
        self.assertEqual(ec["mode"], "超过", ec)
        self.assertEqual(ec["need"], 5, ec)
        self.assertEqual(ec["base"], "人", ec)
        out = core.attach_explicit_count({"focus_events": ["人员出现"], "mute_events": []}, ec)
        row = out["focus_events"][0]
        self.assertIsInstance(row, dict)
        self.assertEqual(row["count"], {"mode": "超过", "need": 5, "base": "人"})
        # 复述要念得出这个数（count_part 已挂在 confirm_text 上）
        self.assertIn("5", core.confirm_text(out, "cn"))
        self.assertIn("超过", core.confirm_text(out, "cn"))

    def test_explicit_count_does_not_spray_across_categories(self) -> None:
        """「超过5个人」只挂人那一行，不能把 5 也安到「宠物」勿扰行上（类别对不上就不挂）。"""
        ec = core.explicit_count("门口超过5个人提醒我，宠物不要提醒")
        self.assertEqual(ec["base"], "人", ec)
        out = core.attach_explicit_count(
            {"focus_events": ["人员出现"], "mute_events": ["宠物出现"]}, ec)
        self.assertTrue(out["focus_events"][0]["count"]["need"] == 5)
        self.assertEqual(out["mute_events"], ["宠物出现"], "宠物行不该被挂上人数阈值")

    def test_explicit_count_skips_frame_ords_and_unsupported_modes(self) -> None:
        """帧序「第3个画面」与契约不收的「低于/少于」都不许被当成阈值。"""
        self.assertIsNone(core.explicit_count("四个画面里第3个有人就通知我"))
        self.assertIsNone(core.explicit_count("低于3个人提醒我"))
        self.assertIsNone(core.explicit_count("少于3个人提醒我"))

    def test_bare_number_only_attaches_when_one_event(self) -> None:
        """只给了裸个数（推不出类别）时，全表一条才挂、多条不硬猜。"""
        ec = core.explicit_count("店里超过5个")
        self.assertEqual(ec["base"], "", ec)
        one = core.attach_explicit_count({"focus_events": ["人员出现"], "mute_events": []}, ec)
        self.assertEqual(one["focus_events"][0]["count"]["need"], 5)
        two = core.attach_explicit_count(
            {"focus_events": ["人员出现", "车辆出现"], "mute_events": []}, ec)
        self.assertEqual(two["focus_events"], ["人员出现", "车辆出现"], "两类对象时不喷同一个数")

    def test_a_model_supplied_threshold_is_left_alone(self) -> None:
        """模型自带 count 时程序不覆盖（读模型答案格优先，只补漏）。"""
        ec = core.explicit_count("门口超过5个人")
        out = core.attach_explicit_count(
            {"focus_events": [{"label": "人员出现",
                               "count": {"mode": "至少", "need": 8, "base": "人"}}],
             "mute_events": []}, ec)
        self.assertEqual(out["focus_events"][0]["count"]["need"], 8)

    def test_range_and_vague_ask_but_a_concrete_threshold_does_not(self) -> None:
        for label, want in [("3-5个人", core.ASK_COUNT), ("几个人聚集", core.ASK_COUNT),
                            ("超过5个人", ""), ("至少3个人", ""), ("人员出现", "")]:
            with self.subTest(label=label):
                draft = {"focus_events": [label], "mute_events": [],
                         "region": None, "regions": []}
                self.assertEqual(core.ambiguity_kind(draft), want)

    def test_a_time_window_is_never_read_as_a_headcount(self) -> None:
        """12-07 全量报的红就在这一条上：「8-10不要提醒」撞「有人进店」的「人」。

        判据原来是"句中有区间 + 句中有量词"，两头分属两件事也算命中 ——
        客户刚把静音时段说清，就被问「按几个算」。量词必须紧贴区间。
        """
        draft = {"focus_events": ["人员进店"], "mute_events": [],
                 "region": None, "regions": []}
        for text in ["有人进店提醒我，8-10不要提醒", "晚上10点到早上8点",
                     "22:00~08:00 以外都提醒", "12~13号"]:
            with self.subTest(text=text):
                self.assertEqual(core.ambiguity_kind(draft, text), "")

    def test_crowd_words_ask_too(self) -> None:
        """「人群」「成群」说的是很多，一个准数都没给 —— DEV 清单 TC-INT-053 要这一问。"""
        draft = {"focus_events": ["人群聚集"], "mute_events": [],
                 "region": None, "regions": []}
        for text in ["门口人群聚集就通知我", "一群人进店就提醒"]:
            with self.subTest(text=text):
                self.assertEqual(core.ambiguity_kind(draft, text), core.ASK_COUNT)
        # 但已经给了准数的不许多问
        self.assertEqual(core.ambiguity_kind(
            {"focus_events": ["人群聚集"], "mute_events": [], "region": None, "regions": []},
            "人群聚集超过5个就提醒"), "")

    def test_the_subject_first_wording_asks_too(self) -> None:
        """「人多」这一族：主语在前、「多」在后，和「很多人」词序相反（12-07 宏视 DEV 复验）。

        客户报的那句是「会议室里人多的时候通知我」——旧尺子四支全部要"模糊词在前"，
        于是这一族收下成「多人出现」却一句没问，实际生效的是设置中心那格 ``ALARM_CROWD_MIN``
        默认 3。客户配的是"人多"，响不响由我方一个他没见过的数决定。
        """
        draft = {"focus_events": ["多人出现"], "mute_events": [],
                 "region": None, "regions": []}
        for text in ["会议室里人多的时候通知我", "路上车多的时候通知我",
                     "院子里的猫狗太多了通知我", "店里人很多的时候提醒我",
                     "门口人挤人的时候通知我", "客人多的时候提醒我",
                     "鱼塘里鱼太多就通知我", "会议室人特别多"]:
            with self.subTest(text=text):
                self.assertEqual(core.ambiguity_kind(draft, text), core.ASK_COUNT)

    def test_the_word_duo_about_time_or_units_does_not_ask(self) -> None:
        """「多」不只出现在人数上：时长、量词、疑问、上限四种都不能拉去问「按几个算」。

        这四条都在 12-07 那份 263 行语料里（``want=reject``/``want=pass``），
        放宽成"句中有「多」"就会把它们连同「人不多」一起问一遍。
        """
        draft = {"focus_events": ["车辆出现"], "mute_events": [],
                 "region": None, "regions": []}
        for text in ["有辆车在我店门口停了半个多小时", "有人在装卸区站了二十多分钟",
                     "帮我数一下田里有多少只羊", "门口放了多个包裹",
                     "停车场里同时有多辆车和人", "最多3个人在门口就提醒",
                     "人不多就提醒我"]:
            with self.subTest(text=text):
                self.assertFalse(core.is_vague_count(text), text)
        # 标签那一头「多人」要问，但「多辆车」这种带量词的写法不问
        self.assertTrue(core.is_vague_count("多人出现"))
        self.assertFalse(core.is_vague_count("多辆车出现"))

    def test_the_question_names_what_the_user_counts(self) -> None:
        """问句里那个名词跟着客户说的对象走（12-07 宏视 DEV 复验：车那句被说成了人）。

        钉的是**「人数 / 车辆数 / 几只」这三格各归各的**，不是那串字面 —— 12-10 第⑤格
        那一批把问句换成了一份带解释的骨架（「…这类画面里能看出个大概，不过这句的
        人数还没说准数…」），对象与量词这两格没动，所以这里也只跟着换那两格。
        """
        people = core.ask_question(core.ASK_COUNT, "", None, "会议室里人多的时候通知我")
        self.assertIn("这句的人数还没说准数", people, people)
        self.assertIn("按几个算", people, people)
        car = core.ask_question(core.ASK_COUNT, "", None, "路上车多的时候通知我")
        self.assertIn("这句的车辆数还没说准数", car, car)
        self.assertIn("按几辆算", car, car)
        self.assertNotIn("人数", car, "客户说的是车，问句不能说他的人数")
        pets = core.ask_question(core.ASK_COUNT, "", None, "院子里的猫狗太多了通知我")
        self.assertIn("按几只算", pets, pets)
        # 一句里同时数两样：退回中性那份，不挑一个猜
        both = core.ask_question(core.ASK_COUNT, "", None, "门口人多再看看有没有车")
        self.assertIn("这句的数量还没说准数", both, both)
        self.assertIn("按几个算", both, both)
        # 候选那句的量词与问句同源（点下去回传的就是这句整话）
        self.assertEqual(core.count_options("门口3到5辆车"), ["至少 3 辆", "至少 5 辆"])
        self.assertEqual(core.count_options("门口3到5个人"), ["至少 3 个", "至少 5 个"])

    def test_the_scrubbed_label_is_dropped_on_answer(self) -> None:
        """模型早把「人多」洗成「人员出现」时，答完数量不能同时留两条（12-07 真链路照出的）。

        摘的依据是「这句新带进来的那几个写法」（``added``）而不是标签长得像不像模糊量；
        客户上一句立的规则（不在这句里）和已经带数字的写法都不碰。
        """
        draft = {"focus_events": [{"label": "人员出现"}, "包裹送达出现", "超过三人员出现"],
                 "mute_events": []}
        out = core.drop_vague_counts(draft, ["人员出现"], "会议室里人多的时候通知我")
        self.assertEqual(core.rule_labels(out["focus_events"]),
                         ["包裹送达出现", "超过三人员出现"], out)
        # 主语对不上的不摘：这句数的是车，上一句那条「人员出现」是客户另一件事
        out2 = core.drop_vague_counts({"focus_events": ["车辆出现", "人员出现"],
                                       "mute_events": []},
                                      ["车辆出现", "人员出现"], "路上车多的时候通知我")
        self.assertEqual(core.rule_labels(out2["focus_events"]), ["人员出现"], out2)
        # 没给 added 时行为与以前一致：只摘自己就像模糊量的那几条
        out3 = core.drop_vague_counts({"focus_events": ["人员出现", "3-5个人"],
                                       "mute_events": []})
        self.assertEqual(core.rule_labels(out3["focus_events"]), ["人员出现"], out3)

    def test_options_come_from_the_numbers_the_user_said(self) -> None:
        """12-07 他拍：**没有凭空的 3/5/10**，候选从这句里出现的数字推。

        12-10 加一条例外，也是他拍的：客户说的是「聚集/围观/扎堆」而句里没数字时，
        候选给**一条**，值就是 `ALARM_CROWD_MIN` —— 那个数不是现编的候选，它本来就一直在
        决定聚集算不算命中；DEV 对「门口聚集围观告诉我」要的是「先按 3 个人设置提醒，可以吗？」。
        区别在这儿：不摆凭空的一排三个数，但把那个已经在生效的闸门摆给客户看，让他能改。
        """
        self.assertEqual(core.count_options("门口3到5个人就提醒我"), ["至少 3 个", "至少 5 个"])
        self.assertEqual(core.count_options("五六个人聚集"), ["至少 5 个", "至少 6 个"])
        # 「十二到十五」是整数区间，不是两个连写的数字 —— 拆成「十」「五」会多出一个 5
        # （12-07 撞的那次同名表覆盖也是在这一族上照出来的：汉字钟点解析整个坏掉）
        self.assertEqual(core.count_options("十二到十五个人"), ["至少 12 个", "至少 15 个"])
        self.assertEqual(core.count_options("十个人"), [], "给了准数就不问，也不摆候选")
        # 聚集类没给数：一条候选，值就是那条闸门
        self.assertEqual(core.count_options("几个人聚集就提醒"),
                         ["至少 %d 个" % core.crowd_min()])
        self.assertEqual(core.count_options("门口聚集围观告诉我"),
                         ["至少 %d 个" % core.crowd_min()])
        # 不是聚集类、句里又没数字：照旧不摆按钮（问句会换成「直接说一句就行」）
        self.assertEqual(core.count_options("门口人多提醒我"), [])
        # 时段那种区间不是数量（判据两头都要紧贴量词，这里两处必须一致）
        self.assertEqual(core.count_options("晚上10点到早上8点有人进店"), [])
        self.assertEqual(core.count_options("有人进店提醒我，8-10不要提醒"), [])
        # 问句跟着候选换说法
        self.assertIn("点下面一个", core.ask_question(core.ASK_COUNT, "", None,
                                                 "门口3到5个人就提醒我"))
        # 聚集类现在有候选（那条一直在生效的闸门），问句就该说「可以点下面一个」；
        # 「没候选还让客户点下面一个」这一条改由**真没候选**的那句守着（12-10 换的例子）
        self.assertIn("点下面一个", core.ask_question(core.ASK_COUNT, "", None,
                                                  "几个人聚集就提醒"))
        self.assertNotIn("点下面一个", core.ask_question(core.ASK_COUNT, "", None,
                                                     "门口人多提醒我"),
                         "没有候选还让客户点下面一个，读起来就是坏了")
        self.assertEqual(core.apply_choice(core.ASK_COUNT, "至少 5 个",
                                           {"focus_events": ["3-5个人"], "mute_events": []}),
                         None, "点选不本地落阈值：猜错一次就是客户配了 3 却按 5 判")

    def test_a_numbered_rule_shadows_the_vague_one_of_the_same_subject(self) -> None:
        """模型自己同时回「超过五人出现」+「多人出现」时，带准数那条优先（12-07 真链路第三种留双）。

        判据是形状（同一数对象 + 一条带数字一条不带），所以：对象不同不摘、
        两条都没数字不摘（那是客户真的立了两条）、静音那条不被关注那条顶掉。
        """
        same = core.drop_shadowed_vague({"focus_events": ["超过五人出现", "多人出现", "车辆出现"],
                                         "mute_events": []})
        self.assertEqual(core.rule_labels(same["focus_events"]),
                         ["超过五人出现", "车辆出现"], same)
        other = core.drop_shadowed_vague({"focus_events": ["超过五辆车出现", "多人出现"],
                                          "mute_events": []})
        self.assertEqual(core.rule_labels(other["focus_events"]),
                         ["超过五辆车出现", "多人出现"], "数的是车，不能顶掉客户关于人的那条")
        both_vague = core.drop_shadowed_vague({"focus_events": ["多人出现", "人群聚集"],
                                               "mute_events": []})
        self.assertEqual(core.rule_labels(both_vague["focus_events"]),
                         ["多人出现", "人群聚集"], "两条都没准数就都留着，摘哪条都是猜")
        cross = core.drop_shadowed_vague({"focus_events": ["超过 5 人出现"],
                                          "mute_events": ["多人出现"]})
        self.assertEqual(core.rule_labels(cross["mute_events"]), ["多人出现"],
                         "客户明确静音了「人多」，跟关注那条带数字的不是同一件事")
        # 对象写法（带 regions 的那一种）也要能摘，否则按检测区域绑定的规则永远留双
        dicts = core.drop_shadowed_vague({"focus_events": [
            {"label": "超过五人出现", "regions": ["门口"]}, "多人出现"], "mute_events": []})
        self.assertEqual(core.rule_labels(dicts["focus_events"]), ["超过五人出现"], dicts)

    def test_a_numbered_rule_from_an_earlier_turn_does_not_shadow_this_sentence(self) -> None:
        """带准数那条若是上一轮立的，就不能顶掉客户这一句新说的「多人」。

        ``merge_draft`` 原地并，旧规则和本轮抽取混在一串里分不出新旧，所以判据要看
        「这句话里出现过哪些写法」：客户先存了「超过五人出现」，今天补一句「人多的时候也提醒」，
        新加那条不能被旧规则吃掉。
        """
        merged = {"focus_events": ["超过五人出现", "多人出现"], "mute_events": []}
        self.assertEqual(core.rule_labels(core.drop_shadowed_vague(merged, ["多人出现"])["focus_events"]),
                         ["超过五人出现", "多人出现"], "本轮只说了「多人」，旧那条不该顶掉它")
        self.assertEqual(core.rule_labels(core.drop_shadowed_vague(merged, [])["focus_events"]),
                         ["超过五人出现", "多人出现"], "本轮一个写法都没出，一条都不该摘")
        self.assertEqual(core.rule_labels(
            core.drop_shadowed_vague(merged, ["超过五人出现", "多人出现"])["focus_events"]),
            ["超过五人出现"], "本轮确实同时说了两条才回到「带准数的优先」")
        self.assertEqual(core.rule_labels(core.drop_shadowed_vague(merged)["focus_events"]),
                         ["超过五人出现"], "不传这一参（形状审计）仍是原来的合并语义")

    def test_drop_vague_counts_keeps_the_others(self) -> None:
        d = core.drop_vague_counts({"focus_events": ["3-5个人", "人员出现"],
                                    "mute_events": ["几个人聚集"]})
        self.assertEqual(d["focus_events"], ["人员出现"])
        self.assertEqual(d["mute_events"], [])

    def test_the_question_offers_free_text_too(self) -> None:
        q = core.ask_question(core.ASK_COUNT, "")
        self.assertIn("按几个算", q)
        self.assertIn("直接回一句", q, "只有按钮没有手工输入，客户心里的数是 8 就没法说")


class CountClarifyApiTest(_AlarmBase):
    async def _ask(self, msg, sid, current=None):
        return self.data(await self.client.post("/api/ai/intent", json={
            "message": msg, "wait_secs": 60, "session_id": sid,
            **({"current": current} if current else {})}))

    async def test_a_range_number_asks_once_with_candidates(self) -> None:
        self.script_chat(_intent_json(focus_events=["3-5个人"], mute_events=[],
                                      time_range={"start": "22:00", "end": "08:00"}))
        d = await self._ask("门口3到5个人就提醒我", "sess-cnt-1")
        self.assertEqual(d.get("status"), "clarify", d)
        opts = (d.get("clarify") or {}).get("options") or []
        self.assertEqual(opts, ["至少 3 个", "至少 5 个"], d)
        self.assertIn("直接回一句", str(d.get("reply") or ""))

    async def test_answering_replaces_the_range_instead_of_adding_a_second_rule(self) -> None:
        """回答之后不能同时留「3-5个人」和「至少5个人」—— 客户改的是同一件事。"""
        self.script_chat(_intent_json(focus_events=["3-5个人"], mute_events=[],
                                      time_range={"start": "22:00", "end": "08:00"}),
                         _intent_json(focus_events=["至少 5 个人"], mute_events=[],
                                      time_range={"start": "22:00", "end": "08:00"}))
        sid = "sess-cnt-2"
        first = await self._ask("门口3到5个人就提醒我", sid)
        self.assertEqual(first.get("status"), "clarify", first)
        second = await self._ask("至少 5 个", sid)
        labels = [i.get("label") if isinstance(i, dict) else i
                  for i in (second.get("config") or {}).get("focus_events") or []]
        self.assertNotIn("3-5个人", labels, f"旧的区间写法没摘掉：{labels}")
        self.assertTrue(any("5" in str(x) for x in labels), f"新阈值没落下来：{labels}")

    async def test_a_scrubbed_label_is_replaced_after_the_answer(self) -> None:
        """模型把「人多」洗成「人员出现」后，答完数量不能同时留两条（12-07 真链路照出的）。

        留着的那条「人员出现」一有人就报，而客户配的是"人多" —— 这一条不是文案问题。
        第二轮的写法照真链路那次回的样子给：模型同时回了带准数的和「多人出现」，
        所以合并之后还要过一道 :func:`drop_shadowed_vague`，否则留双在合并那一环重新长回来。
        """
        self.script_chat(_intent_json(focus_events=["人员出现"], mute_events=[],
                                      time_range={"start": "22:00", "end": "08:00"}),
                         _intent_json(focus_events=["超过五个人出现", "多人出现"], mute_events=[],
                                      time_range={"start": "22:00", "end": "08:00"}))
        sid = "sess-cnt-4"
        first = await self._ask("会议室里人多的时候通知我", sid)
        self.assertEqual(first.get("status"), "clarify", first)
        self.assertIn("按几个算", str(first.get("reply") or ""), first)
        second = await self._ask("超过5个", sid)
        labels = [i.get("label") if isinstance(i, dict) else i
                  for i in (second.get("config") or {}).get("focus_events") or []]
        self.assertNotIn("人员出现", labels, f"被洗干净的那条没摘掉：{labels}")
        self.assertNotIn("多人出现", labels, f"同一件事的模糊那条还留着：{labels}")
        self.assertIn("超过五个人出现", labels, f"回答的阈值没落下来：{labels}")

    async def test_a_concrete_threshold_is_not_asked_about(self) -> None:
        self.script_chat(_intent_json(focus_events=["超过 5 个人"], mute_events=[],
                                      time_range={"start": "22:00", "end": "08:00"}))
        d = await self._ask("门口超过5个人就提醒我", "sess-cnt-3")
        self.assertNotEqual((d.get("clarify") or {}).get("question"),
                            core.ask_question(core.ASK_COUNT, ""),
                            f"给了准数还追问数量：{d}")

    async def test_zero_means_no_buttons_but_the_free_text_way_stays(self) -> None:
        """填 0 只关按钮，不关这一问：这一格是人工覆盖，不是默认值。"""
        await settings.set_many({"ALARM_COUNT_OPTIONS": "0"})
        try:
            self.assertEqual(core.count_options("门口3到5个人"), [])
            self.assertEqual(core.ask_options(core.ASK_COUNT, {}, "门口3到5个人"), [])
            self.assertIn("直接回一句", core.ask_question(core.ASK_COUNT, "", None,
                                                      "门口3到5个人"))
        finally:
            await settings.set_many({"ALARM_COUNT_OPTIONS": ""})

    async def test_the_setting_is_an_override_not_a_default(self) -> None:
        """留空 = 按原话推；填了才用填的那些（12-07 他拍：不再有固定的 3/5/10）。"""
        self.assertEqual(core.count_options("门口3到5个人"), ["至少 3 个", "至少 5 个"])
        await settings.set_many({"ALARM_COUNT_OPTIONS": "8,20"})
        try:
            self.assertEqual(core.count_options("门口3到5个人"), ["至少 8 个", "至少 20 个"])
        finally:
            await settings.set_many({"ALARM_COUNT_OPTIONS": ""})
        self.assertEqual(core.count_options("门口3到5个人"), ["至少 3 个", "至少 5 个"],
                         "删掉覆盖行之后要回到「按原话推」，不是回到一串固定数")


    def test_the_confirm_screen_says_what_the_effective_threshold_is(self) -> None:
        """追问被别的一问顶掉时，确认屏要把「这条实际按几个人算」说出来（12-07 宏视 DEV 的根问题）。

        客户说「人多」，响不响由设置中心那格 ``ALARM_CROWD_MIN`` 决定 —— 那个数他从没见过。
        写法已带准数时一个字不加，否则整屏文案基线会跟着漂。
        """
        vague = {"focus_events": ["多人出现"], "mute_events": [], "region": None, "regions": []}
        note = core.count_default_note(vague)
        self.assertIn("多人出现", note, note)
        self.assertIn(str(core.crowd_min()), note, f"要说的是真生效的那个数：{note}")
        self.assertIn("直接说一句", note, note)
        # 带准数的写法不加这句：确认屏的基线不能因为这一刀变长
        self.assertEqual(core.count_default_note(
            {"focus_events": ["超过五人出现"], "mute_events": [], "region": None,
             "regions": []}), "")
        self.assertIn(core.count_default_note(vague), core.confirm_text(vague))
        # 英文屏要英文那句，不能把中文括弧贴到 en 屏上
        en = core.count_default_note(vague, "en")
        self.assertIn("has no number", en, en)
        self.assertNotIn("按", en, en)

    def test_a_non_people_label_is_not_given_a_threshold_we_do_not_apply(self) -> None:
        """``ALARM_CROWD_MIN`` 只管人群那一条判据，车/动物没有这一格 → 不许说「按 N 辆算」。

        说了就是把我方没实现的闸门写成对客事实（12-07 对上一屏逐格核字段时照出来的）。
        """
        carts = {"focus_events": ["车辆多"], "mute_events": [], "region": None, "regions": []}
        note = core.count_default_note(carts)
        self.assertIn("车辆多", note, note)
        self.assertNotIn(str(core.crowd_min()), note, f"车没有生效阈值，别报那个数：{note}")
        self.assertNotIn("人及以上", note, note)
        self.assertIn("画面", note, "要说清这条实际怎么判")
        self.assertIn("直接说一句", note, "给的出路要和其他那条一致")
        en = core.count_default_note(carts, "en")
        self.assertIn("from the picture", en, en)
        self.assertNotIn("人及以上", en, en)
        # 一句里同时有人的和车的：两条各说各的，人的那条仍带真生效的数
        both = {"focus_events": ["多人出现", "车辆多"], "mute_events": [],
                "region": None, "regions": []}
        n2 = core.count_default_note(both)
        self.assertIn(f"按 {core.crowd_min()} 人及以上算", n2, n2)
        self.assertIn("车辆多", n2)
        self.assertIn("画面", n2, n2)
        # 动物那一族同样不安数字
        pets = core.count_default_note({"focus_events": ["猫狗太多"], "mute_events": [],
                                        "region": None, "regions": []})
        self.assertIn("几只算多", pets, pets)
        self.assertNotIn(str(core.crowd_min()), pets, pets)


class CountQuestionOffApiTest(_AlarmBase):
    async def test_a_displaced_count_question_still_reaches_the_client(self) -> None:
        """一次运行只问一个歧义（11-26 定的），所以区域那一问顶掉数量问时，确认屏必须补那格事实。"""
        self.script_chat(_intent_json(focus_events=["多人出现"], mute_events=[],
                                      region="会议室",
                                      time_range={"start": "22:00", "end": "08:00"}))
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "会议室里人多的时候通知我", "wait_secs": 60,
            "session_id": "sess-cnt-5"}))
        self.assertEqual(d.get("status"), "clarify", d)
        self.assertNotIn("按几个算", str(d.get("reply") or ""),
                         f"这一轮问的是区域，数量那一问被顶掉了才对：{d}")
        # 回答区域之后走到确认屏，那一句「按 N 人及以上算」要在屏上
        d2 = self.data(await self.client.post("/api/ai/intent", json={
            "message": "门口", "wait_secs": 60, "session_id": "sess-cnt-5"}))
        hay = "%s %s" % (d2.get("confirm_text") or "", (d2.get("count_slot") or {}).get("default") or "")
        self.assertIn(str(core.crowd_min()), hay,
                      f"确认屏时间/数量格没说出实际生效的阈值：{d2}")
        labels = [i.get("label") if isinstance(i, dict) else i
                  for i in (d2.get("config") or {}).get("focus_events") or []]
        self.assertIn("多人出现", labels, f"被顶掉那一问不该顺手把客户的规则删了：{labels}")


class CrowdFifthSlotTest(unittest.TestCase):
    """第⑤格「数量阈值」（12-10 他定的交付方式：聚集这类走这一格，不走追问）。

    钉四件事：聚集不再触发那一问（答数量的路径今天实测是坏的，另开一笔修）；
    默认值就是那条一直在生效的闸门；闸门值要**真写进规则**，不能屏上一个数、判定另一个数；
    写法被洗掉之后，这一格还得跨轮留着。
    """

    def test_crowd_no_longer_triggers_the_broken_count_question(self) -> None:
        d = {"focus_events": ["门口人员出现"], "mute_events": []}
        self.assertEqual("", core.ambiguity_kind(d, "门口聚集围观告诉我"),
                         "聚集走第⑤格，不走 ASK_COUNT —— 那条答数路径还是坏的")
        self.assertTrue(core.crowd_like_said("门口聚集围观告诉我"))

    def test_the_default_is_the_gate_that_already_decides_hits(self) -> None:
        slot = core.count_slot({"focus_events": ["人员出现"], "mute_events": []},
                               "门口聚集围观告诉我")
        self.assertEqual(core.crowd_min(), slot["need"])
        self.assertEqual("人", slot["base"], "base 必须是八个类别之一，不能是量词「个」")
        self.assertEqual(["至少 %d 个" % core.crowd_min()], slot["options"])

    def test_the_number_lands_in_the_rule_not_just_on_screen(self) -> None:
        """DEV 要的是「先按 3 个人设置提醒，可以吗」：数得真进规则，复述才念得出。"""
        got = core.apply_crowd_count({"focus_events": ["门口人员出现"], "mute_events": []})
        self.assertEqual([{"label": "门口人员出现",
                           "count": {"mode": "至少", "need": core.crowd_min(), "base": "人"}}],
                         got["focus_events"], got)
        self.assertIn("至少%d人" % core.crowd_min(), core.confirm_text(got, "cn"))

    def test_a_number_the_user_gave_is_not_overwritten(self) -> None:
        d = {"focus_events": [{"label": "人员出现",
                               "count": {"mode": "超过", "need": 5, "base": "人"}}],
             "mute_events": []}
        self.assertEqual(d["focus_events"], core.apply_crowd_count(d)["focus_events"],
                         "客户说了「超过 5 个」就不该被闸门值盖掉")

    def test_a_region_bound_rule_keeps_its_blocks(self) -> None:
        d = {"focus_events": [{"label": "人员出现", "regions": ["店门口"]}], "mute_events": []}
        got = core.apply_crowd_count(d)["focus_events"][0]
        self.assertEqual(["店门口"], got.get("regions"), got)

    def test_the_slot_survives_the_wording_being_rewritten(self) -> None:
        """第二问发回来的是选项文字，聚集那两个字没了 —— 靠 ``crowd_said`` 那一格留着。"""
        d = {"focus_events": ["门口人员出现"], "mute_events": [], "crowd_said": True}
        self.assertIsNotNone(core.count_slot(d, "门口人员出现"))
        self.assertIsNone(core.count_slot({"focus_events": ["人员出现"], "mute_events": []},
                                          "有人出现就提醒我"),
                          "不涉及数量的句子不该多出一格")


class CountAnswerShapeTest(_AlarmBase):
    """答数量那一问回来的**形状**（12-10 他问「这个要追问数量的」时量出来的坏路）。

    旧症状：客户答「超过 5 个」，回包 `config` 里带着 `understood/supported/nearest/gap`
    —— 那是模型的原始输出被当成草稿用了（`merge_draft` 两个参数写反），
    `confirm_text` 同时成 None。屏上看着像"答了但没接住"。
    """

    async def test_the_answer_returns_a_config_not_the_raw_model_output(self) -> None:
        self.script_chat(_intent_json(focus_events=["多人出现"], mute_events=[],
                                      time_range=None))
        first = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "门口人多提醒我"}))
        sid = first["session_id"]
        self.script_chat(_intent_json(focus_events=["人员出现"], mute_events=[],
                                      time_range=None))
        got = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "超过 5 个", "session_id": sid}))
        cfg = got.get("config") or {}
        for internal in ("understood", "supported", "nearest", "gap", "intent_kind"):
            self.assertNotIn(internal, cfg, f"内部键漏进对客 config：{sorted(cfg)}")

    async def test_the_number_lands_on_the_rule(self) -> None:
        self.script_chat(_intent_json(focus_events=["多人出现"], mute_events=[],
                                      time_range=None))
        first = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "门口人多提醒我"}))
        self.script_chat(_intent_json(focus_events=["人员出现"], mute_events=[],
                                      time_range=None))
        got = self.data(await self.client.post(
            "/api/ai/intent", json={"message": "超过 5 个",
                                    "session_id": first["session_id"]}))
        rows = [r for r in (got.get("config") or {}).get("focus_events") or []
                if isinstance(r, dict)]
        self.assertTrue(rows and all((r.get("count") or {}).get("need") == 5 for r in rows),
                        got.get("config"))
        # 下一问该正常推进，而不是停在「答了没接住」那一屏
        self.assertEqual("clarify", got.get("status"), got)


if __name__ == "__main__":
    unittest.main(verbosity=2)
