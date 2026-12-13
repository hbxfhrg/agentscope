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
        self.assertIn("被拿走", said, "那句念的必须是客户自己那几个字，不是字表命中")
        self.assertIn("一张画面看不出来", said, "一条同向写法都没有时才落到那句做不到")
        self.assertNotIn("快递出现", said, "屏上不许再出现那条反向写法")
        opts = [str(o.get("label") if isinstance(o, dict) else o)
                for o in (((on.data or {}).get("alternatives") or {}).get("options") or [])]
        self.assertEqual([], opts, "反向那条不许顶着当出路")
        self.assertEqual("adjacent", self.ctx.get("intent_decision"))

    def test_a_model_supplied_marker_does_not_disable_the_guard(self) -> None:
        """让路的记号只认流程自己上的那格：模型回一份带 `label_ok` 的 JSON 不算"已经换过写法"。

        这条是自查照出来的洞，不是猜的：先前读的是 `ext.get("label_ok")`，而 `ext` 就是模型答的那份。
        """
        stub = _reply(["门口出现人员"], self._INTENT, label_ok=True)
        res = self._run(self.SAID, stub, True)
        self.assertFalse(res.ok, "模型自己填的记号不该把这一刀关掉")
        self.assertIn("一张画面看不出来", str(res.error or ""), "落到那条没出路的屏")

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

    def test_the_no_way_out_screen_keeps_internal_marks_off(self) -> None:
        """一条同向写法都没有时那一屏：不给按钮、不带内部记号，念的是客户自己那几个字。
        （12-13 之前这一族还有「可以先设成…」那一屏，现在写法直接落草稿走确认屏。）"""
        res = self._run(self.SAID, _reply(["门口出现人员"], self._INTENT,
                                          nearest=["门口出现人员"]), True)
        said = str(res.error or "")
        self.assertIn("被拿走", said, said[:120])
        self.assertNotIn("判点", said, "内部记号不许上屏")
        self.assertNotIn("**", said, "对客句子不许带标记")
        opts = [str(o.get("label") if isinstance(o, dict) else o)
                for o in (((res.data or {}).get("alternatives") or {}).get("options") or [])]
        self.assertEqual([], opts, "反向那条不该被摆成出路")

    def test_a_changed_sentence_without_a_way_out_is_not_invented(self) -> None:
        """「增氧机停了」这种：物件还在、变的是自身状态。

        模型按提示词第 8 条④给了空 `nearest` = 它认为没有方向一致的写法，程序就该照实说做不到。
        12-13 我曾把 absent 与 changed 合成一式，硬造出「增氧机不在」——那是替模型补了一条
        方向相反的写法，这条测线钉住不再犯。
        """
        stopped = _reply([], dict(self._INTENT, direction="changed", subject="增氧机",
                                  evidence={"subject": "增氧机", "direction": "停了", "place": ""}),
                         nearest=[])
        res = self._run("增氧机停了告诉我", stopped, True)
        said = str(res.error or "")
        self.assertNotIn("增氧机不在", said, "不许编一条「X不在」顶上")
        self.assertNotIn("增氧机出现", said, "也不许编一条「X出现」顶上")
        self.assertNotIn("**", said, "对客句子不许带标记")
        opts = [str(o.get("label") if isinstance(o, dict) else o)
                for o in (((res.data or {}).get("alternatives") or {}).get("options") or [])]
        self.assertEqual([], opts, "模型没给写法时这一屏不该有按钮")

    def test_the_cause_lands_as_its_result_state(self) -> None:
        """「门口有快递被拿走」→ 落「快递不在」并**往下走**：确认屏念的就是这个结果。

        12-13 他把这一条提成关键规则（提示词第 6 条）。上一版这一屏回「可以先设成…」，
        客户点那颗之后下一轮又被同一刀拒回去（实测第二轮仍是 unsupported），因为那一屏
        不落草稿 —— `offered` 记不住，认不出"这句就是他挑的那条"。
        """
        res = self._run(self.SAID, _reply(["快递不在"], self._INTENT, nearest=[]), True)
        self.assertTrue(res.ok, res.error)
        draft = (res.data or {}).get("draft") or {}
        self.assertEqual(["快递不在"], core.rule_labels(draft.get("focus_events")), draft)
        self.assertEqual(["快递不在"], core.rule_labels(draft.get("approximate")),
                         "这条不是客户原话，要按我方起的写法留痕")
        self.assertIn("快递不在", core.rule_labels(draft.get("offered")),
                      "客户要改回自己那句时那颗还在")
        # 说破那句挂在确认屏 note 上（判据是写法形状，不建物件词表）
        self.assertIn("misread_absent", core.misread_keys(["快递不在"], self.SAID))
        self.assertNotIn("misread_absent", core.misread_keys(["人员出现"], "门口有人出现提醒我"))
        # 这一条是**关键规则**，不是出路那一格的补充（判据在正文里钉住，挪走就报红）
        self.assertIn("这一族**不许判做不到**", core._intent_system(None, None))
        # 那一屏只说一次「差在哪一层」：落了结果状态就不该再念那句前后两帧
        note, _blk = core.guided_parts({"nearest": [], "gap": ""}, "快递不在", self.SAID)
        self.assertNotIn("前后两帧", note, note[:120])
        self.assertIn("快递不在", note, note[:120])

    def test_a_changed_sentence_lands_its_result_state(self) -> None:
        """changed 与 absent 同一条口：模型把状态写法落在 `focus_events` 时就照它落草稿。

        12-13 实测（raw_intent_dump）：「增氧机停了」模型答 focus=['增氧机停止运转']、
        nearest 空 —— 上一版只看 nearest，把模型给的那条丢了，屏上回「做不到」。
        """
        stopped = _reply(["增氧机停止运转"], dict(self._INTENT, direction="changed",
                                                subject="增氧机",
                                                evidence={"subject": "增氧机", "direction": "停了",
                                                          "place": ""}), nearest=[])
        res = self._run("增氧机停了告诉我", stopped, True)
        self.assertTrue(res.ok, res.error)
        draft = (res.data or {}).get("draft") or {}
        self.assertEqual(["增氧机停止运转"], core.rule_labels(draft.get("focus_events")), draft)
        self.assertEqual(["增氧机停止运转"], core.rule_labels(draft.get("approximate")))
        # 换了词的结果状态认不出缺失形状 → 挂的是「现在是什么样子」那一句，由落点这一步记账
        self.assertIn("misread_state", draft.get("misread_hits") or [], draft.get("misread_hits"))
        self.assertEqual("停了", draft.get("change_said"), "那句要填客户自己那几个字")

    def test_collapse_keeps_its_own_word_and_skips_the_process_note(self) -> None:
        """TC-CORP-S-002「货物倒塌了提醒」：客户已说出那个看得见的状态 → 不挂「看不出来」。

        复核结论（有证据）：「货物倒塌」是识别侧正文（alarm_prompts 第 2 层）就列为**单帧可见**
        的事件（货堆塌在地上这一帧就看得见），不是"摔倒→倒地"那种要靠前后两帧的过程。真模型这一句
        仍答 `direction=changed`（capture_intent 抓到的载荷），流程照「过程→结果」那一路落「货物倒塌」，
        出口本来会念「「倒塌」是个过程，一张画面看不出来；我们按……「货物倒塌」给您设上」—— 落的写法
        里就含「倒塌」，自相矛盾。修在流程那一层（core.kept_own_state_word）：**落下来的写法本就在客户
        那句原话里（我方没换成别的说法）就不算降级**，`change_said` 不置，那句「看不出来」就不挂。
        """
        said = "货物倒塌了提醒"
        payload = _reply(["货物倒塌"], {
            "subject": "货物", "subject_base": "无", "direction": "changed", "place": "",
            "place_regions": [], "subject_scope": "single", "openable": False,
            "end_topic": False,
            "evidence": {"subject": "货物", "direction": "倒塌了", "place": ""}}, nearest=[])
        res = self._run(said, payload, True)
        self.assertTrue(res.ok, res.error)
        draft = (res.data or {}).get("draft") or {}
        self.assertEqual(["货物倒塌"], core.rule_labels(draft.get("focus_events")), draft)
        # 关键：这句落的是客户自己那几个字，不算降级 → 那句「是个过程，一张画面看不出来」不挂
        self.assertFalse(draft.get("change_said"), str(draft.get("change_said")))
        self.assertEqual("", core.change_downgrade_note(draft), core.change_downgrade_note(draft))
        opts = [str(o.get("label") if isinstance(o, dict) else o)
                for o in (((res.data or {}).get("alternatives") or {}).get("options") or [])]
        self.assertEqual([], opts, res.data)

    def test_a_really_derived_change_still_says_it_needs_two_frames(self) -> None:
        """控制组反证：我方**确实换了个说法**（被拿走→不在）时降级那句必须留着（三段式说"有出入"）。

        这道闸只摘「照抄客户自己那几个字」那种（货物倒塌）；真正降级出来的一条（「快递不在」不在
        客户那句原话里）仍要说破"设的是结果、不是被拿走那一下"，否则又回到"配了条看不见的规则"。
        """
        said = "门口有快递被拿走提醒我"
        payload = _reply(["快递不在"], {
            "subject": "快递", "subject_base": "包裹", "direction": "absent", "place": "门口",
            "place_regions": [], "subject_scope": "single", "openable": False, "end_topic": False,
            "evidence": {"subject": "快递", "direction": "被拿走", "place": "门口"}}, nearest=[])
        res = self._run(said, payload, True)
        self.assertTrue(res.ok, res.error)
        draft = (res.data or {}).get("draft") or {}
        self.assertEqual(["快递不在"], core.rule_labels(draft.get("focus_events")), draft)
        self.assertEqual("被拿走", draft.get("change_said"), "真降级那条仍要记账这句")
        # 降级三段式（S2 语气）：仍说得出"与原描述有出入"，且不再有"提醒您"承诺口气
        note = core.change_downgrade_note(draft)
        self.assertIn("有些出入", note, note)
        self.assertIn("暂时按「快递不在」", note, note)
        self.assertNotIn("提醒您", note, "R-11 改中性")

    def test_blocked_object_lands_own_word_and_skips_the_note(self) -> None:
        """TC-CORP-S-063「消防栓被东西挡住了提醒我」：照客户词落「消防栓被挡住」→ 不挂那句。

        闸用**子序列**（客户原话按原序能拼出这条写法，允许中间夹「东西」这种填充词），所以
        「消防栓被挡住」判为照原词落、不算降级 → 那句「看不出来」不挂。
        """
        self.assertTrue(core.kept_own_state_word("消防栓被东西挡住了提醒我", "消防栓被挡住"))
        said = "消防栓被东西挡住了提醒我"
        payload = _reply([{"label": "消防栓被挡住", "count": None}], {
            "subject": "消防栓", "subject_base": "无", "direction": "changed", "place": "",
            "place_regions": [], "subject_scope": "single", "openable": False, "end_topic": False,
            "evidence": {"subject": "消防栓", "direction": "被东西挡住了", "place": ""}}, nearest=[])
        res = self._run(said, payload, True)
        self.assertTrue(res.ok, res.error)
        draft = (res.data or {}).get("draft") or {}
        self.assertEqual(["消防栓被挡住"], core.rule_labels(draft.get("focus_events")), draft)
        self.assertFalse(draft.get("change_said"), str(draft.get("change_said")))
        self.assertEqual("", core.change_downgrade_note(draft), core.change_downgrade_note(draft))

    def test_blocked_object_reworded_to_synonym_still_notes(self) -> None:
        """残留（诚实钉住）：换成没写过的「遮挡」时子序列也接不住 → 那句仍挂。

        子序列放宽的是"跳过客户自己塞的填充词"，不是"允许换成同义词"。新字（遮）说明是我方起的写法，
        按降级说破没错；要连这也收干净靠提示词让模型先保留客户原词（本轮已加），不是放宽到乱序匹配
        —— 那会把「被拿走→不在」「摔倒→倒地」这类真降级误摘。
        """
        self.assertFalse(core.kept_own_state_word("消防栓被东西挡住了提醒我", "消防栓被遮挡"))
        said = "消防栓被东西挡住了提醒我"
        payload = _reply([{"label": "消防栓被遮挡", "count": None}], {
            "subject": "消防栓", "subject_base": "无", "direction": "changed", "place": "",
            "place_regions": [], "subject_scope": "single", "openable": False, "end_topic": False,
            "evidence": {"subject": "消防栓", "direction": "被东西挡住了", "place": ""}}, nearest=[])
        res = self._run(said, payload, True)
        self.assertTrue(res.ok, res.error)
        draft = (res.data or {}).get("draft") or {}
        self.assertEqual(["消防栓被遮挡"], core.rule_labels(draft.get("focus_events")), draft)
        self.assertEqual("被东西挡住了", draft.get("change_said"))

    def test_an_echo_of_the_action_phrase_is_not_landed(self) -> None:
        """模型把客户那句动作原样当写法回（「门被打开」）时不落 —— 那是一条永远不会命中的规则。

        判据是拿**客户自己那几个字**比（`evidence.direction`），不是状态词表。
        """
        echo = _reply(["车辆被挪动过"], dict(self._INTENT, direction="changed", subject="车",
                                          evidence={"subject": "车", "direction": "被挪动过",
                                                    "place": ""}), nearest=[])
        res = self._run("门口那辆车被挪动过提醒我", echo, True)
        self.assertFalse(res.ok, res.data)
        self.assertIn("被挪动过", str(res.error or ""))

    def test_the_two_result_sentences_need_his_own_words(self) -> None:
        """「还在不在」与「现在是什么样子」各管一族，且**填不出他那几个字就不挂**。

        12-13 他这两句连着定的：先是「这一块还有没有它」被读到「增氧机停了」那一屏上（说错了），
        再是「这些回复不是让大模型说人话吗，为啥还有这么多套话」—— 无主语的通用句就是套话。
        """
        absent = core.misread_note(["快递不在"], "", "cn", ["misread_absent"], word="被拿走")
        state = core.misread_note(["增氧机停止运转"], "", "cn", ["misread_state"], word="停了")
        self.assertIn("它还在不在，不是「被拿走」那一下", absent, absent)
        self.assertIn("现在是什么样子，不是「停了」那一下", state, state)
        self.assertNotIn("还在不在", core.misread_note(["快递不在"], "", "cn", ["misread_absent"]))
        self.assertNotIn("什么样子", core.misread_note(["增氧机停止运转"], "", "cn",
                                                      ["misread_state"]))

    def test_all_events_without_naming_them_asks_which_ones(self) -> None:
        """「白天所有事件都报」= 哪些事件他没说，跟"没说"是同一件事 —— 问，不替他填。

        12-13 他这条口径：时段是一条规则共享的、区域可以按事件分别挂，所以不需要拆成多条；
        要定的只是"全部"到底指哪几类，那必须他自己说。
        """
        from flows.engine import FlowSuspend
        # 替身按**模型真会给的形状**写：它把常见清单全填进 focus_events（这正是旧口径），
        # 路由必须把这一档拦下来去问「是指哪几类」，而不是照单落库
        all_of_it = _reply(["人员出现", "车辆出现"], dict(self._INTENT, subject="事件",
                                                         subject_base="无", subject_scope="all",
                                                         direction="present",
                                                         evidence={"subject": "所有事件",
                                                                   "direction": "出现",
                                                                   "place": ""}),
                           nearest=[])
        with self.assertRaises(FlowSuspend) as cm:
            self._run("白天所有事件都报", all_of_it, True)
        self.assertTrue(str(cm.exception).strip(), "那一问得有给人读的一句")
        self.assertEqual(core.ASK_EVENTS, getattr(cm.exception, "asked", None),
                         "要问的是「盯哪一类事件」那一问")

    def test_the_absence_label_follows_the_object_kind(self) -> None:
        """缺失写法按对象分：**人说「无人」，物说「X不在」**；没点出东西就不给写法。

        12-12 他这条：「形状 {subject}不在 对物件行（快递不在、货物不在），对人不行」。
        12-13 追加：`subject` 为空（客户只说「目标」「那个」）时**不再编一条「目标不在」**——
        那是代码替客户补的对象。泛指由模型把 subject 留空来表达，程序据此去问"是什么东西"。
        """
        # 写法来自模型，且**照它给的语言原样用**（12-13 他这句：「为啥还有拼『不在』这种做法，
        # 不是由大模型给出？」——代码拼的必然要么方向不对、要么与那一屏语言打架）
        # 第一条当默认落点，其余几条留在可点那一排
        for given in (["无人"], ["快递不在", "门口看不到快递"], ["parcel missing"]):
            with self.subTest(given=given[0]):
                res = self._run(self.SAID, _reply([], self._INTENT, nearest=given), True)
                self.assertTrue(res.ok, res.error)
                draft = (res.data or {}).get("draft") or {}
                self.assertEqual([given[0]], core.rule_labels(draft.get("focus_events")), draft)
                self.assertEqual(given, core.rule_labels(draft.get("offered")), draft)
        # 空 subject（客户只说「目标」「那个」）：挂起问对象，而不是编一条「目标不在」
        from flows.engine import FlowSuspend
        with self.assertRaises(FlowSuspend) as cm:
            self._run(self.SAID, _reply([], dict(self._INTENT, subject="")), True)
        self.assertIn("要盯什么", str(cm.exception), str(cm.exception)[:80])

    def test_an_absence_event_hits_like_any_other_event(self) -> None:
        """「快递不在」是一个**正经事件名**：识别侧报出来就算命中，判定逻辑一条，不取反。

        12-12 定这条的理由（他原话）：代码算得出"这一帧没报出它"，但普通人看不懂 ——
        「门口无人」谁都读得懂，"人出现了但不在那块"是程序逻辑。所以让识别侧把缺失
        当成事件报进 `detected_events`（见提示词 3a），命中仍是"依据落在报出的事件里"。
        """
        self.assertEqual("快递", core.negative_label("快递不在"))   # 只用来认形状（屏显/精度提示）
        self.assertEqual("", core.negative_label("快递出现"))
        # 报出了这个事件 → 命中照留，依据仍是它自己
        self.assertEqual([{"rule": "快递不在", "kind": "focus", "hit": True,
                           "basis": "快递不在"}],
                         core._clean_rule_hits(
                             [{"rule": "快递不在", "kind": "focus", "hit": True,
                               "basis": "快递不在"}], ["人员进入", "快递不在"]))
        # 没报出来 → 那道统一的闸照旧把它退回不命中（不给"没有依据"的命中开洞）
        self.assertEqual([{"rule": "快递不在", "kind": "focus", "hit": False, "basis": ""}],
                         core._clean_rule_hits(
                             [{"rule": "快递不在", "kind": "focus", "hit": True,
                               "basis": ""}], ["人员进入"]))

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


class OpenStateBeyondWordListTest(_FlowBase):
    """词表外的物件（大门/栅栏）：开着这一族能不能设，不该由表里有没有那个词决定。

    12-12 之前：`open_state_wording('仓库大门被推开')` 回空 → 这一族整段跳过 →
    句子被当成"要靠前后两帧"拒掉。现在模型答 `openable=true` + 主体「大门」，
    程序照同一物件换成状态写法「大门开着」入库，原话那条进出路那排可点回来。
    """

    SAID = "仓库大门被推开就提醒我"

    def _payload(self):
        return _reply([{"label": "大门被推开"}],
                      {"subject": "大门", "subject_base": "无", "direction": "changed",
                       "place": "仓库", "subject_scope": "single", "openable": True,
                       "evidence": {"subject": "大门", "direction": "被推开", "place": "仓库"}})

    def test_the_state_form_is_set_instead_of_refusing(self) -> None:
        res = self._run(self.SAID, self._payload(), True)
        self.assertTrue(res.ok, res.error)
        labels = core.rule_labels((res.data or {}).get("draft", {}).get("focus_events"))
        self.assertEqual(["大门开着"], labels, labels)
        # 原话那条没丢：它进出路那排，客户点一下就换回去
        self.assertIn("大门被推开", [str(x) for x in ((res.data or {}).get("draft", {})
                                                  .get("offered") or [])], res.data)

    def test_a_candidate_list_does_not_skip_the_swap(self) -> None:
        """12-12 现跑照出来的回归：模型顺手给了联想候选，换写法那一整段就被旧前提跳过。

        「门被打开」本该换成「门开着」入库（DEV S-085/086/087 期望=能），实际却被"做不到"那一刀拒掉。
        优先权因此改由 `openable` 给，**不再看 nearest 空不空**。
        """
        payload = _reply([{"label": "门被打开"}],
                         {"subject": "门", "subject_base": "无", "direction": "changed",
                          "place": "", "subject_scope": "single", "openable": True,
                          "evidence": {"subject": "门", "direction": "被打开", "place": ""}},
                         nearest=["门口出现人员", "人员出现"])
        res = self._run("门被打开就提醒我", payload, True)
        self.assertTrue(res.ok, res.error)
        self.assertEqual(["门开着"], core.rule_labels(
            (res.data or {}).get("draft", {}).get("focus_events")), res.data)

    def test_an_already_state_label_is_not_refused(self) -> None:
        """写法本身已经是状态形式（「卷帘门开启」）时不能再当"要两帧"拒掉。

        12-12 现跑照出来的第四条：换写法那步正确地什么都没换（替换词与原标签一字不差），
        于是句子接着落到"做不到"那一刀 —— 可"卷帘门开着"这一帧就看得见。
        """
        payload = _reply([{"label": "卷帘门开启"}],
                         {"subject": "卷帘门", "subject_base": "无", "direction": "changed",
                          "place": "", "subject_scope": "single", "openable": True,
                          "evidence": {"subject": "卷帘门", "direction": "开启", "place": ""}})
        res = self._run("卷帘门开启报警", payload, True)
        self.assertNotIn("不是一回事", str(res.error or ""), res.error)

    def test_off_state_is_left_alone(self) -> None:
        """开关关着时这一族仍按词表走（现表认不出「大门被推开」）—— 旧档一个字没变。"""
        res = self._run(self.SAID, self._payload(), False)
        labels = core.rule_labels((res.data or {}).get("draft", {}).get("focus_events"))
        self.assertNotIn("大门开着", labels, labels)


class FallbackWayOutTest(_FlowBase):
    """A5：那句确实设不了时，屏上也要有一颗能点的东西（19 句里 8 句原本什么都没有）。"""

    def test_distance_gives_a_tappable_way_out(self) -> None:
        intent = {"subject": "人", "subject_base": "人", "direction": "present",
                  "place": "货架", "subject_scope": "single",
                  "evidence": {"subject": "人", "direction": "有人", "place": "货架"}}
        # 模型给了写法 → 那颗可点，且用的就是它给的那条
        got = self._run("离货架两米内有人就提醒",
                        _reply([], intent, nearest=["货架旁出现人员"], supported=False,
                               unsupported_reason="要判距离"), True)
        opts = [str(o.get("label") if isinstance(o, dict) else o)
                for o in (((got.data or {}).get("alternatives") or {}).get("options") or [])]
        self.assertIn("货架旁出现人员", opts, opts)
        # 模型一条都没给 → 不拼「人出现」，照实说做不到
        none = self._run("离货架两米内有人就提醒",
                         _reply([], intent, nearest=[], supported=False,
                                unsupported_reason="要判距离"), True)
        opts2 = [str(o.get("label") if isinstance(o, dict) else o)
                 for o in (((none.data or {}).get("alternatives") or {}).get("options") or [])]
        self.assertNotIn("人出现", opts2, opts2)

    def test_model_candidates_come_first(self) -> None:
        """模型给了联想时它排第一 —— 模板那条（「人出现」）比它泛，抢第一颗等于盖掉更贴句子的。

        12-12 现跑照出来的次序错：`['人出现', '货架旁出现人员']`。
        模板仍可作为后面的补位，不禁止出现。
        """
        payload = _reply([], {"subject": "人", "direction": "present", "place": "货架",
                              "evidence": {"subject": "人", "direction": "有人", "place": "货架"}},
                         nearest=["货架旁出现人员"], supported=False,
                         unsupported_reason="要判距离")
        res = self._run("离货架两米内有人就提醒", payload, True)
        opts = [str(o.get("label") if isinstance(o, dict) else o)
                for o in (((res.data or {}).get("alternatives") or {}).get("options") or [])]
        self.assertEqual("货架旁出现人员", opts[0] if opts else "", opts)


class NextTurnTest(unittest.TestCase):
    """12-12 宏视新加：客户明确收尾时先问「要开始下一轮吗」，答案在每轮开头判（零调用）。"""

    def _run(self, text, payload=None, ctx_extra=None):
        import asyncio
        from unittest import mock

        from flows.engine import FlowSuspend
        ctx = {"text": text, "lang": "", "turn": 2, "tenant_id": None}
        ctx.update(ctx_extra or {})

        async def fake(system, user, **kw):
            return payload or self._END

        with mock.patch.object(core, "chat_completion", fake), \
                mock.patch.object(core, "intent_v2_on", lambda t=None: True):
            try:
                return "result", asyncio.run(steps.understand(ctx)), ctx
            except FlowSuspend as s:
                return "asked", s, ctx

    _END = _reply([], {"subject": "", "direction": "unknown", "place": "",
                       "subject_scope": "single", "end_topic": True,
                       "evidence": {"subject": "", "direction": "", "place": ""}})
    _CARRIED = {"focus_events": ["门口出现人员"], "approximate": ["门口出现人员"],
                "mute_events": [], "said_text": "门口有人就提醒我"}

    def test_a_clear_wrapup_asks_first(self) -> None:
        kind, got, _ctx = self._run("换个话题吧", ctx_extra={"draft": dict(self._CARRIED)})
        self.assertEqual("asked", kind, got)
        self.assertIn("开始下一轮", str(got), got)
        self.assertEqual([core.NEXT_TURN_YES, core.NEXT_TURN_NO], list(got.options or []))

    def test_switching_topics_mid_question_asks_before_answering(self) -> None:
        """上一屏挂在别的问题上时，「换个话题」不能被判成对那一问的回答。

        12-12 两轮端到端照出来的：挂着「要不要圈区域」那一问时说「换个话题」，
        模型把它当成答案判、`end_topic` 那格就空了，于是流程直接跳到下一问 —— 客户那句收尾
        被吃掉。所以这条走抢答（同确认/驳回四类：只省一次调用，长句仍交模型那一格）。
        """
        kind, got, _ctx = self._run("换个话题", ctx_extra={
            "_suspend_asked": core.ASK_REGION_WHOLE,
            "draft": dict(self._CARRIED)})
        self.assertEqual("asked", kind, got)
        self.assertIn("开始下一轮", str(got), str(got)[:120])
        self.assertEqual(core.ASK_NEXT_TURN, getattr(got, "asked", None), got)

    def test_no_topic_to_close_does_not_ask(self) -> None:
        """新会话第一句就说「换个话题」：这一会话还没设过任何东西，不该问"上一轮那条没保存"。

        12-12 线上现跑照出来的 —— 问一句关于不存在的东西，比不问更像机器没听懂。
        """
        kind, got, _ctx = self._run("换个话题吧")
        self.assertEqual("result", kind, got)

    def test_a_normal_sentence_while_pending_is_not_treated_as_switch(self) -> None:
        """正常回答/正常说一句新需求，都不该被抢答成换轮。"""
        for phrase in ("不区分区域（整个画面都管）", "门口有包裹放下提醒我"):
            fresh = _reply(["门口有包裹放下"],
                           {"subject": "包裹", "direction": "present", "place": "门口",
                            "subject_scope": "single", "end_topic": False,
                            "evidence": {"subject": "包裹", "direction": "放下", "place": "门口"}})
            kind, got, _ctx = self._run(phrase, fresh, {"_suspend_asked": core.ASK_REGION_WHOLE,
                                                        "draft": dict(self._CARRIED)})
            self.assertEqual("result", kind, (phrase, got))
            self.assertNotEqual("ask_next_turn", getattr(got, "asked", None), (phrase, got))

    def test_adding_another_rule_does_not_ask(self) -> None:
        """「再加一条」是追加，不能被打断成"要开始下一轮吗"。"""
        payload = _reply(["车辆出现"], {"subject": "车", "direction": "present", "place": "",
                                        "subject_scope": "single", "end_topic": False,
                                        "evidence": {"subject": "车", "direction": "出现",
                                                     "place": ""}})
        kind, got, _ctx = self._run("再加一条，有车辆出现就提醒我", payload)
        self.assertEqual("result", kind, got)
        self.assertTrue(getattr(got, "ok", False), got.error)

    def test_yes_reopens_the_session_without_a_model_call(self) -> None:
        for ans in (core.NEXT_TURN_YES, "可以", "好"):
            kind, got, _ctx = self._run(ans, ctx_extra={
                "_suspend_asked": core.ASK_NEXT_TURN,
                "_suspend_state": dict(self._CARRIED), "__decision__": ans})
            self.assertEqual("result", kind, (ans, got))
            data = got.data or {}
            self.assertTrue(data.get("reset"), (ans, data))
            self.assertEqual("门口出现人员", data.get("unconfirmed_label"), (ans, data))
            self.assertEqual(0, (data.get("usage") or {}).get("calls"),
                             (ans, "点答案不该再打模型"))

    def test_no_says_resend_last_without_a_model_call(self) -> None:
        for ans in (core.NEXT_TURN_NO, "不用"):
            kind, got, _ctx = self._run(ans, ctx_extra={
                "_suspend_asked": core.ASK_NEXT_TURN,
                "_suspend_state": dict(self._CARRIED), "__decision__": ans})
            self.assertEqual("result", kind, got)
            data = got.data or {}
            self.assertTrue(data.get("resend_last"), (ans, data))
            self.assertEqual(self._CARRIED["focus_events"],
                             core.rule_labels((data.get("draft") or {}).get("focus_events")),
                             (ans, "草稿必须一字不动地带回去"))
            self.assertEqual(0, (data.get("usage") or {}).get("calls"), (ans, data))

    def test_an_unrelated_answer_is_taken_as_a_new_sentence(self) -> None:
        """客户没答这一问、而是接着说了条新需求 → 当新的一句往下走，不再追第二遍问。

        判据是**不加词表**：短答词只认整句 ≤8 字的那些，长句一律交回模型那格。
        """
        fresh = _reply(["门口有包裹放下"],
                       {"subject": "包裹", "direction": "present", "place": "门口",
                        "subject_scope": "single", "end_topic": False,
                        "evidence": {"subject": "包裹", "direction": "放下", "place": "门口"}})
        kind, got, _ctx = self._run("门口有包裹放下提醒我", fresh, {
            "_suspend_asked": core.ASK_NEXT_TURN,
            "_suspend_state": dict(self._CARRIED), "__decision__": "门口有包裹放下提醒我"})
        self.assertEqual("result", kind, got)
        self.assertFalse((got.data or {}).get("resend_last"), got.data)
        self.assertFalse((got.data or {}).get("reset"), got.data)

    def test_the_answer_marker_is_picked_up_after_use(self) -> None:
        """这一问的号牌用完要从 ctx 摘掉：留着它，后面的追问步骤会把它当成自己那一格的问题。

        12-12 浏览器实测那条：答案轮 `clarify_scope` 拿 `ask_next_turn` 去查提示词部件 →
        当场报错（任务行 error 就是那串键名）→ 那一屏退成「没听出您想盯的是哪一类事件」。
        """
        for ans in (core.NEXT_TURN_YES, core.NEXT_TURN_NO):
            kind, got, ctx = self._run(ans, ctx_extra={
                "_suspend_asked": core.ASK_NEXT_TURN,
                "_suspend_state": dict(self._CARRIED), "__decision__": ans})
            self.assertEqual("result", kind, (ans, got))
            self.assertIsNone(ctx.get("_suspend_asked"), (ans, ctx.get("_suspend_asked")))
            self.assertIsNone(ctx.get("__decision__"), ans)


if __name__ == "__main__":
    unittest.main(verbosity=2)
