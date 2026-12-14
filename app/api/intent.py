"""AI 值守 - 自然语言意图理解接口（用户配置链路入口，文档 3.3.2）。

架构：接口调流程 —— 本接口把用户输入登记成 alarm_config **任务**，由 worker 池
执行，接口只等结果（`common/flow_runner`）。看板跑的是同一张 flow_tasks 表，
所以「API 里挂起的配置」和「看板上待确认的流程」是同一份状态。

status 映射（文档 3.3.2.2 A/B/C + 保存）：
    clarify          任务挂起于 clarify_scope / clarify_time（事件、场景、区域、时间没说清）
                                          -> 返回问题 + 候选等回答
    pending_confirm  任务挂起于 confirm_save（配置完整）  -> 返回复述文案等确认
    saved            任务完成                            -> 返回最终配置
    unsupported      任务失败                            -> 返回引导文案
    running          同步等待超时，任务仍在跑            -> 返回 task_id 供轮询

``unsupported`` 里其实混着两回事，现在用顶层信封的 ``code`` 分：``NOT_SUPPORTED`` 是这句
需求本身超出能力边界（该引导）、``NEED_MORE_INFO`` 是追问一轮还是没落上事件（该问回去）、
其余是这次调用真出事了（文档码表里的系统类，该按码兜底）。这一格原来叫 ``data.code``，
搬到顶层是为了让「这次返回算哪类」只有一个地方给值 —— 两格都在时，客户端得先猜信谁。
加一个码而不是新加一个 status，是因为 APP 侧已经按这四个 status 画流程了，多一个值
等于让每条客户端都要重新分支。
会话状态不再放进程内存（原来是一个 dict，重启即丢、多实例不共享），
改为 session_id -> 任务行 直接查库。

11-23 两处对外形状的变化，都只加格不改格：
- 多一格 ``data.note``：我方替用户补的话（代称套的默认时段、抽不出时间兜的全天）。
  没有可补时整个键不给，老调用方读到的键集与今天一致；
- 只说代称（打烊后/凌晨/上班时间…）不再多问一轮：直接套设置里那张默认值表，
  下一屏 ``confirm_text`` 连同 ``note`` 一起念出来，用户说一句就能改。
"""
import time
import uuid
from typing import Any, Optional

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field, field_validator

from common import alarm_core as core
from common import alarm_say
from common import error_codes as ec


async def _say(kind: str, facts: dict, text: str, lang: str, who):
    """按话术示例表重写这一屏那一句。

    回 ``(那一句, 族键名单或 None, 写法→识别类别或 None)``；开关关着 / 外语屏 / 闸门不过时
    原句回来、后两格是 None（判据见 common/alarm_say.py）。
    """
    return await alarm_say.polish(kind, facts, text, lang, who)


def _say_facts(draft: dict | None, said: str, opts: list, kind: str) -> dict:
    value = (core.slot_value_text(draft or {}, kind, "cn")
             if kind in core.CONFIRM_KINDS else "")
    approx = set(core.rule_labels((draft or {}).get("approximate") or []))
    return {"said": said, "value": value,
            # 「这个值是客户自己说的、还是我方起的写法」——模型据此决定怎么说这句话
            "spoken": bool(value) and value not in approx,
            "options": [str(x) for x in (opts or [])][:6],
            "buttons": ["确定"]}


def _watchable(watch: dict, label: str) -> bool:
    """这条写法画面里认得出吗。

    模型答「无」就是认不出 —— 那是 ``TARGET_BASE`` 里一个合法键，含义却是"没有对应物体"，
    当成"认得出"等于把这条优先级最高的判据反着接（12-11 他这句：「图像大模型能识别是第一位」）。
    """
    base = str((watch or {}).get(label) or "")
    return bool(base) and base != "无"


#: 这些不是"事件写法"，不需要识别主体，别被摘掉
_NOT_A_LABEL_OPTION = ("就这样", "无", "不区分区域（整个画面都管）", "我先在画面上圈一块",
                       "全天（每天24小时）")


def _apply_watch(question: str, opts: list, watch: dict | None, value: str,
                 lang: str) -> tuple[str, list]:
    """识别性优先：现值在画面里认不出时，推荐位让给第一条认得出的候选。

    12-11 他这句定的次序：「他的优先是图像大模型能识别，其他的规则都得让路」。
    所以这里不是把候选摘干净就完事，而是要改**推荐的那一条**并把它说破 ——
    回退到现成那句也不行，那句同样得带这个保证。
    """
    if not watch:
        return question, opts
    if not value or _watchable(watch, value):
        return question, opts          # 现值认得出，一切照旧
    alt = next((str(o) for o in opts if _watchable(watch, str(o))), "")
    if not alt:
        return core.ui_text("slot_none_watchable", lang), []
    return core.ui_text("slot_unwatchable", lang, value=value, alt=alt), opts


def _drop_unwatchable(opts: list, watch: dict | None, value: str) -> list:
    """识别侧认不出来的那条不摆给客户点（它答不出靠哪个基础物体认出来）。

    只摘候选，不动已存的值：值那一格是这条规则现在长什么样，摘了等于替客户删规则。
    """
    if not watch:
        return opts
    return [o for o in opts if str(o) == value or _watchable(watch, str(o))
            or str(o) in _NOT_A_LABEL_OPTION]

# 配置形状的那一套校验只有接口二写过，这里直接借用：同一把尺子量两处，
# 不出现「报警请求收得下、配置请求拒了」这种两边不一致的边界
from api.recognize import AlarmConfig


class CurrentConfig(AlarmConfig):
    """``current`` 那一格的形状 = 接口二的 config 再加一格 ``scene``。

    为什么不直接复用 AlarmConfig：识别接口不看场景（画面里是什么就是什么），而配置这一路
    客户界面上确实选过场景，那一格得能带回来当起点。场景不在清单里也不拒 ——
    :func:`common.alarm_core.merge_draft` 本来就只认清单内的值，清单外等于没给。
    """

    scene: Optional[str] = Field(default=None, max_length=16,
                                 description="界面上选中的使用场景；不在场景清单里的值按没给处理")
    # 这一格只有配置这一路用得上：客户说「第3格」时，我方要知道这张拼接图是几乘几。
    # 让界面带尺寸而不是让宏视传 frame_layout（12-08 他拍 (a)）：界面本来就加载着那张图。
    image_size: Optional[list[int]] = Field(
        default=None, max_length=2,
        description="界面上那张抓图的像素尺寸 ``[宽, 高]``；用来把「第3格」这种说法换算成"
                    "整图上的那一路。推不出等分布局（单画面、非整除）时这一格等于没给")
from common import alarm_rules, task_db, task_repo, test_corpus
from common.flow_runner import FlowTimeout, run_flow

from ._auth import require_feature, tenant_id_of
from . import _rate as rate

router = APIRouter()

_CONFIG_FLOW = "alarm_config"

#: ``message`` 的字数上限（按 Unicode 字符数，中文一个字算一个，标点也算）。
#: 依据是 dev 库 16 条真实配置需求：p50 21 字、最长 32 字（「晚上10点后有人员进入商铺
#: 入口区域时提醒我，只出出现宠物时不用管」）。原先按六倍余量定的 200，12-13 放到 300，
#: 够一句话把场景 + 时段 + 多个事件 + 区域说全还有余量，同时仍然挡住把整段对话记录粘进来 ——
#: 那一段是要原样进模型提示词的，一次就是几千 token，而它根本描述不出一条规则。
#: 空值与超线都在接口层由 pydantic 拦下（``min_length`` / ``max_length``，翻译见
#: :mod:`api._errors`）：**登记之前**就回 400，任务行不写、模型一次都不打。
MESSAGE_MAX_CHARS = 300


class IntentRequest(BaseModel):
    # min_length=1：空句子以前放进流程，由流程内部的入参校验报「缺少必要字段 text」——
    # 状态码是 200（和接口二同类错回 400 不一致），而且 `text` 是 ctx 里的内部名，
    # 对外契约里根本没有这一格，对方看了会去 body 里找一个用不了的字段。
    message: str = Field(min_length=1, max_length=MESSAGE_MAX_CHARS,
                         description=f"用户自然语言输入，最长 {MESSAGE_MAX_CHARS} 字")
    source: str = Field(default="", max_length=16,
                        description="这一句从哪一屏来。宏视测试语料页固定传 ``hstest``，"
                                    "带这个来源的每一次提问都会记进语料表（导出给业务看）；"
                                    "不传或传别的值 = 不记，接口行为与今天逐字节相同")
    tester: str = Field(default="", max_length=64,
                        description="测试人姓名（选填）。只在 ``source=hstest`` 时用来分人统计，"
                                    "不参与任何判定")
    # 记不记语料由 :func:`common.test_corpus.wanted` 判（大小写与首尾空白不算差别），
    # 值域只有 ``hstest`` 一个。这一格与 ``tester`` 都不参与任何判定，只影响记不记账。

    @field_validator("message", mode="before")
    @classmethod
    def _strip_the_blank(cls, v: object) -> object:
        """首尾空白先去掉，再让 ``min_length`` 判空。

        ``min_length=1`` 只堵得住 ``""``：``"   "`` 长度是 3、``"　 "``（全角空格）是 2，
        都过得去，然后一路进到流程里由内部校验报「缺少必要字段 text」—— 状态码回到 200，
        名字还是 ctx 里的内部名。11-24 对着宏视语料核出来的是这半截没修。
        去掉空白对模型也是更好的输入：首尾换行、全角空格本来就不该原样进提示词。
        """
        return v.strip() if isinstance(v, str) else v
    current: Optional[CurrentConfig] = Field(
        default=None,
        description="界面上**当前这份**告警配置（含圈选好的几何区域 regions）。传了就以它为"
                    "这一句话的起点，模型只改它说到的那部分；不传 = 沿用同一 session_id 上一行"
                    "的草稿，再没有就是空配置。语义是「起点」不是「结果」——"
                    "不要把它当成要保存的内容，保存仍然只在这句被确认之后。"
                    "为什么要有这一格：以前配置接口只收一句话，客户在画面上圈的几何区域"
                    "在接口这边无处安放，于是「先圈范围、再说要盯什么」这条正常顺序被拆成"
                    "两套状态：手机圈手机的，接口回接口的。形状闸门与接口二的 config 同一把尺子"
                    "（坏框、超长标签、超过 8 块都在登记前 400，不进模型）。")
    session_id: Optional[str] = None
    action: Optional[str] = Field(
        default=None,
        description="confirm=确认保存；reset=重新开始这一次对话（取消当前挂起、换一个新会话，"
                    "已保存的规则不受影响）；apply=把界面上刚选好的那份配置直接当这一轮的答案"
                    "（要带 current；一次模型都不打，回 pending_confirm）；"
                    "confirm_slot=逐条确认里点定当前这一类（配 `slot`）；"
                    "restate=这一屏上客户**打了一句**而不是点了候选：带上一份草稿当新一轮重跑")
    slot: Optional[str] = Field(
        default=None, max_length=12,
        description="只在 ``action=confirm_slot`` 时用：这一屏客户刚确认的是哪一类，"
                    "取值 object / when / area / mute。后台把它记为「已确认」，"
                    "然后回下一类还没确认的屏；四类都确认过就回最终确认屏。")
    wait_secs: float = Field(default=60, ge=1, le=120,
                             description="同步等待秒数，超时返回 running + task_id")
    lang: Optional[str] = Field(
        default=None, max_length=8,
        description="给人看的文案用哪种语言：按甲方系统的 24 个语言码（cn、cht、en、ja、ko、de、fr、"
                    "ita、es、pt、ru、ar、th、vi、fa、tr、hu、ro、id、cs、sk、uk、pl、kd），"
                    "另接受 zh/zh-cn→cn、zh-tw/zh-hant→cht、it→ita、da→kd、in→id、pt-br→pt、"
                    "es-mx→es。不传或 cn/zh = 中文；不认的值按「这次没带」处理，实际生效值看响应里的 lang")


def _settled(draft: dict | None) -> list | None:
    """已经过客户确认的那几类（原型每步那条「✓ …已确定」）。开关关着时整格不给。"""
    if not core.slot_flow_on():
        return None
    return core.settled_lines(draft)


async def _slot_next_screen(sid: str, draft: dict, lang: str, who, start: float,
                           note_src: dict | None, said: str) -> dict | None:
    """逐格确认那一档「还有一类没确认」的那一屏。两个入口共用一处写法：

    ① 客户点「确定」之后接着问下一类；
    ② 流程自己走到了确认屏、可还有没确认的类（12-11 他选的 A 案 —— 那种屏不该顶着
      「待确认」的角标却还差三项，`confirmed` 只由客户动作置位这条才算数）。

    没有未确认的类时回 ``None``，调用方走它原来的收口。
    """
    left = core.unconfirmed_slots(draft)
    if not left:
        return None
    nxt = left[0]
    # 这一档整步都不走流程（零调用拼屏），所以 `clarify_time` 里那几道兜底不会跑 ——
    # 先用**同一把尺子**把代称窗补上：客户说「早上门口有人翻进来」，②那一屏就得亮
    # 06:00~09:00，而不是只剩「全天（推荐）」（12-11 浏览器实测照出来的这一处）。
    # 结构性修法（让 confirm_slot 回到流程里去）见汇报，这里不另写一套判据。
    _alias = ("", None)
    if nxt == "when" and not core.windows_of(draft):
        _pairs = core.alias_windows_from_text(said)
        if _pairs:
            draft = dict(draft, time_ranges=[t for _w, t in _pairs])
            _alias = ("、".join(w for w, _t in _pairs), _pairs[0][1])
    # 与流程那一屏同一处选句（判据见 core.slot_prompt）：已有值那一格说确认句，没值才问那一问
    question, opts = core.slot_prompt(nxt, lang, draft, said)
    if not question:
        question = core.ui_text("slot_next", lang)
        opts = [core.NO_QUESTION]
    judged = None
    # 只重写**事件屏与时段屏**这两类（六句实测：区域屏、勿扰屏被套同一句示例后说成
    # 「推荐按「猫出现、狗出现」设上」—— 那一屏问的是不要提醒什么，不是选一条写法）
    if nxt in ("object", "when"):
        _f = _say_facts(draft, said, opts, nxt)
        question, judged, watch = await _say(
            "ask_time" if nxt == "when" else "confirm_filled", _f, question, lang, who)
        opts = _drop_unwatchable(opts, watch, _f["value"])
        question, opts = _apply_watch(question, opts, watch, _f["value"], lang)
    if judged is not None:
        draft = dict(draft, misread_hits=judged)
    # 中间每一屏都带上「可能有误判」那一句（最后一屏只给结果）；判据从上一轮那几步读，不重算需求
    note = _note(note_src or {}, lang, None, draft, said, slot_screen=True)
    if _alias[0]:
        # 补了值就得说破是哪几个字换来的（判据同 clarify_time 那一句），否则客户只看到
        # 屏上凭空亮了一段钟点，不知道那是我方把「早上」翻译成的
        _said_note = core.alias_note(_alias[0], _alias[1], "", "cn")
        note["note"] = " ".join(x for x in (note.get("note"), _said_note) if x).strip()
        _slots = dict(note.get("note_slots") or {})
        _slots["time"] = " ".join(x for x in (_slots.get("time"), _said_note) if x).strip()
        note["note_slots"] = _slots
    return ec.ok_envelope(core.scrub_outward({
        "session_id": sid, "task_id": None,
        "elapsed_ms": int((time.time() - start) * 1000),
        "status": "clarify", "reply": question,
        "config": core.outward_config(draft),
        "slot": nxt, "unconfirmed": _unconfirmed(draft),
        "settled": _settled(draft),
        "clarify": {"question": question, "options": opts,
                    "options_display": _options_display(opts, lang)},
        "confirm_text": None,
        "count_slot": core.count_slot(draft, said),
        "lang": lang or "cn", **note}), valuetype="json")


def _unconfirmed(draft: dict | None) -> list | None:
    """「哪几类还没跟客户确认过」。开关关着时整格不给（回 None）：那一档下后台不问第几格，
    页面要退回「四类一次画完」的老形状（线上现在跑的就是这一版），不能只靠前端判空。"""
    if not core.slot_flow_on():
        return None
    return core.unconfirmed_slots(draft)


def _options_display(options: list, lang: str) -> list:
    """候选项的显示名，与 ``options`` 同序同长；不传 lang 给空数组（老形状）。"""
    if not core.display_on(lang):
        return []
    places = core.place_display(lang)
    zh_places = core.place_words()
    out = []
    for opt in options or []:
        if opt == core.RISK_COUNT_OFF:
            # 数量那一族的出路是一个**动作句**，不在写法显示表里；不特判的话外语屏上这颗
            # 按钮会是一串汉字（值照旧回中文底稿，屏上读的那一版从文案表现取）
            out.append(core.ui_text("risk_way_count_off", lang))
            continue
        shown = core.display_of(opt, lang)
        if shown == str(opt) and opt in places and opt in zh_places:
            shown = places[zh_places.index(opt)]      # 区域候选是拆出来的位置词
        out.append(shown)
    return out


def _turn_question(draft: dict | None, message: str, *, downgrade: bool = False,
                   only_edits: bool = False) -> str:
    """那一排可点选项**领起的那一句**，三个屏共用一把尺子。

    为什么不能一处一句：这一排的内容每轮不同（降级写法 / 类别出路 / 「改哪儿」三条），
    领起句却写着「要更稳一点」——客户点「换个时间段」时读到的是一句修 bug 的话。
    所以问句跟着这一排里**真有什么**走，而不是固定一句。
    """
    if only_edits:
        # 待确认那一屏只剩「改哪儿」（判据见 core.turn_options 的 only_edits）
        return core.ui_text("edit_ask_head", "cn")
    if downgrade:
        return core.ui_text("ask_downgrade", "cn")
    ways = core.risk_ways(draft, message)
    if ways["values"] or ways["actions"]:
        return core.ui_text("risk_way_ask", "cn")
    return core.ui_text("edit_ask_head", "cn")


def _display(cfg: dict | None, lang: str) -> dict | None:
    """这一份配置里**用到了的**那几个值的显示名；不传 lang 或 zh 就整格不给。

    只贴用到的值：把 17 条显示名整个塞进每次响应，是给对客报文加了一格没人读的字典，
    而宏视要的只是「这一屏这几个词怎么显示」。
    """
    if not cfg or not core.display_on(lang):
        return None
    out: dict = {}
    if cfg.get("scene"):
        out["scene"] = core.display_of(cfg["scene"], lang)
    for key in ("focus_events", "mute_events"):
        # 规则可能是对象写法（带区域归属），显示名一律按那份写法去配，同序同长
        if cfg.get(key):
            out[key] = core.display_list(core.rule_labels(cfg[key]), lang)
    return out or None


def _strip_engine_prefix(msg: str) -> str:
    """引擎失败信息形如 "步骤[understand]重试 1 次仍失败: <业务原因>"，取业务原因。"""
    return msg.split("仍失败: ", 1)[1] if "仍失败: " in msg else msg


def _note(result: dict, lang: str = "", dups: list[str] | None = None,
          draft: dict | None = None, text: str = "", slot_screen: bool = False,
          announced: str = "", confirm_bubble: bool = False) -> dict:
    """步骤要补给用户的那一句（代称套了默认值、时间段抽不出来兜了全天）。

    ``announced`` 是**这一屏的问话原文**：追问那句已经说过「先按「X」列进这条规则了」时，
    note 里同意思的两段（转写留痕、变化类降级）不要再念第二、第三遍 ——
    12-11 给逐格屏定过这条抑制，普通追问屏漏了：224 句里 21 句因此叠到 200 字以上，
    同一件事一屏出现三次（N-006「羊躺着不动」：问话一次、转写句一次、降级句一次）。

    这一格以前一直写在步骤输出里，但回包从不带它出去 —— 于是「我方替用户填了全天」和
    「用户自己说了全天」在客户端一模一样。11-23 代称默认值上线后这句常态非空，再不发
    出去就是替用户填了个钟点还不告诉他。没有可补的时候整个键不给，老形状零变化。

    ``dups`` 与 ``draft`` 这两句不同源，它们来自**入参与草稿本身**：
    ``dups`` 是 ``current.regions`` 里重名的块（草稿进流程前已被按名去重，步骤里看不到
    「曾经有两块同名」）；``draft`` 那份规则里若含推断类事件（吸烟、钱箱、牲畜倒地…），
    确认屏当场就把「这一类是推测出来的」说在前面 —— 12-02 他拍的预期管理。
    这一句同时看**客户这句原话**：模型常把「正好两只猫」归一成「两只猫出现」，
    只比归一后的写法就把等值这一族漏掉了，而那恰恰最需要降预期。

    格序那句（「第2个画面」）和推断类名单都从 ``understand`` 带下来的**模型判定**里取
    （12-03）：中文尺子量不出「the 2nd camera」「a person smoking」，那些句子今天既不会
    提醒也不会说明，客户以为按那一格配好了、实际配的是整张图。
    """
    parts: list[str] = []          # 中文底稿（对外那格 ``note``）
    parts_disp: list[str] = []     # 这一屏读的那一版（对外那格 ``note_display``）
    # 同一句还归一格（12-10 他这句：「提醒注意的东西放在每格的选项之前」）。
    # 归格只是**多给一份结构**，``note`` 那格一个字都不变 —— 老调用方读到的还是整段。
    slot_cn: dict[str, list[str]] = {}
    slot_disp: dict[str, list[str]] = {}

    def push(slot: str, cn: str, disp: str = "") -> None:
        if not str(cn or "").strip():
            return
        parts.append(cn)
        parts_disp.append(disp)
        slot_cn.setdefault(slot, []).append(cn)
        slot_disp.setdefault(slot, []).append(disp)

    for step in ("clarify_time", "clarify_scope"):
        note = str(((result.get(step) or {}).get("note")) or "").strip()
        if note:
            # 这一句只有时段那一问会给（`clarify_scope` 今天恒空），所以归 ② 那一格；
            # 「这句的时间我们没听出…先按全天」正是客户要在挑时间之前看到的那一句。
            push("time", note,
                 str(((result.get(step) or {}).get("note_display")) or "").strip())
            break
    signals = (result.get("understand") or {}).get("signals") or {}
    # 转写留痕那句（12-07）：这句做不到、我方按近似的那条起了草稿 —— 必须在确认屏说清
    # 「这条不是你原话」，否则客户读到的是「按我说的设好了」，存的却是我方挑的写法。
    # 逐格确认那一屏不再念这句转写留痕（12-11 他问「是不是硬套模板的」查出来最长的一段）：
    # 它说的三件事屏上各有一处 —— 「先按 X 设」是上面那句问话，「还能改成这几个」是
    # 候选那排，「点『确认』」那颗在逐格屏上根本不叫这名。念一遍就是同一屏两套说法。
    guided = str((result.get("understand") or {}).get("guided") or "")
    # 问话里已经念过这条写法（「先按「X」列进这条规则了」）→ note 不再重复同一件事；
    # 出路那排按钮 + 那颗「确认」本来就在同一屏，客户看得见点得动
    # 泛化那句（按姿态/位置推断出来的）这一屏会不会出现 —— 先算出来，两处共用一份判据
    _labels = (core.rule_labels((draft or {}).get("focus_events") or [])
               + core.rule_labels((draft or {}).get("mute_events") or [])) if draft is not None else []
    _inferred = core.inferred_events(signals, _labels) if draft is not None else []
    # 12-13 R3：① 那一格要说哪几句（转写留痕、推断类、族话术、动作句、变化类降级）
    # 收进 core.events_sentences 一处组装。以前这些判据散在两个函数里，靠 ``_said_it`` /
    # ``guided_pushed`` / ``gap_said`` / ``head=not cav`` 四个记号互相让路，漏配一个就是
    # 同一层意思在屏上说两遍（12-11「是不是硬套模板的」查出来的三处全这么来的）。
    _alts = _guided_alternatives(result, lang, text) or {}
    _way_opts = [str(o.get("label") if isinstance(o, dict) else o)
                 for o in (_alts.get("options") or [])]
    if draft is not None:
        for _cn, _dp in core.events_sentences(
                draft=draft, text=text, lang=lang, signals=signals, guided=guided,
                nearest=(result.get("understand") or {}).get("nearest") or [],
                gap=str((result.get("understand") or {}).get("gap") or ""),
                announced=announced, slot_screen=slot_screen, way_options=_way_opts,
                confirm_bubble=confirm_bubble):
            push("events", _cn, _dp)
    frame_said = core.frame_phrase(signals, text)
    # A3：那句开头是「按住说」这类字样时，剥壳这件事要说出来（不说，客户看到的结果
    # 与他打出来的整句对不上，只会以为我们没听懂）
    _voice = core.voice_residue(text)[1]
    if _voice:
        push("events", core.ui_text("voice_stripped", "cn", said=_voice),
             core.ui_text("voice_stripped", lang, said=_voice))
    # 客户对同一个对象说了"不要监控"，那条已从关注里摘掉 —— 摘了哪几条要当场说出来，
    # 否则客户读到的是"我说的话没生效"（判据见 core.drop_conflicting_focus）
    # 客户点了另一条出路：上一轮我方起的那条已换掉，不是多加了一条规则
    replaced = list((draft or {}).get("replaced") or [])
    if replaced:
        names = "、".join(replaced)
        # 「换成这一条」叫什么，从草稿里取而不是拿客户那句 —— 他可能打的是整句话，
        # 塞进「直接说「X和Y都要」」那个模板里就成了一句读不通的话
        keep = [l for l in core.rule_labels((draft or {}).get("focus_events"))
                if l and l not in replaced]
        vals = {"names": names, "keep": "、".join(keep) or "这条"}
        push("events", core.ui_text("way_out_replaced", "cn", **vals),
             core.ui_text("way_out_replaced", lang, **vals))
    clash = list((draft or {}).get("conflict_dropped") or [])
    if clash:
        names = "、".join(clash)
        push("events", core.ui_text("conflict_dropped", "cn", names=names),
             core.ui_text("conflict_dropped", lang, names=names))
    # 一句里说了四段以上时间：前三段存了、剩下的没存 —— 不说就是替客户丢了需求
    extra = int((draft or {}).get("time_overflow") or 0)
    if extra:
        push("time", core.ui_text("time_overflow", "cn",
                                  max=core.TIME_RANGE_MAX, extra=extra),
             core.ui_text("time_overflow", lang, max=core.TIME_RANGE_MAX, extra=extra))
    # 这句说了钟点却一段都没吃进去：与「说了四段只留三段」同一类，必须说出来并给一句做得动的写法。
    # 不说就是屏上照旧念着上一段、客户以为「增加」没听懂（12-10 台上那句）。
    dropped_wins = [str(x or "") for x in ((draft or {}).get("time_dropped") or []) if x]
    if dropped_wins:
        vals = {"what": "、".join(dropped_wins)}
        push("time", core.ui_text("time_dropped", "cn", **vals),
             core.ui_text("time_dropped", lang, **vals))
    # 那一格是我方按布局算的，不是客户圈的：不说清，他会以为屏上那个框是他画的
    bound = int((draft or {}).get("panel_bound") or 0)
    layout = list((draft or {}).get("panel_layout") or [])
    if bound and len(layout) == 2:
        push("area", core.ui_text("panel_bound_note", "cn", index=bound,
                                  rows=layout[0], cols=layout[1]),
             core.ui_text("panel_bound_note", lang, index=bound,
                          rows=layout[0], cols=layout[1]))
    if dups:
        push("area", core.dup_block_note(dups, "cn"), core.dup_block_note(dups, lang))
    if frame_said:
        push("area", core.ui_text("frame_order_note", "cn", said=frame_said),
             core.ui_text("frame_order_note", lang, said=frame_said))
    # 「哪几天」这一层：12-06 起规则里有 ``days`` 一格，工作日/周末/周X 都能落成具体几天，
    # 所以正常情况下**不挂提示**（确认句里由 days_part 念出「生效日：周六」那一截）。
    # 只剩两种要说破的情形：
    #   ① 模型漏给、程序尺子也没量到（兜底失效）—— 挂 cycle_note，念出这次落成的窗口；
    #   ② 客户说的是节假日/调休（不是星期几）—— 挂 holiday_note，并说明我方不认这套日历。
    landed_days = core.norm_days((draft or {}).get("days")) if draft is not None else []
    cycle_said = core.cycle_phrase(signals, text) or core.days_from_text(text)
    if cycle_said and draft is not None and not landed_days:
        push("time", core.ui_text("cycle_note", "cn", said=cycle_said,
                                  window=core.windows_text(core.windows_of(draft), "cn")),
             core.ui_text("cycle_note", lang, said=cycle_said,
                          window=core.windows_text(core.windows_of(draft), lang)))
    holiday_said = core.holiday_said(text)
    if holiday_said and draft is not None:
        push("time", core.ui_text("holiday_note", "cn", said=holiday_said,
                                  window=core.windows_text(core.windows_of(draft), "cn")),
             core.ui_text("holiday_note", lang, said=holiday_said,
                          window=core.windows_text(core.windows_of(draft), lang)))
    # 「隔周一次」那一族（DEV N-075）：这一句落不成「哪几天」，但必须当场说一句 ——
    # 尺子让路之后要是不说破，就等于悄悄按每天配上，客户要等到没收到提醒才发现
    freq_said = core.cycle_freq_said(text)
    if freq_said and draft is not None:
        push("time", core.ui_text("freq_days_note", "cn", said=freq_said,
                                  landed=core.days_text(landed_days, "cn")),
             core.ui_text("freq_days_note", lang, said=freq_said,
                          landed=core.days_text(landed_days, lang)))
    if draft is not None:
        labels = core.rule_labels(draft.get("focus_events") or []) + \
            core.rule_labels(draft.get("mute_events") or [])
        # （12-13 R3）这一段整块搬进 core.events_sentences：这里不再拼第二遍
        # 全景/画面远那一族的出路不是换个写法，是**只挂一块**：屏上那排块名就是动作，
        # 所以这句跟在风险句后面（一块都没圈时 `risk_ways` 回 point=False，不指空处）。
        if core.risk_ways(draft, text)["point"]:
            push("area", core.ui_text("risk_way_area", "cn"),
                 core.ui_text("risk_way_area", lang))
    out = {"note": " ".join(p for p in parts if p).strip()} if any(
        p.strip() for p in parts) else {}
    if out and core.wants_display(lang):
        out["note_display"] = " ".join(p for p in parts_disp if p).strip()
    # 归格的那一份（12-10 他要的「提醒放在每格选项之前」）：只给真有话的格，空的整格不给，
    # 与「没有就不给」这一路一贯的口径相同。「other」不发出去 —— 屏上没有那一格可放。
    if out:
        slots = {k: " ".join(v).strip() for k, v in slot_cn.items()
                 if k != "other" and " ".join(v).strip()}
        if slots:
            out["note_slots"] = slots
            disp = {k: " ".join(slot_disp.get(k, [])).strip() for k in slots}
            disp = {k: v for k, v in disp.items() if v}
            if disp and core.wants_display(lang):
                out["note_slots_display"] = disp
    return out


async def _carried_result(sess) -> dict:
    """把上一轮模型那几步的输出从任务步骤表读回来（零调用那一档算提醒句要用）。

    「可能有误判」那一句的判据不全在草稿里：推断类名单、转写留痕、兜了全天那几族读的都是
    ``understand`` 那一步的正文。逐格确认每一屏一次模型都不打，所以从步骤表取，
    而不是在草稿上另存一份（同一事实两个出处，迟早和流程说的不一样）。
    读不到就给空表：只剩草稿派生的那几族，不许把这一屏搞崩。
    """
    tid = str(getattr(sess, "task_id", "") or "")
    if not tid:
        return {}
    try:
        from common import step_view, task_repo
        out: dict = {}
        for name in ("understand", "clarify_time", "clarify_scope"):
            # 与 :func:`_pending_draft` 同一个取法、同一个解包口：读法分两套的话，
            # 一处认信封一处不认，就会出现「草稿读得到、提醒读不到」那种怪形状
            raw = await task_repo.step_full(tid, name)
            data = step_view.unwrap(raw) if raw is not None else None
            if isinstance(data, dict):
                out[name] = data
        return out
    except Exception:  # noqa: BLE001
        return {}


def _conditional_options(result: dict, draft: dict | None, lang: str) -> dict | None:
    """「有条件能」那一支的可点出路（12-07 他拍的：降级是「建议 + 点选」，不自动落）。

    判据只有两条：这句里存下来的事件确实被模型标成**推断类**（``inferred_events``），
    而且它同时给了 ``nearest``（改成什么说法就能直接设）。两条都成立才给选项 ——
    没标推断类就挂一排「人员出现」，等于我方替客户把他说明白的需求改窄了。

    两份出路走两个格子，是刻意的：
      * 确认屏（``pending_confirm``）没有别的问题要问 → 选项进 ``clarify.options``，
        与追问屏同一格、前端只认一处；
      * 追问屏（``clarify``）那一排选项是**当前这个问题的答案**（时段、哪一块），
        把降级写法混进去会出现「全天」和「人员出现」并排，客户点哪个算哪个意思。
        这一支的降级写法进顶层 ``alternatives``（判不支持那条路早就在用这一格）。
    """
    u = result.get("understand") or {}
    labels = core.rule_labels((draft or {}).get("focus_events") or []) + \
        core.rule_labels((draft or {}).get("mute_events") or [])
    # 两种"这条不是客户原话"：模型自己标了推断类，或**我方按可开合那一族把写法换成了状态那条**
    # （换过去时 approximate 记了账，见 steps.understand 里 core.open_state_swap 那一段）。
    # 只认前一种的话，换过那一屏的原话按钮会没有出处 —— 客户想点回自己说的那条就没地方点。
    ours = {core.norm_label(str(x)) for x in ((draft or {}).get("approximate") or [])}
    if not core.inferred_events(u.get("signals") or {}, labels) \
            and not (ours & {core.norm_label(x) for x in labels}):
        return None
    # ``origins``：这一屏已经落进规则的那几条写法。模型给的第一条出路常常是**丢掉限定**的
    # 那条（「未穿反光衣人员出现」→「人员出现」），点上去等于换了个报警 —— 挡在同族之外
    # （判据见 :func:`common.alarm_core.drops_attribute`）。
    return core.alternatives_block({"nearest": u.get("nearest") or [],
                                   "gap": u.get("gap") or ""}, "cn", origins=labels)


def _drop_settled(block: dict | None, draft: dict | None) -> dict | None:
    """把**已经设上的那条**从"另一个选择"里摘掉（12-10 他对着安全帽那屏照出来的）。

    台上实测：「有人没戴安全帽通知我」默认那颗是「人员未戴安全帽」，备选里又出现同一条 ——
    点它等于没点（多余点击那条老规矩）。
    转写/降级那一族不走这里：那一族默认是我方换过去的写法，**原话那条必须留着可点回**。
    """
    if not block or not block.get("options"):
        return block
    labels = core.rule_labels((draft or {}).get("focus_events") or []) +         core.rule_labels((draft or {}).get("mute_events") or [])
    settled = {core.norm_label(x) for x in labels}
    ours = {core.norm_label(str(x)) for x in ((draft or {}).get("approximate") or [])}
    if ours & settled:                      # 默认那条是我方换的 → 原话可点回，不滤
        return block
    kept = [x for x in block["options"] if core.norm_label(str(x)) not in settled]
    if not kept:
        return None
    return {**block, "options": kept}


def _guided_alternatives(result: dict, lang: str, text: str = "") -> dict | None:
    """转写那一路的可点出路（12-07）。

    转写只替客户起了 ``nearest`` 的第一条，其余几条仍然要能点 —— 11-30 那个接口变更
    （近似说法给结构化的一份，别让 APP 切中文句子）不能因为"改成引导完成"就缩掉：
    引导是**少一步拒绝**，不是**少一条出路**。
    """
    u = result.get("understand") or {}
    alt = u.get("alternatives")
    if not isinstance(alt, dict) or not alt.get("options"):
        # 「尺子命中 → 转写」那一路只带了模型的 nearest/gap（note 就是从它造的），
        # 没带结构化的那一份。这里按同一把尺子现算，而不是要每条路都记得带 ——
        # 两处各带过一次就漏过：note 里列出「羊出现」「羊躺卧」「羊倒地」，
        # 屏上却一个都点不到，等于我方念了一遍就替客户定了。
        # 12-09 起走 core.guided_parts 同一处：出路那句要摘掉已存的那条、已说过的层不再挂，
        # 气泡与 note 两格才是同一份字。
        _d0 = u.get("draft") or {}
        _sentence, alt = core.guided_parts({"nearest": u.get("nearest") or [],
                                           "gap": u.get("gap") or "",
                                           "focus_events": core.rule_labels(
                                               _d0.get("focus_events") or [])},
                                          str(u.get("guided") or ""), text, "cn")
    if not isinstance(alt, dict) or not alt.get("options"):
        # 12-09 UAT N-010 第 3 点 + 他拍的口径：「直接删，没依据就不给按钮」。
        # 这里原来挂着一对写死的「人员出现」「物品出现」当兜底 —— 客户说「门口有人踩点」，
        # 屏上推荐的却是最笼统那两个，主体和地点都丢了，看着像我方把他那条规则换掉了。
        # 模型没给出路就不给：拒绝屏仍然说清为什么做不到，宁少一排按钮，不给一条与他那句无关的写法。
        return None
    return {"note": str(alt.get("note") or ""),
            "options": [str(x) for x in alt["options"]],
            "options_display": _options_display(alt["options"], lang),
            **({"note_display": str(u.get("alternatives_screen_note") or "")}
               if core.wants_display(lang) and u.get("alternatives_screen_note") else {})}


def _alternatives(ctx: dict, lang: str) -> dict | None:
    """「这句做不到」时可点的那 1~3 个近似说法（宏视 11-30 确认的接口变更）。

    取的是失败那一步自己落的正文（``understand`` / ``clarify_scope`` 的 ``alternatives``），
    不是从 ``reply`` 那句中文里切出来的 —— 同一份事实只有一处造。没这一步的正文
    （老任务、或失败在别处）就整格不给，不给一份空选项让对方渲染出一排没内容的按钮。

    ``options_display`` 与 ``clarify.options_display`` 同一条规矩：带 ``lang`` 且非中文才给，
    点选回传的仍是 ``options`` 里那份规范写法。
    """
    for step in ("clarify_scope", "understand"):
        blk = (ctx.get(step) or {})
        # ctx 里那一步已经被 step_view.unwrap 剥到正文那层；两种形状都认，免得哪天换了
        # 读法这一格就静默变空（「没有就不给」的写法最容易把 bug 藏成「今天就这样」）。
        alt = blk.get("alternatives") if isinstance(blk, dict) else None
        if not isinstance(alt, dict) and isinstance(blk, dict):
            alt = (blk.get("data") or {}).get("alternatives")
        if isinstance(alt, dict) and alt.get("options"):
            out = {"note": str(alt.get("note") or ""),        # 中文底稿
                   "options": [str(x) for x in alt["options"]],
                   "options_display": _options_display(alt["options"], lang)}
            # 只换那句说明：候选词两版逐字相同（点选回传的就是它，见 §2.8 那一条）
            disp = blk.get("alternatives_screen_note") or (blk.get("data") or {}).get(
                "alternatives_screen_note")
            if disp and core.wants_display(lang):
                out["note_display"] = str(disp)
            return out
    return None


async def _ok(data: dict, lang: str = "") -> dict:
    """接口一的对外收口：整屏本地化 → 去内部记法 → 套信封。四个出口都从这里走。

    本地化放在这一层而不是步骤里：这一步要的是**已经拼好的那一屏**（复述句、追问句、
    note、候选显示名都是到这儿才齐的），而流程那两步只管取值 —— 取值必须留中文规范词，
    一翻就成了第二份事实（他 11-24 定的边界）。中英不占这次调用：中文是现状基线，
    英文那 8 句是校对过的常量。任何一句校验不过就留中英模板，不会因为这一步把请求搞坏。

    未登记的语种先在这一格留一句提示（宏视清单四.4，12-02 定「要提示客户换语言」）：挂在
    ``note`` 上而不是新开一格 —— 这一格本来就是「我方替用户补的话」，且四个出口同源；
    登记过的码和没带 ``lang`` 的一条都不加，老报文逐字节不变。提示在本地化**之前**拼进去，
    所以它会跟这一屏其余句子一起改写成那门语言，改写不过就留英文底稿。
    """
    if core.lang_unregistered(lang):
        # 未登记语种那句提示两版成对拼进（本地化那一步只会动 _display 那格）
        data["note_display"] = f"{data.get('note_display') or ''} "             f"{core.ui_text('lang_note', lang)}".strip() if core.wants_display(lang) else data.get("note_display")
        data["note"] = f"{data.get('note') or ''} {core.ui_text('lang_note', 'cn')}".strip()
    if core.needs_localize(lang):
        from common import node_runtime as nr

        # 这一刀用设置中心三档对照表里的**轻档**，不吃 understand 那一步的档：这一步是改写
        # 两句界面文案，不是判断这句话能不能做 —— 11-25 实测同一屏，强档 qwen-max 一次
        # 549/1546 token、十来秒，轻档 qwen3.8-flash 1.8~2.1 秒、429~510/56~160 token，
        # 泰/阿/俄三屏译文与钟点全对。省下来的不是小钱：配置对话每人每天要翻好几屏。
        usage: dict = {}
        t0 = time.time()
        data = await core.localize_screen(data, lang, usage_out=usage,
                                         model=nr.tier_model("low"), enable_thinking=False)
        # ``elapsed_ms`` 是「这一轮你们等了多久」，而它是在流程跑完时就取好的 —— 不把这一步的
        # 时间加回去，回包就会少报 2~3.5 秒（11-25 实测：同一句中文需求 3.4s / 泰语 10.1s，
        # 差里有一截是本地化）。宁报多一秒，不能报少。
        if isinstance(data.get("elapsed_ms"), int):
            data["elapsed_ms"] += int((time.time() - t0) * 1000)
        # 这一次调用不在流程里，worker 那套按遍数记账碰不到它 —— 补到任务行那四列上，
        # 否则外语流量那条「没记账」和「没花钱」在报表上就成了同一个值。
        tid = data.get("task_id")
        if tid and usage.get("calls"):
            await task_repo.add_usage(str(tid), usage)
    return ec.ok_envelope(core.scrub_outward(data), valuetype="json")


def _disps(data: dict, lang: str, **disp: str) -> dict:
    """把「这一屏读的那一版」并进对外数据（12-03 统一方向）。

    两重门禁：① 只在这屏不是中文系时并（中文屏两格一模一样，纯浪费）；② 那一版为空不并。
    并进去的是 ``<原名>_display``；原格是中文底稿 —— 方向与 ``options`` / ``options_display``
    一致，客户只要记一句「要显示就读带 _display 的那格，取不到就用原格」。
    """
    if not core.wants_display(lang):
        return data
    for key, val in disp.items():
        if str(val or "").strip():
            data[f"{key}_display"] = str(val)
    return data


async def _pending_draft(row) -> dict:
    """确认屏上那份草稿：从挂起任务的步骤表里现读，不重跑任何一步（一步模型都不打）。

    按 ``clarify_time → clarify_scope → understand`` 找第一个带 ``draft`` 的：正常到确认屏
    的那一条一定有 ``clarify_time``，另外两个是给「改到一半被打断」的老任务留的兜底。
    """
    from common import step_view

    for step in ("clarify_time", "clarify_scope", "understand"):
        raw = await task_repo.step_full(row.task_id, step)
        data = step_view.unwrap(raw) if raw is not None else None
        if isinstance(data, dict) and isinstance(data.get("draft"), dict):
            return data["draft"]
    return core.draft_default()


async def _amendable_screen(sess) -> bool:
    """这一句该当**新一轮需求**重跑，而不是当刚才那一问的答案。

    两种屏：停在确认屏（`confirm_save`，判据见下面调用处那段注释）；以及逐格确认那一档
    四类都点齐之后 —— 那时任务还挂在 `clarify_time`，可屏上画的已经是确认屏。
    12-11 实测：只认 `confirm_save` 的话，四类点齐后再说一句新的（「门口有车出现提醒我」），
    这一句被当成那一问的答案吃掉，回包还是旧那条（烟雾出现 / 仓库）。
    开关关着那一档不看 `confirmed`（它压根不数这个），形状与今天逐字节相同。
    """
    step = str(getattr(sess, "suspend_step", "") or "")
    if step == "confirm_save":
        return True
    if step not in ("clarify_time", "clarify_scope"):
        return False
    if not core.slot_flow_on(getattr(sess, "tenant_id", None)):
        return False
    return not core.unconfirmed_slots(await _pending_draft(sess))


async def _reset_screen(sess, start: float, lang: str, also_cancel: str = "",
                        dropped: str = "") -> dict:
    """「重新开始」那一屏：结束这一次对话，不跑模型。

    旧挂起行当场取消（不取消的话它一直占着这个会话，三天后才过期），会话号换成新的
    —— 下一句从空草稿起，不会把刚才没谈拢的半截带进去。已保存的规则一份都不动：
    那是设备侧生效配置，而且规则存在宏视那边，聊天区的一颗按钮不该去删它
    （11-30 定的口径）。两个入口共用这一个函数：界面上那颗「重新开始」，以及
    客户直接说一句「重新配置 / 算了不弄了」（12-04 加，以前那种话会被判成不支持）。
    """
    for row_id in (getattr(sess, "task_id", None), also_cancel):
        # 旧会话那条挂起、以及这一次刚建又准备丢掉的任务，都当场取消：留着的话
        # 它还会占着会话三天，而客户拿到的已经是新的会话号了
        if not row_id:
            continue
        row = await task_repo.get(row_id)
        if row is not None and row.status == task_db.AWAITING:
            await task_repo.request_cancel(row_id)
    sid = uuid.uuid4().hex[:12]
    reply_cn = core.ui_text("ask_reset", "cn")
    # 12-12 换轮那一问答"是"过来的：要说清**上一轮那条没保存**（不说，客户以为设好了）
    if dropped:
        # 换轮这一屏只说这一句（它自己已含"已存的不受影响"），不再与 ask_reset 那句叠加
        reply_cn = core.ui_text("next_turn_started", "cn", label=dropped)
    payload = {
        "session_id": sid, "task_id": None,
        "elapsed_ms": int((time.time() - start) * 1000),
        "status": "clarify", "reply": reply_cn,
        "config": core.outward_config(core.draft_default()),
        "clarify": {"question": reply_cn, "options": [], "options_display": []},
        "confirm_text": None, "lang": lang or "cn",
    }
    # 这一句也是程序文案：两版同一张表出，外语屏那格随后还会被整屏改写一次
    _disp_reply = (core.ui_text("next_turn_started", lang, label=dropped) if dropped
                   else core.ui_text("ask_reset", lang))
    _disps(payload, lang, reply=_disp_reply)
    if payload.get("reply_display"):
        payload["clarify"]["question_display"] = payload["reply_display"]
    return await _ok(payload, lang)


async def _retract_screen(sid: str, base: dict, slot: str, qual: str,
                          start: float, lang: str) -> dict:
    """「取消门口的勿扰」那一屏：按眼前这份配置撤掉对应那一格，一步模型都不打。

    12-07 DEV 测试记录里这一类回的是「还没听出你要盯哪一类事件」+ 一排事件候选 ——
    把撤销当成了新增。撤什么完全由 ``base``（界面带过来的 current，或会话里那份草稿）决定，
    撤不动时如实说「现在没有这一项」而不是硬撤，也不去动别的东西。
    撤完给的是 ``pending_confirm``：规则存在宏视侧，客户点确认才落库（与整轮同一口径），
    所以这里只回草稿与那句说明，不建任务。
    """
    new, removed = core.apply_retract(base, slot, qual)
    what = f"{qual}的{slot}" if qual else slot
    reply_cn = core.ui_text("retract_done" if removed else "retract_nothing", "cn", what=what)
    payload = {
        "session_id": sid, "task_id": None,
        "elapsed_ms": int((time.time() - start) * 1000),
        "status": "pending_confirm" if removed else "clarify",
        "reply": reply_cn,
        "config": core.outward_config(new),
        "clarify": None,
        "confirm_text": core.confirm_text(new, "cn") if removed else None,
        "lang": lang or "cn",
    }
    _disps(payload, lang,
           reply=core.ui_text("retract_done" if removed else "retract_nothing", lang, what=what),
           confirm_text=core.confirm_text(new, lang) if removed else None)
    return await _ok(payload, lang)


async def _apply_screen(sid: str, cur: dict | None, text: str, start: float,
                        lang: str) -> dict | None:
    """需补充那一屏三格选完一起交：照那份选择直接进待确认，一次模型都不打。

    为什么不走「拼一句话再发」：拼出来的句子还要再抽一遍，而**抽取正是客户刚确认过的那一环** ——
    客户点了「火焰出现」，再给模型一次机会改成「明火出现」，那一屏就白确认了（同
    [[judge-on-the-sentence-not-the-model-cell]] 那条道理：判据别挂在模型那一格上）。
    没带 `current` 时回 ``None`` 落回正常那一轮：不给一份空配置盖上「已按你选的设」的章。
    """
    if not isinstance(cur, dict):
        return None
    draft = core.merge_draft(core.draft_default(), {
        "scene": cur.get("scene"),
        "focus_events": cur.get("focus_events") or [],
        "mute_events": cur.get("mute_events") or [],
        "mute_abstract": bool(cur.get("mute_abstract")),
        "time_range": cur.get("time_range"),
        "time_ranges": cur.get("time_ranges") or [],
        # 生效日也要照那份选择落：12-10 台上实测——客户在 ③ 那格点了「工作日」，
        # 点确认发出去的 current.days 是对的，这一格没接，回包的复述句里就没有「生效日」，
        # 存下来的还是上一轮那份（他这句「别人不是不清楚你到底选了个啥」的另一半）。
        "days": cur.get("days") or [],
        "image_size": cur.get("image_size") or [],
        "region": cur.get("region"),
        "regions": cur.get("regions") or [],
        # 12-14 他这句「到最后一屏数值又丢了」：原句要跟着过来——✓ 回执与阈值补念
        # 都靠拿**客户那句**过 count_slot 的尺子，句子一丢，「至少 3 个」就没了
        "said_text": cur.get("said_text") or "",
    }, force_counts=True)   # 走到这里=客户亲手点过每一格，①b 的数必须留住
    # 三格都是客户亲手选的：时段那一问与「按哪个说法设」那一问不再追问第二次
    draft = dict(draft, time_said=True, label_ok=True)
    # 走到 apply 就是**客户把这一屏的组件都点过了**（页面在四项点齐前不给按），
    # 所以这四类都记为已确认 —— 判据仍然是"客户动作"，不是"我方填了值"。
    # 12-14 他这句「就是那个框都不要出现」：没提勿扰时那一格根本没问，**不能给它盖假✓** ——
    # 只有真出现过/真提过的勿扰才算确认过。
    for _kind in core.CONFIRM_KINDS:
        if _kind == "mute" and not (core.rule_labels(draft.get("mute_events"))
                                    or draft.get("mute_abstract")):
            continue
        draft = core.mark_confirmed(draft, _kind)
    if not core.rule_labels(draft.get("focus_events")):
        return None          # 事件一格都没选，落回去问那一问，不存一条永远不会响的规则
    payload = {
        "session_id": sid, "task_id": None,
        "elapsed_ms": int((time.time() - start) * 1000),
        "status": "pending_confirm",
        "reply": core.say_pending(draft, "cn"),
        "config": core.outward_config(draft),
        "clarify": None,
        "confirm_text": core.confirm_text(draft, "cn"),
        # 三格选完一起交之后这一屏也要能看见那个数（第⑤格），否则客户改过一次就再也找不到它
        "count_slot": core.count_slot(draft, text),
        # 这一屏是客户把四类都点过之后才走到的 → 未确认应为空（前端据此不再催他补）
        "unconfirmed": _unconfirmed(draft),
        "settled": _settled(draft),
        "lang": lang or "cn",
    }
    opts = core.turn_options(draft, text, only_edits=core.slot_flow_on())
    if opts:
        head = _turn_question(draft, text, only_edits=core.slot_flow_on())
        # 末屏那句领起也走示例表重写（value 给空：这一屏的主语是「改哪儿」，不是某个值）
        head, _, _ = await _say("final_edit_row",
                             {"said": text, "value": "", "options": list(opts)[:6],
                              "buttons": ["保存设置"]}, head, lang, None)
        payload["clarify"] = {"question": head,
                              "options": opts,
                              "options_display": _options_display(opts, lang)}
    _disps(payload, lang, reply=core.say_pending(draft, lang),
           confirm_text=core.confirm_text(draft, lang))
    return await _ok(payload, lang)


async def _edit_ask_screen(sid: str, base: dict, entry: str, start: float,
                           lang: str) -> dict | None:
    """点了「改哪儿」那一排里的一条：换成现成的那一问，一次模型都不打。

    回的是 ``clarify``，问句与候选都由 :func:`common.alarm_core.edit_ask` 从原处出 ——
    另写一句「您要改什么」就成了同一件事两个出处，跟流程自己问的那句迟早对不上。
    问句给不出候选时回 ``None``：宁可乐成正常那一轮（要打模型），不给一个空按钮屏。
    """
    question, options = core.edit_ask(entry, base, "", lang)
    if not options:
        return None
    payload = {
        "session_id": sid, "task_id": None,
        "elapsed_ms": int((time.time() - start) * 1000),
        "status": "clarify",
        "reply": question,
        "config": core.outward_config(base),
        "clarify": {"question": question, "options": options,
                    "options_display": _options_display(options, lang)},
        "confirm_text": None,
        "lang": lang or "cn",
    }
    _disps(payload, lang, reply=question)
    return await _ok(payload, lang)


async def _apply_ask_screen(sid: str, base: dict, start: float, lang: str) -> dict:
    """``action=apply`` 但那份配置里一个关注都没有：回**事件那一问**，一次模型都不打。

    为什么不落回正常那一轮：那颗按钮发出去的是页面写死的一句中文（「就按这三条设」），
    把它当新需求交给模型，模型按字面找「三条」→ 判指代不清 → 不支持；客户点的是一颗
    本该确定性的按钮，看到的却是一屏没有出路的话（12-13 走查：四个干净会话两轮如此）。
    问句与候选都从原处出（:func:`common.alarm_core.edit_ask` 那条通道），与流程自己问的
    那一问同一份，不另写一句「您要盯什么」。
    """
    question, options = core.edit_ask("换个事件说法", base, "", lang)
    if not question:
        question = core.ask_question(core.ASK_EVENTS, lang, base, "")
    payload = {
        "session_id": sid, "task_id": None,
        "elapsed_ms": int((time.time() - start) * 1000),
        "status": "clarify",
        "reply": question,
        "config": core.outward_config(base),
        "clarify": ({"question": question, "options": options,
                     "options_display": _options_display(options, lang)} if options else None),
        "confirm_text": None,
        "lang": lang or "cn",
    }
    _disps(payload, lang, reply=question)
    return await _ok(payload, lang)


async def _count_off_screen(sid: str, base: dict, start: float, lang: str) -> dict:
    """点了「不数个数，有人出现就提醒」那一屏：把阈值摘掉，一步模型都不打。

    为什么不走换说法那条通道：阈值挂在写法上，而写法本来就在关注里 —— 把这句当成客户
    重说的一条写法，结果是「人员出现」并排两条（一条带数、一条不带），正是 12-08 那三步
    序列照出来的形状。摘什么由眼前这份草稿决定；一条都没带阈值时如实说「现在没有按个数算
    的规则」，不假装改过（与 :func:`_retract_screen` 同一口径）。
    """
    new, gone = core.strip_counts(base)
    key = "risk_count_done" if gone else "risk_count_nothing"
    payload = {
        "session_id": sid, "task_id": None,
        "elapsed_ms": int((time.time() - start) * 1000),
        "status": "pending_confirm" if gone else "clarify",
        "reply": core.ui_text(key, "cn"),
        "config": core.outward_config(new),
        "clarify": None,
        "confirm_text": core.confirm_text(new, "cn") if gone else None,
        "lang": lang or "cn",
    }
    _disps(payload, lang, reply=core.ui_text(key, lang),
           confirm_text=core.confirm_text(new, lang) if gone else None)
    return await _ok(payload, lang)


async def _resaved_screen(sess, sid: str, start: float, lang: str) -> dict | None:
    """已经保存过的会话再点一次「确认」：重放上一次的结果，不再开一轮。

    12-08 DEV 用例 TC-IFC-010 实测：第 2 步 ``saved``，第 3 步再点确认变成 ``clarify``
    又问一遍 —— 因为已保存的会话没有挂起行，这句「确认」被当成**新需求**送去抽取了。
    点确认这个动作本身不带新信息，重放才是它该有的语义，而且一次模型都不该再花。

    取不到"确实保存过"那份时回 ``None``，让正常路径照走 —— 不硬造一个 ``saved``。
    """
    from common import step_view

    raw = await task_repo.step_full(sess.task_id, "confirm_save")
    data = step_view.unwrap(raw) if raw is not None else None
    if not isinstance(data, dict) or not data.get("saved"):
        return None
    cfg = data.get("config")
    if not isinstance(cfg, dict):
        return None
    payload = {
        "session_id": sid, "task_id": sess.task_id, "status": "saved",
        "reply": core.ui_text("saved", "cn"),
        "config": core.outward_config(cfg), "clarify": None,
        "confirm_text": data.get("confirm_text"),
        "lang": lang or "cn",
        **({"display": _display(cfg, lang)} if _display(cfg, lang) else {}),
        "elapsed_ms": int((time.time() - start) * 1000),
    }
    _disps(payload, lang, reply=core.ui_text("saved", lang),
           confirm_text=core.confirm_text(cfg, lang))
    return await _ok(payload, lang)


@router.post("/api/ai/intent", dependencies=[Depends(require_feature("sim"))])
async def ai_intent(request: Request, req: IntentRequest) -> dict:
    """对外这一条是壳：里面跑的还是原来那一条链路，出来只多一步"要不要记语料"。

    为什么不在原来那十几条 ``return`` 上各加一次记录：加漏一处就是"页面上看得见、
    导出里没有"，而这种缺法没人会发现。收在出口一处，宁可多包一层。

    记不上也不许影响这一句的回包：:func:`_note_corpus` 整段吞异常 —— 这一屏是给更多人
    测语料用的，导出少一行可以补，客户那句话回不来就是白测。
    """
    out = await _ai_intent(request, req)
    await _note_corpus(request, req, out)
    return out


async def _ai_intent(request: Request, req: IntentRequest) -> dict:    # 先问额度：这一条被打掉时连任务都没登记，也就没有「跑了一半才发现没额度」那种半成品。
    blocked = rate.guard(request, "config", {"lang": req.lang, "message": req.message})
    if blocked is not None:
        return blocked
    start = time.time()
    # 归属按请求携带的密钥记，body 里没有这个字段，也不许有
    who = tenant_id_of(request)
    sid = req.session_id or uuid.uuid4().hex[:12]
    sess = await task_repo.latest_by_session(sid, _CONFIG_FLOW, tenant_id=who)
    # 12-12 换轮那一问答「否」时要把上一屏**原样**发回去，而这一行跑完就会被本次结果覆盖 ——
    # 所以在这里先抄一份，不能等出口再读
    prev_payload = dict((getattr(sess, "result", None) or {})) if sess else {}
    resume = sess is not None and sess.status == task_db.AWAITING
    # 12-12 换轮确认：客户这句是**明确收尾**时，不能被判成"对上一问的回答"。
    # 答案轮引擎是从挂起那一步续跑的（时段/区域那一问在 clarify 那一步里），
    # 所以加在抽取那一步的判定根本轮不到执行 —— 两轮端到端实测过两次。
    # 做法沿用"打字重说那一路"：取消旧挂起、按新句子起一轮，由抽取那一步问「要开始下一轮吗」。
    _carry_draft = None
    if resume and core.topic_switch_said(req.message):
        # 取消之前先把**待确认的那份草稿**抄下来：换轮那一问要把它挂在挂起状态里带下去，
        # 客户答「继续这条」时才看得见自己说到一半的那条（不然屏上只剩一句空话）
        _carry_draft = await _pending_draft(sess)
        # 旧行问的是哪一问，只有它自己的断点标记知道（挂起行不存对外报文）。抄进带下来的草稿，
        # 客户答「不用」时才回得去那一屏，而不是回一张现拼的确认卡（判据见 steps._ask_next_turn）
        await task_repo.request_cancel(sess.task_id)
        resume = False
    key = sess.biz_key if sess is not None else f"intent:{sid}"
    # 生效语种：这一句没带就沿用上会话上一行存的（挂起续跑时宏视只回一句答案，
    # 不带 lang 是常态 —— 不沿用就会出现「第一轮英文、第二轮追问回中文」那种漂）。
    # 生效语种：这一句没带就沿用上会话上一行存的（挂起续跑时宏视只回一句答案，不带 lang 是常态）。
    # 11-25 起用 ``lang_of`` 而不是 ``normalize_lang``：清单外的码（yue/fil/my/km/hi…）以前
    # 被当成「没带」，于是模型明明认得的语言被我们自己的 24 码表挡在门外。
    raw_lang = str(req.lang or "").strip() or str(
        (getattr(sess, "input", None) or {}).get("lang") or "").strip()
    # 这一句和上一会话行都没带语种，就看这句话本身写的是什么文字：
    # 英文句子收到整句中文回复，客户读着就是「机器没听懂」，而 ``lang`` 从来不是必填格。
    lang = core.lang_of(raw_lang) if raw_lang else core.lang_of_text(req.message)

    if req.action == "reset" or core.reset_requested(None, req.message):
        # 中文线索命中就走这一条零调用路径；外语句子没有线索，等模型那一格判完再说
        return await _reset_screen(sess, start, lang)

    retracted = core.retract_slot(req.message)
    if retracted is not None:
        # 「取消门口的勿扰」这一类零调用：撤什么由眼前那份配置决定，不需要模型猜
        slot, qual = retracted
        base = (req.current.model_dump() if req.current is not None
                else await _pending_draft(sess) if sess is not None
                else core.draft_default())
        return await _retract_screen(sid, base, slot, qual, start, lang)

    if req.action == "confirm_slot":
        # 一次只确认一类：客户点的是这一屏那一组的值，别的类还没过他的眼，
        # 所以不显示提交整单的按钮（12-11 他这句：「不是禁用，就是不显示」）。
        draft0 = await _pending_draft(sess) if sess is not None else core.draft_default()
        # `req.current` 是 CurrentConfig（pydantic 对象），**不是 dict** —— 以前这里判
        # `isinstance(req.current, dict)`，那条永远不成立，于是客户在这一屏勾的块、改的时段、
        # 挑的勿扰全被丢掉（12-11 末屏念不出「检测区域」就是这一处）。取法与 apply 那一路同一个。
        cur0 = req.current.model_dump() if req.current is not None else None
        if isinstance(cur0, dict):
            draft0 = core.merge_draft(draft0, cur0, req.message, force_counts=True)
        kind_now = (req.slot or "").strip()
        # 12-14 他这句「点了其他输入了时间，然后又说没盯对象」：② 那一拍的自定义时间
        # 是客户在这格给的答案，不是新需求句 —— 在这里用同一把尺子（core.windows_from_text，
        # 判据同 clarify_time）并进草稿，不再送回 understand 重抽（新句子没对象，
        # 会被对象闸拦下，刚输入的钟点跟着丢）。
        _msg = str(req.message or "").strip()
        if kind_now == "when" and _msg and _msg not in ("确定", "确认"):
            _answered = False
            if any(w in _msg for w in ("全天", "不限", "不用限")):
                draft0 = dict(draft0, time_ranges=[], time_said=True)
                _answered = True
            else:
                _ws = core.windows_from_text(_msg)
                if _ws:
                    draft0 = dict(draft0, time_ranges=_ws, time_said=True)
                    _answered = True
            _ds = core.days_from_text(_msg)
            if _ds:
                draft0 = dict(draft0, days=_ds)
                _answered = True
            if not _answered:
                # 「下班以后」这种抽不出钟点的说法：这一拍**不算答过**，退回原问
                # （以前直接 mark_confirmed 会把默认全天悄悄定掉，客户说的时间丢了）
                kind_now = ""
        if kind_now in core.CONFIRM_KINDS:
            draft0 = core.mark_confirmed(draft0, kind_now)
        # 置位结果必须落库，否则下一轮 `_pending_draft` 又读回旧草稿、
        # 刚确认那一类会"复活"（12-11 端到端实测：确认 when 之后 object 又回到未确认里）。
        # 这一步只写自己那一行，不动主表；任务此时是 awaiting，没有租约持有者，
        # 所以走 write_step 而不是 put（判据见 flow_store.DbStore.write_step）。
        if sess is not None and (req.slot or "").strip() in core.CONFIRM_KINDS:
            try:
                # 别名叫 _repo：这个函数在后面还 `from common import task_repo` 一次，
                # 在这里引入同名变量会让 Python 把它当局部名，那一句之前就读不到它了
                from common import flow_store, step_view
                from common import task_repo as _repo
                _old = step_view.unwrap(await _repo.step_full(sess.task_id, "clarify_time"))
                # 原来那一行的正文要留着（那句「时间没听出，先按全天」就存在它里面），只盖
                # 草稿这一格 —— 整行换掉会让下一屏的提醒少一族；套两层则谁都解不出来
                _data = dict(_old) if isinstance(_old, dict) else {}
                _data.update({"draft": draft0, "clarified": True})
                await flow_store.get_store().write_step(
                    sess.task_id, "clarify_time",
                    {"ok": True, "valuetype": "object", "data": _data})
            except Exception:  # noqa: BLE001  写不进去也不能把这一屏搞崩
                pass
        left = core.unconfirmed_slots(draft0)
        if left:
            said0 = str(draft0.get("said_text") or req.message or "")
            nxt_screen = await _slot_next_screen(sid, draft0, lang, who, start,
                                                 await _carried_result(sess), said0)
            if nxt_screen is not None:
                return nxt_screen
        # 四类都确认过了 → 走那一屏现成的提交路径（它回 pending_confirm，
        # 并把这一屏的值原样落进草稿，一次模型都不打）
        # said_text 要跟着过一遍 outward_config（对客形状没这格）——末屏的阈值补念
        # 与 ✓ 回执都拿它过尺子（12-14 他这句「到最后一屏数值又丢了」）
        _out0 = core.outward_config(draft0)
        _out0["said_text"] = draft0.get("said_text") or ""
        return await _apply_screen(sid, _out0, req.message,
                                   start, lang) or _reset_screen(sess, start, lang)

    if req.action == "apply":
        # 需补充那一屏「选完三格再一次提交」那颗「确认」：答案就是带过来的那份配置，
        # 不再给模型重抽的机会（判据见 :func:`_apply_screen`）。
        _cur2 = req.current.model_dump() if req.current is not None else None
        if isinstance(_cur2, dict) and not _cur2.get("said_text"):
            # 客户原句从挂起草稿带进提交那一份（12-14「最后一屏数值又丢了」：
            # 阈值补念与 ✓ 回执都按那句过尺子，界面回传的 current 里没有它）
            _pd = await _pending_draft(sess) if sess is not None else None
            if isinstance(_pd, dict) and _pd.get("said_text"):
                _cur2["said_text"] = _pd["said_text"]
        applied = await _apply_screen(sid, _cur2, req.message, start, lang)
        if applied is None:
            # 带过来的那份一个关注都没有（① 那一格按住不落选时，界面这份就是空的；
            # 12-12 定案：没碰过的格子保持未选，不许把接口抽到的写法当客户已勾选）。
            # 这颗按钮的语义是「按屏上这份提交」，不是「重说一条需求」：让它继续往下走，
            # 那句写死的「就按这三条设」就要交给模型解释 —— 12-13 走查四轮里两轮判成
            # 指代不清回「不支持」，而那一屏一个按钮都没有。现在当场回**事件那一问**，
            # 一次模型都不打，也不替客户补勾（判据见 :func:`_apply_ask_screen`）。
            base0 = await _pending_draft(sess) if sess is not None else None
            return await _apply_ask_screen(
                sid, base0 if isinstance(base0, dict) else core.draft_default(), start, lang)
        return applied
    is_confirm = req.action == "confirm" or core.is_confirm_word(req.message)
    if str(req.message or "").strip() == core.RISK_COUNT_OFF:
        # ⚠️ 数量那一族那颗出路按钮：摘阈值是**改这一份**，不是重说一条需求，
        # 所以和撤销那一类一样在登记任务之前接住（判据见 :func:`_count_off_screen`）。
        base = (req.current.model_dump() if req.current is not None
                else await _pending_draft(sess) if sess is not None
                else core.draft_default())
        return await _count_off_screen(sid, base, start, lang)
    if str(req.message or "").strip() in core.EDIT_ASKS:
        # 「这不是你要的？改哪儿」那一排点下来的一条：和摘阈值同一类 —— 改的是眼前这一份，
        # 不是重说一条需求，所以在登记任务之前接住（判据见 :func:`_edit_ask_screen`）。
        base = (req.current.model_dump() if req.current is not None
                else await _pending_draft(sess) if sess is not None
                else core.draft_default())
        asked = await _edit_ask_screen(sid, base, str(req.message or "").strip(), start, lang)
        if asked is not None:
            return asked
    if is_confirm and sess is not None and not resume:
        # 这一句是「确认」而会话已经没有挂起行 = 上一轮已经保存过了
        again = await _resaved_screen(sess, sid, start, lang)
        if again is not None:
            return again
    decision = req.message if resume else None
    if resume and is_confirm:
        decision = "确认"

    # A3：语音转写留下的外壳（「按住说「…」」那类）在进流程前剥掉，整轮看到的是同一句。
    # 原句仍留在 ``req.message`` 里 —— 提示语与语料记录读过的是客户实际打出来的那串，
    # 不在这刀里悄悄换掉（哪些尺子拿它判过，今天的行为一字不变）。
    _said = core.voice_residue(req.message)[0]
    ctx: dict[str, Any] = {"text": _said, "lang": lang}
    if _carry_draft:
        # 上一句说到一半的那条规则，作为这一句的起点带进流程（判据见上面抄草稿那处）
        ctx["draft"] = core.merge_draft(core.draft_default(), _carry_draft, force_counts=True)
    # 轮次上限（ALARM_TURNS_MAX）数的是「这个会话说过几句」，不是这一次运行里问了几问 ——
    # 一次运行本来就只问一问，堆到第四第五句还说不清的才是跨轮次的事。这一句还没建行，
    # 所以 +1 算作本轮。新会话第一句 = 第 1 轮。
    ctx["turn"] = await task_repo.count_session_turns(sid, _CONFIG_FLOW, tenant_id=who) + 1
    # 「做不到」那一屏画出去的那排出路，客户常常隔一句才点，而那一轮是失败出口、没有草稿可留：
    # 名单要从上一行的步骤正文里捞回来，不然第二轮点的那条会被当成**新增**规则并排存着
    # （12-08 台上那条三步序列照出来的就是这个）。只带这一格，别的草稿一概不复活。
    if not resume and req.current is None:
        carried = await task_repo.last_offered(sid, _CONFIG_FLOW, tenant_id=who)
        if carried:
            ctx["draft"] = dict(core.draft_default(), offered=carried)
    # 挂在确认屏上收到的一句「既不是确认也不是驳回」= 用户在改规则，不是在按确认按钮。
    # 以前这一句原样递进 ``confirm_save`` 当 decision，那一步只认得出「是不是驳回」，于是
    # 存下的是 ``clarify_time`` 缓存里那份**改动前**的草稿，回给调用方却是 ``saved`` ——
    # 实测四句（「把时间段改成全天」「再加上宠物出现的提醒」「先不保存」「确认」）全 saved=True。
    # 现在这句话当成**新一轮需求**重跑：带上一份草稿进 ``understand`` 做增量抽取，问完该问的
    # 再回到确认屏。旧那条挂起行同时取消 —— 留着它，之后一次点击就会把过期草稿存回去。
    # `action=restate`：逐格那一屏上客户**打了一句**（不是点候选）。这一句必须当新需求重跑，
    # 否则它会被当成那一问的答案 —— 12-11 实测：在②打「晚上9点到早上7点」，回包 time_ranges
    # 还是空的，原问再问一遍（understand 命中缓存不重跑，那句话里的钟点根本没被解析过）。
    restate = resume and req.action == "restate"
    amend = restate or (resume and not is_confirm and not core.is_reject_word(req.message)
                        and await _amendable_screen(sess))
    # 会话内的记账格（哪几类点过、族名单、原话）：amend 那一段填它，下面重建起点时搬回去。
    # 先给空表 —— 不 amend 的常态请求也要过那一段，没这一行就是 UnboundLocalError（12-11 台上 500）
    _book: dict = {}
    _book_vals: dict = {}
    if amend:
        ctx["draft"] = await _pending_draft(sess)
        # 下面 `req.current` 那一段会把起点**从 draft_default() 重建**（界面那份就是这句话的起点），
        # 那一步会把会话里记的「哪几类客户点过」丢掉 —— 于是打一句「晚上9点到早上7点」改时间，
        # 连没改过的 ① 也退回未确认（12-11 测线照出来的）。这几格是内部记账，不是配置值，
        # 重建之后原样搬回去。
        _book = {k: ctx["draft"][k] for k in (core.CONFIRMED, "misread_hits", "misread_labels",
                                              "said_text")
                 if isinstance(ctx.get("draft"), dict) and ctx["draft"].get(k)}
        # 抄一份**这一轮之前**的值：新一轮结果回来以后，按值决定哪几条确认还留着
        _book_vals = {k: core.slot_value_text(ctx["draft"], k, "cn")
                      for k in core.CONFIRM_KINDS}
        await task_repo.request_cancel(sess.task_id)
        resume = False
        decision = None
    # 界面上当前那份配置带过来了，它就是这句话的起点 —— 比会话里那份更贴近用户眼前看到的
    # （客户可能在手机上手动改过区域、勾过事件，那些从没提交过接口，会话里自然也没有）。
    # 只覆盖「这一句没提到的部分照它来」，合并规则仍是 merge_draft：事件追加、标量覆盖、
    # regions 没在这句里被说动就原样留着。
    dups: list[str] = []
    # 「第2个画面有人就提醒」这种说法里，画面序号那一层我方还没接上（格序等宏视定）。
    # 以前那半句被静默丢掉、只落下「人员出现」，客户以为按画面配好了 —— 现在当场说出来。
    if req.current is not None:
        cur = req.current.model_dump()
        # 重名的块在这份入参里还是两块，进草稿就会被按名并成一块 —— 要提醒只能在这一层数
        # （判据与那句怎么说见 :func:`common.alarm_core.dup_block_note`）。
        dups = core.duplicate_region_names(cur.get("regions"))
        ctx["draft"] = {**_book, **core.merge_draft(core.draft_default(), {
            "scene": cur.get("scene"),
            "focus_events": cur.get("focus_events") or [],
            "mute_events": cur.get("mute_events") or [],
            "mute_abstract": bool(cur.get("mute_abstract")),
            "time_range": cur.get("time_range"),
            "time_ranges": cur.get("time_ranges") or [],
            # 尺寸与布局只用来算格，不进对客 config、不进提示词（见 alarm_core.bind_panel）
            "image_size": cur.get("image_size") or [],
            "region": cur.get("region"),
            "regions": cur.get("regions") or [],
        }, force_counts=True)}

    # 续跑那一轮（客户答完追问、或直接点「确认」）引擎读的是库里那份步骤缓存，
    # ``ctx["draft"]`` 传不进去 —— 于是**界面上刚点好的那几块**（区域标签、勾选的块）
    # 在确认那一下被缓存里那份没块的旧草稿顶掉（12-09 实测：两块亮着点确认，回包 regions 空）。
    # 这一格是那条通道：``understand`` 缓存放进 ctx 之后再并一次，规则绑定以眼前这份为准，
    # 这一句真说过的东西照旧由抽取那一步决定。
    if req.current is not None:
    # 续跑那一轮 ``ctx`` 本身传不进 worker（``run_flow`` 只 requeue 那条任务行），
    # 所以这一格由 ``flow_runner`` 并进任务行的 input —— 新会话和续跑两条路都要接上，
    # 少一条就是「客户点了两块、点确认又没了」。
        ctx["interface"] = ctx["draft"]

    try:
        result = await run_flow(
            _CONFIG_FLOW, ctx, key,
            resume=resume, decision=decision,
            wait_secs=req.wait_secs, session_id=sid, tenant_id=who,
        )
    except FlowTimeout as e:
        return await _ok({
            "session_id": sid, "status": "running", "task_id": e.task_id,
            "reply": core.ui_text("running", "cn"),
            "config": core.outward_config(ctx.get("draft") or core.draft_default()),
            "clarify": None, "confirm_text": None,
            "lang": lang or "cn",
            "elapsed_ms": int((time.time() - start) * 1000),
        }, lang)
    except RuntimeError as e:
        # 码搬到顶层信封那一格（原来在 data.code）：一次返回只有一处给「这次算哪类」，
        # 客户端不用同时读两格、也不用猜两者不一致时信谁。业务结论（不支持、没听清）
        # 和系统故障（超时、图拿不到）现在都有码了，判据一句：``code`` 是 SUCCESS 就按
        # ``status`` 走对话，不是就按 ``code`` 兜底、这一轮没有规则。
        #
        # ``ok`` 还是 true：这句需求我们做不到、或这次调用坏了，HTTP 层都正常给了结论，
        # 「调用坏没坏」由 ``code`` 说，不再靠 ``ok`` 猜；``error`` 留 null 是因为它是
        # 排障用的句子，这里给人看的那句在 ``data.reply``。
        code, reply = ec.split(_strip_engine_prefix(str(e)))
        # 失败带出来的那几步正文（FlowFailed.ctx）：近似说法就在 understand 那一步的
        # 失败信封里，不在 ``reply`` 那句话里 —— 让对方切中文句子等于把我们的一句文案
        # 变成他们的解析负担。
        alts = _alternatives(getattr(e, "ctx", None) or {}, lang)
        # 做不到那一屏也要有一排可点（12-10 他定的模型）：有近似说法时那一排就是 ``alternatives``，
        # 一条都给不出时才用「改哪儿」三条兜 —— 两排并存就成了同一件事两个出处。
        uns_opts = core.turn_options(ctx.get("draft") or core.draft_default(), req.message)
        uns_ask = None if (alts or {}).get("options") else {
            "question": _turn_question(ctx.get("draft"), req.message),
            "options": uns_opts,
            "options_display": _options_display(uns_opts, lang)}
        env = await _ok({
            "session_id": sid, "status": "unsupported",
            "reply": reply,
            # 「这句做不到」不该顺手把确认屏上那份草稿抹平：改规则那一轮失败时回的还是
            # 刚才待确认的配置，调用方屏幕上显示的和库里能接着确认的是同一份。
            "config": core.outward_config(ctx.get("draft") or core.draft_default()),
            "clarify": uns_ask, "confirm_text": None,
            "lang": lang or "cn",
            "elapsed_ms": int((time.time() - start) * 1000),
            **({"alternatives": alts} if alts else {}),
        }, lang)
        # 摘不出码 = 有条步骤忘了按码表归类（配置流程四条 fail 今天都带码）。兜给
        # PROVIDER_ERROR 而不是留 null：宏视那边「看服务状态、恢复后重推」的动作对这类
        # 内部故障同样成立，而 null 是一个没法进 switch 的值。
        env["code"] = code or ec.PROVIDER_ERROR
        try:
            # 这一行是终态行：按 biz_key 找回来落一份，客户答「不用」时原样回看
            # （判据见 :func:`common.task_repo.save_screen`）
            _row = await task_repo.get_by_biz_key(_CONFIG_FLOW, key)
            if _row is not None:
                await task_repo.save_screen(_row.task_id, env)
        except Exception as e:  # noqa: BLE001  同上：存不住只让「回上一屏」退化成现拼
            print(f"[intent] 做不到那一屏没存住: {e}", flush=True)
        return env

    if (result.get("understand") or {}).get("resend_last"):
        # 客户答「继续这条」：这一屏原样再发一次（草稿一字未动、一次模型都不打）——
        # 宏视那句"提醒用户确认上一轮的事件内容"要的就是这个，不是另造一句新的
        # 上一屏那份草稿由步骤带回来（`resend_last` 那格里的 draft）—— 本轮的 ctx["draft"]
        # 是**这一句**起点的草稿，不是客户要看回去的那一份（12-12 三轮端到端实测：
        # 读错来源时屏上只剩一句"这条还留着"，要确认的那条和那颗按钮都不见了）
        back = (result.get("understand") or {}).get("draft")
        if not isinstance(back, dict) or not back:
            back = prev_payload.get("config") if isinstance(prev_payload.get("config"), dict) else None
            back = core.merge_draft(core.draft_default(), back or {}, force_counts=True) if back else None
        if not back:
            back = ctx.get("draft") if isinstance(ctx.get("draft"), dict) else core.draft_default()
        # 客户答「不用」= 回到**刚才那一屏**：那一屏的报文存在它自己那一行上（判据见
        # :func:`common.task_repo.save_screen`），这里原样取回，只换会话号与耗时 ——
        # 现算重画那条路试过，同一问在不同草稿下会拼出另一句（「先按「」列进这条」那种空字）
        from common import task_repo as _trepo
        _prev = await _trepo.previous_by_session(
            sid, _CONFIG_FLOW, tenant_id=who,
            not_task_id=getattr(sess, "task_id", None)) if sess is not None else None
        replay = dict(getattr(_prev, "result", None) or {}) if _prev is not None else {}
        # 存的是整个信封（屏幕在 ``data`` 那一层），所以这里也按信封回放
        body = replay.get("data") if isinstance(replay.get("data"), dict) else replay
        if body.get("status") in ("clarify", "pending_confirm", "unsupported", "saved"):
            body["session_id"] = sid
            body["elapsed_ms"] = int((time.time() - start) * 1000)
            body.setdefault("lang", lang or "cn")
            return replay if body is not replay else await _ok(body, lang)
        return await _ok({
            "session_id": sid, "status": "pending_confirm",
            "reply": core.ui_text("next_turn_kept", "cn"),
            "config": core.outward_config(back),
            "confirm_text": core.confirm_text(back, lang),
            "elapsed_ms": int((time.time() - start) * 1000), "lang": lang or "cn"}, lang)

    if (result.get("understand") or {}).get("reset"):
        # 模型判出这句是「放弃这次对话」（外语句子中文尺子量不出来）：按同一屏回，
        # 别把刚才没谈拢的半截留在会话里——这一条花了一次调用，但不会再判成不支持
        return await _reset_screen(sess, start, lang, also_cancel=result.get("_fid") or "",
                                   dropped=str((result.get("understand") or {})
                                               .get("unconfirmed_label") or ""))

    if restate and _book.get(core.CONFIRMED):
        # `ctx` 传不进 worker（见上面那段注释），所以确认名单在**新一轮结果回来之后**贴回去：
        # 值没换的那几类留着已确认，换了的作废。不贴的话打一句时间就把 ① 也退回未确认，
        # 屏从「② 生效时间」掉回「① 还差 4 项」（12-11 台上照到的就是这个）
        _p0 = None
        for _step in ("understand", "clarify_scope", "clarify_time"):
            _one = result.get(_step)
            if isinstance(_one, dict) and isinstance(_one.get("draft"), dict):
                _one["draft"] = core.recheck_confirmed_vals(_book[core.CONFIRMED],
                                                            _book_vals, _one["draft"])
                _p0 = _one["draft"]
        # 只贴回包不够：下一句「确定」读的是**这一轮那条任务行**里的草稿，没写进去
        # 就又退回未确认（12-11 复现：打字改时间后点确定，① 又跑回未确认）。
        # 写法和 :func:`_slot_next_screen` 那条一致 —— 挂起的任务没有租约持有者，走 write_step
        _fid = str(result.get("_fid") or "")
        if _fid and isinstance(_p0, dict):
            try:
                from common import flow_store
                await flow_store.get_store().write_step(
                    _fid, "clarify_time",
                    {"ok": True, "valuetype": "object",
                     "data": {"draft": _p0, "clarified": True}})
            except Exception:  # noqa: BLE001  写不进去也不能把这一屏搞崩
                pass

    elapsed = int((time.time() - start) * 1000)
    if result.get("_suspended"):
        step_name = result.get("_suspend_step")
        reason = result.get("_suspend_reason") or ""
        if step_name != "confirm_save":
            # 两处澄清（歧义、时间）都是「问一句、等一句回答」，报文形状同一份：
            # 按步骤名挑的话，加一类追问就要在这里多补一个 elif，前端也得多认一个名字。
            # 草稿取最后一步算出来的那份 —— 歧义那一问的点选/回答已经改过它了。
            draft = ((result.get("clarify_time") or {}).get("draft")
                     or (result.get("clarify_scope") or {}).get("draft")
                     or (result.get("understand") or {}).get("draft")
                     or core.draft_default())
            cond = _conditional_options(result, draft, lang)
            asked = result.get("_suspend_options") or []
            # 「换成哪种说法」那一问（ASK_LABEL）的候选**就是**这排出路（12-10 他定的：
            # 我方起的取值要先让他点头）。上面那段注释说"降级写法另走顶层 alternatives"
            # 讲的是时段/区域那一问 —— 那一排摆的是「全天」「门口」，把「人员出现」混进去
            # 才会出现两个意思并排。事件那一问里两者本来就是同一份字，顶层再挂一遍
            # 就是同一事实两个出处，早晚对不上。
            if cond:
                rest = [x for x in (cond.get("options") or []) if x not in asked]
                cond = ({**cond, "options": rest} if rest else None)
            elif (ga := _guided_alternatives(result, lang, req.message)):
                rest = [x for x in (ga.get("options") or []) if x not in asked]
                cond = ({**ga, "options": rest} if rest else None)
            cond = _drop_settled(cond, draft)
            # 逐格那一档下，这一屏的句子与候选**由游标定**（与点「确定」那条路同一处，
            # 见 :func:`core.slot_prompt`）。新一轮里流程自己可能又问了别格 —— 于是出现
            # 「问的是事件、格子画的是生效时间」这种自相矛盾（12-11 台上照到的）
            _left0 = core.unconfirmed_slots(draft) if core.slot_flow_on() else []
            if _left0:
                _cls0 = _left0[0]
                _said0 = str(draft.get("said_text") or req.message or "")
                # 12-14 他这句「所有没对象的回复都成了统一模板」：对象闸那一步带下来的
                # 问句已经接了模型解释（段2 UR→段1 subject_note→模板，判据见 steps 对象闸）。
                # 游标重建是为防「问的是别格」（12-11），**类别对上了就复用步骤原文**，
                # 别再拿固定模板把那句解释盖掉（同一事实两个出处）。
                _step_reason = str(result.get("_suspend_reason") or "")
                if _cls0 == "object" and step_name == "understand" and _step_reason.strip():
                    reason, asked = _step_reason, (result.get("_suspend_options") or asked)
                else:
                    reason, asked = core.slot_prompt(_cls0, lang, draft, _said0)
                result["_suspend_asked"] = core.SLOT_QUESTION.get(_cls0, "")
            # 话术重写（默认关）：这一屏那一句按示例表重写，顺带让它判该挂哪几族风险话。
            # 只在这屏确实是四类之一时参与；三道闸不过就回原句（见 common/alarm_say.py）
            _cls = core.CLASS_OF_QUESTION.get(str(result.get("_suspend_asked") or ""), "")
            if _cls in ("object", "when"):
                _f1 = _say_facts(draft, req.message, asked, _cls)
                reason, judged, watch = await _say(
                    "ask_time" if _cls == "when" else "confirm_filled", _f1, reason, lang, who)
                asked = _drop_unwatchable(asked, watch, _f1["value"])
                reason, asked = _apply_watch(reason, asked, watch, _f1["value"], lang)
                if judged is not None:
                    draft = dict(draft, misread_hits=judged)
            payload = {
                "status": "clarify", "reply": reason,
                "config": core.outward_config(draft),
                # 后台不再编排「第几问 / 共几问」——12-11 他定的模型：**草稿就是状态**。
                # 只回一句「还没定的是哪些」，从草稿现算、不存任何游标记账；
                # 前端每类一个组件，自己决定显示什么、怎么合值。
                "unconfirmed": _unconfirmed(draft),
                "settled": _settled(draft),
                "clarify": {"question": reason,
                            "options": asked,
                            "options_display": _options_display(asked, lang)},
                "confirm_text": None,
                # 三格每一屏都出，第⑤格也就得每一屏都带上（否则客户在追问那一屏看不到那个数，
                # 答完话它才冒出来）
                "count_slot": core.count_slot(draft, req.message),
                "lang": lang or "cn",
                **({"display": _display(draft, lang)} if _display(draft, lang) else {}),
                # 这一屏那一排选项属于当前这个问题；只有**没并进那一排**的出路才另走顶层 alternatives
                **({"alternatives": cond} if cond and cond.get("options") else {}),
                # 逐格确认那一档：转写留痕那句不在这里念（判据见 _note 的 slot_screen）
                # `reason` 传进去：追问那句已经报过这条写法时，note 不再重复同一件事
                **_note(result, lang, dups, draft, req.message,
                       slot_screen=core.slot_flow_on(), announced=reason),
            }
            # 问话的两版由挂起那一步一起带下来（同一张表算的两版，不是回炉翻的）
            disp = str(result.get("_suspend_reason_display") or "")
            if disp and core.wants_display(lang):
                payload["reply_display"] = disp
                payload["clarify"]["question_display"] = disp
        else:  # confirm_save
            cfg = (result.get("clarify_time") or {}).get("draft") or core.draft_default()
            # 确认屏给客户看的那一份，与 confirm_save 存下去的那一份要同一把尺子。
            # 读的是这一次调用自己那份 ctx —— 流程结果里只有步骤输出，input 那几格不在里面。
            if isinstance(ctx.get("interface"), dict):
                cfg = core.merge_interface(cfg, ctx["interface"])
            # 只有**逐格确认那一档**（开关开着）才把这一屏收成「改哪儿」三条（12-11 他这两句：
            # 「这个明火出现，是个什么鬼？」与「末屏只留改哪儿那几条」）——那一档的过程屏
            # 每格都带自己那句提醒，出路写法已经跟着①那一格给了。
            # 开关关着那一档（线上现在跑的）没有过程屏，出路撤掉就是彻底看不见，形状一字不改。
            slot_mode = core.slot_flow_on()
            if slot_mode and core.unconfirmed_slots(cfg):
                # A 案（12-11 他这句：「按A做」）：还有没确认的类就不发待确认 ——
                # 那种屏角标写着「待确认」、底下还画着格子，等于替客户把「每类都过他眼」跳过去。
                # 改问下一类，与点「确定」那条路同一处写法（见 :func:`_slot_next_screen`）。
                nxt_screen = await _slot_next_screen(
                    sid, cfg, lang, who, start, result,
                    str(cfg.get("said_text") or req.message or ""))
                if nxt_screen is not None:
                    return nxt_screen
            cond = _conditional_options(result, cfg, lang) if not slot_mode else None
            # ⚠️ 那几族的出路并进**同一格** ``clarify.options``（前端与宏视 App 都只认这一处）：
            # 值就是那条写法本身，点下去由 ``offered`` 认成换说法而不是加一条。
            cond = _drop_settled(cond, cfg) if cond else None
            cond_opts = list((cond or {}).get("options") or [])
            way_opts = core.turn_options(cfg, req.message, only_edits=slot_mode) if slot_mode \
                else list(dict.fromkeys([*cond_opts, *core.turn_options(cfg, req.message)]))
            payload = {
                "status": "pending_confirm",
                "reply": core.say_pending(cfg, "cn"),
                "config": core.outward_config(cfg),
                # 推断类那句：确认屏没有别的问题要问，可点的降级写法就进同一格 clarify.options
                "clarify": ({"question": _turn_question(cfg, req.message,
                                                        downgrade=bool(cond_opts),
                                                        only_edits=slot_mode),
                             "options": way_opts,
                             "options_display": _options_display(way_opts, lang)}
                            if way_opts else None),
                "confirm_text": core.confirm_text(cfg, "cn"),
                # 第⑤格「数量阈值」（12-10 他定的交付方式：聚集这类走这一格，不走追问）。
                # 只在涉及数量时给：不涉及就整格不给，客户不该每句多看一格与他说的话无关的东西。
                "count_slot": core.count_slot(cfg, req.message),
                # 确认屏也带缺项：空表 = 四类都定了，页面就只画最终确认那一屏
                "unconfirmed": _unconfirmed(cfg),
                "lang": lang or "cn",
                **({"display": _display(cfg, lang)} if _display(cfg, lang) else {}),
                # 开关开着那一档不再给「换成这些说法试试」那一排（判据同上面 `way_opts`）；
                # 关着那一档照旧 —— 那一档没有过程屏，撤了就没地方换写法
                **({"alternatives": ga} if (not slot_mode
                                            and (ga := _guided_alternatives(result, lang,
                                                                           req.message))) else {}),
                **_note(result, lang, dups, cfg, req.message, confirm_bubble=True),
            }
            _disps(payload, lang,
                   reply=core.say_pending(cfg, lang),
                   confirm_text=core.confirm_text(cfg, lang))
        _env = await _ok({
            "session_id": sid, "task_id": result.get("_fid"),
            "elapsed_ms": elapsed, **payload,
        }, lang)
        try:
            # 存在这一行上，客户答「不用」时原样回看（判据见 task_repo.save_screen）
            await task_repo.save_screen(str(result.get("_fid") or ""), _env)
        except Exception as e:  # noqa: BLE001  存不上也不能把这一屏搞崩，但要吭一声
            print(f"[intent] 这一屏没存住（答「不用」会回不去）: {e}", flush=True)
        return _env

    final = result.get("confirm_save") or {}
    if final.get("saved"):
        # 对话这一路存下来的那一条，也进 H5 那颗按钮写的同一张表（见 common/alarm_rules）：
        # 两个入口做的是同一件事，规则账只有一个出处，后台/门户按一家查「存了哪几条」才查得全。
        # 写不上不影响这一屏 —— 步骤正文里已经存了一份，这一行是那份的账外账。
        try:
            await alarm_rules.save(
                final.get("config") or {}, session_id=sid, tenant_id=who,
                task_id=str(result.get("_fid") or ""), source="dialog", lang=lang or "")
        except Exception as e:  # noqa: BLE001  回包已经要说「已保存」，不能在这一格把请求搞崩
            print(f"[intent] 规则账没记上（步骤正文里那份照旧）: {e}", flush=True)
    saved_opts = core.turn_options(final.get("config") or core.draft_default(), req.message)
    payload = {
        "session_id": sid, "task_id": result.get("_fid"), "status": "saved",
        "reply": core.ui_text("saved", "cn"),
        "config": core.outward_config(final.get("config")),
        # 存完这一屏也给一排（12-10 他定的模型：每轮都得有得点）。客户下一句多半是「再改一条」，
        # 没有可点的就只能打字；这一格从「永远 null」变成「带三条」，是对客形状的一处新增（不改语义）。
        "clarify": ({"question": _turn_question(final.get("config"), req.message),
                     "options": saved_opts,
                     "options_display": _options_display(saved_opts, lang)}
                    if saved_opts else None),
        # 只有最终保存这一屏给：``{label, mapped, base}`` 三条一组，宏视按 ``mapped`` 对接自己的事件表
        **({"mapping": final["mapping"]} if final.get("mapping") else {}),
        # 步骤正文存的就是中文底稿（12-03 起），这一格原样回
        "confirm_text": final.get("confirm_text"),
        # 存完这一屏同样带上第⑤格：客户要改的是「刚才那个数」，不该重新打一句
        "count_slot": core.count_slot(final.get("config") or core.draft_default(),
                                      req.message),
        "lang": lang or "cn",
        **({"display": _display(final.get("config"), lang)}
           if _display(final.get("config"), lang) else {}),
        **_note(result, lang, dups, final.get("config"), req.message),
        "elapsed_ms": elapsed,
    }
    # 这一屏读的那一版从同一份 config 现算 —— 同一套查表，不重跑任何一步、一次模型都不打
    _disps(payload, lang, reply=core.ui_text("saved", lang),
           confirm_text=core.confirm_text(final["config"], lang)
           if final.get("config") else "")
    return await _ok(payload, lang)


async def _note_corpus(request: Request, req: IntentRequest, out: dict) -> None:
    """``source=hstest`` 的每一次提问记一行；记不上也不许把这一句的回包带坏。

    钥匙那两格（前缀、用途）从**鉴权结果**读，不看请求体 —— 谁说的必须由凭证说了算，
    否则导出的表里"张三说的"可以是任何人填的。
    """
    if not test_corpus.wanted(req.source):
        return
    try:
        import json as _json

        data = (out or {}).get("data") or {}
        rec = getattr(request.state, "tenant", None) or {}
        cfg = data.get("config")
        await test_corpus.record(
            tenant_id=tenant_id_of(request),
            key_hint=rec.get("key_hint") or "",
            key_label=rec.get("key_label") or "",
            tester=req.tester,
            session_id=data.get("session_id") or "",
            task_id=data.get("task_id") or "",
            said=req.message,
            status=data.get("status") or "",
            code=data.get("code") or "",
            reply=data.get("reply") or "",
            config_json=_json.dumps(cfg, ensure_ascii=False) if cfg else "",
            lang=req.lang or "",
            elapsed_ms=data.get("elapsed_ms") or 0,
        )
    except Exception:  # noqa: BLE001
        # 记不上是"少一行账"，不是"这句需求没做成"：接口照常回，异常不许冒到客户屏上
        pass
