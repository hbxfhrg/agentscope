"""AI 值守 - 设备报警识别接口（报警处理链路入口，文档 5.4）。

架构：接口调流程 —— 收到告警先**登记任务**（flow_tasks），由 worker 池跑
alarm_recognize，接口按需要「等结果」或「立即回执 + 回调」。
看板（/api/flow/stream?type=alarm_recognize）订阅的是同一份任务状态。

为什么默认不再同步等到底：一张报警图的视觉模型 + 规则匹配动辄十几秒，
宏视侧 HTTP 超时会重推，重推又起一次模型调用。现在用 event_id 做幂等键，
重复推送只会命中同一条任务。

错误码（文档 5.4.4.5 的七类异常，码表见 :mod:`common.error_codes`）：失败信封多带一格
``code``，``error`` 只留可读原因 —— 宏视按码分支，不能靠读中文句子。

用量（11-18 加，宏视要按条对账）：结果那三个出口各带一格 ``usage``，是这一次任务真烧掉的
token 四格（取自 ``flow_tasks.usage_*``，含重投与回灌的每一遍）；``result.model`` 给
实际跑的那一档型号。同步失败那条也带账，受理回执与「等待超时转异步」那两份不带 —— 前者钱
已花，后者还没花。
"""
import json
import time
from typing import Any, Optional

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field, field_validator, model_validator
from pydantic_core import PydanticCustomError

from common import alarm_core as core
from common import error_codes as ec
from common import node_runtime as nr
from common import outward, runtime, settings, task_db, task_repo
from common.flow_runner import FlowFailed, FlowTimeout, run_flow
from common.result import billed

from ._auth import require_feature, tenant_id_of, tenant_of
from . import _rate as rate

router = APIRouter()

_RECOGNIZE_FLOW = "alarm_recognize"


class TimeRange(BaseModel):
    """标准时间结构（start > end 表示跨天，如 22:00~08:00）。

    宏视若把我们返回里那格 ``cross_day`` 原样回传，这里按多余键忽略：它是 start/end 的
    派生值，判定只认钟点，写错也不会把窗读反，所以不校验、不采信、也不回写。
    """
    start: str = "00:00"
    end: str = "23:59"

    @field_validator("start", "end")
    @classmethod
    def _clock_with_two_digit_hour(cls, v: str, info):
        """把钟点收成两位小时的 ``HH:MM``，收不成的登记前就拒。

        判定和文案都按字符串比大小，少一个前导 0 不是难看而是**判反**：``8:00~18:00`` 被读成
        跨天窗（凌晨和深夜都算窗内），``22:00~8:00`` 被读成不跨天（凌晨算窗外、夜窗少一半）。
        写法唯一（补零、两位分钟、0-23/0-59）由 :func:`common.alarm_core.norm_tr` 一处定义，
        这里只是把它借过来用，配置保存那一路吃的是同一把尺子。
        """
        # 借 norm_tr 而不是再写一份正则：另一份正则早晚会和这一把尺子漂开。
        # **起点与终点分开量**：`24:00` 只准当终点（12-10 为「22点到24点」在 norm_tr 里开的口子）。
        # 以前两端用同一个探针，于是出口能回 24:00、界面把回包原样带回来就 400，
        # 屏上写成「不支持 / CALL_FAILED」（12-11 台上照到的这一处）
        field = getattr(info, "field_name", "start")
        probe = {"start": v, "end": "00:00"} if field == "start" else {"start": "00:00", "end": v}
        norm = core.norm_tr(probe)
        if norm is None:
            # 模板里只能填 ctx 给的名字，写 {value!r} 不会被替换（客户端会看到花括号本身）
            raise PydanticCustomError(
                "clock_format",
                "时间要 24 小时制的 HH:MM（如 22:00、08:00），两位小时、两位分钟；"
                "实为 {value}。跨天就写 start>end，例如 22:00~08:00",
                {"value": repr(v)})
        return norm[field]


class FrameLayout(BaseModel):
    """双目/多目拼接图的画面布局。**11-23 起这一格不再参与处理**：整张图按一张算一次，不切。

    留着这个模型而不是删掉字段，是因为宏视那边的调用代码已经在传；删字段等于让他们线上
    报 422。今天的行为是：收下来、原样存进任务行、不影响识别，也不再校验 rows×cols 上限。
    """
    rows: int = Field(default=1, ge=1, description="竖向几等分（今天起只回显，不切图）")
    cols: int = Field(default=1, ge=1, description="横向几等分（今天起只回显，不切图）")


class Region(BaseModel):
    """一块值守区域的几何范围。"""
    name: Optional[str] = Field(default=None, max_length=core.REGION_NAME_MAX_CHARS,
                                description="区域名，回在 targets[].in_region_names 里；不传按顺序叫 区域1、区域2")
    bbox: list[float] = Field(
        min_length=4, max_length=4,
        description="范围 [x1, y1, x2, y2]。**按报警图片整张（多路画面拼接后的那一张）算，"
                    "0~1 归一化**，左上角为原点——和我方返回 targets[].bbox 用的是同一把尺子，"
                    "你们把框和区域画在同一张图上可以直接核对。只收这一种尺度。")

    @field_validator("bbox")
    @classmethod
    def _bbox_is_a_box(cls, v: list[float]):
        """坏框在登记前就拦（回 400），不等识别跑完才说。

        理由和 ``model_tier`` 那格一样：这些值都是「判得出结果、但结果是错的」那一类。
        以前只查「是不是四个数」，x1≥x2、负数、超出 1000 这几种要到 ``match_rules`` 才拒 ——
        那时整张图的视觉调用已经打完了（11-23 起一条报警一次调用，整图不拆），钱花定了。
        规整后的 0~1 框就地写回，进任务的 payload 已是可以直接比的那一份。
        """
        box = core.bbox_to_unit(v)
        if box is None:
            raise PydanticCustomError(
                "bbox_shape",
                "regions[].bbox 要的是 [x1, y1, x2, y2] 四个数、x1<x2 且 y1<y2，"
                "每个数都在 0~1（按整张图归一化，左上角为原点），实为 {value}",
                {"value": repr(v)})
        return box


class RuleCount(BaseModel):
    """一条规则的「要几个才算」：类别 + 个数 + 比较方向。

    为什么这一格必须收进对象写法（12-10 他自己指出的第 5 条）：数量阈值是**跟着写法走的**
    （``{"label":"人员出现","count":{...}}``），而 ``RuleEvent`` 以前只有 ``label``/``regions``
    —— 宏视把带阈值的配置原样推回来时，pydantic 把 ``count`` 当多余键扔掉，于是
    「至少 8 个人才报」在他们库里存着、到我们判定这一头变成「有人就报」。
    值域外**当场 400 并说清能认什么**，不静默退成「无」：``无`` 也在 ``TARGET_BASE`` 八个里，
    拿它去数目标就是数到 0 → 客户配的规则当场不命中（12-10 撤回过一次）。
    """
    base: str = Field(description="数的是哪一类目标：人、车、宠、包裹、车牌、火焰、烟雾")
    need: int = Field(gt=0, description="几个才算命中，正整数")
    mode: str = Field(default="至少", description="比较方向：至少（≥）或超过（>）")

    @field_validator("base")
    @classmethod
    def _base_is_countable(cls, v: str):
        want = [b for b in core.TARGET_BASE if b != "无"]
        if v not in want:
            raise PydanticCustomError(
                "count_base_unknown",
                "count.base 只能数这几类：{ok}（本次「{bad}」；「无」不是一类对象，"
                "拿它去数会数到 0，那条规则就永远不响）",
                {"ok": "、".join(want), "bad": v})
        return v

    @field_validator("mode")
    @classmethod
    def _mode_is_supported(cls, v: str):
        if v not in ("至少", "超过"):
            raise PydanticCustomError(
                "count_mode_unknown",
                "count.mode 只认「至少」（大于等于）和「超过」（大于）；要「正好等于」这一类"
                "目前配不了（本次「{bad}」）", {"bad": v})
        return v


class RuleEvent(BaseModel):
    """一条关注/勿扰规则，可以只挂在某几块检测区域上（宏视 11-30 在问题记录里提的「多个区域」）。

    语义必须说死，否则同一句话在不同人手里会推出不同的告警：
    ``{"label": "人员出现", "regions": ["店门口"]}`` = **这一条只在店门口那块里算命中**；
    人员出现在别处，这条规则不计中（``region_check.rule_regions`` 里会写 ``outside``）。
    不写 ``regions``（或直接给一个字符串）= 全局规则，整张图都算，行为与今天逐字一致。
    """
    label: str = Field(description="事件写法，与纯字符串那一种同一条形状闸门")
    regions: Optional[list[str]] = Field(
        default=None, max_length=core.REGION_LIMIT,
        description="这一条规则生效的检测区域名，逐字取 config.regions 里的 name；"
                    "不传或传空 = 全局")
    count: Optional[RuleCount] = Field(
        default=None,
        description="这一条的数量阈值（如「至少 8 个人才算」）。不传 = 出现即命中。"
                    "把我方返回里的那一格原样回传即可，别把它拼进 label 写法里")

    @field_validator("regions")
    @classmethod
    def _region_names_are_text(cls, v: Optional[list[str]]):
        if v is None:
            return None
        out: list[str] = []
        for one in v:
            name = str(one or "").strip()
            if not name:
                raise PydanticCustomError(
                    "rule_region_blank",
                    "regions 里不能有空的块名（要么写 config.regions 里那个名字，要么整格不传）",
                    {})
            if name not in out:
                out.append(name)
        return out


def _kind_name(v: Any) -> str:
    """给报错用的人话类型名：对客报文里不该出现 ``str`` / ``dict`` 这种框架词。"""
    return {"str": "文本", "dict": "对象", "list": "数组", "int": "数字",
            "float": "数字", "bool": "布尔值", "NoneType": "空"}.get(type(v).__name__,
                                                                    type(v).__name__)


def _rules_with_shape(raw: list, field: str) -> list:
    """规则列表的统一清洗：写法归一 + 形状闸门，**对象写法把 regions 带着走**。

    纯字符串那一种今天就是 ``clean_events`` 的产物，一个字不改；对象那一种只洗 ``label``，
    块名在前面那道校验里已经核过真存在。同一个标签既写成全局又写成带归属 —— 全局那份赢，
    因为「整张图都算」比「只在这几块算」宽，静默按窄的那份会让客户配了却不响。
    """
    pairs = [(item, []) if not isinstance(item, RuleEvent) else (item.label, item.regions)
             for item in (raw or [])]
    labels = [lab for lab, _ in pairs]
    kept, bad, n = core.rule_shape_check(labels)
    if bad:
        raise PydanticCustomError(
            "event_shape",
            f"{field} 里有没法比对的写法：{{bad}}。事件标签要是一个短说法 —— 汉字不超过"
            f" {{lim}} 个字、其他文字不超过 {{words}} 个词（如「人员进入」「person entering」），"
            "不限死在常见清单里",
            {"bad": "、".join(repr(b) for b in bad),
             "lim": core.EVENT_LABEL_MAX_CHARS,
             "words": core.EVENT_LABEL_MAX_WORDS})
    # 条数超上限以前是**静默截断**（21 项回 200、最后一条悄悄没了）。同一份入参里
    # regions 超 8 块、盯查对象超上限都是当场拒，三种超限两种硬拒一种静默，客户无从知道
    # 少了一条规则。现在三处同一把尺子：超出即拒，句子里点出「要几条、本次几条」。
    if n > core.EVENT_MAX_COUNT:
        raise PydanticCustomError(
            "rule_limit",
            f"config.{field} 一次最多 {{lim}} 条（本次去重后 {{n}} 条）。"
            f"多出来的几条我们不会替你丢掉，也不会只配上前 {{lim}} 条 —— "
            "要更多条请分几次推送，或在你们那一侧合并",
            {"field": field, "lim": core.EVENT_MAX_COUNT, "n": n})
    # 同一标签写多次：交给 rule_regions 那份并集口径（有一条全局就是全局），
    # 这里以前是 dict 推导式 —— 后一份覆盖前一份，且空 regions 那条被整条丢掉，
    # 于是「人员出现」+「只在机动车道的人员出现」被清洗成只剩绑定那条（收窄、少报），
    # 与本函数文档里那句「全局那份赢」正好相反。
    scope = core.rule_regions(raw)
    # 阈值同一份读法（``rule_thresholds`` 认字符串/dict/对象三种形状），别在这里另抄一套：
    # 以前这一层重建行时只带 label 与 regions，``count`` 就在这一步掉了 —— 宏视把带阈值的
    # 配置原样推回来，到我们判定这一头就成了「有人就报」（12-10 他点的第 5 条）。
    # 同一个标签写了几条不同阈值：取第一条，与上面 regions 的并集口径是两回事（个数没法并）。
    ths = core.rule_thresholds(raw)
    out: list = []
    for lab in kept:
        regs, cnt = scope.get(lab), ths.get(lab)
        if not regs and not cnt:
            out.append(lab)
            continue
        row: dict = {"label": lab}
        if regs:
            row["regions"] = list(regs)
        if cnt:
            row["count"] = cnt
        out.append(row)
    return out


class AlarmConfig(BaseModel):
    """用户自定义告警配置（意图理解确认保存后的结构化规则）。

    这一格声明成 ``list[Any]`` 而不是 ``list[str | RuleEvent]``，是被实测逼的：联合类型默认
    会拿 ``RuleEvent`` 先试，而它的 ``label`` 是必填字符串，于是老写法 ``["人员出现"]``
    被塞成 ``label="人员出现", regions=["人","员","出","现"]``（字符串当可迭代用了）——
    一句正常的规则当场变成一条永远不响的。现在类型上只收 ``str`` 或 ``RuleEvent``
    （下面 ``_rules_are_labels_or_objects`` 那道），形状闸门照旧在 ``_rules_with_shape`` 里。
    """
    focus_events: list[Any] = Field(
        default_factory=list,
        json_schema_extra={"x-item-max-chars": core.EVENT_LABEL_MAX_CHARS,
                           "x-item-max-words": core.EVENT_LABEL_MAX_WORDS,
                           "x-max-items": core.EVENT_MAX_COUNT},
        description="重点关注事件。两种写法都收：纯字符串（全局规则，与今天一致）或对象"
                    "``{\"label\": \"人员出现\", \"regions\": [\"店门口\"]}``（这一条只在"
                    "那几块里算命中）。标签不限于我方常见清单（人员进入/车辆出现等 7 条只是写法"
                    "示例）——画面里识别得出的对象都能关注，如「火焰出现」「叉车进场」。"
                    "形状闸门（不是值域）：汉字每条不超过 12 个字，其他文字每条不超过 6 个词"
                    "（\"person walking\" 合法，整句话不合法）；一条规则最多 20 条。"
                    "带 lang 的请求里，这一格的写法跟着 lang 那门语言给，规范层四个词"
                    "（人员出现/车辆出现/宠物出现/包裹出现）仍是中文原词。")
    mute_events: list[Any] = Field(
        default_factory=list,
        json_schema_extra={"x-item-max-chars": core.EVENT_LABEL_MAX_CHARS,
                           "x-item-max-words": core.EVENT_LABEL_MAX_WORDS,
                           "x-max-items": core.EVENT_MAX_COUNT},
        description="勿扰事件。同上不限清单，也同上那道形状闸门；也可以按对象写法绑定某几块。"
                    "树叶晃动、光影变化、镜头起雾这类写法都合法，整类环境干扰也可以直接勾 mute_abstract。")

    mapping: Optional[dict] = Field(
        default=None,
        description="12-09 定的标准：识别与配置全程按语义处理客户原话的写法（「狗出现」就是狗），"
                    "那份常见清单不参与识别、也不参与命中判定；只在**最终保存**那一屏附这一列映射，"
                    "供贵方对接自己的事件表。形状 ``{"
                    "\"focus\": [{\"label\": \"狗出现\", \"mapped\": \"宠物出现\", "
                    "\"base\": \"Pet\"}], \"mute\": [...]}``；"
                    "没保存过、或一条都没映射出来时**整格不出现**（与 regions/days 同一取舍）")

    @field_validator("focus_events", "mute_events", mode="before")
    @classmethod
    def _rules_are_labels_or_objects(cls, v: Any, info):
        """规则列表只认两种东西：一个字符串，或一个带写法的对象（可再带生效区域）。

        对象之外的 dict（键名写错、把整句话塞进来、传了个数组）一律 400，不能让它悄悄变成
        一条全局规则 —— 那比拒收更难查。整格给成文本也要当场说：``"人员出现"`` 是字符串，
        不拦的话会被逐字当成四个规则项扫过去，一句正常配置变成四条不响的。
        """
        if v is not None and not isinstance(v, list):
            raise PydanticCustomError(
                "rule_list",
                "config.{field} 要的是一个数组，本次给的是{got}",
                {"field": info.field_name, "got": _kind_name(v)})
        out = []
        for i, item in enumerate(v or []):
            if isinstance(item, str):
                out.append(item)
            elif isinstance(item, dict) and "label" in item:
                out.append(RuleEvent.model_validate(item))
            else:
                raise PydanticCustomError(
                    "rule_shape",
                    "config.{field}[{i}] 要么是一个字符串，要么是一个带写法的对象"
                    "（形如 {\"写法\": \"人员出现\", \"生效区域\": [块名]}，"
                    "两个键名以英文为准：label、regions）；这一项收到的是 {got}",
                    {"field": info.field_name, "i": i, "got": _kind_name(item)})
        return out

    @model_validator(mode="after")
    def _rule_regions_exist(self):
        """规则里点了的块名必须真在 config.regions 里。

        不拦的失败形态很难查：名字打错一个字，那条规则就变成「永远不在那块里」，
        客户看到的是「配了却不响」，而报文每一格都合法。
        """
        known = {str((r.name or "")).strip() for r in (self.regions or [])}
        for field, rules in (("focus_events", self.focus_events),
                             ("mute_events", self.mute_events)):
            for i, item in enumerate(rules):
                # 上面那道清洗已经把对象写法落成 {label, regions} 了，这里读那份而不是
                # 再判 isinstance(RuleEvent) —— 判对象类型的话这一刀永远不生效，块名打错
                # 就悄悄变成一条「永远不在那块里」的规则，报文每一格都合法。
                regs = (item.get("regions") if isinstance(item, dict)
                        else getattr(item, "regions", None))
                if not regs:
                    continue
                for name in regs:
                    if name not in known:
                        raise PydanticCustomError(
                            "rule_region_unknown",
                            "config.{field}[{i}].regions 里的「{name}」在 config.regions 里"
                            "没有这块；要么用已圈的那几块的名字，要么把 regions 整格去掉"
                            "（去掉就是全局规则）",
                            {"field": field, "i": i, "name": name})
        return self
    # 环境/画面质量类干扰（镜头起雾、光线反光、风吹晃动）：不列具体事件，整类勿扰。
    # 文档 5.2.4.2 第二类的原意是「画面里没有有价值的目标就别告警」，落在 has_valuable_target
    # 那一格，不是「有目标也压掉」—— 真有人在镜头里，勾了这一项也照样提醒。
    mute_abstract: bool = Field(
        default=False,
        description="环境类干扰勿扰（起雾/反光等）：画面无有效目标时不告警，不压掉真实目标")
    time_range: Optional[TimeRange] = None
    # 「一句里可以说几个要提醒的时段」：12-07 他拍的口径 —— 以前两个以上只落第一个，
    # 客户说「早上9点到11点、晚上8点到10点都提醒我」，存下来只按一段响，而屏上看着完全合理。
    # 超过三个是配错了，**当场 400**，不悄悄丢掉第四个。
    time_ranges: list[TimeRange] = Field(
        default_factory=list,
        description="要提醒的时间段，最多 3 个；每个都可以跨天（start > end）。"
                    "只有一段时间时继续用 ``time_range`` 也可以，两个都给以这一格为准。")
    # 「哪几天生效」：与 time_range 是两把尺子（一个管每天的那几个小时，一个管哪几天）。
    # 值域外的写法**当场 400**而不是丢掉：丢掉就成了「贵方配了节假日、我方按每天算」，
    # 那正是 DEV 清单第 13 条照出来的那种静默降级，而且这一路没有自然语言可以再问一句。
    days: list[str] = Field(
        default_factory=list,
        description="生效日，如 [\"周六\",\"周日\"]；不传或空表 = 每天。可以写集合词"
                    "（工作日/周末）或英文（Saturday/weekdays），我方当场展开成具体几天，"
                    "库里存的是那几天而不是符号。跨天时段（22:00~08:00）算的是**窗起点那天**："
                    "配「周六」管的是周六夜里到次日早上那一段。")

    @field_validator("days")
    @classmethod
    def _days_shape(cls, v: list[str]):
        # 一条一条过：能单独洗出结果的才算认得，一条都洗不出来的就是写错了
        bad = [str(x).strip() for x in v
               if str(x).strip() and not core.norm_days([str(x).strip()])]
        if bad:
            raise PydanticCustomError(
                "days_value_unknown",
                "config.days 里的「{bad}」不是星期几；能认的只有 {ok} 这七天，"
                "或工作日/周末这种集合词（节假日与调休这一层我方没有）",
                {"bad": "、".join(bad)[:80], "ok": "、".join(core.WEEK_DAYS)})
        want = core.norm_days(v)
        if len(want) > len(core.WEEK_DAYS):
            raise PydanticCustomError("days_too_many", "config.days 最多 {lim} 项",
                                      {"lim": len(core.WEEK_DAYS)})
        return want

    @field_validator("time_ranges")
    @classmethod
    def _ranges_shape(cls, v: list):
        """几个窗都收成两位小时的 ``HH:MM``，超过三个当场拒。

        整窗（``00:00~23:59``）与"没限定"是同一件事，和单窗那一格用同一把尺子
        （:func:`common.alarm_core.norm_window`）：留着伪窗，界面上看着像客户说过时间。
        """
        out: list = []
        for tr in v:
            one = core.norm_window(tr.model_dump() if hasattr(tr, "model_dump") else tr)
            if one and one not in out:
                out.append(one)
        if len(out) > core.TIME_RANGE_MAX:
            raise PydanticCustomError(
                "time_ranges_too_many",
                "config.time_ranges 最多 {lim} 段；要更多时间请分几条规则各配一段，"
                "或把这几段并成一段（一条规则只能带 {lim} 段）",
                {"lim": core.TIME_RANGE_MAX})
        return out

    @model_validator(mode="after")
    def _fold_single_range(self):
        """只给 ``time_range`` 时折进 ``time_ranges``，两格从此只有一份说法。

        两个都给以 ``time_ranges`` 为准 —— 不合并、不取并集，并起来等于替客户判断他说的
        第二段是不是包住第一段。
        """
        if not self.time_ranges and self.time_range is not None:
            one = core.norm_window(self.time_range.model_dump())
            self.time_ranges = [one] if one else []
        return self
    region: Optional[str] = Field(
        default=None, max_length=core.REGION_HINT_MAX_CHARS,
        description="区域的一句话提示（如「院子」）。只拼进视觉提示词做关注提示，"
                    "不参与过滤；几何范围请用 regions。")
    regions: Optional[list[Region]] = Field(
        default=None, max_length=core.REGION_LIMIT,
        description="值守区域的几何范围。**这一格只用来告诉我方每个目标落在哪块区域里，"
                    "不做任何过滤**：区域外的目标照样进 detected_events、照样可能命中关注事件，"
                    "是否推送由你们判断（11-23 双方确认的口径）。块名是按块筛规则的键，"
                    "**两块同名只认第一块**（配置接口会另补一句提醒）。不传 = 结果里不多这一格，"
                    "老调用方形状零变化。")
    watch_objects: list[str] = Field(
        default_factory=list,
        json_schema_extra={"x-item-max-chars": core.EVENT_LABEL_MAX_CHARS,
                           "x-item-max-words": core.EVENT_LABEL_MAX_WORDS,
                           "x-max-items": core.EVENT_MAX_COUNT},
        description="点名要坐标的对象，如 [\"电动车\", \"穿红衣服的人\"]。我方在同一次识别里"
                    "回 watch_targets：按**你写的这个说法**原样列在 name 上，下面挂着画面里"
                    "属于它的目标框（bbox 与 targets[].bbox 同一把尺子，0~1 归一化）。"
                    "名单只是「要哪几样的坐标」，不改变 detected_events，也不做任何过滤；"
                    "名单里有、这一帧没认出来的，那一整条不出现在 watch_targets 里（不是空框）。"
                    "不传 = 结果里不多这一格。")

    @field_validator("watch_objects")
    @classmethod
    def _watch_objects_shape(cls, v: list[str]):
        """形状闸门（不是值域）：写法与事件标签同一把尺子，超出条数的当场拒。

        为什么不静默截断：这一格的用途是「没出现就是没认出来」，悄悄丢掉最后几条会让人
        把「没问」读成「画面里没有」。
        这里以前拿**截断后**的 ``len(kept)`` 比上限，那条 ``watch_limit`` 分支永远走不到 ——
        12-02 实测 25 样报的是「写法不合约定」，客户会去改写法而不是删条数。
        """
        kept, bad, n = core.rule_shape_check(v)
        if bad:
            raise PydanticCustomError(
                "watch_shape",
                "watch_objects 每一项是一个对象的说法：汉字不超过 {c} 个字、其他文字不超过 "
                "{w} 个词，且不能是整句话（要关注的事件请用 focus_events）",
                {"c": core.EVENT_LABEL_MAX_CHARS, "w": core.EVENT_LABEL_MAX_WORDS})
        if n > core.EVENT_MAX_COUNT:
            raise PydanticCustomError(
                "watch_limit",
                "watch_objects 一次最多点 {lim} 样（本次去重后 {n} 样）",
                {"lim": core.EVENT_MAX_COUNT, "n": n})
        return kept

    @field_validator("region", mode="before")
    @classmethod
    def _region_hint_length(cls, v):
        """超长的那一句换成我方文案（框架那句是英文的，对客报文里不该出现）。

        ``max_length`` 留着：它进 OpenAPI，宏视生成出来的客户端能自己先挡一层。这里只是
        保证**真拒的时候说人话**，两句都在说同一件事，不存在两份事实。
        """
        if v is not None and len(str(v)) > core.REGION_HINT_MAX_CHARS:
            raise PydanticCustomError(
                "region_too_long",
                "config.region 是附加给模型的一句提示，最长 {lim} 字（本次 {n} 字）；"
                "要框出几何范围请用 regions",
                {"lim": core.REGION_HINT_MAX_CHARS, "n": len(str(v))})
        return v

    @field_validator("regions", mode="before")
    @classmethod
    def _region_count(cls, v):
        if v is not None and len(v) > core.REGION_LIMIT:
            raise PydanticCustomError(
                "region_limit",
                "regions 最多 {lim} 块（本次 {n} 块）。这个数与区域识别接口切候选区域用的是"
                "同一个，超出的一块我们不看",
                {"lim": core.REGION_LIMIT, "n": len(v)})
        return v

    @field_validator("focus_events")
    @classmethod
    def _focus_labels_are_usable(cls, v: list[str]):
        """关注事件：写法归一 + 去重 + 形状闸门，**不再比清单**。

        11-23 的口径是「画面里识别出什么就能关注什么」，所以 ``["火焰出现", "叉车进场"]``
        是合法规则；把清单当值域会让宏视的新规则在入参就被拒（而同一批标签我们自己在识别
        结果里照样发得出去）。这里只拦真正没法用的写法：空项、非字符串、超过
        ``EVENT_LABEL_MAX_CHARS`` 字（非汉字的写法按 ``EVENT_LABEL_MAX_WORDS`` 个词量），
        以及超出 ``EVENT_MAX_COUNT`` 条的截断。
        """
        return _rules_with_shape(v, "focus_events")

    @field_validator("mute_events")
    @classmethod
    def _mute_labels_are_usable(cls, v: list[str]):
        """勿扰事件同上：不再比清单，也不再用「环境类关键词」当例外。

        以前这一格要给 起雾/反光/风吹晃动 单独留一条后门（§5.2.4.2 第二类勿扰写在事件名里，
        而它们不在清单）；值域放开之后这些词本来就合法，后门和它的特判一起消失。
        环境类勿扰的布尔勾选照旧认（``mute_abstract``）。
        """
        return _rules_with_shape(v, "mute_events")


class RecognizeRequest(BaseModel):
    """宏视报警服务器 -> AI 识别服务的入参。"""
    image_url: str = Field(
        min_length=1,
        description="报警抓图地址。由**我方**下载后转 base64 内联送模型，所以内网端点"
        "（如 oss-cn-xxx-internal）也可用，前提是部署所在与 bucket 同地域；单张上限 8 MB。"
        "取不到就是 IMAGE_UNAVAILABLE（预签名过期、防盗链、跨地域内网不可达都算这一类），"
        "不会报成模型调用失败。")
    event_id: Optional[str] = None
    device_id: Optional[str] = None
    captured_at: Optional[str] = Field(default=None,
                                       description="拍摄时间（含时区），由宏视随告警事件携带")
    model_tier: Optional[str] = Field(
        default=None, pattern=r"^(?:" + "|".join(nr.TIER_CHOICES) + r")$",
        description="这一次识别用哪一档，由宏视按自己的业务定："
                    "high/mid/low 换成设置中心三档对照表里的模型名。"
                    "不传 = 用「视觉理解模型」那一格钉死的档。"
                    "三档谁跑实时链路我们不做判断，也不会按档位改任何判定口径。")
    lang: Optional[str] = Field(
        default=None, max_length=8,
        description="这一次识别里给人看的文字（summary、rationale）用哪种语言："
                    "按甲方系统的 24 个语言码（cn、cht、en、ja、ko、de、fr、ita、es、pt、ru、"
                    "ar、th、vi、fa、tr、hu、ro、id、cs、sk、uk、pl、kd），另接受 zh/zh-cn→cn、"
                    "zh-tw/zh-hant→cht、it→ita、da→kd、in→id、pt-br→pt、es-mx→es。"
                    "不传或 cn/zh = 中文；不认的值按「这次没带」处理，不因为一个文案参数把整条"
                    "识别判成入参错误。事件标签、场景名、坐标、code 不受这一格影响，永远是"
                    "中文规范值/数字；带这一格时结果里多一个 display。")
    config: AlarmConfig = Field(default_factory=AlarmConfig)
    frame_layout: Optional[FrameLayout] = Field(
        default=None,
        description="【今天起不参与处理】宏视 11-23 定的口径是「整张拼接图按一张图算一次」，"
                    "双目、三目、四目都不切。这一格我们照收、原样存进任务行（排障要看你方传了"
                    "什么），但不再据此切图，也不再因为 rows×cols 超上限而拒单 —— 不做事的字段"
                    "不该拒人。一条报警 = 一次视觉调用 = 一张图，配额按这个数算。")
    callback_url: Optional[str] = Field(
        default=None, description="给了就走异步：立即回 HTTP 200 回执（不是 202），任务到终态时"
                                  "回调这个地址。留空时，若这一家在我方配了默认回调地址，只有 "
                                  "wait_secs=0 的那次调用改投默认地址；同步已经在这条连接里拿到"
                                  "结果的那一条不再补发回调，而这里显式带的地址永远压过默认地址。")
    wait_secs: float = Field(default=90, ge=0, le=300,
                             description="同步模式的最长等待；带 callback_url 时这一格忽略。"
                                         "设成 0 = 只登记、不等结果：此时没带 callback_url 也走异步"
                                         "（这一家配了默认回调地址就投那里，没配就按 event_id 回查）")

    @field_validator("image_url", mode="before")
    @classmethod
    def _strip_the_blank(cls, v: object) -> object:
        """和接口一 `message` 同一把尺子：首尾空白先去掉，``min_length`` 才判得住「没填」。"""
        return v.strip() if isinstance(v, str) else v

    @field_validator("model_tier", mode="before")
    @classmethod
    def _blank_tier_as_absent(cls, v):
        """空串/纯空格 = 没传档位，不是「传了一个不合约定的值」。

        大小写和首尾空白顺手抹平：这一格是客户手填的词，"HIGH" 和 "high" 是同一个意思，
        为这种写法回一条 400 只会让对接会多一轮无意义的往返。真拼错的词（ultra）仍然拒。
        """
        if v is None or not str(v).strip():
            return None
        return str(v).strip().lower()

def _strip_engine_prefix(msg: str) -> str:
    return msg.split("仍失败: ", 1)[1] if "仍失败: " in msg else msg


def _payload(req: RecognizeRequest) -> dict:
    return {"image_url": req.image_url, "captured_at": req.captured_at,
            "event_id": req.event_id, "device_id": req.device_id,
            "model_tier": req.model_tier, "lang": core.lang_of(req.lang),
            "frame_layout": (req.frame_layout.model_dump() if req.frame_layout else None),
            "config": req.config.model_dump()}


def _data_from(result: dict) -> dict:
    """直调回执的业务体：与回调、按 event_id 查询同一份声明（FLOW_META.output）。

    以前这里手抄 ``match_rules`` 再塞一个 ``trace``（步骤轨迹）—— 轨迹是排障用的，
    宏视按契约字段取值，多这一格既没人读又把内部步骤名泄出去。
    """
    data = outward.from_ctx(_RECOGNIZE_FLOW, result)
    data["task_id"] = result.get("_fid")
    # 用量跟着结果走：宏视按条对账，回执里没有这几格他们只能自己数推了多少条。
    # 和 task_id / elapsed_ms 同一层，不进 FLOW_META 的 fields —— 那一串是业务判定，
    # 这一格是计量读数（见 flows/alarm_recognize/__init__.py 的 usage_outward）。
    data["usage"] = result.get("_usage") or {}
    return data


async def _congestion() -> dict:
    """排队信号：纪要技术接口段「高峰达处理上限采取排队策略，并返回超频警告以便上游控流」。

    不是限流闸门 —— 任务照样登记、照样排队跑，这里只把拥塞如实告诉宏视。单独几格而不是
    塞进 ``code``：§5.4.4.5 那七类说的是「这次调用出事了」，排队说的是「服务正常、只是忙」，
    混进去会让宏视把拥塞当失败去走异常兜底。

    「达处理上限」要看**待跑 + 在跑**：worker 全占满、队列暂时为空时只看 pending 会报
    「不忙」，而那正是同步等待要整片超时的时刻。两个数分开给，宏视想自己算等待时长
    （在跑的那几条马上就让位）也算得出来。

    数的是整个服务的盘子，不按租户切：worker 池共用，只看自己那几条会低估。

    POST 的三种结局都带它（同步成功、异步回执、同步等超时）。只挂在超时那一条上等于
    「轻度拥塞永远收不到提示」：排队二十条但仍能在等待上限内跑完时，每一条都成功，
    降速信号却一次都不发 —— 而宏视是持续推报警的，它要在下一条之前就知道该不该慢下来。
    """
    counts = await task_repo.count_by_status()
    pending = counts.get(task_db.PENDING, 0)
    running = counts.get(task_db.RUNNING, 0)
    return {"queue_pending": pending, "queue_running": running,
            "throttle": pending + running >= settings.get_int("ALARM_QUEUE_WARN")}


@router.get("/api/ai/queue")
async def ai_queue(request: Request) -> dict:
    """队列信号单列一口：异步模式下推送方在两次推之间没有别的途径看到忙不忙。

    走回调的调用方拿不到 POST 回执里那三格（回执只在登记那一刻给一次），要么盲推、
    要么自己数时间 —— 而这一口的数就是 ``POST`` 回执里那同一份 ``_congestion()``，
    两个出口不可能对不上。多加的一格 ``worker_slots`` 是**能同时在跑几条**：
    积压多少是「已经排了多久」，槽位数才是「现在压下去要不要等」，两个数一起才决定得出发多少。

    不给 ``suggested_qps`` 这类换算出来的建议值：单条耗时随模型档位波动，用一个瞬时数
    推出来的每秒条数会把人锚死；槽位数和积压摆在眼前，宏视按自己的推送节奏算得更准。
    """
    cong = await _congestion()
    rt = runtime.get_runtime()
    slots = rt.pool.concurrency if rt is not None else settings.get_int("FLOW_WORKER_CONCURRENCY")
    return ec.ok_envelope({**cong, "worker_slots": slots}, valuetype="json")


async def _receipt(row) -> dict:
    """异步回执：只告诉调用方任务已登记（结果走回调或查询）。

    这一份和下面「等待超时转异步」那一份都没有 ``usage``：任务还没跑完，账还没发生。
    发四个 0 会被读成「跑了但没消耗」，那和「还没跑」是两件事 —— 用量看终态那两条出口。
    """
    return ec.ok_envelope({
        "task_id": row.task_id, "status": row.status, "async": True,
        "event_id": row.biz_key,
        "accepted_at": row.created_at.isoformat(timespec="seconds")
        if row.created_at else None,
        "result_url": f"/api/ai/recognize/{row.biz_key}",
        **await _congestion(),
    }, valuetype="json")


@router.post("/api/ai/recognize", dependencies=[Depends(require_feature("sim"))])
async def ai_recognize(request: Request, req: RecognizeRequest) -> dict:
    """报警图片识别：登记任务 → worker 执行；可同步等结果，也可回调通知。"""
    # 第一句先问额度：挡在登记任务之前，被拦的这条不入队、不烧模型。
    blocked = rate.guard(request, "recognize", {"lang": req.lang})
    if blocked is not None:
        return blocked
    await runtime.ensure_runtime()
    start = time.time()
    # 归属按请求携带的密钥记，body 里没有这个字段，也不许有
    who = tenant_id_of(request)
    payload = _payload(req)
    key = req.event_id or f"recognize:{req.device_id or 'anon'}:{int(start * 1000)}"
    dedupe = f"recognize:{req.event_id}" if req.event_id else None
    ctx = {"text": json.dumps(payload, ensure_ascii=False)}

    # 显式异步：给了回调地址（或 wait_secs=0）就只登记，不在本请求里等
    # 这一家填过「默认回调地址」时只补**本来就不同步等**的那次调用：同步已经拿到结果的
    # 再投一遍等于同一份正文发两遍（一条 0.19 MB），而漏带地址要治的是这个，不是那个。
    cb_url = (req.callback_url or "").strip() or (
        (settings.get_str("CALLBACK_URL_DEFAULT", who).strip()
         if req.wait_secs <= 0 else "") or None)
    if cb_url or req.wait_secs <= 0:
        # session_id 这一列留给「一轮对话」（配置链路靠它查上一轮挂起的任务），告警不填：
        # 以前这里塞的是设备号，一个列名两个意思，对账时按 session_id 捞会同时捞出对话轮次
        # 和设备。设备号在 input 里、也在结果的 device_id 那一格，两处都查得到。
        row, _ = await task_repo.submit(
            _RECOGNIZE_FLOW, input=ctx, biz_key=key, dedupe_key=dedupe,
            callback_url=cb_url, tenant_id=who,
        )
        return await _receipt(row)

    try:
        result = await run_flow(
            _RECOGNIZE_FLOW, ctx, key, wait_secs=req.wait_secs, dedupe_key=dedupe,
            tenant_id=who,
        )
    except FlowTimeout as e:
        # 等待超时 ≠ 失败：任务还在跑，转成异步回执，结果走查询/回调
        row = await task_repo.get(e.task_id)
        if row is None:
            return ec.fail_envelope(f"{ec.NOT_FOUND}: 任务丢失: {e.task_id}")
        return ec.ok_envelope({
            "task_id": row.task_id, "status": row.status, "async": True,
            "message": f"识别未在 {req.wait_secs:.0f}s 内完成，"
                       f"可轮询 /api/ai/tasks/{row.task_id}",
            **await _congestion(),
        }, valuetype="json")
    except FlowFailed as e:
        # 失败也带账：回灌三遍没答上是 AI_PARSE_FAILED，那三遍的钱真花出去了。
        # 只回一句原因的话，这一条在宏视那边是「失败了、但不知道有没有消耗」。
        return ec.fail_envelope(_strip_engine_prefix(str(e)), "json", billed(e.usage))
    except RuntimeError as e:
        return ec.fail_envelope(_strip_engine_prefix(str(e)))

    data = _data_from(result)
    data["elapsed_ms"] = int((time.time() - start) * 1000)
    return ec.ok_envelope({**data, **await _congestion()}, valuetype="json")


@router.get("/api/ai/recognize/{event_id}",
         dependencies=[Depends(require_feature("sim"))])
async def recognize_result(request: Request, event_id: str) -> dict:
    """按 event_id 取识别结果（异步模式下用这个，或自己订阅回调）。"""
    row = await task_repo.get_by_biz_key(_RECOGNIZE_FLOW, event_id)
    # 带租户密钥时查不到别家的任务：回的还是同一句「未找到」，不替别人确认这个 ID 存在
    rec = tenant_of(request)
    if row is not None and rec is not None and row.tenant_id != rec["tenant_id"]:
        row = None
    if row is None:
        return ec.fail_envelope(f"{ec.NOT_FOUND}: 未找到 event_id 对应的任务: {event_id}")
    # 只取声明的那几格（引用会按步回表换全文）；诊断与中间步骤留在任务表里
    data = await outward.public_result(row)
    # 任务行只有 error 一个字符串列（里面是「CODE: 原因」）。这一格接下来上两层：
    # 先按信封形状给「码 + 原因」两格，再把码从 ``data`` 搬到顶层 —— 一条返回里
    # 「这次算哪类」只能有一处给值，``data.code`` 和顶层 ``code`` 并存时，客户端
    # 得先猜信谁。原来 ``data.code`` / ``data.error`` 两格就是并存的那一版。
    code, detail = ec.split_for_outward(row.error)
    detail, rid = ec.request_id_of(detail)
    payload = {
        "task_id": row.task_id, "status": row.status,
        "result": data,
        "elapsed_ms": (row.result or {}).get("elapsed_ms"),
        "callback_status": row.callback_status,
        # 与直调回执同一格、同一个来源（任务行那四列）。失败那条这里也有账：
        # 钱落在收尾那条 UPDATE 上，跟任务成功与否无关。
        "usage": outward.usage_of(row),
    }
    env = ec.ok_envelope(payload, valuetype="json")
    if code:
        env["code"] = code
        env["error"] = detail
        if rid:
            env["request_id"] = rid
    return env
