# -*- coding: utf-8 -*-
"""AI 值守两条链路的正文段：搬进来前后逐字节相同，改一格当场进请求。

跑法::

    python app/tests/alarm_prompts_test.py

这一层做的是 D3 那件事：识别侧和配置侧的提示词正文，从 ``common/alarm_core.py`` 旁边
那几个模块常量换成编排台上的格子。用例盯四件事，顺序和改造时的担心一一对应：

1. **零覆盖 = 改造前那一版**：九个拼装点各钉一个 sha1 + 字数。这些数字是改造当次拿
   ``git show HEAD`` 那份字面量现算出来对照过的（``logs/alarm_prompt_diff.py``），
   所以钉子钉的是「搬的过程没顺手改字」，不是「新代码和自己一致」这种自证。
2. **清单契约**：页面显示的那一格和运行时读的那一格是同一份段规格，程序往槽位里填的
   东西在页面上数得出来（``slots``），不然业务改完看不见自己动过哪一处。
3. **写入校验**：拦得住三类「存进去要等跑一次真调用才发现」的错 —— 删掉程序槽位、
   写一个参数页上没有的变量、花括号漏转义。这三条在标签提取那边各红过一次。
4. **覆盖真的进请求**：把 ``vl_completion`` / ``chat_completion`` 替掉看传进去的
   system/user，而不是只看拼装函数自己算得对不对；删掉那行覆盖要能回到代码默认。
"""
import os
import sys
import hashlib
import unittest
from unittest import mock

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from common import alarm_core as ac            # noqa: E402
from common import alarm_prompts as ap         # noqa: E402
from common import flow_params as fpr          # noqa: E402
from common import prompt_overrides as po      # noqa: E402

R, C = ap.FLOW_RECOGNIZE, ap.FLOW_CONFIG
P_NODE, U_NODE, T_NODE = ap.NODE_PERCEIVE, ap.NODE_UNDERSTAND, ap.NODE_CLARIFY_TIME

MSG = "有人进院子就提醒我"
DETAIL = "感知结果缺必要字段 summary"
REGION = "院子"


def _vl_json(**over) -> str:
    """一份能过合规校验的感知结果（字段口径照 ``alarm_api_test._perception_json``）。

    替身回的内容不合规时 ``perceive`` 会连打三次然后抛错，用例就看不了「这一格真的进
    了那次请求」—— 所以这里给的是合规答案，只在需要演练回灌那一次才故意给坏文本。
    """
    import json

    base = {"scene": "院子/庭院", "has_valuable_target": True,
            "detected_events": ["人员出现"],
            "targets": [{"label": "人", "bbox": [0.1, 0.2, 0.3, 0.6],
                         "confidence": 0.9}],
            "summary": "有人在院子里走动", "rationale": "画面中部一名人员跨入院门"}
    base.update(over)
    return json.dumps(base, ensure_ascii=False)


class SplitSystemsTest(unittest.TestCase):
    """B-2 前置：两段 system 造出来了，各自只管一件事（这一步还没接上调用）。

    判据不是字数好看，是**边界不串**：段1 不该再要求模型输出时段/区域这些配置字段，
    段2 不该再答 `intent` 那一格 —— 方向只有一个出处（R1 那条总则）。
    """

    def test_semantic_system_carries_only_the_fact_job(self) -> None:
        sem = ap.semantic_system()
        self.assertIn("subject_scope", sem)
        self.assertIn("结果状态", sem)
        self.assertNotIn('"mute_abstract"', sem, "段1 不该答配置字段")
        self.assertNotIn('"region_scope"', sem, "段1 不该答区域绑定")

    def test_config_system_no_longer_answers_the_intent_cell(self) -> None:
        cfg = ap.config_system()
        self.assertIn("time_ranges", cfg)
        self.assertIn("region_scope", cfg)
        self.assertNotIn("subject_scope", cfg, "方向只有一个出处：段2 不再答 intent")

    def test_both_render_without_breaking_the_format_placeholders(self) -> None:
        # 正文里的花括号是给 str.format 用的；拆段时若把双写切坏，这里当场 KeyError/ValueError
        for fn in (ap.semantic_system, ap.config_system):
            text = fn()
            self.assertNotIn("{{", text.replace('{"', "").replace('"}', ""),
                             "拼装后不该留下未处理的双花括号")

class IntentSectionsTest(unittest.TestCase):
    """B-1：正文按职责切成六段，但**拼装结果逐字节不变**。

    切段是为了第 2 步能分段发送；这一步只切不改，所以拼回去必须等于原文 ——
    不等于就说明边界切错（少一段或多一段都会红）。
    """

    NAMES = ("CONFIG", "FACT", "SUMMARY", "WAYOUT", "INTENT", "TAIL")

    def test_the_sections_rebuild_the_body(self) -> None:
        parts = ap._split_intent_sections()
        self.assertEqual(list(self.NAMES), [n for n, _ in ap.INTENT_SECTIONS])
        self.assertEqual(ap.INTENT_SYSTEM, "".join(parts))

    def test_every_section_carries_its_own_job(self) -> None:
        parts = {n: seg for (n, _), seg in zip(ap.INTENT_SECTIONS, ap._split_intent_sections())}
        self.assertTrue(all(len(x) > 20 for x in parts.values()), {k: len(v) for k, v in parts.items()})
        self.assertIn("focus_events", parts["FACT"])          # 写法那组规矩
        self.assertIn("nearest", parts["WAYOUT"])              # 出路那组
        self.assertIn("subject_scope", parts["INTENT"])        # intent 那一格
        self.assertIn("【当前会话状态】", parts["TAIL"])


class _Clean(unittest.TestCase):
    """覆盖表和参数表都清空再用：正文只该由这一条用例写进去的那几行决定。"""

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

    def put(self, flow_type: str, node: str, part: str, content: str) -> None:
        po._vals[(flow_type, node, part)] = content

    def param(self, flow_type: str, name: str, value: str) -> None:
        fpr._rows[(flow_type, name)] = {"kind": "prompt", "value": value,
                                        "label": "", "note": "", "binds_to": ""}
        fpr._bump()


# ---------------------------------------------------------------------------
# 1. 零覆盖正文的冻结基线
# ---------------------------------------------------------------------------

class PromptBaselineTest(_Clean):
    """九处在「一条覆盖都没存」时的正文，逐字节钉死在这一版。

    每一项都是**模型实际收到的那一条消息**，不是段默认值：区域附加句和回灌追加句要按
    程序拼接的顺序接在用户消息后面才算数。数字来自 2026-11-17 那次改造当次的对照 ——
    当时是拿 ``HEAD`` 那份字面量 ``.format`` 出来和工作区新代码现算的九对一对比。
    """

    FROZEN = {
        # 11-23 开放事件标签那一版的新基线。旧钉子（intent 273b280226a7/1784、perceive
        # f76073ae2162/772、schema ff99c784e8d1/231）钉的是「只能输出以下事件标签」那三句，
        # 正文按「识别出什么输出什么」重写之后必须换钉，不是漂移。
        # 11-25 尾部追加「不许输出我方内部记法」那一句（``alarm_prompts.NO_PLACEHOLDER_RULE``，
        # 起因是宏视 ECS 四条真回包里带着 [[住址#1]]）→ 2047 字变 2253 字。
        # 同日再加第 8 条与 schema 两格（判不了时由模型给「最相近的可行说法」+「差在哪一层」，
        # 见 :func:`alarm_core._nearest_way_out`）→ 2253 字变 2598 字。这 345 字只进**配置**链路
        # （每人每天几屏），不进识别链路（每台日均 100 条），所以按输入算不到成本账上。
        # 11-28 把那条出路从「一个」放开到「1~3 个、按最可行排」（宏视测试维度要 2~3 个替代
        # 方案）：任务 8 改了措辞、schema 里 nearest 由字符串变数组 → 2910 字变 2965 字。
        # 单条时的句子逐字没动，所以兜底话术与语料期望不受影响（测线钉着这条）。
        # 11-30 加「按区域设的规则」那一格（focus/mute 可写成 {label, regions:[块名]}，
        # 名字逐字取自客户自己圈的块），同日再加 region_scope（这句是追加还是收窄由模型判）
        # → 2965 字变 3681。接口二早收了同一形状，这一格是把接口一接上：客户在 H5 上
        # 「店门口只盯人员」那句话以前回来的是两个光字符串，而连着两句说两个区域时
        # 后一句会把前一句顶掉。
        # 12-01 那一格改了指向：草稿快照按 _prompt_draft 的口径整格不带几何块（坐标进提示词
        # 模型对应不到画面，11-25 量过），而 5a 却叫模型「照草稿里 regions 的 name 写」——
        # 真链路两句连调实测下来一条对象都不给，客户说的「只在那块」全程丢、第二句的区域还停在
        # 第一句那块。改成指向正文里那份「客户在这张画面上圈好的块」名单（有块才注入，
        # 没块时逐字节不变）→ 3681 字变 3713。
        # 12-02 数量那一格从「整族拒」改成「至少 N 能设、恰好 N 与跨帧累计仍拒」：
        # 客户那句「鱼缸区域有两只猫时提醒我」被拒，而「人员聚集」本来就在按人数判
        # （ALARM_CROWD_MIN），同一件事一边能设一边拒。意图正文加正向判据（+203 字，
        # 只进配置链路），感知正文加 6b 数量判据（+244 字，进识别链路 —— 每条 +约 0.24K
        # token 输入，落点是前缀、命中缓存后按 cached 价，12-02 在样张上量过）。
        # 同日再加一句：「第几个画面/第几路」不是拒绝理由。ECS 真链路实测同一句
        # 「第2个画面有人就提醒」本机回 clarify（note 说那半句没接上）、ECS 回
        # unsupported —— 同一句话两种结论，差的就是模型那一次有没有把整句判死。
        # 事件那半句本来是完整可设的，序号那一层由程序在 note 里说，不该由 unsupported 吞掉整句。
        # 12-02 晚再改一句：等值与唯一性（「孩子一个人在客厅」「正好两只」）从「拒」挪到「能设」。
        # 他指出的这条对：那是客户最常见的说法之一，而**存不存得下**和**要不要提醒**是两件事——
        # 后者归识别与甲方规则引擎，不归这次抽取。判不准等值由名单那句提示兜住。
        # 现在只有跨帧累计（「来了几辆车」「帮我统计」）还判做不到。→ 4093 字变 4223 字。
        # 12-03 加第 9 条那六格（问句/数量/时段方向/代称/推断类/格序都改由模型按**意思**判，
        # 外语句子不再因为中文关键词量不出来而静默跳过）→ 4223 字变 5551 字。
        # 这一枚不带 lang 也变了：变的是正文里多出的判定要求，不是语言分支。
        # 12-04 第 9 条的 intent_kind 多出 reset 这一档（「重新配置」「算了不弄了」这类
        # 句子以前被当事件需求判不支持，现在由程序中文线索当场清场、外语交给模型判）
        # → 5551 字变 5763 字。
        # 12-06 第 9 条多出 ``days`` 那一格 + schema 里多一个空数组（「哪几天生效」：
        # 工作日/周末/周六当场展开成具体几天，节假日那种不是星期几的说法交给程序说破）。
        # DEV 清单第 13 条照出来的正是这一格缺席：客户说周六、存的是每天，而钟点那半永远对，
        # 所以屏上看不出问题 → 5763 字变 6159 字。
        # 12-07 第 9 条的 inferred_events 那一句加了「同时把 nearest 填上」：
        # 「有条件能」那一支以前只存标签 + 一句提醒，客户知道会误判却拿不到出路。
        # 现在模型给推断类的同时必须给「改成什么就能直接认」，程序把它做成可点的一排
        # （他拍的「建议 + 点选」，不自动落）→ 6159 字变 6317 字。
        # 12-09 第 9 条的 ``time_alias`` 补一句「原话里挑不出那些字就给空串」：
        # 七个词根是硬名单，碰到「营业时间」这种没指方向的说法，模型挑了最近的「开门」，
        # 查表就成了 00:00~08:00（台上实测，客户要的是营业期间盯着，正好相反）。
        # 代码同一批加了依据核对（带汉字的句子拿原话核），这一句是给外语那一路兜底
        # → 6511 字变 6581 字。
        # 12-09 晚第 8 条 nearest 整段重写（客户当天提的三条）：写法要留住客户说过的对象与
        # 地点（「有人在门口踩点」→「门口出现人员」，不是清单里最泛的「人员出现」）；不许推荐
        # 要轨迹/要计时的写法（「人员徘徊」「逗留」「尾随」「离群」——单帧判不出，等于换个马甲
        # 再拒一次，程序同一把尺子量完整条丢掉）；gap 只写一层。「有条件能」那一句同步指回这三条
        # → 6581 字变 7018 字。
        # 同日晚他拍的条数：按宏视那份 40 条维度的「2~3 个可行替代」，不收成 1~2
        # → 7018 字变 7005 字。
        # 12-09 他第三次强调「保留客户原意」：第 6 条补上"客户说的对象原样留在写法里，
        # 不要往上归"（狗子→狗出现，不是宠物出现；猫不该跟着不提醒），并写明那份常见清单
        # 只是给人看的显示映射、不是取值域 → 7005 字变 7290 字。
        # 同日「多时段跨句追加」：第 9 条补 time_append（「周五8到20点**也**需监控」是再加一段，
        # 不是把上一句那段换掉；「改成/只要/就设」仍是整份替换）→ 7290 字变 7610 字。
        # 同日 12-10 数量那一格：写法里不再带数字，阈值归 ``count``（{mode,need,base}，
        # 与识别侧 rule_hits 的 count 同一形状）；Schema 里 focus_events 那行跟着给例子
        # → 7610 字变 8015 字。
        # 12-10 两批：① UAT 第 23 行② 把 intent_kind 拆出 ``other``（问别的业务 ≠ 问能力），
        #   ② 数量阈值归 ``count`` 那一格。两处都在正文里 → 8015 字变 8177 字。
        # 12-10 深夜「孩子学习」那一族：第 6 条原来只管住**对象**（狗子→狗出现），没管住**行为**，
        #   模型就把「在书桌前学习/写作业」抹平成「儿童出现」（台上 12 跑全丢）。补一段
        #   "行为也要原样留在写法里" → 8177 字变 8531 字（+354，与那段逐字对得上）。
        # 12-10 同日再拆一档：`intent_kind` 从 ask 里分出 ``identify``（「是货车还是叉车」这种
        #   在问画面里那个是什么，对象客户说得出 → 给可点的写法而不是能力说明；
        #   「门口那个是啥」这种一个对象都没说出来 → nearest 给空，程序引导他说对象）
        #   → 8531 字变 9021 字（+490 = 那段 481 + Schema 那行 `|identify` 9）。
        # 12-10 再补一段：`ask`（问能力）那一档**也要给 nearest** —— 他这句「这种不能引导吗…
        #   我要引导按可以设置的方向去讲」，候选从他话里的对象与地点取（「门口」→「门口有人出现」），
        #   取不出就给空数组、不许拿清单词兜底 → 9021 字变 9236 字（+215，与那段逐字对得上）。
        # 12-10 深夜再补一段：第 8 条给「学习」这一族开了一个例外 —— `supported` 仍 true，
        #   但 `nearest` 要给 2~3 条画面直接看得见的替代（「儿童在书桌前」「儿童玩手机」「儿童看书」），
        #   程序拿第一条当默认、其余连着客户原话摆成可点的（他这三句：「算能判」→「按这种方式：
        #   说破判不了、先按降级那条设」→「反正是让客户选有啥关系？」）→ 9236 字变 9486 字（+250）。
        # 12-10 深夜把上面那个"学习族例外"升成**通则**（他这句：「其他遇到这种问题一样去处理，
        #   让大模型根据客户的输入去联想，错了也无所谓，客户看着不对，不选就完事了」）：
        #   凡是单帧给不出硬依据的句子，supported 照甲方口径给 true，nearest 一律给 2~3 条联想写法
        #   → 9486 字变 9544 字。
        # 12-10 深夜补上通则的**另一半**（他对着「没戴安全帽要提醒」问的：「就给了一个推荐，
        #   没有多余的选择吗？」）：判得出、但只能按姿态推断那一族（安全帽/口罩/反光衣/睡姿），
        #   `supported` 给 true、默认仍是原话那条，但 `nearest` 也要给 2~3 条联想写法当备选
        #   → 9544 字变 9883 字。
        # 12-10 深夜补「所有事件/都要报」那一族（harness 对拍照出来的真丢需求：
        #   「白天所有事件都通知，晚上只通知有人靠近收银台」新读数只剩后半句那一条）：
        #   全部那批要落清单那些事件、同句两半都得落地 → 9883 字变 10307 字。
        # 12-11 S1：正文加第 10 条 `intent`（主体/方向/位置/出处）与 schema 那一格
        # → 10307 字变 11873 字。这一格 S1 阶段**只算不用**（判据见 core.CAPABILITY 与
        # intent_v2_test），切行为在 S3；正文变长只影响配置链路每人每天那几屏。
        # 12-11 深夜 S3b：三处一起动 → 11873 字变 12076 字（+203）。
        #   ① direction 补一句「持续待着/来回走（徘徊、逗留、转悠）就是 present，unknown 只留给
        #      根本没说要盯什么」—— 对拍实测「深夜有人在门外徘徊」答 unknown，切完会变多问一句真误拒；
        #   ② intent 多一格 `subject_scope`（single|all，由模型答）—— 实测「白天所有事件都报」
        #      答 present/可用=True，照表查会把"所有事件"当一条写法存进 focus_events；
        #   ③ schema 块里 `time_alias / days / inferred_events / frame_said` 那四个键 S1 抄重了
        #      一遍（连着两行同样四个键），删掉重复那份。
        # 12-12 开合那一族改由模型判（`openable` 一格 + schema 那一键）：
        # 物件词表认不出的说法（大门/栅栏/井盖）原来被整句拒掉，现在按「X开着」设状态
        # → 12076 字变 12207 字（校验那份默认正文 11886，上限 12000，余 34）
        # 12-12 换轮确认又加一格 `end_topic`：压了两遍措辞才挤进去 ——
        # 校验那份默认正文 11990 字，仍在 12000 上限内（没抬上限）→ 12207 变 12311。
        # 12-12 加一格 `intent_said`（做不到那一屏第一句先复述客户要什么）：
        #   正文只剩 10 字余量，所以是**一进一出** —— 新那一行压到 44 字，另把两处纯历史
        #   的出处引文与一句重复（supported=true 时 nearest/gap 都给空，前一条已说过）删掉。
        #   校验那份默认正文 11996 字，仍在 12000 上限内（没抬上限）→ 12311 变 12317。
        # 12-13 第 8 条④ 整段重写：原来「先问有没有一条方向一致的写法」压在「一致才给」那条例
        #   外下面，实测 absent 一族（被拿走/不见了/空着/消失了）连打十二次 `nearest` 全空、
        #   整族落到「做不到」。改成把「客户说的是原因 → 按结果状态给写法」提到最前面并写明
        #   **这一族必须给一条**（配四个真例子）→ 正文 11968 变 11852 字（上限 12000，余 148），
        #   拼装后 12289 变 12173。写法落点实测在 `focus_events`（supported=true 时 nearest 留空
        #   是第 8 条末尾那条规矩），所以出口同时认 `focus_events` 里的缺失式写法（名字仍来自模型）。
        # 12-13 同一天又一处：把「原因→结果状态」从第 8 条④那一格**提成第 6 条的关键规则**
        #   （他那句「屏上跟客户确认的是这个结果，这个也应该加入关键规则吧」）——④退成引用它，
        #   只留「这一族必须给一条」+ 反例；出口不再回「可以先设成…」那一屏，而是把这条结果
        #   落进草稿走确认屏（上一版客户点那颗会被同一刀再拒一次，实测第二轮仍 unsupported）
        #   → 正文 11852 变 11953 字（上限 12000，余 47），拼装后 12173 变 12274。
        # 第 3 步发版合并（resultstate × night/guide残部）：两侧各改一段、逐字节合成后实测。
        # 12-13 F-2（spotcheck 并入）：intent_kind 那一格补「纯问句 vs 盯着并报」的分档
        #   （帮我看看X有没有Y→ask；句里有 提醒/通知/报 或 盯着…有情况就报→set）——
        #   这句进的是第 9 条＝WAYOUT 段，归段2 的 system；段1 账本没被它碰。
        #   两枚读数是第 4 步合并后现文实测重钉的。
        "intent.system": ("d0f4bce04a9e", 10825),   # B-2 段2（含 F-2 的 intent_kind 分档句）
        "semantic.system": ("9ddeb2979d9f", 2644),  # B-2 段1：对象清单 + 块名 + 第 10 条（含 needs_region）
        "semantic.user": ("f7f02204d0a9", 48),
        "intent.user.1": ("7bf6671c2f20", 14),
        "intent.user.2": ("f8dd31c17566", 52),
        "time.system": ("20ce388b723b", 205),
        # 11-23 开放事件标签 + 聚集阈值 + 标签两层写法之后的基线。往前几版分别是
        # f17b5b269054（两层还没写）、5dc1402e8fd5（{crowd_min} 忘了填值，花括号原样发给模型）、
        # 042d398c26b7（还写着「只能输出以下事件标签」）。基线换钉都是正文按口径改的结果，
        # 不是漂移 —— 漂移应当由这条测线报红，而不是靠人记。
        # 11-25 字段要求多一条「不许输出我方内部记法」→ 1314 字变 1458 字。
        # 11-27 按宏视要求给每个目标加一格**基础类别** ``base``（八值：人/车/宠/包裹/车牌/
        # 火焰/烟雾/无，label 不改写）→ 1458 字变 1766 字、schema 262 变 308。这一格是
        # 下游按类别决定画不画框的开关，值域必须锁死，所以它是八个枚举而不是自由写法。
        # 11-30 再加一格 ``event_layers``（把 detected_events 里每个事件标「规范」或「自拟」）：
        # 宏视要「标准标签和大模型识别的标签从字段上分开」，判据交给模型、代码只校验那个键真在
        # detected_events 里 —— 不拿设置中心那份可编辑的常见清单自己比，那种比法会把我方一格
        # 配置变成对方的契约依赖。→ 1766 字变 1990 字、schema 308 变 365。
        # 12-02 加 6b（数量按这一类的可见个数判、写法不算数、阈值线一格内要写依据）：
        # 「至少 N 个」这一层从「整族拒」挪到「能设」，判据得有出处，否则模型一会儿判够
        # 一会儿判不够。→ 1990 字变 2234 字。
        # 同日改成「个数归代码数」：正文里那句「按可见个数判」实测压不住算术（一张街景十次里
        # 六次人数只有 2~3 却照样判「超过3个人」命中），6b 于是改成要求模型标对 base +
        # 给 count 那格，判数在 ``_count_check`` → 2234 字变 2192 字（比上一版还短了 42 字）。
        # 12-09 识别侧一度改成「认得出物种就报狗出现」，当天按他定的标准撤回：
        #   正常按语义理解标签，清单只在**最终保存**那一格做映射（见 saved_mapping）
        #   → 正文与 Schema 都退回 12-02 那版（2192 / 365 字）
        # 12-10 夜 感知细节层加「物件可见状态」这一类（门开着、卷帘门开启、遮阳伞收起…）：
        #   客户说「门被打开」「车库门开着」这类，模型其实看得见物件与状态，是正文把细节层
        #   写成"事件/行为"才没报。真样张实测：改完两张图都自发报出「遮阳伞收起」（以前从不报）。
        #   同时写明「被打开/推开」这种要两帧才知道的变化不许报也不许猜 → 2192 字变 2376 字。
        "perceive.system": ("6cc0d9992742", 2942),  # 12-13 加 5b：那句「可能看错」交给模型按这张图说
        "perceive.schema": ("525b82998cae", 414),  # 12-13 多一格 risk_note
        "perceive.user.0": ("79d984b147a2", 10),
        "perceive.user.1": ("df62649d11e1", 36),
        "perceive.user.2": ("88526d637996", 107),
    }

    def sites(self) -> dict:
        b = ap.body
        return {
            "intent.system": ac._intent_system(None, None),
            "semantic.system": ac._semantic_system(None),
            "semantic.user": ac._semantic_user(MSG, None),
            "intent.user.1": b(C, U_NODE, "user", message=MSG),
            "intent.user.2": b(C, U_NODE, "user",
                               message=MSG + "\n\n" + b(C, U_NODE, "retry")),
            "time.system": b(C, T_NODE, "system"),
            "perceive.system": ac._perceive_system(),
            "perceive.schema": b(R, P_NODE, "schema"),
            "perceive.user.0": b(R, P_NODE, "user"),
            # 带值守区域：程序空一行把附加句接在后面
            "perceive.user.1": (b(R, P_NODE, "user") + "\n"
                                + b(R, P_NODE, "region_note", region=REGION)),
            # 再叠一遍 Schema 回灌：附加句在前、回灌句在后，和 perceive() 循环里一致
            "perceive.user.2": (b(R, P_NODE, "user") + "\n"
                                + b(R, P_NODE, "region_note", region=REGION)
                                + "\n\n" + b(R, P_NODE, "retry", detail=DETAIL)),
        }

    def test_zero_coverage_matches_the_frozen_bytes(self):
        got = self.sites()
        self.assertEqual(sorted(got), sorted(self.FROZEN))
        drifted = []
        for name, (sha, chars) in self.FROZEN.items():
            text_ = got[name]
            real = _sha1(text_)
            if (real, len(text_)) != (sha, chars):
                drifted.append(f"{name}: {real}/{len(text_)} ≠ {sha}/{chars}")
        self.assertEqual(drifted, [], "零覆盖正文漂了：\n  " + "\n  ".join(drifted))

    def test_the_first_turn_still_sends_the_frozen_bytes_after_seeding(self):
        """``understand`` 从 11-23 起总把草稿带进拼装函数（确认屏改规则那一条要它带）。

        带的是 ``merge_draft(draft_default(), {})``，和改造前那个 ``None`` 渲染的是同一格，
        所以「零覆盖 = 改造前那一版」这条钉子不能因为加了 seed 就失效 —— 上面那个 sha 同时
        钉住两边。漏了这一条，下一版加个「默认草稿多一格」就会静默改掉第一轮正文。
        """
        base = ac.merge_draft(ac.draft_default(), {})
        self.assertEqual(base, ac.draft_default())
        self.assertEqual(ac._intent_system(base, None), self.sites()["intent.system"])

    def test_two_layer_label_rule_is_still_in_the_body(self):
        """标签两层写法必须在正文里，且是硬要求而不是建议。

        来历是 11-24 那次实测：同一张三目图连打三次，第一次只报「人员过街/车辆行驶」，
        规则「人员出现/车辆出现」整次落空。修法不是把清单收回成值域，而是要求规范层逐字照抄、
        细节层另给。这句话被改软（例如退回「供你优先对齐用」）就等于把自由写法放回来。
        同一天命中判定改由模型按语义判（``rule_hits.basis``），所以这一层现在的职责是**写法不漂**，
        不再是"让用户规则落空"的那把锁 —— 那句过期理由不许回到正文里。
        """
        sys_txt = ac._perceive_system()
        self.assertIn("逐字照抄", sys_txt)
        self.assertIn("规范层", sys_txt)
        self.assertIn("细节层", sys_txt)
        self.assertNotIn("就是按这几个词比对的", sys_txt,
                         "命中判定 11-24 起交给模型判语义，这句理由已不成立，不许回到正文")
        self.assertIn("主体级的说法始终是这几个词", sys_txt)
        for word in ("人员出现", "车辆出现", "宠物出现", "包裹出现"):
            self.assertIn(word, sys_txt)
        # 「不限于」和「逐字照抄」必须同时在场：只留前者等于回到自由写法，只留后者等于又收成值域
        self.assertIn("不限于", sys_txt)
        self.assertNotIn("供你优先对齐用", sys_txt, "这句软写法是实测落空的来源，不能留在正文里")

    def test_the_count_rule_is_in_both_bodies(self) -> None:
        """数量这一层的判据必须在两份正文里都有出处，不能只靠一份清单删掉一行。

        来历是 12-02 客户那句「鱼缸区域有两只猫时提醒我」被整族拒掉，而「人员聚集」
        本来就在按人数判（``ALARM_CROWD_MIN``）—— 同一件事一边能设一边拒。
        钉三条：配置侧要明说「至少 N 个能设」；拒的那份只留「恰好等于某个数/跨帧累计」，
        「超过3个人」这类说法不许再出现在拒的清单里；识别侧要有一条按这一类对象
        的可见个数判、且写法不算数的判据。
        """
        intent = ac._intent_system(None, None)
        perceive = ac._perceive_system()
        self.assertIn("需求里带了数量不是拒绝理由", intent)
        # 「第2个画面」那半句没接上，不能把整句判死：事件那半句是可设的，
        # 序号那一层由程序在 note 里说（ECS 实测过整句被吞成 unsupported）
        self.assertIn("第几个画面", intent)
        self.assertIn("不是拒绝理由", intent)
        # 12-02 晚：等值与唯一性也从「拒」挪进「能设」，拒的只剩跨帧累计
        self.assertIn("等值与唯一性也要能设", intent)
        self.assertIn("存不存得下，和这次要不要提醒，是两件事", intent)
        joined = "；".join(ac.unsupported_notes())
        self.assertIn("跨帧累计统计", joined)
        self.assertNotIn("恰好等于某个数", joined,
                         "等值改到能设那一侧了，留在拒的清单里等于两边说话")
        self.assertNotIn("超过3个人", joined, "「至少 N 个」不再整族拒；这句留在清单里等于两边说话")
        # 识别侧那份判据：个数由代码数，模型只负责标类别与给 count
        self.assertIn("个数不由你数", perceive)
        self.assertIn("count", perceive)
        rules = ap.body(R, P_NODE, "rule_hits_note", focus=["超过3个人出现"], mute=[])
        self.assertIn("\"count\"", rules, "带数量的规则要给哪一类、要几个，代码才有依据可校验")
        self.assertIn("你不要自己数", rules)

    def test_the_language_slots_are_filled_in_both_branches(self):
        """标签量法这两格必须真被填上：槽位没在 spec 里声明时，模型看到的是裸花括号，
        那句「非中文会话用那一门语言写」就等于没说过 —— 这一条就是那次现形后补的。"""
        for lang in ("", "en", "th"):
            intent = ac._intent_system(ac.draft_default(), None, lang=lang)
            perceive = ac._perceive_system(lang)
            self.assertNotIn("{label_shape}", intent, lang)
            self.assertNotIn("{detail_shape}", perceive, lang)
        self.assertIn("4~12 个汉字", ac._perceive_system())
        self.assertIn("简洁中文短语", ac._intent_system(ac.draft_default(), None))
        self.assertIn("用 English", ac._perceive_system("en"))
        self.assertIn("用 English", ac._intent_system(ac.draft_default(), None, lang="en"))

    def test_the_slots_are_still_filled_from_settings(self):
        """值域三张清单仍然是程序现填的，不是抄进正文的第二份事实。"""
        b = ap.body
        system = ac._intent_system(None, None)
        for word in ac.supported_scenes()[:2] + ac.supported_events()[:2]:
            self.assertIn(word, system)
        self.assertIn("|".join(ac.supported_scenes()), system)   # scene_enum
        per = ac._perceive_system()
        self.assertIn(b(R, P_NODE, "schema"), per)
        self.assertIn("、".join(ac.supported_scenes() + ["其他"]), per)


def _sha1(text_: str) -> str:
    import hashlib

    return hashlib.sha1(text_.encode("utf-8")).hexdigest()[:12]


# ---------------------------------------------------------------------------
# 2. 清单契约：页面上那一格和运行时读的那一格是同一份
# ---------------------------------------------------------------------------

class PartsContractTest(_Clean):
    def test_both_flows_now_offer_editable_text(self):
        """编排台的「可改正文」这一栏按这条判；改造前这两条流程在这里是 False。"""
        from api import flow_config as fc
        from flows.alarm_config import prompt_parts as cmod
        from flows.alarm_recognize import prompt_parts as rmod

        for mod in (cmod, rmod):
            self.assertTrue(fc._has_editable_text(mod), mod.FLOW_TYPE)
            rows = [r for n in mod.nodes() for r in mod.parts_of(n["node"])
                    if not r["runtime"]]
            self.assertTrue(rows, mod.FLOW_TYPE)
            for r in rows:
                self.assertTrue(r["label"] and r["hint"], r["key"])
                self.assertIn(r["scope"], ("system", "user"), r["key"])
                self.assertGreater(r["max_chars"], 0, r["key"])
                # 没存覆盖时「生效」就等于代码默认，页面上 diff 左边那一份
                self.assertEqual(r["effective"], r["default"], r["key"])
                self.assertEqual(r["source"], "default", r["key"])
                self.assertEqual(r["detached"], [], r["key"])

    def test_every_body_part_is_read_through_the_same_spec(self):
        """``parts_of`` 给页面的默认值 == 运行时 ``body()`` 没覆盖时吃的那一份。

        两处各存一份默认文字的话，页面上写着「原文是 A」而程序发出去的是 B —— 这种
        分叉只能靠「本来就是同一个 spec 对象」来断，不能靠人记得同步改。
        """
        from flows.alarm_config import prompt_parts as cmod
        from flows.alarm_recognize import prompt_parts as rmod

        mods = {C: cmod, R: rmod}
        for flow_type, nodes in ((C, (U_NODE, T_NODE)), (R, (P_NODE,))):
            for node in nodes:
                rows = {r["key"]: r for r in mods[flow_type].parts_of(node)
                        if not r["runtime"]}
                for sp in ap.parts_for(flow_type, node):
                    self.assertIs(ap.spec_of(flow_type, node, sp["key"]), sp)
                    self.assertEqual(ap.default_body(flow_type, node, sp["key"]),
                                     sp["default"])
                    row = rows[sp["key"]]
                    self.assertIs(row["default"], sp["default"], sp["key"])
                    self.assertEqual(row["effective"], sp["default"], sp["key"])
                    self.assertEqual(row["slots"],
                                     list(sp["placeholders"]) +
                                     list(sp.get("optional", ())), sp["key"])

    def test_parse_layer_sees_the_new_refs_and_still_refuses_tiers(self):
        """提示词解析（贴整份提示词那一层）的目标清单里得有正文格、不能得有档位格。"""
        from common import prompt_parser as pparse
        from flows.alarm_recognize import prompt_parts as rmod

        t = pparse.targets(rmod._cfg)
        self.assertIn(f"{P_NODE}::system", t)
        self.assertIn(f"{P_NODE}::region_note", t)
        self.assertFalse(t[f"{P_NODE}::system"]["runtime"])
        self.assertTrue(t[f"{P_NODE}::model"]["runtime"])
        self.assertEqual(pparse.precheck("有人进店就提醒我" * 3, rmod), "")

    def test_placeholder_names_are_reserved_on_the_params_page(self):
        """程序槽位名在参数页是占用名：业务建了同名变量，清单就被变量吃掉、且每遍都跑得通。"""
        from flows.alarm_config import prompt_parts as cmod
        from flows.alarm_recognize import prompt_parts as rmod

        self.assertTrue({"scenes", "events", "message", "draft", "pending"}
                        <= set(cmod.reserved_placeholder_names()))
        self.assertTrue({"labels", "schema", "scenes", "region", "detail"}
                        <= set(rmod.reserved_placeholder_names()))


# ---------------------------------------------------------------------------
# 3. 写入校验
# ---------------------------------------------------------------------------

class ValidateTest(_Clean):
    from flows.alarm_config import prompt_parts as cmod
    from flows.alarm_recognize import prompt_parts as rmod

    def _reject(self, mod, node: str, part: str, content: str, *needles: str,
                **kw) -> None:
        with self.assertRaises(po.PromptConfigError) as ctx:
            mod.validate(node, part, content, **kw)
        msg = str(ctx.exception)
        for needle in needles:
            self.assertIn(needle, msg, msg)

    def test_default_text_saves_back_unchanged(self):
        """原样保存必须过，而且回回来的文字和传进去的一字不差（不许被顺手 strip 掉字）。"""
        sp = ap.spec_of(C, U_NODE, "system")
        self.assertEqual(self.cmod.validate(U_NODE, "system", sp["default"]),
                         sp["default"])

    def test_removing_a_slot_is_refused_even_with_materialize(self):
        sp = dict(ap.spec_of(C, U_NODE, "system"))
        cut = sp["default"].replace("支持的场景：{scenes}", "支持的场景：家庭、商铺")
        self._reject(self.cmod, U_NODE, "system", cut, "必须保留", "scenes")
        # 和标签提取那边不一样：这里没有「勾一下字面化」的出口，勾了也一样拒。
        self._reject(self.cmod, U_NODE, "system", cut, "必须保留", materialize=True)

    def test_a_reference_to_an_undefined_variable_is_refused(self):
        # 文本段不过 format：花括号只是形状，替换是空操作，报「参数页上没有这个变量」
        self._reject(self.rmod, P_NODE, "user", "请分析这张报警抓图。{点位名}",
                     "参数页上没有这个变量")
        # 模板段走 format：{message} 还在，多出来的那个连名字都不认识
        self._reject(self.cmod, U_NODE, "user", "用户输入：{message}（{门店原话}）",
                     "不认识占位符", "门店原话")
        # 建了变量就是另一回事：这是合法写法，不该拦
        self.param(C, "门店原话", "南门店")
        self.assertEqual(
            self.cmod.validate(U_NODE, "user", "用户输入：{message}（{门店原话}）"),
            "用户输入：{message}（{门店原话}）")

    def test_a_stray_brace_in_a_template_is_refused_now(self):
        """落单花括号要当场说，不能等跑任务时 format 炸在半路（那次钱已经付了）。

        槽位照写，只加一个没转义的花括号 —— 否则先撞上「必须保留 xxx」那条，测不到这里。
        """
        # 槽位从 spec 现读，不手写第二份：加一格槽位时这条测线自己跟着走
        slots = "".join("{%s}" % k
                        for k in ap.spec_of(R, P_NODE, "system")["placeholders"])
        self._reject(self.rmod, P_NODE, "system", f"看这张图 {slots} 之外的别管 }}",
                     "落单的花括号")
        self._reject(self.rmod, P_NODE, "system", f"看这张图 {slots} 还有 {{scene}}",
                     "不认识占位符", "scene")

    def test_escaping_is_required_only_for_templates_not_for_text_parts(self):
        """时间澄清那格是文本段：里面那个 ``{"start": "HH:MM"}`` 是给模型看的字面例子。

        把它当模板处理，保存当场就会被「落单花括号」拦掉，而改造前它就是原样发出去的。
        """
        sp = ap.spec_of(C, T_NODE, "system")
        self.assertEqual(sp["kind"], "text")
        self.assertIn('{"start"', sp["default"])
        self.assertEqual(self.cmod.validate(T_NODE, "system", sp["default"]),
                         sp["default"])

    def test_over_long_and_whole_empty(self):
        long_ = "要" * 12001
        self._reject(self.cmod, U_NODE, "system", long_, "超过上限")
        self._reject(self.cmod, U_NODE, "system", "", "不能清空")
        # 追加句清空是一次合法表态：意思是「回灌时别再补这句话」
        self.assertEqual(self.cmod.validate(U_NODE, "retry", ""), "")

    def test_part_unknown_names_the_editable_ones(self):
        with self.assertRaises(po.PromptConfigError) as ctx:
            self.cmod.validate(U_NODE, "body", "随便写点什么")
        self.assertIn("system", str(ctx.exception))
        self.assertIn("model", str(ctx.exception))


# ---------------------------------------------------------------------------
# 4. 覆盖真的进请求
# ---------------------------------------------------------------------------

async def _no_fetch(url: str) -> str:
    """取图口桩：原样递回，不真下载。

    这一类验的是「页面上改的那段提示词进没进请求体」，看图是 ``vl_completion`` 的事，
    而那里已经桩掉了。11-22 起 ``perceive`` 会先在我方下载抓图，用例里那个
    ``https://x/y.jpg`` 是假地址，不打这一层就是每条白等 5 秒连接，然后死在
    ``IMAGE_UNAVAILABLE`` —— 红的是测线没桩住，不是代码坏了。
    """
    return url


class ReachesTheRequestTest(_Clean):
    def _vl(self, replies):
        """替掉视觉接口：像真 ``vl_completion`` 一样只回文本，逐次记录 (system, user)。"""
        seen: list = []
        box = {"n": 0}

        async def fake(system, user, image_url, **kw):
            seen.append((system, user))
            reply = replies[min(box["n"], len(replies) - 1)]
            box["n"] += 1
            return reply
        return fake, seen

    def _perceive(self, fake, **kw):
        import asyncio

        with mock.patch.object(ac, "inline_image", new=_no_fetch), \
                mock.patch.object(ac, "vl_completion", fake), \
                mock.patch.dict(os.environ, {"DASHSCOPE_API_KEY": "k"}):
            return asyncio.run(ac.perceive("https://x/y.jpg", **kw))

    def test_system_override_reaches_the_next_call(self):
        fake, seen = self._vl([_vl_json()])
        self.put(R, P_NODE, "system", "只看这张图。标签：{labels}｜场景：{scenes}｜"
                                      "约定：{schema}")
        self._perceive(fake)
        self.assertTrue(seen[0][0].startswith("只看这张图。"))
        self.assertIn("人员出现", seen[0][0])          # {labels} 还是程序填的
        self.assertIn(ap.body(R, P_NODE, "schema"), seen[0][0])

    def test_region_and_retry_overrides_reach_the_user_message(self):
        fake, seen = self._vl(["不是 JSON", _vl_json()])
        self.put(R, P_NODE, "region_note", "重点看这块：{region}，别的不判。")
        self.put(R, P_NODE, "retry", "重来，只给 JSON：{detail}")
        self._perceive(fake, region=REGION)
        self.assertIn("请分析这张报警抓图", seen[0][1])
        self.assertEqual(seen[0][1],
                         "请分析这张报警抓图。\n重点看这块：院子，别的不判。")
        # 回灌那一次：基底 + 空两行 + 覆盖过的追加句，{detail} 填的是上一次的失败原因
        again = seen[1][1]
        self.assertTrue(again.startswith(seen[0][1] + "\n\n"), again)
        self.assertIn("重来，只给 JSON：", again)
        self.assertIn("模型返回的不是 JSON", again)
        self.assertNotIn("{detail}", again)

    def test_dropping_the_override_returns_to_code_default(self):
        """页面上改的是带槽位的那一份原文，删掉覆盖行运行时立刻回到代码默认。

        这里写的不是 ``_perceive_system()`` 的输出：那一版里 ``{schema}`` 已经展开，展开
        出来的 JSON 例子带字面花括号，直接存回去等于给 format 埋雷（要存得先翻倍转义）。
        """
        fake, seen = self._vl([_vl_json(has_valuable_target=False,
                                        detected_events=[], targets=[])])
        before = ac._perceive_system()
        extra = "\n\n再补一句：夜里加倍小心。"
        self.put(R, P_NODE, "system",
                 ap.spec_of(R, P_NODE, "system")["default"] + extra)
        self._perceive(fake)
        self.assertEqual(seen[0][0], before + extra)
        po._vals.pop((R, P_NODE, "system"), None)
        self.assertEqual(ac._perceive_system(), before)

    def test_intent_override_and_variable_both_reach_the_call(self):
        import asyncio

        seen: list = []

        async def fake(system, user, **kw):
            seen.append((system, user))
            return '{"understood": true, "supported": true, "summary": "s"}'

        with mock.patch.object(ac, "chat_completion", fake), \
                mock.patch.dict(os.environ, {"DASHSCOPE_API_KEY": "k"}):
            self.put(C, U_NODE, "system", "帮 {门店名} 判一句话：{scenes} 是场景。")
            self.param(C, "门店名", "南门店")
            asyncio.run(ac.extract_intent(MSG))
        # B-2：覆盖的是 understand（抽取那一段）；第一次调用是段1，不能拿它比
        cfg = [c for c in seen if "判一句话" in c[0]]
        self.assertTrue(cfg, "覆盖没送到抽取那一段")
        self.assertEqual(cfg[0][0], "帮 南门店 判一句话：家庭、商铺/门店、门口/入口、"
                                    "院子/庭院、道路、办公室、停车场、仓库、农场/牧区、鱼塘 是场景。")
        self.assertIn("用户输入：" + MSG, cfg[0][1])

    def test_time_clarification_reads_its_own_box(self):
        import asyncio

        seen: list = []

        async def fake(system, user, **kw):
            seen.append((system, user))
            return '{"start": "22:00", "end": "08:00"}'

        with mock.patch.object(ac, "chat_completion", fake), \
                mock.patch.dict(os.environ, {"DASHSCOPE_API_KEY": "k"}):
            default_sys = ap.body(C, T_NODE, "system")
            asyncio.run(ac.extract_time("晚上10点到早上8点"))
            self.assertEqual(seen[0][0], default_sys)
            self.put(C, T_NODE, "system", "只抽时间段，抽不到回 null。")
            asyncio.run(ac.extract_time("晚上10点到早上8点"))
        self.assertEqual(seen[1][0], "只抽时间段，抽不到回 null。")


# ---------------------------------------------------------------------------
# 5. 预览与运行时同源
# ---------------------------------------------------------------------------

class PreviewTest(_Clean):
    def test_preview_shows_the_same_bytes_the_request_will_carry(self):
        """预览说「这就是下一次发出去的消息」，它就得真的调用运行时那两条拼装路。"""
        import asyncio

        seen: list = []

        async def fake(system, user, **kw):
            seen.append((system, user))
            return '{"understood": true, "supported": true, "summary": "s"}'

        pv = ac.preview_body(C, U_NODE)
        with mock.patch.object(ac, "chat_completion", fake), \
                mock.patch.dict(os.environ, {"DASHSCOPE_API_KEY": "k"}):
            asyncio.run(ac.extract_intent(ac.preview_body(C, U_NODE)[1]
                                          .split("用户输入：", 1)[1]))
        # B-2：一轮里第一次调用是段1（语义归一）；预览比的是**抽取那一段**
        cfg = [c for c in seen if "负责把用户的自然语言告警需求" in c[0]]
        self.assertTrue(cfg, seen[:1])
        self.assertEqual(cfg[0], pv)

    def test_module_preview_envelope_carries_bodies_and_fingerprint(self):
        from flows.alarm_recognize import prompt_parts as rmod

        d = rmod.preview(P_NODE, "")
        self.assertTrue(d["system"] and d["user"])
        self.assertEqual(len(d["sha1"]), 12)
        self.assertEqual(d["system_chars"], len(d["system"]))
        self.assertEqual(d["overridden"], [])
        self.assertTrue(d["runtime"]["model"])
        self.put(R, P_NODE, "user", "看看这张报警图里有没有人。")
        d2 = rmod.preview(P_NODE, "")
        self.assertEqual(d2["user"], "看看这张报警图里有没有人。")
        self.assertEqual([o["part"] for o in d2["overridden"]], ["user"])
        self.assertNotEqual(d["sha1"], d2["sha1"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
