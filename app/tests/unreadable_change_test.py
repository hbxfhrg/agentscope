# -*- coding: utf-8 -*-
"""「一张画面看不出来的事」那一刀（12-07 他拍的：当场拒 + 给可设替代）。

DEV 测试记录里 24 条属于这一族：物品被动了、被拿走、消失、剐蹭、躺着不动、动着、停转，
以及要靠意图判断的偷懒/摸鱼/困人/没人陪。以前这些会被起成标签**直接存进配置** ——
存得下、判不了，识别侧每次给一个没依据的命中，客户看到的是「配好了并且会报」。
判据必须认得清边界：「人员离开」是标准事件，本来就该能设。
"""
import os
import sys
import unittest
from unittest.async_case import IsolatedAsyncioTestCase

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)
_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from alarm_api_test import _AlarmBase, _intent_json  # noqa: E402
from common import alarm_core as core  # noqa: E402

# 该拦下来的（DEV 记录里的原句）
CHANGE = ["货架上的物品被动了告诉我", "东西被人拿走提醒我", "目标消失了告诉我",
          "购物袋被移动通知我", "车被剐蹭了通知我", "羊躺着不动", "吊车动着就报",
          "增氧机停了告诉我"]
SUBJECTIVE = ["员工在偷懒", "有人在摸鱼", "电梯困人了提醒我", "老人在家没人陪",
              "有人偷摘果实通知我", "有人在偷东西", "这个人看起来很可疑",
              "帮我判断这个人是不是小偷",
              # 12-08 他定的原则移进来的：能落库的必须能实现。「结账」要判的是这笔钱付了没有，
              # 画面里没有这个事实 —— 12-07 那次把它放在 PASS 那组是按「姿态可判」算的，
              # 现在按这条原则翻掉（同批进来的还有买单/付款/扫码那一族，见下面 ruler 的注释）。
              "有人在结账", "有人来买单就提醒我",
              # 12-09 客户第 2 条要的那句「为什么设不了」，靠这两个词命中才有固定说法
              "有人在门口踩点", "办公室里很热闹"]
# 12-09 客户第 4 条那一族：**把时长/次数说出口**的持续行为写法
DURATION = ["有人在门口徘徊了十分钟就通知我", "有人在门口逗留半小时提醒我",
            "有人在店门口站了很久，帮我盯着", "有人在我鱼塘边待了很久",
            "有人在我的车旁边转悠很久了", "有人在收银台前排队排了很久",
            "有车在路边长时间停着不动要提醒我", "有人在门口来来回回走了好几趟",
            "有人一直在院子里转来转去", "有辆车一直停在我的车位上没走",
            "员工连续做某个动作要提醒", "牲畜离群了提醒"]
# 同一批语料里**没把时长说出来**的那几条：甲方两份表对它们说法相反
# （237 条能力表判「不能」，652 行语料表期望正常解析并推送），所以这一把尺子不拦，
# 由确认屏那句精度提示兜住（名单见 core.CAVEAT_EVENTS）。
NO_DURATION = ["深夜有人在门外徘徊要提醒我", "有陌生人在楼道里徘徊要提醒我",
               "狗在家里溜达不用每次都提醒我", "出入口有人尾随车辆进入要提醒我",
               "一直有人在门口就通知我"]
# 必须放过的：标准事件与直接看得见的动作
PASS = ["车辆离开告诉我", "人员离开提醒我", "有人离开画面告诉我", "包裹出现就提醒",
        "宠物出现不要提醒", "有人进店提醒我", "有人翻墙进院子了", "早上6点到8点有人出现提醒",
        "门口有人出现提醒我",
        # 姿态与外观推断：单帧看得见，宏视 v3.1 改判成「能识别，受精度/条件影响」——
        # 这些是能实现的，照旧入库，只是要挂那句精度提示
        "有人摔倒在走道", "有人在吸烟", "钱箱开着提醒我", "有人拿着包裹出门",
        # 12-10 对着 DEV 那页复查后从上面两族**挪进来**的，不是新认的规则：
        # 「被打开」和「经过/通过/路过」当时一起收进了变化那一刀，可甲方那几行期望判定都是**能**
        #（S-087「门被打开就通知我」、TC-CORP-S-040「有车辆经过/有车通行通知我」、
        #  S-041「路过的人/行人/有人通过都提醒我」）。「开着」与「被打开」是同一个事实的两种写法，
        #  拦一个放一个 = 同一把尺子自相矛盾。
        "钱箱被打开提醒我", "有人经过通知我", "门口有人经过", "车辆通过停车场"]


class ChangeRulerTest(unittest.TestCase):
    """两把尺子本身：什么该拦、什么绝不能拦，以及拦下之后给的路不能还是同一条死路。"""

    def test_a_way_out_that_is_itself_unreadable_is_not_chosen(self) -> None:
        """12-07 线上复验撞出的：模型给的两条出路自己还踩同一把尺子。

        「物品被动了」→「货架物品缺失」/「货架物品倾倒」：缺失照样要靠前后帧比，
        候选要过同一把尺子：全被挡就不转写（回「做不到」比转写成另一条假的诚实）。
        「倾倒」这类**不在要挡之列** —— 倒着的瓶子是画面里直接看得见的状态，
        它是合法降级；「缺失/丢失/不见了」才是要靠前后帧比的。
        """
        base = {"focus_events": ["货架物品被移动"], "mute_events": [], "scene": "仓库",
                "time_range": None, "region": None, "regions": [], "days": [],
                "approximate": []}
        ext = {"supported": False, "focus_events": ["货架物品被移动"], "mute_events": [],
               "scene": "仓库", "time_range": None, "region": None,
               "nearest": ["货架物品缺失"], "gap": "要比较位置变化"}
        self.assertIsNone(core.guided_downgrade(ext, base, drop=["货架物品被移动"]),
                          "候选全都判不了时不该硬转写")
        ext2 = dict(ext, nearest=["货架物品缺失", "人员出现"])
        got = core.guided_downgrade(ext2, base, drop=["货架物品被移动"])
        self.assertEqual(got["focus_events"], ["人员出现"],
                         "「缺失」那条要靠前后两帧比，被闸掉之后只剩「人员出现」")
        self.assertEqual(got["approximate"], ["人员出现"])
        ext3 = dict(ext, nearest=["货架物品倾倒"])
        got3 = core.guided_downgrade(ext3, base, drop=["货架物品被移动"])
        self.assertEqual(got3["focus_events"], ["货架物品倾倒"],
                         "「倾倒」是画面直接看得见的状态，属于合法降级，不该被尺子挡掉")

    def test_the_draft_uses_the_closest_candidate_not_the_standard_list(self) -> None:
        """起草稿用模型排在**第一条**的那条出路，不再挑「标准清单里的那条」（12-09 第 3 条）。

        实测到的错法：「牲畜离群」的出路是「牲畜出现」「人员进入」，旧写法挑清单里那条，
        把主体从牲畜换成了人 —— 客户对着确认屏看到的是「我要的羊，你设的是人」。
        清单那 8 个是写法示例、不是取值域（11-24 已定），能不能实现由候选那道闸保证。
        """
        base = {"focus_events": [], "mute_events": [], "scene": "农场/牧区",
                "time_range": None, "region": None, "regions": [], "days": [],
                "approximate": []}
        got = core.guided_downgrade({"nearest": ["牲畜出现", "人员进入"],
                                     "gap": "群体关系要连续帧"}, base, drop=[])
        self.assertEqual(got["focus_events"], ["牲畜出现"], got)
        self.assertEqual(got["approximate"], ["牲畜出现"], got)

    def test_time_ranges_are_not_count_ranges(self) -> None:
        """「22:00~08:00」是时段，不是"没给准数的数量"——误伤会凭空多问一句。"""
        for ok in ("22:00~08:00", "12~13", "早上6点到8点有人出现", "超过5个人", "至少3个人"):
            with self.subTest(text=ok):
                self.assertFalse(core.is_vague_count(ok))
        for vague in ("三至五人出现", "3-5个人", "五六个人出现", "三四辆车进出", "几个人聚集"):
            with self.subTest(text=vague):
                self.assertTrue(core.is_vague_count(vague),
                                f"这句的数量没给准数，该追问：{vague}")

    def test_displacements_are_caught_as_changes(self) -> None:
        for s in CHANGE:
            with self.subTest(text=s):
                self.assertEqual(core.unreadable_change(s)[1], "change")

    def test_intent_and_condition_are_caught_as_subjective(self) -> None:
        for s in SUBJECTIVE:
            with self.subTest(text=s):
                self.assertEqual(core.unreadable_change(s)[1], "subjective",
                                 "「偷懒」不该被认成变化（在偷 撞进 偷懒 是撞过的）")

    def test_continuous_is_caught_only_when_the_duration_is_said(self) -> None:
        """第三把尺子看的是**时长/次数有没有说出口**，不是句子里有没有「徘徊」这两个字。

        裸收「徘徊」会把甲方期望正常解析的那两行拦掉（见 ``NO_DURATION`` 上面的注释）；
        不拦又会出现「推荐客户设成人员徘徊」——那是 12-09 他第 4 条。
        """
        for s in DURATION:
            with self.subTest(text=s):
                self.assertEqual(core.unreadable_change(s)[1], "continuous")
        for s in NO_DURATION:
            with self.subTest(text=s):
                self.assertEqual(core.unreadable_change(s), ("", ""),
                                 f"没把时长说出来的那句不该被这一刀拦下：{s}")

    def test_the_head_sentence_names_the_category(self) -> None:
        """三类各有各的说法：米数、前后两帧、持续时长、意图，混成一句客户就不知下一步。"""
        self.assertIn("要判断的是意图或状态", core.unreadable_head("有人在门口踩点", ""))
        self.assertIn("得靠前后两帧比", core.unreadable_head("货架上的物品被动了告诉我", ""))
        self.assertIn("要看一段时间的连续画面",
                      core.unreadable_head("有人在门口徘徊了十分钟", ""))
        self.assertEqual(core.unreadable_head("门口有人出现提醒我", ""), "",
                         "尺子没命中就不替客户编一句解释")
        self.assertIn("needs an intent", core.unreadable_head("有人在门口踩点", "en"))

    def test_standard_events_are_never_caught(self) -> None:
        """这一刀最容易犯的错是把标准事件一起拒掉：「人员离开」本来就能设。"""
        for s in PASS:
            with self.subTest(text=s):
                self.assertEqual(core.unreadable_change(s), ("", ""))

    # --- 12-13 light 档：运动词落成出现类事件的轻说明（独立于两帧那条 _CHANGE_RE）---
    def test_light_motion_recognizes_visible_passing_verbs(self) -> None:
        # 单帧可见那一族命中
        for s in ("飞机飞过时通知我", "有飞机经过上空提醒我", "飞机掠过屋顶", "有人路过门口"):
            with self.subTest(text=s):
                self.assertTrue(core.motion_appearance_said(s), s)
        # 两帧那一族 + 普通句都不进 light 档
        for s in ("有人走过门口就提醒我", "车跑过来提醒我", "有人进店提醒我"):
            with self.subTest(text=s):
                self.assertEqual(core.motion_appearance_said(s), "", s)

    def test_light_note_wording_has_no_two_frame_claim(self) -> None:
        n = core.motion_appearance_note({"motion_said": "飞过",
                                         "focus_events": ["飞机出现"]}, "cn")
        self.assertIn("按「飞机出现」设", n)
        self.assertIn("就提醒您", n)
        self.assertNotIn("两帧", n)
        self.assertNotIn("看不出来", n)

    def test_light_note_yields_to_two_frame_and_needs_appearance(self) -> None:
        # change_said 在（走过那种）→ 让路，两帧那句归它自己
        self.assertEqual(core.motion_appearance_note(
            {"motion_said": "走过", "change_said": "走过", "focus_events": ["人员出现"]}), "")
        # 没落成出现/进入类 → 不挂
        self.assertEqual(core.motion_appearance_note(
            {"motion_said": "飞过", "focus_events": ["飞机停留"]}), "")
        # 无 motion_said（普通句）→ 不挂
        self.assertEqual(core.motion_appearance_note({"focus_events": ["人员进入"]}), "")


class ChangeExitTest(unittest.TestCase):
    def test_no_buttons_without_a_basis(self) -> None:
        """12-09 他拍的口径：「直接删，没依据就不给按钮」。

        原来这里挂着一对写死的「人员出现」「物品出现」——宏视 UAT N-010 第 3 点撞的就是它：
        客户说「门口有人踩点」，屏上推荐的是最笼统那两个，主体和地点都丢了，读着像我方
        把他那条规则换掉了。现在模型没给出路就没有那一排，句子只说清为什么做不到。
        """
        sent, block = core.change_unsupported("货架上的物品被动了告诉我", "")
        self.assertIn("货架上的物品被动了", sent)
        self.assertIn("前后两帧", sent)
        self.assertEqual(block, {}, "没依据时不该有可点那排")
        self.assertNotIn("人员出现", sent, "句子自己也不该带出一条凭空起的写法")

    def test_the_buttons_come_from_the_model_only(self) -> None:
        """模型给得出出路时照旧结构化给出去（APP 侧不用切中文句子）。"""
        sent, block = core.change_unsupported(
            "货架上的物品被动了告诉我", "", {"nearest": ["物品出现"], "gap": "前后两帧之间的变化"})
        self.assertEqual(block["options"], ["物品出现"], block)
        self.assertEqual(sent.count("物品出现"), 1, "同一份出路不能念两遍")

    def test_foreign_screen_names_the_way_out_in_its_own_writing(self) -> None:
        sent, block = core.change_unsupported("员工在偷懒", "en", {"nearest": ["人员出现"]})
        self.assertIn("Person detected", sent)
        self.assertNotIn("人员出现", sent, "外语屏的出路那句不该掉回汉字")
        self.assertEqual(block["options"], ["人员出现"],
                         "点选回传仍是中文规范值")
        # 外语屏上模型没给时同样不给按钮（不是"换成英文写法再塞一对"）
        self.assertEqual(core.change_unsupported("an employee is lazy", "en")[1], {})


    def test_posture_alone_is_not_a_change(self) -> None:
        """补词不能补过头：「躺卧」单独出现是姿态（画面看得见），只有跟「不动」连用才是持续判断。

        12-07 复跑后我自己第一版就把「躺卧」当变化词，会把「羊躺卧出现」这种合法请求一起挡掉。
        """
        self.assertTrue(core.unreadable_change("羊躺卧不动")[0])
        self.assertEqual(core.unreadable_change("羊躺卧出现"), ("", ""))
        self.assertEqual(core.unreadable_change("有人摔倒在地"), ("", ""))
        self.assertTrue(core.unreadable_change("那个东西动了告诉我")[0])

    def test_put_down_and_pick_up_need_two_frames_too(self) -> None:
        """12-08 审计补的那一族：**主动把东西挪走**（放/拿/取/扔/丢/搬 + 走/下/上）。

        库里 14 天真落库过 95 条这类标签、盖住 771 轮，之前只有带「被」字那几种被管到：
        写「物品被拿走」拦、写「拿走包裹」原样存进配置 —— 同一个意思两条路，那才是偏。
        """
        for t in ("有人把包裹放下了", "快递员把包裹放置门口", "有人拿起箱子",
                  "有人往门口扔下垃圾"):
            with self.subTest(text=t):
                self.assertTrue(core.unreadable_change(t)[0], t)

    def test_pass_by_is_not_a_change(self) -> None:
        """同批补进来的「经过 / 通过 / 路过」12-10 撤了：那是**有没有这个主体**，单帧给得出依据。

        清单里「人员进入 / 车辆离开」同族，DEV 三行期望判定都是**能**（TC-CORP-S-040/041、
        S-059「白天路过的车和人都别推」）。留着「走过 / 跑过 / 穿过」——
        那两个说法本身在问"有没有人经过这里"，要的是一段轨迹。
        """
        for t in ("有人经过通知我", "门口有人经过", "车辆通过停车场", "路过的人提醒我",
                  "白天路过的车和人都别推"):
            with self.subTest(text=t):
                self.assertEqual(core.unreadable_change(t), ("", ""), t)
        for t in ("有人从门口走过", "车从摄像头前穿过"):
            with self.subTest(text=t):
                self.assertTrue(core.unreadable_change(t)[0], t)

    def test_four_writings_deliberately_not_ruled(self) -> None:
        """几种**刻意不收**的写法逐个钉住：收了就是误伤，而且都是库里的高频句子。

        走进/走出 = 清单里的标准事件（12-07 定过「标准事件不受影响」）；靠近 = 位置关系，
        单帧给得出依据；搬运 = 姿态 + 物体，看得见；裸「递」会咬「快递」（「递」是「快递」
        的一半）；钱箱开启/后备箱打开 = 状态与动作同形，那一族归「清单要不要扩」那条待宏视
        定，不在这一刀里拦；牛走出围栏 = 主体不是人/车，交给模型判语义、代码只校验依据。
        """
        for t in ("有人走进店铺提醒我", "人员离开就提醒", "孩子靠近阳台边缘通知我",
                  "有人搬运物品提醒我", "快递员来了不用报", "有快递出现提醒我",
                  "钱箱开启告诉我", "后备箱打开报警", "牛走出围栏"):
            with self.subTest(text=t):
                self.assertEqual(core.unreadable_change(t), ("", ""), t)


    def test_pay_family_now_lands_on_the_rule_not_on_the_model_answer(self) -> None:
        """交易那一族现在由判据管，不再看模型这次怎么答。

        台上原来三句同族走两条路：「有人来买单」模型自己答做不到 → 转写；「有人结账」模型
        答能设 → 原样存成「人员结账」。后者入库后识别侧每次给一个没依据的命中，正是他否掉的
        那种「为了落库而落库」。现在两句都命中尺子 → 都走转写 + 说破。
        """
        for t in ("有人结账就提醒我", "有人来买单就提醒我", "客人来买单了通知我",
                  "有人付款就提醒我", "有人扫码就提醒我"):
            with self.subTest(text=t):
                self.assertEqual(core.unreadable_change(t)[1], "subjective", t)
        # 姿态那一档不许被一起带走：这些是能实现的，入库 + 精度提示
        for t in ("有人摔倒在走道", "有人在吸烟", "钱箱开着提醒我", "有人拿着包裹出门"):
            with self.subTest(passage=t):
                self.assertEqual(core.unreadable_change(t), ("", ""), t)
        # 「买东西」按词组收，不是裸「买」：而「这个人不像是来买东西的」本来就是一句意图判断
        # （怀疑他不是顾客），该拦 —— 它和「看起来很可疑」同一档，不是误伤
        self.assertEqual(core.unreadable_change("这个人不像是来买东西的人")[1], "subjective",
                         "那句是在猜意图，画面给不出依据")
        self.assertEqual(core.unreadable_change("货架上买的东西出现"), ("", ""),
                         "「买的东西」只是物件，不该被交易尺子咬住")

    def test_no_user_facing_sentence_names_the_client(self) -> None:
        """发给最终用户的句子不许出现品牌名或"贵方/你们"（12-08 客户口径）。

        这一屏的读者是宏视 App 的用户，不是宏视的开发：「是否提醒由宏视规则引擎判定」
        「需要贵方给一份视野标定」「要先和你们约定格序」那种写法，用户既做不了也看不懂找谁。
        统一说法是「建议找客服确认」。契约本身照旧写在接口文档里，只是不搬到用户屏幕上。
        两张表都扫：``UI_TEXTS`` 是拼在 note/reply 里的，``REASON_TEXTS`` 是 business_reason 用的。
        """
        bad = []
        for table in (core.UI_TEXTS, core.REASON_TEXTS):
            for key, val in table.items():
                for lang in ("zh", "en"):
                    text = (val or {}).get(lang) or ""
                    hit = [w for w in ("宏视", "Hongshi", "贵方", "你们") if w in text]
                    if hit:
                        bad.append("%s/%s 带「%s」" % (key, lang, "、".join(hit)))
        self.assertEqual(bad, [], "对外句子出现品牌名或第二人称：\n  " + "\n  ".join(bad))

    def test_the_three_rewritten_sentences_say_what_the_user_can_do(self) -> None:
        """改过的那三句逐个钉住：说清现在配成什么了，也给一句能照着做的说法。"""
        self.assertIn("建议找客服确认",
                      core.ui_text("frame_order_note", "cn", said="第2格"))
        self.assertIn("系统规则判定", core.reason_text("by_hongshi", "cn"))
        dist = core.ui_text("distance_unsupported", "cn", said="离货架两米内")
        self.assertIn("建议找客服确认", dist)
        self.assertIn("先在画面上框出那一块", dist, "唯一真能落地的出路还得留在句子里")


    async def test_missing_way_out_is_asked_for_once_then_accepted(self) -> None:
        """模型答「做不到」却没填替代：回灌**一次**要它补；还不给就照收，不升级成失败。

        台上量的掷硬币：「有人结账就提醒我」5 次里 1 次 ``nearest`` 留空，那一遍就走不到转写。
        补一次是便宜的（多一次调用），拿固定名单替它填是错的（不分主体，会把「羊躺着不动」
        起成「人员出现」）。第三次还空就照原样回「做不到」—— 代价只是客户多点一下。
        """
        chat = self.script_chat(
            _intent_json(supported=False, focus_events=["人员结账"], mute_events=[],
                         nearest=[], gap="交易意图看不出"),
            _intent_json(supported=False, focus_events=["人员结账"], mute_events=[],
                         nearest=["人员出现", "人员进入"], gap="交易意图看不出"))
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "有人结账就提醒我", "wait_secs": 60, "session_id": "sess-chg-wo1"}))
        cfg = d.get("config") or {}
        self.assertEqual(cfg.get("focus_events"), ["人员出现"], d)
        self.assertEqual(chat.n, 2, "该回灌一次要它补")

    async def test_still_missing_way_out_is_accepted_not_failed(self) -> None:
        """两次都不给替代：照收「做不到」，且只多打那一次，不是三遍。"""
        chat = self.script_chat(
            _intent_json(supported=False, focus_events=["人员结账"], mute_events=[],
                         nearest=[], gap="交易意图看不出"),
            _intent_json(supported=False, focus_events=["人员结账"], mute_events=[],
                         nearest=[], gap="交易意图看不出"))
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "有人结账就提醒我", "wait_secs": 60, "session_id": "sess-chg-wo2"}))
        self.assertEqual(d.get("status"), "unsupported", d)
        self.assertEqual((d.get("config") or {}).get("focus_events"), [], d)
        self.assertEqual(chat.n, 2, f"只该回灌一次，实际打了 {chat.n} 次")

    async def test_distance_sentence_is_not_asked_to_invent_an_event(self) -> None:
        """绝对距离那句不回灌：它的出路是「先在画面上框出那一块」，本来就没有事件可替代。

        硬要模型填 ``nearest``，它会现编一个「人员出现」出来 —— 那种替代把「按米数判」
        说成了「按画面判」，比空着更糟。
        """
        chat = self.script_chat(_intent_json(supported=False, focus_events=[], mute_events=[],
                                             nearest=[], gap=""))
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "离货架两米内有人就提醒我", "wait_secs": 60,
            "session_id": "sess-chg-wo3"}))
        self.assertEqual(d.get("status"), "unsupported", d)
        self.assertEqual(chat.n, 1, "距离句不该多打一次")
        self.assertIn("框出", str(d.get("reply") or "") + str(d.get("note") or ""))


    async def test_supported_true_but_nothing_will_survive_is_asked_too(self) -> None:
        """模型答「能设」却只给一条会被摘掉的标签，同样回灌 —— 12-08 那 1/5 就是这个形状。

        正文只约束 supported=false 要填 nearest，所以这种答法**没违反约定**，旧判据抓不到；
        但客户看到的还是「做不到」，跟答 true 还是 false 无关。判据要挂在
        "这句会不会一条都不剩"上，不是挂在模型那一格答什么上。
        """
        chat = self.script_chat(
            _intent_json(supported=True, focus_events=["人员结账"], mute_events=[],
                         nearest=[]),
            _intent_json(supported=True, focus_events=["人员结账"], mute_events=[],
                         nearest=["人员出现", "包裹出现"]))
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "有人结账就提醒我", "wait_secs": 60, "session_id": "sess-chg-wo4"}))
        cfg = d.get("config") or {}
        self.assertEqual(cfg.get("focus_events"), ["人员出现"], d)
        self.assertEqual(chat.n, 2, "标签全会被摘干净时该回灌一次")

    async def test_a_clean_label_is_not_re_asked(self) -> None:
        """反过来钉住不白烧钱：句子带「经过」，但模型已经写成能落库的「人员出现」——
        这句不会走到拒绝，就不该多打一次。"""
        chat = self.script_chat(
            _intent_json(supported=True, focus_events=["人员出现"], mute_events=[],
                         time_range=None, nearest=[]))
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "门口有人经过就提醒我", "wait_secs": 60, "session_id": "sess-chg-wo5"}))
        self.assertEqual((d.get("config") or {}).get("focus_events"), ["人员出现"], d)
        self.assertEqual(chat.n, 1, "已经落得下来，多打一次就是白烧")


    async def test_inference_label_comes_with_a_tappable_alternative(self) -> None:
        """疑似类必须给得出出路：光一句「当作线索用、配合人工复核」是方向话。

        台上实测三句里两句 `alternatives.options = null`（钱箱开启、老人独自），
        只有「有人吸烟」那次模型自己填了 nearest。正文第 3b 条要求标了 inferred_events
        就必须同时给 nearest —— 先回灌一次要它补；还不给，程序按同一把尺子的族取那对
        「直接看得见」的说法顶上（主体不变：钱箱→物品出现、老人→人员出现）。
        """
        empty = _intent_json(supported=True, focus_events=["钱箱开启"], mute_events=[],
                             inferred_events=["钱箱开启"], nearest=[], gap="")
        chat = self.script_chat(empty, empty)
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "钱箱开启就提醒我", "wait_secs": 60, "session_id": "sess-chg-cav1"}))
        opts = (d.get("alternatives") or {}).get("options") or []
        self.assertTrue(opts, f"疑似类没给任何可点替代：{d}")
        self.assertNotIn("钱箱开启", opts, "别把客户已经存着那条再列一遍当出路")
        note = str(d.get("note") or "")
        self.assertIn("点下面", note, f"那句提示没把动作说出来：{note}")
        self.assertEqual(chat.n, 2, "该先回灌一次要模型补 nearest")

    async def test_no_action_sentence_when_there_is_nothing_to_tap(self) -> None:
        """反向：这一屏没有可点替代时，不许冒出「点下面那条」——接口二的归因就是这种。"""
        self.script_chat(_intent_json(supported=True, focus_events=["人员出现"],
                                      mute_events=[], nearest=[], gap=""))
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "有人出现就提醒我", "wait_secs": 60, "session_id": "sess-chg-cav2"}))
        note = str(d.get("note") or "")
        self.assertNotIn("点下面", note, note)


class GuidedDaysTest(_AlarmBase):
    async def test_guided_path_still_lands_the_weekday_field(self) -> None:
        """转写那一路也得过一遍常规收尾，否则「工作日早上」被转写后 days 是空的。

        12-07 复跑第 4 条：同一件收尾写在两条路上，迟早只有一条走到 —— 现在抽成一处。
        """
        self.script_chat(_intent_json(supported=False, focus_events=["工作日人员出现"],
                                      mute_events=[], nearest=["人员出现"],
                                      gap="按工作日生效这一层要名单"))
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "只在工作日早上有人通知我", "wait_secs": 60,
            "session_id": "sess-gdays-1"}))
        cfg = d.get("config") or {}
        self.assertEqual(cfg.get("approximate"), ["人员出现"], d)
        self.assertEqual(cfg.get("days"), ["周一", "周二", "周三", "周四", "周五"],
                         f"转写路径把生效日兜底跳过了：{cfg}")


    """接口上真走这一刀：当场拒、一个标签都不存、可点替代带出去、不花模型。"""

def _screen(d: dict) -> str:
    """这一屏客户看得见的全部文字。

    12-12 A1 之后，「先按「X」设置了」这类句子可能落在**问话**而不是 ``note`` 里 ——
    只读 note 一格会把"屏幕上明明说了"判成"没说"。性质不变：每个可点的选项都要在屏幕上被念到。
    """
    return " ".join(str(x or "") for x in (
        d.get("note"), ((d.get("clarify") or {}).get("question")), d.get("confirm_text")))


class ChangeApiTest(_AlarmBase):
    """两个接口上的实际出口：转写、留痕、给不出路时才拒。"""

    @staticmethod
    def _clickable(d: dict) -> list[str]:
        """这一屏真能点出去的写法：候选那一排，加顶层那格没并进去的出路。

        12-10 起出路优先并进**当前这一问的候选**（「换成哪种说法」那一问，客户点哪条
        就按哪条设），顶层 ``alternatives`` 只装没并进去的剩下的 —— 同一份字不许两处都有，
        所以这几条测线读的是"点得到"，不读它落在哪个格子。
        """
        asked = ((d.get("clarify") or {}).get("options") or [])
        alt = (d.get("alternatives") or {}).get("options") or []
        out: list[str] = []
        for x in [*asked, *alt]:
            if x not in out:
                out.append(x)
        self_overlap = [x for x in asked if x in alt]
        assert not self_overlap, f"同一份出路挂了两处：{self_overlap}"
        return out

    async def test_fly_over_lands_as_appearance_with_light_note(self) -> None:
        """12-13 light 档：运动词落成出现类 → 屏上挂「按『飞机出现』设…就提醒您」，不提两帧。"""
        self.script_chat(_intent_json(supported=True, focus_events=["飞机出现"],
                                      mute_events=[], nearest=[]))
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "飞机飞过时通知我", "wait_secs": 60, "session_id": "sess-motion-fly"}))
        screen = _screen(d)
        self.assertIn("按「飞机出现」设", screen, f"轻说明没上屏：{screen}")
        self.assertNotIn("两帧", screen, "light 档不许带两帧那句")
        self.assertNotIn("看不出来", screen)

    async def test_two_frame_family_does_not_get_the_light_note(self) -> None:
        """走过/跑过那一族仍走两帧那句，不该同时冒出 light 档那句（互斥，防双挂）。"""
        self.script_chat(_intent_json(supported=True, focus_events=["人员出现"],
                                      mute_events=[], nearest=[]))
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "有人跑过走廊就提醒我", "wait_secs": 60, "session_id": "sess-motion-run"}))
        screen = _screen(d)
        # light 那句的独有开头「按「…设——」（两帧那句用的是「给您设上」），不该出现
        self.assertNotIn("按「人员出现」设——", screen,
                         f"两帧族被误挂了 light 那句：{screen}")

    async def test_displacement_is_guided_into_a_confirmable_rule(self) -> None:
        """做不到但能给出路的那句：先问一句「按哪条」，点定了才进确认屏。

        这一条钉过两次：先是「零调用当场拒」（12-07 前），改成「转写好直接进确认屏」
        （12-07 他拍的「正常输入都该引导客户把规则录完」），12-10 又补了一条 ——
        **我方替他起的取值要他先点头**，所以那一屏是 clarify，出路本身就是候选；
        点一条之后才落到确认屏，留痕（``approximate``）和「这不是你的原话」那句都在。
        """
        chat = self.script_chat(_intent_json(supported=False, focus_events=["货架物品被移动"],
                                             mute_events=[], nearest=["人员出现", "物品出现"],
                                             gap="前后两帧之间的变化"))
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "货架上的物品被动了告诉我", "wait_secs": 60,
            "session_id": "sess-chg-1"}))
        self.assertEqual(d.get("status"), "clarify", d)
        asked = ((d.get("clarify") or {}).get("options") or [])
        self.assertEqual(asked, ["人员出现", "物品出现"], "出路没并进这一问的候选：客户点不到")
        self.assertNotIn("alternatives", d,
                         f"同一份出路挂了两处（候选里有了顶层又来一遍）：{d.get('alternatives')}")
        self.assertEqual(chat.n, 2, "出路是模型给的，这一族只花一轮（段1 + 段2）")
        self.assertNotIn("货架物品被移动", str(d.get("config") or {}),
                         "旧的判不了标签要摘掉，不能和新那条并存成两条规则")
        self.assertIn("前后两帧", str(d.get("note") or ""), "没说清这句为什么设不了")

        d2 = self.data(await self.client.post("/api/ai/intent", json={
            "message": "物品出现", "wait_secs": 60, "session_id": "sess-chg-1"}))
        cfg2 = d2.get("config") or {}
        self.assertEqual(d2.get("status"), "pending_confirm", d2)
        self.assertEqual((cfg2.get("focus_events") or [])[:1], ["物品出现"],
                         f"点的那条没落进草稿：{cfg2}")
        self.assertNotIn("货架物品被移动", str(cfg2), "点选之后仍不能留那条判不了的")
        self.assertEqual(chat.n, 2, "点选走代码那条，不再新增调用（2 = 第一轮的段1 + 段2）")
        note = str(d2.get("note") or "")
        # 钉的是那两件事，不是那串字：① 说得出「这条不是你的原话」② 给得出改回的说法
        #（12-09 文案那一族把「不是你要的就直接说」写成整句，见 N-007 那条骨架）
        self.assertIn("不是您想要的", note)
        self.assertIn("直接说一句要改哪里", note, "留痕那句要给一条改回的说法")

    async def test_the_guided_screen_says_why_that_sentence_cannot_be_set(self) -> None:
        """12-09 客户第 1、2 条落在这条屏上：先说为什么他那句设不了，再说不重复的那条出路。

        旧句子是「这句我按「人员出现」设的。最接近、而且能设上的有这几个：「人员出现」、
        「人员进入」（差在连续行为要跟踪/意图主观模糊这一层）」—— 已存的那条又列一遍、
        同一层意思念两遍、模型那格并列写法把斜杠直接念出来，而**为什么设不了**一个字没说。
        """
        self.script_chat(_intent_json(supported=False, focus_events=["人员在门口踩点"],
                                      mute_events=[], nearest=["门口出现人员", "人员出现"],
                                      gap="连续行为要跟踪/意图主观模糊"))
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "有人在门口踩点", "wait_secs": 60, "session_id": "sess-guided-1209"}))
        note = str(d.get("note") or "")
        cfg = (d.get("config") or {}).get("focus_events") or []
        self.assertIn(d.get("status"), ("clarify", "pending_confirm"), d)
        self.assertEqual([i.get("label") if isinstance(i, dict) else i for i in cfg],
                         ["门口出现人员"], "起草稿要用最贴的那条，不是清单里最泛的那条")
        self.assertIn("要判断的是意图或状态", note, "没说清这句为什么设不了")
        screen = _screen(d)
        self.assertIn("「门口出现人员」", screen,
                      "起草的那条要在这一屏被念到（A1 之后这句可能在问话里，不在 note 里）")
        self.assertEqual(screen.count("门口出现人员"), 1,
                         f"已存的那条不该在屏幕上出现两遍：{screen}")
        self.assertNotIn("差在", note, "差在哪一层已经由前一句说过，不该再挂一遍")
        self.assertNotIn("/", note, f"并列写法要折成顿号：{note}")
        alt = self._clickable(d)
        self.assertEqual(alt, ["门口出现人员", "人员出现"],
                         "按钮仍带上已存那条：客户点它也是一次正常换说法")
        for word in alt:
            self.assertIn(word, screen, f"选项在屏幕上没被念到（{word}）：{screen}")

    async def test_transit_without_a_model_way_out_stores_no_unjudgeable_label(self) -> None:
        """这一改真正的保证不是"一定起草成人员出现"，而是**绝不把「人员经过」原样存下来**。

        12-08 台上实测：模型对「门口有人经过」答 supported=false 且 ``nearest`` 留空。
        我方**不**拿那份不分主体的固定名单替客户起规则 —— 「羊躺着不动」起成「人员出现」
        就是那种错：出路要按主体来，只有模型判得准。
        12-09 UAT N-010 第 3 点把这条钉死：模型没给就没有那一排按钮（他原话「直接删，
        没依据就不给按钮」），屏上只留那句"为什么做不到"。
        """
        self.script_chat(_intent_json(supported=False, focus_events=["人员经过"],
                                      mute_events=[], nearest=[],
                                      gap="前后两帧之间的位置变化"))
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "门口有人经过就提醒我", "wait_secs": 60,
            "session_id": "sess-chg-pass2"}))
        self.assertEqual(d.get("status"), "unsupported", d)
        self.assertEqual((d.get("config") or {}).get("focus_events"), [],
                         f"判不了那条被存进配置了：{d.get('config')}")
        self.assertEqual((d.get("alternatives") or {}).get("options") or [], [],
                         "模型没给出路时不该凭空冒出一排按钮")

    async def test_transit_sentence_lands_as_appearance_with_a_note(self) -> None:
        """模型说「这句单帧判不了」但给得出路那一族：先问按哪条，点定才落进确认屏。

        这是库里最高频的一类（14 天 116 轮写的是「人员经过」）。按 B 口径（清单是写法示例、
        另出实测能力表）它不该被回成"不支持"，也不该原样存成一条识别侧给不出依据的规则；
        12-10 又加了一条：我方起的那条要他先点头，所以第一屏是候选而不是既成事实。
        """
        chat = self.script_chat(_intent_json(supported=False, focus_events=["人员经过"],
                                             mute_events=[], nearest=["人员出现", "人员进入"],
                                             gap="前后两帧之间的位置变化"))
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "门口有人经过就提醒我", "wait_secs": 60,
            "session_id": "sess-chg-pass"}))
        self.assertEqual(d.get("status"), "clarify", d)
        self.assertEqual(((d.get("clarify") or {}).get("options") or []),
                         ["人员出现", "人员进入"], "出路没并进这一问的候选：客户点不到")
        self.assertNotIn("人员经过", str(d.get("config") or {}),
                         "判不了那条要摘掉，不能并存两条")
        self.assertIn("「人员出现」", _screen(d),
                      "起草的那条要在这一屏念到 —— A1 之后它可能落在问话里，不在 note 里")
        self.assertEqual(chat.n, 2, "出路是模型给的，这一族一轮（段1 + 段2）")

        d2 = self.data(await self.client.post("/api/ai/intent", json={
            "message": "人员进入", "wait_secs": 60, "session_id": "sess-chg-pass"}))
        cfg = d2.get("config") or {}
        self.assertEqual(d2.get("status"), "pending_confirm", d2)
        self.assertEqual(cfg.get("focus_events"), ["人员进入"], f"点的那条没落进草稿：{cfg}")
        self.assertEqual(cfg.get("approximate") or [], [],
                         "他已经点定了这条写法，就不该再标成我方替他起的近似说法")
        self.assertEqual(chat.n, 2, "点选走代码那条，不再新增调用（2 = 第一轮的段1 + 段2）")

    async def test_clicking_another_way_out_replaces_it(self) -> None:
        """点出路那排里的另一条 = 换说法，不是再加一条。

        12-08 客户在 H5 上照出来的：转写成「羊躺卧出现」后他点了「羊倒地出现」，
        回包的关注里两条都在 —— 并集那条规则是给「有车也要通知我」这种**加一条**用的，
        不该套在"换我方起的近似写法"上。
        """
        sid = "sess-chg-swap"
        self.script_chat(
            _intent_json(supported=False, focus_events=["羊躺卧不动"], mute_events=[],
                         nearest=["羊躺卧出现", "羊倒地出现"], gap="躺卧不动是姿态推断"),
            _intent_json(focus_events=["羊倒地出现"], mute_events=[]))
        first = self.data(await self.client.post("/api/ai/intent", json={
            "message": "羊躺着不动提醒我", "wait_secs": 60, "session_id": sid}))
        labels = [i.get("label") if isinstance(i, dict) else i
                  for i in (first.get("config") or {}).get("focus_events") or []]
        self.assertEqual(labels, ["羊躺卧出现"], first)
        second = self.data(await self.client.post("/api/ai/intent", json={
            "message": "羊倒地出现", "wait_secs": 60, "session_id": sid}))
        again = [i.get("label") if isinstance(i, dict) else i
                 for i in (second.get("config") or {}).get("focus_events") or []]
        self.assertEqual(again, ["羊倒地出现"], f"换说法变成了加一条：{again}")
        self.assertNotIn("羊躺卧出现", str(second.get("config")), "被换掉那条还留着")
        self.assertIn("没有多加一条", str(second.get("note") or ""),
                      f"换了却没说出来：{second.get('note')}")
        # 换掉之后 approximate 该清空：这条是客户自己挑的说法，不是我方拟的
        self.assertNotIn("approximate", second.get("config") or {}, second)

    async def test_clicking_a_way_out_while_time_is_asked_replaces_too(self) -> None:
        """那一屏正在问时段，客户点了出路里的一条 —— 也得是换说法。

        12-08 台上实测漏掉的那一条：出路那排在追问屏上也画，点下去走的是
        ``clarify_time`` 的回答分支，而换说法只接在 ``understand`` 那一路，两条关注并存。
        同一条规则接在几条路上，就要每条都接 —— 与半边钟点那次是同一个错。
        """
        sid = "sess-chg-swap-time"
        self.script_chat(
            _intent_json(supported=False, focus_events=["羊躺卧不动"], mute_events=[],
                         time_range=None, nearest=["羊躺卧出现", "羊倒地出现"],
                         gap="躺卧不动是姿态推断"),
            _intent_json(focus_events=["羊倒地出现"], mute_events=[],
                         time_range={"start": "22:00", "end": "08:00"}))
        first = self.data(await self.client.post("/api/ai/intent", json={
            "message": "羊躺着不动提醒我", "wait_secs": 60, "session_id": sid}))
        self.assertEqual(first.get("status"), "clarify", first)   # 挂在时段那一问上
        second = self.data(await self.client.post("/api/ai/intent", json={
            "message": "羊倒地出现", "wait_secs": 60, "session_id": sid}))
        labels = [i.get("label") if isinstance(i, dict) else i
                  for i in (second.get("config") or {}).get("focus_events") or []]
        self.assertEqual(labels, ["羊倒地出现"], f"在追问屏上点出路，换说法没生效：{labels}")
        self.assertNotIn("approximate", second.get("config") or {}, second)

    async def test_the_way_out_row_survives_the_turn_and_comes_from_the_model(self) -> None:
        """这一排按钮的出处只有一处：模型给的 ``nearest``（12-09 他拍的「没依据就不给按钮」）。

        原来这条测线走的是"当场拒 + 程序那份固定名单"三步序列（点 A 再点 B 只剩 B）。
        兜底名单删了之后，模型给出路时流程改走**转写那一屏**，"点两条要换"这件事在
        :meth:`test_a_clicked_way_out_replaces_instead_of_adding` 与
        :meth:`test_clicking_a_way_out_while_time_is_asked_replaces_too` 两例里已经钉住，
        这里只留这个改动真正要保的那两件事：排还在（跨轮活着）、来源是模型。
        """
        sid = "sess-chg-swap-3"
        self.script_chat(
            _intent_json(supported=False, focus_events=["羊躺卧不动"], mute_events=[],
                         time_range=None, nearest=["人员出现", "物品出现"],
                         gap="躺卧不动是姿态推断"))
        first = self.data(await self.client.post("/api/ai/intent", json={
            "message": "羊躺着不动提醒我", "wait_secs": 60, "session_id": sid}))
        self.assertIn(first.get("status"), ("pending_confirm", "clarify"), first)
        self.assertEqual(self._clickable(first), ["人员出现", "物品出现"],
                         "这一排的出处只能是模型那格（程序那份固定名单已经删了）")
        picked = [i.get("label") if isinstance(i, dict) else i
                  for i in (first.get("config") or {}).get("focus_events") or []]
        self.assertEqual(picked, ["人员出现"], f"转写落的是模型给的第一条：{picked}")

    async def test_an_unrelated_second_sentence_still_adds(self) -> None:
        """反过来钉住：这句不在上一轮给过的出路里，就照旧是**加一条**，不许误删。"""
        sid = "sess-chg-add"
        self.script_chat(
            _intent_json(supported=False, focus_events=["羊躺卧不动"], mute_events=[],
                         nearest=["羊躺卧出现", "羊倒地出现"], gap="躺卧不动是姿态推断"),
            _intent_json(focus_events=["人员出现"], mute_events=[]))
        await self.client.post("/api/ai/intent", json={
            "message": "羊躺着不动提醒我", "wait_secs": 60, "session_id": sid})
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "有人出现也提醒我", "wait_secs": 60, "session_id": sid}))
        labels = [i.get("label") if isinstance(i, dict) else i
                  for i in (d.get("config") or {}).get("focus_events") or []]
        self.assertIn("羊躺卧出现", labels, f"客户没换说法，近似那条却被删了：{labels}")
        self.assertIn("人员出现", labels, d)

    async def test_the_alternatives_named_in_the_note_are_clickable(self) -> None:
        """note 里念出来的那几条必须同时是可点选项 —— 念一遍就定了，等于没给客户选。

        12-08 客户在 H5 上照出来的：note 写着「最接近、而且能设上的有这几个：羊出现、羊躺卧、
        羊静止」，而回包里 ``alternatives`` 是 null、屏上只有时段那一问的按钮。
        根因是「尺子命中 → 转写」那一路只带了 nearest/gap（note 从它造），没带结构化那一份。
        """
        self.script_chat(_intent_json(supported=False, focus_events=["羊躺卧不动"],
                                      mute_events=[], nearest=["羊出现", "羊躺卧", "羊倒地"],
                                      gap="姿态需按画面推断，单帧可能误判"))
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "羊躺着不动提醒我", "wait_secs": 60, "session_id": "sess-chg-alt"}))
        al = self._clickable(d)
        self.assertEqual(al, ["羊出现", "羊躺卧", "羊倒地"],
                         f"出路只在说明里出现、点不到：{d.get('alternatives')}")
        screen = _screen(d)
        for word in al:
            self.assertIn(word, screen, f"选项在屏幕上没被念到（{word}）：{screen}")

    async def test_no_way_out_still_refuses_with_the_reason(self) -> None:
        """模型给不出出路时才回「做不到」，而且按哪一把尺子分开说。"""
        self.script_chat(_intent_json(supported=False, focus_events=["货架物品被移动"],
                                      mute_events=[], nearest=[], gap=""))
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "货架上的物品被动了告诉我", "wait_secs": 60,
            "session_id": "sess-chg-1b"}))
        self.assertEqual(d.get("status"), "unsupported", d)
        self.assertIn("前后两帧", str(d.get("reply") or ""))
        self.assertEqual((d.get("config") or {}).get("focus_events") or [], [],
                         "转写不了时一个标签都不该存")

    async def test_standard_event_still_settable(self) -> None:
        """对照组：同一批里「车辆离开」这种标准事件不许被这一刀带走。"""
        self.script_chat(_intent_json(focus_events=["车辆离开"], mute_events=[]))
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": "车辆离开就提醒我", "wait_secs": 60, "session_id": "sess-chg-2"}))
        self.assertNotEqual(d.get("status"), "unsupported", d)


class ActiveOpenStateApiTest(_AlarmBase):
    """DEV S-085 一族（期望能、实际被拒的 4 条同形状）：主动式开合句在接口上要被接住。

    「有人把门打开提醒我」「把卷帘门开启就通知我」——模型没答 `openable` 那一格时，
    清洗层按封闭物件表对**模型自己给的** subject/evidence 补一次形状校验（判据见
    core.sanitize_intent），换写法那一刀照被动式走：默认落「门开着」这类状态写法，
    原话那条进出路那排可点回来。被动式「门被打开就通知我」行为一字不变作对照。
    开 ALARM_INTENT_V2 才有这一刀 —— 关着时 nearest 不会被模板灌满，本来就走得通。
    """

    def _v2_on(self):
        from unittest import mock
        p = mock.patch("common.alarm_core.intent_v2_on", lambda tenant_id=None: True)
        p.start()
        self.addCleanup(p.stop)

    @staticmethod
    def _open_intent(subject: str, said: str) -> dict:
        return {"subject": subject, "subject_base": "", "direction": "changed", "place": "",
                "subject_scope": "single", "evidence": {"subject": subject, "direction": said,
                                                        "place": ""}}

    async def _sent(self, message, focus_label, subject, ev_dir, sid):
        self._v2_on()
        self.script_chat(_intent_json(supported=True, focus_events=[{"label": focus_label}],
                                      mute_events=[], nearest=[], time_range=None,
                                      intent=self._open_intent(subject, ev_dir)))
        d = self.data(await self.client.post("/api/ai/intent", json={
            "message": message, "wait_secs": 60, "session_id": sid}))
        return d

    async def test_active_door_opener_lands_the_state_wording(self) -> None:
        """「有人把门打开提醒我」：不再回"识别不了/做不到"，默认那条换成「门开着」。"""
        d = await self._sent("有人把门打开提醒我", "有人把门打开", "门", "把门打开",
                             "sess-active-1")
        self.assertNotEqual(d.get("status"), "unsupported", d)
        cfg = d.get("config") or {}
        self.assertIn("门开着", core.rule_labels(cfg.get("focus_events")), cfg)
        self.assertNotIn("有人把门打开", core.rule_labels(cfg.get("focus_events")),
                         "原话那条只能出现在出路那排，不能与「门开着」并成两条规则")
        # 我方起的写法要留痕（规则列表要标出这不是客户原话）；出路那排带不带原话由
        # intent_v2_flow_test 在流程层钉，接口这一屏 config 不回 offered 那格
        self.assertIn("门开着", [str(x) for x in (cfg.get("approximate") or [])], cfg)

    async def test_active_roller_shutter_lands_the_state_wording(self) -> None:
        """「把卷帘门开启就通知我」：同一族，落法是表里那条「卷帘门开启」。"""
        d = await self._sent("把卷帘门开启就通知我", "把卷帘门开启", "卷帘门", "开启",
                             "sess-active-2")
        self.assertNotEqual(d.get("status"), "unsupported", d)
        self.assertIn("卷帘门开启", core.rule_labels(
            (d.get("config") or {}).get("focus_events")), d.get("config"))

    async def test_passive_form_behaviour_is_unchanged(self) -> None:
        """对照组（DEV S-087 今天就能过的那条）：被动式仍换成「门开着」，一字不变。"""
        d = await self._sent("门被打开就通知我", "门被打开", "门", "被打开", "sess-active-3")
        self.assertNotEqual(d.get("status"), "unsupported", d)
        self.assertIn("门开着", core.rule_labels(
            (d.get("config") or {}).get("focus_events")), d.get("config"))
        screen = _screen(d)
        self.assertNotIn("不是一回事", screen, "这一族不该落「跟您要的不是一回事」那句")


class GuidedPendingCtaTest(unittest.TestCase):
    """12-14 C-2：转写留痕那句在**确认屏**不许再挂第二条保存收尾。

    确认屏的 reply 已由 say_pending 给三段式（自带「点『确认并保存』」），留痕句走
    ``guided_note_nocta``（判据见 guided_note 的 cta / events_sentences 的 confirm_bubble）；
    追问屏没有那条气泡，N-007 逐字点名的原句一字不动 —— 两档各钉一条，纯判据：
    不打模型、不走 HTTP、不碰任何环境变量（开关外溢那簇红与这条无关）。
    """

    def _sent(self, confirm_bubble: bool) -> str:
        return "|".join(core._events_sentences(
            draft={"focus_events": ["人员出现"], "mute_events": [], "time_ranges": [],
                   "days": [], "regions": [], "approximate": ["人员出现"]},
            text="有陌生人靠近就提醒我", lang="cn", signals={},
            guided="人员出现", nearest=[], gap="", announced="",
            slot_screen=False, way_options=[], confirm_bubble=confirm_bubble))

    def test_pending_note_keeps_trace_without_second_cta(self) -> None:
        s = self._sent(True)
        self.assertIn("先按「人员出现」为您设置了", s, f"留痕句被删了：{s}")
        self.assertNotIn("我们就为您保存这条规则", s, f"同屏两条保存话：{s}")

    def test_clarify_note_keeps_the_verbatim_uat_sentence(self) -> None:
        self.assertIn("点「确认」我们就为您保存这条规则", self._sent(False),
                      "追问屏那句 N-007 逐字句不许被连坐删掉")


if __name__ == "__main__":
    unittest.main(verbosity=2)
