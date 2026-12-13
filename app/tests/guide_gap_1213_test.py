# -*- coding: utf-8 -*-
"""12-13 补的两处引导缺口（宏视 DEV 期望表里那两族）。

期望表原话：

① 有 10 句的「话术要点」写着「请先框出围栏里的区域，然后说：……」「请您在画面里框出这块区域」——
   以前这一问只在**客户自己说了位置词**时才出现（``ambiguity_kind`` 里那三条区域分支），
   客户没说位置时屏上直接跳去问时段，一句"可以框一块"都没说过。
② 「3-5 个人」那行期望是「是个范围，需要拆成两条规则才准」+
   「出现 3 个人就提醒您、出现 5 个人也提醒您，分开设两条」—— 以前这一屏只问「按几{unit}算」，
   说出了"是个范围"却没给下一步。

口径（他 12-13 定的，两条都受它管）：判「客户说了什么」读**模型答的那一格**，代码只做
值域/出处/长度/几何四类形状校验 —— 所以 ① 的「这条该不该限定在一处」由正文第 10 条
``needs_region`` 答（这里只测清洗与接线，真模型那一步在主会话串行验），**不新增地点词表**；
② 用的是**已经在跑的**那把数字形状尺子（``count_numbers``），只把「5、6 只羊」那种
顿号并排的两个数补进同一条形状，并给时长让路。

不碰真模型：全部用假答案（``_intent_json`` 那种形状）与手搭草稿测纯函数与接线。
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

from common import alarm_core as core  # noqa: E402
from common import alarm_prompts as ap  # noqa: E402

_U_NODE = "understand"


def _draft(**kw) -> dict:
    """一份最小可用的草稿（区域那一问读的就是这几格）。"""
    d = {"scene": "未提及", "focus_events": ["人员出现"], "mute_events": [],
         "region": None, "regions": [], "time_ranges": [], "days": []}
    d.update(kw)
    return d


_BOXES = [{"name": "院子", "bbox": [0.1, 0.1, 0.5, 0.5]},
          {"name": "货架", "bbox": [0.6, 0.2, 0.9, 0.8]}]


class NeedsRegionSignalTest(unittest.TestCase):
    """`needs_region` 那一格的形状闸：只有模型真答 true 才算给了。"""

    def test_only_a_real_boolean_true_counts(self) -> None:
        for raw, want in (({"needs_region": True}, True),
                          ({"needs_region": False}, False),
                          ({}, False),
                          # 字符串不是布尔：``bool("false")`` 为真，这种"看着像没答"的必须当没答
                          ({"needs_region": "true"}, False),
                          ({"needs_region": "false"}, False),
                          ({"needs_region": 1}, False),
                          ({"needs_region": None}, False)):
            with self.subTest(raw=raw):
                ext = {"intent": dict({"subject": "人", "direction": "present"}, **raw)}
                self.assertEqual(core.sanitize_intent(ext)["needs_region"], want)

    def test_region_hint_is_an_internal_key_only(self) -> None:
        """记账不进对客 config、不进提示词（同一份名单剥三次那条老规矩）。"""
        self.assertIn("region_hint", core._PANEL_INTERNAL_KEYS)
        self.assertIn("region_hint", core._PROMPT_HIDDEN_KEYS)
        self.assertIn("place_said", core._PANEL_INTERNAL_KEYS)
        self.assertIn("region_guess", core._PANEL_INTERNAL_KEYS)
        d = _draft(region_hint=True, place_said="院子", region_guess=["院子"])
        self.assertNotIn("region_hint", core.outward_config(d))
        self.assertNotIn("place_said", core.outward_config(d))
        self.assertNotIn("region_guess", core.outward_config(d))
        prompt = core._prompt_draft(d)
        for k in ("region_hint", "place_said", "region_guess"):
            self.assertNotIn(k, prompt)
        self.assertIn("region_hint", core.draft_default(),
                      "默认草稿里没有这一格，合并时就凭空多出一格")


class RegionGuideShapeTest(unittest.TestCase):
    """:func:`region_guide` 的四条判据与让路（纯函数，不打模型）。"""

    def test_two_branches_by_whether_he_drew_a_box(self) -> None:
        self.assertEqual(core.region_guide(_draft(region_hint=True)), "draw")
        self.assertEqual(core.region_guide(_draft(region_hint=True, regions=_BOXES)), "box")

    def test_no_hint_means_no_change_at_all(self) -> None:
        """模型没答那一格 = 今天的行为，一个字都不多问。"""
        self.assertEqual(core.region_guide(_draft()), "")
        self.assertEqual(core.region_guide(_draft(regions=_BOXES)), "")
        self.assertEqual(core.region_guide(_draft(region_hint=False, regions=_BOXES)), "")

    def test_every_yield_rule(self) -> None:
        """他自己说过位置 / 已落到某一块 / 答过那一问 / 这句没带新规则 —— 全都不再劝。"""
        for label, d, text in (
                ("region 已落草稿", _draft(region_hint=True, region="院子"), ""),
                ("位置已对上某一块", _draft(region_hint=True, regions=_BOXES,
                                          region_guess=["院子"]), ""),
                ("模型答过地点", _draft(region_hint=True, place_said="围栏"), ""),
                ("原话里就指了一块", _draft(region_hint=True), "那块有人就提醒"),
                ("答过整张画面都算", _draft(region_hint=True, region_whole_ok=True), ""),
                ("答过我先去圈一块", _draft(region_hint=True, region_draw_first=True), ""),
                ("这句没带进要盯的规则",
                 _draft(region_hint=True, focus_events=[]), "")):
            with self.subTest(case=label):
                self.assertEqual(core.region_guide(d, text), "")


class AmbiguityWiringTest(unittest.TestCase):
    """判据接到「该问哪一句」那一步，且只在 hint 上时才改路由。"""

    def test_routes_to_the_two_region_questions(self) -> None:
        self.assertEqual(core.ambiguity_kind(_draft(region_hint=True)),
                         core.ASK_REGION_WHOLE)
        self.assertEqual(core.ambiguity_kind(_draft(region_hint=True, regions=_BOXES)),
                         core.ASK_REGION)

    def test_without_hint_the_route_is_untouched(self) -> None:
        for d, text, want in ((_draft(), "", ""),
                              (_draft(regions=_BOXES), "", ""),
                              (_draft(region_hint=False, regions=_BOXES), "", "")):
            with self.subTest(draft=sorted(d)):
                self.assertEqual(core.ambiguity_kind(d, text), want)

    def test_count_question_still_follows_after_the_region_one(self) -> None:
        """链式追问要 fall through：劝完框区域，下一轮该问数量还得问得出来。"""
        d = _draft(region_hint=True, focus_events=["3-5个人出现"])
        self.assertEqual(core.ambiguity_kind(d, "出现3-5个人就通知我"), core.ASK_REGION_WHOLE)
        d2 = _draft(region_hint=True, region_whole_ok=True, focus_events=["3-5个人出现"])
        self.assertEqual(core.ambiguity_kind(d2, "出现3-5个人就通知我"), core.ASK_COUNT)


class RegionQuestionWordingTest(unittest.TestCase):
    """两支各自那句问话，以及"没命中判据时逐字不变"。"""

    def test_draw_branch_teaches_how_to_frame(self) -> None:
        q = core.ask_question(core.ASK_REGION_WHOLE, "cn", _draft(region_hint=True), "")
        self.assertIn("框出", q, "没块可指时要教他框")
        self.assertIn("再说一句", q, "框好之后照说一句什么，得写在句子里")
        self.assertIn("不区分区域", q, "不想框的那条出路也要在同一屏")

    def test_box_branch_points_at_his_own_boxes(self) -> None:
        q = core.ask_question(core.ASK_REGION, "cn",
                              _draft(region_hint=True, regions=_BOXES), "")
        self.assertIn("院子", q)
        self.assertIn("货架", q)
        self.assertNotIn("您说的这一块", q, "他没说过位置，不能问「您说的那一块」")
        self.assertNotIn("对不上", q, "也没什么对不上的，这是建议不是没听懂")

    def test_spoken_place_keeps_the_old_sentences_byte_for_byte(self) -> None:
        """他自己说了位置时，问句仍是原来那两份正文（引导那两支不许接管已有那一问）。"""
        whole = core.ask_question(core.ASK_REGION_WHOLE, "cn", _draft(region="院子"), "")
        self.assertEqual(whole, ap.body(ap.FLOW_CONFIG, _U_NODE, core.ASK_REGION_WHOLE))
        blocks = core.ask_question(core.ASK_REGION, "cn",
                                   _draft(region="收银台", regions=_BOXES), "")
        self.assertIn("对不上是哪一块", blocks, "说了位置、对上好几块 → 仍是「是哪一块」那一问")
        self.assertIn("院子", blocks)

    def test_options_and_click_paths_are_reused(self) -> None:
        """候选与点选走现成那条通道（点一次就落草稿，不需要再打模型）。"""
        self.assertEqual(core.ask_options(core.ASK_REGION_WHOLE, _draft(region_hint=True)),
                         [core.NO_REGION, core.GO_DRAW])
        opts = core.ask_options(core.ASK_REGION, _draft(region_hint=True, regions=_BOXES))
        self.assertEqual(opts, ["院子", "货架", core.NO_REGION])
        hit = core.apply_choice(core.ASK_REGION, "院子", _draft(region_hint=True,
                                                               regions=_BOXES))
        self.assertEqual((hit or {}).get("region"), "院子")
        wide = core.apply_choice(core.ASK_REGION_WHOLE, core.NO_REGION,
                                 _draft(region_hint=True))
        self.assertTrue((wide or {}).get("region_whole_ok"))

    def test_en_versions_exist(self) -> None:
        for key in ("ask_region_box_hint", "ask_region_draw_hint", "ask_count_split"):
            row = core.UI_TEXTS[key]
            self.assertTrue(row.get("zh") and row.get("en"), key)
            self.assertNotIn("{", row["zh"].replace("{low}", "").replace("{high}", "")
                             .replace("{unit}", "").replace("{places}", ""), key)


class CountRangePairTest(unittest.TestCase):
    """:func:`count_range_pair`：两头都写了数才是区间，其余一律不拆。"""

    def test_pairs_and_non_pairs(self) -> None:
        for text, want in (("出现3-5个人就通知我", [3, 5]),
                           ("门口3到5辆车", [3, 5]),
                           ("5、6 只羊出现就报", [5, 6]),
                           ("五六只羊出现就报", [5, 6]),
                           # 一个准数：已经有阈值，问「拆两条」是答不上的
                           ("超过5个人就提醒", []),
                           ("至少3个人出现提醒", []),
                           # 三个数并排：不替他挑拆哪两条
                           ("3、4、5个人都算", []),
                           # 跨了两件事：同样不猜
                           ("2-3个人、4-5辆车都算", []),
                           # 时段不是人数（12-07 那批同形的坑）
                           ("有人进店提醒我，8-10不要提醒", []),
                           ("22:00~08:00 以外都提醒", []),
                           # 时长不是个数（「个」后面紧跟「月/年/天」那一族一并让路）
                           ("车停了2、3个月就报", []),
                           ("库存3到5个月的报警提醒我", [])):
            with self.subTest(text=text):
                self.assertEqual(core.count_range_pair(text), want)

    def test_falls_back_to_the_labels_when_no_sentence(self) -> None:
        """答完别的问题回来时 text 已是「全天」，判据要能从草稿那条写法里数出来。"""
        self.assertEqual(core.count_range_pair("", _draft(focus_events=["5-6只羊出现"])), [5, 6])

    def test_the_two_rulers_stay_the_same_shape(self) -> None:
        """判定（``is_vague_count``）与取数（``count_numbers``）必须认同一批句子。

        两份各写一份分隔符表迟早漂出一个洞：问了却没有候选，或没问却摆了按钮。
        """
        for text in ("出现3-5个人就通知我", "门口3到5辆车", "5、6只羊出现就报",
                     "五六个人聚集", "超过5个人", "有人进店，8-10不要提醒",
                     "车停了2、3个月", "库存3到5个月"):
            with self.subTest(text=text):
                self.assertEqual(bool(core.count_numbers(text)), core.is_vague_count(text),
                                 "%s：判定与取数不一致" % text)


class CountSplitQuestionTest(unittest.TestCase):
    """区间那一屏：说清拆成两条，并把当下点得动的那一步留着。"""

    def test_split_sentence_names_both_entries_and_the_next_click(self) -> None:
        q = core.ask_question(core.ASK_COUNT, "cn", _draft(), "出现3-5个人就通知我")
        self.assertIn("拆成两条", q)
        self.assertIn("头一条按 3 个算", q, "两条各按几__算要念全，不是只说「是个范围」")
        self.assertIn("第二条按 5 个算", q)
        self.assertIn("点下面一个", q, "下一步要在这屏点得动")
        self.assertIn("直接回一句", q, "打字那条路不能因为换了问句就消失（12-07 那条口径）")
        # 问句念的数就是下面那排按钮里的数（同一份依据，不另造第三种说法）
        for opt in core.count_options("出现3-5个人就通知我", _draft()):
            self.assertIn(opt.split()[1], q)

    def test_unit_comes_from_the_same_ruler_as_the_old_question(self) -> None:
        """量词仍由 :func:`count_subject` 现算，与「按几__算」那一问同一份依据。

        羊不在那把尺子的词根表里（只有猫/狗/犬/宠物），所以念中性「个」——
        本轮**不为此另立一张表**（他定的口径：不新增词表）。
        """
        q = core.ask_question(core.ASK_COUNT, "cn", _draft(focus_events=["5-6只羊出现"]),
                              "5、6只羊出现就报")
        self.assertIn("5 到 6", q)
        self.assertIn("头一条按 5 ", q)
        self.assertIn("第二条按 6 ", q)

    def test_cars_use_their_own_unit(self) -> None:
        q = core.ask_question(core.ASK_COUNT, "cn", _draft(focus_events=["3-5辆车出现"]),
                              "门口3到5辆车就提醒")
        self.assertIn("头一条按 3 辆算", q)
        self.assertIn("第二条按 5 辆算", q)

    def test_a_single_number_asks_the_old_question_unchanged(self) -> None:
        """没给区间的句子，那一屏逐字仍是改动前那两句之一（引导不能顺手改掉别的屏）。"""
        d = _draft(focus_events=["人员出现"])
        q = core.ask_question(core.ASK_COUNT, "cn", d, "超过5个人提醒我")
        self.assertNotIn("拆成两条", q)
        self.assertIn(q, (core.ui_text("ask_count", "cn", what="人数", unit="个"),
                          core.ui_text("ask_count_manual", "cn", what="人数", unit="个")))

    def test_options_still_offer_the_two_thresholds(self) -> None:
        """候选那两条整句照旧（点选与打字同一条路），拆两条的说法不新造一套按钮。"""
        opts = core.count_options("出现3-5个人就通知我", _draft())
        self.assertEqual(opts, ["至少 3 个", "至少 5 个"])
        self.assertEqual(core.apply_choice(core.ASK_COUNT, "至少 3 个", _draft()) , None,
                         "数量那一问点下去仍交模型落阈值，不在这里猜")


class RegionHintWiringTest(unittest.TestCase):
    """那一格从模型答案到草稿的接线（进程内直调 ``understand``，替身不打模型）。

    纯函数绿不代表这一路跑得通：``labels_added`` 必须在**合并之前**抄过那份名单才数得出
    "这句带进来的新规则"，而 ``region_hint`` 只在 understand 那一步写一次 ——
    挂起回来的那一屏靠缓存的草稿，不重跑这一步（12-13 主会话端到端验）。
    """

    @staticmethod
    def _reply(focus, intent=None, **over) -> str:
        import json
        base = {"understood": True, "supported": True, "unsupported_reason": "",
                "scene": "农场/牧区", "focus_events": list(focus), "mute_events": [],
                "mute_abstract": False, "time_range": None, "region": None, "summary": ""}
        if intent is not None:
            base["intent"] = intent
        base.update(over)
        return json.dumps(base, ensure_ascii=False)

    def _run(self, text, payload, seed=None, v2=False) -> dict:
        import asyncio
        from unittest import mock
        from flows.alarm_config import steps
        ctx = {"text": text, "lang": "", "turn": 1, "tenant_id": None}
        if seed is not None:
            ctx["draft"] = seed

        async def fake(system, user, **kw):
            return payload

        with mock.patch.object(core, "chat_completion", fake), \
                mock.patch.object(core, "intent_v2_on", lambda tenant_id=None: v2):
            out = asyncio.run(steps.understand(ctx))
        self.assertTrue(out.ok, getattr(out, "error", None))
        return (out.data or {}).get("draft") or {}

    def test_the_cell_reaches_the_draft_on_both_switch_states(self) -> None:
        """``ALARM_INTENT_V2`` 开与关都读这一格：引导缺口与那条双跑对拍开关不是一件事。"""
        payload = self._reply(["狗出现"], {"subject": "狗", "direction": "present",
                                          "place": "", "needs_region": True,
                                          "evidence": {"subject": "狗", "direction": "狗"}})
        for v2 in (False, True):
            with self.subTest(intent_v2=v2):
                self.assertTrue(self._run("有狗出现就提醒我", payload, v2=v2)["region_hint"])

    def test_a_rule_that_was_already_there_does_not_re_ask(self) -> None:
        """这句没带进**新**规则（草稿里本来就有那条写法）时不记：客户答完别的问题回来，
        不该被同一句「建议只盯一处」再劝一遍（``labels_added`` 的判据在 steps 那一步）。"""
        payload = self._reply(["狗出现"], {"subject": "狗", "direction": "present",
                                          "needs_region": True})
        seed = _draft(region_hint=False, focus_events=["狗出现"])
        d = self._run("有狗出现就提醒我", payload, seed=seed)
        self.assertFalse(d.get("region_hint"))

    def test_stale_hint_is_cleared_when_the_model_stops_suggesting(self) -> None:
        """模型这句**整格没答**（老覆盖、旧版正文都这样）= 清掉旧账，不是留着继续劝。"""
        d = self._run("有人进店提醒我", self._reply(["人员进店"]),
                      seed=_draft(region_hint=True, focus_events=["人员出现"]))
        self.assertFalse(d.get("region_hint"))

    def test_place_answered_by_the_model_is_remembered(self) -> None:
        """模型答出的地点记一笔（措辞要分得清「他说了一块对不上」与「他一个地点没说」）。"""
        payload = self._reply(["牛出现"], {"subject": "牛", "direction": "present",
                                          "place": "围栏",
                                          "evidence": {"subject": "牛", "direction": "牛",
                                                       "place": "围栏"}})
        self.assertEqual(self._run("牛走出围栏提醒我", payload, v2=True).get("place_said"), "围栏")


if __name__ == "__main__":
    unittest.main()