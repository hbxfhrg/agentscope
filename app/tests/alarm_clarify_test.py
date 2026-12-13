# -*- coding: utf-8 -*-
"""配置侧歧义追问（WBS B11/B3）：三类判据、候选来源、点选与自由回答两条路。

跑法::

    python app/tests/alarm_clarify_test.py

改造前只有时间一处会挂起追问，事件一个都没落到就直接判「不支持 + 请重新描述」，场景和
区域则完全没人管（文档 3.3.2.2 C 类要求的是追问或推荐修改）。这里盯四件事：

1. **判据**：三类歧义各自的触发/不触发边界，尤其是「没提区域」和「区域对不上」是两件事，
   ``mute_abstract`` 那种「勿扰是环境类」不算没配好。
2. **候选来自清单**：问话里的取值范围和候选按钮都是设置中心那几份清单现出的，宏视改了
   清单，这两处同一步跟着变 —— 这是「文案走提示词/清单而不是散文」的可验部分。
3. **点选不花钱**：候选是清单原词，程序照同名落草稿；只有自由文本才回模型那一条路。
   命中判据是**一模一样**，不做包含匹配（猜错的代价是配成另一个事件，而确认文案看着合理）。
4. **一轮封顶**：一次运行最多问一个问题，答完不再问第二个 —— 挂起回来的只有一个字符串，
   没有地方记「刚问过哪类」，重算判据得到的是同一类，所以也不存在问回同一条的死循环。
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

from common import alarm_core as ac            # noqa: E402
from common import alarm_prompts as ap         # noqa: E402
from common import flow_params as fpr          # noqa: E402
from common import prompt_overrides as po      # noqa: E402
from flows.alarm_config import prompt_parts as cmod   # noqa: E402
from flows.alarm_config import steps as st           # noqa: E402

EVENTS, REGION = ac.ASK_EVENTS, ac.ASK_REGION
REGION_MULTI = ac.ASK_REGION_MULTI
# 12-08：这台设备一块都没圈时不再是那句「认得出的位置有…」，改问「按整张画面算可以吗」
REGION_WHOLE = ac.ASK_REGION_WHOLE
# 12-09：我方替他起的写法（转写来的那条）先问他「这条按哪个说法设」，再问别的
LABEL = ac.ASK_LABEL


def draft(**over) -> dict:
    base = {"scene": "商铺/门店", "focus_events": ["人员进入"], "mute_events": [],
            "mute_abstract": False, "time_range": {"start": "22:00", "end": "08:00"},
            "region": None}
    base.update(over)
    return base


class _Clean(unittest.TestCase):
    """覆盖表和参数表都清空：这三格的话术只该由代码默认 + 当次写进去的那几行决定。"""

    def setUp(self):
        self._po = dict(po._vals)
        self._fpr = dict(fpr._rows)
        po._vals.clear()
        fpr._rows.clear()

        def restore():
            po._vals.clear()
            po._vals.update(self._po)
            fpr._rows.clear()
            fpr._rows.update(self._fpr)
            fpr._bump()

        self.addCleanup(restore)


# ---------------------------------------------------------------------------
# 1. 判据
# ---------------------------------------------------------------------------

class KindTest(_Clean):
    def test_empty_events_is_the_first_question(self):
        """三个清单都没落上：这既是歧义，也是原来的死路，所以排第一。"""
        self.assertEqual(ac.ambiguity_kind(draft(focus_events=[], mute_events=[])), EVENTS)

    def test_abstract_mute_alone_is_not_an_ambiguity(self):
        """「起雾之类的环境干扰不提醒」是完整需求，不是「没选事件」。"""
        self.assertEqual(ac.ambiguity_kind(
            draft(focus_events=[], mute_events=[], mute_abstract=True)), "")

    def test_mute_only_is_a_complete_requirement(self):
        self.assertEqual(ac.ambiguity_kind(draft(focus_events=[], mute_events=["宠物出现"])), "")

    def test_scene_is_no_longer_asked(self):
        """11-26 撤掉场景那一问：没说场景不再是一轮追问，事件没落时才问事件。

        出处是宏视自己那份 237 条语料：提到「场景」的只有 3 条，且那 3 条要的都是
        「直接设 + 回显确认」，没有一条要求先问清场景。
        """
        self.assertEqual(ac.ambiguity_kind(draft(scene="未提及")), "")
        self.assertEqual(ac.ambiguity_kind(draft(scene="未提及", focus_events=[])), EVENTS)

    def test_no_region_is_fine_but_an_unmatched_one_is_not(self):
        """没提区域是合法选择（整个画面都管）；提了但对不上位置词才该问。"""
        self.assertEqual(ac.ambiguity_kind(draft(region=None)), "")
        self.assertEqual(ac.ambiguity_kind(draft(region="院子东侧")), "")
        self.assertEqual(ac.ambiguity_kind(draft(region="那块地方")), REGION_WHOLE)

    def test_drawn_boxes_are_not_an_unmatched_region(self) -> None:
        """客户刚圈好的那几块，不该反过来变成一句「你说的是哪块」。

        11-26 走查撞出来的：界面把勾选的块名 join 成 ``region`` 一起发过来
        （「机动车道、店前人行道」），这些名字不在场景位置词表里，于是区域那一问被触发 ——
        画面上的框本身就是答案。混进别的说法（「机动车道和院子里」）仍然照问。
        """
        boxes = [{"name": "机动车道", "bbox": [0, 0.08, 0.99, 0.35]},
                 {"name": "店前人行道", "bbox": [0, 0.72, 0.75, 0.95]}]
        self.assertEqual(ac.ambiguity_kind(draft(region="机动车道、店前人行道", regions=boxes)), "")
        # 「院子里」本来就在位置词表里，所以那句不算对不上；真正该问的是既不在表里、
        # 也不是已圈块名的那种说法
        self.assertEqual(ac.ambiguity_kind(draft(region="机动车道和那块空地", regions=boxes)), REGION)
        self.assertEqual(ac.ambiguity_kind(draft(region="机动车道")), REGION_WHOLE, "没圈框时问的是「按整张画面算吗」")

    def test_the_drawn_blocks_are_part_of_the_ruler(self) -> None:
        """客户自己圈的块名，也算「画面里认得出的位置」。

        11-26 现场那句「这区间完全认不出来吗？」：他圈了「广场步行通道」，说
        「步行通道有人提醒我」，系统回「你说的这块区域暂时对不上画面里认得出的位置」——
        认不认得只比了场景清单拆出来的位置词，没比用户画的那几块。
        """
        boxes = [{"name": "广场步行通道", "bbox": [0.01, 0.24, 0.35, 0.42]},
                 {"name": "店门口桌椅区", "bbox": [0.36, 0.05, 0.76, 0.23]}]
        for said in ("步行通道", "广场步行通道", "店门口桌椅区、广场步行通道"):
            self.assertEqual(ac.ambiguity_kind(draft(region=said, regions=boxes)), "", said)
        # 认得出就换成那一块的原名：这一句要原样附加给视觉模型，也得和回包里的
        # regions[].name、界面上那个框是同一个字符串
        self.assertEqual(ac.merge_draft(draft(regions=boxes), {"region": "步行通道"})["region"],
                         "广场步行通道")

    def test_nothing_is_recognised_out_of_thin_air(self) -> None:
        """没圈块时不凭空认；一个字都不挨着的说法照旧问；认得出就不算歧义。"""
        boxes = [{"name": "广场步行通道", "bbox": [0.01, 0.24, 0.35, 0.42]}]
        self.assertEqual(ac.ambiguity_kind(draft(region="步行通道", regions=[])), REGION_WHOLE)
        self.assertEqual(ac.ambiguity_kind(draft(region="那块空地", regions=boxes)), REGION)
        self.assertEqual(ac.ambiguity_kind(draft(region="通道", regions=boxes)), "",
                         "两个字的重合算同一条通道：宁可认下来，也别把客户刚画的东西说成不认识")
        self.assertEqual(ac.ambiguity_kind(draft(region="院子", regions=boxes)), "",
                         "清单里的位置词仍然认得，这条口径没被换掉")

    def test_loose_saying_needs_no_full_name(self) -> None:
        """不用把全名说全：指示词剥掉之后互为子串就算同一个地方。

        他的判据是「本身区域就只有这么点，为啥还要求客户说全；说不清是弱智」。
        界面上那个框本来就标着名字，客户指它说的是「那条通道」，不是「广场步行通道」。
        """
        boxes = [{"name": "广场步行通道", "bbox": [0.01, 0.24, 0.35, 0.42]},
                 {"name": "店门口桌椅区", "bbox": [0.36, 0.05, 0.76, 0.23]}]
        for said in ("那条通道", "这块通道", "通道", "广场步行"):
            self.assertEqual(ac.ambiguity_kind(draft(region=said, regions=boxes)), "", said)
        # 剥完什么都不剩、或谁也不挨着的，仍然当没认出来
        self.assertEqual(ac.ambiguity_kind(draft(region="那块空地", regions=boxes)), REGION)
        self.assertEqual(ac.ambiguity_kind(draft(region="电梯厅", regions=boxes)), REGION)

    def test_two_blocks_hit_by_one_saying_asks_which_one(self) -> None:
        """撞了两块不是认不出，是认得出好几个 —— 问一句「你指哪一块」，摆的候选只有那两块。"""
        boxes = [{"name": "广场步行通道", "bbox": [0.01, 0.24, 0.35, 0.42]},
                 {"name": "货运通道", "bbox": [0.5, 0.5, 0.9, 0.9]}]
        d = draft(region="通道", regions=boxes)
        self.assertEqual(ac.ambiguity_kind(d), REGION_MULTI)
        opts = ac.ask_options(REGION_MULTI, d)
        self.assertEqual(opts, ["广场步行通道", "货运通道", ac.NO_REGION], opts)
        # 问话里摆的也必须是这两块，不是整个清单
        q = ac.ask_question(REGION_MULTI, "cn", d)
        self.assertIn("广场步行通道、货运通道", q)
        self.assertNotIn("停车场", q, "把整个清单重念一遍等于没听客户说话")
        # 点其中一块就落得下去，落完这一问就不再问
        hit = ac.apply_choice(REGION_MULTI, "货运通道", d)
        self.assertIsNotNone(hit)
        self.assertEqual(hit["region"], "货运通道")
        self.assertEqual(ac.ambiguity_kind(hit), "")

    def test_the_region_candidates_lead_with_the_drawn_blocks(self) -> None:
        """候选项里客户自己圈的块排最前，点它要落得下去。"""
        boxes = [{"name": "广场步行通道", "bbox": [0.01, 0.24, 0.35, 0.42]}]
        opts = ac.ask_options(REGION, draft(region="那块空地", regions=boxes))
        self.assertEqual(opts[0], "广场步行通道", opts)
        self.assertEqual(opts[-1], ac.NO_REGION)
        hit = ac.apply_choice(REGION, "广场步行通道", draft(region="那块空地", regions=boxes))
        self.assertIsNotNone(hit, "候选里有、点了却落不进去 = 这一格是装饰品")
        self.assertEqual(hit["region"], "广场步行通道")

    def test_a_block_name_is_never_mangled_by_the_filler_strip(self) -> None:
        """客户原话报自己圈的那块，永远要认得 —— 剥指示词只许剥首尾。

        11-26 现场：圈好的块叫「室内走廊」，说「室内走廊」被整串替换剥成「室走廊」，
        谁也不挨着谁，于是反问一句「你说的是哪一块」。这张表里有「内」「里」「面」「边」
        这些单字，中间一替换就把名字改坏了。
        """
        boxes = [{"name": "室内走廊", "bbox": [0.3, 0.1, 0.5, 0.9]},
                 {"name": "客厅沙发区", "bbox": [0.01, 0.24, 0.35, 0.42]}]
        for said in ("室内走廊", "走廊", "那条走廊", "走廊那里"):
            self.assertTrue(ac.region_known(said, draft(regions=boxes)), said)
            self.assertEqual(ac.match_region_name(said, draft(regions=boxes)), "室内走廊", said)

    def test_a_time_word_glued_onto_the_place_still_lands(self) -> None:
        """模型把时间词一起塞进 region 时，退一步找最长那一截，不反问客户。

        「当走廊晚上有人经过时提醒我」这句，region 回来是「走廊晚上」这种夹了时间的串；
        整串比块名谁也不含谁。这里不建时间词表（那是把宏视刚撤掉的码表捡回来），
        只按块名本身找最长交集。
        """
        boxes = [{"name": "室内走廊", "bbox": [0.3, 0.1, 0.5, 0.9]}]
        for said in ("走廊晚上", "晚上走廊", "当走廊晚上"):
            d = draft(region=said, regions=boxes, focus_events=["人员出现"])
            self.assertEqual(ac.ambiguity_kind(d), "", said)
            self.assertEqual(ac.match_region_name(said, d), "室内走廊", said)

    def test_a_saying_that_reaches_two_places_still_asks(self) -> None:
        """两截说法里有一截谁也不是，还是得问 —— 认下来就是替客户把地方换了。"""
        boxes = [{"name": "客厅沙发区", "bbox": [0.01, 0.24, 0.35, 0.42]}]
        self.assertEqual(ac.ambiguity_kind(draft(region="沙发区和那块空地", regions=boxes,
                                                 focus_events=["人员出现"])), REGION)

    def test_a_drawn_block_list_is_asked_about_not_the_scene_places(self) -> None:
        """圈过块之后，这一问只能在「你圈的这几块」里问 —— 问话、候选、点选落库是同一份东西。

        11-26 他指出的那条：客户刚圈完 7 块，说「阳台」对不上，系统回的是
        「认得出的位置有：商铺、门店、门口…」——那是在告诉客户「没找到」，不是确认。
        """
        boxes = [{"name": "室内走廊", "bbox": [0.3, 0.1, 0.5, 0.9]},
                 {"name": "客厅沙发区", "bbox": [0.01, 0.24, 0.35, 0.42]}]
        d = draft(region="阳台", regions=boxes, focus_events=["人员出现"])
        q = ac.ask_question(REGION, "cn", d)
        self.assertIn("室内走廊、客厅沙发区", q)
        self.assertIn("点一下", q)
        self.assertNotIn("认得出的位置有", q, "这句是在说没找到，不是在确认")
        self.assertNotIn("门口", q, "清单里的位置词不该出现在这一问里")
        opts = ac.ask_options(REGION, d)
        self.assertEqual(opts, ["室内走廊", "客厅沙发区", ac.NO_REGION], opts)
        # 问话摆的每一条都点得下去
        for o in opts:
            self.assertIsNotNone(ac.apply_choice(REGION, o, d), o)
        # 没圈块时不再念那份画不出来的清单（12-08 他拍的）：改问「按整张画面都算可以吗」，
        # 能点的只有两条 —— 可以（整张画面）/ 我先去圈一块
        self.assertEqual(ac.ambiguity_kind(draft(region="阳台", focus_events=["人员出现"])),
                         REGION_WHOLE)
        whole = draft(region="阳台", focus_events=["人员出现"])
        q2 = ac.ask_question(REGION_WHOLE, "cn", whole)
        self.assertIn("整张画面都算", q2)
        self.assertNotIn("认得出的位置有", q2, "这台连一块都没圈，念清单等于让他对着名单找")
        opts2 = ac.ask_options(REGION_WHOLE, whole)
        self.assertEqual(opts2, [ac.NO_REGION, ac.GO_DRAW], opts2)
        for o in opts2:
            self.assertIsNotNone(ac.apply_choice(REGION_WHOLE, o, whole), o)
        # 点了「整张画面都算」：这一格落全局 + 记一次账，同一会话不再问第二遍
        ok = ac.apply_choice(REGION_WHOLE, ac.NO_REGION, whole)
        self.assertIsNone(ok["region"], ok)
        self.assertTrue(ok["region_whole_ok"], ok)
        self.assertEqual(ac.ambiguity_kind(ok), "", "答过一次还问第二遍就是绕人")
        # 点了「我先去圈一块」：只记这一格，等 steps 那一层把这一轮空着退回去
        draw = ac.apply_choice(REGION_WHOLE, ac.GO_DRAW, whole)
        self.assertTrue(draw["region_draw_first"], draw)
        self.assertFalse(draw.get("region_whole_ok"), draw)
        # 英文屏这两条候选也得有显示名，否则选项里夹一条中文（11-19 公网复验撞过的）
        self.assertNotIn("我先在画面上圈一块",
                         ac.display_of(ac.GO_DRAW, "en"), ac.display_of(ac.GO_DRAW, "en"))

    def test_the_model_picks_the_block_and_code_validates_it(self) -> None:
        """挑块交给模型，代码只验「这块真存在吗」。

        客户的花样是开放集合，代码的子串规则只能覆盖我们想到的那些说法；
        但模型造出来的名字一律不认 —— 落进草稿的必须是客户自己圈的那一块的原名，
        因为几何、回包里的 ``regions[].name``、附加给视觉模型的那句提示靠同一个字符串对上。
        """
        boxes = [{"name": "室内走廊", "bbox": [0.3, 0.1, 0.5, 0.9]},
                 {"name": "客厅沙发区", "bbox": [0.01, 0.24, 0.35, 0.42]}]
        base = draft(regions=boxes)
        d = ac.merge_draft(base, {"region": "靠窗那条走道", "region_choice": ["室内走廊"]})
        self.assertEqual(d["region"], "室内走廊")
        self.assertEqual(ac.ambiguity_kind(dict(d, focus_events=["人员出现"])), "")
        # 造出来的名字不认：退回原话那条路，认不出就还是问一句
        d2 = ac.merge_draft(base, {"region": "阳台", "region_choice": ["阳台"]})
        self.assertEqual(d2["region"], "阳台")
        self.assertEqual(ac.ambiguity_kind(dict(d2, focus_events=["人员出现"])), REGION)
        # 说到两块就落两块，不再反问「是哪一块」
        d3 = ac.merge_draft(base, {"region": "沙发和走道都要", "region_choice": ["客厅沙发区", "室内走廊"]})
        self.assertEqual(d3["region"], "客厅沙发区、室内走廊")
        self.assertEqual(ac.ambiguity_kind(dict(d3, focus_events=["人员出现"])), "")

    def test_the_pick_only_appears_when_blocks_are_drawn(self) -> None:
        """没圈块时正文一个字节都不多：这一格是随圈随到的，不是常驻提示词。"""
        plain = ac._intent_system(ac.draft_default(), None)
        self.assertNotIn("region_choice", plain)
        # 判据取那段名单独有的半句：5a 正文里也提「客户在这张画面上圈好的块」那份名单，
        # 但没圈块时那份名单本身不注入
        self.assertNotIn("只能从这几块里选", plain)
        boxes = [{"name": "室内走廊", "bbox": [0.3, 0.1, 0.5, 0.9]}]
        with_boxes = ac._intent_system(ac.merge_draft(ac.draft_default(), {"regions": boxes}), None)
        self.assertIn('"region_choice": []', with_boxes)
        self.assertIn("室内走廊", with_boxes)
        self.assertLess(len(with_boxes) - len(plain), 220, "几块名字不该把正文撑大")

    def test_a_finished_draft_asks_nothing(self):
        self.assertEqual(ac.ambiguity_kind(draft()), "")


# ---------------------------------------------------------------------------
# 2. 候选与问话都来自清单
# ---------------------------------------------------------------------------

class CandidatesTest(_Clean):
    def test_event_options_are_the_list_plus_a_recommendation_head(self):
        opts = ac.ask_options(EVENTS, draft(focus_events=[]))
        self.assertEqual(opts[0], ac._recommend_option("商铺/门店"))
        self.assertEqual(opts[1:], ac.supported_events())
        # 场景没有推荐模板时不该硬编一条推荐出来
        self.assertEqual(ac.ask_options(EVENTS, draft(focus_events=[], scene="鱼塘")),
                         ac.supported_events())

    def test_a_time_only_sentence_gets_a_default_to_nod_at(self) -> None:
        """只说了时段的（「工作日早上」）：给一条默认再征询一句，而不是从头问"要盯什么"。

        宏视 DEV 那一格对这类句子写的就是这一式（「先按照“人员在工作日早上出现”进行设置，
        可以吗？」）。判据挂在**原话那两格**（``time_said`` / ``region``）上：预填或代称展开
        出来的窗、客户自己圈的块都不算 —— 那两类屏上另有各自的那一问，抢过来会把它们盖掉。
        """
        # 12-14 改（待拍）：默认那条**只能来自模型对这句的联想**。上一式（凭空兜「人员出现」）
        # 与现场那句「不默认填兜底事件（如『车辆出现』）」直接冲突，按新的这条走：
        # 没联想 →  Plainly 问「说一下要盯什么」+ 摆那份清单让他点；有联想 → 仍按 12-12 那一式
        q = ac.ask_question(EVENTS, "", draft(focus_events=[], time_said=True), "工作日早上")
        self.assertIn("说一下要盯什么", q)
        self.assertNotIn("给您设上", q, "没联想时不许兜一条凭空的对象")
        _o = ac.ask_options(EVENTS, draft(focus_events=[], time_said=True), "工作日早上")
        self.assertNotEqual(_o, ["人员出现"], "不再是那一条凭空兜的默认")
        self.assertGreaterEqual(len(_o), len(ac.supported_events()),
                                "候选回落到那份清单（客户点一下就能把对象补上）")
        for w in ("人员进入", "车辆出现", "包裹出现"):
            self.assertIn(w, _o)
        # 有联想时 12-12 那一式原样还在（这一条性质没被这次改动抹掉）
        nod = draft(focus_events=[], time_said=True, slot_choices=["人员出现"])
        self.assertIn("先按「人员出现」给您设上，可以吗",
                      ac.ask_question(EVENTS, "", nod, "工作日早上"))
        self.assertEqual(ac.ask_options(EVENTS, nod, "工作日早上"), ["人员出现"])
        # 只圈过块、这句没说位置 → 照旧问清单（那一屏不是这一档）
        self.assertEqual(ac.ask_options(EVENTS, draft(focus_events=[])),
                         ac.ask_options(EVENTS, draft(focus_events=[], days=["周一"])))
        # 对象已经有值就不该再给默认
        self.assertFalse(ac._only_when_or_area_said(draft(time_said=True,
                                                          focus_events=["人员进入"])))

    def test_region_options_are_place_words_without_non_places(self):
        opts = ac.ask_options(REGION, draft(region="那块地方"))
        self.assertIn("门口", opts)
        self.assertNotIn("家庭", opts)      # 「家庭」是谁的家，不是画面里哪一块
        self.assertEqual(opts[-1], ac.NO_REGION)

    def test_questions_carry_the_list_in_their_own_text(self):
        """问话里就写着可选值：APP 只渲染文本、不给按钮时，用户也看得见能答什么。"""
        for kind, word in ((EVENTS, "人员进入"), (REGION, "门口")):
            self.assertIn(word, ac.ask_question(kind), kind)
            self.assertNotIn("{", ac.ask_question(kind), kind)

    def test_a_changed_list_moves_both_question_and_options(self):
        """宏视改清单（设置中心那格）之后，问话和按钮同一步变，没有第二份写死的清单。"""
        with mock.patch.object(ac, "supported_events",
                               lambda: ["人员进入", "快递送达"]), \
                mock.patch.object(ac, "supported_scenes",
                                  lambda: ["商铺/门店"], create=True):
            self.assertIn("快递送达", ac.ask_question(EVENTS))
            self.assertEqual(ac.ask_options(EVENTS, draft(focus_events=[]))[-1], "快递送达")
            self.assertIn("快递送达", ac.ask_options(EVENTS, draft(focus_events=[])))


# ---------------------------------------------------------------------------
# 3. 点选：照同名落草稿，不打模型
# ---------------------------------------------------------------------------

class ChoiceTest(_Clean):
    def test_an_event_choice_appends_only_that_field(self):
        got = ac.apply_choice(EVENTS, "宠物出现", draft(focus_events=[]))
        self.assertEqual(got["focus_events"], ["宠物出现"])
        self.assertEqual(got["scene"], "商铺/门店")            # 别的键一个没动
        self.assertEqual(got["time_range"], {"start": "22:00", "end": "08:00"})

    def test_the_recommendation_choice_fills_scene_and_both_lists(self):
        rec = ac.RECOMMEND_TABLE["家庭"]
        got = ac.apply_choice(EVENTS, ac._recommend_option("家庭"),
                              draft(focus_events=[], scene="未提及"))
        self.assertEqual(got["scene"], "家庭")
        self.assertEqual(got["focus_events"], rec["focus_events"])
        self.assertEqual(got["mute_events"], rec["mute_events"])

    def test_a_near_miss_is_not_a_choice(self):
        """只做全等匹配：「宠物」像「宠物出现」，但猜错就是配成另一件事。"""
        for answer in ("宠物", "人员进入、宠物出现", "  ", "商铺/门店"):
            self.assertIsNone(ac.apply_choice(EVENTS, answer, draft(focus_events=[])),
                              answer)

    def test_declining_is_a_legal_answer(self):
        got = ac.apply_choice(REGION, ac.NO_REGION, draft(region="那块地方"))
        self.assertIsNone(got["region"])

    def test_choices_never_mutate_the_incoming_draft(self):
        """草稿来自 understand 的步骤缓存，改它就是改缓存 —— 下一次重跑会看到脏值。"""
        original = draft(focus_events=[])
        ac.apply_choice(EVENTS, "宠物出现", original)
        self.assertEqual(original["focus_events"], [])

    def test_an_unknown_kind_is_a_programmer_error(self):
        with self.assertRaises(KeyError):
            ac.ask_options("ask_whatever", draft())


# ---------------------------------------------------------------------------
# 4. 那三句话本身在编排台上，不在代码散文里
# ---------------------------------------------------------------------------

class WordingOnTheConsoleTest(_Clean):
    def test_the_two_questions_are_parts_of_the_understand_node(self):
        rows = {r["key"]: r for r in cmod.parts_of("understand") if not r["runtime"]}
        self.assertNotIn("ask_scene", rows,
                         "场景那一问已撤：这一格再留在编排台上就是一份没人读的文字")
        for kind in (EVENTS, REGION):
            self.assertIn(kind, rows, kind)
            sp = ap.spec_of(ap.FLOW_CONFIG, ap.NODE_UNDERSTAND, kind)
            self.assertIs(rows[kind]["default"], sp["default"], kind)
            self.assertEqual(rows[kind]["effective"], sp["default"], kind)
            self.assertEqual(rows[kind]["slots"], list(sp["placeholders"]), kind)

    def test_an_override_is_read_next_time_without_a_restart(self):
        ac.ask_question(EVENTS)                     # 先把 5 秒缓存坐实成默认
        po._vals[(ap.FLOW_CONFIG, ap.NODE_UNDERSTAND, EVENTS)] = "要盯哪一类？可选：{events}"
        self.assertEqual(ac.ask_question(EVENTS), "要盯哪一类？可选：" + "、".join(
            ac.supported_events()))

    def test_dropping_the_slot_is_refused(self):
        """删掉 {events} 等于这句从此不再跟着清单走 —— 和正文其余槽位同一口径。"""
        with self.assertRaises(po.PromptConfigError) as ctx:
            cmod.validate("understand", EVENTS, "要盯哪一类？可选：人员进入、车辆出现")
        self.assertIn("events", str(ctx.exception))

    def test_a_legal_review_request_is_refused_before_any_model_call(self):
        """12-09 UAT N-019：与"设值守规则"无关的法律审查请求，直接拒，一次模型都不打。

        原来同族两句落两个屏（「是否符合隐私法规」被拒、「按消防法规看下这张图」被当成
        问我们看不看得清去答能力），客户摸不到边界。他 12-09 的话：「他是把你当问答工具来了，
        都和设置的目的不相关了，那就该拒绝」—— 话术用宏视在那一行里写好的那一句。
        """
        calls: list[int] = []

        async def fake(*a, **k):
            calls.append(1)
            return {"understood": True, "supported": True, "focus_events": ["人员出现"]}

        for text in ("这张报警图片是否符合隐私法规", "按消防法规看下这张图有没有问题",
                     "这个报警图片有没有违反消防法"):
            with self.subTest(text=text), mock.patch.object(ac, "extract_intent", fake):
                got = asyncio.run(st.understand({"text": text, "lang": "cn"}))
            self.assertFalse(got.ok, text)
            self.assertIn("NOT_SUPPORTED", got.error or "")
            self.assertIn("暂不支持直接按照地区的法律法规", got.error or "",
                          f"没用他们给的那句拒绝话术：{got.error}")
        self.assertEqual(calls, [], "这类句子在门口就该拒，不该先烧一次抽取")

    def test_the_legal_ruler_does_not_eat_a_normal_rule(self):
        """误伤面：「违法」不进名单，且**带通知动词的句子不算审查请求**。

        「有人违反消防法停车提醒我」里也有「违反…法」，但客户是在设一条要提醒他的规则；
        把这种句子拒掉，就是拿一条对客口径砸了另一条本来能设的需求。
        """
        self.assertEqual(ac.legal_review_said("门口有人违法停车提醒我"), "")
        self.assertEqual(ac.legal_review_said("有人违规占道提醒我"), "")
        self.assertEqual(ac.legal_review_said("有人违反消防法停车提醒我"), "")
        self.assertEqual(ac.legal_review_said("有人进店就提醒我"), "")
        self.assertEqual(ac.legal_review_said("这张图合不合规"), "合规")
        # 台上量到的漏网形（上一版抓不到，这句会一路走到时段那一问）
        self.assertEqual(ac.legal_review_said("这个报警图片有没有违反消防法"),
                         "有没有违反消防法")

    def test_an_empty_question_means_no_asking(self):
        """业务把这一格清空白是一次合法表态：这一类歧义不再追问，按原话往下走。"""
        po._vals[(ap.FLOW_CONFIG, ap.NODE_UNDERSTAND, EVENTS)] = ""
        self.assertEqual(ac.ask_question(EVENTS), "")


class DeadEndSentencesTest(_Clean):
    """两条兜底话术：模型没给理由时说什么、追问完还是空时说什么 —— 都得带清单。"""

    def test_unsupported_fallback_names_the_unsupported_list(self):
        got = ac.unsupported_text({"unsupported_reason": ""})
        # 11-23 下午的口径：先说对象认得出、只有判断方式做不到，再给一条能设的说法
        self.assertIn("对象或状态我们能认出来", got)
        self.assertIn("就能设上", got)
        self.assertNotIn("当前暂不支持该需求", got)
        for note in ac.unsupported_notes()[:2]:
            self.assertIn(note, got)

    def test_a_model_given_reason_is_passed_through_untouched(self):
        """模型给的那句才是针对这句需求的解释，程序不该拿清单覆盖它。"""
        self.assertEqual(
            ac.unsupported_text({"unsupported_reason": "徘徊是连续行为，暂不支持"}),
            "徘徊是连续行为，暂不支持")

    def test_the_no_event_dead_end_gives_an_action_not_the_list(self):
        """12-09 他把这个出口也点了：兜底那句不许念那 7 格清单（开屏不摆预设清单是同一口径）。

        钉的是性质：说清这句没落到事件上，并给一个当下做得动的动作（直接说要盯什么）。
        """
        got = ac.no_event_text()
        self.assertIn("说一下要盯什么", got)
        for word in ac.supported_events():
            self.assertNotIn(word, got, f"清单里那个「{word}」不该被念出来")

    def test_the_voice_artifact_is_stripped_not_refused(self):
        """A3（DEV N-083）：语音转写留下的「按住说」要剥掉照设，不是回一句"不支持语音"。

        他 App 就是按住说话，转成文字才发给我们 —— 需求内容已经完整，拒他等于替他自己的
        入口报错。只认**句首**：正常句子里出现这三个字不动它。
        """
        self.assertEqual(("门口有人就提醒我", "按住说"), ac.voice_residue("按住说「门口有人就提醒我"))
        self.assertEqual(("有人进店提醒我", "按住说话"), ac.voice_residue("按住说话：有人进店提醒我"))
        self.assertEqual(("车库门被打开报警", "语音输入"), ac.voice_residue("语音输入 车库门被打开报警"))
        for keep in ("门口有人就提醒我", "让人按住说三遍才肯走", "有人按住电梯不放行提醒我", "按住说"):
            self.assertEqual((keep, ""), ac.voice_residue(keep), keep)
        # 剥完要说一句（不说客户对不上：他打的是整串，看到的规则只有后半句）
        self.assertIn("按住说", ac.ui_text("voice_stripped", "cn", said="按住说"))

    def test_the_cycle_schedule_is_named_on_the_ask_screen_too(self):
        """A2：只说「隔周一次」这类周期、没说要盯什么时，那一屏两句都要给。

        12-12 现跑照出来的：光问"要盯什么"，客户会以为自己那句被漏听了 ——
        周期调度设不了这一层得当场说破（与确认屏那句走的是同一件事、不同出口）。
        """
        got = ac.no_event_text("隔周一次")
        self.assertIn("按周期轮着来设不了", got, got)
        self.assertIn("隔周一次", got, "念的是客户自己那几个字")
        self.assertIn("说一下要盯什么", got, "原来那句出路不能被挤掉")
        self.assertNotIn("按周期", ac.no_event_text("有人在结账"), "没说周期的句子一个字都不许多")
        self.assertIn("every day or chosen weekdays", ac.no_event_text("隔周一次", "en"),
                     "外语屏给英文那版，别把汉字端上去")

    def test_the_nearest_way_out_replaces_the_readout_list(self):
        """模型给了最近可行说法时，回的就是这一条出路，不再念那 5 类边界。

        念清单是「不知道该给什么」时的兜底；已经有具体说法还接着念清单，用户读到的是
        两句废话加一句有用的话。
        """
        got = ac.unsupported_text({"unsupported_reason": "",
                                   "nearest": "人员出现", "gap": "连续行为要跟踪"})
        self.assertIn("最接近、而且能设上的是「人员出现」", got)
        self.assertIn("（因为连续行为要跟踪）", got)
        self.assertNotIn("；".join(ac.unsupported_notes()[:2]), got)

    def test_a_nearest_written_as_a_sentence_is_no_way_out_at_all(self):
        """出路要能照着设成规则，所以吃事件标签同一把尺子（≤12 字）。

        写成整句话的 nearest 等于没给：回包落回念清单那句兜底，逐字节和今天一样。
        """
        long_label = "画面里有人经过店门口时希望立刻收到提醒"
        self.assertGreater(len(long_label), ac.EVENT_LABEL_MAX_CHARS)
        got = ac.unsupported_text({"unsupported_reason": "", "nearest": long_label})
        self.assertEqual(got, ac.unsupported_text({"unsupported_reason": ""}))

    def test_an_overlong_gap_drops_only_the_gap(self):
        got = ac.unsupported_text({"unsupported_reason": "", "nearest": "包裹出现",
                                   "gap": "x" * (ac.GAP_MAX_CHARS + 1)})
        self.assertIn("最接近、而且能设上的是「包裹出现」", got)
        self.assertNotIn("差在", got)

    def test_a_reason_that_already_named_the_label_is_not_appended_to(self):
        """任务第 1 条本来就要求模型在理由里给近似，程序再挂一遍就是同一句读两遍。"""
        reason = "徘徊要跟踪整段行为，改成「人员出现」就能设上"
        got = ac.unsupported_text({"unsupported_reason": reason, "nearest": "人员出现"})
        self.assertEqual(got, reason)
        got2 = ac.unsupported_text({"unsupported_reason": reason, "nearest": "车辆出现"})
        self.assertTrue(got2.startswith(reason))
        self.assertIn("车辆出现", got2[len(reason):])

    def test_two_or_three_way_outs_are_all_read_out(self):
        """宏视 11-28 那份测试维度要「2~3 个可行替代方案」：给几条就念几条，不再只念第一个。"""
        got = ac.unsupported_text({"unsupported_reason": "",
                                   "nearest": ["人员出现", "车辆出现", "包裹出现"],
                                   "gap": "连续行为要跟踪"})
        self.assertIn("最接近、而且能设上的有这几个：「人员出现」、「车辆出现」、「包裹出现」", got)
        self.assertIn("（因为连续行为要跟踪）", got)

    def test_a_way_out_that_needs_a_run_of_frames_is_not_read_out(self) -> None:
        """出路自己踩同一把尺子时整条丢掉，不念给客户听（12-09 他第 4 条）。

        以前这道闸只装在转写那一路（``guided_downgrade``），于是「这句不支持」那一屏照样
        能把「人员走过」「人员徘徊」推荐成能设上的说法 —— 客户照着设，下一轮还是判不出。
        「走过」要靠前后两帧，「徘徊」声称的是一段持续行为。
        （12-10 改过：原来这里用的是「行人经过」，而 DEV 那页 S-040/S-041/S-059 三行
         期望判定是**能** —— 裸「经过/通过/路过」与清单里的「人员进入/车辆离开」同族，
         画面里有没有这个主体就是依据，所以它不再是踩尺子的那一条，换成「人员走过」。）
        """
        labels, way = ac._nearest_way_out({"nearest": ["人员走过", "人员徘徊", "人员出现"],
                                           "gap": "连续行为要跟踪"})
        self.assertEqual(labels, ["人员出现"], f"判不出的出路被念给客户了：{labels}")
        self.assertIn("最接近、而且能设上的是「人员出现」", way)
        self.assertNotIn("徘徊", way)

    def test_more_than_three_are_cut_and_duplicates_dropped(self):
        """上限之外不堆：一屏四五个候选比照着改一句更费劲；同一个词写两遍也算一条。"""
        labels, _ = ac._nearest_way_out({"nearest": ["人员出现", "人员出现", "车辆出现",
                                                    "宠物出现", "包裹出现"]})
        self.assertEqual(labels, ["人员出现", "车辆出现", "宠物出现"])
        self.assertLessEqual(len(labels), ac.NEAREST_MAX)

    def test_a_bad_element_in_the_list_does_not_sink_the_others(self):
        """列表里混一条写成整句话的：剔掉它，剩下能过形状闸的照给。

        模型给多条时最常犯的错是把其中一条写成解释句，而那句没法照着设成规则。
        """
        labels, way = ac._nearest_way_out({"nearest": ["人员出现",
                                                       "把画面里出现的人都立刻提醒我说一声",
                                                       "", 7]})
        self.assertEqual(labels, ["人员出现"])
        self.assertIn("最接近、而且能设上的是「人员出现」", way)

    def test_a_single_string_answer_still_reads_the_old_sentence(self):
        """老写法（一个字符串）与只给一条时，句子逐字不变。

        兜底话术与语料期望钉着「最接近、而且能设上的是…」那一句；支持列表不能顺手改掉它。
        """
        old = ac.unsupported_text({"unsupported_reason": "", "nearest": "车辆出现"})
        new = ac.unsupported_text({"unsupported_reason": "", "nearest": ["车辆出现"]})
        self.assertEqual(old, new)

    def test_only_the_unnamed_way_outs_get_appended_to_a_reason(self):
        """理由里已经念过「人员出现」时，三条出路只补剩下两条，且不重复。"""
        reason = "画面里没有声音，改成「人员出现」就能设上"
        got = ac.unsupported_text({"unsupported_reason": reason,
                                   "nearest": ["人员出现", "车辆出现"]})
        self.assertIn("最接近、而且能设上的是「车辆出现」", got)
        self.assertNotIn("有这几个", got)


# ---------------------------------------------------------------------------
# 5. 步骤：挂起 / 点选 / 自由回答 / 一轮封顶
# ---------------------------------------------------------------------------

class StepTest(_Clean):
    def _run(self, ctx):
        return asyncio.run(st.clarify_scope(ctx))

    def test_no_ambiguity_passes_through_without_a_call(self):
        got = self._run({"understand": {"draft": draft()}})
        self.assertTrue(got.ok)
        self.assertEqual(got.data["usage"], {"calls": 0})
        self.assertEqual(got.data["asked"], "")
        self.assertEqual(got.data["draft"], draft())

    def test_the_dead_end_step_keeps_the_way_out_it_was_given(self):
        """失败步正文留下模型给的两格**原样**（清洗前）。

        回包只有拼好那句人话；不存这两格，事后就查不到「这句为什么没出路」——
        分不清是模型没填，还是被 ≤12 字那道形状闸挡下的。
        """
        long_label = "画面里有人经过店门口时希望立刻收到提醒"

        async def fake(*a, **k):
            return {"understood": True, "supported": False,
                    "unsupported_reason": "跟踪不了整段行为",
                    "nearest": long_label, "gap": "连续行为"}

        with mock.patch.object(ac, "extract_intent", fake):
            got = asyncio.run(st.understand({"text": "有人徘徊就提醒我", "lang": "cn"}))
        self.assertFalse(got.ok)
        self.assertIn("NOT_SUPPORTED", got.error or "")
        self.assertEqual(got.data["nearest"], long_label)
        self.assertEqual(got.data["gap"], "连续行为")
        self.assertNotIn(long_label, got.error, "超形状闸的出路不该发给客户")

    def test_an_ambiguity_suspends_with_question_and_options(self):
        with self.assertRaises(st.FlowSuspend) as ctx:
            self._run({"understand": {"draft": draft(focus_events=[], mute_events=[])}})
        self.assertEqual(ctx.exception.options[1:], ac.supported_events())
        self.assertIn("还没听出您想盯的是哪一类事件", ctx.exception.reason)

    def test_a_choice_shortcuts_the_model(self):
        """点选那一问：抽取函数被叫到就是测试失败，钱一次都不该花。"""
        boom = mock.AsyncMock(side=AssertionError("点选不该打模型"))
        ctx = {"understand": {"draft": draft(focus_events=[], mute_events=[])},
               "__decision__": "宠物出现"}
        with mock.patch.object(ac, "extract_intent", boom):
            got = self._run(ctx)
        self.assertEqual(boom.call_count, 0)
        self.assertEqual(got.data["via"], "choice")
        self.assertEqual(got.data["draft"]["focus_events"], ["宠物出现"])
        self.assertNotIn("__decision__", ctx, "决策要消费掉，后面的步骤不能重复读")

    def test_free_text_goes_back_through_the_model_with_the_question(self):
        seen: list = []

        async def fake(message, draft=None, pending=None, **kw):
            seen.append({"message": message, "draft": draft, "pending": pending})
            return {"understood": True, "supported": True, "scene": "商铺/门店",
                    "focus_events": ["人员出现"], "mute_events": [],
                    "mute_abstract": False, "time_range": None, "region": None}

        ctx = {"understand": {"draft": draft(focus_events=[], mute_events=[])},
               "__decision__": "有陌生人来回走动算一下"}
        with mock.patch.object(ac, "extract_intent", fake):
            got = self._run(ctx)
        self.assertEqual(got.data["via"], "model")
        self.assertEqual(got.data["draft"]["focus_events"], ["人员出现"])
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["pending"], ac.ask_question(EVENTS))
        self.assertEqual(seen[0]["draft"], ctx["understand"]["draft"])

    def test_the_second_ambiguity_is_left_for_the_next_utterance(self):
        """答完事件还有场景没说：不再追第二个问题，一轮封顶。"""
        async def fake(message, draft=None, pending=None, **kw):
            return {"understood": True, "supported": True, "scene": "未提及",
                    "focus_events": ["人员出现"], "mute_events": [],
                    "mute_abstract": False, "time_range": None, "region": None}

        ctx = {"understand": {"draft": draft(focus_events=[], scene="未提及")},
               "__decision__": "有人就来提醒我"}
        with mock.patch.object(ac, "extract_intent", fake):
            got = self._run(ctx)
        self.assertTrue(got.ok)
        self.assertEqual(got.data["asked"], EVENTS)

    def test_still_no_event_after_asking_is_the_old_dead_end(self):
        async def fake(message, draft=None, pending=None, **kw):
            return {"understood": True, "supported": True, "scene": "商铺/门店",
                    "focus_events": [], "mute_events": [], "mute_abstract": False,
                    "time_range": None, "region": None}

        ctx = {"understand": {"draft": draft(focus_events=[], mute_events=[])},
               "__decision__": "看着点就行"}
        with mock.patch.object(ac, "extract_intent", fake):
            got = self._run(ctx)
        self.assertFalse(got.ok)
        self.assertIn("说一下要盯什么", got.error)

    def test_an_unsupported_answer_is_passed_through_with_the_bill(self):
        async def fake(message, draft=None, pending=None, **kw):
            return {"understood": True, "supported": False,
                    "unsupported_reason": "徘徊这类连续行为暂不支持",
                    "scene": "未提及", "focus_events": [], "mute_events": [],
                    "mute_abstract": False, "time_range": None, "region": None}

        ctx = {"understand": {"draft": draft(focus_events=[], mute_events=[])},
               "__decision__": "有人徘徊就提醒"}
        with mock.patch.object(ac, "extract_intent", fake):
            got = self._run(ctx)
        self.assertFalse(got.ok)
        self.assertIn("暂不支持", got.error)


class TurnCapTest(_Clean):
    """问到第几轮就该收口，不能把同一句追问问第四遍（``ALARM_TURNS_MAX``，11-28 加）。

    宏视那份测试维度里两条都指向这里：「可以支持沟通几轮」和「多次沟通仍无法达成一致能否
    礼貌结束」。判的是会话累计轮数（由 ``api/intent.py`` 数任务行带进 ``ctx["turn"]``），
    不是一次运行里的第几问 —— 一次运行本来就只问一问。
    """

    def _scope(self, turn, limit=2):
        ctx = {"understand": {"draft": draft(focus_events=[], mute_events=[])},
               "lang": "", "turn": turn}
        with mock.patch.object(st.core, "turn_limit", return_value=limit):
            return asyncio.run(st.clarify_scope(ctx))

    def _time(self, turn, limit=2):
        # 事件已经落上、**时间没说**（time_range 为空）：才会走到时间那一问
        ctx = {"clarify_scope": {"draft": draft(time_range=None)},
               "text": "有人进店提醒我", "lang": "", "turn": turn}
        with mock.patch.object(st.core, "turn_limit", return_value=limit):
            return asyncio.run(st.clarify_time(ctx))

    def test_the_limit_round_still_asks(self) -> None:
        """上限是「最多问几轮」，所以第 limit 轮照问 —— 收口发生在越过它之后。"""
        with self.assertRaises(st.FlowSuspend):
            self._scope(2)
        with self.assertRaises(st.FlowSuspend):
            self._time(2)

    def test_one_round_past_the_limit_closes_politely(self) -> None:
        """收口那句要礼貌、要给出口、还要说清这是第几轮 —— 12-07 起它不再是一句写死的模板。

        以前这句是「我们先聊到这儿吧…比如『晚上10点到早上8点有人进店里』」：客户说「有人在结账」，
        回的句子跟他说的话毫无关系。现在钉的是新形状：带回原话 + 第几轮 + 还差哪一格。
        """
        for got in (self._scope(3), self._time(3)):
            self.assertFalse(got.ok)
            self.assertIn("NEED_MORE_INFO", got.error)
            self.assertIn("没把握设成规则", got.error)
            self.assertIn("第 3 轮", got.error, "要说清聊到第几轮，别只说「先聊到这儿」")
            self.assertIn("先不设", got.error, "收尾那句要给一个结束的说法")
            self.assertEqual(got.data["usage"]["calls"], 0, "收口这一步不该打模型")

    def test_turn_limit_zero_means_no_cap(self) -> None:
        """业务把这格设成 0 = 完全不管轮数（保留今天的行为）。"""
        with self.assertRaises(st.FlowSuspend):
            self._scope(99, limit=0)

    def test_a_session_without_a_turn_count_is_treated_as_the_first(self) -> None:
        """没带 ``turn``（内部直投、老调用方）按第 1 轮算，不能因为缺格就不问了。"""
        ctx = {"understand": {"draft": draft(focus_events=[], mute_events=[])}, "lang": ""}
        with mock.patch.object(st.core, "turn_limit", return_value=2):
            with self.assertRaises(st.FlowSuspend):
                asyncio.run(st.clarify_scope(ctx))


class TimeAnswerDaysTest(_Clean):
    """时段那一问的回答里说了「哪几天」：接住，别再挂「未能识别时间段」（12-07 宏视 TC-CORP-046）。

    客户拿整句原话回答这一问（「全画面周末有人就提醒，确认保存」）。钟点抽不出来是真的，
    周末落进草稿也是真的 —— 那一句「未能识别」把已经认下的日子说成没听见，客户读成
    「周末没识别出来」。这一问的 note 只该说真的那半。
    """

    def _answer(self, answer, *, text="全画面周末有人就提醒", lang="", tr=None, ext=None):
        ctx = {"clarify_scope": {"draft": draft(time_range=None)},
               "text": text, "lang": lang, "__decision__": answer}

        async def fake_time(message, usage_out=None, **kw):
            if isinstance(usage_out, dict):
                usage_out["calls"] = 1
            return tr

        async def fake_events(message, lang="", usage_out=None, regions=None, **kw):
            if isinstance(usage_out, dict):
                usage_out["calls"] = 0
            return dict(ext or {})

        with mock.patch.object(st.core, "extract_time", fake_time), \
                mock.patch.object(st.core, "extract_events_only", fake_events):
            return asyncio.run(st.clarify_time(ctx))

    def test_the_days_in_the_answer_are_kept(self):
        got = self._answer("全画面周末有人就提醒，确认保存")
        self.assertTrue(got.ok, got.error)
        self.assertEqual(got.data["draft"].get("days"), ["周六", "周日"], got.data)
        self.assertEqual(got.data["draft"].get("time_ranges"), [], "钟点确实没给，别塞伪窗")
        self.assertTrue(got.data["draft"].get("time_said"), "答过这一问就该记成说过")

    def test_the_note_names_the_days_instead_of_saying_nothing_was_read(self):
        note = self._answer("全画面周末有人就提醒，确认保存").data["note"]
        self.assertIn("周六", note)
        self.assertIn("周日", note)
        self.assertNotIn("没听出", note, f"日子接住了还报「未能识别」：{note}")
        self.assertNotIn("全天", note, "默认全天交给时间格「每天·全天」，不进口播（12-14 定）")
        self.assertIn("要限定钟点", note, "仍要给能落地的下一步")

    def test_workday_answers_are_kept_too(self):
        got = self._answer("工作日的没人靠近就提醒我")
        self.assertEqual(got.data["draft"].get("days"),
                         ["周一", "周二", "周三", "周四", "周五"], got.data["draft"])

    def test_an_answer_with_neither_days_nor_hours_still_says_so(self):
        note = self._answer("有人靠近店铺就提醒我").data["note"]
        self.assertIn("没听出", note, "真没识别出来的那一种，话不能改软")
        self.assertNotIn("days", note)

    def test_an_answer_that_does_give_hours_leaves_no_caveat(self):
        got = self._answer("周末早上9点到下午6点",
                           tr={"start": "09:00", "end": "18:00"})
        self.assertEqual(got.data["note"], "")
        self.assertEqual(got.data["draft"]["time_ranges"],
                         [{"start": "09:00", "end": "18:00"}])
        self.assertEqual(got.data["draft"]["days"], ["周六", "周日"])

    def test_the_foreign_screen_gets_the_same_fact_from_the_same_source(self):
        got = self._answer("only on weekends tell me", lang="en", text="only on weekends tell me")
        self.assertIn("Saturday", str(got.data.get("note_display", "")), got.data)
        self.assertNotIn("recognised", str(got.data.get("note_display", "")),
                         "外语屏也不能说「没识别出来」")


class OneSidedClockTest(_Clean):
    """只说了一端的钟点（「晚上10点以后」）：另一端按当天边界由程序接住，且要说破。

    ``TIME_SYSTEM`` 硬要求模型不许替客户补另一端，所以这一格历来抽成 null → 兜全天 +
    一句「未能识别时间段」。12-07 把「晚上」那张默认表挡住之后（汉字钟点也算客户自己说了
    钟点），这一条从"错一个窗"变成"答了等于没说"，所以必须一起接住。
    """

    def _answer(self, answer, *, tr=None):
        ctx = {"clarify_scope": {"draft": draft(time_range=None)},
               "text": "有人进店提醒我", "lang": "", "__decision__": answer}

        async def fake_time(message, usage_out=None, **kw):
            if isinstance(usage_out, dict):
                usage_out["calls"] = 1
            return tr

        async def fake_events(message, lang="", usage_out=None, regions=None, **kw):
            if isinstance(usage_out, dict):
                usage_out["calls"] = 0
            return {}

        with mock.patch.object(st.core, "extract_time", fake_time), \
                mock.patch.object(st.core, "extract_events_only", fake_events):
            return asyncio.run(st.clarify_time(ctx))

    def test_a_first_sentence_with_one_side_is_filled_not_asked(self) -> None:
        """第一句只说一端也要接住：这一句以前直接被追问时段，客户刚说的钟点等于白说。

        12-08 台上实测：「晚上十点以后有人出现就提醒我」回的是「是否需要设置特定时间段」
        —— 回答那一问时的半边钟点接住了，第一句这一路没人接。
        """
        ctx = {"clarify_scope": {"draft": draft(time_range=None)},
               "understand": {"draft": draft(), "signals": {}},
               "text": "晚上十点以后有人出现就提醒我", "lang": ""}
        got = asyncio.run(st.clarify_time(ctx))
        self.assertTrue(got.ok, got.error)
        self.assertEqual(got.data["draft"]["time_ranges"],
                         [{"start": "22:00", "end": "23:59"}], got.data["draft"])
        self.assertIn("一天的头尾", str(got.data["note"]), got.data["note"])
        self.assertEqual(got.data["usage"], {"calls": 0}, "补的是算术，不该再打一次模型")

    def test_the_start_side_becomes_the_rest_of_the_day(self):
        for said in ("晚上10点以后", "晚上十点以后", "晚间10点起", "晚上10点开始"):
            w, word, side = ac.onesided_window(said)
            self.assertEqual((w["start"], w["end"], side), ("22:00", "23:59", "起点"), said)
            self.assertIn("10点" if "10" in said else "十点", word, said)

    def test_the_end_side_becomes_the_start_of_the_day(self):
        w, _word, side = ac.onesided_window("早上7点前")
        self.assertEqual((w["start"], w["end"], side), ("00:00", "07:00", "终点"))
        self.assertEqual(ac.onesided_window("中午12点以前")[0]["end"], "12:00")

    def test_minutes_and_half_hours(self):
        self.assertEqual(ac.onesided_window("下午三点半开始")[0]["start"], "15:30")
        self.assertEqual(ac.onesided_window("晚上10点45分以后")[0]["start"], "22:45")
        self.assertEqual(ac.onesided_window("晚上十点五十分以后")[0]["start"], "22:50")

    def test_an_ambiguous_hour_is_left_alone(self):
        """没写时段词的 1~12 点、跟着「晚上」的 12 点：补哪头都是猜，整条不填。"""
        for said in ("10点以后", "十点以后", "晚上12点以后", "25点以后", "三点以后有人进店"):
            self.assertEqual(ac.onesided_window(said), (None, "", ""), said)
        # 24 小时制那种写法不需要时段词
        self.assertEqual(ac.onesided_window("20点以后")[0]["start"], "20:00")

    def test_an_excluded_window_is_not_a_one_sided_request(self):
        """「除了晚上10点以后」要的是补集，归取反那一路，这里不许先填。"""
        self.assertEqual(ac.onesided_window("除了晚上10点以后"), (None, "", ""))
        self.assertEqual(ac.onesided_window("晚上10点以后不要提醒"), (None, "", ""))
        # 否定直接打在钟点头上（不要/别 开头）——同一段窗是被排除的，也不许先填
        self.assertEqual(ac.onesided_window("不要晚上10点以后提醒我"), (None, "", ""))
        self.assertEqual(ac.onesided_window("别晚上10点以后提醒"), (None, "", ""))

    def test_a_mute_clause_does_not_eat_the_one_sided_window(self):
        """12-13 F-1：句中另有一节「宠物不要提醒」——那句「不要」管的是勿扰对象，
        不该把客户说过的「晚上10点以后」整段吃掉。旧写法「整句含『不要』就不填」会丢窗，
        现在只在否定紧邻这段钟点时才 bail。两种语序都要接住，且不能凭空造 bbox 之外的东西。
        """
        for said in ("晚上10点以后有人进入提醒我，宠物不要提醒",
                     "宠物不要提醒，晚上10点以后有人进入提醒我"):
            w, _word, side = ac.onesided_window(said)
            self.assertEqual((w["start"], w["end"], side), ("22:00", "23:59", "起点"), said)

    def test_the_step_keeps_the_window_and_names_the_filled_end(self):
        got = self._answer("晚上十点以后")
        self.assertTrue(got.ok, got.error)
        self.assertEqual(got.data["draft"]["time_ranges"],
                         [{"start": "22:00", "end": "23:59"}], got.data["draft"])
        note = got.data["note"]
        self.assertIn("22:00", note, note)
        self.assertIn("一天的头尾", note, "另一端是我方定的，必须说破")
        self.assertNotIn("没听出", note, note)

    def test_the_model_window_still_wins(self):
        got = self._answer("早上八点到下午六点", tr={"start": "08:00", "end": "18:00"})
        self.assertEqual(got.data["draft"]["time_ranges"],
                         [{"start": "08:00", "end": "18:00"}])
        self.assertEqual(got.data["note"], "", "两端都说了就是我方没补，不该挂那句")

    def test_an_unresolvable_answer_keeps_the_old_wording(self):
        note = self._answer("十点以后").data["note"]
        self.assertIn("没听出", note, f"定不出上下午时话要说回来：{note}")


class RegionOwnWordsTest(_Clean):
    """``region`` 只认用户自己说过的说法（11-29，24 码 × 10 屏照出来的）。

    一句「打烊后有人进店提醒我」里没有任何地点，模型会把「进店」推断成 ``region=店铺/店内``；
    代码拿它去比位置词表，比不中就问「你说的这块对不上画面里认得出的位置」——客户从没说过一块，
    这句追问就是凭空的。发生率 8/240 屏。
    """

    def test_a_guessed_place_is_not_the_users_own_words(self) -> None:
        self.assertFalse(ac.region_is_the_users_own_words("店铺", "打烊后有人进店提醒我"))
        self.assertFalse(ac.region_is_the_users_own_words("店内", "打烊后有人进店提醒我"))

    def test_a_place_the_user_said_counts(self) -> None:
        self.assertTrue(ac.region_is_the_users_own_words("门口", "门口有人就提醒我"))
        self.assertTrue(ac.region_is_the_users_own_words("院子东侧", "院子东侧有车就提醒"))
        # 空白与全角空格不该把「说过的」判成没说过的
        self.assertTrue(ac.region_is_the_users_own_words("店 门口", "店门口 有人就提醒我"))

    def test_drawn_box_names_are_allowed_even_when_not_said(self) -> None:
        """界面把勾选的块名拼进 region 那一类：那是客户圈的，不是模型猜的。"""
        boxes = [{"name": "机动车道", "bbox": [0, 0.1, 1, 0.4]}]
        self.assertTrue(ac.region_is_the_users_own_words("机动车道", "有车就提醒我", boxes))
        self.assertFalse(ac.region_is_the_users_own_words("机动车道", "有车就提醒我", None))

    def test_the_step_drops_a_guessed_region_before_merging(self) -> None:
        """走到草稿那一步时它已经不存在，后面才不会再问那一句。"""
        async def fake(message, draft=None, pending=None, **kw):
            return {"understood": True, "supported": True, "unsupported_reason": "",
                    "scene": "商铺/门店", "focus_events": ["人员进入"], "mute_events": [],
                    "mute_abstract": False, "time_range": {"start": "22:00", "end": "08:00"},
                    "region": "店铺", "summary": "打烊后有人进店提醒"}

        with mock.patch.object(ac, "extract_intent", fake):
            got = asyncio.run(st.understand({"text": "打烊后有人进店提醒我", "lang": ""}))
        self.assertTrue(got.ok)
        self.assertIsNone(got.data["draft"]["region"])

    def test_a_region_the_user_said_still_survives_the_step(self) -> None:
        async def fake(message, draft=None, pending=None, **kw):
            return {"understood": True, "supported": True, "unsupported_reason": "",
                    "scene": "商铺/门店", "focus_events": ["人员进入"], "mute_events": [],
                    "mute_abstract": False, "time_range": None,
                    "region": "店门口", "summary": "店门口有人提醒我"}

        with mock.patch.object(ac, "extract_intent", fake):
            got = asyncio.run(st.understand({"text": "店门口有人提醒我", "lang": ""}))
        # 「店门口」会被收成清单里的「门口」（11-26 那笔：剥指示词只剥首尾 + 最长那一截），
        # 这一刀要保住的是**它没被当成没提区域**，不是字符串逐字
        self.assertEqual(got.data["draft"]["region"], "门口")


class RegionCollisionTest(_Clean):
    """一个说法撞上好几块：不许模型替客户把几块全收下（11-30 实测的漏）。

    现场是宏视调试台那句「人行道有人出现提醒我」：圈好的块里有「店前砖铺人行道」和
    「底商前人行道」两块，模型把两块全名一起写进 ``region``，于是「撞两块」这个事实在
    反问判据看到之前就被抹掉 —— 结果一句没问，两块都绑上了，而这个选择客户没做过。
    """

    BLOCKS = [{"name": "店前砖铺人行道", "bbox": [0.0, 0.25, 1.0, 0.5]},
              {"name": "底商前人行道", "bbox": [0.0, 0.84, 0.32, 1.0]},
              {"name": "电动车停放区", "bbox": [0.35, 0.80, 0.68, 1.0]},
              {"name": "街道机动车道", "bbox": [0.85, 0.75, 1.0, 1.0]}]

    def _d(self, **over):
        base = draft(focus_events=["人员出现"], mute_events=[], time_range=None)
        base["regions"] = self.BLOCKS
        base.update(over)
        return base

    def test_the_phrase_is_taken_from_the_users_own_words(self) -> None:
        phrase, hits = ac.region_spoken_phrase("人行道有人出现提醒我", self._d())
        self.assertEqual(phrase, "人行道")
        self.assertEqual(hits, ["店前砖铺人行道", "底商前人行道"])

    def test_a_single_block_phrase_does_not_trigger_the_question(self) -> None:
        phrase, hits = ac.region_spoken_phrase("电动车停放区有人提醒我", self._d())
        self.assertEqual(len(hits), 1)

    def test_the_step_pushes_the_region_back_to_the_spoken_phrase(self) -> None:
        """模型给的两块全名，进草稿之前要退回成客户那句「人行道」。"""
        async def fake(message, draft=None, pending=None, **kw):
            return {"understood": True, "supported": True, "unsupported_reason": "",
                    "scene": "商铺/门店", "focus_events": ["人员出现"], "mute_events": [],
                    "mute_abstract": False, "time_range": None,
                    "region": "店前砖铺人行道、底商前人行道", "summary": "人行道有人"}

        with mock.patch.object(ac, "extract_intent", fake):
            got = asyncio.run(st.understand({
                "text": "人行道有人出现提醒我", "lang": "",
                "draft": self._d(focus_events=[], mute_events=[])}))
        self.assertEqual(got.data["draft"]["region"], "人行道")

    def test_the_collision_now_asks_which_block(self) -> None:
        """退回说法之后，反问照旧触发，候选就是撞上那两块。"""
        ctx = {"understand": {"draft": self._d(region="人行道")}}
        with self.assertRaises(st.FlowSuspend) as box:
            asyncio.run(st.clarify_scope(ctx))
        self.assertIn("人行道", box.exception.reason)
        self.assertEqual(box.exception.options[:2], ["店前砖铺人行道", "底商前人行道"])

    def test_a_customer_who_named_both_blocks_is_not_asked_again(self) -> None:
        """客户自己把两块全名都说出来了，那是他做的选择，不该再反问。"""
        async def fake(message, draft=None, pending=None, **kw):
            return {"understood": True, "supported": True, "unsupported_reason": "",
                    "scene": "商铺/门店", "focus_events": ["人员出现"], "mute_events": [],
                    "mute_abstract": False, "time_range": None,
                    "region": "店前砖铺人行道、底商前人行道", "summary": "两块都要"}

        text = "店前砖铺人行道和底商前人行道有人提醒我"
        with mock.patch.object(ac, "extract_intent", fake):
            got = asyncio.run(st.understand({
                "text": text, "lang": "",
                "draft": self._d(focus_events=[], mute_events=[])}))
        self.assertEqual(got.data["draft"]["region"], "店前砖铺人行道、底商前人行道")
        self.assertEqual(ac.ambiguity_kind(got.data["draft"]), "")

    def test_the_model_binding_both_blocks_does_not_skip_the_question(self) -> None:
        """真链路那一版撞法：模型不改 ``region``，而是把两块同时挂到事件的 ``regions`` 上。

        提示语由绑定派生（11-30 那条「规则可按检测区域绑定」），派生出来的两块全名会把
        「撞几块」再次抹掉 —— 本机实测到的正是这一条，所以绑定不能盖过客户的原话。
        """
        async def fake(message, draft=None, pending=None, **kw):
            return {"understood": True, "supported": True, "unsupported_reason": "",
                    "scene": "商铺/门店", "mute_events": [],
                    "mute_abstract": False, "time_range": None,
                    "focus_events": [{"label": "人员出现",
                                      "regions": ["店前砖铺人行道", "底商前人行道"]}],
                    "region": "店前砖铺人行道、底商前人行道",
                    "region_choice": ["店前砖铺人行道", "底商前人行道"], "summary": "人行道有人"}

        with mock.patch.object(ac, "extract_intent", fake):
            got = asyncio.run(st.understand({
                "text": "人行道有人出现提醒我", "lang": "",
                "draft": self._d(focus_events=[], mute_events=[])}))
        draft = got.data["draft"]
        self.assertEqual(draft["region"], "人行道")
        self.assertEqual(ac.ambiguity_kind(draft), ac.ASK_REGION_MULTI)

    def test_the_pick_rebinds_the_rule_to_that_block(self) -> None:
        """点了哪一块，事件就只挂那一块：屏上与规则里必须留同一份事实。"""
        d = self._d(region="人行道",
                    focus_events=[{"label": "人员出现",
                                   "regions": ["店前砖铺人行道", "底商前人行道"]}])
        got = ac.apply_choice(ac.ASK_REGION_MULTI, "底商前人行道", d)
        self.assertEqual(got["region"], "底商前人行道")
        self.assertEqual(got["focus_events"], [{"label": "人员出现", "regions": ["底商前人行道"]}])

    def test_choosing_no_block_puts_the_rule_back_on_the_whole_frame(self) -> None:
        d = self._d(region="人行道",
                    focus_events=[{"label": "人员出现",
                                   "regions": ["店前砖铺人行道", "底商前人行道"]}])
        got = ac.apply_choice(ac.ASK_REGION_MULTI, ac.NO_REGION, d)
        self.assertIsNone(got["region"])
        self.assertEqual(got["focus_events"], ["人员出现"])

    def test_a_block_the_user_bound_on_purpose_stays_bound(self) -> None:
        """客户上一句单独绑好的那块，不该被这一答顺手改掉。"""
        d = self._d(region="人行道", focus_events=[
            {"label": "车辆出现", "regions": ["街道机动车道"]},
            {"label": "人员出现", "regions": ["店前砖铺人行道", "底商前人行道"]}])
        got = ac.apply_choice(ac.ASK_REGION_MULTI, "底商前人行道", d)
        self.assertEqual(got["focus_events"][0], {"label": "车辆出现", "regions": ["街道机动车道"]})


class ResetSentenceTest(_Clean):
    """「放弃这一次对话」这句话：中文当场判、外语交给模型，别送去抽取。

    12-04 客户截图里那条 NOT_SUPPORTED 就是这么来的：他说「重新配置」，模型把它当成一个
    事件名去理解，回一句「'重新配置'不是具体画面事件」。清场是个动作，不是语义判定，
    中文线索命中就该零调用当场过。
    """

    def test_the_chinese_writings_need_no_model(self):
        for text in ("重新配置", "重新开始吧", "算了不弄了", "忘掉刚才那些", "不设置了"):
            self.assertTrue(ac.reset_requested(None, text), text)
            self.assertFalse(ac.is_capability_question(text),
                             f"{text} 不该同时被问句判据认成提问（两条快路径各管各的）")

    def test_a_sentence_with_a_new_rule_is_not_a_reset(self):
        """带了「提醒/通知」这类词就是在说新规则，后半句的需求不能被清场吞掉。"""
        self.assertFalse(ac.reset_requested(None, "重新配置一下，晚上有人出现就提醒我"))
        self.assertFalse(ac.reset_requested(None, "有人出现就提醒我"))

    def test_a_foreign_sentence_waits_for_the_model(self):
        self.assertIsNone(ac._zh_reset_clue("let's start over"))
        self.assertFalse(ac.reset_requested(None, "let's start over"), "没信号时别凭空当清场")
        self.assertTrue(ac.reset_requested({"intent_kind": "reset"}, "let's start over"))
        self.assertTrue(ac.reset_requested({"intent_kind": "reset"}, "やり直そう"))
        self.assertFalse(ac.reset_requested({"intent_kind": "set"}, "alert me when someone enters"))

    def test_the_bare_reject_word_is_not_a_reset(self):
        """「算了」是确认屏的驳回词（REJECT_WORDS），不能被当成清场——两颗按钮各管各的。"""
        self.assertTrue(ac.is_reject_word("算了"))
        self.assertIsNone(ac._zh_reset_clue("算了"))


class RegionWholeScreenTest(_Clean):
    """这台设备一块都没圈：问「按整张画面都算吗」，两条答案各走各的（12-08 他拍的）。

    以前这句走的是「认得出的位置有：商铺、门店、门口…」那 13 个清单词 —— 可这台连一块都
    没圈，念清单等于让他围着一份画不出来的名单打转；而"我方替他自动认候选区域"不做（框是
    他界面上的东西，画一个「门口」以后就说不清指哪块）。
    """

    def _d(self, **over):
        return draft(regions=[], **over)

    def _asked(self):
        ctx = {"understand": {"draft": self._d(region="那块空地")}}
        with self.assertRaises(st.FlowSuspend) as box:
            asyncio.run(st.clarify_scope(ctx))
        return box.exception

    def test_the_question_offers_two_answers_only(self) -> None:
        q = self._asked()
        self.assertIn("整张画面都算", q.reason)
        self.assertEqual(q.options, [ac.NO_REGION, ac.GO_DRAW], q.options)

    def test_whole_frame_answer_lands_and_is_not_asked_twice(self) -> None:
        boom = mock.AsyncMock(side=AssertionError("点选不该打模型"))
        d = self._d(region="那块空地")
        ctx = {"understand": {"draft": d}, "clarify_scope": {"draft": d},
               "__decision__": ac.NO_REGION}
        with mock.patch.object(ac, "extract_intent", boom):
            got = asyncio.run(st.clarify_scope(ctx))
        self.assertEqual(boom.call_count, 0)
        self.assertIsNone(got.data["draft"]["region"], got.data["draft"])
        self.assertTrue(got.data["draft"]["region_whole_ok"], got.data["draft"])
        # 下一句又说了一个对不上的说法：同一会话不再问第二遍（他刚表过态）
        nxt = dict(got.data["draft"], region="那块空地")
        self.assertEqual(ac.ambiguity_kind(nxt), "", nxt)

    def test_draw_first_answer_saves_nothing(self) -> None:
        """他要去圈一块：这一轮什么都不存 —— 存了就等于替他选了整张画面。"""
        boom = mock.AsyncMock(side=AssertionError("这一轮不该打模型"))
        d = self._d(region="那块空地")
        ctx = {"understand": {"draft": d}, "clarify_scope": {"draft": d},
               "__decision__": ac.GO_DRAW}
        with mock.patch.object(ac, "extract_intent", boom):
            with self.assertRaises(st.FlowSuspend) as box:
                asyncio.run(st.clarify_scope(ctx))
        self.assertEqual(boom.call_count, 0)
        self.assertIn("圈一块", box.exception.reason)
        self.assertNotIn("整张画面", box.exception.reason.replace("也没按整张画面算", ""),
                         "退回去时别把「按整张画面算」说成已经定了")

    def test_the_answered_whole_frame_does_not_swallow_the_count_question(self) -> None:
        """答过「整张画面都算」之后，数量那一问照旧要问 —— 那一格不能把后面的拦掉。"""
        d = self._d(region="那块空地", focus_events=["人群聚集"], region_whole_ok=True)
        self.assertEqual(ac.ambiguity_kind(d, "门口人群聚集就通知我"), ac.ASK_COUNT, d)

    def test_pointing_at_a_spot_survives_the_model_dropping_the_cell(self) -> None:
        """模型把位置整格丢了（本机实测 region=null），判据得从**原话**里认出来。"""
        self.assertTrue(ac.region_pointing("那块空地上有人出现就提醒我"))
        self.assertTrue(ac.region_pointing("这个位置有人就来提醒"))
        self.assertTrue(ac.region_pointing("画面上那片有人出现提醒我"))
        # 不是句中有「那」就算：那个「那」指的是人，问「按整张画面算吗」是莫名其妙
        self.assertFalse(ac.region_pointing("那个人出现就提醒我"))
        self.assertFalse(ac.region_pointing("门口有人出现就提醒我"))
        # 客户自己已经说了整张都行，就不必再问一遍
        self.assertFalse(ac.region_pointing("整个画面都可以，有人就提醒"))
        d = self._d(region=None)
        self.assertEqual(ac.ambiguity_kind(d, "那块空地上有人出现就提醒我"),
                         REGION_WHOLE, d)
        # 圈过块的设备不走这一问（那时该问的是「你圈的这几块里是哪一块」）
        boxes = [{"name": "广场步行通道", "bbox": [0.01, 0.24, 0.35, 0.42]}]
        self.assertEqual(ac.ambiguity_kind(draft(region=None, regions=boxes),
                                           "那块空地上有人出现就提醒我"), "")
        # 答过一次之后，同一句不再问第二遍
        self.assertEqual(ac.ambiguity_kind(dict(d, region_whole_ok=True),
                                           "那块空地上有人出现就提醒我"), "", d)

    def test_the_two_cells_stay_inside(self) -> None:
        """这两格是程序自己的账：不进提示词、不进对客 config。"""
        for key in ("region_whole_ok", "region_draw_first"):
            self.assertIn(key, ac._PANEL_INTERNAL_KEYS, key)
            self.assertIn(key, ac._PROMPT_HIDDEN_KEYS, key)
        self.assertNotIn("region_whole_ok",
                         ac.outward_config(self._d(region_whole_ok=True)))


class LabelWordFirstTest(_Clean):
    """我方替他起的写法先要他点头，再去问几点到几点（12-09 他拍的）。

    「有人在门口踩点」以前回的是「这条规则要限定在几点到几点吗」—— 对象那一格根本没让他确
    认过，只在 note 里念了一句「先按「门口出现人员」设置」。他答完「全天」回来，那条猜测已经
    是规则了。判据挂在 :func:`guided_downgrade` 落的 ``approximate`` 上（只装「这条不是原话」
    那几条），所以客户自己说出来的写法永远不会凭空多出这一问。
    """

    def _d(self, **over) -> dict:
        base = draft(focus_events=["门口出现人员"], approximate=["门口出现人员"],
                     offered=["门口出现人员", "人员进入门口"],
                     time_range=None, time_ranges=[], region=None)
        base.update(over)
        return base

    def test_only_an_invented_wording_opens_this_question(self) -> None:
        self.assertEqual(ac.ambiguity_kind(self._d()), LABEL)
        # 一句没有任何转写痕迹的话（客户用的就是清单原词）不多问这一句
        self.assertEqual(ac.ambiguity_kind(self._d(approximate=[], offered=[])), "",
                         "approximate 空 = 这条是他自己的说法，不用再问一遍")
        # 答过一次就不再拦（点选与自由文本两条路都记这一格）
        self.assertEqual(ac.ambiguity_kind(self._d(label_ok=True)), "", self._d())

    def test_it_ranks_before_region_and_count(self) -> None:
        """对象都还没定，问「哪一块」「几个人」都是空谈 —— 这一问排在它们之前。"""
        self.assertEqual(ac.ambiguity_kind(self._d(region="那块空地")), LABEL)
        self.assertEqual(ac.ambiguity_kind(self._d(focus_events=["人群聚集"],
                                                   approximate=["人群聚集"]),
                                           "门口人群聚集就通知我"), LABEL)
        # 三格全空时仍是事件那一问排第一（那时连对象都没有）
        self.assertEqual(ac.ambiguity_kind(self._d(focus_events=[], approximate=[])), EVENTS)

    def test_the_sentence_and_the_buttons_are_one_list(self) -> None:
        """问话念的那条 = note 说的那条 = 按钮第一条：三份不同源，客户对不上号。"""
        d = self._d()
        self.assertEqual(ac.ask_options(LABEL, d), d["offered"], d)
        zh = ac.ask_question(LABEL, "cn", d, "有人在门口踩点")
        self.assertIn("门口出现人员", zh, zh)
        self.assertNotIn("{", zh, zh)
        self.assertNotIn("几点到几点", zh, "这一问只问说法，不许顺手把时段也问了")
        # 外语屏出那一门语言，且不留汉字（12-09 那条「外语屏中英混排」的同一条口径）
        en = ac.ask_question(LABEL, "en", d, "someone casing my door")
        self.assertIn("门口出现人员", en, "候选值是回传比对键，任何语言都不翻译")
        self.assertNotIn("先按", en, en)

    def test_picking_our_own_guess_keeps_the_rule(self) -> None:
        """他点的正是我方替他起的那条：换说法那一步不能把它整条删掉。

        ``_swap_if_choice`` 在回答路径上先跑（这句 ∈ ``offered``），以前只从「上一轮点过的
        那族」里放过 keep，approximate 那一族照摘 —— 屏上看着像确认，落到规则里少一条。
        """
        boom = mock.AsyncMock(side=AssertionError("点选不该打模型"))
        d = self._d()
        ctx = {"understand": {"draft": d}, "clarify_scope": {"draft": d},
               "__decision__": "门口出现人员"}
        with mock.patch.object(ac, "extract_intent", boom):
            got = asyncio.run(st.clarify_scope(ctx))
        self.assertEqual(boom.call_count, 0)
        self.assertEqual(got.data["via"], "choice")
        self.assertEqual([str(i) for i in got.data["draft"]["focus_events"]],
                         ["门口出现人员"], got.data["draft"])
        self.assertTrue(got.data["draft"]["label_ok"], got.data["draft"])

    def test_picking_the_other_wording_swaps_it(self) -> None:
        """他点另一条：那条说法进关注，我方起的那条整条让位（同一条规则，不是加一条）。"""
        boom = mock.AsyncMock(side=AssertionError("点选不该打模型"))
        d = self._d()
        ctx = {"understand": {"draft": d}, "clarify_scope": {"draft": d},
               "__decision__": "人员进入门口"}
        with mock.patch.object(ac, "extract_intent", boom):
            got = asyncio.run(st.clarify_scope(ctx))
        self.assertEqual(boom.call_count, 0)
        draft2 = got.data["draft"]
        self.assertEqual([str(i) for i in draft2["focus_events"]], ["人员进入门口"], draft2)
        self.assertEqual(draft2["approximate"], [], "换成他要的说法后不该再留转写痕迹")
        self.assertTrue(draft2["label_ok"], draft2)

    def test_a_free_text_answer_closes_the_question_too(self) -> None:
        """他自己打了一句：这就算表过态，下一屏问时段，不能再拿这句问一遍同一件事。"""
        async def fake(message, draft=None, pending=None, **kw):
            return {"understood": True, "supported": True, "scene": "商铺/门店",
                    "focus_events": ["人员在门口停留"], "mute_events": [],
                    "mute_abstract": False, "time_range": None, "region": None}

        ctx = {"understand": {"draft": self._d()}, "__decision__": "就盯着在门口磨蹭的人"}
        with mock.patch.object(ac, "extract_intent", fake):
            got = asyncio.run(st.clarify_scope(ctx))
        self.assertEqual(got.data["via"], "model")
        self.assertTrue(got.data["draft"]["label_ok"], got.data["draft"])
        self.assertEqual(ac.ambiguity_kind(got.data["draft"], "就盯着在门口磨蹭的人"), "",
                         "答完又问同一问 = 永远答不完")

    def test_answering_it_leaves_the_time_question_next(self) -> None:
        """这一问不能把后面的追问一起吞掉：答完说法，时段那一问照旧要问。"""
        d = self._d()
        ctx = {"understand": {"draft": d}, "clarify_scope": {"draft": d},
               "__decision__": "门口出现人员"}
        with mock.patch.object(ac, "extract_intent",
                               mock.AsyncMock(side=AssertionError("点选不该打模型"))):
            got = asyncio.run(st.clarify_scope(ctx))
        with self.assertRaises(st.FlowSuspend) as box:
            asyncio.run(st.clarify_time({"text": "有人在门口踩点", "lang": "cn",
                                         "understand": {},
                                         "clarify_scope": {"draft": got.data["draft"]}}))
        self.assertIn("几点到几点", box.exception.reason, box.exception.reason)

    def test_the_choice_does_not_mutate_the_cached_draft(self) -> None:
        d = self._d()
        ac.apply_choice(LABEL, "人员进入门口", d)
        self.assertEqual(d["focus_events"], ["门口出现人员"], d)
        self.assertNotIn("label_ok", d, d)

    def test_the_bookkeeping_cell_stays_inside(self) -> None:
        for key in ("label_ok", "offered"):
            self.assertIn(key, ac._PANEL_INTERNAL_KEYS, key)
            self.assertIn(key, ac._PROMPT_HIDDEN_KEYS, key)
        self.assertNotIn("label_ok",
                         ac.outward_config(dict(ac.draft_default(), label_ok=True)))
        self.assertNotIn("label_ok", ac._prompt_draft(self._d()))


class MisreadNoteBeforeOptionsTest(_Clean):
    """有异议那一排的**选项前面**要有那句误判提醒（12-09 他这条链）。

    措辞逐字取自《AI值守-测试用例.xlsx · DEV测试记录》「预期结果」列的 ⚠️ 提示（宏视写的口径），
    不是我方编的通用款；表外的类别一个字都不加 —— 没有出处的风险话不能替我方承诺。
    """

    def _d(self, labels) -> dict:
        return dict(ac.draft_default(), approximate=list(labels),
                    offered=list(labels) + ["人员出现"])

    def test_off_list_person_wording_unchanged(self) -> None:
        """表外写法：问句逐字节不变（钉正文的基线读的就是这个「不变」）。"""
        q = ac.ask_question(LABEL, "cn", self._d(["门口出现人员"]), "有人在门口踩点")
        self.assertNotIn("提醒一句", q, q)
        # 钉的是性质：这句问话结尾要给一个客户当下做得动的动作（不是"请再看一遍说明"）。
        # 12-10 话术换过一次（「也可以直接说一句您要盯什么」→「或者直接说一句要盯什么」，
        # 因为「认不出是同一件事…先按X设置了」读着像替客户定了），断言跟着换、不删。
        self.assertIn("或者直接说一句要盯什么", q, q)

    def test_smoke_wording_gets_the_hongshi_sentence(self) -> None:
        q = ac.ask_question(LABEL, "cn", self._d(["烟雾出现"]), "仓库冒烟了提醒我")
        self.assertIn("初起小火可能漏看", q, q)
        self.assertIn("蒸汽、油烟、雾气可能被认成烟", q, q)

    def test_a_longer_root_owns_the_word(self) -> None:
        """「吸烟」「油烟」不能被「烟」抢走：两族说的是两种错法。"""
        self.assertIn("烟头小、动作快", ac.misread_note(["有人吸烟出现"], "", "cn"))
        self.assertIn("油烟、蒸汽和烟雾外观接近", ac.misread_note(["厨房油烟出现"], "", "cn"))
        self.assertNotIn("初起小火", ac.misread_note(["有人吸烟出现"], "", "cn"))

    def test_the_flame_wording_gets_the_same_sentence(self) -> None:
        """「火苗」「易燃」「燃气灶」以前都不在词根里：那句风险提示整条不出（12-10 客户照的屏）。

        客户说的是「电动车停放区出现火苗通知我」，落库写法「火苗出现」，标签和原话两头
        都扫不到词根 —— 而宏视那句话管的正是「看烟看火」这一族，画面事实同一件就得挂同一句。
        """
        self.assertIn("初起小火", ac.misread_note(["火苗出现"], "", "cn"))
        self.assertIn("初起小火", ac.misread_note([], "电动车停放区出现火苗通知我", "cn"))
        self.assertIn("初起小火", ac.misread_note([], "充电区堆放易燃杂物要提醒我", "cn"))
        self.assertIn("初起小火", ac.misread_note([], "老人靠近燃气灶要马上通知我", "cn"))
        # 字面带「火」不等于看得见火：打火机那种不能挂
        self.assertEqual("", ac.misread_note(["人员出现"], "有人拿打火机提醒我", "cn"))

    def test_one_wording_does_not_swallow_the_next(self) -> None:
        """跨条写法各算各的：上一轮的占位不能把这一轮的车牌那句吃掉。"""
        got = ac.misread_note(["烟雾出现", "车牌识别"], "", "cn")
        self.assertIn("初起小火可能漏看", got, got)
        self.assertIn("车牌字符能认", got, got)

    def test_the_reason_comes_from_the_sentence_too(self) -> None:
        """原因常在原话里不在落库写法上（全景、夜里模糊、数车）—— 只比标签就永远挂不上。"""
        self.assertIn("全景边缘有拉伸", ac.misread_note(["人员出现"], "全景画面右边有人提醒", "cn"))
        self.assertIn("夜间光线差", ac.misread_note(["人员出现"], "夜里照片模糊有人进来", "cn"))
        self.assertIn("车多、有遮挡", ac.misread_note(["车辆出现"], "数一下有多少辆车", "cn"))
        self.assertEqual("", ac.misread_note(["人员进入"], "晚上10点到早上8点有人进入提醒我", "cn"),
                         "钟点不是画面条件，不能替客户编一句「夜间可能漏报」")

    def test_foreign_screen_gets_one_language(self) -> None:
        q = ac.ask_question(LABEL, "en", self._d(["烟雾出现"]), "alert me when there is smoke")
        self.assertIn("One thing to keep in mind:", q, q)
        self.assertNotIn("提醒一句", q, q)

    def test_english_wording_is_not_invisible_to_the_ruler(self) -> None:
        """外语会话落下来的写法就是英文（实测 ``smoke appearing``）：只扫中文表 = 外语屏没这句。"""
        got = ac.misread_note(["smoke appearing"], "", "en")
        self.assertIn("a fire that has just started", got, got)
        self.assertIn("with many vehicles", ac.misread_note(["car appearing"],
                                                            "count how many cars", "en"))
        self.assertEqual("", ac.misread_note(["person entering"],
                                             "someone enters the shop at 10pm", "en"))

    def test_the_families_survive_the_next_answer(self) -> None:
        """答完「全天」那句还在：那时传进来的句子已经不是原话，重扫就扫不到了（12-09 实测）。"""
        first = st._finalize_draft(draft(focus_events=["车辆出现"], time_ranges=[]),
                                   "帮我识别一下车牌号")
        self.assertIn("misread_plate", first["misread_hits"], first["misread_hits"])
        later = st._finalize_draft(first, "全天")
        self.assertIn("车牌字符能认", ac.misread_note(["车辆出现"], "全天", "cn",
                                                     later["misread_hits"]), later)
        for key in ("misread_hits",):
            self.assertIn(key, ac._PANEL_INTERNAL_KEYS, key)
            self.assertIn(key, ac._PROMPT_HIDDEN_KEYS, key)
        self.assertNotIn("misread_hits", ac.outward_config(dict(ac.draft_default(),
                                                               misread_hits=["misread_plate"])))


class RiskWayOutTest(unittest.TestCase):
    """⚠️ 那句之后的三条出路（12-10 他勾的前三条）：点了真会变，变不了就不给按钮。"""

    def test_smoke_family_offers_the_flame_wording(self) -> None:
        d = dict(ac.draft_default(), focus_events=["烟雾出现"])
        self.assertEqual(["明火出现"], ac.risk_ways(d, "车棚有烟雾了提醒我")["values"])

    def test_no_button_when_the_wording_is_already_the_way_out(self) -> None:
        """客户已经说「有明火就提醒」，再挂一条「改成明火出现」是个空按钮。"""
        d = dict(ac.draft_default(), focus_events=["明火出现"])
        self.assertEqual([], ac.risk_ways(d, "车棚有明火就提醒我")["values"])

    def test_count_family_only_offers_when_a_threshold_exists(self) -> None:
        with_th = dict(ac.draft_default(),
                       focus_events=[{"label": "人员出现",
                                      "count": {"mode": ">=", "need": 8, "base": 8}}])
        no_th = dict(ac.draft_default(), focus_events=["人员出现"],
                     misread_hits=["misread_count_people"])
        self.assertEqual([ac.RISK_COUNT_OFF], ac.risk_ways(with_th, "人多的时候提醒我")["actions"])
        self.assertEqual([], ac.risk_ways(no_th, "好多人提醒我")["actions"],
                         "没带阈值时这颗按钮点了等于没点")

    def test_strip_counts_moves_nothing_but_the_threshold(self) -> None:
        """摘阈值只动阈值：主体、绑的块、时段、生效日都得原地留着。"""
        d = dict(ac.draft_default(),
                 focus_events=[{"label": "人员出现", "regions": ["门口"],
                                "count": {"mode": ">=", "need": 8, "base": 8}}],
                 time_ranges=[{"start": "09:00", "end": "18:00"}], days=["周六"])
        new, gone = ac.strip_counts(d)
        self.assertEqual(["人员出现"], gone)
        self.assertEqual([{"label": "人员出现", "regions": ["门口"]}], new["focus_events"])
        self.assertEqual([{"start": "09:00", "end": "18:00"}], new["time_ranges"])
        self.assertEqual(["周六"], new["days"])
        _same, gone2 = ac.strip_counts(dict(ac.draft_default(), focus_events=["人员出现"]))
        self.assertEqual([], gone2, "本来没按个数算，就不能说成改过了")

    def test_pano_points_at_the_area_row_only_when_blocks_exist(self) -> None:
        with_blocks = dict(ac.draft_default(), focus_events=["人员出现"],
                           regions=[{"name": "门口", "bbox": [0.0, 0.0, 0.5, 0.5]}],
                           misread_hits=["misread_pano"])
        no_blocks = dict(with_blocks, regions=[])
        self.assertTrue(ac.risk_ways(with_blocks, "右上角有人提醒我")["point"])
        self.assertFalse(ac.risk_ways(no_blocks, "右上角有人提醒我")["point"],
                         "一块都没圈，就别指着那排块名说「点一块」")

    def test_the_count_button_is_not_chinese_on_a_foreign_screen(self) -> None:
        """动作句不在写法显示表里：不特判的话英文屏上这颗按钮是一串汉字。"""
        from api import intent
        self.assertEqual(["stop counting — alert whenever a person appears"],
                         intent._options_display([ac.RISK_COUNT_OFF], "en"))


class ModelSayGuardTest(unittest.TestCase):
    """模型写解释句的那道闸（12-10 他定：所有解释句交给模型，模板只作回落）。

    闸钉的是性质，不是字面：不许承诺、不许凭空造说法、结尾要有做得动的动作、
    外语屏不许混汉字、不许带内部记号。
    """

    _CAND = ("塘边人员出现", "鱼塘边有人")

    def test_a_plain_sentence_with_a_candidate_and_an_action_passes(self) -> None:
        got = ac.model_say_ok("这句我们听出几种可能，您选一个：塘边人员出现，或直接说要盯什么。",
                              candidates=self._CAND, lang="cn")
        self.assertIn("塘边人员出现", got, got)

    def test_promise_words_are_refused(self) -> None:
        for bad in ("我们保证不会漏报，您选一个：塘边人员出现",
                    "这句已经保存好了，您确认一下：塘边人员出现"):
            self.assertEqual("", ac.model_say_ok(bad, candidates=self._CAND, lang="cn"), bad)

    def test_invented_wording_is_refused(self) -> None:
        """候选里没有一个出现在句中 = 模型造了个说法给客户点，不能放出去。"""
        self.assertEqual("", ac.model_say_ok("这句听成有人在门口出现，您选一个或直接说。",
                                             candidates=self._CAND, lang="cn"))

    def test_no_action_no_pass(self) -> None:
        self.assertEqual("", ac.model_say_ok("这句我们听出几种可能：塘边人员出现。",
                                             candidates=self._CAND, lang="cn"),
                         "没有可点的动作、也没让客户说 —— 就是那句「请再看一遍说明」")

    def test_overlong_is_refused(self) -> None:
        self.assertEqual("", ac.model_say_ok("塘边人员出现" + "很长" * 60,
                                             candidates=self._CAND, lang="cn"))

    def test_foreign_screen_must_not_mix_chinese(self) -> None:
        self.assertEqual("", ac.model_say_ok("Pick one: 塘边人员出现, or say what to watch.",
                                             candidates=self._CAND, lang="en"))
        ok = ac.model_say_ok("Pick one: fish pond person, or say what to watch.",
                             candidates=("fish pond person",), lang="en")
        self.assertIn("fish pond person", ok, ok)

    def test_internal_tokens_never_reach_the_screen(self) -> None:
        self.assertEqual("", ac.model_say_ok("按 [[住址#1]] 设，您确认或改一下。",
                                             candidates=(), lang="cn"))

    def test_fallback_when_the_model_says_nothing_usable(self) -> None:
        self.assertEqual("模板句", ac.say_or_fall("", "模板句", lang="cn"))
        self.assertEqual("模板句", ac.say_or_fall("保证没问题，您选一个", "模板句", lang="cn"))


class WayOutMissingTriggerTest(unittest.TestCase):
    """回灌判据的落点（12-10 他照出来的「门被打开就通知我」：屏上只有方向话，没有备选）。

    模型自己标了「这是推断出来的」却没给「改成什么就能设」，跟这句属不属于变化族无关 ——
    这一条从前排在变化族那道闸后面，所以「门被打开」这种永远走不到回灌。
    """

    def test_inferred_without_alternative_refills_even_outside_the_change_family(self) -> None:
        cand = {"focus_events": ["门被打开"], "mute_events": [], "nearest": [], "gap": "",
                "inferred_events": ["门被打开"]}
        self.assertTrue(ac._way_out_missing("门被打开就通知我", cand),
                        "推断类没给替代 = 屏上只剩「当线索用」，必须回灌一次要它补")

    def test_inferred_with_alternative_is_not_refilled(self) -> None:
        cand = {"focus_events": ["门被打开"], "mute_events": [], "nearest": ["人员进入"],
                "gap": "", "inferred_events": ["门被打开"]}
        self.assertFalse(ac._way_out_missing("门被打开就通知我", cand),
                         "替代已经给了就别白烧一次调用")

    def test_distance_family_still_has_no_event_alternative(self) -> None:
        """绝对距离那一族的出路是「先框一块」，硬要模型填事件就是现编一个「人员出现」。"""
        cand = {"focus_events": ["车辆出现"], "mute_events": [], "nearest": [], "gap": "",
                "inferred_events": []}
        self.assertFalse(ac._way_out_missing("车离门太近就提醒我", cand))


class OpenStateWayOutTest(unittest.TestCase):
    """可开合物件那一族（12-10 他定的：降级给状态写法 + 挂精度说明，不拒）。

    DEV S-085/086/087 三行期望判定都是**能**，所以这一族不能走"拒+替代"；
    给的是**同一件事的状态写法**作可点替代，加一句我方量的精度说明。
    """

    def test_the_object_is_matched_by_longest_name_first(self) -> None:
        """「卷帘门」不能被「门」抢走：抢错就是把客户的卷帘门念成门。"""
        self.assertEqual(("卷帘门", "卷帘门开启"), ac.open_state_wording("卷帘门开启报警"))
        self.assertEqual(("柜门", "柜门开着"), ac.open_state_wording("柜门开了提醒"))
        self.assertEqual(("门", "门开着"), ac.open_state_wording("门被打开就通知我"))
        self.assertEqual(("后备箱", "后备箱开着"), ac.open_state_wording("车后备箱被打开提醒我"))

    def test_no_object_no_state_wording(self) -> None:
        """认不出物件就不给按钮：宁可不给，也不现编一个「人员出现」上去。"""
        self.assertEqual(("", ""), ac.open_state_wording("有人出现就提醒我"))
        self.assertEqual(("", ""), ac.open_state_wording("灯亮着提醒我"))

    def test_the_swap_moves_the_rule_not_the_other_objects(self) -> None:
        """换写法只换**同一个物件**那条，且换完不留重复、不碰别人的规则。"""
        e, gone = ac.open_state_swap({"focus_events": ["门被打开"]}, "门", "门开着")
        self.assertEqual((e["focus_events"], gone), (["门开着"], "门被打开"))
        # 卷帘门不能被「门」这条换掉（长名先配那一条道理的同一处）
        e2, gone2 = ac.open_state_swap({"focus_events": ["卷帘门被打开", "门被打开"]},
                                       "门", "门开着")
        self.assertEqual(e2["focus_events"], ["卷帘门被打开", "门开着"], e2)
        self.assertEqual(gone2, "门被打开")
        # 抽出来已经是状态写法：不换，也不给出路按钮（空按钮那条老规矩）
        e3, gone3 = ac.open_state_swap({"focus_events": ["门开着"]}, "门", "门开着")
        self.assertEqual((e3["focus_events"], gone3), (["门开着"], ""))
        # 同组里已经有那条状态写法：换完去重，不该出现两条「门开着」
        e4, _ = ac.open_state_swap({"focus_events": ["门开着", "门被打开"]}, "门", "门开着")
        self.assertEqual(e4["focus_events"], ["门开着"], e4)
        # 勿扰那一组同样要换（「门被打开不要提醒」也是这一族）
        e5, gone5 = ac.open_state_swap({"mute_events": [{"label": "门被打开", "regions": ["门口"]}]},
                                       "门", "门开着")
        self.assertEqual(e5["mute_events"], [{"label": "门开着", "regions": ["门口"]}], e5)
        self.assertEqual(gone5, "门被打开")

    def test_the_family_fires_on_both_the_label_and_the_sentence(self) -> None:
        self.assertIn("misread_open_state", ac.misread_keys(["门开着"], ""))
        self.assertIn("misread_open_state", ac.misread_keys(["门被打开"], "门被打开就通知我"))
        self.assertNotIn("misread_open_state", ac.misread_keys(["人员出现"], "有人出现提醒我"))

    def test_the_study_family_is_ruled_but_not_the_construction_one(self) -> None:
        """「学习/写作业/玩手机/看书」这一族挂 DEV 写好的那句；裸「作业」不收。

        12-10 回扫 107 句真语料照出来的：带裸「作业」那一条时，施工作业、高空作业车辆、
        作业人员、工地作业 四句全被咬进来 —— 把「学习和玩手机等姿态接近」挂在工地屏上是胡说。
        英文同理：`study` 与「书房」同形不收，`homework` 收。
        """
        for t in ("孩子在书桌前学习通知我", "小孩在写作业提醒我",
                  "孩子在玩手机通知我", "孩子在看书提醒我", "the kid is doing homework"):
            with self.subTest(text=t):
                self.assertIn("misread_study", ac.misread_keys([], t), t)
        for t in ("有施工作业就提醒我", "高空作业车辆进场通知我", "作业人员未戴安全帽提醒我",
                  "有人在工地作业提醒我", "someone in the study", "书房里有人出现提醒我"):
            with self.subTest(text=t):
                self.assertNotIn("misread_study", ac.misread_keys([], t), t)

    def test_the_inferred_caveat_never_calls_the_target_an_object(self) -> None:
        """推断类那句只说「这一条靠什么判」，不许给客户的对象冠名，也不与那颗推荐自相矛盾。

        12-13 现场：「没穿反光衣/工服通知我」落成「未穿反光衣人员出现」，屏上 ① 挂的是
        「这类不是直接认出的**动作或物件**」—— 那条规则的对象是人；而「这类不是…」与同屏
        那颗「（推荐）」并排，客户读成"你推荐了又说认不出"。12-11 刀二定的是**不点对象类别**
        （不回到按词表分流那条路），这一笔照旧不分类，只是不再给对象冠名：改说这一条
        不是照外形直接认出来的、要看画面里的样子与位置才能判。
        底稿钉死（配置屏与识别侧同一份，两处各写迟早漂）：
        """
        row = ac.REASON_TEXTS["event_caveat"]["zh"]
        for word in ("动作或物件", "物件", "动作", "这类不是"):
            self.assertNotIn(word, row, (word, row))
        self.assertIn("样子", row, row)
        self.assertIn("一张画面可能看错", row, row)
        # inferred = 模型自己标的那份「这些事件是按样子/位置推断的」（提示词第 9 条）：
        # 现场那句就是从这一路挂上来的，穿着那族不在中文词表里
        got = ac.caveat_for_draft({"focus_events": ["未穿反光衣人员出现"]}, "cn",
                                  "没穿反光衣/工服通知我", inferred=["未穿反光衣人员出现"])
        self.assertIn("未穿反光衣人员出现", got, got)
        self.assertNotIn("物件", got, got)
        # 12-11 那两条底不能因为这次改写又回来说不通的话：不点对象类别
        self.assertNotIn("人的姿态", row, row)

    def test_way_out_must_keep_the_wearing_qualifier(self) -> None:
        """降级候选不许丢掉「没穿/未戴」那层限定 —— 丢了就是换了个报警。

        现场（真打两轮 2/2）：模型 ``nearest`` 第一条是「人员出现」，屏上把它摆成可点的
        降级候选；点上去 = 任何人出现都报，客户要的那条反而没了。同族的另一件衣服照过。
        """
        self.assertTrue(ac.attribute_limited("未穿反光衣人员出现"))
        self.assertTrue(ac.attribute_limited("没戴安全帽人员出现"))
        self.assertFalse(ac.attribute_limited("人员出现"))
        self.assertTrue(ac.drops_attribute("人员出现", ["未穿反光衣人员出现"]))
        self.assertFalse(ac.drops_attribute("未穿工衣人员出现", ["未穿反光衣人员出现"]))
        self.assertFalse(ac.drops_attribute("人员出现", ["人员出现"]))     # 原写法没那层限定 → 不管

        block = ac.alternatives_block(
            {"nearest": ["人员出现", "未穿反光衣人员出现"],
             "gap": "单帧画面难以100%确认是否穿着"}, "cn",
            origins=["未穿反光衣人员出现"]) or {}
        self.assertEqual(block.get("options"), ["未穿反光衣人员出现"], block)

    def test_the_climb_family_needs_the_crossing_shape(self) -> None:
        """翻墙那一族只认越界那个形状；裸「爬」不收。

        12-13 现场：「蜗牛爬过来的时候通知我」落成的写法是「蜗牛出现」，句子里只有一个「爬」字，
        屏上 ① 那一格却挂出了甲方写给翻墙族的那句「画面远或不清楚时可能看不准；翻墙和站在墙边
        可能混」（真打两轮 2/2）—— 挂在蜗牛屏上就是胡说，与上面裸「作业」那条是同一把尺子。
        代价写明白：「有人爬过来了」现在不挂那句，漏挂只是少一句提示，错挂是把别族话术端上来。
        """
        for t in ("有人翻墙进院子提醒我", "小孩爬墙进来通知我", "有人攀爬围栏提醒我",
                  "有人从窗口爬进来提醒我", "someone climbing over the wall"):
            with self.subTest(text=t):
                self.assertIn("misread_climb", ac.misread_keys([], t), t)
        for t, labels in (("蜗牛爬过来的时候通知我", ["蜗牛出现"]),
                          ("蜗牛爬过来提醒我", ["蜗牛出现"]),
                          ("猫爬到架子上提醒我", ["猫出现"]),
                          ("有人爬过来了通知我", ["人员出现"]),
                          ("爬虫类动物出现提醒我", ["爬虫出现"])):
            with self.subTest(text=t):
                self.assertNotIn("misread_climb", ac.misread_keys(labels, t), t)

    def test_the_climb_caveat_is_the_clients_own_sentence(self) -> None:
        """真属于这一族时，那句甲方原文照挂，一个字都不改写。"""
        got = ac.misread_note(["人员翻越"], "有人翻墙进院子提醒我", "cn")
        self.assertIn("翻墙和站在墙边可能混", got, got)
        self.assertNotIn("蜗牛", got, got)

    def test_the_study_caveat_is_the_clients_own_sentence(self) -> None:
        """那句是甲方 DEV 原文，不许我方改写（「学习和玩手机等姿态接近，可能混淆，请留意」）。"""
        got = ac.misread_note(["儿童在书桌前学习"], "孩子在书桌前学习就提醒我", "cn")
        self.assertIn("学习和玩手机等姿态接近，可能混淆，请留意", got, got)

    def test_the_prompt_keeps_the_behavior_in_the_label(self) -> None:
        """提示词第 6 条那段"行为也要留在写法里"要在渲染出来的正文里。

        钉这一句的理由：12-10 台上 18 跑实测，模型把「在书桌前学习/写作业」稳定地抹平成
        「儿童出现」（玩手机、看书反而保得住）—— 第 6 条当时只管住**对象**，没管住**行为**，
        抹平之后还标 `approximate`，于是多问一句「这条按哪个说法设」、出路给出「人员进入」
        这种与这句无关的写法。DEV 那行要的是**直接设（回显确认）**、念的是他说的行为。
        """
        body = ac._intent_system(ac.merge_draft(ac.draft_default(), {}), None)
        self.assertIn("行为也要原样留在写法里", body)
        self.assertIn("不是「儿童出现」", body)

    def test_the_caveat_says_state_not_the_moment(self) -> None:
        got = ac.misread_note(["门被打开"], "门被打开就通知我", "cn")
        self.assertIn("这一帧里的状态", got, got)
        self.assertIn("玻璃反光", got, got)
        # 出处是我方量的，不是宏视写的：这句不许变成承诺
        self.assertNotIn("保证", got, got)


class DoableLabelInSameSentenceTest(_Clean):
    """模型说「能设」却把判不了的那层写进标签时，用**同一句里那条能设的**降级并留痕。

    DEV A-035「增氧机停了/水面有漂浮物」期望：「水面有漂浮物能识别，不过『增氧机停了』是
    设备运行状态，单张画面判断不了」+ 建议「水面出现漂浮物就提醒您」。
    出路仍全部来自模型这份输出：我方只摘掉踩尺子的那条，不建映射表、不凭空起写法
    （12-08 收回过"用写死的出路起草稿"那一招，理由是不分主体）。
    """

    def test_the_doable_label_in_the_same_sentence_becomes_the_draft(self) -> None:
        async def fake(message, draft=None, pending=None, **kw):
            return {"understood": True, "supported": True,
                    "focus_events": ["增氧机停止", "水面漂浮物出现"], "mute_events": [],
                    "mute_abstract": False, "time_range": None, "time_ranges": [],
                    "region": None, "nearest": [], "gap": "设备运行状态需推断"}

        ctx = {"text": "增氧机停了/水面有漂浮物", "lang": "cn"}
        with mock.patch.object(ac, "extract_intent", fake):
            got = asyncio.run(st.understand(ctx))
        self.assertTrue(got.ok, got.error)
        labels = ac.rule_labels(got.data["draft"]["focus_events"])
        self.assertIn("水面漂浮物出现", labels, labels)
        self.assertNotIn("增氧机停止", labels, "踩尺子那条不该留在规则里")
        self.assertIn("水面漂浮物出现", got.data["draft"]["approximate"],
                      "降级来的写法必须挂『这条不是你原话』")

    def test_no_candidate_means_still_a_dead_end(self) -> None:
        """整句没有能设的对象时不硬造：照旧走那句「说一下要盯什么」。"""
        async def fake(message, draft=None, pending=None, **kw):
            return {"understood": True, "supported": True, "focus_events": ["增氧机停止"],
                    "mute_events": [], "mute_abstract": False, "time_range": None,
                    "time_ranges": [], "region": None, "nearest": [], "gap": ""}

        ctx = {"text": "增氧机停了告诉我", "lang": "cn"}
        with mock.patch.object(ac, "extract_intent", fake):
            got = asyncio.run(st.understand(ctx))
        self.assertFalse(got.ok, got.data)

    def test_device_state_words_are_change_class(self) -> None:
        """「停止 / 停掉」与「停了」是同一件事的两种写法（12-08 主动/被动同形那条，反过来也成立）。"""
        for said in ["增氧机停止提醒我", "设备停掉就提醒", "传送带停止就报"]:
            self.assertEqual(ac.unreadable_change(said)[1], "change", said)

    def test_a_bare_abnormal_claim_is_subjective(self) -> None:
        # DEV N-003 原话：「异常」没有统一的画面标准
        self.assertEqual(ac.unreadable_change("牲畜有异常就提醒")[1], "subjective")


class OtherElementStillAskedTest(_Clean):
    """句子里还有别的要素（指了一处、说了"这个时间段"）→ 那是**在设规则**，该追问而不是回做不到。

    DEV 四行期望摆在这儿：S-060「这个时间段内不用通知我」与 S-075「我只想看这块，别的地方不用管」
    期望判定都是**能**、系统动作是「追问后设」；而 S-047「工作日早上」、S-053「中英文混输的提醒设置」
    整句除了时间/场景什么都没有，才是当场问一句。
    """

    def _run(self, text, ext):
        async def fake(message, draft=None, pending=None, **kw):
            return ext

        ctx = {"text": text, "lang": "cn"}
        with mock.patch.object(ac, "extract_intent", fake):
            return asyncio.run(st.understand(ctx))

    def test_a_pointed_area_falls_through_to_the_event_question(self) -> None:
        ext = {"understood": True, "supported": False, "focus_events": [], "mute_events": [],
               "mute_abstract": False, "nearest": [], "gap": "要有人员名单", "summary": ""}
        got = self._run("我只想看这块，别的地方不用管", ext)
        self.assertTrue(got.ok, got.error)
        draft = got.data["draft"]
        # 12-12 改的这一格：指了一处先问那一处（是哪一块 / 要不要按整张画面），
        # 对象那一问排在它后面 —— 这句缺的是能指的落点，不是"要盯什么"的清单。
        # 这条测线钉的性质没变：**是在设规则，该追问**，不是回「做不到」。
        said = "我只想看这块，别的地方不用管"
        self.assertEqual(ac.ASK_REGION_WHOLE, ac.ambiguity_kind(draft, said), draft)
        # 对象那一问不能被这一问吞掉：他把区域那格答了（「整张画面都算」）之后，还得问要盯什么
        self.assertEqual(ac.ASK_EVENTS,
                         ac.ambiguity_kind(dict(draft, region_whole_ok=True), said))

    def test_a_pointed_period_does_the_same(self) -> None:
        ext = {"understood": True, "supported": False, "focus_events": [], "mute_events": [],
               "mute_abstract": False, "nearest": [], "gap": "", "summary": ""}
        got = self._run("这个时间段内不用通知我", ext)
        self.assertTrue(got.ok, got.error)
        self.assertEqual(ac.ambiguity_kind(got.data["draft"], "这个时间段内不用通知我"),
                         ac.ASK_EVENTS)

    def test_a_period_word_alone_counts_as_another_element(self) -> None:
        """「工作日早上」有生效日没对象 —— 客户是在设规则，交回追问那一问（DEV S-047 期望=能）。"""
        ext = {"understood": False, "supported": False, "focus_events": [], "mute_events": [],
               "mute_abstract": False, "nearest": [], "gap": "", "summary": ""}
        got = self._run("工作日早上", ext)
        self.assertTrue(got.ok, got.error)
        self.assertEqual(ac.ambiguity_kind(got.data["draft"], "工作日早上"), ac.ASK_EVENTS)

    def test_a_sentence_with_nothing_at_all_is_still_a_dead_end(self) -> None:
        """整句既没对象、也没时间/区域/环境线索（「提醒我一下」）→ 当场问一句，不再多打模型。"""
        ext = {"understood": False, "supported": False, "focus_events": [], "mute_events": [],
               "mute_abstract": False, "nearest": [], "gap": "", "summary": ""}
        got = self._run("提醒我一下", ext)
        self.assertFalse(got.ok)
        self.assertIn("说一下要盯什么", str(got.error))

    def test_the_pointing_rulers_do_not_over_fire(self) -> None:
        for said in ["有人进店里提醒我", "门口有人就报", "晚上10点以后有人出现提醒我"]:
            self.assertFalse(ac.time_pointing(said), said)
            self.assertFalse(ac.region_pointing(said), said)

class EmptyInputTest(_Clean):
    """「1234567890」「？？？」这种整句没有可解析内容的：当场问一句，一次模型都不打。

    DEV N-043/N-045 两行期望就是这个；以前要送进模型等它回「这不是一个事件」。
    「4个」「全天」是追问的回答，不是空输入 —— 收得太宽会把答完的那一步拦死。
    """

    def test_digits_alone_are_answered_without_a_call(self) -> None:
        boom = mock.AsyncMock(side=AssertionError("空输入不该打模型"))
        with mock.patch.object(ac, "extract_intent", boom):
            got = asyncio.run(st.understand({"text": "1234567890", "lang": "cn", "turn": 1}))
        self.assertEqual(boom.call_count, 0, boom.call_args_list)
        self.assertFalse(got.ok)
        self.assertIn("说一下要盯什么", str(got.error))

    def test_punctuation_alone_is_the_same(self) -> None:
        self.assertTrue(ac.said_nothing("？？？/。。。"))

    def test_other_scripts_are_not_empty_input(self) -> None:
        """判据是「有没有任何文字的字母」，不是「有没有汉字或英文字母」。

        俄语/泰语/阿拉伯语整句以前都被这把尺子当成空输入，当场挡在抽取之前（外语屏永远
        进不了那一问的正题）；数字、标点、表情仍算没说。
        """
        for said in ("нет людей", "никого нет", "ไม่มีคน", "أحد ظهر", "выключи камера"):
            self.assertFalse(ac.said_nothing(said), said)
        for empty in ("？？？", "1234567890", "12:00-14:00", "🔥🔥"):
            self.assertTrue(ac.said_nothing(empty), empty)

    def test_an_answer_to_a_question_is_not_empty_input(self) -> None:
        for said in ["4个", "全天", "门口出现人员"]:
            self.assertFalse(ac.said_nothing(said), said)

class NonConfigSentenceTest(_Clean):
    """「今天天气怎么样」这类句子：零调用当场答，且**不许把正常需求一起收进来**。

    12-10 实测的教训：这一档接上之后，六句话全部等到 120 秒回 running —— 出口里引用了一个
    本模块没导入的名字，抛 NameError 被流程当成失败反复重投。测线当时全绿，因为**没有一条
    走到这一档**。所以这里第一条钉的就是"零调用 + 当场挂起"，不是事后查日志。
    """

    def test_a_weather_question_is_answered_without_a_model_call(self) -> None:
        boom = mock.AsyncMock(side=AssertionError("这一档不该打模型"))
        with mock.patch.object(ac, "extract_intent", boom):
            with self.assertRaises(st.FlowSuspend) as box:
                asyncio.run(st.understand({"text": "今天天气怎么样", "lang": "cn", "turn": 1}))
        self.assertEqual(boom.call_count, 0, boom.call_args_list)
        self.assertIn("不是在给这台设备设提醒", box.exception.reason)

    def test_a_display_switch_sentence_is_the_same_tier(self) -> None:
        self.assertEqual(ac.non_config_said("我切到四画面，刚才全景设的也跟着过去吧"), "切到四画面")
        self.assertEqual(ac.non_config_said("这个月一共报了几次警"), "一共报了")

    def test_a_real_rule_sentence_is_never_swept_in(self) -> None:
        for said in ["有人进店里提醒我", "有人进店里怎么样", "门口有人就报",
                     "有人出现就提醒我，别每次都报"]:
            self.assertEqual(ac.non_config_said(said), "", said)
            self.assertFalse(ac.is_capability_question(said), said)

class RulerBackscanTest(_Clean):
    """12-10 对着 DEV 那页复查两把尺子的边界，钉住"别把同族说法判成两种结果"。

    - 变化类：裸「经过 / 通过 / 路过」与清单里的「人员进入 / 车辆离开」同族，单帧看得见
      （S-040/S-041/S-059 期望判定是能）；「走过 / 跑过 / 穿过」仍是要轨迹；
      「门被打开」是状态（S-087 期望=能），而「被拿走 / 位置变化」确实是前后两帧的事。
    - 环境类勿扰：「光影变化」「天气变化」说的是画面环境，不是目标被挪动（S-079 期望=能）。
    """

    def test_passing_by_words_are_not_rejected_as_change(self) -> None:
        for said in ["有车辆经过通知我", "路过的人都提醒我", "白天路过的车和人都别推",
                     "有人通过闸机提醒我"]:
            self.assertEqual(ac.unreadable_change(said), ("", ""), said)

    def test_a_run_of_frames_still_is(self) -> None:
        # 「走过 / 跑过 / 穿过」说的是一段位移，落在 change 那一档（要靠前后两帧）；
        # 12-10 只摘掉了裸「经过 / 通过 / 路过」，这三个没动
        for said in ["那人走过院子提醒我", "有人跑过走廊就报", "从他身边穿过提醒我"]:
            self.assertEqual(ac.unreadable_change(said)[1], "change", said)

    def test_a_door_state_is_not_a_change(self) -> None:
        self.assertEqual(ac.unreadable_change("门被打开就通知我"), ("", ""))
        self.assertEqual(ac.unreadable_change("后备箱开着提醒我"), ("", ""))

    def test_a_moved_object_still_is_a_change(self) -> None:
        for said in ["东西被人拿走提醒我", "货架上的物品位置变化了提醒我", "购物袋被移动通知我"]:
            self.assertEqual(ac.unreadable_change(said)[1], "change", said)

    def test_environment_change_words_are_not_a_change(self) -> None:
        for said in ["光影变化不用报", "天气变化不用报", "树影晃动别吵我"]:
            self.assertEqual(ac.unreadable_change(said)[0], "", said)

    def test_the_environment_mute_word_list_covers_them(self) -> None:
        self.assertTrue(ac.is_abstract_mute(["光影变化"]))
        self.assertTrue(ac.is_abstract_mute(["树影晃动"]))
        self.assertFalse(ac.is_abstract_mute(["人员出现"]))

class CountGoesToFieldTest(_Clean):
    """12-10 定的这一格：数字归 ``count``，写法只放主体与状态。

    数字长在写法里，同一条规则每答一次就换一个名字（实测答「4个」出过 4人出现 /
    4个出现 / 4个scene出现 三种），宏视那边历史命中与阈值全断；没主体的那种存下去
    还是一条永远不响的规则。
    """

    _rule = [{"label": "多人出现", "count": {"mode": "至少", "need": 4, "base": "人"}}]

    def test_the_number_is_read_from_the_field_not_the_wording(self) -> None:
        self.assertEqual(ac.rule_thresholds(self._rule),
                         {"多人出现": {"mode": "至少", "need": 4, "base": "人"}})
        self.assertEqual(ac.rule_labels(self._rule), ["多人出现"], "写法里不该有数字")

    def test_a_plain_string_rule_still_has_no_threshold(self) -> None:
        """老形状（纯字符串）零变化：没这一格就等于没阈值，回包与今天相同。"""
        self.assertEqual(ac.rule_thresholds(["人员出现"]), {})

    def test_a_bad_shape_is_dropped_not_guessed(self) -> None:
        self.assertEqual(ac.rule_thresholds(
            [{"label": "人员出现", "count": {"mode": "大约", "need": 0, "base": "外"}}]), {})

    def test_the_confirm_sentence_reads_the_field(self) -> None:
        got = ac.confirm_text({"focus_events": self._rule, "mute_events": [],
                               "time_ranges": []}, "cn")
        self.assertIn("多人出现（至少4人）", got, got)
        self.assertNotIn("按 3 人及以上算", got, "阈值已经定了，那句「没给准数」该整段退场")

    def test_the_config_threshold_beats_the_model_answer(self) -> None:
        """个数由代码按 base 数：配置说至少 4，模型说至少 99 也不压。"""
        per = {"detected_events": ["人员出现"],
               "rule_hits": [{"rule": "多人出现", "kind": "focus", "hit": True,
                              "basis": "人员出现",
                              "count": {"mode": "至少", "need": 99, "base": "人"}}],
               "targets": [{"label": "人", "base": "人", "bbox": [0, 0, .1, .1]} for _ in range(5)]}
        self.assertEqual(ac.match(per, {"focus_events": self._rule, "mute_events": []},
                                 )["focus_hit"], ["多人出现"])

class CountAnswerKeepsSubjectTest(_Clean):
    """答数量那一问不能把主体答丢（12-09 他问的「4个啥？对象不齐如何能做标签？」）。

    「有很多人的时候通知我」→ 草稿是「多人出现」；答「4个」后模型给过三种写法：
    「4人出现」（对）、「4个出现」（没主体）、「4个scene出现」（把 Schema 的键当词吐出来）。
    后两种存下去就是一条永远不会命中的规则，而且宏视那边没人报错。
    """

    def test_a_bare_number_answer_keeps_the_subject(self) -> None:
        got, fixed = ac.reseat_count_subject(
            dict(ac.draft_default(), focus_events=["4个出现"]), ["多人出现"])
        self.assertEqual(got["focus_events"], ["4个人出现"], got)
        self.assertEqual(fixed, ["4个出现"], fixed)

    def test_an_internal_token_is_not_a_subject(self) -> None:
        self.assertEqual(ac.subject_of("4个scene出现"), "", "Schema 的键不算主体")
        self.assertEqual(ac.subject_of("targets出现"), "", "同上")
        got, _ = ac.reseat_count_subject(
            dict(ac.draft_default(), focus_events=["4个scene出现"]), ["多人出现"])
        self.assertEqual(got["focus_events"], ["4个人出现"], got)

    def test_a_foreign_word_is_still_a_subject(self) -> None:
        """外语会话里真的英文对象要留住，别一刀切当噪声（forklift 是主体，scene 不是）。"""
        self.assertEqual(ac.subject_of("forklift进场"), "forklift进场")

    def test_nothing_is_deleted_when_there_is_no_subject_to_borrow(self) -> None:
        """补不出主体时原样留着：静默删掉客户刚设的那格比留着更难查。"""
        got, _ = ac.reseat_count_subject(
            dict(ac.draft_default(), focus_events=["4个出现"]), [])
        self.assertEqual(got["focus_events"], ["4个出现"], got)

    def test_the_field_survives_a_later_answer(self) -> None:
        """答完时段那一问，阈值还在：上一轮已经落好的 ``count`` 不能被这一句的重述抹掉。"""
        base = dict(ac.draft_default(),
                    focus_events=[{"label": "人员出现",
                                   "count": {"mode": "至少", "need": 3, "base": "人"}}],
                    time_said=True)
        merged = ac.merge_draft(base, {"focus_events": ["人员出现"],
                                       "time_ranges": [{"start": "22:00", "end": "08:00"}]})
        self.assertEqual(ac.rule_thresholds(merged["focus_events"]),
                         {"人员出现": {"mode": "至少", "need": 3, "base": "人"}}, merged)

    def test_a_bare_number_answer_is_recognised_as_such(self) -> None:
        """「3个」「超过5」是在回答数量那一问；「全天」「门口出现人员」不是。

        续跑那一轮 ``kind`` 是拿当前草稿重算的 —— 模型把写法换掉之后草稿已经不模糊，
        只看 ``kind`` 就永远进不了落 ``count`` 那一步（12-10 实测整格消失）。
        """
        for said in ["3个", "超过5", "至少 8 辆", "4"]:
            self.assertTrue(ac.is_bare_count_answer(said), said)
        for said in ["全天", "门口出现人员", "有人进店里提醒我", "晚上10点到早上8点"]:
            self.assertFalse(ac.is_bare_count_answer(said), said)

class SecondWindowAddsTest(_Clean):
    """「周五8到20点**也**需监控」是再加一段，不是把上一句那段换掉（12-09 他拍的）。

    12-08 那条只做了「一句里几段」；跨句追加那一路实测会把前一段顶没，客户看到的
    是一条只剩周五的规则。追加还是替换由模型判（第 9 条 ``time_append``），代码只做
    并集、去重、上限三段的算术。
    """

    _base = {"start": "07:00", "end": "20:00"}

    def _d(self) -> dict:
        return dict(ac.draft_default(), time_ranges=[self._base],
                    days=["周六", "周日"], time_said=True)

    def test_an_add_word_appends_the_second_window(self) -> None:
        got = ac.merge_draft(self._d(), {"time_ranges": [{"start": "08:00", "end": "20:00"}],
                                        "days": ["周五"], "time_append": True})
        self.assertEqual(ac.windows_of(got), [self._base,
                                             {"start": "08:00", "end": "20:00"}], got)
        self.assertEqual(got["days"], ["周五", "周六", "周日"], got)

    def test_a_replace_word_still_replaces_the_whole_window(self) -> None:
        """「改成/只要/就设」那一路行为与今天逐字相同：整份以这句为准。"""
        got = ac.merge_draft(self._d(), {"time_ranges": [{"start": "08:00", "end": "20:00"}],
                                        "days": ["周五"]})
        self.assertEqual(ac.windows_of(got), [{"start": "08:00", "end": "20:00"}], got)
        self.assertEqual(got["days"], ["周五"], got)

    def test_the_same_window_twice_is_one_window(self) -> None:
        got = ac.merge_draft(self._d(), {"time_ranges": [self._base], "time_append": True})
        self.assertEqual(ac.windows_of(got), [self._base], got)

    def test_a_fourth_window_is_said_not_swallowed(self) -> None:
        """并到第四段时留前三段，但溢出那一格要记下来由确认屏说破（与一句内四段同一条路）。"""
        extra = [{"start": f"{h:02d}:00", "end": f"{h:02d}:30"} for h in (9, 10, 11)]
        got = ac.merge_draft(self._d(), {"time_ranges": extra, "time_append": True})
        self.assertEqual(len(ac.windows_of(got)), ac.TIME_RANGE_MAX, got)
        self.assertEqual(got["time_overflow"], 1, got)

class OperationAskTest(unittest.TestCase):
    """「能不能发张图片圈出来这块」这一类：在要我方做一个操作，不是问画面能力。

    12-10 他照出来的那句「这句回复的话和客户问的话毫无关系」——裸「能不能」谁沾上都算
    问能力，于是回了一整段「看不看得到」。判据要看那个线索**管的是谁**。
    """

    def test_asking_for_an_operation_is_not_a_capability_question(self) -> None:
        for s in ("能不能发张图片圈出来这块", "能不能帮我圈一下这块", "这张图能不能重新圈一块"):
            with self.subTest(s=s):
                self.assertTrue(ac.operation_ask_said(s), s)
                self.assertFalse(ac.is_capability_question(s), s)

    def test_asking_what_the_camera_sees_is_still_a_capability_question(self) -> None:
        for s in ("货架下面有人能看到吗", "能不能看到门口", "你能识别烟吗"):
            with self.subTest(s=s):
                self.assertFalse(ac.operation_ask_said(s), s)
                self.assertTrue(ac.is_capability_question(s), s)

    def test_an_ordinary_rule_sentence_is_neither(self) -> None:
        self.assertFalse(ac.operation_ask_said("门口有人出现就提醒我"))
        self.assertFalse(ac.is_capability_question("门口有人出现就提醒我"))

    def test_how_do_i_draw_it_is_the_same_operation_ask(self) -> None:
        """不带「能不能」的直接问法（怎么 / 如何 / 怎样）是同一件事，12-10 补的这一段。

        宾语在前那种语序（「怎么把这块圈出来」）也要接住：动词后面什么都不剩，
        只按"动词+名词"那半条量会漏，屏上回的是「这句不是在给这台设备设提醒」。
        """
        for s in ("怎么把这块圈出来", "如何重新圈一个区域", "怎样框出门口那块",
                  "能不能把这块画个框"):
            with self.subTest(s=s):
                self.assertTrue(ac.operation_ask_said(s), s)

    def test_asking_for_a_picture_to_look_at_is_the_other_one(self) -> None:
        """「把那张图发我看看 / 截个图给我」方向朝客户：我方只收图不发图，答案不是"能这么做"。"""
        for s in ("能不能把那张图发我看看", "能不能截个图给我", "把画面发给我看看",
                  "截图给我看一下"):
            with self.subTest(s=s):
                self.assertTrue(ac.send_to_me_said(s), s)
                self.assertFalse(ac.operation_ask_said(s), s)

    def test_send_to_me_does_not_swallow_remind_me(self) -> None:
        """「发我」不裸认：「有人出现就发我看看」里的"发我"就是"提醒我"，那是设规则那句。"""
        for s in ("有人出现就发我看看", "有快递到了发我", "门口有人出现就提醒我"):
            with self.subTest(s=s):
                self.assertFalse(ac.send_to_me_said(s), s)

    def test_polite_can_still_reaches_the_rule_path(self) -> None:
        """裸「能不能」从问能力那张表里摘掉了：在设规则的句子不能被一段能力说明盖住。

        这两句是 12-10 台上扫出来的最伤的两条 —— 「换成晚上九点」是改时段、
        「不要夜里提醒」是设勿扰，客户拿到的却是一整段「画面里的人或车没被完全挡住就能认出来」。
        """
        for s in ("能不能换成晚上九点以后", "能不能不要夜里提醒", "能不能把时间改成早上七点"):
            with self.subTest(s=s):
                self.assertFalse(ac.is_capability_question(s), s)


class KeepTheUsersOwnNounTest(_Clean):
    """客户说的对象原样留在写法里，不往上归（甲方定的「保留客户原意」，12-09 他又强调过）。

    清单那 7 格是**给人看的显示映射**，不是落库的取值域：「狗子过来不提醒」以前落成
    「宠物出现」，猫也跟着不提醒 —— 那是我方替他把范围放大。
    这一格钉的是程序侧那条兜得住的形状：原样落、且不会因为"清单里没有"被摘掉。
    """

    def test_a_lower_wording_is_not_swallowed_by_its_upper_one(self) -> None:
        d = draft(focus_events=[], mute_events=["狗出现"])
        self.assertEqual(ac.ambiguity_kind(d, "狗子过来不提醒"), "",
                         "「狗出现」清单里没有，不该因此再问一句或判不成")
        self.assertEqual(ac.rule_labels(d["mute_events"]), ["狗出现"], d)

    def test_an_off_list_label_survives_the_cleaning(self) -> None:
        kept, bad = ac.clean_events(["狗出现", "三轮车出现", "牛出现"])
        self.assertEqual(kept, ["狗出现", "三轮车出现", "牛出现"], bad)
        self.assertEqual(bad, [])

    def test_the_upper_word_still_works_when_that_is_what_he_said(self) -> None:
        # 客户自己说「宠物」，落「宠物出现」是对的 —— 这条不是把映射一刀切掉
        d = draft(focus_events=[], mute_events=["宠物出现"])
        self.assertEqual(ac.rule_labels(d["mute_events"]), ["宠物出现"], d)

class ConfirmScreenSaysOneAreaThing(_Clean):
    """12-09 UAT N-014：确认屏那一行关于区域**只有一种说法**。

    他当场的话更直接：「只圈了一块你把所有都列出来，不知道是啥干啥的；全图不就是代表整块
    区域吗，为啥还把里面的区域显示出来？」—— 所以：没挂到规则上的块，一个名字都不念；
    挂上了就只念挂上的那几个，不再补一句限定。判定本来就读的是绑定（``bound_blocks``），
    念没生效的名字只会制造"以哪个为准"。
    """

    def _draft(self, focus, regions):
        return {"scene": "商铺/门店", "focus_events": focus, "mute_events": [],
                "time_ranges": [{"start": "22:00", "end": "08:00"}], "regions": regions}

    def test_unbound_draws_are_not_listed_at_all(self) -> None:
        boxes = [{"name": "入户门", "bbox": [0.1, 0.1, 0.4, 0.5]},
                 {"name": "鞋架区域", "bbox": [0.5, 0.1, 0.9, 0.5]}]
        zh = ac.confirm_text(self._draft(["人员进入"], boxes), "cn")
        self.assertNotIn("检测区域：", zh, f"没挂上的块名还在这行里：{zh}")
        self.assertIn("整张画面都算", zh, zh)
        self.assertEqual(ac.confirm_text(self._draft(["人员进入"], []), "cn").count("区域"), 0,
                         "一块都没圈时，这一屏不该出现任何区域说法")

    def test_bound_areas_are_listed_without_a_second_statement(self) -> None:
        boxes = [{"name": "入户门", "bbox": [0.1, 0.1, 0.4, 0.5]},
                 {"name": "鞋架区域", "bbox": [0.5, 0.1, 0.9, 0.5]}]
        focus = [{"label": "人员进入", "regions": ["入户门"]}]
        zh = ac.confirm_text(self._draft(focus, boxes), "cn")
        self.assertIn("检测区域：入户门", zh, zh)
        self.assertNotIn("鞋架区域", zh, f"这条规则没挂的那块不该出现在这一行：{zh}")
        self.assertNotIn("整张画面都算", zh, "既然挂了区域，就不该再说整张画面")


class IdentifyShapeTest(unittest.TestCase):
    """问句这一族分三档，且**存不存只由那把中文尺子判**（模型只负责给可设的说法）。

    12-10 他这两句连着定的：「根据不同的情况去分类处理，不要一并打死」
    （→ `identify` 那一档给可点候选）与「我要引导按可以设置的方向去讲…就是不要回那个默认的话术」
    （→ 问能力那一路也带候选，候选从他话里的对象与地点取）。
    """

    def test_the_signal_value_domain_carries_the_new_tier(self) -> None:
        """`identify` 必须在值域里：不在的话 `_word_signal` 把它当"没给"，那一档整条失效。"""
        self.assertIn("identify", ac._SIGNAL_WORDS["intent_kind"])
        self.assertTrue(ac.identify_ask({"intent_kind": "identify"}))
        self.assertFalse(ac.identify_ask({"intent_kind": "ask"}))

    def test_a_question_is_still_a_question_whatever_the_model_extracts(self) -> None:
        """尺子认得出的问句：模型就算抽出了事件，也**不许**存下来（判据不挂在模型那一格上）。"""
        ext = {"intent_kind": "set", "focus_events": ["门口有人出现"]}
        for t in ("能不能看到门口", "货架下面有人能看到吗"):
            with self.subTest(text=t):
                self.assertTrue(ac.capability_ask(ext, t), t)

    def test_the_what_is_it_questions_are_decided_by_the_model(self) -> None:
        """「是货车还是叉车」「门口那个是啥」中文尺子**不判**：这两句归模型那一档。

        钉这一条是因为它决定成本与失效面：尺子不认 → 每句都要打一次模型才拿得到候选；
        而模型要是回 `set`，这句就会被抽成一条规则存下来（不是"只答不存"）。
        """
        for t in ("是货车还是叉车", "门口那个是啥"):
            with self.subTest(text=t):
                self.assertFalse(ac.capability_ask({"intent_kind": "set"}, t), t)
                self.assertTrue(ac.capability_ask({"intent_kind": "identify"}, t), t)

    def test_an_imperative_rule_sentence_is_not_a_question(self) -> None:
        for t in ("门口有人出现就提醒我", "有人进院子提醒我"):
            with self.subTest(text=t):
                self.assertFalse(ac.capability_ask({"intent_kind": "set"}, t), t)


if __name__ == "__main__":
    unittest.main(verbosity=2)


class IsOrNotQuestionTest(unittest.TestCase):
    """「是不是 / 有没有」裸挂着谁沾上都算问视野（12-10 他对着「是不是小偷」照出来的）。

    他那句：「这种提示压根和『帮我判断这个人是不是小偷』没有半点关联」——
    客户问的是**身份/意图**，屏上回的是一整段「画面里的人或车没被完全挡住就能认出来」。
    与「能不能」同一道理改成邻近绑定：那两个词后面要紧跟**画面里看得见的状态**才算问能力。
    """

    def test_visible_states_are_still_capability_questions(self) -> None:
        for t in ("门是不是开着", "货架下面是不是有人", "卷帘门是不是关着",
                  "能不能看到门口"):
            with self.subTest(text=t):
                self.assertTrue(ac.is_capability_question(t), t)

    def test_a_looser_word_order_falls_to_the_model_tier(self) -> None:
        """「有没有人在门口」中文尺子不认（词序是「人在」不是「有人」），由模型那一档接住。

        台上实测这一句走的是能力屏 + 候选（门口有人出现 / 人员进入门口），不算漏。
        """
        self.assertFalse(ac.is_capability_question("有没有人在门口"))
        self.assertTrue(ac.capability_ask({"intent_kind": "ask"}, "有没有人在门口"))

    def test_identity_and_intent_questions_are_not(self) -> None:
        """问身份、问意图、问真假不是问视野：落回抽取，由"意图判不了"那一族给联想替代。"""
        for t in ("帮我判断这个人是不是小偷", "这个人是不是小偷", "他是不是在偷懒",
                  "这个人是不是保安", "是不是着火了"):
            with self.subTest(text=t):
                self.assertFalse(ac.is_capability_question(t), t)
        # 其中两句话里说的事画面确实给不出依据 —— 尺子认得出来，走的是降级+联想那一屏
        self.assertEqual("subjective", ac.unreadable_change("帮我判断这个人是不是小偷")[1])
        self.assertEqual("subjective", ac.unreadable_change("他是不是在偷懒")[1])



class StudyDowngradeTest(unittest.TestCase):
    """「学习/写作业」这一族：默认那条给判得了的，其余连着原话摆成可点的（12-10 他定的）。

    他那三句连着定的：先答「算能判」，再改口「按这种方式：说破判不了、先按降级那条设」，
    最后「或者儿童玩手机或儿童看书都可以，反正是让客户选有啥关系？」
    —— 落点是**不替客户定死哪条对**，但默认必须是真会响的那条。
    """

    def test_the_behavior_strip_keeps_a_place_and_drops_otherwise(self) -> None:
        self.assertEqual("儿童在书桌前", ac.study_downgrade("儿童在书桌前学习"))
        self.assertEqual("儿童在客厅", ac.study_downgrade("儿童在客厅写作业"))
        # 剥完只剩对象 → 不换：那等于把"在学什么"换成"有个小孩"，比原样设更糟
        self.assertEqual("", ac.study_downgrade("儿童学习"))
        # 不是这一族的不碰
        self.assertEqual("", ac.study_downgrade("儿童玩手机"))

    def test_the_first_model_alternative_becomes_the_default(self) -> None:
        """模型给的第一条联想写法直接当默认（12-10 他定的门槛：「不太离谱就行」）。"""
        e, old, rest = ac.study_swap(
            {"focus_events": ["儿童在书桌前学习"], "nearest": ["儿童玩手机", "儿童看书"]},
            "孩子在书桌前学习就提醒我")
        self.assertEqual(e["focus_events"], ["儿童玩手机"], e)
        self.assertEqual(old, "儿童在书桌前学习")
        self.assertEqual(rest, ["儿童看书", "儿童在书桌前学习"], rest)

    def test_an_associated_place_is_allowed_as_the_default(self) -> None:
        """「写作业」联想出「儿童在书桌前」：地点是他那句带出来的，**不再当离谱挡掉**。

        上一版这里挡过（方位词必须原话说过），他这句把门槛定死了：
        「只要依据客户的输入去联想，只要不太离谱就行」—— 错了客户看着不对就不选。
        """
        e, old, rest = ac.study_swap(
            {"focus_events": ["儿童写作业"], "nearest": ["儿童在书桌前", "儿童玩手机"]},
            "小孩在写作业提醒我")
        self.assertEqual(e["focus_events"], ["儿童在书桌前"], f"联想出来的第一条该当默认：{e}")
        self.assertEqual(rest, ["儿童玩手机", "儿童写作业"], rest)

    def test_a_bare_object_is_never_the_default(self) -> None:
        """唯一还挡的底线：光对象名（「儿童」）当不了默认——设上去比客户原话还宽。

        那不是引导，是把需求换掉了。它照样出现在可点那一排，客户要就点。
        """
        e, old, rest = ac.study_swap(
            {"focus_events": ["儿童写作业"], "nearest": ["儿童在书桌前", "儿童"]},
            "小孩在写作业提醒我")
        self.assertEqual(e["focus_events"], ["儿童在书桌前"], f"光对象名被当默认设上了：{e}")
        self.assertIn("儿童", rest, rest)

    def test_no_alternative_falls_back_to_the_strip(self) -> None:
        e, old, rest = ac.study_swap({"focus_events": ["儿童在书桌前学习"], "nearest": []},
                                     "孩子在书桌前学习就提醒我")
        self.assertEqual((e["focus_events"], old), (["儿童在书桌前"], "儿童在书桌前学习"))
        self.assertEqual(rest, ["儿童在书桌前学习"], rest)
        # 剥不出方位、模型也没给：原样留着，只挂精度提示
        e2, old2, rest2 = ac.study_swap({"focus_events": ["儿童学习"], "nearest": []},
                                        "孩子在学习提醒我")
        self.assertEqual((e2["focus_events"], old2, rest2), (["儿童学习"], "", []))

    def test_the_family_is_only_learning_and_homework(self) -> None:
        """只降这一族：玩手机/看书 台上 3/3 本来就保得住，降它等于替客户把需求改窄。"""
        self.assertTrue(ac.study_said("孩子在书桌前学习"))
        self.assertTrue(ac.study_said("小孩在写作业"))
        self.assertFalse(ac.study_said("孩子在玩手机"))
        self.assertFalse(ac.study_said("孩子在看书"))


class SplitIntentCallsTest(unittest.IsolatedAsyncioTestCase):
    """B-2 拆成两次调用之后，要钉住三件事：段1 的结果进了段2、账记两次、段1 挂了不拦这轮。

    方向只有一个出处是这次拆分的目的；如果段2 还在自己答 intent，或者段1 的判定没送过去，
    拆分就只是多花一次钱 —— 这三条测线就是防这个。
    """

    SEM = json.dumps({"intent": {"subject": "快递", "subject_base": "包裹",
                                 "direction": "absent", "place": "门口",
                                 "place_regions": [], "subject_scope": "single",
                                 "openable": False, "end_topic": False,
                                 "evidence": {"subject": "快递", "direction": "被拿走",
                                              "place": "门口"}}}, ensure_ascii=False)
    def setUp(self) -> None:
        ac.LEGACY_FALLBACKS.clear()   # 兜底读数是模块级的，别拿上一条用例的账判这一条

    CFG = json.dumps({"understood": True, "supported": True, "scene": "商铺/门店",
                      "focus_events": ["快递不在"], "mute_events": [], "mute_abstract": False,
                      "time_range": None, "region": None, "summary": "快递被拿走提醒"},
                     ensure_ascii=False)

    async def _run(self, replies):
        seen = []

        async def fake(system, user, **kw):
            seen.append((system, user))
            return replies[len(seen) - 1]

        with mock.patch.object(ac, "chat_completion", fake):
            out = await ac.extract_intent("门口有快递被拿走提醒我")
        return seen, out

    async def test_direction_from_step_one_reaches_step_two(self) -> None:
        seen, out = await self._run([self.SEM, self.CFG])
        self.assertEqual(2, len(seen), "两段各打一次")
        self.assertIn("方向=absent", seen[1][1], seen[1][1][-200:])
        self.assertIn("被拿走", seen[1][1], "客户那句里的说法也要带过去")
        self.assertEqual("absent", (out.get("intent") or {}).get("direction"))

    async def test_step_two_no_longer_answers_the_intent_cell(self) -> None:
        seen, _out = await self._run([self.SEM, self.CFG])
        self.assertNotIn("subject_scope", seen[1][0], "段2 的正文里不该再有 intent 那一格")
        self.assertIn("subject_scope", seen[0][0], "段1 必须有")

    async def test_a_broken_step_one_does_not_fail_the_turn(self) -> None:
        """段1 两次都不合规 → 记一次数，段2 照跑；没有方向时结果是多问一句，不是装错规则。"""
        bad = json.dumps({"intent": "不是对象"}, ensure_ascii=False)
        seen, out = await self._run([bad, bad, self.CFG])
        # 段1 两遍 + 段2 一遍 = 三次；段1 不许无限重试
        self.assertEqual(3, len(seen), [s[:24] for s, _ in seen])
        self.assertTrue(out.get("understood"))
        self.assertEqual(1, ac.LEGACY_FALLBACKS.get("semantic_missing"),
                         "兜底必须留下读数（不许悄悄退回单段）")


class AllEventsWordingTest(unittest.TestCase):
    """「所有事件都通知 / 其他时间都要报」不许被读成"没指定事件"（12-10 harness 对拍照出来的）。

    那轮对拍里这条是真丢需求：「白天所有事件都通知，晚上只通知有人靠近收银台」
    新读数只剩「人员靠近收银台」，前半句整条没了。
    """

    def test_the_prompt_carries_the_all_events_rule(self) -> None:
        body = ac._intent_system(ac.merge_draft(ac.draft_default(), {}), None)
        self.assertIn("却没点出是哪几类，等于没说", body, "「所有事件」要追问，不替他填")
        self.assertIn("不要替他把常见清单全填上", body)
        self.assertIn("填了就成了", body, "旧口径「替他填全部」必须已经换掉")

    def test_the_all_events_list_is_the_supported_events(self) -> None:
        """落的是清单那批（客户说了"所有"，这不是往上归）。"""
        words = ac.supported_events()
        self.assertGreaterEqual(len(words), 5, words)
        self.assertIn("人员出现", words)


class SlotFlowCriteriaTest(unittest.TestCase):
    """五格逐条确认的 B 口径：**这句提过、或我方填了非默认值**的那一格才占屏。

    依据是 12-10 基线（`devtools/slot_baseline.py`，96 句）：客户原话提到 事件 73% /
    时间 26% / 区域 18% / 生效日 9% / 勿扰 9%，今天平均 1.92 屏/句。
    五格无差别各占一屏 = 91% 的句子多看三屏纯回显默认值，所以按 B 收。
    """

    def test_only_mentioned_or_filled_slots_take_a_screen(self) -> None:
        cases = [
            ({"focus_events": ["人员出现"]}, "有人出现就提醒我", ["events"]),
            ({"focus_events": ["人员出现"]}, "门口有人出现提醒我", ["events", "area"]),
            ({"focus_events": ["人员出现"], "days": ["周六", "周日"],
              "mute_events": ["宠物出现"]}, "周末有人出现提醒我，宠物不要提醒",
             ["events", "days", "mute"]),
        ]
        for draft, text, want in cases:
            with self.subTest(text=text):
                self.assertEqual(want, ac.slots_to_confirm(draft, text))

    def test_the_order_is_the_five_slot_order(self) -> None:
        got = ac.slots_to_confirm({"focus_events": ["人员出现"], "days": ["周六"],
                                   "mute_events": ["宠物出现"]},
                                  "周末门口有人出现，宠物不要提醒")
        self.assertEqual(got, [s for s in ac.SLOT_ORDER if s in got], got)

    def test_rule_regions_dict_is_not_treated_as_filled(self) -> None:
        """`rule_regions` 回的是字典（恒真）—— 直接 `bool()` 会把每句的区域格都点亮。"""
        self.assertFalse(ac.slot_filled({"focus_events": ["人员出现"]}, "area"))
        self.assertTrue(ac.slot_filled({"focus_events": ["人员出现"], "region": "门口"}, "area"))


class AskDaysSlotTest(unittest.TestCase):
    """生效日那一问（五格逐条确认第 3 步）：候选只有星期几那三档，表外说法不猜。"""

    def setUp(self):
        self.draft = {"focus_events": ["人员出现"], "days": []}

    def test_the_options_are_the_three_day_groups(self) -> None:
        self.assertEqual([ac.DAY_ALL, "工作日", "周末"],
                         ac.ask_options(ac.ASK_DAYS, self.draft, ""))

    def test_clicking_a_group_expands_to_concrete_days(self) -> None:
        got = ac.apply_choice(ac.ASK_DAYS, "工作日", self.draft)
        self.assertEqual(["周一", "周二", "周三", "周四", "周五"], (got or {}).get("days"), got)
        self.assertEqual(["周六", "周日"],
                         (ac.apply_choice(ac.ASK_DAYS, "周末", self.draft) or {}).get("days"))

    def test_every_day_clears_the_slot(self) -> None:
        """「每天」= 空表：契约里空表就是不设限，不能存成七天全勾（12-08 定过归一）。"""
        self.assertEqual([], (ac.apply_choice(ac.ASK_DAYS, ac.DAY_ALL, self.draft) or {}).get("days"))

    def test_a_non_weekday_phrase_falls_back_to_free_text(self) -> None:
        """「每逢十五」不是星期几：回 None 交回自由文本，不替客户决定哪天算工作日。"""
        self.assertIsNone(ac.apply_choice(ac.ASK_DAYS, "每逢十五", self.draft))

    def test_the_question_is_registered_in_both_languages(self) -> None:
        zh = ac.ask_question(ac.ASK_DAYS, "", self.draft)
        en = ac.ask_question(ac.ASK_DAYS, "en", self.draft)
        self.assertIn("哪几天算", zh)
        self.assertIn("Which days", en)
        self.assertNotEqual(zh, en, "两版撞成同一句 = 英文那格没注册上")


class SlotCursorTest(unittest.TestCase):
    """逐条确认的游标（第 4 步前半）：按 B 口径一格格推进，纯函数、零行为变更。"""

    def setUp(self):
        self.text = "周末门口有人出现，宠物不要提醒"
        self.draft = ac.merge_draft(ac.draft_default(), {
            "focus_events": ["人员出现"], "days": ["周六", "周日"], "region": "门口",
            "mute_events": ["宠物出现"]})

    def test_the_cursor_walks_the_five_slot_order(self) -> None:
        got = []
        d = self.draft
        while True:
            slot = ac.next_slot(d, self.text)
            if not slot:
                break
            got.append(slot)
            d = ac.slot_answered(d, slot)
        self.assertEqual(["events", "days", "area", "mute"], got,
                         f"顺序或占屏集合不对：{got}")

    def test_a_slot_answered_twice_does_not_duplicate(self) -> None:
        d = ac.slot_answered(ac.slot_answered(self.draft, "events"), "events")
        self.assertEqual(["events"], d[ac.SLOT_CONFIRMED], d)

    def test_the_cursor_key_stays_internal(self) -> None:
        """进度记号不许出现在对客报文里（内部键那张名单）。"""
        d = ac.slot_answered(self.draft, "events")
        self.assertNotIn("slot_ok", ac.outward_config(d))

    def test_the_switch_defaults_off(self) -> None:
        """开关默认关：这一刀不接流程，今天那套一次抽完的路径不受影响。"""
        self.assertFalse(ac.slot_flow_on())


class AskMuteSlotTest(unittest.TestCase):
    """勿扰那一问（第 4b-1 刀）：候选只有「无」+ 这句真带上的勿扰项。"""

    def setUp(self):
        self.draft = ac.merge_draft(ac.draft_default(), {
            "focus_events": ["人员出现"], "mute_events": ["宠物出现"]})

    def test_the_options_never_come_from_the_common_list(self) -> None:
        """「无」排第一（不设置是合法答案），其余只跟这份配置里真有的勿扰项。"""
        # 这份草稿里客户已经说了「宠物不要提醒」→ 第一颗是「就这样」（照他说的别改），
        # 「无」退到第二：否则为了往下走点第一颗，等于把自己刚说的勿扰清空（12-11 定）
        self.assertEqual([ac.KEEP_AS_SPOKEN, ac.MUTE_NONE, "宠物出现"],
                         ac.ask_options(ac.ASK_MUTE, self.draft, ""))
        # 没说过勿扰时「无」仍排第一（不设置是合法答案）
        empty = ac.merge_draft(ac.draft_default(), {"focus_events": ["人员出现"]})
        self.assertEqual([ac.MUTE_NONE], ac.ask_options(ac.ASK_MUTE, empty, ""))
        self.assertNotIn("车辆出现", ac.ask_options(ac.ASK_MUTE, self.draft, ""),
                         "清单里那些写法不许自己冒出来当按钮（12-10 他原话）")

    def test_none_clears_the_slot(self) -> None:
        got = ac.apply_choice(ac.ASK_MUTE, ac.MUTE_NONE, self.draft)
        self.assertEqual([], (got or {}).get("mute_events"), got)

    def test_choosing_a_new_one_moves_it_out_of_focus(self) -> None:
        """同一条不能既关注又勿扰：点进勿扰就把那条从关注摘掉（与 drop_conflicting_focus 同口径）。"""
        d = ac.merge_draft(ac.draft_default(), {"focus_events": ["人员出现", "车辆出现"],
                                                "mute_events": []})
        got = ac.apply_choice(ac.ASK_MUTE, "车辆出现", d) or {}
        self.assertEqual(["车辆出现"], got.get("mute_events"), got)
        self.assertEqual(["人员出现"], [str((x or {}).get("label") if isinstance(x, dict) else x)
                                        for x in got.get("focus_events") or []], got)

    def test_the_question_is_registered_in_both_languages(self) -> None:
        zh = ac.ask_question(ac.ASK_MUTE, "", self.draft)
        en = ac.ask_question(ac.ASK_MUTE, "en", self.draft)
        self.assertIn("不用提醒", zh)
        self.assertIn("alerted", en)
        self.assertNotEqual(zh, en, "两版撞成同一句 = 英文那格没注册上")


class SlotCursorWhitelistTest(unittest.TestCase):
    """游标的 `can_ask` 白名单：这一步问不了的格子要**跳过**，不能停在那儿。

    12-10 实测的卡死形状：只接了 days/mute 时游标第一个要问 events → 映射成空 →
    那格既没人问也永不标记，后面所有格永远轮不到（两句都只出 1 屏、`slot_ok` 一直是空）。
    """

    def setUp(self):
        self.text = "周末门口有人出现，宠物不要提醒"
        self.draft = ac.merge_draft(ac.draft_default(), {
            "focus_events": ["人员出现"], "days": ["周六", "周日"],
            "mute_events": ["宠物出现"], "region": "门口"})

    def test_unaskable_slots_are_skipped_not_stuck(self) -> None:
        self.assertEqual("events", ac.next_slot(self.draft, self.text))
        self.assertEqual("days", ac.next_slot(self.draft, self.text, ("days", "mute")))

    def test_the_cursor_walks_to_the_end_with_a_whitelist(self) -> None:
        d = self.draft
        seen = []
        while True:
            slot = ac.next_slot(d, self.text, ("days", "mute"))
            if not slot:
                break
            seen.append(slot)
            d = ac.slot_answered(d, slot)
        self.assertEqual(["days", "mute"], seen, seen)

    def test_no_whitelist_keeps_the_full_order(self) -> None:
        d = ac.slot_answered(self.draft, "events")
        self.assertEqual("time" if ac.slot_filled(d, "time") else "days",
                         ac.next_slot(d, self.text)[:4] if not ac.slot_filled(d, "time") else "time",
                         "不给白名单时应按完整顺序，不该被 days/mute 限住")


class SlotCandidatePipelineTest(unittest.TestCase):
    """逐条确认那一屏的候选来源：模型按客户那句联想的那几条，**不是常见清单**。

    12-10 他定的「都占屏，候选改模型联想」。上一版 `nearest` 只活在模型那一份输出里，
    追问那一步拿不到 → 事件格回落成清单 7 条，等于在客户已经说清的时候问他
    「你要盯的是不是人员进入/车辆出现/…」——正是「候选不来自清单」那条要挡的。
    """

    def test_the_model_associations_reach_the_question(self) -> None:
        d = ac.merge_draft(ac.draft_default(), {
            "focus_events": ["人员出现"], "slot_choices": ["门口有人出现", "人员进入门口"]})
        self.assertEqual(["门口有人出现", "人员进入门口"],
                         ac.ask_options(ac.ASK_EVENTS, d, "门口有人出现提醒我"))

    def test_the_candidates_survive_a_merge(self) -> None:
        """跨轮要带得回：`merge_draft` 的携带名单和「不外发」名单是**两张表**，只加一张就静默丢。"""
        d = ac.merge_draft({"focus_events": [], "slot_choices": ["门口有人出现"]},
                           {"focus_events": ["人员出现"]})
        self.assertEqual(["门口有人出现"], d.get("slot_choices"), d)

    def test_no_associations_fall_back_to_the_existing_question(self) -> None:
        d = ac.merge_draft(ac.draft_default(), {"focus_events": ["人员出现"]})
        self.assertGreaterEqual(len(ac.ask_options(ac.ASK_EVENTS, d, "")), 5,
                                "没有联想时仍走原来那一问（歧义场景不能变成没候选）")

    def test_the_pipeline_key_never_leaves_the_box(self) -> None:
        d = ac.merge_draft(ac.draft_default(), {"focus_events": ["人员出现"],
                                               "slot_choices": ["门口有人出现"]})
        self.assertNotIn("slot_choices", ac.outward_config(d))


class SlotProgressFieldsTest(unittest.TestCase):
    """对客 `clarify.slot` / `slot_total`：按候选形状认那一问属于哪一格。"""

    def test_the_slot_is_read_from_the_candidates_not_the_wording(self) -> None:
        d = ac.merge_draft(ac.draft_default(), {"focus_events": ["人员出现"],
                                                "days": ["周六", "周日"]})
        self.assertEqual("days", ac.slot_of_question([ac.DAY_ALL, "工作日", "周末"], d, ""))
        self.assertEqual("mute", ac.slot_of_question([ac.MUTE_NONE], d, ""))
        self.assertEqual("time", ac.slot_of_question([ac.TIME_ASK_ALL_DAY], d, ""))
        self.assertEqual("area", ac.slot_of_question([ac.NO_REGION], d, ""))

    def test_the_total_follows_the_b_criteria(self) -> None:
        """`slot_total` 是这句**实际要占的屏数**，不是恒 5（B 口径）。"""
        d = ac.merge_draft(ac.draft_default(), {"focus_events": ["人员出现"]})
        self.assertEqual(["events"], ac.slots_to_confirm(d, "有人出现就提醒我"))
        self.assertEqual(3, len(ac.slots_to_confirm(
            ac.merge_draft(ac.draft_default(), {"focus_events": ["人员出现"],
                                                "days": ["周六"], "mute_events": ["宠物出现"]}),
            "周末有人出现，宠物不要提醒")))


class CandidateClickableTest(unittest.TestCase):
    """摆出来的每条候选都必须点得动：读取端与比对端要吃同一份名单。

    12-10 那轮只改了 `ask_options`（读 `slot_choices`），没改 `apply_choice`（比对
    `supported_events()`）—— 结果按钮点下去落不了草稿，探针里表现为"游标不前进"，
    实际是"点了没生效"。这条测线就是把那一半漏接钉住。
    """

    def test_every_displayed_candidate_lands_a_draft(self) -> None:
        d = ac.merge_draft(ac.draft_default(), {"focus_events": ["人员出现"],
                                                "slot_choices": ["门口有人出现", "人员进入门口"]})
        for opt in ac.ask_options(ac.ASK_EVENTS, d, "门口有人出现提醒我"):
            with self.subTest(option=opt):
                got = ac.apply_choice(ac.ASK_EVENTS, opt, d)
                self.assertIsNotNone(got, f"这颗按钮点下去落不了草稿：{opt}")
                self.assertIn(opt, ac.rule_labels(got.get("focus_events") or []))

    def test_the_common_list_path_still_works(self) -> None:
        """没联想时仍走原来那套（清单词点得动、歧义那一问不受影响）。"""
        d = ac.merge_draft(ac.draft_default(), {})
        got = ac.apply_choice(ac.ASK_EVENTS, "车辆出现", d)
        self.assertIn("车辆出现", ac.rule_labels((got or {}).get("focus_events") or []))


class SuspendCarriesAskedTest(unittest.TestCase):
    """挂起必须带上"问的是哪一格"：resume 会重跑那一步，而那时 text 已是答案。

    12-10 三版接线都不前进的真因就在这 —— 答题那轮 `ambiguity_kind(draft, 答案)` 重算出
    另一个 kind，记账永远不触发。修法照 `_suspend_options` 那条现成模式加一格 `asked`。
    """

    def test_flow_suspend_carries_the_asked_slot(self) -> None:
        from flows.engine import FlowSuspend
        s = FlowSuspend("问句", options=["a"], asked="ask_days")
        self.assertEqual("ask_days", s.asked)

    def test_plain_construction_stays_compatible(self) -> None:
        """老调用点不传 asked 也不能坏（识别流程共用这个异常）。"""
        from flows.engine import FlowSuspend
        self.assertEqual("", FlowSuspend("问句").asked)


class CursorScreenChainTest(unittest.TestCase):
    """开关开着：答完一格**接着挂下一格**，且那一点真落进草稿（12-11 端到端照的两处）。

    续跑那一轮引擎给这一步的只有 `__decision__` 加断点带回的两格（问的是哪一格、挂起那一刻
    的草稿）。少带草稿 → 客户点的「人员进入」被缓存那份 `understand` 顶掉；少重挂 → 五格只
    问得出第一格，第二句就掉确认屏。两条都只在开着那一侧成立，所以钉在开着的这一版。
    """

    def setUp(self) -> None:
        self._on = mock.patch.object(ac, "slot_flow_on", return_value=True)
        self._on.start()
        self.addCleanup(self._on.stop)

    def _draft(self, text: str, **over) -> dict:
        d = ac.merge_draft(ac.draft_default(), {"focus_events": ["人员出现"]}, text)
        return dict(d, said_text=text, **over)

    def test_the_answer_lands_and_the_next_slot_gets_asked(self) -> None:
        from flows.engine import FlowSuspend
        text = "门口有人出现提醒我"
        base = self._draft(text)
        with self.assertRaises(FlowSuspend) as one:
            asyncio.run(st.clarify_scope({"text": text, "turn": 1,
                                          "understand": {"draft": base}}))
        self.assertEqual(EVENTS, one.exception.asked)
        # 第二问：只给这一句答案 + 断点带回的那两格（understand 仍是缓存那份，没有刚点的这条）
        with self.assertRaises(FlowSuspend) as two:
            asyncio.run(st.clarify_scope({
                "text": "人员进入", "turn": 2, "understand": {"draft": base},
                "__decision__": "人员进入",
                "_suspend_asked": one.exception.asked,
                "_suspend_state": one.exception.state}))
        self.assertEqual(REGION, two.exception.asked, "答完第一格没接着问第二格")
        carried = two.exception.state or {}
        self.assertIn("人员进入", ac.rule_labels(carried.get("focus_events") or []),
                      "客户点的那条没落进带下去的草稿")
        self.assertEqual(["events"], carried.get(ac.SLOT_CONFIRMED))

    def test_confirmed_slots_do_not_open_a_screen_again(self) -> None:
        """五格都确认完了：这一步不再挂起，把这句放过给后面的步骤。"""
        text = "门口有人出现提醒我"
        done = self._draft(text, **{ac.SLOT_CONFIRMED: ["events", "area"]})
        got = asyncio.run(st.clarify_scope({"text": "门口", "turn": 3,
                                            "understand": {"draft": done}}))
        self.assertTrue(got.ok, got.error)
        self.assertEqual("", got.data["asked"])


class ConfirmedOnlyByCustomerTest(unittest.TestCase):
    """「确认过」只能由客户动作置位 —— 我方填的值和自动标记都不算。

    12-11 他这句把口径钉死：「你直接把所有默认都打上了，那每次差不多就是最终屏，
    那有啥意义？」现成的 `time_said` / `label_ok` / `region_whole_ok` 表示的是
    「这句提到了」或「我方为少问一轮打的标记」，拿来当确认会把逐条确认整个掏空。
    """

    def _filled(self):
        return ac.merge_draft(ac.draft_default(), {
            "focus_events": ["人员出现"],
            "time_ranges": [{"start": "22:00", "end": "08:00"}],
            "regions": [{"name": "门口", "bbox": [0.0, 0.0, 0.4, 0.4]}],
            "mute_events": ["宠物出现"],
            # 三个自动标记全打上：它们证明的是"提到了/我方填了"，不是"客户确认过"
            "time_said": True, "label_ok": True, "region_whole_ok": True})

    def test_autofilled_values_are_not_confirmed(self) -> None:
        self.assertEqual(["object", "when", "area", "mute"],
                         ac.unconfirmed_slots(self._filled()))

    def test_only_a_customer_action_confirms_one_kind(self) -> None:
        d = ac.mark_confirmed(self._filled(), "object")
        self.assertEqual(["when", "area", "mute"], ac.unconfirmed_slots(d))

    def test_all_four_confirmed_leaves_nothing(self) -> None:
        d = self._filled()
        for kind in ac.CONFIRM_KINDS:
            d = ac.mark_confirmed(d, kind)
        self.assertEqual([], ac.unconfirmed_slots(d))

    def test_unknown_kind_is_ignored(self) -> None:
        """脏值不许把确认状态撑开（四类之外的一律不记）。"""
        d = ac.mark_confirmed(self._filled(), "随便什么")
        self.assertEqual(["object", "when", "area", "mute"], ac.unconfirmed_slots(d))

    def test_confirmed_key_is_internal(self) -> None:
        """这是我方的进度记号，不出现在对客 config 里。"""
        d = ac.mark_confirmed(self._filled(), "object")
        self.assertNotIn("confirmed", ac.outward_config(d))
