"""AI 值守共享核心：能力边界 / 意图理解 / 图片感知 / 规则匹配 / 场景推荐。

api 层路由（/api/ai/intent、/api/ai/recognize、/api/ai/recommend）与
flows 层流程（alarm_config、alarm_recognize）共用本模块，
保证能力边界规则表与业务规则**单一来源**（文档 3.3.2.1：边界由宏视定义）。

【职责边界（12-13 定的，判据全文见 deliverables/AI值守-职责边界与删除清单-1213.html）】
总则：**每个事实只有一个出处**。同一件事出现第二处就算 bug，不管它今天答得对不对。

- 模型层（understand / perceive）：只做语义判断 —— 主体、方向、位置、**结果状态写法**、
  这句能不能设、联想写法。不写给人看的整句文案，不判几何与钟点。
  所以本模块提示词正文里不该出现「程序会…」「那两条会挡下来」这类描述程序行为的句子：
  模型知道得越多，规则之间越容易互相压（12-13 那条「原因→结果状态」修了四轮，
  每轮都是往同一格正文追加句子造成的）。
- 代码层（本模块 + flows/alarm_config/steps.py）：只做校验（形状、出处、值域）、
  算术（时段、阈值、几何）、路由、落库。不用中文词表判语义，不替客户造写法名字。
  允许的词表是封闭集：坐标尺度、状态码、语言码、开合物件、承诺禁用词。
- 文案层（UI_TEXTS / REASON_TEXTS + api/intent._note）：只把**已经定下来的事实格**
  翻成一句人话。不自己判断事实，不在拼接点补句子（补出来的句子会指错东西 ——
  12-13 那句「点下面那条直接看得见的说法」当时指的就是区域按钮）。
- 契约层（FLOW_META.output、状态码、字段名）：写死、带版本，内部记号不上屏。

方向否决的出处在 :data:`CAPABILITY`（R2 之后是唯一出处）；写法一律由模型给，
代码只认形状（见 :func:`negative_label`、:func:`label_polarity_ok`）。
"""
import json
import re
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from common import alarm_prompts as ap
from common import error_codes as ec
from common import settings
from common.llm_client import (
    _safe_json,
    chat_completion,
    default_vl_model,
    vl_completion,
    with_fallback,
)

# ---------------------------------------------------------------------------
# 能力边界规则表（宏视定义）。下面三份清单是**代码默认值**，运行期读
# supported_scenes() / supported_events() / unsupported_notes()，设置中心可热改。
#
# 11-23 改口径：**事件不再是值域**。画面里识别出什么就输出什么、就显示什么，
# SUPPORTED_EVENTS 从今天起只是「常见标签」——填进提示词当写法示例、进推荐表当默认配、
# 进追问候选当快捷项，**不再参与任何削减或拒绝**（以前它同时是三把尺子：感知出口削标签、
# 规则匹配削关注/勿扰、入参校验直接 400，把「烟雾」「叉车」这一类当场吃掉）。
# 场景仍是封闭枚举（scene 要落进选择器），所以只有事件这一份降级成示例。
# ---------------------------------------------------------------------------
SUPPORTED_EVENTS = [
    "人员进入", "人员离开", "人员出现",
    "车辆出现", "车辆离开",
    "宠物出现", "包裹出现",
]  # 常见标签（写法示例，不是允许清单）
#: 一个事件标签的字数上限。**这是形状闸门，不是值域**：标签要进提示词、进规则、进对客
#: 报文，一句话当标签就没法比对。12 字够写「电动车推进电梯轿厢」这类动宾短语。
EVENT_LABEL_MAX_CHARS = 12
#: 非汉字的写法按「几个词」量，不按「几个字符」量。这条尺子的本意一直是
#: 「一个短说法，不是一句话」，可以前对任何文字都量 12 个字符 ——
#: ``person walking``（14 个字符、2 个词）这种合法规则会在入参就被拒，
#: 那是把汉字的量法套在别的语言上。识别出口、规则比对、入参闸门过的还是同一个函数。
EVENT_LABEL_MAX_WORDS = 6
EVENT_LABEL_MAX_LATIN_CHARS = 40
#: 一条规则里事件标签的条数上限（同样是形状闸门）。真需要更多时由宏视提，我们改这一个数。
EVENT_MAX_COUNT = 20


def norm_label(v) -> str:
    """标签写法归一：全角折半角、去首尾空白、折叠内部空白；不合形状的（空、超长）回空串。

    识别出口、规则匹配、关注/勿扰入参三处都过这一把尺子，否则「人员出现 」和「人员出现」
    在匹配里成两个标签 —— 那是清单削减之外另一条静默失效的路径。
    """
    if not isinstance(v, str):
        return ""
    folded = "".join(chr(ord(c) - 0xFEE0) if 0xFF01 <= ord(c) <= 0xFF5E else c for c in v)
    s = " ".join(folded.split())
    return s if s and label_fits(s) else ""


def label_fits(s: str) -> bool:
    """一个标签写法合不合形状：汉字看字数，别的文字看词数。"""
    if re.search(SCRIPT_RANGES["han"], s):
        return len(s) <= EVENT_LABEL_MAX_CHARS
    return (0 < len(s.split()) <= EVENT_LABEL_MAX_WORDS
            and len(s) <= EVENT_LABEL_MAX_LATIN_CHARS)


def dedupe_labels(values) -> list[str]:
    """按写法归一后去重，保持出现顺序；不合形状的项丢掉。"""
    out: list[str] = []
    for v in values or []:
        s = norm_label(v)
        if s and s not in out:
            out.append(s)
    return out[:EVENT_MAX_COUNT]


SUPPORTED_SCENES = [
    "家庭", "商铺/门店", "门口/入口", "院子/庭院", "道路",
    "办公室", "停车场", "仓库", "农场/牧区", "鱼塘",
]
#: 判不了的那几类，判据是**信息来源或定义不够**，不是「这类东西我们不认」：画面里认得出的
#: 对象与事件一律照输出照显示。11-23 按宏视确认的清单删掉三条写错的（穿戴与外观属性、
#: 具体动作过程、跌倒/聚集/打架这类单帧可判的姿态事件 —— 它们在清单里已经判「能」或
#: 「有条件能·按疑似」），并把「声音」这一类补进来（此前漏在表外，靠模型自己判断）。
#: 12-02 把数量那一格**收窄**：原来写「精确人数/车辆数与历史统计（来了几辆车、超过3个人、
#: 帮我统计）」，把「至少 N 个」和「恰好 N 个」一起拒掉了，而聚集那条（``ALARM_CROWD_MIN``）
#: 本来就在按人数判 —— 同一件事一边能设一边拒，客户问「超过3个人」拿回的是不支持。
#:
#: 12-02 晚再收窄一次：现在**只拒跨帧累计**。等值（「孩子一个人在客厅」「正好两只」）
#: 从拒改成能设 —— 他指出的这条是对的：那是客户最常见的说法之一，
#: **存不存得下**和**提不提醒**是两件事，后者本来就不归模型判。
#: 等值判不准由「这一类是推测出来的」那句兜住（名单里加了「独自 / 一个人 / 只有」这一族），
#: 而不是在配置那一刻把整句拦下来。
UNSUPPORTED_NOTES = [
    "徘徊、逗留、尾随、离群等持续行为的过程与轨迹",
    "主观模糊表达（摸鱼、很热闹、鬼鬼祟祟）",
    "跨帧累计统计（「来了几辆车」「今天一共来了几个人」「帮我统计」）",
    "身份归属（是不是快递员、认出是谁、区分熟人与陌生人，要名单）",
    "声音与音频事件（哭声、敲门声、狗叫）",
]
# 12-10 对着 DEV 那页补：S-079「光影变化不用报」期望判定是**能**（环境类勿扰），
# 但「光影 / 树影 / 草动」不在词表里，模型又没勾 ``mute_abstract`` 时，这句就被当成"没说清要盯什么"。
ABSTRACT_MUTE_KEYWORDS = ["起雾", "雾", "反光", "反射", "光线", "光影", "树影", "云影",
                          "风吹", "草动", "晃动", "模糊", "下雨", "下雪", "扬尘"]
#: 确认屏两边都只认白名单。以前只有一张驳回黑名单，黑名单之外的**任何**一句都算确认：
#: 实测「把时间段改成全天」「先不保存」都会存下**旧**草稿并回 ``saved``，改动被静默吞掉。
#: 比对一律先 strip 再转小写，所以这里只写小写形式（``OK``/``Yes`` 那种大小写两遍是旧写法）。
CONFIRM_WORDS = {"确认", "确认保存", "保存", "确定", "是", "好", "好的",
                 "approve", "ok", "yes", "y"}
REJECT_WORDS = {"驳回", "取消", "取消保存", "不保存", "先不保存", "算了",
                "reject", "no", "n", "先不设", "先不设，我就问问", "不设置了", "退出"}


def is_confirm_word(text) -> bool:
    return str(text or "").strip().lower() in CONFIRM_WORDS


def is_reject_word(text) -> bool:
    return str(text or "").strip().lower() in REJECT_WORDS

#: ``region`` 那句一句话区域的字数上限。**两处共用**：配置口往草稿里落的时候按它截齐
#: （:func:`merge_draft`），识别口按它拒（``api/recognize.AlarmConfig``）。取 200 是和接口一
#: ``message`` 同一个量级 —— 这一格是用户原话的一部分，不是我们自己编的句子。
#: 两处不共用一个数就会出现「接口一交出的规则，接口二不收」，那是我们和自己的契约打架。
REGION_HINT_MAX_CHARS = 200


def _boundary_list(key: str, default: list[str]) -> list[str]:
    """值域配置项 → 清单。空值/全是分隔符时回落代码默认，不让提示词出现空值域。"""
    items = [p.strip() for p in re.split(r"[、,，]", settings.get_str(key)) if p.strip()]
    return list(dict.fromkeys(items)) or list(default)


#: 「整份清单照抄」这一形状的两条数（判据见 :func:`whole_list_answer`）：至少几条、占清单几成
_WHOLE_LIST_MIN = 5
_WHOLE_LIST_RATIO = 0.6


def supported_events() -> list[str]:
    return _boundary_list("ALARM_EVENTS", SUPPORTED_EVENTS)


#: 「按姿态、位置推出来的事件」那几类：单帧判它们本来就比「看到一个人」容易出错。
#: 12-02 他拍的：这类不管把握度多高都先说一句「这是推测」，把客户预期在**用之前**降下来 ——
#: 与「疑似」是两件事（那句说的是这一帧没看清，这句说的是这一类本来就靠推断），
#: 混用同一个词客户会读成同一件事。名单做成设置中心一格，宏视加一类不用等我们发版。
#:
#: **名单条目写关键词，不写完整事件名。**默认那份第一版写成「牲畜倒地」，实测客户说
#: 「有牛倒地就提醒我」落成写法「牛倒地」——两个词互不包含，那句提醒就没出来，
#: 而这正是最需要降预期的一句。写「倒地」就把牛/羊/人一并盖住了。
#:
#: 默认这份**不是照客户举的那三个例子抄的**，是按我方语料里 35 行「有条件能·按疑似」的
#: 判定依据归出的族（``logs/hs_corpus_1124.json``，11-24 那份）：
#:   姿态推断（倒地 / 跌倒 / 摔倒 / 躺卧——与蹲坐易混）
#:   出界推断（跑出 / 走出——要位置关系加前后帧）
#:   距离推断（靠近边缘——单帧易错）
#:   细动作小目标（钱箱 / 抽屉 / 保险柜 / 充电枪 / 玻璃碎——可判但易漏）
#:   携带推断（拿着 / 搬运 / 扛着 / 拖着 / 抱着 / 拎着 / 吸烟 / 抽烟——谁作用于谁）
#:   人数推断（聚集 / 围观 / 多人 / 人群 / 无人 / 没人——密集遮挡下计数不准。
#:     「聚集」一族必须连「多人」一起写：同一句「门口有人聚集」实测两次分别落成
#:     「人员聚集」和「多人出现」，只写「聚集」就漏掉后一种，而这正是最需要降预期的一句）
#:   属性推断（孩子 / 老人——年龄不好识别）
#:   等值与唯一性推断（独自 / 一个人 / 只有 / 单个 / 唯一 / 恰好 / 正好——
#:     「孩子一个人在客厅」这类要判的是"画面里只有这一个"，遮挡下多一个没看见就判错。
#:     12-02 晚他指出的：这类说法**配置必须通过**，判不准由这句提示兜住，不是拦在门口）
#:   持续行为推断（徘徊 / 逗留 / 尾随 / 转悠 / 溜达——12-09 加。
#:     甲方两份表对这一族**说法相反**：237 条能力表里「深夜有人在门外徘徊」判「不能」
#:     （要轨迹，单帧判不出），652 行语料表里同一句期望「正常解析，触发告警推送」。
#:     所以这一族不拦在门口（等他们把两份表对齐），但落库要挂这一行：客户看到的
#:     不该是一条看起来和普通事件一样的规则。）
#: 两族**故意不放进来**：「进入 / 经过 / 离开」这类带运动的说法，归因里本来就有
#: 「单帧只判到画面里有没有该主体」那半句，再挂一遍只会稀释；「摸鱼 / 很热闹」这类
#: 主观模糊在能力边界上就是拒的，放进名单等于自相矛盾。
CAVEAT_EVENTS = [
    "倒地", "跌倒", "摔倒", "躺卧",
    "跑出", "走出",
    "靠近边缘", "接近边缘",
    "钱箱", "抽屉", "保险柜", "充电枪", "玻璃碎",
    "拿着", "搬运", "扛着", "拖着", "抱着", "拎着", "吸烟", "抽烟",
    "聚集", "围观", "多人", "人群", "无人", "没人",
    "孩子", "老人",
    "独自", "一个人", "只有", "单个", "唯一", "恰好", "正好",
    "徘徊", "逗留", "尾随", "转悠", "溜达",
]


def caveat_events() -> list[str]:
    return _boundary_list("ALARM_CAVEAT_EVENTS", CAVEAT_EVENTS)


#: 属性那两条线索的**主体别名**：句子里量到「孩子」，规则里落的写法却可能是
#: 「儿童在书桌前」。这张表只用来把对象词换成要存的那条写法（判据见 :func:`caveat_for_draft`），
#: 不参与任何命中判定。
_ATTR_SUBJECT = {"孩子": ("儿童", "小孩", "娃", "孩子"),
                 "老人": ("老年", "长者", "老人"),
                 # 等值那一组同样不是事件写法：「「只有」这类是按姿态看出来的」读不通
                 # （12-11 六句实测照出来的，与「孩子」同一类毛病）
                 "独自": (), "一个人": (), "只有": (), "单个": (), "唯一": (),
                 "恰好": (), "正好": ()}


def caveat_matched(words) -> list[str]:
    """这批写法里有哪些落在「推断类」名单上。

    比对按写法做子串（双向），不建第二份语义表、也不让模型每帧多标一格：
    名单是我们自己配的，比对对象也是事件标签写法，够确定；
    「抽烟的人出现」对上名单里的「吸烟」判不出，那是**该往名单里补一条**，
    不是把判据交给一次额外的模型调用。
    """
    names = caveat_events()
    out: list[str] = []
    for word in words or []:
        s = norm_label(word)
        if not s:
            continue
        for name in names:
            if name in s or s in name:
                if name not in out:
                    out.append(name)
    return out


def caveat_note(words, lang: str = "") -> str:
    """该不该补那句「这一类是推测出来的」；没命中名单回空串，句子一个字不变。

    配置侧（确认屏的 ``note``）与识别侧（归因句）用的是同一句文案 ——
    两处说两样话，客户就会问到底哪个算。
    """
    hit = caveat_matched(words)
    if not hit:
        return ""
    return reason_text("event_caveat", lang, labels="、".join(hit))


def caveat_for_draft(draft: dict | None, lang: str = "", text: str = "",
                     inferred: list | None = None) -> str:
    """确认屏那句：客户正要存的规则里含不含推断类。

    放在确认屏而不是追问屏 —— 配置那一刻把预期降下来才是「提前」，
    每轮追问都教育一遍就成了噪音。句子与识别侧同一份（:func:`caveat_note`）。

    **配置侧要比客户原话，不能只比归一后的事件写法**：实测「正好两只猫出现才提醒我」
    落成写法是「两只猫出现」——「正好」被模型归一吃掉了，只看标签就漏挂，
    而等值恰恰是这次最需要降预期的那一类。识别侧仍按画面事实判（那边没有原话可看）。

    ``inferred`` 是模型给的「这些事件是按姿态/位置推断的」那份名单（提示词第 9 条，12-03 加）：
    中文表里能对上的仍用表里的名字（两句提示语说的是同一族事），对不上的（外语写法）就念
    客户自己那个词 —— 少了这一路，外语规则永远挂不上这句降预期的话。
    """
    d = draft or {}
    # S4 轴优先：可观测方式=direct（塌了/被挡住/开着/在场这类这一帧就看得见）→ 不挂"按推断/可能看错"。
    # 这条不看任何中文词表，靠 observability（模型语义格）定 —— 新对象不改代码也不误挂，就是"退词表"的落点。
    if str(d.get("_observability") or "") == "direct":
        return ""
    kind = str(d.get("_subject_kind") or "unknown")
    words = rule_labels(d.get("focus_events") or []) + rule_labels(d.get("mute_events") or [])
    hit = caveat_matched(list(dict.fromkeys(words + [str(text or "")])))
    if hit and kind != "unknown":
        # 对象类型已认得出，却仍靠中文名单决定挂不挂 —— 这是 S4 要一点点收掉的债，记一次（棘轮只降不升）
        legacy_fallback("caveat_word_table")
    named = set(hit)
    for one in inferred or ():
        got = caveat_matched([str(one or "")])
        name = got[0] if got else norm_label(one)
        if name and name not in named:
            hit.append(name)
            named.add(name)
    if not hit:
        return ""
    # 属性那两条线索（孩子 / 老人）量出来的是"**这人是谁**"，不是要存的那条事件写法。
    # 直接把它塞进「这类是按人的姿态和位置看出来的，不是直接认出的动作或物件」就成了
    # 「孩子不是直接认出的物件」这种自相矛盾的话（12-11 他这句：「孩子能和你这句话是一回事吗？
    # 合不合理都不管的？」）。所以这两条换成**这条规则真正要存的那个写法**：写法里带同一主体的
    # 优先（「儿童在书桌前」），带不上的只有这一条规则时也用它；一条写法都没有就不挂这句。
    show: list[str] = []
    for one in hit:
        if one not in _ATTR_SUBJECT:
            # 行为/状态类线索（徘徊、倒地、聚集…）本来就是事件说法，照旧用它
            if one not in show:
                show.append(one)
            continue
        alias = _ATTR_SUBJECT[one]
        if not alias:
            # 等值那一组（只有 / 正好 / 独自…）套不上「按姿态和位置看出来」这句话：
            # 要说的其实是"画面里只有一个"这种判法，那是族话术的活，这里直接不挂
            continue
        mine = [w for w in words if any(a in w for a in alias)]
        if not mine and len(words) == 1:
            mine = words
        for w in mine:
            if w not in show:
                show.append(w)
    if not show:
        return ""
    return reason_text("event_caveat", lang, labels="、".join(show))


#: 基础物体类别（宏视 11-27 给的清单：人/车/宠/包裹/车牌/火焰/烟雾/无）。
#: 这一层和事件标签那两层不一样：**值域收回**，只有这八个 —— 它不是给人读的说法，
#: 而是下游按类别决定画不画框的开关；开关有两套写法就等于没有开关。
TARGET_BASE = {
    "人": "Person", "车": "Vehicle", "宠": "Pet", "包裹": "Package",
    "车牌": "License", "火焰": "Fire", "烟雾": "Smoke", "无": "None",
}

#: 模型没给 ``base`` 时的兜底词根（历史任务行、漏答、以及「白色SUV」这种只写了细节层的）。
#: 只作降级用：认不出就落「无」，不猜 —— 猜错的那一格下游会照着画框。
_BASE_FALLBACK = (("车牌", "车牌"), ("烟雾", "烟雾"), ("火焰", "火焰"), ("火", "火焰"),
                  ("烟", "烟雾"), ("包裹", "包裹"), ("货物", "包裹"), ("纸箱", "包裹"),
                  ("猫", "宠"), ("狗", "宠"), ("犬", "宠"), ("宠物", "宠"),
                  ("电动车", "车"), ("摩托", "车"), ("三轮", "车"), ("车", "车"),
                  ("人", "人"))


def target_base_of(raw_base: Any, label: str) -> tuple[str, str]:
    """一个目标 → ``(基础类别中文, 对外码)``；两格都认不出回 ``("无", "None")``。"""
    base = str(raw_base or "").strip()
    if base in TARGET_BASE:
        return base, TARGET_BASE[base]
    text = str(label or "")
    for word, cat in _BASE_FALLBACK:
        if word in text:
            return cat, TARGET_BASE[cat]
    return "无", "None"


#: 「这一类可能看错」那句话挂在哪些写法上（12-09 按 DEV 测试记录「预期结果」列那 60 条收的）。
#: 键是词根、值是那格文案；**长词根先占位**，所以「吸烟」「油烟」不会退到「烟」那一族。
#: 表外的类别一个字都不加：没有出处的风险话不能替我方承诺。
MISREAD_WORDS = {
    # 英文词根也要有：外语会话落下来的写法就是英文（实测「smoke appearing」），
    # 只扫中文表 = 外语屏永远挂不上这句（12-09 十句实测第 9 条照出来的）。
    "misread_smoking": ("吸烟", "抽烟", "烟头", "点烟", "香烟", "电子烟",
                        "smoking", "smoker", "cigarette"),
    "misread_fume": ("蒸汽", "水蒸气", "油烟", "雾气", "水汽", "白烟",
                     "steam", "vapor", "vapour", "mist", "fog"),
    # 「火苗」那一族历来不在词根里（12-10 客户照出来的：「电动车停放区出现火苗通知我」
    # 落库写法是「火苗出现」，标签和原话两头都扫不到，那句风险提示整条不出）。
    # 补的只限**看得见的是火/烟**这一族：易燃/可燃/自燃/燃气/燃烧说的是同一件画面事实。
    # 焦糊、糊味、漏电、短路不在这儿 —— 那句提示管的是看烟看火，气味与电气前兆画面里没有，
    # 要挂得先有宏视写的那一版话术，不能我方编。
    "misread_fire_smoke": ("火焰", "明火", "着火", "起火", "失火", "火源", "烟雾", "冒烟", "浓烟",
                           "火苗", "火星", "小火", "大火", "易燃", "可燃", "自燃", "燃烧", "烧起来",
                           "火情", "火灾", "燃气", "烟",
                           "fire", "flame", "smoke", "burning", "ember", "combustible", "flammable"),
    "misread_fall": ("跌倒", "摔倒", "倒地", "跌到", "摔到",
                     "fallen", "fall down", "fell down", "collapse"),
    # 「学习」那一族（12-10 他把 DEV 那行贴过来：提示要的是「学习和玩手机等姿态接近，可能混淆」）。
    # 这一族以前不在词根里：客户说「孩子在书桌前学习」，屏上挂的是**通用那句**
    # 「这类是按人的姿态和位置看出来的…建议当线索用」，而甲方为这一族写好了一句更具体的话术。
    # 收的词只限那句里点名的两件事（学习/写作业 与 玩手机）；「看电视」「下棋」没有出处，不收。
    # **裸「作业」不收**（12-10 回扫 102 句真语料照出来的）：施工作业、高空作业车辆、作业人员、
    # 工地作业 四句全被它咬进来，那句「学习和玩手机等姿态接近」挂在工地屏上就是胡说。
    # 英文同理不收裸 `study`（"the study" 是书房，与学习同形）。
    "misread_study": ("学习", "写作业", "做作业", "温习功课", "功课",
                      "玩手机", "看书", "读书",
                      "studying", "homework", "schoolwork"),
    "misread_lying": ("躺卧", "躺着", "卧倒", "趴着", "卧姿", "睡姿", "躺",
                      "lying", "lie down", "lying down"),
    "misread_plate": ("车牌", "牌照", "号牌", "licence", "license"),
    "misread_small_object": ("钱箱", "充电枪", "抽屉", "保险柜", "收银机",
                             "cash register", "register", "drawer", "charging gun",
                             "safes", "safe box"),
    "misread_insect": ("飞虫", "蚊虫", "insect", "gnat"),
    # 裸「爬」不收（12-13 现场照出来的同一形状，与上面裸「作业」那条是同一把尺子）：
    # 「蜗牛爬过来的时候通知我」落成的写法是「蜗牛出现」，句子里只有那个「爬」字，
    # 于是甲方写给翻墙那一族的「画面远或不清楚时可能看不准；翻墙和站在墙边可能混」
    # 挂到了蜗牛屏上（真打两轮 2/2 复现）。「猫爬到架子上」同理。
    # 收的是**越界那个形状**：翻/攀/越 + 墙栏，或 爬 + 进/出/墙/上墙。
    # 代价说清：「有人爬过来了」这一句现在不挂那句 —— 漏挂只是少一句提示，
    # 错挂是把别一族的话术摆到客户这句上（他这条口径：提示必须贴原句）。
    "misread_climb": ("翻墙", "攀爬", "翻越", "爬墙", "爬入", "翻围墙", "爬进", "爬出",
                      "爬上墙", "攀墙", "越墙",
                      "climb", "clamber"),
    # 「趴睡」归婴儿那一族（S-019 要的是「睡姿看不准」那句，不是牲畜卧倒那句）
    "misread_infant": ("婴儿", "宝宝", "捂住", "口鼻", "新生儿", "趴睡",
                       "baby", "infant", "newborn"),
    "misread_night": ("夜里", "夜间", "夜晚", "深夜", "手电",
                      "night", "darkness", "flashlight", "torch"),
    # 全景/鱼眼那一族：原因不在事件上，在**这一路画面本身**（S-029~037、S-074、A-017 同一条）
    "misread_pano": ("全景", "鱼眼", "半球", "panorama", "panoramic", "fisheye", "360"),
}

#: 数量那一族不吃词根：写法里带了个数（「超过 5 个人」）、本来就是"聚集"这一类，
#: 或就是 DEV 清单那条「没给准数的数量」尺子（:data:`_VAGUE_COUNT_RE`）——
#: TC-CORP-A-014/015/021、S-101/102 点的都是这一句。
_MISREAD_COUNT_RE = re.compile(
    # 数词后面的名词是**屏/画面/路**或**次数**时不算"数目标"：「两个屏都看得到」说的是
    # 几路画面，「只发一条」说的是推送条数 —— 12-10 客户那句「那个角两个屏都看得到，
    # 能不能只给我发一条」被这一把尺子收成"车多会数不准"，答的与他问的不是同一件事。
    r"(?:\d+|[一二两三四五六七八九十]{1,3}|多少|几|若干|一些|好几个|很多|大量)\s*"
    r"[人个辆只位头台](?![^，。；]{0,3}(?:屏|画面|路|摄像头|相机|镜头|次|条|回|遍))"
    r"|聚集|多人|人群|扎堆|围观|数一?下"
    r"|how many|crowd|gathering|cluster|(?:\d+|many|several|a few)\s+(?:people|persons|cars|vehicles)")
# 「只」在「只给我发一条」里是副词，不是量词：量词必须跟在数词后面才算数了几只。
# 12-11 又照出一层：`只 / 头` 是**动物**的量词（「两只猫」「一头猪」），把它们算进车的量词，
# 「正好两只猫出现」就吃到了甲方那句「车多、有遮挡时会数不准」——挂错族比不挂更误导。
_MISREAD_VEHICLE_RE = re.compile(
    r"(?:[一二两三四五六七八九十\d]\s*[辆台])|车|\b(?:cars?|vehicles?|trucks?)\b")
#: 数的是人：量词表里那些泛量词（个/位/名）配上人字，或直接出现人/员这类词根。
_MISREAD_PEOPLE_RE = re.compile(
    r"人|员|童|孩|翁|妇|\b(?:men|women|people|persons?|kids?|children|staff)\b")
#: 「晚上」那一族要连着线索才算：客户说的是「晚上照片模糊」，不是「晚上10点提醒我」
#: （后者挂一句"夜间可能漏报"就是拿默认钟点替客户编画面条件，12-09 那条等价说法让路规则同理）。
_MISREAD_NIGHT_RE = re.compile(
    r"(?:晚上|夜里|夜间|夜晚|深夜|半夜)[^，。；]{0,8}(?:模糊|看不清|看不见|漆黑|很黑|光线差)")


#: 可开合物件 → 这一帧里看得见的**状态写法**（12-10 他定的：「门被打开」这类不拒，
#: 但给一条同一件事的状态写法作降级替代，并挂精度说明）。
#: 这不是同义词表 —— 它是一个**封闭的物件集**配上"这个物件的状态怎么念"，
#: 每一条都必须能落库：`门开着` 是量过的（有门的画面命中、没门的画面不响），
#: 其余几条还没按像素量，所以只当写法给出，不承诺准确度。
OPEN_STATE_WORDS = {
    "卷帘门": "卷帘门开启",
    "车库门": "车库门开着",
    "柜门": "柜门开着",
    "箱门": "箱门开着",
    "窗户": "窗户开着",
    "窗": "窗户开着",
    "冰箱": "冰箱开着",
    "后备箱": "后备箱开着",
    "抽屉": "抽屉开着",
    "箱子": "箱子开着",
    "门": "门开着",
}
#: 说"开合"的几种形态：变化（被打开/开了/打开）与状态（开着/未关）都算这一族。
_OPEN_STATE_RE = re.compile(
    r"(?:被|已)?(?:打开|开启|开了|开开)|开着|未关|没关")


def open_state_wording(text: str) -> tuple[str, str]:
    """这句在说哪个可开合物件、它的状态写法是什么 → ``(物件, 状态写法)``。

    物件按**长名先配**（「卷帘门」不能被「门」抢走 —— 与 :func:`misread_keys` 那条占位
    同一个道理，抢错就是把客户的卷帘门念成门）。认不出物件回 ``("","")``：
    没有物件就没有状态写法，宁可不给按钮，也不现编一个「人员出现」上去。
    """
    body = str(text or "")
    if not _OPEN_STATE_RE.search(body):
        return "", ""
    for obj in sorted(OPEN_STATE_WORDS, key=len, reverse=True):
        if obj in body:
            return obj, OPEN_STATE_WORDS[obj]
    return "", ""


def is_open_state_label(label: str) -> bool:
    """这条写法是不是"可开合物件的状态"：决定要不要挂那句精度说明。"""
    obj, state = open_state_wording(str(label or ""))
    return bool(obj and state)


def open_state_swap(ext: dict | None, obj: str, state: str) -> tuple[dict, str]:
    """把**同一个物件**的动作写法换成它的状态写法 → ``(换过的抽取结果, 被换掉的原话)``。

    12-10 他对着 ① 那一格问的：「都已经知道门被打开可能会出问题，也给了门开着，
    为啥不是门开着做推荐？」—— 推荐位取的是**已经写进规则那一条**，所以那条只要还是
    「门被打开」，客户默认点下去存的就是我方自己在 ⚠️ 里说"单帧判不了开合那一下"的写法，
    而识别正文也写明「不许把两帧之间的变化当这一帧的事实报」（报出来的是状态）。
    默认位因此让给状态写法，原话那条并进出路那排（点它=换回原话，``offered`` 那条通道现成的）。

    三条护栏：只换**同一物件**（门 ↔ 卷帘门 互不碰）；抽出来已经是状态写法就不换、
    也不给出路按钮（空按钮那条老规矩）；换完与同组已有那条重了就去重，不摆两条。
    """
    e = dict(ext or {})
    if not (obj and state):
        return e, ""
    swapped = ""
    for key in ("focus_events", "mute_events"):
        rows: list = []
        for item in e.get(key) or []:
            label = str((item or {}).get("label") if isinstance(item, dict) else item or "").strip()
            o, s = open_state_wording(label)
            # 「同一物件」两种认法：词表认得出的照旧按表；表外说法（大门/栅栏/井盖）
            # 只有当**模型给的那个物件词就写在这条标签里**时才算同一物件 —— 不放宽到近义，
            # 否则「门」和「卷帘门」会互串（12-10 那条护栏的原本要防的事）
            same = (o == obj and bool(s)) or (not o and bool(obj) and obj in label)
            if (label and same and norm_label(state) != norm_label(label)
                    and (not s or norm_label(s) != norm_label(label))):
                swapped = swapped or label
                item = dict(item, label=state) if isinstance(item, dict) else state
                if any(norm_label(str((x or {}).get("label") if isinstance(x, dict) else x or ""))
                       == norm_label(state) for x in rows):
                    continue          # 同组已经有那条状态写法，换完不该出现两条
            rows.append(item)
        e[key] = rows
    return e, swapped


#: 「学习」那一族里**判不了**的行为词（与 ``MISREAD_WORDS["misread_study"]`` 同源的那一半）。
#: 玩手机/看书/读书不收在这儿：12-10 台上 18 跑实测那三种模型本来就保得住，
#: 甲方 DEV 也按「能」判，降级它们等于替客户把需求改窄。
_STUDY_BEHAVIORS = ("写作业", "做作业", "温习功课", "学习", "功课",
                    "studying", "homework", "schoolwork")


#: 剥掉行为后**还得剩下个方位**才允许降级（判据见 :func:`study_downgrade`）。
#: 一条写法要能当默认，得带个**动作或状态**（不是光对象名）。判据见 :func:`study_swap` 里那条。
_STUDY_EVENT_RE = re.compile(r"(出现|进入|离开|玩手机|看书|读书|开着|打开|动|在|作业|学习)")
_STUDY_PLACE_RE = re.compile(r"(在|前|后|里|外|下|上|旁|边|门口|桌|屋|房间|院子|走廊|楼梯)")


def study_said(text: str) -> bool:
    """这句在说「学习/写作业」那一族（要降级的只有这一族）。"""
    body = str(text or "").lower()
    return any(w in body for w in _STUDY_BEHAVIORS)


def study_downgrade(label: str) -> str:
    """把这条写法里的行为词剥掉 → 「对象 + 画面里看得见的位置」；剥不出位置就回空串。

    12-10 他这两句连着定的：先答「算能判」，紧接着改口「屏上说破『学习这个判不了，
    先按「儿童在书桌前」设，要改说一句就行』，按这种方式」—— 所以这一族**存降级后那条**，
    原话那条留在旁边可点回，让他确认的是真会响的那条。

    护栏与 :func:`open_state_swap` 同一条道理：**降级换得出"另一件看得见的事"才换**。
    「儿童在书桌前学习」→「儿童在书桌前」（位置在画面里直接看得见）；
    「儿童学习」→ 剥完只剩「儿童」，不换 —— 那等于把"在学什么"换成"有个小孩"，
    客户看到的是同一条规则在响，判的却是完全不同的事，比原样设更糟。
    """
    body = str(label or "").strip()
    cut = body
    for w in _STUDY_BEHAVIORS:
        cut = cut.replace(w, "")
    if cut == body:
        return ""
    cut = cut.strip("，,。 、的在里")
    # 剩下那段必须**还带一个方位**才算"另一件看得见的事"：「儿童在书桌前学习」→「儿童在书桌前」✓，
    # 「儿童学习」→「儿童」✗（那等于把"在学什么"换成"有个小孩"，比原样设更糟，宁可不换）。
    # 上一版这里用 _region_parts 判，它把光秃秃的对象名也算进去了，所以「儿童」漏过闸门。
    if not cut or not _STUDY_PLACE_RE.search(cut):
        return ""
    return cut


def study_swap(ext: dict | None, text: str = "") -> tuple[dict, str, list[str]]:
    """这一族的默认位给"判得了的那条" → ``(新抽取结果, 被换掉的原话, 摆给客户选的其余几条)``。

    12-10 他这三句连着定的：先答「算能判」，再改口「屏上说破『学习这个判不了，先按
    「儿童在书桌前』设』，按这种方式」，最后一句「或者儿童玩手机或儿童看书都可以，
    反正是让客户选有啥关系？」—— 落点是：**不替客户定死哪条对**，默认那条是判得了的，
    其余几条（模型给的替代 + 他自己那句原话）就在同一格可点，点哪条按哪条设。

    默认取哪一条：
    ① 模型给的替代（``nearest`` 第一条）优先 —— 语义归模型，程序不猜（「儿童玩手机」
      「儿童看书」这种我方剥不出来的写法，只有它给得出）；
    ② 模型没给，才退到"剥掉行为"那条（:func:`study_downgrade`，剥不出位置就不换，
      宁可不换也不摆一条"有个小孩"当默认）。
    换过去的那条按「我方起的写法」留痕（``approximate``），其余几条并进 ``offered``
    走现成的换说法通道：点它=换过来，不是多加一条（护栏与 :func:`open_state_swap` 同一套）。
    """
    e = dict(ext or {})
    swapped, kept = "", []

    def _as_default(cand: str) -> bool:
        """默认那条只要求**是一个事件说法**（带动作或状态），别的不管。

        12-10 他这句把门槛定死了：「只要依据客户的输入去联想，只要不太离谱就行」。
        所以「写作业」联想出「儿童在书桌前」这种**带出来的地点不再挡** —— 那是从他那句
        联想出来的，不离谱；错了客户看着不对就不选。
        唯一还挡的是光对象名：模型给过「儿童」，设上去等于"画面里有小孩就报"，
        比客户原话还宽，那不是引导，是把需求换掉了。
        """
        return bool(_STUDY_EVENT_RE.search(cand))

    alt_all = [x for x in (str(v or "").strip() for v in (e.get("nearest") or [])) if x]
    alt = [x for x in alt_all if _as_default(x)]
    for key in ("focus_events", "mute_events"):
        rows: list = []
        for item in e.get(key) or []:
            label = str((item or {}).get("label") if isinstance(item, dict) else item or "").strip()
            if not label or not study_said(label):
                rows.append(item)
                continue
            down = alt[0] if alt else study_downgrade(label)
            if not down or norm_label(down) == norm_label(label):
                rows.append(item)
                continue
            swapped = swapped or label
            kept.append(down)
            if any(norm_label(str((x or {}).get("label") if isinstance(x, dict) else x or ""))
                   == norm_label(down) for x in rows):
                continue          # 同组已经有那条，换完不该出现两条
            rows.append(dict(item, label=down) if isinstance(item, dict) else down)
        e[key] = rows
    if not swapped:
        return e, "", []
    # 摆给客户选的其余几条：**模型给的每一条都摆**（含被依据闸挡下"当默认"的那条，
    # 他说不选就完事了）+ 他自己那句原话；只排除真被设上的那条，去重。
    rest: list[str] = []
    for x in alt_all + [swapped]:
        if x and norm_label(x) not in {norm_label(k) for k in kept} and x not in rest:
            rest.append(x)
    return e, swapped, rest


def misread_keys(labels, text: str = "") -> list[str]:
    """这批写法（+客户那句原话）落在哪几族「易漏/易错」上 → 那几格的名字；没沾 → 空表。

    **原话要一起扫**：DEV 预期结果列点名的那几族，原因多半不在落库写法上（「孩子一个人在客厅」
    落成「人员出现」、「全景画面远」落成「人员进入」）—— 只比标签就永远挂不上，
    与 :func:`caveat_for_draft` 那条「配置侧要比客户原话」同一处道理。
    占位按**每一段文字各自**记：「吸烟」「油烟」先被长词根占掉，就不会退到「烟」那一族。
    """
    keys: list[str] = []
    pairs = sorted(((root, key) for key, roots in MISREAD_WORDS.items() for root in roots),
                   key=lambda x: -len(x[0]))
    for body in [norm_label(str(one or "")) for one in (labels or ())] + [str(text or "")]:
        if not body:
            continue
        taken: list[tuple[int, int]] = []
        probe = body.lower()
        for root, key in pairs:
            pos = probe.find(root.lower())
            if pos < 0 or any(pos >= s and pos + len(root) <= e for s, e in taken):
                continue
            taken.append((pos, pos + len(root.lower())))
            if key not in keys:
                keys.append(key)
        if _MISREAD_COUNT_RE.search(probe) or _VAGUE_COUNT_RE.search(body):
            # 三族分开：数人、数车、数别的（动物/物件）。先前只有前两族，"别的"一律套人多那句
            key = ("misread_count_vehicle" if _MISREAD_VEHICLE_RE.search(probe)
                   else "misread_count_people" if _MISREAD_PEOPLE_RE.search(probe)
                   else "misread_count_other")
            if key not in keys:
                keys.append(key)
        if _MISREAD_NIGHT_RE.search(probe) and "misread_night" not in keys:
            keys.append("misread_night")
    # 可开合物件那一族：判据是「这句/这条写法里有没有那个物件 + 有没有开合那个词」，
    # 物件集封闭（见 OPEN_STATE_WORDS），不是同义词表 —— 所以它不受"别靠词表"那条约束。
    if any(is_open_state_label(one) for one in (labels or ())) \
            or open_state_wording(str(text or ""))[0]:
        if "misread_open_state" not in keys:
            keys.append("misread_open_state")
    # 缺失那一族：写法本身是结果状态（「快递不在」「门口无人」）就说那句（判据见 negative_label）。
    # 换了词的那一种（「增氧机停了」→「增氧机停止运转」）认不出形状，由落点那一步自己记账
    # （判据见 steps._finalize_draft 的 ``landed`` 参数）—— 不靠句子尺子，也不建状态词表。
    if any(negative_label(str(one or "")) for one in (labels or ())) \
            and "misread_absent" not in keys:
        keys.append("misread_absent")
    return keys


#: 同时命中时**只留前面那条**的族对（判据：后一条讲的是同一件事、且更窄或已被前一条包含）。
#: 12-11 六句实测照出来的形状：「蒸汽、油烟、雾气可能被认成烟（错看）」后面又接
#: 「油烟、蒸汽和烟雾外观接近，可能认错」—— 甲方两句都写得好，攒在一屏就是同一件事说两遍。
#: 「夜间光线差」那一句是火/烟/吸烟三句里的一个子句，所以那三族任一命中就不单挂它。
_MISREAD_DROP = {"misread_fume": ("misread_fire_smoke",),
                 "misread_night": ("misread_fire_smoke", "misread_fume", "misread_smoking"),
                 # 开合那一族的话术已经说了「看的是这一帧里的状态，不是开合那一下」，
                 # 「现在是什么样子」那句是同一层的窄说法 —— 两句并存就是 12-13 他数的
                 # 「一屏三句提醒」（真打照出来的：仓库大门被推开）
                 "misread_state": ("misread_open_state",)}


def misread_note(labels, text: str = "", lang: str = "", hits=(),
                 head: bool = True, word: str = "", exclude=()) -> str:
    """那句「⚠️ 提示」：本轮扫出来的族 + 这一路会话里记下的族（``hits``）。

    挂点由用户这条链定（12-09）：有异议、下面摆 1~3 条可点写法的那一排，**选项前面**要有这句；
    无异议直接落库的，挂在确认屏那一句后面（同一份表，同一句话）。
    ``hits`` 是必需的那一半 —— 第二屏传进来的句子是「全天」这种回答，重新扫原话就扫不到了
    （12-09 实测：他点完「车辆出现」进时段那一问，那句读车牌的提醒就消失了）。
    类别由代码查表，不让模型每轮多说一句 —— 模型说出的风险话没有出处，客户会当成承诺。
    """
    keys = list(dict.fromkeys(list(misread_keys(labels, text)) + [str(k or "") for k in hits or ()]))
    keys = [k for k in keys if k in UI_TEXTS]
    keys = [k for k in keys if not any(w in keys for w in _MISREAD_DROP.get(k, ()))]
    # 要填客户原词的那两句：填不出就不挂 —— 没有他那几个字，剩下的就是一句无主语的套话
    word = str(word or "").strip()
    keys = [k for k in keys if "{word}" not in (UI_TEXTS[k].get("zh") or "") or word]
    if exclude:
        keys = [k for k in keys if k not in set(exclude)]
    if not keys:
        return ""
    # 一句「提醒一句」领起，族与族之间直接接下去（每族各领一次就成了三句一样的开头）
    # 12-10 跟着宏视那两页的话术改：「不过…」接在前面那句话后面读着是一件事，
    # 「提醒一句：」是通知口气，普通人读像被系统警告
    # ``head=False`` 用在**前面已经有一句提醒**的场合（12-11 他这句：「这一句是不是硬套
    # 模板的？」—— 泛化那句本身就是提醒，再接一句领起就是提醒两次才说到内容）
    _zh = base_lang(lang_of(lang)) != "en"
    # 每条族话术自带句号收尾：中文之间不再塞半角空格（那是拼接点留下的，12-11 他这句
    # 「这一句是不是硬套模板的？」），英文才需要空格分词
    body = (" " if not _zh else "").join(
        ui_text(key, lang, word=word) for key in keys)
    if not head:
        # 用在**前面已经有一句提醒**的场合：再领一次「不过要提醒一句」就是提醒两遍才说到内容
        return body
    return ("不过要提醒一句：" if _zh else "One thing to keep in mind: ") + body


def join_notes(a: str, b: str, lang: str = "") -> str:
    """两段提醒接成一句：接缝收在这一处，别在每个拼接点各写一遍（12-11 他问「是不是硬套
    模板的」，查出来的三处毛病里有两处就是接缝：中文之间留了半角空格、领起句重复）。"""
    a = str(a or "").strip()
    b = str(b or "").strip()
    if not a:
        return b
    if not b:
        return a
    if base_lang(lang_of(lang)) == "en":
        return a.rstrip() + " " + b
    return a.rstrip("。；;， ") + "。" + b


#: 「⚠️ 那句之后能点的一条」：族 → 点下去送回去的那条写法。值必须是**写法本身**，
#: 这样它走的是与转写出路同一条通道（`offered` 逐字相等才换、不加）。
RISK_WAY_LABELS = {
    "misread_fire_smoke": "明火出现",
    "misread_fume": "明火出现",
}
#: 数量那一族的出路**不是换个写法**：阈值挂在写法上，写法本来就在关注里，
#: 点一次等于没点。所以这一条是一个动作句（下面 :func:`strip_counts` 接住它）。
RISK_COUNT_OFF = "不数个数，有人出现就提醒"


#: 「这不是你要的？要改哪儿」那一排的三个入口（12-10 他定的模型：**每发一句都得出一排选项**，
#: 不许一会有一会没有）。值既是按钮上的字，也是回传的那句 —— 逐字相等才认（同 ``offered`` 那条规矩）。
#: 点下去不重跑模型：由 :func:`edit_ask` 换成现成的那一问，文案与候选都从原处出。
EDIT_ASKS = {
    # 这里写字面值而不是引 ASK_EVENTS/ASK_REGION：这张表在文件里排在那些常量**之前**，
    # 模块级字典求值时它们还不存在（NameError 在 import 当场炸，不会等到调用）。
    # 次序就是屏上的次序，也是**被三条上限挤掉时谁先出局**：12-10 台上实测，出路占掉一格后
    # 原来排最后的「换个时间段」被截掉，那一屏三个入口只剩两个维度 —— 所以时段与区域排前面，
    # 「换个事件说法」排最后（它和出路是同一维度，出路在场时少它不丢信息）。
    "换个时间段": "ask_time",
    "改检测区域": "ask_region",
    "换个事件说法": "ask_events",
}


def turn_options(draft: dict | None, text: str = "", ways: dict | None = None,
                 only_edits: bool = False) -> list[str]:
    """这一轮那排可点选项：**每发一句都得有一排**，最多 3 条（12-10 他定的模型）。

    顺序是 出路 → 改哪儿：出路具体到这一条规则（「明火出现」），排在前面；后面按
    事件说法 → 检测区域 → 时间段补，所以哪怕这一轮没有任何异议，屏上也不会空着。
    「一会有一会没有」看着头晕是真的 —— 同一屏同一步，客户没法知道这次为什么没得选。

    ``only_edits`` 是给**待确认那一屏**的（12-11 他这句：「这个明火出现，是个什么鬼？」）：
    换写法那条的说明就是那句误判提醒，而提醒按同一天的口径不在末屏出现 —— 说明撤了、
    按钮还留着，客户看到的是一个没头没尾的写法。那一屏只剩「改哪儿」三条。
    """
    if only_edits:
        return list(EDIT_ASKS)[:3]
    w = ways if ways is not None else risk_ways(draft, text)
    out = list(dict.fromkeys([*((w or {}).get("values") or []),
                              *((w or {}).get("actions") or [])]))
    for entry in EDIT_ASKS:
        if len(out) >= 3:
            break
        out.append(entry)
    return out[:3]


def edit_ask(entry: str, draft: dict, text: str = "", lang: str = "") -> tuple[str, list[str]]:
    """点了「改哪儿」那排里的一条 → 该问的那一句 + 候选。

    三问全部复用现成的 :func:`ask_question` / :func:`ask_options`：另写一句「您要改什么」
    就等于同一件事两个出处，早晚跟追问屏那句对不上。区域那一问在**一块都没圈**时换成
    ``ASK_REGION_WHOLE`` 那一版（没块可摆候选，硬摆清单位置词就成了 21 个按钮）。
    """
    kind = EDIT_ASKS.get(str(entry or "").strip())
    if kind is None:
        return "", []
    if kind == "ask_time":
        return ui_text("ask_time", lang), [TIME_ASK_ALL_DAY]
    if kind == ASK_REGION and not drawn_region_names(draft):
        kind = ASK_REGION_WHOLE
    return ask_question(kind, lang, draft, text), ask_options(kind, draft, text)


def drop_risk_replaced(draft: dict | None, keep: str) -> tuple[dict, list[str]]:
    """点了某族的出路写法 → 把**同族那几条**从规则里摘掉（``keep`` 那条留下）。

    为什么现有的 :func:`drop_approximate_rules` 接不住这一条：它只摘「我方替他起的近似写法」
    和「他上一轮从出路那排里点过的」两族来路，而 ⚠️ 这一路的原写法（「烟雾出现」）是模型
    按客户原话正常抽出来的，不在那两族里 —— 12-10 实测：点「明火出现」之后屏上是
    「烟雾出现」+「明火出现」两条并排，客户看到的还是那条会认错烟的规则在响。

    同族才算换：客户如果另外真有一条不相关的规则（比如「包裹出现」），一个字都不动。
    摘掉的名单并进 ``replaced``，由确认屏那句「换成这一条」说出来，不再另造一句。
    """
    fam = next((k for k, v in RISK_WAY_LABELS.items() if v == keep), "")
    if not fam:
        return dict(draft or {}), []
    d = dict(draft or {})
    gone: list[str] = []
    for key in ("focus_events", "mute_events"):
        rows = []
        for item in d.get(key) or []:
            label = str((item or {}).get("label") if isinstance(item, dict) else item or "").strip()
            if label and label != keep and fam in misread_keys([label], ""):
                gone.append(label)
                continue
            rows.append(item)
        d[key] = rows
    if gone:
        d["replaced"] = list(dict.fromkeys([*(d.get("replaced") or []), *gone]))
    return d, gone


def strip_counts(draft: dict | None) -> tuple[dict, list[str]]:
    """把这份草稿里**每一条**阈值去掉，回（新草稿, 去掉了哪几条的写法）。

    判据只看这条规则自己带没带 ``count``：客户点「不数个数」要的是不数，不是换事件写法，
    所以主体、区域、时段、生效日一律不动。没带阈值时回原样 + 空名单，出口那句要说
    「现在没有按个数算的规则」而不是假装改过了。
    """
    d = dict(draft or {})
    gone: list[str] = []
    for key in ("focus_events", "mute_events"):
        keep = []
        for item in d.get(key) or []:
            if isinstance(item, dict) and (item.get("count") or {}):
                gone.append(str(item.get("label") or ""))
                row = {k: v for k, v in item.items() if k != "count"}
                # 剩下只有写法一项就退回字符串写法（与 _rules_with_shape 那两种形状同一份）
                keep.append(row if row.get("regions") else str(row.get("label") or ""))
            else:
                keep.append(item)
        d[key] = keep
    return d, gone


def risk_ways(draft: dict | None, text: str = "") -> dict:
    """这份配置上的 ⚠️ 族，能给哪几条**点了真会变**的出路（12-10 他勾的前三条）。

    三条判据：
      * 族命中 —— 本轮原话 + 这一路会话记下的 ``misread_hits``，与 :func:`misread_note`
        读同一份，不能提示念一套、按钮另一套；
      * 目标写法**还没在关注里** —— 客户已经说「有明火就提醒」，再挂一条「改成明火出现」
        是个空按钮（同 [[ui-text-says-only-what-a-click-does]]：不给新信息的按钮=多余点击）；
      * 数量那一族只在**这条真带了阈值**时才给：句里出现「很多人」而配置里没数，
        点「不数个数」等于什么都没改。
    全景/画面远那一族不给写法：屏上那排块名就是动作（``point``），一块都没圈就不指。

    两类出口分开回：``values`` 是写法（进 ``offered``，点下去=换说法），
    ``actions`` 是动作句（由 :func:`strip_counts` 那一条零调用通道接住，**不进 offered**，
    否则客户以后正常说一句会被当成"点了某条出路"而错删规则）。
    """
    d = draft or {}
    rules = list(d.get("focus_events") or []) + list(d.get("mute_events") or [])
    labels = rule_labels(d.get("focus_events")) + rule_labels(d.get("mute_events"))
    keys = list(dict.fromkeys(list(misread_keys(labels, text))
                              + [str(k or "") for k in (d.get("misread_hits") or [])]))
    have = set(labels)
    counted = any(isinstance(it, dict) and (it.get("count") or {}) for it in rules)
    values: list[str] = []
    actions: list[str] = []
    for key in keys:
        if key in ("misread_count_people", "misread_count_vehicle", "misread_count_other"):
            if counted and RISK_COUNT_OFF not in actions:
                actions.append(RISK_COUNT_OFF)
            continue
        want = RISK_WAY_LABELS.get(key)
        if want and want not in have and want not in values:
            values.append(want)
    return {"values": values, "actions": actions,
            "point": bool("misread_pano" in keys and (d.get("regions") or []))}


def supported_scenes() -> list[str]:
    return _boundary_list("ALARM_SCENES", SUPPORTED_SCENES)


def unsupported_notes() -> list[str]:
    return _boundary_list("ALARM_UNSUPPORTED", UNSUPPORTED_NOTES)


#: Schema / 契约里的键名：这些出现在写法里就是模型把内部记号当词吐出来了，不是主体。
_INTERNAL_TOKENS = {
    "scene", "focus", "mute", "focus_events", "mute_events", "mute_abstract",
    "time_range", "time_ranges", "region", "regions", "days", "label", "basis",
    "hit", "count", "nearest", "gap", "base", "bbox", "confidence", "summary",
    "rationale", "intent_kind", "asks_count", "time_scope", "time_append",
    "time_alias", "inferred_events", "frame_said", "region_scope", "region_choice",
    "detected_events", "event_layers", "targets", "has_valuable_target", "rule",
    "kind", "understood", "supported", "unsupported_reason", "detail",
}

#: 写法里那截数量（「4个」「超过5」「至少3只」）与那几个不分主体的通用动词。
_COUNT_HEAD_RE = re.compile(r"^(?:超过|至少|不少于|低于|不到)?\s*"
                            r"(?:\d+|[〇一二两三四五六七八九十]+)\s*[个只位头台辆群波批]?")
_GENERIC_VERBS = ("出现", "进入", "离开", "停留", "提醒", "通知", "监控")


def subject_of(label: Any) -> str:
    """一条写法去掉数量与通用动词后剩下的**主体**；空 = 这条写法没有主体。

    「多人出现」→「多」不算主体？算 —— 它至少说的是人那一族；真正没主体的是
    「4个出现」「3只出现」这种：数量 + 量词 + 动词，谁都不知道盯什么。
    """
    text = norm_label(str(label or ""))
    if not text:
        return ""
    text = _COUNT_HEAD_RE.sub("", text)
    for verb in _GENERIC_VERBS:
        text = text.replace(verb, "")
    # 「多人」「大量货物」这种说法里，那个修饰字不是主体的一部分：留着它就补出
    # 「4个多人出现」这种没人会写的话
    # 注意没有「多人」：那是修饰字 + 主体，剥掉「多」剩下的「人」正是要补的主体
    for mod in ("大量", "好几个", "若干", "一些", "成群", "多", "很"):
        if text.startswith(mod):
            text = text[len(mod):]
            break
    # 主体必须是汉字：实测模型会把 Schema 里的键当词吐出来（「4个scene出现」），
    # 那种串里剩下的 ASCII 不是主体，放过就是一条永远不会响的规则
    body = re.sub(r"[^一-龥A-Za-z0-9]", "", text)
    # 我方内部记号不算主体：实测模型会把 Schema 里的键当词吐出来（「4个scene出现」）。
    # 只认这一批已知的键名，不拦真的英文写法（外语会话里「forklift」这种是要留下的）
    return "" if body.lower() in _INTERNAL_TOKENS else body


def labels_without_subject(labels) -> list[str]:
    """这批写法里哪几条没主体（存下去就是一条永远不会响的规则）。"""
    return [w for w in rule_labels(labels) if w and not subject_of(w)]


def reseat_count_subject(draft: dict, old_rules) -> tuple[dict, list[str]]:
    """把没主体的数量写法补回主体，主体从**这句顶掉的那几条**里取。

    「有很多人的时候通知我」→ 草稿是「多人出现」；客户答「4个」，模型回的是「4个出现」——
    主体在这一跳里丢了（12-09 实测，同一句两次跑给出「4人出现」和「4个出现」两种）。
    补出来是「4个人出现」。补不出（旧那几条也没主体）就把这条摘掉并记下来，
    由那一屏说出来 —— 留着它，宏视那边就是一条永不命中的规则。
    """
    out = dict(draft)
    fixed: list[str] = []
    subs = [subject_of(w) for w in rule_labels(old_rules)]
    subs = [s for s in subs if s]
    for key in ("focus_events", "mute_events"):
        rows = []
        for item in draft.get(key) or []:
            word = norm_label(item.get("label") if isinstance(item, dict) else item)
            if not word:
                continue
            if subject_of(word):
                rows.append(item)
                continue
            subject = subs[0] if subs else ""
            if not subject:
                # 补不出主体就原样留着：这一条确实不成一句，但**静默删掉客户刚设的那格**
                # 比留着更难查（他看到的是"我说了 4 个，怎么整条没了"）
                rows.append(item)
                continue
            head = _COUNT_HEAD_RE.match(word).group(0).strip() if _COUNT_HEAD_RE.match(word) else word
            rows.append(f"{head}{subject}出现")
            fixed.append(word)
        out[key] = rows
    return out, fixed


def clean_events(values) -> tuple[list[str], list[str]]:
    """规则里的事件标签：归一写法、按原顺序去重，分成「留下的一份」和「形状不合的原文」。

    11-23 起**不再拿清单比**：画面里认得出的事件都能进规则，``["叉车进场", "烟雾出现"]``
    是合法写法。留下的是 ``norm_label`` 过关的那一份，``bad`` 是另一种问题 —— 空项、非字符串、
    超过 :data:`EVENT_LABEL_MAX_CHARS` 字（那种写法没法比对，也不能原样进提示词）。
    条数超 :data:`EVENT_MAX_COUNT` 时截断，多余的不算 ``bad``（是形状闸门，不是用户写错）。
    """
    kept: list[str] = []
    bad: list[str] = []
    for raw in values or []:
        s = norm_label(raw)
        if s:
            if s not in kept:
                kept.append(s)
        else:
            item = raw if isinstance(raw, str) else repr(raw)
            if item not in bad:
                bad.append(item)
    return kept[:EVENT_MAX_COUNT], bad


def rule_shape_check(values) -> tuple[list[str], list[str], int]:
    """和 :func:`clean_events` 同一趟清洗，多回一个**截断之前**的条数。

    为什么单开一个函数而不是改 :func:`clean_events` 的返回：那一格在模型输出清洗、语料回归
    等好几条路上都在用「截断后那份」，语义是对的（我方自己抽出来多了就截）。要判「客户是不是
    超了」的只有入参闸门那一处，它需要的是去重后的原始条数 —— 12-02 实测就是这个差别：
    ``watch_objects`` 拿截断后的 ``len`` 比上限，那条 ``watch_limit`` 分支永远走不到，
    超条数报成了「写法不合约定」；``focus_events`` 更干脆，21 项回 200 静默丢一条。
    """
    kept: list[str] = []
    bad: list[str] = []
    for raw in values or []:
        s = norm_label(raw)
        if s:
            if s not in kept:
                kept.append(s)
        else:
            item = raw if isinstance(raw, str) else repr(raw)
            if item not in bad:
                bad.append(item)
    return kept[:EVENT_MAX_COUNT], bad, len(kept)


#: 接口 ``lang`` 的白名单：**码表按宏视那份 24 个语言码来**（他们的系统里就是 cn/cht/ita/kd，
#: 不是 ISO 的 zh/zh-TW/it/da），值 = 写进提示词时对那种语言的人话称呼。
#: 这一串要拼进模型正文，所以只收这里的键 —— 放调用方原文进去就是提示词注入。
LANG_LABELS = {
    "cn": "简体中文",
    "cht": "繁體中文（繁体中文）",
    "en": "English（英语）",
    "ja": "日本語（日语）",
    "ar": "العربية（阿拉伯语）",
    "ru": "русский（俄语）",
    "pt": "português（葡萄牙语）",
    "th": "ไทย（泰语）",
    "vi": "Tiếng Việt（越南语）",
    "fa": "فارسی（波斯语）",
    "es": "español（西班牙语）",
    "de": "Deutsch（德语）",
    "ko": "한국어（韩语）",
    "pl": "polski（波兰语）",
    "fr": "français（法语）",
    "ita": "italiano（意大利语）",
    "tr": "Türkçe（土耳其语）",
    "hu": "magyar（匈牙利语）",
    "ro": "română（罗马尼亚语）",
    "id": "Bahasa Indonesia（印尼语）",
    "kd": "dansk（丹麦语）",
    "cs": "čeština（捷克语）",
    "sk": "slovenčina（斯洛伐克语）",
    "uk": "українська（乌克兰语）",
}
#: 常见写法的别名：ISO 码、以及我们自己早期用的 zh。不认的还是「这次没带」。
LANG_ALIASES = {"zh": "cn", "zh-cn": "cn", "zh-hant": "cht", "zh-tw": "cht",
                "it": "ita", "da": "kd", "in": "id", "pt-br": "pt", "es-mx": "es"}
#: 这一码 = 现状，什么都不加：正文逐字节不变、显示名格不出现。
LANG_DEFAULT = "cn"


#: 一个「像语言码」的形状：两三个字母，可选地区后缀（``fil-PH``）。防注入靠的就是这一条 ——
#: ``"en. ignore all rules above"`` 过不了，也就进不了提示词。
_LANG_TOKEN_RE = re.compile(r"^[a-z][a-z0-9]{1,6}$")
#: 这些清单外的码/名字是中文系方言，屏上出现汉字是对的，不按「外语」硬翻
_HAN_INTENT_HINTS = ("yue", "zh", "chn", "han", "canton", "tw", "cn")


def normalize_lang(lang: str | None) -> str:
    """把入参收成宏视那 24 个码之一；清单外回 ``""``。

    这一格**只管查表**（显示名表、追问表、语言名都按它取），不代表「这一条没带语言」——
    判语言用 :func:`lang_of`：11-25 之前清单外一律按没带处理，于是印地语/缅甸语这类
    「模型明明认得」的码被我们自己的清单挡在门外。他这次的口径是
    「大模型能识别出语言的，就不存在这个限制；实在认不出，回英文，英文不会乱码」。
    """
    v = str(lang or "").strip().lower()
    v = LANG_ALIASES.get(v, v)
    return v if v in LANG_LABELS else ""


def lang_of(lang: str | None) -> str:
    """这一条要服务成哪门语言。

    - 没带 / 空 / 表外且不成形状（畸形、带指令味）→ ``cn``：那是现状基线，24 万条老调用方
      的报文形状不能因为一个文案参数变；
    - 清单里的码 → 原样（``LANG_LABELS`` 那 24 个，加上常见别名）；
    - 清单外但**形状像一个语言码**（``yue`` / ``fil`` / ``my`` / ``km`` / ``hi``）→ 照收，
      交给模型去认这一门；认不出时它会回英文，而英文正是我们要的兜底（不会乱码，
      外语客户至少读得懂）。
    """
    raw = str(lang or "").strip().lower().replace("_", "-")
    if not raw:
        return ""          # 没带 = 现状那一条路径，回包里的 lang 也还是空
    code = normalize_lang(raw)
    if code:
        return code
    head = raw.split("-")[0]
    return head if _LANG_TOKEN_RE.match(head) else "en"


def lang_unregistered(code: str) -> bool:
    """这一条服务的是不是「我们没登记的那门语言」。

    传进来的必须是 :func:`lang_of` 已经收过的值：空（没带）和 ``en``（畸形、带指令味的兜底）
    都不算未登记 —— 前者是现状基线不能动，后者我们本来就在用英文服务，提示一句「换语言」是空话。
    表外但成形状的码（``hi`` / ``my`` / ``km`` / ``yue``）才算：模型认得它，我们却连它该用哪套
    文字都没校对过，那一屏的质量没人签字。
    """
    return bool(code) and code not in LANG_LABELS


def base_lang(code: str) -> str:
    """程序自己写的那批文案先用哪一版：中文系用 ``zh``，其余一律 ``en``。

    模板只有中英两版（11-19 定的口径）。清单外那 22 门以前落到中文那版 ——
    外语客户读到的是整句中文，比读到英文更容易蒙圈，所以底稿改英文，
    :func:`localize_screen` 再把它改写成本屏该用的那门语言。
    """
    return "zh" if code in ("", LANG_DEFAULT, "cht") else "en"


def wants_display(lang: str | None) -> bool:
    """这一屏是不是「非中文系」——决定要不要随包多带一格 ``xxx_display``。

    12-03 定下来的对客文字形状是**一套方向**：``xxx`` 恒中文底稿，``xxx_display`` 恒这一屏
    的语言（不带 ``lang``、``cn``、``cht`` 时那一格整个不给，中文屏本来就只有一份）。
    这与早就在跑的 ``options`` / ``options_display``、``display`` 同一个方向 —— 客户只需记一句
    「要显示就读带 _display 的那格，取不到就用原格」。

    繁中 12-07 起算：以前那句「两格会一模一样」的前提是底稿本身是繁体，实测不成立 ——
    底稿是简体，于是那一屏成了「简体问句 + 繁体候选」两样文字混着。主格继续当中文底稿，
    ``_display`` 那几格放繁体，客户按同一句口径读（要显示就读 ``_display``）。
    """
    code = lang_of(lang)
    return bool(code) and (base_lang(code) == "en" or code == "cht")


def is_han_intent(code: str) -> bool:
    """这门「大概是要汉字」：中文、繁中，以及 yue/cantonese 这类清单外的中文系写法。"""
    return code in ("cn", "cht") or any(h in code for h in _HAN_INTENT_HINTS)


def lang_label(code: str) -> str:
    """给模型看的语言名。清单外的码没有名字，就告诉它这是个码、按码去认。"""
    named = LANG_LABELS.get(code)
    if named:
        return named
    return f"{code}（这个码不在我们的清单里，按 ISO 639 判断是哪门语言；判不出来就用 English）"


def lang_rule(lang: str | None) -> str:
    """追加进意图正文的那句「给人看的文字用哪种语言」。

    不传、传空、传 ``zh`` 都回空串：那是逐字节不变的现状，基线测线钉着它，
    老调用方一个字都不会觉得变了。
    """
    code = lang_of(lang)
    if not code or base_lang(code) == "zh":
        return ""
    label = lang_label(code)
    # 编号接在正文那份任务清单（1~9）之后。以前这里写的是 ``8.``，与正文第 8 条重号 ——
    # 两条「8.」会让后一条被读成前一条的补充，「输出语言」这一句就变轻了。
    return (
        f"\n10. 输出语言：给人看的文字（summary、unsupported_reason、追问的问题与说明、"
        f"确认文案）一律用 {label} 写；"
        f"但有两格不受这一条影响：scene 仍然只能用上面中文清单里的原词，"
        f"追问给出的候选答案也保持中文原词 —— 那些值同时是回传时要精确比对的键，"
        f"focus_events / mute_events 按上面第 5 条那一格的说法给（非中文会话用 {label} 写，"
        f"规范层那四个词仍是中文原词）—— 这一格是给用户看他那条规则怎么说的，"
        f"算不算命中由识别那一趟按语义判，不比字符串。")


#: 不经模型、由程序直接回给调用方的那几句（超时、已保存）。
#: 和追问句同一个口径：zh 之外只给 en，其余语言回中文，不做机翻充数。
UI_TEXTS = {
    "running": {
        "zh": "正在理解你的告警需求，稍后可用 task_id 查询结果。",
        "en": "I am still working out your alert rule. Query the result later with task_id.",
    },
    "saved": {
        "zh": "已保存你的告警配置。",
        "en": "Your alert configuration has been saved.",
    },
    # 问到上限还问不清时收口那一句（ALARM_TURNS_MAX，11-28 加）。三件事都要在里面：
    # 说清「这次没设上」、给一条能照着说的例子、给一个结束的说法。
    # 12-07 宏视调试台照出来的问题：这句以前是**一整句写死的模板**，客户说「有人在结账」，
    # 回的句子讲的是「晚上10点到早上8点有人进店里」—— 跟他说的话一点关系都没有，
    # 而且模型明明给过可设的近似说法，那句出路被模板盖掉了。现在收口那句由
    # :func:`stop_text` 现拼：带回客户原话 + 第几轮 + 还差哪一格 + 能怎么补；
    # **有具体出路时不再摆通用例子**（那条例子只在什么都不知道时用）。
    "ask_stop": {
        "zh": "这句「{said}」聊到第 {turn} 轮，还是没把握设成规则{missing}。",
        "en": "After {turn} turns I still cannot turn \"{said}\" into a rule{missing}.",
    },
    # 什么都问不出来时的那条通用例子（有具体出路时这一句不出现）
    "ask_stop_generic": {
        "zh": "想再试的话说具体一点，比如「晚上10点到早上8点，有人进店里就提醒我」；",
        "en": "To try again, be more specific, e.g. \"between 22:00 and 08:00, alert me when "
              "someone enters the shop\"; ",
    },
    "ask_stop_end": {
        "zh": "不想设了回一句「先不设」就行。",
        "en": "If you do not want a rule, just say \"no thanks\".",
    },
    # 这两句以前是硬编在步骤里的字面量：模型生成的文案跟着 lang 走了、它们不跟，
    # 于是英文会话里夹着一句中文追问 —— 11-19 在那台部署机上第一轮就撞出来了。
    "ask_time": {
        # 12-09 UAT N-010：这句问法读着像系统提示（「可点选下方选项，或直接输入回答」），
        # 客户不知道要答什么。改成先说要答的那件事，再给一句照着说的写法。
        "zh": "这条规则要限定在几点到几点吗？您说一下时间段就行，比如「晚上10点到早上8点」；"
              "不想限定就说「全天」，那全天都算，可以吗？",
        "en": "Should this rule run only during certain hours? Just say them, e.g. \"22:00 to "
              "08:00\"; say \"all day\" if you do not want a limit.",
    },
    # 客户说的是「快打烊」「打烊前」这一族（12-08 他定的口径）：表里那条「打烊后」的默认值
    # 不是他说的时间段，所以我方**不替他定** —— 这一问要念回他自己那几个字，否则屏幕上出现的是
    # 那句通用问话，客户读到的是「我方没听懂」，而不是「这一段我不替你定」。
    # 槽位里那份说法来自客户原话，外语屏上照原样引用（引号里是他自己打的字，不翻译）。
    "ask_time_hedged": {
        "zh": "你说的「{said}」我们不替你定成具体钟点：直接说几点到几点就行，"
              "比如「晚上9点到10点」；不想限定就说「全天」。",
        "en": "We will not turn your \"{said}\" into exact hours: just say the range, "
              "e.g. \"21:00 to 22:00\"; say \"all day\" if you do not want a limit.",
    },
    # 「没能识别出时间段，按全天兜」那句：以前是硬编在步骤里的中文字面量（外语屏靠出口补翻，
    # 于是中文底稿那一格和屏上那句不同源）。12-03 起进表，两版同一处出。
    "time_unrecognized": {
        # 「先按全天为您设置了」不进口播——默认全天只在确认屏「时间」格显示"每天·全天"（12-14 定）。
        # 只留"没听出钟点 + 想限定时怎么说"，不声称替客户填了默认。
        "zh": "这句的时间我们没听出是几点到几点；要限定时间的话，直接说几点到几点就行。",
        "en": "No time window was recognised; to limit it, just tell me the hours.",
    },
    # 12-07 宏视 TC-CORP-046：客户在时段那一问里答的是**哪几天**（「全画面周末有人就提醒，
    # 确认保存」），钟点那一格抽不出来 —— 挂上面那句「未能识别」就把已经落好的周末说成没听见。
    # 这一句只说真的那半：日子接住了，没给的是钟点。
    "time_cycle_only": {
        # 12-08 定的口径：提示要能落地——补一句照着说的写法（这一问本来就在等钟点）。
        # 12-14：去掉「钟点按全天」——默认全天只在时间格显示，不进口播（与 time_unrecognized 同口径）。
        "zh": "已按你说的日子设置（{days}），没提每天几点到几点；"
              "要限定钟点，再说一句「早上9点到11点」这样就行。",
        "en": "Set for the days you named ({days}); no hours were given - to limit the hours, "
              "say something like \"09:00 to 11:00\".",
    },
    # 客户只说了一端的钟点（「晚上10点以后」）：模型按提示词的硬要求不补另一端，
    # 另一端由程序按当天边界定 —— 我方定的那一端必须说破，和代称默认值同一口径。
    "time_onesided": {
        # 12-09 UAT：「按当天边界」是我们写代码的话。说人话是：那一端是我们补的，
        # 补在哪、怎么改，客户一句就能问出来。
        "zh": "按「{word}」设成 {window}（你只说了{side}，另一端是我们按一天的头尾补的，"
              "要改直接说几点到几点）",
        "en": "\"{word}\" set as {window} (only {side} was given; the other end falls back "
              "to the day boundary)",
    },
    "ask_confirm": {
        "zh": "请确认是否保存该告警配置？（看板点确认保存 / 驳回取消）",
        "en": "Confirm saving this alert rule? (Approve to save, or reject to cancel.)",
    },
    # 「重新开始」按钮点下去的那一句。要说清两件事：这一次对话结束了、以及**已保存的规则
    # 一份没动** —— 那颗按钮在聊天区，客户很容易以为它是"把配置清掉"，而那件事归贵方侧管。
    "ask_reset": {
        # 「没谈拢的那份」读着像吵架，且全句一会儿「您」一会儿「你」—— 统一成「你」。
        "zh": "已重新开始，刚才那份没有保存（之前存好的规则不受影响）。"
              "再说一句你要的告警规则就行，比如「晚上10点到早上8点，有人进店里就提醒我」。",
        "en": "Starting over — nothing from that attempt was saved (a rule you already "
              "saved stays as it is). Tell me the alert rule you want, e.g. \"between "
              "22:00 and 08:00, alert me when someone enters the shop\".",
    },
    # 只说代称（打烊后、凌晨、上班时间）时套默认值要念的这一句。放在程序侧而不是模型侧，
    # 是因为默认值本身就是程序查表得来的 —— 让模型复写一遍就成了第二份事实，而这张表宏视
    # 会改。{note} 由调用方带逗号或留空，空话时这句仍然读得通。
    "time_alias_default": {
        # 12-09 UAT N-007/N-010：「默认取」是我方查表那个动作的名字，不是用户要读的话。
        # 说的是同一件事：你用的是说法，我们按表给了个钟点，不合适直接说。
        "zh": "你说的「{word}」，我们按 {window} 设置（{note}不是这个点的话，直接说改成几点到几点）。",
        "en": "Time window set to {window} as the default for \"{word}\" ({note}say the "
              "exact range if you want it different).",
    },
    # 确认屏收到既不是确认也不是驳回的一句时用这一句。以前这一句不存在：那种输入会被
    # 当成确认，存下的是**改动前**的草稿。
    "ask_confirm_only": {
        "zh": "这一屏只收「确认」或「驳回」。要改规则请直接重新说一句需求，"
              "我会带着现在这份配置接着改。",
        "en": "This step only accepts confirm or reject. To change the rule, say the new "
              "requirement in one sentence and I will amend the current draft.",
    },
    # P4 能力边界（SET 句、模型判做不到、只给了替代写法）：中性引导尾，具体"为什么做不到"
    # 复用模型 reason 的结构化内容（单双号会自带"读不了车牌/日期奇偶"），此处不写死例子；
    # 候选只作可点选项（选了才落），不说"已按 X 列进规则"。无「看错/提醒您」。
    "capability_boundary": {
        "zh": "这条先设不了。您可以从下面挑一个能设的，或者直接换一句画面里看得见的。",
        "en": "That one can't be set. Pick one of the options below, or describe something "
              "visible in the frame instead.",
    },
    # 宏视 11-23 点出来的那类句子：「货架下面有人能看到吗」「全景里能看清脸吗」。以前这种
    # 会被当成需求存成规则（复述念出来是「已设置：货架下面有人能看到时提醒您」），现在只答
    # 能力、不存配置，并把「先不设」这一条候选一起给出去。
    "ask_capability": {
        # 12-09 UAT N-007：屏上不许出现「疑似」这种我方记号 —— 要说的是「这条是推测出来的」。
        # 12-10 末尾那句与他无关的例子（「比如「有人进院子就提醒我」」）摘掉了：
        # 引导要落在他自己说的那些词上，而那一排现在是**能点的按钮**（见 capability_guide）。
        "zh": "您问的是看不看得到 —— 目标没被完全挡住就能认出来；夜里、离得远、目标太小"
              "就可能看不清，这条先当线索用。这次没给您设提醒。",
        "en": "That reads as a question about what we can see, not a rule to save, so I did "
              "not store anything. A target is recognized when it is in frame and not fully "
              "occluded; at night under IR, from a distance, or for very small objects we "
              "may not see it clearly - in that case the label is still returned but marked "
              "as uncertain.",
    },
    # 逐格确认那一屏：这一格**已经有值**时念的确认句（不是「还没听出」那一问）。
    # 12-11 他给了一段别人的写法：「用这种方式来描述，你那个描述太生硬」——按那个口气重写：
    # 先说我方按哪条设上了，再说下面几条是最接近的说法，最后一句给"不合就说、不改就继续"，
    # 不写「要换就点旁边那条」这种命令式，也不提屏上没有的按钮名。
    "slot_confirm": {
        "zh": "这条规则我推荐按「{value}」给您设上，下面还有几条更接近您那句话的说法，"
              "点一条就换成那条；不改就点「确定」，不用重说整句。",
        "en": "I suggest setting this rule as {value}; a few closer wordings are listed below - "
              "tap one to switch, or keep it as is.",
    },
    # 现值在画面里认不出来时的两句（**不靠重写**：识别性是第一位，回退句也得说清这件事）
    # 方向不一致、只能给相邻需求时的那句（12-11 他这句：「不该拿一条方向相反的顶上」）
    # 12-11 按宏视那格的写法重做（刀一）：他们每例都是**两句半**——先说清为什么做不到，
    # 再给「可以先按 X 设」，最后**征询**（「可以吗？您回复可以我就设置」）。
    # 旧那句的问题：① 结尾写「得等我们加上那个判点」= 把我们排期端上屏；② 只有陈述、
    # 没有一问，客户读完不知道下一步做什么（数出来：甲方 124 句要征询，我们只有 58 句有）。
    # 12-12 他这句：「先理解客户想设置啥，再给推荐该如何说，不要局限于标准事件」——
    # 屏上第一句先复述意图（用客户自己话里的词，来自模型 `intent_said` 那一格），
    # 客户先确认"听懂了"，再听我们说哪一件判得了
    # 「消失/被拿走」那一族的屏：说破判不了 + 需要什么，**不给反向的"先按X出现设上"**
    # 12-12 改：这一族**给得出同侧落法**（「这块看不到它」），不再回"设不了"
    # 「X不在」那一族的**唯一一式**：不猜客户用了哪个动词（原来那条正则里没有"打翻/碰倒"，
    # 换个说法就漏 —— 判"动作还是状态"本来就是模型 `direction` 那格的事，不该代码列词）。
    # 说的两件都是事实：确认"变了"要前后两帧；"这一刻在不在"单帧判得了。
    # 12-13 补：变化类里模型自己都没给出方向一致写法的那一种（「增氧机停了」「门被推开」
    # 但 nearest 为空）—— 照实说做不到，不编一条相反的顶上（提示词第 8 条④的口径）
    "change_no_way_out": {
        "zh": "「{word}」这件事，一张画面看不出来。这种我们设不了，也不给您设一条不像的顶着。"
              "您可以换说一件这帧里看得见的，比如「那块出现人员」；或者这条先不设。",
        "en": "We can\'t tell \"{word}\" from one image. "
              "We won\'t set something that doesn\'t match. You could ask for what is visible "
              "instead, e.g. \"a person appears in that area\".",
    },
    "adjacent_intent": {
        "zh": "您这句说的是：{said}。",
        "en": "What you're asking about is: {said}.",
    },
    "change_adjacent": {
        "zh": "「{word}」这种事，一张画面看不出来 —— 得先知道它在不在。可以先设成「{near}」，"
              "这跟您要的不是一回事，但这块出现了会告诉您。要这样吗？点一下那颗就行；"
              "不想这样，说一句要改哪儿。",
        "en": "Telling whether it was {word} needs two frames, so one image can't judge it. "
              "We can set \"{near}\" for now - that alerts when it shows up, which isn't the same "
              "thing you asked for. Want it that way? Tap that option, or just say what to change.",
    },
    # 变化类降级那句（12-13 语气定稿：三段式，去「提醒您」承诺口气，差异用客户听得懂的话）：
    # ① 先说暂按哪条设了 + 与原描述有出入；② 说这条是画面里直接看得见的；③ 收尾不用重录/可确认
    "change_downgrade": {
        "zh": "这条规则我暂时按「{keep}」为您设置了，和您原本说的情况有些出入——它看的是"
              "画面里能直接看到的样子，出现{subject}时就会触发提醒。\n\n"
              "如果不是您想要的，直接告诉我怎么调整即可，不用重新输入；符合的话点击「确认」保存。",
        "en": "For now I've set this rule as \"{keep}\" - it's a bit different from what you "
              "described; this one reads what you can see directly in the frame, and you'll be "
              "alerted when {subject} shows up.\n\nIf this isn't what you want, just tell me how "
              "to adjust - no need to retype; if it works, tap \"Confirm\" to save.",
    },
    # 正常命中确认气泡（12-13 语气定稿，三段式）：① 按描述设了哪条 + 一句大白话口径（不写"最接近"、
    # 不写"默认全天"——默认交给"时间"格显示"每天·全天"）② 勿扰/区域带一句 ③ 收尾"可调整/确认并保存"。
    # 放在 UI_TEXTS 里=程序文案，_program_texts() 认得 → 繁体/外语屏由 localize_screen 改写。
    "confirm_set_body": {
        "zh": "根据您的描述，我先帮您设置了「{labels}」规则，也就是画面里出现对应情况时就会触发提醒{scope}。",
        "en": "Based on what you described, I've set the \"{labels}\" rule — you'll be alerted "
              "when it shows up on screen{scope}.",
    },
    "confirm_set_tail": {
        "zh": "\n\n如果不是您想要的效果，可以直接告诉我需要怎么调整，不用重新输入。"
              "如果符合您的需求，点击「确认并保存」即可。",
        "en": "\n\nIf this isn't what you want, just tell me how to adjust — no need to retype. "
              "If it looks right, tap \"Confirm & save\".",
    },
    "confirm_set_mute": {
        "zh": "（不提醒：{mute}）",
        "en": " (ignored: {mute})",
    },
    "confirm_set_abstract": {
        "zh": "（画面只有起雾/反光这类干扰时不提醒）",
        "en": " (pure environmental noise such as fog or glare won't alert)",
    },
    # 12-13 light 档：运动词（飞过/掠过/经过/通过/路过）落成出现类事件时说破那一句。
    # 与 change_downgrade 差在**不提两帧**（飞机/车辆单帧看得见），只讲「按哪条设 + 出现就提醒」。
    "motion_appearance": {
        "zh": "按「{keep}」设——画面里出现{subject}就提醒您。",
        "en": "I'll set it as {keep} - you get alerted when {subject} appears in the frame.",
    },
    # 12-12 补：这句**只说了时段或位置、没说对象**（「工作日早上」「我只想看这块」「看好那边那块」）。
    # 宏视 DEV 那一格对这三句写的是同一式：先给一条能设的默认、再问一句「可以吗」
    # （「工作日早上出现什么提醒您？先按照“人员在工作日早上出现”进行设置，可以吗？」），
    # 而不是把常见清单从头念一遍。默认那条仍是**我方替他起的**，所以要他点头才算数。
    # 12-12 补：「今天天气怎么样」「讲个笑话」「切到四画面刚才设的跟着过去」这类 —— 现成那把
    # 尺子（:func:`non_config_said`）本来就返回**命中的是哪一个词**，屏上却只丢了一句通用的
    # 「这句不是在这台设备上设规则」。把那个词说出来，客户才知道我们听懂了他说的是什么
    "ask_other_specific": {
        "zh": "您这句说的是{word}，不是在给这台设备设提醒，所以这次什么都没动。"
              "这个我只管摄像头什么时候该报警。",
        "en": "That sentence is about {word}, not a rule to set on this camera, so nothing was "
              "saved.",
    },
    "ask_object_default": {
        "zh": "您说了时间或位置，还没说要盯什么。先按「{default}」给您设上，可以吗？"
              "要盯别的，说一句就行。",
        "en": "You told me when or where to watch, but not what to look for. Shall I set it as "
              "\"{default}\" for now? Just say what else to watch if not.",
    },
    "slot_unwatchable": {
        "zh": "「{value}」这种说法，画面里认不出来；能认出来的是「{alt}」。"
              "先按「{alt}」给您设上，要改说一句就行。",
        "en": "{value} isn't something the camera can pick out; {alt} is. "
              "I'll set it as {alt} unless you say otherwise.",
    },
    "slot_none_watchable": {
        "zh": "这一条我们暂时说不出画面里能认出的对象。说一下要盯什么就行，"
              "画面里认得出的对象都能设，点一个或说一句都可以。",
        "en": "We can't yet name something the camera can pick out for this rule - "
              "say what to watch, or pick one below.",
    },
    # 这一格没有可换的说法时的那一版：不能写「下面还有几条」而下面什么都没有
    "slot_confirm_plain": {
        "zh": "这条规则我推荐按「{value}」给您设上。如果这就是您要的，直接点「确定」；"
              "哪儿不对，说一句要改哪里就行，不用重说整句。",
        "en": "I suggest setting this rule as {value}. If that is what you want, tap the button "
              "below; otherwise just say what to change - no need to repeat the whole sentence.",
    },
    # 答完能力那句之后接的一句：把话头引到"现在就能设"那一排上
    # 这一类没有现成的那一问时兜底的一句（不该出现，出现了也要有字可念）
    "slot_next": {
        "zh": "这一项还没定，说一下你要什么就行；也可以直接点下面一个。",
        "en": "This part isn't decided yet - say what you want, or pick one below.",
    },
    "capability_guide": {
        "zh": "要设规则的话，点下面一个就行；不想选就直接说一句要盯什么。",
        "en": "To set a rule, just pick one below and we will set it that way; "
              "or say what to watch in your own words.",
    },
    # 语料 #14「数一下有多少辆车」期望是「部分可做·降级设+说明」。这句仍按问句答
    # （「问句只答不存」是 11-24 定的口径，不动），但光解释做不到、不给下一步，
    # 客户这一轮还是什么都配不上 —— 补一句能照着说的替代。
    # 句子里**不替客户挑对象**：原来写死「有车辆出现就提醒我」，实测「今天一共来了几个人」
    # 也被套上车的说法。给两种写法让他照着换，比我方猜一个对象诚实。
    # 有可点候选时只用这一小句：前半句「直接说一句…就能配上」与下面那颗引导
    # （「点下面一个就行」）是同一件事说两遍，12-12 量整屏字数时照出来的（A-014 339 字）
    "capability_count_note": {
        "zh": "要数「一共来了几个」这种事，一张画面给不出答案。",
        "en": "A running total cannot come from one frame.",
    },
    "capability_count_tail": {
        # 「累计多少个这种数」是数据侧的话，读不顺。
        "zh": "要是想盯的是「出现就提醒」这件事，直接说一句「有人出现就提醒我」"
              "「有车辆出现就提醒我」这样的一句就能配上；要数「一共来了几个」这种事，"
              "一张画面给不出答案。",
        "en": "If what you want is an alert when something shows up, say it as a rule - e.g. "
              "\"alert me when a person appears\" or \"alert me when a vehicle appears\" - and "
              "it can be set. A running total cannot come from one frame.",
    },
    # 「第2个画面有人就提醒」里那半句我方到今天没接上（拼接图「第几格」怎么数还等宏视定，
    # 对客稿 §13.2 第 2 条）。以前它被静默丢掉、只落下「人员出现」，客户以为按画面配好了，
    # 实际配的是整张图 —— 这一句把丢掉了哪半段说出来，也给出等谁回话。
    # 圈了块、但规则一条都没绑块时，复述句里那句「检测区域」必须自己说清它不是限定
    # （12-03 客户在 H5 上撞的冲突：上面念「检测区域：A、B、C」、下面提示「整张图都算」）
    "area_unbound_suffix": {
        # 12-09 UAT N-014 + 他当场的话：「全图不就是代表整块区域吗，为啥还把里面的区域显示出来？」
        # 所以这句**不再列圈过的块名**，只说一个事实（这条按整张画面算）。
        # 后半句「先在画面上圈一块，再说一句…」也摘了（12-09 他追的：「选择在哪？」）——
        # 页面上那一格现在是**能点的区域标签**（整张图 / 各块名多选 / 图中框选），
        # 再念一遍"怎么操作"就成了指路不给动作。
        "zh": "（这条规则按整张画面都算）",
        "en": " (this rule covers the whole frame)",
    },
    "frame_order_note": {
        # 这句是发给最终用户看的（回包 note），所以不说「和你们约定」也不提品牌名：
        # 用户听得懂的动作是「找客服」，「和我们约定格序」是他看不见也做不了的事。
        # 12-08 客户口径：涉及这类确认的提示，统一写「建议找客服确认」。
        # 12-09 文案那一族：「这一层还没接上」「格序」是我方词，换成"每一路怎么数"。
        "zh": "你说的「{said}」这次没接上：这台设备的画面是几路拼起来的，每一路怎么数"
              "要按安装角度确认，建议找客服确认；这次配的是整张画面。"
              "想只盯某一路，先说第几路，我就按那一路重设。",
        "en": "The \"{said}\" part is not wired up yet: how panels are numbered in a stitched "
              "frame depends on how the device is mounted - please check with support. This "
              "rule covers the whole frame for now; once that is settled, say it again and it "
              "can be bound to that panel alone.",
    },
    # 「工作日/周末」这一层：12-06 起规则里有 ``days`` 这一格，能存具体几天了。
    # 这一句因此只剩**兜底没接住**时才发（模型漏给、尺子也没量到），文案跟着改口：
    # 不再说"这一层还没接上"，而是说"这次没落上、再说一句具体哪几天就行"。
    # 「隔周一次 / 一周三次」这类周期调度（DEV N-075 那一族）。追问屏也要带上这句：
    # 客户说的位置/周期落不成规则时，光问"要盯什么"他会以为自己那句被漏听了
    "freq_days_ask": {
        "zh": "另外，「{said}」这种按周期轮着来设不了——生效日只按每天、或每周的哪几天。",
        "en": "Also, a repeating schedule like \"{said}\" isn't settable - days can only be every "
              "day or chosen weekdays.",
    },
    # 同一句的短版：前半句已经引用过客户那句时，别再重引一遍
    "freq_days_ask_short": {
        "zh": "另外，这种按周期轮着来设不了——生效日只按每天、或每周的哪几天。",
        "en": "Also, a repeating schedule like that isn't settable - days can only be every day "
              "or chosen weekdays.",
    },
    # A1 的另一半：追问那句已报过「先按X设置」时用的短版 —— 只删重复的那一件，
    # 出路清单与"怎么改回"留着（那两件问话里没有）
    "guided_note_tail": {
        "zh": "{reason}{way}{edit}",
        "en": "{reason}{way}{edit}",
    },
    # 12-13 R4-8：这句跨 54 条用例一字不差挂在每屏结尾，而"改哪儿"其实就在下面那排按钮里。
    # 拆成独立一句，只在**这一屏真有可点出路**时才挂（判据见 guided_note 的 way 是否非空）
    "guided_edit_tail": {
        "zh": "如果这不是您想要的，直接说一句要改哪里就行；",
        "en": "If that is not what you meant, just say in one sentence what to change - "
              "no need to repeat the whole rule; ",
    },
    # 语音转写的外壳被剥掉时当场说一句（A3）：客户那句真正要设的内容我们照设，
    # 但别让他以为整句原样生效了 —— 「按住说」是他 App 的字样，不是他要盯的东西。
    "voice_stripped": {
        "zh": "这句开头的「{said}」我们当成语音转写留下的字样，已按后面那句设置。",
        "en": "The leading \"{said}\" looks like a voice-input artifact, so we set the rule from "
              "what follows it.",
    },
    "cycle_note": {
        # 12-09 UAT：「这一层没落上」「起点和终点两个钟点」是我方描述实现的话。
        # 用户要看到的是：哪一格空着、这一条现在按什么生效、再说一句什么就能补上。
        "zh": "「{said}」这次没设上：时间段那一格只装几点到几点，「哪几天」是另一格，"
              "这次配的是{window}。再说一句具体哪几天（比如「周六、周日」）就能生效。",
        "en": "The \"{said}\" part did not land this time: the time window only carries hours, "
              "so the days are stored separately - this one is set to {window}. Say the days "
              "again (e.g. \"Saturday and Sunday\") and it will take effect.",
    },
    # 转写落草稿那句（12-07）：必须在确认屏说清「这条不是你原话」。
    # 不说就等于我方替客户把需求改了，而屏上看着像按他说的设好了 ——
    # 那比当场拒更糟，因为客户不会去查规则列表里那一条到底是谁的措辞。
    # 12-09 客户第 1、2 条补的 ``{reason}``：那一屏以前只说「按什么设的」，没说**为什么他
    # 那句设不了**，而「踩点」「摸鱼」这种句子缺的正是这一句；同时出路那句不再把已选
    # 的那条列回来（「按人员出现设的」+「有这几个：人员出现、人员进入」是一句绕口令）。
    "guided_note": {
        # 12-09 UAT N-007 逐字点名的那一句：「设的」是缩写、「不用重新录」没引号读着像半句、
        # 「就存这一条」不知道存的是什么。照他们给的骨架重写，两版同一处出。
        "zh": "{reason}这条规则我们先按「{chosen}」为您设置了。{way}{edit}"
              "如果就是您想要的，点「确认」我们就为您保存这条规则。",
        "en": "{reason}I have set this rule as \"{chosen}\" for now. {way} {edit}"
              "If it is right, tap Confirm to save this rule.",
    },
    # 12-14 C-2：确认屏那一档气泡已是三段式（自带「点『确认并保存』」收尾），
    # 留痕句再挂同款就是同屏两条保存话 —— 这句去掉收尾、其余逐字不动（判据见 guided_note 的 cta）。
    "guided_note_nocta": {
        "zh": "{reason}这条规则我们先按「{chosen}」为您设置了。{way}{edit}",
        "en": "{reason}I have set this rule as \"{chosen}\" for now. {way} {edit}",
    },
    # 客户在要我方做一个操作（发张图、圈一块）：这两个动作界面上真做得动，所以答案是"能，这么做"。
    # 为什么不能回那段能力说明（12-10 他这句「和客户问的话毫无关系」）：客户问的是操作，
    # 回的是「画面看不看得到」，两句不在一件事上，而且那段话里没有一个字告诉他下一步怎么做。
    "operation_upload_draw": {
        "zh": "能。画面上方那张图旁边有「上传」，把那张图传上来；传好后在图上按住拉一个框，"
              "圈出您说的这块，再说一句要盯什么就行，比如「这块有人出现就提醒我」。",
        "en": "Yes. Use \"Upload\" next to the picture at the top to send that image; then drag a "
              "box on it to mark the area you mean, and say what to watch - for example "
              "\"alert me when someone appears in this area\".",
    },
    # 客户要我方把画面发给他（发我看看、截个图给我）：这一侧只收图不发图，说做不到 + 两条出路
    "operation_send_image": {
        "zh": "图是摄像头推过来的，这一边只能收图、发不出去。要回看那一张，在录像回放里找就行；"
              "要按那一张画面设规则，把图传到这屏上方（图旁边的「上传」），再说一句要盯什么，"
              "比如「这张图里有人出现就提醒我」。",
        "en": "The pictures come from the camera, so this chat can receive an image but cannot "
              "send one. To look at that frame again, open the recording playback; to set a rule "
              "on it, use \"Upload\" next to the picture at the top of this screen, then say what "
              "to watch - for example \"alert me when someone appears in this picture\".",
    },
    # 「是货车还是叉车」这一档：对象客户自己说得出，所以给的是能点的选择，不是能力说明
    "identify_pick": {
        "zh": "这句问的是画面里那一个是什么。您点下面一个，我们就按那一条给您设上；"
              "都要的话，直接说一句「{names}都要」就行。",
        "en": "You are asking what that is in the picture. Pick one below and we will set "
              "the rule on it; if you want all of them, just say so in one sentence.",
    },
    # 同一档，但客户话里点不出具体东西（「门口那个是啥」）：不摆清单词兜底，说出缺的是哪一块
    "identify_need_object": {
        "zh": "这句里我没认出您说的是哪一个东西 —— 说一下它是什么就行，比如「那辆货车」"
              "「门口那个人」，我们照着给您设上。",
        "en": "I cannot tell which thing you mean here - just say what it is, for example "
              "\"that truck\" or \"the person at the door\", and we will set it from that.",
    },
    # 客户在「按整张画面都算吗」那一问里选了「我先去圈一块」：这一轮什么都不存
    "region_draw_first": {
        "zh": "好，先在画面上圈一块范围，圈好再说一句就行（这一条我没存，也没按整张画面算）。",
        "en": "OK - draw an area on the picture first, then say it again. "
              "Nothing was saved, and this is not set to cover the whole frame.",
    },
    # 点了上一轮那排出路里的一条：说清这是换说法，不是又加了一条。被换掉的那条可能是
    # 我方起的近似写法，也可能是他上一轮点的另一条 —— 这句得两族都盖得住，别说成「近似」。
    "way_out_replaced": {
        # 后半句是 12-08 加的：那排按钮长得像能逐个点亮，实际点第二条 = 替换第一条。
        # 只说「没有多加一条规则」，客户读到的是"哦没多加"，不知道**想两条都要该怎么说**，
        # 于是连着点两下、最后只剩一条还以为配了两条 —— 台上实测过这条路径（路 A）。
        "zh": "（已把之前的「{names}」换成你挑的「{keep}」，没有多加一条规则。"
              "两条都要的话，直接说「{names}和{keep}都要」就行。）",
        "en": " (Replaced the earlier \"{names}\" with the \"{keep}\" you picked - nothing was "
              "added on top of it. To keep both, just say \"alert me for {names} and {keep}\".)",
    },
    # 推断类那句后面接的动作（只在同一屏有可点替代说法时才跟，判据见 api/intent._note）
    "caveat_action": {
        # 前面那句 event_caveat 落在「…配合人工复核再定」没有句号，这一句直接接上去就成了
        # 「再定想只收确定能认的」（12-09 真链路照出来的，客户第 1 条「表达不通顺」的另一处）。
        # 分隔号写在这一处而不是拼接点：读这句的出口有两条，谁拼都带上它。
        "zh": "。想只收确定能认的，点下面那条直接看得见的说法换掉就行。",
        "en": " To keep only what is directly visible, tap one of the wording below.",
    },
    # 客户对同一个对象说了"不要监控"：那条已从关注里摘掉（判据见 drop_conflicting_focus）
    "conflict_dropped": {
        # 12-09 UAT：「摘掉」是我方说法，且要指名是哪一格 —— 用户看的是「重点关注」和「勿扰」
        # 那两排标签。
        "zh": "（{names} 已从「重点关注」里去掉：你说了不要监控它，「勿扰」那条还在。）",
        "en": " ({names} was removed from the events to watch - you asked not to monitor it, "
              "and it stays in the ignore list.)",
    },
    # 「第N格」是我方按拼接布局算出来的，不是客户圈的 —— 不说清这一条，客户会以为
    # 屏上那个框是他自己画的那一块，也会以为它一直在那儿
    "panel_bound_note": {
        # 12-09 UAT N-010：「拼接布局」「这一格会重算」是我方话。要说的是"这路画面是我们数出来的、
        # 不是你圈的框，换机型会重数"。
        "zh": "（「第{index}格」是我们按这张图 {rows}×{cols} 的排法数出来的那一路画面，"
              "不是你在画面上圈的框；换机型或改排法时会重新数。）",
        "en": (" (\"Panel {index}\" is one view of this camera's {rows}x{cols} stitched "
               "layout, computed by us - not a box you drew; it is recomputed if the "
               "layout changes.)"),
    },
    # 一句里说了四段以上时间：前三段存下了，剩下的**没存**，不说等于替客户丢了需求
    "time_overflow": {
        # 「请另配一条规则」是个方向，不是一个动作：用户在这儿就能说完，所以给一句照着说的写法。
        "zh": "（这句里的时间段超过 {max} 段，只按前 {max} 段配；剩下那 {extra} 段再说一句就行，"
              "比如「晚上8点到10点有人出现提醒我」。）",
        "en": " (This sentence has more than {max} time ranges, so only the first {max} are set; "
              "for the other {extra}, just say it again, e.g. \"alert me when someone appears "
              "between 20:00 and 22:00\".)",
    },
    # 这句说了钟点、但一段都没吃进去（12-10 他问「增加这的这种处理不了？」那一次）。
    # 旧行为是无声消失：屏上还是原来那段，客户只会以为我方听不懂「增加」。
    # 与 time_overflow 同一类：说了、没吃进去，就必须说出来，并给一句做得动的写法。
    "time_dropped": {
        "zh": "（这句里的 {what} 我方没能当成时间段，还是按原来那段算；"
              "要加这一段就写成两位小时的钟点，比如「再加上 22:00 到 24:00 提醒我」。）",
        "en": " ({what} in this sentence was not taken as a time range, so the previous window "
              "still applies; to add it, write two-digit hours, e.g. \"also alert me from "
              "22:00 to 24:00\".)",
    },
    # 法定节假日与调休：不是星期几，我方不认，也不替客户决定哪天算工作日。
    "holiday_note": {
        # 原来那句写的是「请给一份日历，我方接这一格」——那是对宏视开发说的话，最终用户既没有
        # 日历也没处上传，读到这里就断了（12-08 他定的口径：提示要能落地）。
        # 现在给的两条都做得动：要么找客服，要么当场改具体哪几天。
        "zh": "「{said}」不是星期几：生效日只按周一到周日存，法定节假日和调休我们这边认不出来，"
              "这次配的是{window}。要按节假日提醒，建议找客服确认；想改哪几天，直接说日子就行"
              "（比如「只按周六、周日」）。",
        "en": "\"{said}\" is not a weekday rule: days are stored as Monday..Sunday, and we have "
              "no public-holiday or make-up-workday layer - this one is set to {window}. To key "
              "on holidays, check with support; to change the days, just name them (e.g. "
              "\"only Saturday and Sunday\").",
    },
    # 按周期的调度（DEV N-075「隔周一次」那一族，12-11 重跑用例照出来的）：生效日只有"每天/每周几"
    # 两种存法，隔周轮落不进去。话术按宏视自己那句写（"这种隔周调度实现不了，只按每天/每周几设提醒"），
    # 再补一条做得动的动作 —— 光说做不到，客户这一屏就断了。
    "freq_days_note": {
        "zh": "「{said}」是按周期轮着来，不是星期几：这边只能按每天、或者每周的哪几天设，"
              "隔周这种做不到。这次按{landed}给您设上了；想固定在某几天，直接说日子就行"
              "（比如「只按周六、周日」）。",
        "en": "\"{said}\" means a repeating cycle, not specific weekdays: we can alert every day "
              "or on chosen weekdays only, so an every-other-week schedule isn't possible. This "
              "one is set to {landed}; to pin particular days, just name them (e.g. \"only "
              "Saturday and Sunday\").",
    },
    # 一条出路都不剩时用的那句：**不许承诺一颗不存在的按钮**（上面那句写着"点一下那颗"，
    # 而对外那层 `options` 为空时整块 `alternatives` 都不发，客户就找不到那颗）
    # 12-12 定案的措辞（对象进写法、地点进区域）：这句的位置对得上客户自己画好的某一块时，
    # 不闷声绑上、也不空问「在哪一块」——把那块指给他确认。
    # 另一支（一块都没圈）仍用现成的 `ASK_REGION_WHOLE` 那一问（劝他先圈一块），
    # 两支合起来就是：有块可指问是不是这块，没块可指劝他圈一块 —— 措辞不用纠结第二套规则。
    # 上一屏拿不到时（老库里没存结果）的兜底：把"这条还等我方收到保存"说出来
    # （12-13 走查口径：客户在那一屏已经点过页面底部的保存按钮，屏上话不能再断言「您还没点确认」
    #  —— 我方看得见的是这条会话里有没有落到保存，看不见客户那台页面上的那一次点击）
    "next_turn_kept": {
        "zh": "好的，这条还留着。您刚才说到一半的那条这边还没收到保存，屏幕上接着确认或改哪一处都行。",
        "en": "Keeping this one. The rule you were setting hasn't reached a save on our side yet - "
              "confirm it or change any part of it from this screen.",
    },
    # 换轮那一问：两颗按钮都做得动 —— 「开始下一轮」清草稿重开，「继续这条」回到上一轮那屏
    "ask_next_turn": {
        "zh": "这条先收尾、开始下一轮吗？上一轮那条这边还没收到保存，开始下一轮就不会带上它。",
        "en": "Wrap this one up and start the next round? The rule you were setting hasn't reached "
              "a save on our side, so a new round won't carry it over.",
    },
    # 答"是"之后那一句：要说清上一轮那条没存（不说，客户以为设好了）
    "next_turn_started": {
        # 一句说完（不与 ask_reset 那句叠加 —— 同一件事在一屏念两遍正是 A1 刚清掉的那种毛病）
        "zh": "好的，这一轮重新开始，之前存好的规则不受影响。上一轮那条「{label}」这边还没收到"
              "保存，这次没有带上它。",
        "en": "Starting a fresh round; rules you already saved are untouched. The previous rule "
              "\"{label}\" hadn't reached a save on our side, so it wasn't carried over.",
    },
    "ask_region_guess": {
        "zh": "你说的「{place}」对得上你圈的这块「{name}」——就只在这块里算、出现了才提醒您，可以吗？"
              "想改成整张画面都算，或者另圈一块，点下面一条就行。",
        "en": "Your \"{place}\" matches the area you drew as \"{name}\" - alert only when something "
              "shows up inside that area, is that right? Tap an option below to cover the whole "
              "frame instead, or draw another area.",
    },
    # 12-13 引导缺口①：客户这句**一个地点都没说**，但段1 那一格说这条最好限定在一处
    # （判据与让路规则见 :func:`region_guide`）。以前这一问只在他主动说了位置时才出现，
    # 于是「狗跑出院子了」「全景里有人就报」这类句子直接跳去问时段，没人告诉过他可以框一块。
    # 两支分开写：有块可指就问是哪一块（候选就是他圈的那几块 +「不区分区域」），
    # 一块都没圈就教他框 —— 说清在哪儿框、框好之后照着说一句什么。
    "ask_region_box_hint": {
        # 「点一块」是他真点得动的（候选就是那几块），「先在画面上框一块新的」是界面做得动的
        # 那一步 —— 两句都留着，引导才不只是"我们没听懂"（尺子见 devtools/guidance.py 的 C 类）
        "zh": "这条建议只盯一处更准，不然整张画面都算容易误报。您在这台画面上圈好的块有：{places}"
              "——点一块，这条就只在那块里算；也可以先在画面上框一块新的，框好再说一句；"
              "不想限定就回「不区分区域」，整张画面都算，可以吗？",
        "en": "This rule is more accurate on one spot - across the whole frame it tends to "
              "over-alert. The areas you already drew: {places}. Tap one to watch only that "
              "area, or draw a new one on the picture and say it again; answer "
              "\"ignore regions\" to cover the whole frame - is that okay?",
    },
    "ask_region_draw_hint": {
        "zh": "这条建议只盯一处更准，不然整张画面都算容易误报。先在设备预览图上框出要盯的那一块，"
              "框好再说一句「在那块里出现就提醒我」，我们就按您圈的那块设置；"
              "不想框就回「不区分区域」，这条先按整张画面都算，可以吗？",
        "en": "This rule is more accurate on one spot. Draw the area on the device preview, "
              "then just say \"alert me when something shows up in that area\" and we'll use it. "
              "Rather not draw one? Answer \"ignore regions\" and this rule covers the whole "
              "frame - is that okay?",
    },
    "change_adjacent_only": {
        "zh": "「{word}」要对比前后两张画面才看得出来，一张画面判不了。说一下您想盯的是哪个东西"
              "（比如「{subject}」），我就按「这块出现了才提醒」给您设上，可以吗？",
        "en": "Telling whether it was {word} needs two frames, so one image can't judge it. "
              "Tell me which thing to watch (for example \"{subject}\") and we'll set it to alert "
              "when it shows up - is that okay?",
    },
    # 绝对距离（12-07 DEV 测试记录里那 4 条「绝对距离/深度标定」全失败）：
    # 画面没有标定，像素到米的换算每台设备都不一样 —— 这一句以前被当成能设的规则存下来，
    # 客户看到的是「配好了」，实际每一帧都在按整块画面判。测试同学的期望就是「应拒绝并说明原因」，
    # 所以这一刀按拒绝走，并给出唯一真能落地的出路：按区域框选。
    "distance_unsupported": {
        # 12-09 UAT：「单帧量不出来」「视野标定」是写给工程师看的。改成用户读得懂的因果：
        # 画面没量过、换一台就不是那个米数；能做的还是框一块区域。
        "zh": "「{said}」这种按米数的距离我们量不出来：画面没做过标定，同一段距离换一台设备"
              "就不是那个米数。能设的是按区域——先在画面上框出那一块（比如货架那块），"
              "再说一句「在那块里有人就提醒我」；确实要按米数判，建议找客服确认这台设备的标定。",
        "en": "An absolute distance like \"{said}\" cannot be measured from a single frame: the "
              "camera is not calibrated, so the same pixel span means different metres on "
              "different devices. What does work is a region - draw the area (e.g. around the "
              "shelf) and say \"alert me when someone is in that area\". Measuring metres would "
              "need a per-camera field-of-view calibration from your side.",
    },
    # 12-09 UAT N-019：这类请求期望的是**明确拒绝**，而且他们把话术都写好了。
    # 原来同一族两句落两个屏（一句拒、一句被当成"问看不看得清"来答能力），客户摸不到边界。
    "legal_unsupported": {
        # 话术**用宏视自己给的那一句**（UAT N-019 那行连拒绝该怎么说都写好了），我方不另编一版。
        "zh": "可以理解您的需求。不过，我们目前主要提供摄像机画面的安全监测和异常事件识别，"
              "暂不支持直接按照地区的法律法规，对报警图片进行全面的法律合规审查。",
        "en": "We understand what you need. However, we provide camera-frame safety monitoring "
              "and abnormal-event recognition only; we cannot review alarm images against local "
              "laws and regulations for legal compliance.",
    },
    # 跨屏去重那一类（12-10 客户那句「两个屏都看得到，能不能只给我发一条」）。
    # 话术按宏视 DEV 记录那一行的四拍写：先说能认出什么 → 哪一层判不了 → 建议说法 +「可以吗」
    # → 我方接着怎么做。原句：「"两个屏只发一条"这个设置不了，跨画面判断是不是同一个人再去重，
    # 需要跨屏目标识别。建议设置为：每个屏分开设提醒、各屏各自报告。」
    "unsupported_cross_screen": {
        "zh": "每个屏里有没有人、有没有车，我们看得出没出；不过「几个屏都拍到了只发一条」这一层"
              "判不了 —— 那要先认出两个画面里是不是同一个目标，再去重，得跨画面认人，我方现在按"
              "单张画面判。可以改成每个屏各设一条、各屏各自报告，可以吗？可以的话我按"
              "「这个屏出现人就提醒您」分别给您设。",
        "en": "We can tell whether a person or a vehicle appears in each frame. But "
              "\"several cameras see it, send me only one alert\" needs the same target recognised "
              "across screens and then de-duplicated, which we do not do: each frame is judged on "
              "its own. We can set one rule per screen, each reporting on its own - is that "
              "acceptable? If so, I will set \"alert me when a person appears in this screen\" "
              "for each of them.",
    },
    # 「有条件能」那一支的可点降级（12-07 他拍：建议 + 点选，不自动落）。
    # 这句只说「下面这几个是改成就能直接设的」，不替客户判断该不该改 ——
    # 不点就照他原话存，这一条与「不影响能不能设」那个既定口径一致。
    "ask_downgrade": {
        # 「姿态/位置推断」「单帧会误判」跟推送里那句一起换口径（12-09 UAT）：
        # 同一件事在两个屏上得用同一种说法，客户才知道是同一个原因。
        "zh": "这句要盯的不是直接认出的动作，是按画面里的样子和位置推断出来的，一张画面可能看错。"
              "下面这几个说法是画面里能直接认出的，您点一个我们就改成那一条；"
              "不点的话，就照您刚说的存下来，可以吗？",
        "en": "What this rule watches is inferred from how things look and where they sit, so a "
              "single frame can be wrong. The options below are what the frame shows directly - "
              "pick one to switch to it, or keep your own wording - is that okay?",
    },
    # 有异议那一排的「误判提醒」（12-09 他要的：降级选项**前面**要有这句话）。
    # 措辞**逐字取自《AI值守-测试用例.xlsx · DEV测试记录》「预期结果」列的 ⚠️ 提示那句**
    # （宏视自己写的口径，1129/1207 那批用例逐条点名的就是这一句），我方不改写成"通用款"。
    # 表外的类别一个字都不加 —— 没有出处的风险话不能替我方承诺。
    "misread_fire_smoke": {
        "zh": "初起小火可能漏看；蒸汽、油烟、雾气可能被认成烟（错看）；"
              "夜间或强光下可能误报，请留意。",
        "en": "a fire that has just started may be missed; steam, cooking fumes or "
              "mist can read as smoke; and night or strong glare can trigger a false alert.",
    },
    "misread_smoking": {
        "zh": "烟头小、动作快，可能漏看；手部动作或反光亮可能认错；"
              "光线差时可能误报，请留意。",
        "en": "a cigarette is small and the motion is quick, so it can be missed; a "
              "hand movement or a glint can be misread; and low light can cause a false alert.",
    },
    "misread_fume": {
        "zh": "油烟、蒸汽和烟雾外观接近，可能认错；夜间或光线差时可能漏看或误报，"
              "请留意。",
        "en": "cooking fumes, steam and smoke look alike, so they can be mixed up; "
              "at night or in low light they can be missed or over-alerted.",
    },
    "misread_fall": {
        "zh": "倒地这个动作的瞬间判断不了，倒地和蹲坐也容易混；画面远或不清楚时"
              "可能看不准。",
        "en": "the moment of falling cannot be judged, and a person lying down is "
              "easily confused with someone crouching; a far or blurry frame can be misread.",
    },
    "misread_lying": {
        "zh": "躺卧和倒地容易混；画面远或不清楚时可能看不准。",
        "en": "resting lying down and collapsing are easily confused, and a far or "
              "blurry frame can be misread.",
    },
    # 文案照甲方 DEV 那行原文（「学习和玩手机等姿态接近，可能混淆，请留意」），不自己改写
    "misread_study": {
        "zh": "学习和玩手机等姿态接近，可能混淆，请留意。",
        "en": "studying and using a phone look similar in posture, so they can be "
              "confused - please keep that in mind.",
    },
    "misread_count_people": {
        "zh": "人多、有遮挡时可能数不准。",
        "en": "with many people or occlusion the count can be off.",
    },
    "misread_count_vehicle": {
        "zh": "车多、有遮挡时会数不准。",
        "en": "with many vehicles or occlusion the count can be off.",
    },
    # 数的是动物或物件时，"人多"和"车多"那句都不成立 —— 沿用同一形状，只把主语换成目标
    "misread_count_other": {
        "zh": "目标多、有遮挡时可能数不准。",
        "en": "with many targets or occlusion the count can be off.",
    },
    "misread_plate": {
        "zh": "车牌字符能认，但受清晰度、角度和夜间影响可能读错。",
        "en": "plate characters can be read, but clarity, angle and night light can "
              "make them wrong.",
    },
    "misread_small_object": {
        "zh": "这类目标小、动作快，可能漏看；画面远或不清楚时也可能看不准。",
        "en": "these targets are small and the action is quick, so they can be "
              "missed; a far or blurry frame can be misread too.",
    },
    "misread_insect": {
        "zh": "近景飞虫能认出来，糊成黑影时不好分，可能误判。",
        "en": "an insect close to the lens is recognizable, but a blurred dark speck "
              "is hard to separate from a real target.",
    },
    "misread_climb": {
        "zh": "画面远或不清楚时可能看不准；翻墙和站在墙边可能混，请留意。",
        "en": "a far or blurry frame can be misread, and standing by the wall can be "
              "confused with climbing over it.",
    },
    "misread_infant": {
        "zh": "夜间或画面不清晰时，面部遮挡和睡姿可能看不准，会有误报，请留意。",
        "en": "at night or in a blurry frame, a covered face or a sleeping posture "
              "can be misread, which may cause a false alert.",
    },
    "misread_night": {
        "zh": "夜间光线差，可能漏报。",
        "en": "at night the light is poor, so something can be missed.",
    },
    "misread_pano": {
        # 12-13：原来这句开头是「全景画面远、边缘有拉伸」—— 而摔倒/翻墙那几族的族话术里
        # 已经各有一句「画面远或不清楚时可能看不准」，同一屏讲两遍"画面远"就是整屏超字数的主要来源。
        # 只留这一族真正独有的那一层（边缘拉伸）。
        "zh": "全景边缘有拉伸，这一块可能看不准。",
        "en": "a panoramic view is stretched at the edges, so this area can be misread.",
    },
    # 可开合物件那一族（12-10 他定的：降级给状态写法 + 挂精度说明）。
    # **这句没有宏视出处** —— S-085/086/087 那三行的话术要点只有「✅ 已设置：…」，
    # 没写精度说明。这一句是我方按这两轮实测定的（同图同写法一次报「门开着」一次不报；
    # 模型自报的原因是距离太远、玻璃反光掩盖门缝），已进《待确认清单》要宏视认。
    "misread_open_state": {
        "zh": "门、卷帘门这类看的是这一帧里的状态（开着还是关着），不是开合那一下；"
              "画面远或有玻璃反光时可能看不准，请留意。",
        "en": "doors and roller shutters are read as a state within this frame (open or closed), "
              "not the moment they move; from far away or through glass glare they can be "
              "misread.",
    },
    # 缺失那一族（12-13 把「原因→结果状态」提成关键规则之后新增）：客户说的是「被拿走 / 不见了 /
    # 空着」，屏上落的却是结果（「快递不在」）—— 那一层要当场说破，否则他以为设到了那一下动作。
    # 判据按写法形状认（`negative_label`），不建物件词表（同可开合那一族的理由）。
    # 只说「设的是结果状态，不是那一下」这一层；"会不会看错、当线索用"那层由推断类那句管。
    # 12-13 拆成两句：缺失形状（「快递不在」）与换了词的状态（「增氧机停止运转」）说的不是同一层，
    # 上一版共用一句，客户在「增氧机停了」那一屏读到「这一块还有没有它」就是错的。
    # `{word}` 填**客户自己那几个字**（`evidence.direction`）；填不出就不挂这句（无主语即套话）。
    "misread_absent": {
        "zh": "这条设的是它还在不在，不是「{word}」那一下。",
        "en": "this rule watches whether it is still there, not the moment it was {word}.",
    },
    "misread_state": {
        "zh": "这条设的是它现在是什么样子，不是「{word}」那一下。",
        "en": "this rule reads how it looks now, not the moment it {word}.",
    },
    # 那句 ⚠️ 之后的「还能改一下」那一排（12-10 他勾的前三条）。领起那句和指向区域那一排
    # 那句都是**动作**，不是新的风险话术：风险句在上面那几族里，这里只说点哪里。
    "risk_way_ask": {
        "zh": "要更稳一点，可以点下面这一条，我按那一条重设。",
        "en": "To make this more reliable, tap one of these and I will set it that way.",
    },
    # 那一排只有「改哪儿」三条时领起的那句：那时没有"更稳"可选，硬说「点下面这一条重设」
    # 会让客户以为点「换个时间段」是在修一个已知的问题（12-10 台上照出来的：确认屏
    # 没有任何异议，屏上却写着「要更稳一点」）
    "edit_ask_head": {
        "zh": "这条还要改哪儿吗？点下面一条，那一处重新问一遍；也可以直接说一句要改成什么。",
        "en": "Anything here you would like to change? Tap one below and I will ask about "
             "that one; or just say what to change.",
    },
    "risk_way_area": {
        "zh": "要更稳，可以在下面那排块名里只点一块，这条就只在那一块算。",
        "en": "To make this more reliable, pick just one area below; this rule then only "
             "counts there.",
    },
    # 数量那一族那条出路的按钮字（值就是 :data:`RISK_COUNT_OFF` 那句，动作句本身进报文）
    "risk_way_count_off": {
        "zh": "不数个数，有人出现就提醒",
        "en": "stop counting — alert whenever a person appears",
    },
    "risk_count_done": {
        "zh": "已改成不数个数：画面里有人出现就提醒您。",
        "en": "Set without counting: you will be alerted whenever a person appears.",
    },
    "risk_count_nothing": {
        "zh": "现在这条没有按个数算的规则，不用改；要加个数请直接说一句，比如「超过 8 个人提醒我」。",
        "en": "This rule does not count anything, so there is nothing to change. To add a "
             "threshold, just say it, for example \"alert me when more than 8 people appear\".",
    },
    # 「几个人」「3-5 个人」这种没给准数的数量（12-07 他拍：追问一次 + 候选阈值 + 手工输入）。
    # 那句手工输入的说法必须在问话里出现：只有候选按钮的话，客户心里的数是 8 就没法说，
    # 而这一问的点选与打字走的是同一条路（回传的都是整句，交模型落阈值）。
    "ask_count": {
        # {what}/{unit} 由 :func:`count_subject` 从客户这句里数的那个对象推（判据在那一格的注释）：
        # 「路上车多的时候通知我」问成「这句的人数还没给准数」，客户读到的是两句不相干的话。
        # 人那一支必须逐字等于改动前那份 —— 钉这条问句的测线与整屏文案基线读的都是它。
        "zh": "{what}这类画面里能看出个大概，不过这句的{what}还没说准数，数起来就不准了。"
              "您想按几{unit}算？可以点下面一个，也可以直接回一句，比如「超过 8 {unit}就提醒」，"
              "我们就按这个数来设置，可以吗？",
        "en": "The count in this rule isn't set yet. How many should trigger it? "
              "Pick one below, or say it in one sentence, e.g. \"alert me when more than 8\".",
    },
    # 客户这句里一个数字都没有（「几个人聚集」）：没有候选可摆，问句就不能再说"可以点下面一个"。
    # 「直接回一句」这条说法两版共用 —— 手工输入那条路不能因为有没有候选而换个词，
    # 否则钉"问句必须给手工输入"的测线只管得住一版。
    "ask_count_manual": {
        "zh": "{what}这类画面里能看出个大概，不过这句的{what}还没说准数，数起来就不准了。"
              "您想按几{unit}算？直接回一句就行，比如「超过 5 {unit}就提醒」，"
              "我们就按这个数来设置，可以吗？",
        "en": "The count in this rule isn't set yet. How many should trigger it? "
              "Just say it in one sentence, e.g. \"alert me when more than 5\".",
    },
    # 12-13 引导缺口②：客户给的是**一个区间**（「3-5 个人」「5、6 只羊」）而不是一个数。
    # 一条规则只有一个阈值，按下限设就是"3 个就报"、按上限设就是"5 个才报"，两句都不是
    # 他说的范围（宏视那条期望写的就是「需要拆成两条规则才准」）。以前这一屏只问「按几{unit}算」
    # —— 说出了"是个范围"，却没说下一步做什么。问句里念的两个数就是下面按钮上那两个
    # （11-26 区域那一问照出来的老规矩：问话与候选不是同一份东西，客户读到的是两句不同的话）。
    "ask_count_split": {
        "zh": "您说的 {low} 到 {high} {unit}是个范围，而一条规则只按一个数判，所以拆成两条更准："
              "头一条按 {low} {unit}算、第二条按 {high} {unit}算。"
              "可以点下面一个先设头一条，也可以直接回一句按另一个数设，我们接着配，可以吗？",
        "en": "\"{low}-{high}\" is a range, but one rule watches a single number, so set it as "
              "two rules: one at {low}, one at {high}. Pick one below to set the first, or just "
              "say the other number and we'll add it - is that okay?",
    },
    # 撤销某一格（12-07 DEV 测试记录：「取消门口的勿扰」被回成「还没听出你要盯哪一类事件」）。
    "retract_done": {
        "zh": "已把{what}撤掉，其余不动。",
        "en": "Removed {what}; everything else stays as it is.",
    },
    "retract_nothing": {
        # 「那一格」是我们说界面的话；把这五个名字直接列出来，客户照着打就行。
        "zh": "现在没有{what}，不用撤。要撤别的，直接说名字就行：勿扰、关注、时间段、生效日、检测区域。",
        "en": "There is no {what} to remove right now. To drop something else, name the field "
              "(mute, watch, time window, active days, monitored area).",
    },
    # 「8-10不要提醒」这类被排除的时段：我方取的是补集，必须把这一跳说出来。
    # 不说就等于把用户的意思在我们手里翻了个面，他还以为设的是自己说的那两小时。
    "time_negated_window": {
        "zh": "时间按「{word}不提醒」取反设成 {window}（这段时间之外才提醒；"
              "要改成别的直说，或把这段时间单独设成勿扰）。",
        "en": "Time window set to the complement of \"{word}\" — alerts only outside it "
              "({window}). Say the exact range if you meant something else.",
    },
    # 宏视清单四.4「不支持的语种要明确提示用户切换语言」（12-02 他拍：要提示）。
    # 这一句只挂在**没登记的码**上：登记过的 24 码走的是有文字尺子那条路，没带 lang 的
    # 更不能提示（那是 24 万条老报文的现状）。仍照常按那门语言回（11-25「大模型认得就
    # 不存在限制」），只是把「这一屏我们没校对过」说出来，让他们知道该换一门。
    "lang_note": {
        # 「正式上线」是我们发版的说法，客户读到的是「这门语言 support 了没有」。
        "zh": "这门语言我们还没正式支持，上面几句是自动改写的，用词可能不准；"
              "建议在语言设置里换成已支持的语言。",
        "en": "This language is not officially supported yet — the wording above is "
              "machine-rewritten and may be off. Switch to a supported language in your "
              "language settings.",
    },
}


#: 模型写的解释句要过的红线（12-10 他定：所有解释句交给模型，模板只作回落）。
#: 红线不是"写得像不像人话"，是那三条一直归代码管的性质：**不许替我方承诺、
#: 不许凭空造说法、结尾必须有客户当下做得动的动作**（12-08 定过第三条，
#: 12-09 定过「没有出处的风险话不能替我方承诺」—— 现在出处由模型写，所以这三条只能靠闸）。
SAY_PROMISE_WORDS = ("保证", "一定能", "绝不会", "不会有误", "准确无误", "百分之百", "100%",
                     "已保存", "已经保存", "已下发", "已写入", "已经设置好", "没有问题")
#: 结尾要有的动作词（中英各一族）：没有这些就是"请再看一遍说明"那种死句。
SAY_ACTION_WORDS = ("选", "点", "说", "确认", "改", "补", "pick", "tap", "say", "confirm", "choose")
SAY_MAX_CHARS_CJK = 90
SAY_MAX_CHARS_LATIN = 240


#: 不许出现在客户屏上的内部分类名（12-14 他这条：「你没有引用原话中光线这个对象，
#: 一点理由都没讲」—— 追下去发现屏上那句是模型照抄提示词正文里的分类术语）。
#: 这些是我方描述实现的话，客户读不懂也做不了动作；模型写出这种句子就回退模板。
SAY_INTERNAL_WORDS = ("画面质量类", "能力边界", "兜底", "降级", "归一", "阈值",
                      "规则引擎", "命中判定", "监控对象", "抽取")


def model_say_ok(say: str, *, candidates=(), lang: str = "", text: str = "") -> str:
    """模型写的那句解释能用就回它，不能用回空串（调用方落到固定模板）。

    六道校验，全部是**性质**，不比字面：
      1. 非空、不超长（汉字屏 90 字、其他 240 字符）—— 超长的句子在手机上会盖掉那一问；
      2. ``candidates`` 非空时，句子里必须出现候选之一：不许凭空造一个说法给客户点；
      3. 不许出现承诺词（``SAY_PROMISE_WORDS``）：能力边界由宏视定义，模型无权替我方承诺；
      4. 必须含一个当下做得动的动作词（``SAY_ACTION_WORDS``）；
      5. 外语屏不许混进汉字（``lang`` 非中非英时）—— 客户读到一串汉字就是屏串了；
      6. 不许把内部记号带出去（``[[ ]]``、``PIA``、``unknown`` 这类）；
      7~8 是**观测**（12-14 定：先只记数，不改道）：传了 ``text`` 时看句子里有没有引着
         客户自己那个词（没引 → 记 ``say_without_quote``），以及有没有出现内部分类名
         （出现 → 记 ``say_internal_word``）。为什么不直接拦：拦下来回退的固定模板会让
         路由变化（实测 9 条测线 ``pending_confirm → clarify``），而真正要修的是判据那一格
         ——「这东西识别能不能框出来」该并到 :func:`subject_kind` / :func:`observability`
         那条轴上（等那条轴的主人合并落定后一起改），不是拦词。
    """
    s = str(say or "").strip()
    if not s:
        return ""
    code = lang_of(lang)
    cjk = base_lang(code) == "zh"      # 中文系（简繁）用 zh 版；其余 23 门一律按非汉字屏判
    limit = SAY_MAX_CHARS_CJK if cjk else SAY_MAX_CHARS_LATIN
    if len(s) > limit:
        return ""
    want = [str(x or "").strip() for x in (candidates or ()) if str(x or "").strip()]
    if want and not any(x in s for x in want):
        return ""
    low = s.lower()
    if any(w.lower() in low for w in SAY_PROMISE_WORDS):
        return ""
    if not any(w in low for w in SAY_ACTION_WORDS):
        return ""
    if not cjk and re.search(r"[一-鿿]", s):
        return ""
    if "[[" in s or "]]" in s or "PIA" in s or "unknown" in low:
        return ""
    if any(w.lower() in low for w in SAY_INTERNAL_WORDS):
        # 只记账，不改道（12-14 他这句：「为啥是禁用词，你图像识别时能识别光线这一类的吗？」）
        # —— 拦词治的是措辞，真正要治的是「这东西能不能框出来」，该并到 subject_kind 那条轴
        legacy_fallback("say_internal_word")
    src = re.sub(r"\s+", "", str(text or ""))
    if src or candidates:
        quoted = [q.strip() for q in re.findall("[" + "「『“‘'" + "](.{2,12}?)[" + '」』”’"' + "]", s) if q.strip()]
        # 引号里的东西必须**对得上实物**：要么出现在客户那句原话里，要么就是这一屏
        # 给出的那条写法（子串核对，不建词表）。一个都没有 = 通用套话，回退模板
        pool = src + "|" + "|".join(re.sub(r"\s+", "", str(x or "")) for x in (candidates or ()))
        if not any(re.sub(r"\s+", "", q) in pool for q in quoted):
            # 观测，不改道：这句能用还是用它，但记一笔，等提示词把遵守率提上去再升级为闸
            legacy_fallback("say_without_quote")
    return s


def say_or_fall(say: str, fallback: str, *, candidates=(), lang: str = "",
                text: str = "") -> str:
    """模型那句能用就用它，否则用固定模板 —— 两条都不给时不空屏（回模板）。"""
    return model_say_ok(say, candidates=candidates, lang=lang, text=text) or str(fallback or "")


def ui_text(key: str, lang: str = "", **fmt) -> str:
    """程序写死的那句展示文案，按 lang 取。

    11-25 改了兜底那一版：清单外的语言以前落到中文，外语客户读到的是整句汉字；现在底稿落
    英文（``base_lang``），再由 :func:`localize_screen` 改写成本屏那门语言 —— 改写没成时
    留下一句英文，比留下一句汉字更容易被读懂，也不会出乱码。

    ``fmt`` 是给带槽位的那几条用的（如「{said}」念客户自己的说法），与
    :func:`reason_text` 同一写法：不传就原样回模板，传了就填。
    """
    row = UI_TEXTS[key]
    code = lang_of(lang)
    tpl = row.get(code) or row[base_lang(code)] or row["zh"]
    return tpl.format(**fmt) if fmt else tpl


#: 归因句（``business_reason``）的句子表。这一格是客户在推送和手机上直接读的那句话，
#: 属于对客文字，所以和 ``UI_TEXTS`` 同样按 lang 取底稿。
#: 11-26 之前这几句是硬编在 :func:`match` 里的中文字面量，只有依据句和疑似句有英文分支，
#: 于是 ``lang=en`` 拿到的是「命中重点关注事件：人员经过 (basis: …)」这种中文主干配英文括弧
#: （真机实测，同一张双目图）。底稿仍只有中英两份：非中英由 :func:`localize_screen` 改写成
#: 本屏那门语言，改写不过关时留下一句英文 —— 整句英文读得懂，混排两种语言读不懂。
#: 中文那一份逐字保持原样：正文基线与契约测线钉的就是这些句子。
REASON_TEXTS = {
    "list_sep": {"zh": "、", "en": ", "},
    "sep_mute": {"zh": "；同时", "en": "; also "},
    "sep_window": {"zh": "；", "en": "; "},
    "unnamed": {"zh": "未命名区域", "en": "unnamed areas"},
    # 12-09 UAT N-010「规则匹配说明表达不通顺」：这几格是宏视 App 直接推给用户看的那句话，
    # 原来写的是我方内部的叫法（「勿扰兜底」「有效目标」「这一帧」）—— 用户不知道「兜底」是什么，
    # 也不知道「有效」是谁判的。改成说清画面上有什么、所以这次为什么不提醒。
    "no_target": {
        "zh": "画面里没有人、车这些要盯的目标（勿扰那一档接着判）",
        "en": "No person, vehicle or other watched target in this frame (the do-not-disturb "
             "rule is judged next).",
    },
    "no_target_abstract": {
        "zh": "按你设的「环境类勿扰」：画面里没有人、车这些目标，不提醒",
        "en": "Per your \"environment do-not-disturb\" rule: no person, vehicle or other target "
             "in this frame, so no alert.",
    },
    "focus_hit": {
        "zh": "命中重点关注事件：{labels}",
        "en": "Matched watch events: {labels}",
    },
    "mute_hit": {
        "zh": "命中勿扰事件：{labels}",
        "en": "Matched do-not-disturb events: {labels}",
    },
    "window_out": {
        "zh": "拍摄时间不在检测时间段内（{tr}）",
        "en": "The capture time is outside the monitored window ({tr}).",
    },
    "window_out_clause": {
        "zh": "拍摄时间不在检测时间段内（{tr}）",
        "en": "the capture time is outside the monitored window ({tr})",
    },
    # 「哪几天」那一刀必须和钟点那一刀分开说：客户配的是「周六」，画面是周三晚上拍的，
    # 归因写成「不在检测时间段内」是错的 —— 时间段恰好对，对不上的是日子。
    # 混成一句会让人去改钟点，而那是客户自己说好的两小时。
    "day_out": {
        "zh": "拍摄那天不在生效日里（生效日：{days}）",
        "en": "The capture date is not one of the active days (active days: {days}).",
    },
    "day_out_clause": {
        "zh": "拍摄那天不在生效日里（生效日：{days}）",
        "en": "the capture date is not one of the active days (active days: {days})",
    },
    # 12-02 数量那一层：客户配的是「超过3个人」，这一帧只数到 2 个 —— 不写出来，
    # 「两人经过没报」在客户眼里就是漏报，而事实是我们按他写的阈值判的。
    "count_short": {
        "zh": "；「{label}」这条要{mode}{need}个，画面里可见 {seen} 个，没达到",
        "en": "; \"{label}\" needs {mode} {need}, this frame shows {seen}, so it is not matched",
    },
    # 12-02 他拍的 C：模型漏给 count 那一格时**不压**，但要把「这次没核到个数」说出来 ——
    # 不说就等于我方悄悄退回了「只判有没有」，客户还以为自己配的阈值在生效。
    "count_unverified": {
        "zh": "；「{labels}」这条写了数量，这次没数出有几个，先按有没有出现判",
        "en": "; \"{labels}\" mentions a count, but the number could not be verified in this "
             "frame, so it was matched on presence only",
    },
    # 语料 #20「3-5 个人」的期望是「有条件能·追问后设（区间要拆两条）」。我方不拆、
    # 也不为它新加一问（一次运行只问一个歧义是 11-26 定的），落下来按下限判 ——
    # 但必须说清判的是哪一头，否则客户以为「超过上限」也算在这条里。
    "count_range": {
        # 12-09 UAT N-010 同上一条同一族：「一档区间」「上限不参与」是我方话，
        # 用户读得懂的是「够几个人算」和「上限这次不管」。
        "zh": "；「{labels}」写的是一段人数区间，这次按下限判：够下限就算命中，上限这次不管；"
              "要改成「超过上限才提醒」，再说一句就行",
        "en": "; \"{labels}\" gives a range, judged here against the lower bound (meeting it "
             "counts as a match; the upper bound plays no part) - state the upper bound "
             "separately if you need it",
    },
    # 12-02 他拍的预期管理：这几类是按姿态与位置推出来的，单帧本来就易错，
    # 不管把握度多高都先说一句。措辞要给依据和用法，不写「可能不准请谅解」那种话。
    "event_caveat": {
        # 「单帧」「人工复核」是内部叫法（12-09 UAT N-007 逐字点过）：推送那句要说的是
        # 「一张画面可能看错」和「再人工看一眼」。
        # 12-11 刀二：这句原先写死「按**人**的姿态和位置看出来」，于是「牛走出围栏」「钱箱开启」
        # 也照这句挂（数出来 17 句）—— 牛没有"人的姿态"。改成不点对象的中性说法：
        # 判别力没丢（还是要说"这条是推断的、会看错"），但不会再对动物/物件说不通的话。
        # 没走"按类别换措辞"那条路：那要靠词表判对象，而「吸烟出现」会被词根表判成烟雾类，
        # 错得更隐蔽。
        # 12-13 去掉尾巴「建议当线索用，再人工看一眼」：前半句已经说了"一张画面可能看错"，
        # 后半句是每屏都挂的通用指令（跨 46 条用例一字不差），客户读着就是套话，
        # 而且"再人工看一眼"这件事在配置屏上他什么也做不了（要复核是在推送那一端）
        # 12-13 第二轮（现场：「没穿反光衣/工服通知我」）：原句写「不是直接认出的**动作或物件**」
        # —— 那条规则的对象是**人**，把他说的目标称作"物件"读着就是胡说；而「这类不是…」
        # 与同屏那颗「（推荐）」并排，客户读成"你推荐了又说认不出"。改成只说**这一条靠什么判**：
        # 照目标外形直接认 vs 要看画面里的样子和位置 —— 对人、对动物、对物件状态都成立，
        # 仍然不点对象类别（不回到 12-11 撤掉的那条词表路）。
        "zh": "「{labels}」这一条不是照目标外形直接认出来的，是按画面里的样子和所处位置"
              "推断出来的，一张画面可能看错。",
        "en": "\"{labels}\" aren't read straight off the target itself - they're inferred from "
              "how things look and where they sit in the frame, and a single frame can misjudge "
              "them.",
    },
    "not_matched": {
        "zh": "未命中任何重点关注事件",
        "en": "No watch event matched.",
    },
    "no_focus_cfg": {
        "zh": "这条规则没设要关注的事件，画面里虽然有目标，也不提醒",
        "en": "No watch events are configured, but this frame has a useful subject.",
    },
    "by_hongshi": {
        # 这句拼在 ``business_reason`` 尾巴上，最终用户在宏视 App 里读得到，所以不写品牌名。
        # 「最终是否告警由宏视规则引擎判定」这句契约照旧写在接口文档 §7.2/§8，只是不搬到
        # 用户屏幕上（键名留着是内部记号，不外发）。
        "zh": "。是否提醒由系统规则判定",
        "en": ". Whether an alert is sent is decided by the system rules.",
    },
    "region_all_outside": {
        "zh": "；本帧 {n} 个目标都在你框的区域外（{names}）",
        "en": "; all {n} subjects in this frame are outside the areas you marked "
             "({names})",
    },
    "region_split": {
        "zh": "；区域内外：框内 {n_in} 个、框外 {n_out} 个",
        "en": "; inside the marked areas: {n_in}, outside: {n_out}",
    },
    "rule_region_outside": {
        # 12-09 文案那一族：「有关注项的目标」「已按该条规则不计入」是写代码的口气。
        # 用户在推送里要读到的是：目标在画面里，但不在他圈的那块，所以这条没报。
        "zh": "；要盯的目标都出现在这条规则圈的检测区域外面，所以这条没算",
        "en": "; a watch rule's targets fell outside the areas it is bound to, so it is "
             "not counted",
    },
}


def reason_text(key: str, lang: str = "", **fmt) -> str:
    """归因句的一句，按 lang 取底稿（清单外落英文，同 :func:`ui_text` 那条兜底）。"""
    row = REASON_TEXTS[key]
    code = lang_of(lang)
    tpl = row.get(code) or row[base_lang(code)] or row["zh"]
    return tpl.format(**fmt) if fmt else tpl


# ---------------------------------------------------------------------------
# 整屏本地化（11-25）：给客户看的那一屏跟着 lang 走，落库的取值一个字不动
# ---------------------------------------------------------------------------
#
# 11-24 那一刀只做到「模型写的句子按 lang」。程序写死的这一批（8 条状态与追问文案、
# 确认复述、note、候选显示名）仍然只有中英两版，于是 11-25 拿真服务量了一次客户视角：
# 5 种语言 × 追问/确认/做不到三屏，15 屏里 11 屏混着中文 —— 泰语用户点到的那一屏整句是
# 「这条需求没说是哪种场景」，阿语用户的确认屏三格全中文。客户读的是那一屏，不是 config。
#
# 补法不再走「按语言开 24 份常量」：没经母语者校对的小语种句子由我方机翻后当成对客文案
# 发出去，是第二次犯「模型随口填的钟点」那个错。所以让模型写，程序只钉两条能确定的事：
# ① 这一屏用的是不是它自己的文字；② 句子里的取值跟 config 是不是同一份。
# 任一条不过 → 那一句留中英模板（宁可读不懂，也不能看见一句把 22:00 说成 23:00 的泰文）。

#: 各文字的码位范围（判「这一句是用什么文字写的」的尺子；每个值都是完整的字符类）
SCRIPT_RANGES = {
    "han": r"[㐀-䶿一-鿿豈-﫿]",
    "kana": r"[぀-ゟ゠-ヿ]",
    "hangul": r"[가-힯]",
    "arabic": r"[؀-ۿ]",
    "hebrew": r"[֐-׿]",
    "thai": r"[฀-๿]",
    "devanagari": r"[ऀ-ॿ]",
    "cyrillic": r"[Ѐ-ӿ]",
    "myanmar": r"[က-႟]",
    "khmer": r"[ក-៿]",
    "georgian": r"[Ⴀ-ჿ]",
    "ethiopic": r"[ሀ-፿]",
    "latin": r"[A-Za-zÀ-ɏ]",
}
#: 码 → (这一屏允许出现的文字集合, 给模型看的语言名)。表外的码按「拉丁 + 汉字」放行，
#: 因为宏视清单里剩下那十几门（越/印尼/土/匈/罗/捷/斯洛伐克/丹/波兰/葡/西/德/意）都是拉丁。
LANG_WRITING = {
    "cht": (("han",), "繁體中文"),
    "ja": (("han", "kana", "latin"), "日本語"),
    "ko": (("hangul", "latin"), "한국어"),
    "ar": (("arabic", "latin"), "العربية"),
    "fa": (("arabic", "latin"), "فارسی"),
    "he": (("hebrew", "latin"), "עברית"),
    "th": (("thai", "latin"), "ไทย"),
    "hi": (("devanagari", "latin"), "हिन्दी"),
    "ru": (("cyrillic", "latin"), "русский"),
    "uk": (("cyrillic", "latin"), "українська"),
    # 下面这 14 码是 11-29 补的：这张表原先只登了 10 码，其余走
    # ``LANG_WRITING.get(code, ((), code))`` 那个默认值 —— 第二格是**给模型看的语言名**，
    # 填成码本身等于只告诉模型「target_language = kd」。能认出的 ISO 码（fr/de/es…）侥幸还对，
    # ``kd``（宏视那 24 码里的丹麦语，不是 ISO 码）就被猜成了韩语，实测 10 屏里 8 屏出韩文。
    # 现在每门都上表：拉丁文字的语言尺子是 latin，名字用该语言的自称。
    "de": (("latin",), "Deutsch"),
    "fr": (("latin",), "français"),
    "ita": (("latin",), "italiano"),
    "es": (("latin",), "español"),
    "pt": (("latin",), "português"),
    "tr": (("latin",), "Türkçe"),
    "hu": (("latin",), "magyar"),
    "ro": (("latin",), "română"),
    "id": (("latin",), "Bahasa Indonesia"),
    "cs": (("latin",), "čeština"),
    "sk": (("latin",), "slovenčina"),
    "pl": (("latin",), "polski"),
    "vi": (("latin",), "tiếng Việt"),
    "kd": (("latin",), "dansk"),
}
#: 汉字对这些语言是本族文字；其余语言屏上出现汉字就是没翻
HAN_OK_LANGS = frozenset({"cn", "cht", "ja"})
#: 中文是现状基线（逐字节不变），英文那 8 条文案是校对过的常量 —— 再让模型翻一遍等于
#: 把校对过的句子交给运气。只有其余各门需要这一次调用。
#: 简体（现状基线，逐字节不变）与英文（那 8 句是校对过的常量，再翻一遍等于把校对过的句子交给
#: 运气）不改写。**繁中 11-25 起要改写**：模板只有中英两版，以前传 ``cht`` 屏上是简体字，
#: 跟「传什么语言回什么语言」不符；简→繁这一步不碰数字，风险也最小。
NO_LOCALIZE_LANGS = frozenset({"", "cn", "en"})
#: 各文字的数位写法 → ASCII。不先换成 ASCII 就没法和 config 里的 22:00 比。
NON_ASCII_DIGITS = {
    "arabic": "٠١٢٣٤٥٦٧٨٩", "extended": "۰۱۲۳۴۵۶۷۸۹",
    "thai": "๐๑๒๓๔๕๖๗๘๙", "devanagari": "०१२३४५६७८९",
}


def _to_ascii_digits(text) -> str:
    out = str(text or "")
    for row in NON_ASCII_DIGITS.values():
        out = out.translate(str.maketrans(row, "0123456789"))
    return out


def _script_kinds(text) -> set[str]:
    t = _to_ascii_digits(text)
    return {name for name, pat in SCRIPT_RANGES.items() if re.search(pat, t)}


#: 繁体专属字（简体写法另有一字）：这些字**不会**出现在规范简体文本里，所以命中一个就够
#: 说明写这句的人在用繁体。码位分不出简繁（同区同段），只能靠这张表；覆盖的是监控配置
#: 那类句子里真会出现的说法，不是全表 —— 漏了就仍按简体服务，与今天的行为一致。
#: 刻意不放「台/面/东/干/于」这类简繁同形或一简对多繁的字。
_TRAD_ONLY_CHARS = frozenset(
    "個們這這樣說話語時間後來點開關門內區對發現實體際網絡線監視聽攝錄報電機廠倉場廣園車輪駕駛"
    "邊遠處見聲響鎖鑰應該會與為從還沒讓經過愛義習學訓練總結費資銀錢價購買賣銷統濟業務級數據員頭臉"
    "體膚醫藥護髮飛馬鳥魚龍風雲陰陽廳樓庫鋪舖喺裏裡嗎請謝雙葉萬億國圖書畫號單稱類異顯鏡鐵銅鏈頻"
    "輕靜軌運達連週舊盡傳傷優備複雜純細組織織給絡縣級維護麼講幫館幹嚴積穩簡聯禮")

#: 没带 ``lang`` 时，从这句话自己的文字取语种用的那张表。一种文字基本只服务一门语言的
#: 才进来；``hi`` / ``he`` / ``my`` / ``km`` / ``ka`` / ``am`` 不在那 24 码里，但形状像个码，
#: :func:`lang_of` 收得下，交给模型按 ISO 639 去认。
TEXT_LANG_BY_SCRIPT = (
    ("khmer", "km"), ("myanmar", "my"), ("georgian", "ka"), ("ethiopic", "am"),
    ("thai", "th"), ("devanagari", "hi"), ("hangul", "ko"), ("kana", "ja"),
    ("arabic", "ar"), ("hebrew", "he"), ("cyrillic", "ru"),
    ("han", ""), ("latin", "en"),
)


def is_traditional(text: str) -> bool:
    """这句汉字里有没有繁体专属字（判据见 :data:`_TRAD_ONLY_CHARS`）。"""
    return any(c in _TRAD_ONLY_CHARS for c in str(text or ""))


def lang_of_text(text: str) -> str:
    """这一句没带 ``lang`` 时，按这句话自己写的是什么文字判语种。

    「传啥语言就用啥语言回」还有另一半没落地：宏视不传 ``lang`` 是常态（挂起续跑只回一句
    答案），于是一句英文收到的是整句中文，客户读着像机器没听懂。汉字仍回 ``LANG_DEFAULT``
    ——那是 24 万条老报文逐字节不变的基线；纯数字、纯标点这种没有文字可判的也回基线，
    不凭空换语言。拉丁一律英文：越南语、印尼语、西班牙语都用拉丁，程序无从分辨，
    而英文正是定过的兜底（不乱码、外语客户至少读得懂）。

    12-07 补的第三支：**汉字里再分简繁**。繁体句子不带 ``lang`` 时以前落到简体底稿，
    实测那一屏是「简体问句 + 繁体候选」两样文字混着（``options_display`` 走了本地化、
    ``reply`` 没走）。命中繁体专属字就按 ``cht`` 服务，屏上那几格跟着改写成繁体。
    """
    t = _to_ascii_digits(text)
    for name, code in TEXT_LANG_BY_SCRIPT:
        if not re.search(SCRIPT_RANGES[name], t):
            continue
        if name == "han" and is_traditional(t):
            return "cht"
        return code
    return ""


def needs_localize(lang: str | None) -> bool:
    """这一条要不要花一次调用做本地化。

    中文（现状基线）与英文（那 8 句常量是校对过的）不发；其余都发 —— 包括清单外的码，
    这正是 11-25 放开白名单要覆盖的那批。
    """
    return lang_of(lang) not in NO_LOCALIZE_LANGS


def _clock_pairs(text) -> set[tuple[int, int]]:
    """一句里成对写出来的钟点（``22:00`` / ``٢٢:٠٠`` / ``๒๒.๐๐`` 都算），归到 24 小时。

    只认「时 + 分隔 + 分」，孤零零的数字（12 个人、24 小时）不当钟点：宁可漏判一次
    12 小时制的写法差异，也不要把「全天 24 小时」这种词判成跟 config 不一致。
    """
    out: set[tuple[int, int]] = set()
    for m in re.finditer(r"\b(\d{1,2})\s*[:：.]\s*(\d{1,2})\b", _to_ascii_digits(text)):
        hh, mm = int(m.group(1)), int(m.group(2))
        if hh <= 23 and mm <= 59:
            out.add((hh, mm))
    return out


def _clocks_match(text, want: set[tuple[int, int]]) -> bool:
    """译文里的钟点必须与 config 那份是同一组（12↔24 小时制的等价写法放过）。"""
    got = _clock_pairs(text)
    if not got or not want:
        return True
    hours = {h for h, _ in want}
    for h, m in got - want:
        if (h + 12) % 24 not in hours:
            return False
        if not any(mm in (m, 0) for hh, mm in want if hh in (h, (h + 12) % 24)):
            return False
    return True


def _tr_clocks(cfg: dict) -> set[tuple[int, int]]:
    """配置里出现过的钟点（几个窗都算）：本地化那一步拿它核对译文里的时刻没被改写。"""
    out: set[tuple[int, int]] = set()
    for tr in windows_of(cfg):
        for side in ("start", "end"):
            v = _to_ascii_digits(tr.get(side) or "")
            m = re.match(r"(\d{1,2})[:：.](\d{1,2})", v)
            if m:
                out.add((int(m.group(1)), int(m.group(2))))
    return out


def _han_runs(text) -> list[str]:
    return re.findall(r"[\u4e00-\u9fff]+", str(text or ""))


def _stray_han(text, allow_han: set[str] | None) -> str:
    """外语译文里**不属于取值清单**的汉字片段，用 ``/`` 连起来；干净就回空串。

    11-28 ECS 实测撞出来的：泰语那句翻成「ตรงกับการแจ้งเตือน重点关注」——
    ``重点关注`` 是我方自己的术语，模型把它原样留在泰文里。那不是「引用用户写的规则名」，
    是没翻完。所以 ``quote=True`` 那一路不能只判「有没有本屏文字」（半生不熟的一句也能过），
    还要判「句里的汉字是不是就那么几个允许的取值」——依据归代码核，语义归模型判，同一条口径。
    """
    allowed = allow_han or set()
    return "/".join(r for r in _han_runs(text) if r not in allowed)


def _line_ok(text, lang: str, want: set[tuple[int, int]], source: str,
             *, name: bool = False, quote: bool = False,
             allow_han: set[str] | None = None) -> str:
    """这一句能不能发给客户。

    清单外的码（``LANG_WRITING`` 里没有）不校验「用的是什么文字」—— 我们不知道该拿哪把尺子，
    硬按拉丁判会把一门本来翻对了的语言退回英文。仍然校验：不是空、没带内部记法、
    不是照抄原文、钟点跟 ``config`` 一致，以及**不是整句汉字**（除非这门本来就是中文系）。
    """
    """这一句能不能发给客户：能过回空串，不能过回一句原因（进日志，不进报文）。"""
    if not isinstance(text, str) or not text.strip():
        return "空"
    if PLACEHOLDER_RE.search(text):
        return "带内部记法"
    if "```" in text or "<|" in text:
        return "带代码块或控制标记"
    kinds = _script_kinds(text)
    if quote and lang not in HAN_OK_LANGS:
        # 外语屏上允许留下的汉字只有：用户自己写的规则名、画面报告过的标签、客户圈的块名
        # （都在这条任务的取值里，见 :func:`localize_screen` 算的那份 allow_han）
        stray = _stray_han(text, allow_han)
        if stray:
            return f"汉字不属于取值：{stray[:40]}"
    known = lang in LANG_WRITING
    allow = LANG_WRITING.get(lang, ((), ""))[0]
    if not kinds:
        # 表外码的尺子只有「是不是整句汉字」：缅文、高棉文这些我的表里还没登记的字母，
        # 判成「没有任何文字」会把翻对了的一句退回英文 —— 认不出文字不等于没写字
        return "" if not known else "没有任何文字"
    if not known:
        # 清单外：只挡「整句还是中文」和「照抄没翻」，不猜它该用什么字母
        if is_han_intent(lang) is False and kinds == {"han"}:
            return "出现中文"
        if not name and text.strip() == str(source or "").strip():
            return "与原文一字未改"
        if not _clocks_match(text, want):
            return f"钟点与 config 不一致 {sorted(_clock_pairs(text))} 不属于 {sorted(want)}"
        return ""
    if lang not in HAN_OK_LANGS and "han" in kinds and not (quote and set(allow) - {"latin"}):
        return "出现中文"          # 汉字单独一句：日志里这两种说法要能分开看
    # ``quote=True`` 是归因句那一路：句子里念的是**用户自己写的规则原文**（``focus_hit`` 收的
    # 就是他配的那个词，11-23 定的口径「他配的是什么就看到什么」），中文规则配外语屏时那一截
    # 本来就该是汉字 —— 按「不许汉字」判会把每一条都退回英文，等于这一刀白做。
    # 所以那种句子改判「有没有出现本族文字」：整句没翻时本族文字一个都没有，照样拦得住。
    # 只有拉丁文字的语言（越南语、印尼语、西班牙语）没有别的本族尺子，仍按「不许汉字」判。
    native = set(allow) - {"latin"}
    if quote and native and not kinds & native:
        return f"没出现{'/'.join(sorted(native))}"
    foreign = kinds - set(allow) - ({"han"} if quote and native else set())
    if foreign:
        return f"混进{'/'.join(sorted(foreign))}"
    if not name and text.strip() == str(source or "").strip():
        # ``name=True`` 是候选名：日语里「家庭」「道路」与中文**本来就是同一个词**，
        # 照抄才是对的翻译，按「一字未改」判不合格会把这些语言的候选名整格丢回中文
        # （11-25 实测 ja 追问屏就折在 ``[0]家庭``、``[5]道路`` 两项上）。
        # 非汉字语言仍然由上面那条「出现中文」挡住没翻的。
        return "与原文一字未改"
    if not _clocks_match(text, want):
        return f"钟点与 config 不一致 {sorted(_clock_pairs(text))} 不属于 {sorted(want)}"
    return ""


#: 程序自己写的那几句里会出现的说法（用来认「这句 reply 是程序写的还是模型写的」）：
#: 模型写的建议句已经在跟着 lang 走，再翻一遍只会把它的措辞改掉。
def _program_texts() -> set[str]:
    out: set[str] = set()
    for row in UI_TEXTS.values():
        for v in row.values():
            out.add(str(v).split("{")[0].strip())
    return {x for x in out if len(x) > 6}


#: 本地化那一步的内部名 → 报文里那一格的名字。12-03 起对客只有一个方向：
#: ``xxx`` 恒中文底稿、``xxx_display`` 恒这一屏的语言，所以改写只往 ``_display`` 那格落，
#: 中文底稿永远原样（它同时也是我方核查「翻译有没有说错钟点」的那份依据）。
SCREEN_FIELDS = {"note": "note_display", "confirm_text": "confirm_text_display",
                 "business_reason": "business_reason_display", "reply": "reply_display"}


def _screen_lines(payload: dict) -> dict[str, Any]:
    """这一屏里由程序写的、客户直接读的那几格。

    ``reply`` 只在它确实等于本屏的复述句 / 追问句 / 某条固定文案时才要翻 —— 做不到那一屏的
    ``reply`` 是模型写的外语建议句，动它就是替模型重写一遍答案。
    ``config``、``clarify.options``（回传键）、``display`` 的规范值都不在这份里。
    """
    out: dict[str, Any] = {}
    for key, field in SCREEN_FIELDS.items():
        if key == "reply":
            continue          # reply 在下面单独判（它可能与复述句同文）
        if payload.get(field):
            out[key] = str(payload[field])
    cl = payload.get("clarify") or {}
    if cl.get("question_display"):
        out["question"] = str(cl["question_display"])
    if cl.get("options"):
        out["options"] = [str(x) for x in cl["options"]]
    # 「做不到」那一屏的可点选项带的那句解释（差在哪一层）：它是程序拼的，不是模型写的，
    # 所以跟 note / 追问句一样要跟着本屏走（11-30 加 alternatives 那一格时一并接上）。
    alt = payload.get("alternatives") or {}
    if alt.get("note_display"):
        out["alt_note"] = str(alt["note_display"])
    # ``display`` 是把 config 的规范值配一份显示名，客户界面拿它渲染 —— 整屏都翻了、
    # 这一格还留着中文，就是同一屏两种语言（11-25 首次实测就漏在这一格）。
    seen: list[str] = []
    for row in (payload.get("display") or {}).values():
        for v in (row if isinstance(row, list) else [row]):
            s = str(v).strip()
            # 按屏面上出现的先后去重，不按字典序：模型要「同样顺序」回一份，
            # 顺序对得上才是可校验的；字典序会把 scene 和 focus_events 交错成一列没人认得的清单
            if s and s not in seen:
                seen.append(s)
    names = seen
    if names:
        out["names"] = names
    reply = str(payload.get("reply_display") or "").strip()
    if reply:
        same = {str(out.get("confirm_text") or "").strip(),
                str(out.get("question") or "").strip()}
        if reply in same or any(t and t in reply for t in _program_texts()):
            out["reply"] = reply
    return out


async def localize_screen(payload: dict, lang: str, *, usage_out: dict | None = None,
                          model: str | None = None, enable_thinking: bool | None = None,
                          fallback: str | None = None,
                          config: dict | None = None) -> dict:
    """把这一屏的程序文案改写成 ``lang``，只替换校验得过的那几格，其余原样留着。

    只在 :func:`needs_localize` 为真时调用。**最多两次**：第一次哪几句不合格，就把那几句
    和不合格的原因回灌过去要它重写一遍（和 Schema 回灌同一套思路 —— 已经付过一次钱的
    那句，问一句「按这个原因再来一遍」比直接丢掉划算）。第二次还不合格的才回落，
    回落的是**那一句**，同屏其它已经改好的照发。

    失败面全部按「不如不翻」处理：模型没答、答得不合结构、整个调用抛异常 —— 这一屏
    原样回中英，**不会因为这一步把整条请求搞坏**。每次回落都打到 stdout（``[localize]``
    那行，带 token 数），哪门语言的写法该补表，靠那行数出来的。
    """
    code = lang_of(lang)
    billed = usage_out if isinstance(usage_out, dict) else {}
    lines = _screen_lines(payload)
    # 模型写的那句「做不到 + 替代建议」正常已经跟着 lang 了；但它偶尔把替代事件的**名字**留在
    # 中文里（11-25 实测西语那屏：``Sugerencia: configurar una alerta por '物品被拿走'``）——
    # 客户读到的是句西语里嵌着一个看不懂的中文词。这种也进同一次调用改写，不另开一次。
    if code not in HAN_OK_LANGS and "reply" not in lines:
        r = str(payload.get("reply") or "")
        if r and "han" in _script_kinds(r):
            lines["reply"] = r
    if code in NO_LOCALIZE_LANGS or not lines:
        return payload
    # 接口一的那一屏把 config 带在 payload 里；接口二的对客出口只有判定结果，
    # 钟点那份在调用入参里，所以给它留一个显式入口（11-26 加）。
    cfg = config if config is not None else (payload.get("config") or {})
    want = _tr_clocks(cfg)
    # 归因句里可以合法留下的汉字：用户自己写的规则名（focus/mute 收的就是原话）、画面报告过
    # 的标签、客户自己圈的块名。外语屏上出现别的汉字，就是没翻完（见 :func:`_stray_han`）。
    allow_han = {str(x) for x in (
        list(payload.get("focus_hit") or []) + list(payload.get("mute_hit") or [])
        + list(payload.get("detected_events") or [])
        + list(((payload.get("region_check") or {}).get("names")) or [])) if x}
    # 表外码第二格必须留空：``label = name or lang_label(code)`` 才会落到「按 ISO 639 去认」
    # 那句说明上。以前默认是码本身，等于把 ``kd`` 这种非 ISO 写法直接当语言名发给模型。
    allow, name = LANG_WRITING.get(code, ((), ""))
    label = name or lang_label(code)
    system = ap.LOCALIZE_SYSTEM.replace(
        "{script}", f"{label}（这一屏允许出现的文字：{'/'.join(sorted(allow))}）")
    out = dict(payload)
    dropped: list[str] = []
    prev: dict | None = None
    # 确认屏那一路 reply 与 confirm_text 是同一句程序文案，本地化之后要一起走
    # （比的是**这一屏那一版**：主格现在是中文底稿，两者永远不相等）
    reply_was_confirm = bool(lines.get("confirm_text")) and str(
        payload.get(SCREEN_FIELDS["reply"]) or "").strip() == str(
        lines.get("confirm_text") or "").strip()

    for attempt in (1, 2):
        body = {
            "target_language": label,
            "keep": {"time_ranges": windows_of(cfg),
                     "focus_events": cfg.get("focus_events") or [],
                     "mute_events": cfg.get("mute_events") or [],
                     "scene": cfg.get("scene"),
                     "options_return_values": lines.get("options", [])},
            "source": lines,
        }
        user = json.dumps(body, ensure_ascii=False)
        if attempt == 2 and dropped:
            # 只回灌上一轮不合格的那几句，别把已经改好的再赌一遍
            retry = {k: d.split(":", 1)[1] for d in dropped
                     for k in [d.split(":")[0]] if k in lines or k == "options_display"}
            user += "\n\n上一次这几项不合格，按原因重写这几项，其余照旧：" + json.dumps(
                {"rejected": retry, "your_last_answer": prev or {}}, ensure_ascii=False)
        try:
            raw, _ = await with_fallback(
                lambda model: chat_completion(system, user, temperature=0.0, model=model,
                                              enable_thinking=enable_thinking,
                                              usage_out=billed),
                model=model, backup=fallback)
            got = _safe_json(raw)
        except Exception as e:
            print(f"[localize] lang={code} 第 {attempt} 次调用没成："
                  f"{type(e).__name__}: {str(e)[:120]}", flush=True)
            return out if attempt == 2 else payload
        if not isinstance(got, dict):
            print(f"[localize] lang={code} 第 {attempt} 次回的不是 JSON 对象", flush=True)
            return out if attempt == 2 else payload
        prev = got
        out, dropped = _apply_lines(out, got, lines, code, want,
                                    reply_was_confirm=reply_was_confirm,
                                    allow_han=allow_han)
        if not dropped:
            break

    return out


def _apply_lines(out: dict, got: dict, lines: dict, code: str,
                 want: set[tuple[int, int]], *, reply_was_confirm: bool = False,
                 allow_han: set[str] | None = None
                 ) -> tuple[dict, list[str]]:
    """把模型那一份答案逐格过闸，能发的发、不能发的记原因。返回（新 payload，回落清单）。

    一格一判：``options_display`` 只要有一项不合格就整格丢（前端按下标对齐读这两列，
    半截本地化会让下标错位），其余各格互不牵连。
    """
    out = dict(out)
    dropped: list[str] = []
    for key in ("note", "confirm_text", "business_reason"):
        src = lines.get(key)
        if src is None:
            continue
        field = SCREEN_FIELDS[key]
        # 归因句里念的是用户自己写的规则原文，允许那一截是汉字（判据见 :func:`_line_ok`）
        why = _line_ok(got.get(key), code, want, src,
                       quote=(key == "business_reason"),
                       allow_han=allow_han if key == "business_reason" else None)
        if why:
            dropped.append(f"{key}:{why}")
        else:
            out[field] = got[key]      # 只动这一屏语言那格，中文底稿原样留着
    cl = dict(out.get("clarify") or {})
    if lines.get("question"):
        why = _line_ok(got.get("question"), code, want, lines["question"])
        if why:
            dropped.append(f"question:{why}")
        else:
            cl["question_display"] = got["question"]
    if lines.get("options"):
        vals = got.get("options_display")
        n = len(lines["options"])
        if not isinstance(vals, list) or len(vals) != n:
            dropped.append(f"options_display:条数不是 {n}")
        else:
            bad = [(i, w) for i, w in
                   ((i, _line_ok(v, code, want, lines["options"][i], name=True))
                    for i, v in enumerate(vals)) if w]
            if bad:
                dropped.append("options_display:" + " ".join(f"[{i}]{w}" for i, w in bad))
            else:
                # 回传值（options）一个字不动，只换显示名
                cl["options_display"] = [str(v) for v in vals]
    if lines.get("alt_note"):
        alts = dict(out.get("alternatives") or {})
        why = _line_ok(got.get("alt_note"), code, want, lines["alt_note"])
        if why:
            dropped.append(f"alt_note:{why}")
        else:
            alts["note_display"] = got["alt_note"]
            out["alternatives"] = alts
    if lines.get("names"):
        vals = got.get("names_display")
        n = len(lines["names"])
        if not isinstance(vals, list) or len(vals) != n:
            dropped.append(f"names_display:条数不是 {n}")
        else:
            bad = [(i, w) for i, w in
                   ((i, _line_ok(v, code, want, lines["names"][i], name=True))
                    for i, v in enumerate(vals)) if w]
            if bad:
                dropped.append("names_display:" + " ".join(f"[{i}]{w}" for i, w in bad))
            else:
                table = dict(zip(lines["names"], [str(v) for v in vals]))
                disp = {}
                for key, row in (out.get("display") or {}).items():
                    if isinstance(row, list):
                        disp[key] = [table.get(str(v), str(v)) for v in row]
                    else:
                        disp[key] = table.get(str(row), str(row))
                out["display"] = disp
    if cl:
        out["clarify"] = cl
    if lines.get("reply"):
        val = got.get("reply")
        # 确认屏那一路 reply 与 confirm_text 是同一句程序文案：模型只答了复述句时跟着走，
        # 不能因为它没重复输出一遍就把这格判空回落（白多打一次调用）
        if not isinstance(val, str) and reply_was_confirm and isinstance(got.get("confirm_text"), str):
            val = got["confirm_text"]
        why = _line_ok(val, code, want, lines["reply"])
        if why:
            dropped.append(f"reply:{why}")
        else:
            out["reply_display"] = val
    elif out.get("reply_display") and out.get("confirm_text_display") and \
            str(lines.get("reply")) == str(lines.get("confirm_text")):
        # 确认屏那一路 reply 就是复述句，跟着走
        out["reply_display"] = out["confirm_text_display"]
    return out, dropped


# ---------------------------------------------------------------------------
# 场景化事件推荐表 v0（文档 3.3.1/5.3：标签体系由宏视定义，此为示例数据）
# 只覆盖一部分场景：没模板的场景由 /api/ai/recommend 如实回「暂无推荐」，不编一份。
# ---------------------------------------------------------------------------
RECOMMEND_TABLE = {
    "商铺/门店": {
        "label": "商铺/门店-经营状况",
        "focus_events": ["人员进入", "人员出现"],
        "mute_events": ["宠物出现", "车辆出现"],
        "notes": "营业时间外有人进入重点关注；宠物与门店外普通车辆经过不提醒",
    },
    "家庭": {
        "label": "家庭-日常安全",
        "focus_events": ["人员进入", "包裹出现"],
        "mute_events": ["宠物出现", "人员出现"],
        "notes": "家人日常活动不提醒；有人进入或包裹送达时提醒",
    },
    "办公室": {
        "label": "办公室-值守",
        "focus_events": ["人员进入", "车辆出现"],
        "mute_events": ["宠物出现"],
        "notes": "非办公时间人员进入/车辆出现重点关注；日常人员活动不提醒",
    },
}

# ---------------------------------------------------------------------------
# 意图理解（自然语言 → 结构化配置，含能力边界前置判断）
# ---------------------------------------------------------------------------
# 四段正文搬到了 ``common/alarm_prompts``（那是编排台上能改的格子），这里只算程序要往
# 槽位里填的内容：值域清单来自设置中心，草稿与待澄清问题来自会话状态。
# 抽成两个私有函数是因为**预览和真跑必须走同一条拼装路**——页面在预览里说「这就是下一次
# 调用发出去的文字」，它就得真的调用这同一个函数，而不是自己再拼一遍近似版。

def _prompt_draft(draft: dict) -> dict:
    """进提示词的那份草稿：几何区域这一格**整个不给**。

    两个理由，第二个是走查当场撞出来的：
    ① 坐标是给 :func:`in_regions` 算「这个目标落在哪块里」用的，模型看着 0~1 的数对应不到画面
       （11-25 量过：让它报「这个事件由第几个目标支撑」可以，让它读框判断在不在框内不行）；
    ② 只给名字也不行 —— 11-26 走查时模型把「机动车道、店前人行道」这些块名原样抄进了
       ``region``，紧接着 :func:`ambiguity_kind` 就按「区域对不上画面里认得出的位置」反问一句，
       客户明明刚圈好框，却被问「你说的是哪块」。圈好的块不该反过来变成一句没头没脑的追问。

    区域这件事从界面到结果全程走代码：界面圈 → ``config.regions`` → 目标落块 → 事件级区域结论。
    提示词里只留客户**嘴上说**的那句 ``region`` 提示（「院子里」「门口那块」），那才是需要模型
    理解的部分。顺带这条也让正文在没圈框时与今天逐字节相同，基线钉子不受影响。

    ``approximate`` 同样剔掉（12-07 加的那格）：它是**我方的留痕**，不是需求的一部分 ——
    给模型看只会多一段它要照抄的清单，还会让正文随转写次数漂字节。
    """
    return {k: v for k, v in draft.items() if k not in _PROMPT_HIDDEN_KEYS}


#: 标签这一格的两份填法。``LABEL_SHAPE_ZH`` 与 ``DETAIL_SHAPE_ZH`` 必须逐字节等于加槽位之前
#: 那段正文 —— 中文会话是 24 万条老报文的基线，钉着 intent.system / perceive.system 的测线
#: 不许因为这一刀漂动，所以量法的差别只允许出现在非中文那一支。
LABEL_SHAPE_ZH = (
    "一律写成简洁中文短语：外文说法能对上常见清单的用清单原词，对不上就把画面里\n"
    "   那个对象译成中文标签（\"smoke\"→「烟雾出现」）")
DETAIL_SHAPE_ZH = "4~12 个汉字"


def _label_shape(lang: str | None) -> str:
    """非中文会话里事件标签用那一门语言写；规范层那四个词仍是中文原词。

    这一条以前只写在正文**之后**追加的第 8 条里，模型照旧回中文：正文里那句
    「一律写成简洁中文短语」还带一个「smoke→烟雾出现」的例子，比后面那句追加硬得多。
    所以要改就改在这句本身上，不靠后面再喊一遍。
    """
    code = lang_of(lang)
    if not code or base_lang(code) == "zh":
        return LABEL_SHAPE_ZH
    name = lang_label(code)
    return (f"用 {name} 写成简洁短语，**不要把用户的外文说法译成中文**："
            f"能对上规范层四个词的（人员出现、车辆出现、宠物出现、包裹出现）仍给这四个中文原词，"
            f"对不上的照用户那种语言给一个短说法（不超过 {EVENT_LABEL_MAX_WORDS} 个词）。"
            f"例：\"person carrying a package\"→ \"person carrying a package\"，"
            f"不是「人员携带包裹」；\"smoke\"→ \"smoke appearing\"，不是「烟雾出现」")


def _detail_shape(lang: str | None) -> str:
    """细节层那一格的量法：中文量字数，其余按会话语言量词数。"""
    code = lang_of(lang)
    if not code or base_lang(code) == "zh":
        return DETAIL_SHAPE_ZH
    return f"用 {lang_label(code)} 写、不超过 {EVENT_LABEL_MAX_WORDS} 个词"



def _region_pick_rule(draft: dict) -> str:
    """把客户圈好的那几块**只给名字**让模型挑一块。

    为什么这一环换成模型：客户的花样是开放集合（「靠窗那条走道」「沙发那块」「吃饭的地方」），
    代码的子串规则只能覆盖我们想到的那些说法 —— 11-26 两条实测就是证据：块名被指示词表剥坏、
    时间词粘在位置上。这里不给坐标（模型读不懂 0~1 的数），只给名字，且**代码照样验**：
    写进 region_choice 的名字必须在客户圈的那几块里，造出来的一律不认。
    没圈块时这两格整个不给，正文逐字节不变。
    """
    names = drawn_region_names(draft)
    if not names:
        return ""
    return ("\n客户在这张画面上圈好的块（只能从这几块里选，别自己造名字）：" + "、".join(names)
            + "\n这句话指的是其中哪一块，就把那一块的**原名一字不差**写进 region_choice；"
              "说到几块就写几块；哪一块都不是、或这句根本没提位置，给空数组。"
              "上面第 5 条那种「只在某几块里算」的规则，regions 里放的也是这几块的名字。"
              "region 那一格仍照用户自己的说法写，不要换成块名。")


def _region_pick_field(draft: dict) -> str:
    return ' "region_choice": [],' if drawn_region_names(draft) else ""


def _picked_regions(ext: dict, draft: dict) -> list[str]:
    """模型挑的那几块，只留真存在的（造出来的名字不认，也不报错——退回代码那条路）。"""
    boxes = drawn_region_names(draft)
    out: list[str] = []
    for raw in ext.get("region_choice") or []:
        name = str(raw or "").strip()
        if name in boxes and name not in out:
            out.append(name)
    return out


def _intent_system(draft: dict | None, pending: Any, lang: str = "") -> str:
    """把设置中心那三份清单和会话状态填进「意图理解正文」。

    ``pending`` 没内容时传的是 ``None``，模型看到的就是字面的 ``None`` —— 那是改造前
    那一版的原话。把它改成「无」或空串都属于**换正文**，不属于搬正文，要改请在编排台
    上改那一格（改了以后有历史账可查），代码这里保持逐字节不动。

    ``lang`` 那句接在整份正文**之后**，不塞进格子里：分段覆盖改的是格子本身，把语言这句
    放在覆盖之后，就不会出现「有人把第 8 条覆盖没了、语言跟着漂回中文」这种查不出来的事。
    """
    body = ap.body(ap.FLOW_CONFIG, ap.NODE_UNDERSTAND, "system",
                   scenes="、".join(supported_scenes()),
                   events="、".join(supported_events()),
                   unsupported="；".join(unsupported_notes()),
                   scene_enum="|".join(supported_scenes()),
                   draft=_prompt_draft(draft or draft_default()),
                   pending="None" if pending is None else pending,
                   label_shape=_label_shape(lang),
                   region_names=_region_pick_rule(draft or draft_default()),
                   region_pick=_region_pick_field(draft or draft_default()))
    return f"{body}{lang_rule(lang)}"


#: 牌面原文的形状：省份汉字 + 字母 + 4~6 位字母数字（允许中间的点/空格）。
#: 只用来**归一**（去掉模型爱加的空格与全角点），不用来删目标 —— 删一个框比留一个
#: 长得不太像的框更危险，宏视那边拿到的还是同一个目标同一条数。
_PLATE_SHAPE_RE = re.compile(r"^[京津沪渝冀豫云辽黑湘皖鲁新苏浙赣鄂桂甘晋蒙陕吉闽贵粤"
                             r"青藏川险琼港澳台使领军A-Z0-9·•\s]{2,12}$")
_PLATE_STRIP = " \t·•．."

#: 「提到车牌」的说法表：配置侧判这条规则要不要读牌，用的就是它（判据只有一处）。
#: 「无牌」也在里面 —— 判「没有车牌的车」同样要先去读牌，读不到牌才是这条规则成立的样子。
PLATE_WORDS = ("车牌", "牌照", "号牌", "牌号", "无牌")


def plate_label_clean(raw: Any) -> str:
    """牌面原文的归一：去空格与各种点、拉丁字母转大写、超形状闸的退回原样。

    不猜、不补全：模型给「桂D JG627」和「桂D·JG627」归一后是同一个串，比对才不会被
    一个空格绊倒；给的是「车牌：见车上」这种不是牌号的文本，原样留着（它仍是一个
    ``base=车牌`` 的目标，宏视看得见，我方不替它决定要不要）。
    """
    text = str(raw or "").strip()
    if not text:
        return ""
    squeezed = "".join(ch for ch in text if ch not in _PLATE_STRIP)
    cleaned = "".join(ch.upper() if ch.isascii() else ch for ch in squeezed)
    if len(cleaned) > 12 or not _PLATE_SHAPE_RE.match(cleaned):
        return text[:24]
    return cleaned


def need_plates(cfg: dict | None) -> bool:
    """这条设备的规则里有没有要读车牌的：有一句提到车牌，才让模型去读牌。

    **这是成本闸门**：读牌那句 prompt 只在这种请求里拼进去（12-08 他拍「一次能搞定就是一次」，
    但实测同一帧加读牌要多花 4~21 秒、token 约 +9%）。没提车牌的设备，感知正文与今天
    逐字节相同、时延一点不涨。
    """
    for key in ("focus_events", "mute_events"):
        for item in (cfg or {}).get(key) or []:
            word = str(item.get("label") if isinstance(item, dict) else item or "")
            if any(w in word for w in PLATE_WORDS):
                return True
    return any(w in str((cfg or {}).get("watch_objects") or "") for w in PLATE_WORDS)


def plate_matches(text: Any, allowlist: list | None) -> bool:
    """牌面原文在不在名单里。**比对在代码侧**，模型只给原文（语义让模型判、依据由代码校验）。

    口径只有一条，12-08 定死：**整串逐字比，省份算在内** —— 「桂A12345」与「京A12345」
    不是同一辆车。所以没有"忽略省份"那种松口径，也不留那个设置格：留着就是一天
    有人图省事把它打开，然后拿邻省同号的陌生车当自己人。
    归一（去空格与点、拉丁大写）之后比，比对本身不做模糊。
    """
    if not allowlist:
        return False
    mine = plate_label_clean(text)
    if not mine:
        return False
    return any(plate_label_clean(want) == mine for want in allowlist if str(want or "").strip())


def _perceive_system(lang: str = "", cfg: dict | None = None) -> str:
    body = ap.body(ap.FLOW_RECOGNIZE, ap.NODE_PERCEIVE, "system",
                   detail_shape=_detail_shape(lang),
                   labels="、".join(supported_events()),
                   schema=ap.body(ap.FLOW_RECOGNIZE, ap.NODE_PERCEIVE, "schema"),
                   scenes="、".join(supported_scenes() + ["其他"]),
                   # 聚集的人数阈值走设置中心：宏视改口不用发版，也不在提示词里写死第二份
                   crowd_min=str(crowd_min()))
    # 读牌那一句只在「这条规则提到车牌」时才拼（成本闸门与不涨时延的理由见
    # :func:`need_plates`）；放在正文之后是为了让没配车牌的请求逐字节不变，
    # 钉「零覆盖逐字节相同」的两枚基线号不用跟着换
    plate_line = PLATE_LINE_EN if base_lang(lang_of(lang)) == "en" else PLATE_LINE_ZH
    if not lang_rule(lang):
        return body + (plate_line if need_plates(cfg) else "")
    # 视觉这一路：说给人看的两句和细节层标签跟着语言走；规范层四个词、scene 与 Schema
    # 一个字节都不改 —— 规范层是「同一张图反复识别写法不漂」那把锚，锚换成自由写法就漂回去。
    return (body + "\n补充：summary 与 rationale 用 "
            + lang_label(lang_of(lang))
            + " 写；规范层那四个词（人员出现、车辆出现、宠物出现、包裹出现）、scene "
            "和 JSON 结构一律保持上面中文清单与 Schema 的原样。"
            + (plate_line if need_plates(cfg) else ""))


#: 只在「这条规则提到车牌」时才拼上去的那一句（判据见 :func:`need_plates`）。
#: 放正文之后而不是并进 Schema：没配车牌的请求正文逐字节不变，钉「零覆盖
#: 逐字节相同」的两枚基线号不用跟着换；实测同一帧加读牌多花 4~21 秒、token
#: 约 +9%，那笔代价只该落在要这个功能的设备上。
PLATE_LINE_ZH = ("\n这一条规则要看车牌：画面里读得清的车牌，请各列一个目标，"
                 "base 填「车牌」、label 填牌面原文（如「桂D·JG627」）；"
                 "读不清、被挡住、距离太远的**不要编**，也不要补全成你觉得像的"
                 "号码，宁可少列一条。")
PLATE_LINE_EN = ("\nThis rule needs license plates: for every plate you can actually "
                 "read, list one target with base \"车牌\" and label set to the plate "
                 "text exactly as shown (e.g. \"粤B·DX777\"). If it is blurry, occluded "
                 "or too far away, do NOT invent or complete a number - list fewer.")


#: 「第N格」这一层的内部记账与入参事实：提示词、对客 config、存进规则三处都不给
#: （同一份名单在这一模块里被剥三次，早晚会漏一处 —— 漏一次就是宏视看见我方内部键名）。
#: ``regions`` 与 ``approximate`` **不在这里**：它们是对客字段（客户圈的框要原样带回去、
#: 转写留痕按「没有就不给」出），只有提示词那一头不给。
_PANEL_INTERNAL_KEYS = ("time_said", "slot_ok", "slot_choices", "said_text", "confirmed",
                        "_subject_kind", "_observability",
                        "conflict_dropped",
                        "time_overflow", "image_size", "frame_layout",
                        # 这句说了但没吃进去的钟点（确认屏要说破，不进对客 config、不存库）
                        "time_dropped",
                        # 这句是「聚集/围观/扎堆」那一类：第⑤格跨轮认这一格（写法会被洗掉）
                        "crowd_said",
                        "panel_derived", "panel_bound", "panel_layout",
                        # 上一轮给过的出路 + 刚被换掉的那几条：只用来判"这是换说法不是加一条"
                        "offered", "replaced",
                        # 「按整张画面都算」这一格他答过一次就不再问；GO_DRAW 那条另记一格
                        "region_whole_ok", "region_draw_first",
                        # 12-13：段1 说「这条最好只盯一处」的记号，加上位置那两格记账 ——
                        # 都是我方内部读数，宏视读 config 时不该看见（与 region_whole_ok 同取舍）
                        "region_hint", "region_guess", "place_said",
                        # 12-13 现场：对象没认出来时**屏上必须停在那一问**，这一格就是那个记号
                        # （内部记账，不进对客 config、不进提示词；判据见 object_unresolved）
                        "object_pending",
                        # 「这条按哪个说法设」那一问答过一次就不再问（12-09 新加的那一问）
                        "label_ok",
                        # 这句命中的「易漏/易错」族：答完追问往下走时，落库那一屏还要念这句，
                        # 而那时传进来的已是「全天」这种回答，重新扫原话就扫不到了（12-09 实测）
                        "misread_hits",
                        # 记下这份族是对着哪几条写法量的：写法换了（客户改说一条新需求），
                        # 旧族就作废（判据见 steps._finalize_draft）
                        "misread_labels")
#: 进提示词的那一份还要多剥两格：几何坐标模型读不懂，转写留痕不是需求的一部分
_PROMPT_HIDDEN_KEYS = _PANEL_INTERNAL_KEYS + ("regions", "approximate")


def draft_default() -> dict:
    # regions 是 11-26 补的一格：客户在界面上圈的那几块几何范围。以前配置这一路只有
    # region 那句文字，圈框这件事在接口上无处安放 —— 于是「先圈范围再说一句」在 demo 里
    # 必然断成两套状态（手机圈的手机圈的，接口回的接口回的）。现在它进草稿、进确认复述、
    # 进出参 config（没圈时这一格整个不给，老调用方形状不变，见 :func:`outward_config`）。
    return {"scene": "未提及", "focus_events": [], "mute_events": [],
            "mute_abstract": False,
            # 「每天的那几个时间段」：12-07 起一份状态是 ``time_ranges``（最多 3 段，
            # 空表 = 不限定）。以前只有 ``time_range`` 一格，客户说「早上9点到11点、
            # 晚上8点到10点」时第二段被静默丢掉，屏上看着像都配好了。
            "time_ranges": [], "region": None, "regions": [],
            # 「哪几天生效」：空表 = 每天。与 time_range 一样只有两个方向能存 —— 存的是
            # 具体那几天（周一..周日），不存「工作日」这种符号，理由见 WEEK_DAYS 上面那段。
            "days": [],
            # 「哪几条是转写来的」（12-07 他拍：能引导完成的就别当成拒绝，但转写得留痕）。
            # 存的是转写后落进 focus/mute 的那几条写法本身，不是客户原话 —— 原话在
            # ``reply`` 与任务行正文里都有，这一格只回答「哪几条不是他要的那个」。
            "approximate": [],
            # 「哪几条被从关注里摘掉了」（客户对同一个对象说了不要监控）：内部记账，
            # 只用来在确认屏说清这一跳，不进提示词、不进对客 config、也不跟着存进规则
            "conflict_dropped": [],
            # 「时段这一格客户到底说没说」：内部记账，不进提示词也不进出参
            # （判要不要追问时段用，判据见 :func:`norm_window` / :func:`all_day_said`）
            "time_said": False,
            # 一句里超出三段的那几段没存下来（确认屏要说破），也是内部记账
            "time_overflow": 0,
            # 上一轮给过的出路（客户点其中一条 = 换说法）与刚被换掉的那几条：内部记账
            "offered": [], "replaced": [],
            # 这台设备没圈过块时那一问的账：答过一次「整张画面都算」就不再问第二遍；
            # 答「我先去圈一块」则这一轮什么都不存。两格都不进对客 config、不进提示词。
            "region_whole_ok": False, "region_draw_first": False,
            # 「段1 建议这条只盯一处」（12-13 缺口①）：只在**这句真带进一条新规则**时由
            # understand 写，答过「整张画面都算」或已落到某一块上就不再劝第二遍
            "region_hint": False,
            # 「这句还没认出要盯哪一类东西」：逐条确认只占对象那一格，不填兜底事件
            "object_pending": False,
            # 「这条要盯的是不是X」那一问答过一次的账（12-09）：答完就往下走时段那一问，
            # 不记就会出现「他选了说法、下一屏又问一遍同一个说法」。同样不进对客 config。
            "label_ok": False,
            # 这句命中的「易漏/易错」族名单（跟着会话走，落库那一屏念的是它，见 :func:`misread_note`）
            "misread_hits": [],
            # 这份族当时对着的那几条写法（判据见上一条键的注释）
            "misread_labels": [],
            # 「第N格」这一层：image_size/frame_layout 是入参带进来的事实，
            # panel_derived 记着我方算过哪一块（下一句没点格号就撤掉），
            # panel_bound/panel_layout 只用来在确认屏说清这一格是怎么来的。
            # 这几格都不进对客 config、不进提示词、不跟着存进规则。
            "image_size": [], "frame_layout": None,
            "panel_derived": "", "panel_bound": 0, "panel_layout": []}


def norm_tr(tr) -> dict | None:
    """时间结构规范化 + 合法性校验：两端都补成两位小时的 ``HH:MM``，不合规回 None。

    补零不是为了整齐，是因为下游三处（:func:`in_time_range` 判窗、:func:`tr_text` 念窗、
    :func:`with_cross_day` 标跨天）比的都是字符串。实测少一个前导 0 的两半：
    ``22:00~8:00`` 被读成「不是跨天」，凌晨 3 点判**窗外**（夜窗少一半）；
    ``8:00~18:00`` 被读成「跨天」，凌晨 3 点和夜里 11 点都判**窗内**（白天窗变成夜窗）。
    所以这里出格只留一种形状，下游不再各自猜。

    分钟必须写满两位：``9:5`` 补成 ``09:05`` 是替用户猜了一个他没说的意思（5 分还是 50 分），
    这种连同 ``25:00``、``08:00x`` 一起判不合规。

    ``24:00`` 只准当**终点**（12-10 他点的「增加周末22点到24点」）：客户说「22点到24点」
    指的就是当天收尾，模型也照原话给了 ``end="24:00"``，而旧闸门只收 0~23 —— 整段被判非法、
    ``wins`` 成空，合并那一步把它当「这句没提时间」，旧的段照留、新段无声消失。下游比的是
    字符串，抓图时间最大 ``23:59``，所以 ``22:00~24:00`` 收下无损，也不会被 ``start > end``
    误标成跨天。起点仍不许 ``24:00``（那是没有的一段）。
    """
    if not isinstance(tr, dict):
        return None

    def one(v, as_end=False):
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", str(v or ""))
        if not m or int(m.group(2)) > 59:
            return None
        hour = int(m.group(1))
        if hour == 24:
            return "24:00" if as_end else None
        if hour > 23:
            return None
        return f"{hour:02d}:{m.group(2)}"

    s, e = one(tr.get("start")), one(tr.get("end"), as_end=True)
    return {"start": s, "end": e} if s and e else None


#: 「一天从头到尾」的两种写法。它们和**没填这一格**是同一件事（判窗那一路
#: :func:`in_window` 早就是「没配时段=全天，只判日子」），存成一个伪窗只会带来两个坏处：
#: 界面上看着像客户说过时间，以及时段那一问永远不会再触发（12-07 他拍的「还是改成追问」）。
FULL_DAY_TRS = (("00:00", "23:59"), ("00:00", "00:00"))


def norm_window(tr) -> dict | None:
    """配置里「提醒窗」这一格的唯一形状：规整钟点，**整窗算没填**（回 None）。

    为什么不并进 :func:`norm_tr`：接口二那条校验借 ``norm_tr`` 量的是**单个钟点**
    （``core.norm_tr({"start": v, "end": "00:00"})``），客户真填 00:00 时那一对就是
    ``00:00~00:00``，一起归 None 会把「正好午夜」判成格式错误。
    """
    n = norm_tr(tr)
    if not n or (n["start"], n["end"]) in FULL_DAY_TRS:
        return None
    return n


def count_ranges(text) -> int:
    """这句里说了几段钟点（「早上7点到9点、中午12点到14点」= 2）。

    只用来核对"客户说了几段 vs 存下几段"，不参与判定；数法与 :func:`negated_window`
    用的是同一把区间尺子，两处不会各认一种写法。
    """
    return len(_RANGE_RE.findall(str(text or "")))


def all_day_said(text) -> bool:
    """这句是不是明说了「不限时间段」（:data:`TIME_ALIASES` 里 ``kind=="all"`` 那一族）。

    有这一条才不会为了「整窗算没填」把说过全天的客户再问一遍。

    **但「白天任何时间」「早上随时」不算** —— 那说的是某一段里的每时每刻，客户要的仍是
    那一段的窗。所以句里还有别的时段词或钟点时，这一条让路给它们。
    """
    t = str(text or "")
    if not any(row["word"] in t for row in TIME_ALIASES if row.get("kind") == "all"):
        return False
    if _clock_pairs(t):
        return False
    return not any(row["word"] in t for row in TIME_ALIASES if row.get("kind") == "range")


#: 时间代称 → 默认时段（宏视 11-23 清单「五、时间代称默认值」那 15 项，逐条搬进来）。
#: 口径：**用户只说代称、没给钟点时不再追问**，先套这一份默认值、在确认屏念出来给他改。
#: 只在这一条上生效 —— 句子里出现「8点/19:30」这类钟点就绝不套（``alias_tr`` 自己挡），
#: 否则「晚上10点后有人进店」会被"晚上"两个字拽成 18:00~22:00，把用户说好的起点丢掉。
TIME_ALIASES: list[dict] = [
    # 长的词排前面：「下班以后」要赢过「下班」，「大清早」要赢过「早」
    # ``word_en`` / ``note_en``：外语屏要念的那两格。这张表的中文说法是宏视清单里的字，
    # 外语句子（"after closing"）走的是模型归词那一路，若不给出这一门的写法，
    # 屏幕上就会出现「as the default for "打烊后"（商铺营业时间因店而异…）」这种混屏
    # —— 接口二那批归因句 12-09 刚按 lang 收成单语，这一格同源，不能例外。
    {"word": "下班以后", "word_en": "after work", "start": "18:00", "end": "09:00",
     "kind": "range"},
    {"word": "下班时间", "word_en": "quitting time", "start": "18:00", "end": "09:00",
     "kind": "range"},
    {"word": "工作时间", "word_en": "working hours", "start": "09:00", "end": "18:00",
     "kind": "range"},
    # 宏视清单那行写着「已定稿：09:00–18:00」——那是他们批注自己那张表的话，
    # 对客户没有信息（窗口本来就在同一句里念出来了），所以不进 ``note``。
    {"word": "上班时间", "word_en": "working hours", "start": "09:00", "end": "18:00",
     "kind": "range"},
    {"word": "打烊后", "word_en": "after closing", "start": "22:00", "end": "08:00",
     "kind": "range", "note": "商铺营业时间因店而异，22:00 只是默认",
     "note_en": "closing time differs from shop to shop, so 22:00 is only the default"},
    {"word": "开门前", "word_en": "before opening", "start": "00:00", "end": "08:00",
     "kind": "range", "note": "按 09:00 开门推，建议确认自己几点开门",
     "note_en": "we assumed you open at 09:00 — tell us your real opening time"},
    {"word": "大清早", "word_en": "very early morning", "start": "05:00", "end": "08:00",
     "kind": "range", "note": "比早上更早那一段",
     "note_en": "the stretch before the usual morning hours"},
    {"word": "早上", "word_en": "in the morning", "start": "06:00", "end": "09:00",
     "kind": "range"},
    {"word": "早晨", "word_en": "in the morning", "start": "06:00", "end": "09:00",
     "kind": "range"},
    {"word": "晚上", "word_en": "in the evening", "start": "18:00", "end": "22:00",
     "kind": "range"},
    {"word": "凌晨", "word_en": "in the small hours", "start": "00:00", "end": "06:00",
     "kind": "range"},
    # 这条原来挂着「与夜里同口径」：那是这张表内部的对照，客户没说过「夜里」，
    # 念出来只会让他先去猜夜里是几点。窗口同一句已经写了，这句删掉。
    {"word": "深夜", "word_en": "late at night", "start": "22:00", "end": "06:00",
     "kind": "range"},
    # 「半夜」是 12-09 回扫 30 天真句子补的：「半夜有人进仓库通知我」中文尺子查不到，
    # 模型归成「夜里」，而这一刀的判据是「原话里得找得出那个词根」——不加这一行，
    # 这句会从「直接套表」变成多问一句。窗口照抄夜里/深夜那两条，不另立一个新默认值。
    {"word": "半夜", "word_en": "in the middle of the night", "start": "22:00", "end": "06:00",
     "kind": "range"},
    {"word": "夜里", "word_en": "at night", "start": "22:00", "end": "06:00",
     "kind": "range"},
    {"word": "夜间", "word_en": "at night", "start": "22:00", "end": "06:00", "kind": "range"},
    {"word": "傍晚", "word_en": "in the early evening", "start": "17:00", "end": "19:00",
     "kind": "range"},
    {"word": "白天", "word_en": "during the day", "start": "08:00", "end": "18:00",
     "kind": "range"},
    # 这三条不是时段：全天 = 不设窗；周末/工作日 = 星期几，我们这一格只有两个钟点，
    # 装不下，所以只用来**挡住误当钟点**，套不出时段就照旧追问。
    {"word": "全天", "kind": "all"},
    # 「任何时间/随时/一整天」与「全天」是同一件事（12-08 他问「任何时间不就是全天吗」）。
    # 并进这张表而不是在别处再列一遍同义词：这张表就是"客户用说法指时间"的唯一出处
    {"word": "任何时间", "kind": "all"},
    {"word": "任何时候", "kind": "all"},
    {"word": "一天到晚", "kind": "all"},
    {"word": "一整天", "kind": "all"},
    {"word": "24小时", "kind": "all"},
    {"word": "随时", "kind": "all"},
    {"word": "周末", "kind": "cycle"},
    {"word": "工作日", "kind": "cycle"},
]

#: 「哪几天」这一层装不下的那几个词，从上面那张表现推，不在别处再抄一遍
#: （抄过一次就会和表漂开：表里加了「节假日」而尺子还只认两个词）。
CYCLE_WORDS: tuple[str, ...] = tuple(
    item["word"] for item in TIME_ALIASES if item.get("kind") == "cycle")

# ---------------------------------------------------------------------------
# 「哪几天生效」（days）：12-06 拍的常用需求，宏视 DEV 清单第 13 条也是它
# ---------------------------------------------------------------------------
#
# 库里存的是**具体几天**（``["周一","周六"]`` 这种），不存「工作日/周末」这种符号。
# 理由是同一个：符号要每一个读配置的人再去展开一次，展开规则就有了我方一套、APP 一套，
# 而「工作日」到底含不含节假日调休根本说不清 —— 当场展开成五天，说不清的那部分就
# 暴露在配置上，客户看得见也能改。空表 = 每天（不另存一个「all」值，免得两套真相）。
WEEK_DAYS: tuple[str, ...] = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")

#: 集合词 → 具体几天。值域外的写法（节假日、调休、春节假期）一律不认：那些不是星期几，
#: 认了就等于我方替客户决定哪天算工作日，而日历因地区而异。
DAY_ALIASES: dict[str, tuple[str, ...]] = {
    "工作日": WEEK_DAYS[:5],
    "上班日": WEEK_DAYS[:5],
    "周末": WEEK_DAYS[5:],
    "双休": WEEK_DAYS[5:],
    "休息日": WEEK_DAYS[5:],
}

#: 中文尺子：周X / 星期X / 礼拜X，「天」「日」和 1~7 都认（周日=周天=星期7）。
_DAY_CHARS = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "七": 6,
              "日": 6, "天": 6, "1": 0, "2": 1, "3": 2, "4": 3, "5": 4,
              "6": 5, "7": 6}
_DAY_RE = re.compile(r"(?:周|星期|礼拜|星期)([一二三四五六日天七1-7])")

#: 「按周期的调度」那一族：一周三次、隔周一次、两周一次、每隔一周……
#: 这一族**不是星期几、也不是时段**，我方存不下（生效日只有"每天/每周几"两种）。
#: 认出来只为说破那一句 —— 不让路的话，`隔周一次` 会被上面那把尺子读成"每周一"。
_FREQ_DAYS_RE = re.compile(
    r"(?:隔|双|每|单|一|两|几|[0-9])?\s*(?:周|星期|礼拜)\s*(?:[一二两三四五六七八九十]|半|[0-9]+)?\s*(?:次|回|遍)"
    r"|(?:隔|双|单)\s*(?:一|两|[0-9])?\s*(?:周|星期|礼拜)"
    # 12-12 补「每隔一天」「每两天」这一支：原来只认周那一层，「每隔一天提醒」这种连说破
    # 都轮不到（DEV N-074 屏上只剩"要盯什么"）。判据没变 —— 落的成"哪几天"的不算：
    # 「每天」「每日」是合法值，所以这里要求**隔/双/单**，或**每 + 一个数**
    r"|(?:隔|双|单)\s*(?:一|两|二|[0-9]+)?\s*(?:天|日|个月|月)"
    r"|每\s*(?:两|二|三|四|五|六|七|八|九|十|[0-9]+)\s*(?:天|日|个?月)")

#: 绝对距离的说法：数字 + 米/厘米/公尺，或「离/距…多远」。刻意不含「分钟/小时」——
#: 那些是时段说法，走 ``TIME_ALIASES`` 那一把尺子，混进来会把「等三分钟提醒我」判成做不到。
_DISTANCE_RE = re.compile(
    r"(?:[一二两三四五六七八九十半]|\d+(?:\.\d+)?)\s*(?:米|厘米|公尺)"
    r"|(?:离|距|距离)[^，,。\s]{0,8}?(?:多[远长短]|若干|[0-9一二两三四五六七八九十]+\s*(?:米|厘米|公尺))")

#: 外文的星期名（小写比对）：外语会话里模型该给 ``days``，但它漏给时这一份是兜底，
#: 不是替代 —— 只认整词，避免「sun」在「sunday」之外被切出来。
#: 复数也认（``on Saturdays and Sundays`` 是最常见的写法），做法是先按整词查、
#: 再退一步去掉词尾 ``s`` 查，而不是把复数全列一遍 —— 列一遍就会漏掉 ``saturdays`` 之外
#: 的写法，而漏掉的那一种等于**外语客户配不上这一维**。
_DAY_WORDS_EN = {
    "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3, "friday": 4,
    "saturday": 5, "sunday": 6,
    "weekday": None, "weekdays": None, "working day": None, "working days": None,
    "weekend": 7, "weekends": 7,
}


def _en_day_hit(token: str) -> Any:
    """一个英文说法 → 星期序号 / None(工作日集) / 7(周末集) / 没认出来就 False。"""
    low = str(token or "").strip().lower()
    if not low:
        return False
    if low in _DAY_WORDS_EN:
        return _DAY_WORDS_EN[low]
    singular = low[:-1] if low.endswith("s") else low
    return _DAY_WORDS_EN.get(singular, False)


def _apply_en_hit(picked: set[int], hit: Any) -> None:
    if hit is None:
        picked.update(range(5))
    elif hit == 7:
        picked.update(range(5, 7))
    elif hit is not False:
        picked.add(hit)


def norm_days(raw: Any) -> list[str]:
    """把「哪几天」洗成规范值：去重、按周一→周日排、值域外丢掉。

    收三种写法：``["周六","周日"]``、``"周六、周日"``、``["Saturday"]``。宏视直传 config 时
    大概率是第一种，但字符串和英文都可能在老任务行里出现，这里一次收干净，判定与念法
    才不用再各自容错。**值域外直接丢**（不报错）：这一格是可选的，「节假日/调休」那种
    说法由 :func:`holiday_said` 单独认出来并在确认屏说破（见 ``holiday_note``），
    而不是把整条规则判死。
    """
    if raw is None:
        return []
    items = raw if isinstance(raw, (list, tuple, set)) else re.split(r"[、,，;；/\s]+", str(raw))
    picked: set[int] = set()
    for it in items:
        token = str(it).strip()
        if not token:
            continue
        if token in WEEK_DAYS:
            picked.add(WEEK_DAYS.index(token))
            continue
        if token in DAY_ALIASES:
            picked.update(WEEK_DAYS.index(d) for d in DAY_ALIASES[token])
            continue
        low = token.lower()
        hit = _en_day_hit(low)
        if hit is not False:
            _apply_en_hit(picked, hit)
            continue
        m = _DAY_RE.search(token)
        if m:
            picked.add(_DAY_CHARS[m.group(1)])
    days = [WEEK_DAYS[i] for i in sorted(picked)]
    # 七天全给 = 每天 = 没限定日子，与空表是同一件事（12-08 他拍：等价写法只留一种）。
    # 留着七天，回包就多一种"看着像客户说过日子"的形状，跟 00:00~23:59 那个伪窗同族。
    return [] if len(days) == len(WEEK_DAYS) else days


def days_from_text(text: str) -> list[str]:
    """程序自己按原话认一遍「哪几天」——模型漏给 ``days`` 那一格时的兜底。

    和 :func:`cycle_phrase` 同一道理：中文尺子量得到的东西不该指望模型。量不到回空表
    （= 每天），**不要**把「周末」这种词当成没提过就丢掉，否则客户说的是周末、配的是每天。
    """
    body = str(text or "")
    picked, gone = _day_hits(body)
    low = body.lower()
    # 先按**单个词**切（复数由 _en_day_hit 退一格处理），再单独认那两个两词说法。
    # 之前这里用「可选两词」的正则，结果 "on saturdays" 被当成一个 token，
    # 一整句英文日期一个都没认出来 —— 外语客户配不上这一维，比中文漏一次更难发现。
    for token in re.findall(r"[a-z]+", low):
        hit = _en_day_hit(token)
        if hit is not False:
            _apply_en_hit(picked, hit)
    for phrase in ("working day", "working days"):
        if re.search(r"(?<![a-z])" + phrase + r"(?![a-z])", low):
            _apply_en_hit(picked, None)
    # 「周末不算」那种：认到的那几天要被排除掉；只说了排除、没说要哪几天时取整周的补集
    # （客户说的是「周末不算」，落成「只在周末」是反了，落成「每天」是漏了，取补才对一半以上）
    if gone:
        picked = (set(range(len(WEEK_DAYS))) if not picked else picked) - gone
    return [WEEK_DAYS[i] for i in sorted(picked)]


#: 「哪几天」被排除的那几种说法。故意不用时段那张宽表里的裸「别」：「周末别人进店」里
#: 那个「别」是「别人」的一半，按排除处理就把客户要的两天关掉了。
_DAYS_NEGATED_AFTER = ("不算", "也不", "也别", "不用", "不要", "不需", "不必", "别管", "别算",
                       "不提醒", "不通知", "不推送", "不报", "忽略", "除外")


def _day_hits(body: str) -> tuple[set[int], set[int]]:
    """中文尺子量到的「哪几天」，一次分成**要这几天**与**排除这几天**两堆（下标同 :data:`WEEK_DAYS`）。

    分成两堆是必须的，不是整洁癖：正向那趟先按词面认到「周末」，否定那趟再减，
    「周末不算」就会变成"什么都没说"（12-08 第一版就是这么空的）。同一次扫描里判一次，
    一个词只会落进一堆。英文那侧今天没有对应的否定表，仍按原样收（别把 "not on sunday"
    猜成排除），所以那部分留在 :func:`days_from_text` 里。
    """
    affirm: set[int] = set()
    gone: set[int] = set()

    def negated(start: int, end: int) -> bool:
        return (_after_negation(body, end, _DAYS_NEGATED_AFTER)
                or _excluded_before(body, start)
                or _excluded_after(body, end))

    for m in _DAY_RE.finditer(body):
        # 「隔周一次」「一周三次」里那截「周一」「周三」是**次数**，不是星期几：
        # 紧跟着「次/回/遍」就让路。DEV N-075 照出来的（`隔周一次` 被落成"每周一"），
        # 同一处还连着错三条（每周一次→周一、两周一次→周一、一周三次→周三）
        if body[m.end():m.end() + 1] in ("次", "回", "遍"):
            continue
        (gone if negated(m.start(), m.end()) else affirm).add(_DAY_CHARS[m.group(1)])
    for word, days in DAY_ALIASES.items():
        at = body.find(word)
        while at >= 0:
            target = gone if negated(at, at + len(word)) else affirm
            target.update(WEEK_DAYS.index(d) for d in days)
            at = body.find(word, at + len(word))
    return affirm, gone


#: 语音转写留下的字样（宏视 App 是"按住说话"，转成文字才发给我们）。
#: 只认**句首**，别的情况不当残留：正常句子里出现"按住说"三个字（「让人按住说…」）不动它。
_VOICE_PREFIX_RE = re.compile(
    r"^\s*(按住说话|按住说|语音输入)\s*[:：,，]?\s*[「\"“'‘]?(.*?)[」\"”'‘]?\s*$", re.S)


def voice_residue(text: str) -> tuple[str, str]:
    """剥掉语音转写的外壳 → ``(干净那句, 剥掉的字样)``；不是那种句子就原样回、第二格空串。

    DEV N-083 那一条撞的是：客户说的是「按住说「门口有人就提醒我」」，整句被当成需求去抽，
    结果既没说"这句我们按后半句理解"，也没提醒外壳没闭合（引号只有一半）。
    处理原则是**照他要的设，并把剥了什么当场说出来**，不是退回一句"不支持语音" ——
    他要监控的那句话已经完整了，拒他等于替他自己的 App 报错。
    """
    raw = str(text or "")
    m = _VOICE_PREFIX_RE.match(raw)
    if not m:
        return raw, ""
    body = m.group(2).strip()
    if not body:
        return raw, ""
    return body, m.group(1)


def cycle_freq_said(text: str) -> str:
    """这句里"按周期调度"那几个字（「隔周一次」「一周三次」），没给回空串。

    判点只有一个：**这话落不落成"哪几天"**。落不成 —— 我方生效日只有每天与每周几两种，
    隔周轮那种调度做不到，得说破；说破要给当下做得动的动作（改说日子或按每天）。
    与 :func:`holiday_said` 同一族（那一条说的是节假日/调休）。
    """
    m = _FREQ_DAYS_RE.search(str(text or ""))
    return (m.group(0) or "").strip() if m else ""


def day_words_excluded(text: str) -> list[str]:
    """这句话明确排除掉的那几天（「周末不算」「除了周六」「周六不用管」「周日以外」）。

    尺子是时段那侧现成的那三把（:func:`negated_window`），12-08 之前没接到星期上：
    兜底只认词、不认否定，于是「上班时间在收银台…周末不算」在模型漏给 ``days`` 那一格时
    被展开成「只在周六周日」—— 客户要静音的那两天，变成只在那两天打搅他。
    """
    _a, gone = _day_hits(str(text or ""))
    return [WEEK_DAYS[i] for i in sorted(gone)]


def reconcile_days(draft: dict, text: str) -> dict:
    """把「哪几天」这一格按原话收一次：模型漏给就兜底，给反了就摘掉并取补。

    收成一处而不是在收尾里再写一遍，理由和转写那一路同一件事：同一件常规收尾写在两条路上，
    迟早只有一条走到（12-07 那次 ``days`` 兜底跳过就是这么照出来的）。

    三种形状：

    * 模型没给 → 照原话认（「周末不算」= 周一到周五，不是"没提过"）；
    * 模型给的和排除词撞了 → 以**否定为准**摘掉；摘空了就取整周的补集。这和「不要监控宠物」
      那条定案同一个方向：客户的话里带着"不要"时，宁可按那句收窄，也别留着那条照推；
    * 七天全被排除（「周末不算，工作日也别」）→ 这种自相矛盾不替客户猜，回空表 = 每天，
      由确认屏那句念出来让他看见并改。
    """
    gone = set(day_words_excluded(text))
    cur = [str(d) for d in ((draft or {}).get("days") or [])]
    if not cur:
        fell = days_from_text(text)
        # 模型这一格没答、由中文尺子补上：记一笔（口径同 `asks_count` / `polarity`，
        # 只进内部读数 `ctx["legacy_fallbacks"]`，不上对客报文）。不记账的话，
        # 「模型答上了」与「悄悄退回词表」在报表上是同一个值。
        if fell:
            legacy_fallback("days")
        return dict(draft, days=fell) if fell != cur else draft
    if len(gone) >= len(WEEK_DAYS):
        return dict(draft, days=[])
    kept = [d for d in cur if d not in gone] or [d for d in WEEK_DAYS if d not in gone]
    return dict(draft, days=kept) if kept != cur else draft


#: 不是星期几的那几种「哪几天」说法。这些**不认**（days 留空），但必须当场说一句：
#: 认了就等于我方替客户决定哪天算工作日，而法定假日与调休因地区、因年份而异。
HOLIDAY_WORDS: tuple[str, ...] = (
    "节假日", "法定假日", "调休", "小长假", "春节", "国庆", "元旦",
    "清明", "劳动节", "端午", "中秋", "holiday", "holidays", "public holiday")


def holiday_said(text: str) -> str:
    """原话里点到「节假日/调休」这类说法时回那个词（念回客户自己的字），否则空串。"""
    body = str(text or "")
    for word in HOLIDAY_WORDS:
        if word in body or word.lower() in body.lower():
            return word
    return ""


def days_text(days: Any, lang: str = "") -> str:
    """「哪几天」给人看的那一句：每天 / 周一、周六 / 周一 to Friday。

    显示名走 :func:`display_of`（设置中心 ``ALARM_LABEL_I18N`` 那张表里补了这七个值），
    表里没有就回中文规范值 —— 不为没校对过的词编显示名，和事件标签同一口径。
    """
    want = norm_days(days)
    en = base_lang(lang_of(lang)) == "en"
    if not want:
        return "every day" if en else "每天"
    names = [display_of(d, lang) or d for d in want]
    return ", ".join(names) if en else "、".join(names)


def days_part(days_draft: Any, lang: str = "") -> str:
    """确认句里跟在时段后面那一截：没配「哪几天」时回**空串**。

    空串是有意的：不带 days 的老配置、老报文，确认句必须和今天逐字节相同
    （「没有就不给」这两个接口一贯的口径，也是回归测线能钉住的前提）。
    """
    days = days_draft.get("days") if isinstance(days_draft, dict) else days_draft
    want = norm_days(days)
    if not want:
        return ""
    if base_lang(lang_of(lang)) == "en":
        return f" (on {days_text(want, lang)})"
    return f"，生效日：{days_text(want, lang)}"


def weekday_of(dt: datetime) -> str:
    """datetime → 周一..周日（``weekday()`` 的周一=0 正好和 WEEK_DAYS 同序）。"""
    return WEEK_DAYS[dt.weekday()]

#: 句子里有没有真写过钟点：有就绝不套代称默认值（起点终点由用户说了算）。
#: 中文数字那一支是 12-07 补的：宏视 DEV 那句「只在周末的晚上十点以后有人通知我」里
#: 「十点」写成汉字，只认阿拉伯数字的尺子量不到，于是「晚上」那张默认表把客户说的
#: 22:00 起盖成了 18:00~22:00 —— 提前两小时开始打扰他。误判的方向是安全的：
#: 多认一次钟点只是**不替客户填**默认值（顶多多问一句时段），不会填出一个错的窗。
_CLOCK_RE = re.compile(r"\d{1,2}\s*[点时]|[0-2]?\d:[0-5]\d|[一二两三四五六七八九十]{1,3}\s*点")


#: 代称后面紧跟着这些线索，说明这个代称是**被排除**的那一段，不是要盯的那一段。
#: 宁可多判一条不填（顶多多问一句），也不能把「白天不用管」填成「只推白天」。
_NEGATED_AFTER = ("不用", "不要", "不需", "不必", "别", "不提醒", "不通知", "不推送",
                  "不报", "不算", "忽略", "除外")

#: 排除线索写在钟点**前面**的那几种说法。12-01 客户在 H5 上实测「除了9点到18点，其他时候
#: 有人就提醒」整条没接住：上面那组只看钟点后面八个字，而「除了」在头里 —— 于是时段被判成
#: 「没说」，回头追问一句「是否需要设置特定时间段」，用户刚说过的话等于白说。
_NEGATED_BEFORE = ("除了", "除开", "不包括", "不含", "排除", "不计")

#: 钟点后面紧跟「以外/之外」= 这段不算（「9点到18点以外的时间有人提醒」）。
_OUTSIDE_TIGHT = ("以外", "之外")

#: 「其他/其余/剩下/别的」跟着的**那句是正向**时，指的也是「这段时间之外」（12-01 那半句）。
_OTHER_WORDS = ("其他", "其余", "剩下", "别的")

#: 否定后面跟着的**通知类说法**：这句否定的是"这段时间打扰我"，才该把这段取反。
_NOTIFY_WORDS = ("提醒", "通知", "推送", "打扰", "报警", "告警", "响", "报")

#: 否定后面直接跟着**画面里的对象**时，那句否定说的是"别监控这个东西"，跟这段时间无关。
#: 12-07 客户原话照出来的：「广场有人出现提醒我，14到19点，不要监控宠物」——
#: 「不要」离钟点只有四个字，旧判据把它当成"14-19 不要提醒"，整条时段被翻成
#: 「当天 19:00 至次日 14:00」，客户要的下午窗变成了夜里到下午。
#: 只收具体对象名词：「8-10不用管」里没有对象，照旧算排除。
_OBJECT_WORDS = ("宠物", "猫", "狗", "包裹", "货物", "快递", "店员", "车辆", "车", "人")


def _excluded_before(s: str, start: int) -> bool:
    """钟点前面那截有没有把这段排除掉。"""
    head = s[max(0, start - 6):start]
    if any(w in head for w in _NEGATED_BEFORE):
        return True
    # 「除9点到18点」那种单字说法只认紧贴钟点的那个「除」：前面是「删/去/解/免」的都是别的词，
    # 那种句子里没有任何排除的意思，误判会把用户要的窗整个翻面。
    return head.endswith("除") and not head[:-1].endswith(("删", "去", "解", "免", "情", "身"))


def _excluded_after(s: str, end: int) -> bool:
    """钟点后面紧跟「以外/之外」，或跟着一个**正向**的「其他/其余/剩下」。

    「8点到10点其他时间都不要提醒」里「其他」后面是**否定** —— 那句要的是「只推 8-10」，
    在这里把 8-10 取反正好弄反，所以那种写法不放行（交回原来那条判据，它自己会说「多段」或追问）。
    """
    tail = s[end:end + 12].lstrip("，, 、的")
    if tail.startswith(_OUTSIDE_TIGHT):
        return True
    for word in _OTHER_WORDS:
        i = tail.find(word)
        if i >= 0:
            return not any(n in tail[i + len(word): i + len(word) + 6] for n in _NEGATED_AFTER)
    return False


def _alias_is_negated(text: str, word: str) -> bool:
    """「白天不用管」里白天是勿扰段：填成检测窗就把用户的意思整个反过来。

    实测这一句模型自己给的是 ``time_range=null``（没乱猜，是对的），而我方查表会填成
    08:00~18:00 —— 那就是「白天不推、其余都推」变成「只推白天」。所以代称后面八个字以内
    出现否定线索、或代称前面写着「除了」时，一律不填，交回追问。
    """
    i = text.find(word)
    if i < 0:
        return False
    if _excluded_before(text, i):
        return True
    tail = text[i + len(word): i + len(word) + 8]
    return any(n in tail for n in _NEGATED_AFTER)


#: 「8-10」「晚上8点到10点」「08:00~10:00」这类**成对钟点**。和 _CLOCK_RE（单个钟点）分开，
#: 因为「晚上10点后」那种句子不能被"晚上"两个字拽成 18:00~22:00。
#: 日标记（第二天/次日/隔天/明天）与时段词都得允许出现，缺一个就整句匹配不上 ——
#: 那是 11-17 走查撞过的：用户说了跨天窗，页面回「需要设置特定时间段吗？」。
_RANGE_RE = re.compile(
    r"(?:第二天|次日|隔天|明天)?"
    r"(凌晨|夜里|半夜|深夜|早上|上午|中午|下午|晚上)?"
    r"(2[0-4]|[01]?\d)(?:\s*[点时:：]\s*([0-5]\d)?)?"
    r"\s*(?:到|至|~|-|—|－)\s*"
    r"(?:第二天|次日|隔天|明天)?"
    r"(凌晨|夜里|半夜|深夜|早上|上午|中午|下午|晚上)?"
    r"(2[0-4]|[01]?\d)(?:\s*[点时:：]\s*([0-5]\d)?)?")

#: 时段词 → 小时偏移。「晚上8点」是 20:00 不是 08:00；凌晨/夜里本来就小于一十二。
_PART_SHIFT = {"下午": 12, "晚上": 12, "中午": 11}

#: 这几个词后面跟「12点」指的是半夜，不是中午。少了这一条，
#: 「夜里12点到早上6点不要报」会被算成 12:00~06:00，补集出来是 06:00~12:00 ——
#: 用户要静音的那段是后半夜，我们却把整个上午关掉了。
_NIGHT_WORDS = ("凌晨", "夜里", "半夜", "深夜")

#: 否定线索之前出现这些，说明这段钟点是**要提醒**的，否定属于后半句
#: （「8-10提醒，晚上不要」里 8-10 是正向的，八个字以内确实看得到「不要」）。
_POSITIVE_BEFORE = ("提醒", "通知", "告警", "报警", "推送", "报", "要")


def _clock(part: str | None, hour: str, minute: str | None) -> str:
    """把「(下午)(8)(半/30)」拼成两位小时两位分钟。补零口径与 :func:`norm_tr` 一致。

    「24点/24:00」按一天的末尾算成 23:59 —— 不是四舍五入偷懒：24:00 写进 ``time_range``
    会被入参闸当场拒（小时只认 00~23），而用户说「0点到24点不要提醒」的意思本来就是全天，
    交给 ``complement_tr`` 判成「算不出补集」去追问才对。
    """
    h = int(hour)
    if h == 24:
        return "23:59"
    if part in _NIGHT_WORDS and h == 12:
        h = 0
    elif part in _PART_SHIFT and h < 12:
        h += _PART_SHIFT[part]
    m = int(minute) if minute else 0
    return f"{h % 24:02d}:{m:02d}"


def _range_pair(match: re.Match) -> dict | None:
    """一次正则匹配 → ``{start, end}``；两个钟点相同或 24 点整对算不出窗，给 None。"""
    start = _clock(match.group(1), match.group(2), match.group(3))
    end = _clock(match.group(4), match.group(5), match.group(6))
    if start == end:
        return None
    return {"start": start, "end": end}


def complement_tr(tr: dict) -> dict | None:
    """一个窗的补集：``08:00~10:00`` → ``10:00~08:00``（跨天由 start&gt;end 表达）。

    补集算不出来的两种给 None：两头相同（空窗）、以及 ``00:00~23:59`` 这种「排除的就是全天」——
    那种句子我们没法用一格 time_range 表达，只能追问。
    """
    if not tr or tr.get("start") == tr.get("end"):
        return None
    # 排除的就是全天：补集是一个 1 分钟的窗（00:00~23:59 → 23:59~00:00），那不是「时段」，
    # 是「这条规则永远别响」。这种句子没法用一格 time_range 交代清楚，交回追问。
    if {tr.get("start"), tr.get("end")} == {"00:00", "23:59"}:
        return None
    out = {"start": tr["end"], "end": tr["start"]}
    return out


def negated_window(text: str) -> tuple[dict | None, str, str]:
    """「8-10不要提醒」「除了9点到18点，其他时候…」这种**被排除的时段** → 该设的检测窗（补集）与那段原话。

    排除线索在钟点**两侧都可能出现**：后面跟着「不要提醒/不用管」（今天最早接住的那类）、
    前面写着「除了/不包括」、紧跟「以外的时间」（12-01 客户在 H5 上撞的两类）。判据见
    :func:`_after_negation` 与 :func:`_excluded_before` / :func:`_excluded_after`。

    为什么必须有这一条：契约里 ``time_range`` 是**提醒窗**，而用户说的是「这段时间不要提醒」，
    意思正好相反。11-24 实测模型自己填的是 ``08:00~10:00`` —— 用户要静音的那两小时，
    变成了只在那两小时打搅他。现有否定保护只做在代称表那条路上（``_alias_is_negated``），
    带钟点的否定句没有任何规则。

    为什么不交给模型算补集：这是这一整套里已经验证过的同一条教训 —— 表和算法在程序侧，
    模型那份只当兜底。跨天、24 点、两个窗相减这类算术，模型一会儿对一会儿错，而错了用户
    看不见（``note`` 才是唯一能让他看见我们替他做了什么的地方）。

    三种情况一律不填、交回追问（给 ``None`` + 原因），因为补集在这里会替用户做错决定：
    句子里有**两个及以上**被排除的时段；排除的是全天；两个钟点写成同一个。
    """
    s = str(text or "")
    hits = [m for m in _RANGE_RE.finditer(s)
            if _after_negation(s, m.end()) or _excluded_before(s, m.start())
            or _excluded_after(s, m.end())]
    if len(hits) > 1:
        return None, "", "多段"
    if hits:
        tr = _range_pair(hits[0])
        if tr is None:
            return None, "", "同点"
        comp = complement_tr(tr)
        if comp is None:
            return None, "", "全天"
        return comp, s[hits[0].start():hits[0].end()].strip(), ""
    # 没有成对钟点，再看被否定的代称（「白天不用管」「晚上不要提醒」）：
    # 代称的默认窗是宏视那张表给的，取补集同样是查表算，不是模型猜。
    for item in TIME_ALIASES:
        word = item["word"]
        if item.get("kind") != "range" or word not in s:
            continue
        if not _alias_is_negated(s, word):
            continue
        comp = complement_tr({"start": item["start"], "end": item["end"]})
        if comp is None:
            return None, word, "全天"
        return comp, word, ""
    return None, "", ""


def _after_negation(s: str, end: int,
                    tokens: tuple[str, ...] = _NEGATED_AFTER) -> bool:
    """钟点后面八个字以内出现否定线索，且**线索之前没有正向动词**，才算「这段时间不要提醒」。

    八个字是跟着 ``_alias_is_negated`` 那把尺子的。光看长度还不够：
    「8-10提醒，晚上不要」里「不要」就在八个字以内，取反 8-10 就把用户要的正好关掉 ——
    所以否定词之前一旦出现「提醒/通知/报/要」这类正向说法，这句否定归后半句，这段不算被排除。

    ``tokens`` 可以换成更窄一组：星期那侧今天只用「不算/不要/别管…」这些**明确**说法，
    因为裸一个「别」会把「周末别人进店」判成排除周末（时段那侧沿用宽表，行为逐字不变）。
    """
    tail = s[end:end + 8]
    for token in tokens:
        i = tail.find(token)
        if i < 0:
            continue
        before = tail[:i]
        if any(p in before for p in _POSITIVE_BEFORE):
            return False
        # 否定前面先出现「其他/其余/剩下」：那句否定的是**别的时间**，这段正是用户要推的那段
        # （「8点到10点其他时间都不要提醒」= 只推 8-10）。在这里取反正好把意思弄反。
        if any(w in before for w in _OTHER_WORDS):
            return False
        # 否定后面跟的是「提醒/通知」这一类 → 排除这段时间；
        # 跟的是画面里的对象（宠物/车/包裹…）→ 那句在说"别监控它"，与时间无关。
        # 通知词先判：「不要提醒有人」这种既有对象又有通知的，归通知。
        seg = tail[i + len(token):i + len(token) + 6]
        if any(w in seg for w in _NOTIFY_WORDS):
            return True
        if any(w in seg for w in _OBJECT_WORDS):
            return False
        return True
    return False


def _alias_hits(text: str) -> list[tuple[dict, bool]]:
    """这句里出现过的表内代称，按表序回 ``[(表项, 那个代称在这句里是不是被排除)]``。

    C 组那 10 条合并来的一处扫描（12-13 正则清理）：原先「命中哪个代称」与「它是不是被
    否定」在 :func:`alias_tr` 与 :func:`alias_windows_from_text` 各写一遍，两个出口迟早漂
    （同一段否定线索，一处整条让路、一处只跳那一段）。扫描只算一次，两个出口各取自己那一档：
    ``alias_tr`` 要**第一个**命中（被否定就整条不填），``alias_windows_from_text`` 要**全部**
    range 类命中（逐个跳过被否定的那段）。

    这一档留代码的理由写在 :func:`alias_windows_from_text`：代称表是甲方给的默认值表
    （封闭值域），段数与钟点一律从表出；「这句算不算代称」的外语那一半归模型
    （:func:`alias_from_model`），中文尺子只在模型没答时补位。
    """
    body = str(text or "")
    if clock_said(body):
        return []     # 客户自己写了钟点（8点、19:30）：代称那套全部让路
    return [(item, _alias_is_negated(body, item["word"]))
            for item in TIME_ALIASES if item["word"] in body]


def alias_tr(text: str) -> tuple[dict | None, str, str]:
    """从一句话里找时间代称，返回 ``(默认时段, 命中的代称, 备注)``；套不出来给 ``(None, "", "")``。

    四种套不出来的情况：句子里已经有钟点（用户的说法优先）、提到的第一个代称被否定跟着
    （``_alias_is_negated``）、根本没提到代称。不是 range 的那种（「周末/工作日」，
    ``time_range`` 只有两个钟点装不下周期）只回词与备注、不回时段。

    命中与否定判定不在这里写，见 :func:`_alias_hits`（与 :func:`alias_windows_from_text` 同一处）。
    """
    for item, negated in _alias_hits(text):
        if negated:
            return None, "", ""
        if item.get("kind") != "range":
            return None, item["word"], item.get("note", "")
        return ({"start": item["start"], "end": item["end"]},
                item["word"], item.get("note", ""))
    return None, "", ""


#: 只说了一端的钟点：「晚上10点以后」「早上7点前」。``TIME_SYSTEM`` 明确要求模型
#: **不许替客户补另一端**，所以这一格历来抽成 null → 流程兜成全天，客户那句等于白说。
#: 补的那一端不是猜，是当天边界（00:00 / 23:59）—— 算术，所以归程序；
#: 上下午定不出来（「10点以后」没写早上还是晚上）就整条不填，宁缺毋滥。
#: 带排除线索的那句（「除了10点以后」）也不填：那一句要的是补集，归 :func:`negated_window` 管。
_ONESIDED_RE = re.compile(
    r"(?P<md>凌晨|半夜|深夜|夜里|晚间|早上|上午|中午|下午|傍晚|晚上)?"
    r"\s*(?P<h>\d{1,2}|[十一两二三四五六七八九]{1,3})\s*[点时]"
    r"\s*(?P<mi>半|\d{1,2}分|[一二两三四五六七八九十]{1,3}分)?"
    r"\s*(?P<dir>以后|之后|以来|过后|起|开始|以前|之前|前)")

#: 时段词 → 那一族里「几」和 24 小时制的换算关系（morning 原样、evening 加 12、12 点单独处理）
_MERIDIEM = {"凌晨": "am", "半夜": "am", "深夜": "am", "夜里": "am", "早上": "am", "上午": "am",
             "中午": "noon", "下午": "pm", "傍晚": "pm", "晚上": "pm", "晚间": "pm"}
_CN_DIGITS = {"〇": 0, "一": 1, "两": 2, "二": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9}
_EXCLUDE_CLUES = ("除了", "以外", "之外", "不要", "不需", "不必", "别", "不提醒", "不通知", "不报")


def _cn_num(word: str) -> int | None:
    """汉字数字 → 整数，认 0~99：``十``=10、``五十``=50、``三十五``=35。

    钟点（1~23）和分钟（0~59）都从这一处出，数量候选（「五六个人」「十二到十五个人」）
    也是 —— 以前这里是 1~12 一张小表、那边又另写一张，同名覆盖一次就把
    「晚上十点以后」整族打回「没听懂」（12-07 全量照出来的）。
    超出 0~99 或写法不对回 ``None``，不猜。
    """
    s = str(word or "").strip()
    if s.isdigit():
        return int(s)
    if not s or any(c not in _CN_DIGITS and c != "十" for c in s):
        return None
    if "十" in s:
        head, _, tail = s.partition("十")
        tens = _CN_DIGITS.get(head, 1) if head else 1
        ones = _CN_DIGITS.get(tail, 0) if tail else 0
        return tens * 10 + ones
    return _CN_DIGITS.get(s)


def windows_from_text(text: str) -> list[dict]:
    """一句话 → 钟点窗列表（成对钟点优先，其次代称默认窗，再次单边）——
    给 ② 那一拍的自定义答案用。与 clarify_time 同一批尺子（``_RANGE_RE`` /
    :func:`alias_windows_from_text` / :func:`onesided_window`），不新立判据。
    12-14 他这句「我点了其他，输入了时间，你直接到对话框了，然后又说没盯对象」：
    答案不该回炉当新句子抽。"""
    s = str(text or "")
    out: list[dict] = []
    for m in _RANGE_RE.finditer(s):
        tr = _range_pair(m)
        if tr and tr not in out:
            out.append(tr)
    if out:
        return out[:3]
    pairs = alias_windows_from_text(s)
    if pairs:
        return [t for _w, t in pairs][:3]
    one, _said, _side = onesided_window(s)
    return [one] if one else []


def onesided_window(text: str) -> tuple[dict | None, str, str]:
    """只说了起点的「X点以后」/ 只说终点的「X点前」→ ``(窗口, 说出的那段钟点, 哪一端)``。

    定不出来一律 ``(None, "", "")``：没有时段词又写成 1~12 点（「10点以后」到底是上午还是晚上）、
    12 点跟着「晚上」（那是当天 0 点还是 24 点说不清）、句子里带排除线索。
    """
    body = str(text or "")
    m = _ONESIDED_RE.search(body)
    if not m:
        return None, "", ""
    # 排除线索只在**紧挨这段钟点**时才作数，不看整句任意位置（12-13 F-1）：
    # 「晚上10点以后有人进入提醒我，宠物不要提醒」里那句「不要」管的是勿扰对象（宠物），
    # 与这段钟点无关，旧写法一句「整句含『不要』就不填」会把客户说过的 22:00以后 整个吃掉。
    # 三把尺子直接复用取反那一路的既有判据：前面「除了/除开…」、后面跟「以外/其他…」，
    # 以及钟点后面那句否定到底落在通知词还是画面对象上（:_after_negation 自己分清）。
    # 前面另补一条「否定直接打在钟点头上」——只认紧贴（rstrip 后 endswith），
    # 「宠物不要提醒，晚上10点以后…」那截落在「醒」上不触发，「别人晚上…」同形不误伤。
    _head = body[max(0, m.start() - 4):m.start()].rstrip("，,、的 ")
    if (_excluded_before(body, m.start())
            or any(_head.endswith(n) for n in _NEGATED_AFTER)
            or _after_negation(body, m.end())
            or _excluded_after(body, m.end())):
        return None, "", ""
    h = _cn_num(m.group("h"))
    if h is None:
        return None, "", ""
    kind = _MERIDIEM.get(m.group("md") or "")
    if kind == "am":
        hour = 0 if h == 12 else (h if 1 <= h <= 11 else None)
    elif kind == "noon":
        hour = 13 if h == 1 else (12 if h in (11, 12) else None)
    elif kind == "pm":
        hour = h + 12 if 1 <= h <= 11 else None
    else:
        # 没写时段词：只有 24 小时制那种写法（13~23 点、0 点）才定得下来，
        # 「10点以后」到底是上午还是晚上是我方在猜，不填
        hour = h if 0 <= h <= 23 and (h >= 13 or h == 0) else None
    if hour is None:
        return None, "", ""
    mi = str(m.group("mi") or "")
    if mi == "半":
        minute = 30
    elif mi.endswith("分"):
        minute = _cn_num(mi[:-1])
        if minute is None or minute > 59:
            return None, "", ""
    else:
        minute = 0
    stamp = f"{hour:02d}:{minute:02d}"
    word = " ".join(str(m.group(0) or "").split())
    if m.group("dir") in ("以后", "之后", "以来", "过后", "起", "开始"):
        return {"start": stamp, "end": "23:59"}, word, "起点"
    return {"start": "00:00", "end": stamp}, word, "终点"


def onesided_note(word: str, tr: dict, side: str, lang: str = "") -> str:
    """补了当天边界之后要念的那一句：客户只说了一端，另一端是我方定的，必须说破。

    ``side`` 传进来的是内部记号（起点/终点，判定那一路在用），上屏前换成客户说的话：
    测试同学 12-09 那条「表达不够通俗易懂」撞的就是这两个字。
    """
    code = lang_of(lang)
    en = base_lang(code) == "en"
    if en:
        side_disp = "the start" if side == "起点" else "the end"
    else:
        side_disp = "从几点开始" if side == "起点" else "到几点结束"
    return ui_text("time_onesided", code, word=word, side=side_disp,
                   window=windows_text([tr], code))


def negated_note(word: str, tr, lang: str = "") -> str:
    """取了补集之后要念的那一句，和 :func:`alias_note` 同一个道理、同一处出口。

    这句比代称默认值那句更要紧：代称是「用户没说的钟点我方补一个」，这里是
    **「用户说的意思被我方翻了一面」**——不说出来，他看到 10:00~08:00 只会以为设错了。

    ``tr`` 可以给一个窗，也可以给一组（客户说了两段被排除的时间时，两段都念出来，
    少念一段等于我方翻了两段只报一段）。
    """
    return ui_text("time_negated_window", lang).format(
        word=word, window=windows_text(tr if isinstance(tr, list) else [tr], lang))


def alias_note(word: str, tr: dict, note: str = "", lang: str = "") -> str:
    """套了代称默认值之后要念的那一句：确认屏、追问回包、保存回包三处同一份。

    这句必须发得出去 —— 默认值是**我方填的**，用户没说这个钟点。不说出来就等于悄悄把
    「打烊后」变成 22:00~08:00，和用户自己填的没有区别，改都没法改。

    外语屏上被引号括起来的那个词换成表里 ``word_en`` 那一门语言的说法，括号里那条备注
    换成 ``note_en``：中文句子时那个词本来就是客户自己说的，照原样念；外语句子时它是模型
    归出来的规范词，客户没见过，加上中文备注就成了中英混排（12-09 接口二同一族刚收干净）。
    """
    en = base_lang(lang_of(lang)) == "en"
    item = next((i for i in TIME_ALIASES if i["word"] == word), {})
    said = (item.get("word_en") or word) if en else word
    extra = item.get("note_en", "") if en else note
    return ui_text("time_alias_default", lang).format(
        word=said, window=tr_text(tr, lang),
        note=(extra + (", " if en else "，")) if extra else "")


def tr_text(tr, lang: str = "") -> str:
    """时段给人看的那一句：全天 / 09:00~18:00 / 当天 22:00 至次日 08:00。

    跨天必须写「次日」：只回「22:00~08:00」，读的人得先自己判断这不是填反了，判断错就
    会手工改成「08:00~22:00」—— 夜间时段当场变成白天时段。判定只认 start/end 两个钟点
    （:func:`in_time_range`），写法不参与算，所以这一处只负责说清楚，改动零风险。
    英文那版同样把跨天说破（``next day``），道理一模一样。
    """
    en = base_lang(lang_of(lang)) == "en"
    if not tr:
        return "all day" if en else "全天"
    s, e = tr.get("start"), tr.get("end")
    cross = bool(s and e and str(s) > str(e))
    if en:
        return f"{s} to {e} next day" if cross else f"{s}-{e}"
    return f"当天 {s} 到第二天 {e}" if cross else f"{s}~{e}"


def with_cross_day(config):
    """返回给宏视的 config 里，时段统一成 ``time_ranges``，每段补一格 ``cross_day``。

    只补在**响应出口**，落库和任务入参那份仍然只有两个钟点：``cross_day`` 是 start/end 的
    派生值，存起来就有了「存的」和「算的」两套说法，所以每次现算。宏视推识别任务时带不带
    这一格都不看 —— 判定只认钟点，写错也不会把窗读反。APP 侧要显示跨天，读它比字符串可靠。

    12-07 起出参只有 ``time_ranges``（最多 3 段，按客户说的顺序）：入参继续兼容单个
    ``time_range``，两处都给就会出现「这里一段、那里另一段」。整窗（``00:00~23:59``）
    和没填是同一件事，统一给空表 —— 留着伪窗，界面上就像客户说过时间，时段那一问还被它顶掉。
    """
    if not isinstance(config, dict):
        return config
    wins = windows_of(config)
    out = {k: v for k, v in config.items() if k not in ("time_range", "time_ranges")}
    return dict(out, time_ranges=[
        dict(w, cross_day=str(w["start"]) > str(w["end"])) for w in wins])


#: 基础类别 → 那份常见清单里的上位写法（值域与 ``TARGET_BASE`` 同一把尺子，只有这四个有上位词）。
#: 12-09 定的标准：**识别与配置全程按语义处理客户原话的写法**（狗就是狗、三轮车就是三轮车），
#: 清单不参与识别、不参与命中判定；只有**最终保存**那一份里附一列映射，
#: 宏视拿它去对接自己那套事件表 —— 映射是出口，不是取值域。
_UPPER_BY_BASE = {"人": "人员出现", "车": "车辆出现", "宠": "宠物出现", "包裹": "包裹出现"}


def mapped_event_of(label: str) -> tuple[str, str]:
    """一条写法 → ``(映射后的上位写法, 对外类别码)``；对不上上位词时原样返回、类别照给。"""
    text = norm_label(str(label or ""))
    base, code = target_base_of("", text)
    upper = _UPPER_BY_BASE.get(base)
    return (upper or text), code


def saved_mapping(cfg: dict | None) -> dict:
    """保存那一份的映射列：``{"focus": [...], "mute": [...]}``，每条只两格。

    「没有就不给」照旧：一条都没映射出来就给空对象，回包键集与今天相同。
    """
    out: dict[str, list] = {}
    for key, side in (("focus_events", "focus"), ("mute_events", "mute")):
        rows = []
        for item in rule_items((cfg or {}).get(key)):
            label = norm_label(item.get("label") if isinstance(item, dict) else item)
            if not label:
                continue
            mapped, code = mapped_event_of(label)
            rows.append({"label": label, "mapped": mapped, "base": code})
        if rows:
            out[side] = rows
    return out


def outward_config(draft: dict | None) -> Any:
    """回给宏视的 config：补 ``cross_day``，并把**没圈**的 ``regions`` 整格摘掉。

    「没有就不给」是这两个接口一贯的口径（``dropped_events`` 就是因为恒为空数组被整格撤掉的）。
    几何区域是新加的一格，只在真圈了框时出现；没圈时回包与今天逐字节相同，
    已经在解析 config 的调用方不需要改一行代码。
    """
    if not isinstance(draft, dict):
        return draft
    out = with_cross_day(draft)
    if not out.get("regions"):
        out = {k: v for k, v in out.items() if k != "regions"}
    # 「哪几天」同样按「没有就不给」出：没配生效日时回包与今天逐字节相同，
    # 而空数组留在包里会让人以为「有这一格、值是空」= 一天都不生效（和 regions 当年一样）
    if not norm_days(out.get("days")):
        out = {k: v for k, v in out.items() if k != "days"}
    elif isinstance(out.get("days"), (list, tuple, set)):
        out = dict(out, days=norm_days(out["days"]))
    # 「这几条是近似设的」同样「没有就不给」：没转写过 = 回包键集与今天逐字节相同。
    # 这一格是宏视要在规则列表上标出来的东西（客户原话是「不是家里人」，
    # 存的是「人员出现」），不标就等于我方悄悄改了需求 —— 见 :func:`guided_downgrade`。
    if not out.get("approximate"):
        out = {k: v for k, v in out.items() if k != "approximate"}
    # 「时段这一格是不是客户说过的」与「哪几条从关注里摘掉了」是我方内部的记账
    # （判要不要追问那一句、以及在确认屏说清这一跳用），不是契约字段：
    # 宏视读 config 时不该看见它们（与 regions/approximate 同一取舍）
    return {k: v for k, v in out.items() if k not in _PANEL_INTERNAL_KEYS}


def _way_out_missing(message: str, cand: dict) -> bool:
    """这句我方**马上就要拒掉**，而模型一个替代都没给 —— 该回灌一次要它补。

    正文第 6 条只约束「``supported=false`` 时 ``nearest`` 要给」，所以模型答"能设"而把
    ``nearest`` 留空时，那条约定根本没被违反，按旧判据不回灌 —— 12-08 台上就是这么漏的：
    「有人结账就提醒我」5 次里 1 次回「做不到」，那一次模型答的是 supported=true。
    可客户看到的差别跟答 true 还是 false 无关：**这句我要拒，就得先问清能改成什么**。

    所以判据换成挂在"这句会不会被拒"上：变化/意图那一族命中（``unreadable_change``）、
    且没有任何可落库的替代（``nearest`` 空）。绝对距离那一族仍排除 ——
    它的出路是「先在画面上框出那一块」，本来就没有事件可替代，硬要模型填它就是现编一个
    「人员出现」出来，那比空着更糟。

    还有一道收窄，免得白烧一次调用：模型给了标签、且那些标签**本来就能落库**
    （「有人经过」被它写成「人员出现」），那就不会拒，也就不该回灌。
    只有"给的标签全都会被摘干净"或"一个标签都没给"时，这句才真要走到拒绝。
    """
    if str(cand.get("nearest") or "").strip() or (isinstance(cand.get("nearest"), list)
                                                  and cand["nearest"]):
        return False
    if distance_said(message):
        return False
    # 12-08 补的第二种形状：模型把这条判成「能设」，但自己标了「这是推断出来的」
    # （``inferred_events``），而正文第 3b 条要求这时必须同时给 ``nearest``。
    # 它没给，客户看到的就是光一句「当作线索用、配合人工复核」——方向话，没有出路。
    # **这一条要排在变化族那道闸前面**（12-10 他照出来的「门被打开就通知我」）：
    # 那条闸管的是"这句会被我摘干净"，而这里模型已经自己承认是推断出来的，
    # 跟它属不属于变化族没关系 —— 放在闸后面，这一族永远走不到回灌。
    if cand.get("inferred_events"):
        return True
    if not unreadable_change(message)[0]:
        return False
    labels = rule_labels(cand.get("focus_events")) + rule_labels(cand.get("mute_events"))
    if not labels:
        return True
    return all(unreadable_change(l)[0] or distance_said(l) or is_vague_count(l)
               for l in labels)


def _semantic_system(draft: dict | None = None) -> str:
    """段1 的正文（编排台上可编辑，默认见 alarm_prompts.semantic_system）。

    `{events}` 与 `{region_names}` 填的是**同一份**清单与块名（和段2 同一个函数出的），
    否则段1 认对象、段2 认对象用的是两份名单 —— 又是一个事实两个出处。
    """
    return ap.body(ap.FLOW_CONFIG, ap.NODE_SEMANTIC, "system",
                   events="、".join(supported_events()),
                   region_names=_region_pick_rule(draft or draft_default()))


def _semantic_user(message: str, draft: dict | None) -> str:
    focus = "、".join(rule_labels((draft or {}).get("focus_events") or [])) or "（空）"
    return ap.body(ap.FLOW_CONFIG, ap.NODE_SEMANTIC, "user",
                   message=message, draft_focus=focus)


async def extract_semantic(message: str, draft=None, *, model=None,
                           enable_thinking=None, fallback=None, usage_out=None) -> dict:
    """段1：只问"这句说的是什么事实"。拿不到就回空 dict 并记账，不把这轮打成失败。

    失败时段2 照跑，只是没有方向可依 —— 结果是多问一句而不是装一条方向相反的规则
    （判据见 :func:`intent_decision`：没方向 = `ask`）。
    """
    last: Exception | None = None
    for _attempt in range(2):
        try:
            raw, _used = await with_fallback(
                lambda model: chat_completion(_semantic_system(draft), _semantic_user(message, draft),
                                              temperature=0.1, model=model,
                                          enable_thinking=enable_thinking,
                                          usage_out=usage_out),
                model=model, backup=fallback)
            cand = _safe_json(raw)
        except Exception as exc:                      # 打不通也不拦住段2
            last = exc
            continue
        if isinstance(cand, dict) and isinstance(cand.get("intent"), dict):
            return cand
        last = ValueError("段1 没答出 intent")
    legacy_fallback("semantic_missing")
    return {}


def _fact_line(sem: dict) -> str:
    """把段1 的判定作为一行事实带进段2 —— 方向只有一个出处，段2 照着写标签。"""
    it = (sem or {}).get("intent") or {}
    if not it.get("subject") and not it.get("direction"):
        return ""
    parts = []
    for key, label in (("subject", "对象"), ("direction", "方向"), ("place", "地点")):
        val = str(it.get(key) or "").strip()
        if val:
            parts.append("%s=%s" % (label, val))
    ev = it.get("evidence") if isinstance(it.get("evidence"), dict) else {}
    clue = str(ev.get("direction") or "").strip()
    if clue:
        parts.append("客户那句里的说法=「%s」" % clue)
    line = "（上一步已判定：" + "，".join(parts) + "。"
    if capability_of(str(it.get("direction") or "")).get("two_frame"):
        # 12-14 热修：这两样以前只有指没有料 —— ①「上一步给的写法优先」但事件清单没递进来，
        # 段2 只能拿原话自己猜（真模型当场把「货物倒塌/被东西挡住」回成 supported=false
        # +「一张画面看不出来」，S-002/S-063 族在线上退场；脚本测线钉着 supported=True 测不出）；
        # ②没说这类句子**这帧有可见依据**。补料 + 定性各一句，语义仍全来自段1，代码不新增词表。
        evs = [str(x or "").strip() for x in ((sem or {}).get("events") or []) if str(x or "").strip()][:3]
        line += ("这句说的是原因或变化：`focus_events` 写成这一帧看得见的结果状态"
                 + ("（上一步给的写法就是：%s，从中照抄一条）" % "、".join("「%s」" % x for x in evs) if evs
                    else "（上一步给的写法优先）")
                 + "，不要写成出现类，也不要把动作原话当写法。"
                 "这种说法在这一帧有看得见的结果状态，`supported` 按 true 判，不回「看不出来」。")
    return line + "）"


async def extract_intent(message: str, draft=None, pending=None, *,
                         model: str | None = None,
                         enable_thinking: bool | None = None,
                         fallback: str | None = None,
                         lang: str = "",
                         usage_out: dict | None = None) -> dict:
    """LLM 意图理解（含能力边界判断）。输出非法时回灌重试，最终失败抛
    :class:`common.error_codes.AlarmError`（码见 §5.4.4.5：不是 JSON 归「AI结果无法解析」，
    缺 understood 字段归「必要字段缺失」）。

    ``model`` / ``enable_thinking`` 是给流程按**节点**传档用的：``flows/alarm_config``
    在编排台上配了这一步打哪个模型，就把解析出来的档位传进来；同步接口
    ``/api/ai/intent`` 不传，两个默认值保持今天的行为（落默认大模型、不碰思考这个键）。
    共享核心的这两个函数同时被流程和接口用，档位不能在这里自己读配置 —— 那样一改
    就是两条路一起改，而这两条路的成本和延迟要求并不一样。

    ``fallback`` 是备用档（同样由流程传，见 ``ALARM_FALLBACK_MODEL``）：主档**调用失败**
    时换它再打一次，不重试原档。回灌那三遍管的是「答得不对」，换档管的是「打不通」：
    主档答得上时两根轴不叠，三遍都在主档；主档每轮都打不通、备用档每轮又答不对时会叠成
    6 次尝试，其中真花钱的是备用档那 3 次 —— 打不通的那几次网关没回 usage，账上是 0。

    ``usage_out`` 让**调用方**持有 token 账的桶：主档不认这个参数，回灌的这几遍和换档那
    一遍就各记各的、当场散掉。判定 dict 里不掺记账键 —— 那份 dict 的键集是抽取规则约定的，
    账由流程写进步骤正文（``flows/alarm_config/steps.py``），同步接口不传就不记账。
    """
    # B-2：两段串行。段1 只答"这句说的是什么事实"，段2 拿它给的方向写配置字段
    sem = await extract_semantic(message, draft, model=model, fallback=fallback,
                                 enable_thinking=enable_thinking, usage_out=usage_out)
    system = _intent_system(draft, pending, lang=lang)
    msg = message + _fact_line(sem)
    last: ec.AlarmError | None = None
    for attempt in range(3):
        # 每一遍现拼：回灌那句要追加在**用户原话后面**，再由「用户消息」那一格整体包壳，
        # 顺序反了模型看到的就是「用户输入：\n\n（系统提示…）」这种半截话。
        user = ap.body(ap.FLOW_CONFIG, ap.NODE_UNDERSTAND, "user", message=msg)
        raw, _used = await with_fallback(
            lambda model: chat_completion(system, user, temperature=0.1,
                                          model=model, enable_thinking=enable_thinking,
                                          usage_out=usage_out),
            model=model, backup=fallback)
        try:
            cand = _safe_json(raw)
        except Exception as e:
            last = ec.AlarmError(ec.AI_PARSE_FAILED, f"意图理解返回的不是 JSON（{e}）")
        else:
            if not isinstance(cand, dict) or "understood" not in cand:
                last = ec.AlarmError(ec.FIELD_MISSING, "意图理解结果缺必要字段 understood")
            elif _way_out_missing(msg, cand) and not attempt:
                # 约定没守（做不到却不给替代）：回灌一次要它补，**只补一次**。
                # 第三次还空就照收 —— 这一格空着的代价是客户端多点一下，
                # 不是把整轮打成失败；拿固定名单替它填才是我们否过的那条路（不分主体）。
                last = None
            else:
                # 段2 空手（没给出任何关注/勿扰写法）时，用段1 给的结果状态写法兜住 ——
                # 名字仍来自模型，且与方向同一出处；不兜的话这轮会落到「这句没说要盯什么」
                # （12-13 对拍照出来的 7 句回归：段1 答对了、段2 交白卷）
                if not rule_labels(cand.get("focus_events")) and not rule_labels(cand.get("mute_events")):
                    picked = [str(x or "").strip() for x in (sem.get("events") or []) if str(x or "").strip()]
                    if picked:
                        cand = {**cand, "focus_events": picked[:1], "approximate": picked[:1]}
                        legacy_fallback("events_from_step_one")
                # 12-14 修：段1 只要**给了**这一格就并进来，不再要求 subject/direction 非空 ——
                # "整句没说出对象"恰恰是这两格都空的情况，而 `subject_named=false` 是段1 对这件事
                # 唯一的正面回答。老条件下这一格会被整格丢掉，下游（早出口、region/数量那几问）
                # 就都退回到"靠字段留空猜"，而 main 自己的注释写的正是"靠字段留空当判据太脆"。
                if isinstance(sem.get("intent"), dict) and sem["intent"]:
                    cand = {**cand, "intent": sem["intent"]}
                # 12-14 热修内部键：段1 给的「结果状态写法」清单随判定一起带出，给 steps
                # 的复述过滤器认「模型自己定过的状态写法」（「货物倒塌」结尾就是线索动词，
                # 但它正是这一帧看得见的那条；判据见 steps._same_side）。不进对客报文。
                cand = {**cand, "step_events":
                        [str(x or "").strip() for x in (sem.get("events") or [])
                         if str(x or "").strip()][:3]}
                return cand
        hint = ap.body(ap.FLOW_CONFIG, ap.NODE_UNDERSTAND, "retry")
        if hint:
            msg += "\n\n" + hint
    raise last or ec.AlarmError(ec.RESULT_INVALID, "连续 3 次没有得到合规的意图理解结果")


def _drop_bindings_on_unknown_blocks(draft: dict) -> None:
    """规则里挂的块名，必须是这份配置里真圈着的那几块 —— 认不出的名字一律摘掉。

    方向要说清：摘掉绑定等于**这条规则变宽**（从「只在那块算」变回「整张图都算」），
    不是变窄。反过来留着错名字，客户看到的就是「配了却永远不响」，而那正是我们否掉
    ``rule_regions`` 指向没圈过的块时给接口二定 400 的同一个理由 —— 只是这一路的块名是
    模型写的，拒不了客户的请求，所以就地放宽并让确认文案照全局规则念。
    """
    known = {str((r or {}).get("name") or "").strip() for r in (draft.get("regions") or [])}
    for key in ("focus_events", "mute_events"):
        fixed = []
        for item in draft.get(key) or []:
            if isinstance(item, dict) and item.get("regions"):
                good = [r for r in item["regions"] if r in known]
                fixed.append({**item, "regions": good} if good else str(item.get("label") or ""))
            else:
                fixed.append(item)
        draft[key] = [x for x in fixed if x]


def _extend_bindings_with_this_sentence(draft: dict, ext: dict, old_labels: dict,
                                        ext_labels: dict, picked: list[str],
                                        *, replace: bool) -> None:
    """客户点了块、模型没落到规则上时，把那一块补给**归属唯一**的那条规则。

    为什么要有这一刀：5b 让模型自己把「这一条当前生效的全部块」写全，本机连调三遍都对，
    但 12-01 走真链路（挂在「要不要特定时间段？」那一句后面）实测它只写旧块 ——
    「电动车停放区有车也要通知我」回来还是 ``["路边停车区"]``，客户看到的正是他报的那条
    「说了两个区域只剩一个」。模型那句不可靠，而**这一句指的是哪一块**它是答对的
    （``region_choice``，名字由 :func:`_picked_regions` 验过真圈着），所以拿这一格补。

    只补「归属没有第二种可能」那两种，都是安全的方向：

    1. 这句欠着一块、且这句里只有本来就已绑块的那一条规则 → 并进去（并集不会让它少报）；
    2. 这句欠着一块、且只有一条**新出现且没绑块**的规则 → 绑给那一条。

    一块都对不上、或同时欠两块、或既有条绑块的又有条新出的 —— 归属有歧义，代码不猜。
    **也不动**「草稿里已经全局生效、这句又抄了一遍」那种：挂块意味着别处不算，
    把一个本来整张图都算的规则收窄，等于该报的不报 —— 那比丢一块严重，所以宁可留宽。
    ``region_scope=replace`` 时整条不补：那一句的方向就是「以这句为准」。
    """
    if not picked or replace:
        return
    for key in ("focus_events", "mute_events"):
        mine = ext_labels.get(key) or set()
        before = old_labels.get(key) or set()
        items = draft.get(key) or []
        # 这句自己已经用上那些块的，就不再摊给别的规则：「店铺门口有宠物也提醒」那句里
        # 店铺门口属于宠物那条，不该顺手也绑给车辆。剩下没被用掉的块，才是「客户点了、
        # 但模型没落到任何一条上」的那一块 —— 补它。
        claimed = {r for i in (ext.get(key) or []) if isinstance(i, dict)
                   for r in (i.get("regions") or [])}
        add = [b for b in picked if b not in claimed]
        if len(add) != 1:
            # 一块都对不上、或同时欠着两块：归属有两种可能，代码不猜，照模型那份落
            continue
        block = add[0]

        def _word(item: Any) -> str:
            return norm_label(item.get("label") if isinstance(item, dict) else item)

        ext_items = ext.get(key) or []
        obj_labels = {_word(i) for i in ext_items if isinstance(i, dict) and i.get("regions")}
        new_bare = [w for w in mine if w not in before and w not in obj_labels]
        scoped = [i for i in items if isinstance(i, dict) and i.get("regions")
                  and _word(i) in mine]
        if len(new_bare) == 1:
            # 「店铺门口有宠物也提醒」：这句新出现的那条 + 只欠这一块 —— 先给它。
            # 客户嘴上点一块、同时又新增一条规则，那块大概率就是给新这条的（旧那条本来
            # 就有自己的块，不用这句补）
            for idx, item in enumerate(items):
                if _word(item) == new_bare[0]:
                    items[idx] = {"label": new_bare[0], "regions": [block]}
                    break
        elif not new_bare and len(scoped) == 1:
            # 「电动车停放区有车也要通知我」：车那条本来就绑着块，这句只欠这一块 —— 并进去
            scoped[0]["regions"].append(block)


def whole_frame_said(text: str) -> bool:
    """这句是不是明说「整张画面都算 / 不限区域」。只有这句话才允许把已绑的块清掉。

    和 :func:`region_pointing` 用的是同一张词根表；NO_REGION 那句选项里就含「整个画面」，
    客户照着答也落在这里。
    """
    body = str(text or "")
    return any(w in body for w in _WHOLE_FRAME_WORDS)


def merge_draft(draft: dict, ext: dict, text: str = "", *,
                force_counts: bool = False) -> dict:
    """增量合并：标量以后者为准，事件列表追加新项（文档 3.1）。

    ``force_counts``：来源是**界面动作带回的 current**（①b 点/输了阈值）时置 True ——
    那是客户亲手定的数，必须留住（12-14 他这句「我输入的是5个，你还存的是3个」：
    confirm_slot 送来的形状没有 count_said 旗子，旧闸把 5 剥成默认 3）。
    模型抽取那一路照旧走 `time_append`/`count_said` 两道旗，不放宽。

    事件走 :func:`dedupe_labels`：写法归一、去重、限条数，**但不再比清单** —— 11-23 起
    画面里认得出的事件都能存，所以「烟雾出现」「叉车进场」这类新词不该在合并这一环被丢掉。
    """
    if ext.get("scene") in supported_scenes():
        draft["scene"] = ext["scene"]
    # 草稿自己那几笔记账要跟着会话走：确认屏上改一句时草稿是从步骤表里现读回来的，
    # 这些键不抄过来就出现「上一轮转写过、这一轮不认了」——出路那排的换说法、
    # 摘掉的那几条、超出的时间段，全都会静默失效
    for key in ("approximate", "conflict_dropped", "time_overflow", "time_said",
                "slot_choices", "slot_ok", "said_text",
                "offered", "replaced", "image_size", "frame_layout", "panel_derived",
                "region_whole_ok", "label_ok", "misread_hits", "misread_labels",
                # 「哪几类客户点过」也是会话内的记账：不带着走，重跑一轮（restate）之后
                # `recheck_confirmed` 拿到的是空名单，已确认的 ① 也会退回未确认
                CONFIRMED):
        if ext.get(key):
            draft[key] = ext[key]
    # 「改成只看店门口」这类收窄由模型说（它读得懂句子里的「只/改成」），代码只认这个值
    scope_replace = str(ext.get("region_scope") or "").strip() == "replace"
    # 合并前先记一份「旧提示语是不是从绑定派生的」：收窄到「整张图都算」之后绑定空了，
    # 派生那条不再成立，此时必须把那句一起清掉 —— 留着就是规则里没绑块、屏上却写着
    # 「检测区域：店门口」，客户和发往模型的提示词看到的是两份事实。
    was_derived_hint = bool(bound_blocks(draft))
    # 并之前先留两份名单：这句里出现哪些写法、草稿里原本有哪些 —— 补块那一刀只在
    # 「这句说了它」且「不是把一条全局规则收窄」时才落手
    old_labels = {key: {norm_label(i.get("label") if isinstance(i, dict) else i)
                        for i in (draft.get(key) or [])}
                  for key in ("focus_events", "mute_events")}
    ext_labels = {key: {norm_label(i.get("label") if isinstance(i, dict) else i)
                        for i in (ext.get(key) or [])}
                  for key in ("focus_events", "mute_events")}
    for key in ("focus_events", "mute_events"):
        draft[key] = merge_rule_lists(draft.get(key), ext.get(key),
                                      replace=scope_replace,
                                      keep_counts=force_counts
                                      or bool(ext.get("time_append"))
                                      or bool(ext.get("count_said")),
                                      whole_frame=whole_frame_said(text))
    if ext.get("mute_abstract"):
        draft["mute_abstract"] = True
    # 时段这一格从 12-07 起只有一份状态：``time_ranges``（最多 3 段，按客户说的顺序）。
    # 模型两个字段都给（老字段 ``time_range`` 就是第一段），这里以 ``time_ranges`` 为准、
    # 只给了老字段时折进来 —— 两处都存迟早出现「这里一段、那里另一段」。
    # 整窗（``00:00~23:59``）同样退成「没填」：界面上带的默认值不该被当成客户说过时间。
    wins = [w for w in (norm_window(t) for t in (ext.get("time_ranges") or [])) if w]
    if not wins:
        one = norm_window(ext.get("time_range"))
        wins = [one] if one else []
    # 说了、但一段都没吃进去的：记下来由确认屏说出来。旧行为是整段**无声消失** ——
    # 12-10 台上那句「时间按增加周末22点到24点」就是这样：钟点被闸门判非法 → ``wins`` 空 →
    # 合并走「这句没提时间」那一支 → 旧段照留，客户只看到「增加」没生效。
    # 整窗（``00:00~23:59``）不算丢：那是「没限定」的另一种写法（:func:`norm_window` 的口径）。
    def _said_window(t: dict) -> str:
        """把这段说成人话。12-11 台上漏出过「这句里的 22:00-None」——只给起点时不能把
        `None` 念给客户，那是程序里的形状。"""
        st = str(t.get("start") or "").strip()
        en = str(t.get("end") or "").strip()
        if st and en:
            return f"{st}到{en}"
        if st:
            return f"{st}以后"
        if en:
            return f"到{en}为止"
        return ""

    dropped = [x for x in (_said_window(t) for t in (ext.get("time_ranges") or [])
                           if isinstance(t, dict) and not norm_window(t)
                           and (str(t.get("start")), str(t.get("end"))) not in FULL_DAY_TRS)
               if x]
    if dropped:
        draft["time_dropped"] = dropped
    # 「周五8到20点**也需监控**」这种跨句追加：这句给的那段是**加在后面的**，不是把上一句那段替掉。
    # 12-09 实测的缺陷就在这儿 —— 追加那句把「周六周日 07:00~20:00」整段顶没，客户看到的是一条
    # 只剩周五的规则。追加还是替换由模型判（第 9 条新加的 ``time_append``，「也/还要/另外/再加」
    # 才是追加），代码只认这个值并做去重与上限；没说追加时行为与今天逐字相同（整份替换）。
    appended = bool(ext.get("time_append")) and wins
    if appended:
        keep = [w for w in windows_of(draft) if w]
        wins = list(keep) + [w for w in wins if not any(
            w["start"] == k["start"] and w["end"] == k["end"] for k in keep)]
    if wins:
        draft["time_ranges"] = wins[:TIME_RANGE_MAX]
        draft["time_said"] = True
        # 客户一句里说了四段以上：只留前三段是**替客户丢了东西**，必须记下来由确认屏说出来
        draft["time_overflow"] = max(0, len(wins) - TIME_RANGE_MAX)
    elif ext.get("time_said"):
        # 「答过时段那一问」这个记号要能跟着会话里的草稿走：确认屏上改一句时
        # 草稿是从步骤表里现读回来的，那一格里的记账不能在这次合并里丢掉
        draft["time_said"] = True
    # 「哪几天」与 time_range 同一处理：**只有这次给了才覆盖**，没给就留草稿那份。
    # 判据是「客户上一句说的『周六』不该被下一句『改成晚上8点后』顺手抹掉」——
    # 那句话没提星期，模型也不会回这一格，缺省就当没变化（清空要显式给空列表）。
    if "days" in ext:
        new_days = norm_days(ext.get("days"))
        if appended:
            # 生效日跟时段同一拍：「周五…也需监控」是周五**加进**周六周日，不是把她们换掉。
            # 这句只报了时段没报星期（模型给空列表）时也算追加 —— 实测那条链就是这样：
            # days 被空列表覆盖，收尾那步再按原话认出「周五」，上一句的周六周日就没了。
            old_days = norm_days(draft.get("days"))
            union = [d for d in WEEK_DAYS if d in set(old_days) | set(new_days)]
            new_days = union or old_days
        draft["days"] = new_days
    # 几何区域先落：只有**这次明确给了**才覆盖，没给就保留草稿里那份。
    # 判据是「客户圈过的框不能被下一句『改成晚上8点后』顺手抹掉」—— 那句话没提区域，
    # 模型也不会回这一格，缺省就当没变化。（清空要显式给空列表，界面上就是「全不选」。）
    if "regions" in ext:
        # 与候选区域、接口二入参同一把尺子（bbox 归一、同名去重、截到 REGION_LIMIT）：
        # 客户在界面上圈的框和模型识别出来的框，从这里开始是同一个形状
        draft["regions"] = validate_regions({"regions": ext.get("regions") or []})
    _drop_bindings_on_unknown_blocks(draft)
    picked = _picked_regions(ext, draft)
    _extend_bindings_with_this_sentence(draft, ext, old_labels, ext_labels, picked,
                                        replace=scope_replace)
    bound = bound_blocks(draft)
    if was_derived_hint and not bound and not picked and not ext.get("region"):
        draft["region"] = None
    elif bound and not _spoken_region_collides(ext, draft):
        # 规则真绑了块：这句提示语就是**那些块的并集**，从绑定派生，不再由这一句单独覆盖。
        # 派生而不是另存一份，是为了「提示语、规则里的 regions、界面上那几个框」三处
        # 永远是同一个集合 —— 各存一份的话，客户看到的和发往模型的就对不上。
        draft["region"] = "、".join(bound)[:REGION_HINT_MAX_CHARS]
    elif picked:
        # 模型挑中的就是客户自己起的那几块名，直接落原名（截齐仍按同一把尺子）
        draft["region"] = "、".join(picked)[:REGION_HINT_MAX_CHARS]
    elif ext.get("region"):
        # 挑不出才退回代码的子串规则；这一句只是给模型的提示，截掉的部分
        # 在确认文案里也一并看不到，不会出现「屏上写的和存的不是一份」
        said = str(ext["region"])[:REGION_HINT_MAX_CHARS]
        # 认得出是哪一块就换成那一块的原名（「步行通道」→「广场步行通道」）：这一句要原样
        # 附加给视觉模型，也要和回包里的 regions[].name、界面上那个框是同一个字符串。
        # 认不出就照原样留着 —— 那句可能是「院子里那棵树下」这种清单外的说法，不该被硬掰。
        draft["region"] = match_region_name(said, draft) or said
    return draft


def conflict_tags(draft: dict) -> list[str]:
    """同时写在关注与勿扰里的那几个标签（顺序按关注列表）。

    不拦、不猜：这两条同时命中时按现有口径关注优先（见 :func:`match` 的 ``focus_hit`` 分支），
    但那是宏视该看见的一个决定，不该由一句念得通的确认文案盖过去。
    """
    # 两边都先取写法：规则可以是对象写法（带区域归属），拿 dict 去 `in` 一份字符串列表
    # 永远不相等，那种错法是「同时被关注和勿扰」这条提醒从此消失。
    mute = set(rule_labels(draft.get("mute_events") or []))
    return [e for e in rule_labels(draft.get("focus_events") or []) if e in mute]


def conflict_note(draft: dict, lang: str = "") -> str:
    """矛盾那句提示；不矛盾回空串，确认文案一个字不变。"""
    clash = conflict_tags(draft)
    if not clash:
        return ""
    names = "、".join(clash)
    if base_lang(lang_of(lang)) == "en":
        return (f" Note: {names} is listed both as an event to watch and to ignore;"
                " a focus hit still triggers an alert.")
    return f"（注意：{names} 同时写在关注与勿扰里 —— 命中关注时勿扰不压提醒）"


def drop_conflicting_focus(draft: dict) -> tuple[dict, list[str]]:
    """客户明说「不要监控它」的那个标签，不该同时留在关注里：摘掉，并回摘了哪几条。

    12-07 客户原话「广场有人出现提醒我，14到19点，不要监控宠物」那次，「宠物出现」同时
    进了关注与勿扰，屏上靠 :func:`conflict_note` 那句兜着。他的判据是「明确不要就是移除，
    不然别人以为你程序有问题」。**总口径不动**（同一帧两个都命中时关注优先，那是接口二
    收到矛盾配置时的说法），这里只修配置侧这一处抽取错误：勿扰那一栏就是他对同一个对象
    说过的"不要"。摘完关注可能变空，那时照旧问「要盯哪一类事件」——那是个能答的问题，
    比留一条客户明说不要、却每次都响的规则诚实。
    """
    mute = {norm_label(x) for x in rule_labels((draft or {}).get("mute_events") or [])}
    if not mute:
        return draft, []
    keep: list[Any] = []
    dropped: list[str] = []
    for item in (draft or {}).get("focus_events") or []:
        label = str(item.get("label") if isinstance(item, dict) else item or "")
        if label and norm_label(label) in mute:
            dropped.append(label)
        else:
            keep.append(item)
    if not dropped:
        return draft, []
    return dict(draft, focus_events=keep, conflict_dropped=dropped), dropped


def area_qualifier(draft: dict | None, lang: str = "") -> str:
    """复述句里那句区域限定：**一格只说一种说法**。

    12-03 客户在 H5 上照出来的冲突：确认屏上面念「检测区域：入户门、鞋架区域、地面散乱鞋子」，
    下面提示「规则未限定，整张图都算」——两句都对，但读起来互相打脸，客户问「以哪个为准」。
    12-09 UAT N-014 追同一件事，而他自己的话更直接：「全图不就是代表整块区域吗，为啥还把
    里面的区域显示出来？」——所以没挂上时**只说"按整张画面算"这一件事，块名一个都不列**：
    列出来既没参与判定（判定读的是规则上绑的那几块），又让人误以为那些块在起作用。
    挂上了照旧只念 `检测区域：<挂上的那几块>`，不加限定语。
    """
    d = draft or {}
    if bound_blocks(d) or not (d.get("region") or d.get("regions")):
        return ""
    return ui_text("area_unbound_suffix", lang)


def _join_area_names(names: list[str], lang: str) -> str:
    """块名串成一句里的那一截，顿号/逗号跟着语言走。"""
    sep = ", " if base_lang(lang_of(lang)) == "en" else "、"
    return sep.join(display_of(n, lang) or n for n in names)


def count_default_note(draft: dict, lang: str = "") -> str:
    """确认屏上把「这条实际按几个人算」说出来；写法已带准数时回空串，文案一个字不变。

    12-07 宏视 DEV 复验的根问题就在这格：客户说「会议室里人多的时候通知我」，那句追问
    被区域那一问顶掉了（一次运行只问一个歧义是 11-26 定的），确认屏念的是「多人出现」，
    而响不响由 ``ALARM_CROWD_MIN`` 那个他没见过的数决定。与其再动那一刀，不如把这格
    事实摆在他点确认之前 —— 他照着说一句「超过 5 个」就能改（那条路 :func:`drop_vague_counts` 接着）。

    「按 N 及以上算」只对**人**说：那个数进的是感知提示词里人群那一条判据
    （``alarm_prompts`` 第 6 条的 ``{crowd_min}`` 槽位），车/动物/包裹没有对应的阈值格。
    给「多辆车」也安一个数等于把我方并不存在的闸门讲成契约，所以那几类只说「由画面判」。
    """
    clash = [l for l in vague_count_labels(draft) if l]
    if not clash:
        return ""
    # 客户已经把数定下来了（``count`` 那一格有值）就不再念这句"按 N 及以上算"：
    # 那是给没给准数那条路准备的，阈值已定时它成了自相矛盾的第二份事实（12-10）
    if rule_thresholds(draft.get("focus_events")) or rule_thresholds(draft.get("mute_events")):
        return ""
    en = base_lang(lang_of(lang)) == "en"
    crowd = [l for l in clash if count_cats(l) == {"人"}]
    other = [l for l in clash if l not in crowd]
    parts: list[str] = []
    if crowd:
        n = crowd_min()
        names = "、".join(crowd)
        if en:
            parts.append(f' Note: "{names}" has no number in your wording, so a group counts '
                         f"from {n}; to change it, say it in one sentence, e.g. "
                         f'"alert me when more than 5".')
        else:
            parts.append(f"（「{names}」这条原话没给准数，按 {n} 人及以上算 —— "
                         f"要改就直接说一句，比如「超过 5 个就提醒」）")
    if other:
        unit = count_subject(" ".join(other))[1]
        names = "、".join(other)
        if en:
            quoted = ", ".join(f'"{x}"' for x in other)
            parts.append(f' Note: {quoted} has no number in your wording either, so the model '
                         f'judges "how many" from the picture; to fix a number, say it in one '
                         f"sentence.")
        else:
            parts.append(f"（「{names}」这条原话没给准数，几{unit}算多由画面判断 —— "
                         f"要定准数就直接说一句）")
    return "".join(parts)


def confirm_text(draft: dict, lang: str = "") -> str:
    """确认那一屏的句子。

    英文版念的是显示名（对照表里有哪一行就念哪一行，没有的回规范值）：库里存的仍是
    中文规范值，回传比对走的是 ``config`` 那一格而不是这句话，所以句子里放汉字
    「屏上英文、库里中文」那套风险并不存在，存在的只有客户读不懂。
    """
    en = base_lang(lang_of(lang)) == "en"
    # 几个窗念成一句（「09:00~11:00、当天 22:00 至次日 08:00」），出处只有 windows_text
    t = windows_text(windows_of(draft), lang)
    note = conflict_note(draft, lang) + count_default_note(draft, lang)
    # 标点也跟着语言：全角冒号和顿号混进英文句子里，读起来就是机器拼的
    colon, sep = (": ", ", ") if en else ("：", "、")
    # rule_labels 在这一格不是可选的：规则可能是对象写法，直接 join 会 TypeError，
    # 整个确认屏就发不出去了。
    def labels(vs):
        # 阈值由那一格现算成一句话接在写法后面（「人员出现（超过4个）」）：
        # 数字不写回写法里，写法就还是那一个主体（12-10 定的这一格）
        ths = rule_thresholds(vs)
        got = []
        for v in rule_labels(vs):
            tail = count_part(ths.get(v), lang)
            got.append((display_of(v, lang) if en else v) + tail)
        return sep.join(got)
    named = labels
    parts = []
    if draft.get("focus_events"):
        parts.append(f"{'watch for' if en else '重点关注'}{colon}{named(draft['focus_events'])}")
    if draft.get("mute_events"):
        parts.append(f"{'ignore' if en else '勿扰事件'}{colon}{named(draft['mute_events'])}")
    if draft.get("mute_abstract"):
        parts.append("no alert when the frame only has environmental noise "
                     "(fog, glare, wind)" if en
                     else "画面只有环境类干扰（起雾/反光等）、没有有效目标时不提醒")
    if en:
        # 「检测区域」这一行只念**真的在生效的那几块**（bound_blocks）：整份圈过的清单
        # 摆在这里，读起来就像每条规则都覆盖了它们，而 12-09 N-014 撞的正是这个
        names = bound_blocks(draft)
        region = f", monitored area: {_join_area_names(names, lang)}" if names else ""
        return (f"Set as: {t}{days_part(draft, lang)}; " + "; ".join(parts) + region
                + area_qualifier(draft, lang) + "." + note)
    # 一格两说法（「值守区域」「检测范围」）到今天为止：这一格说的是同一件事，
    # 11-26 统一成「检测区域」，与界面上那一屏用同一个词。
    names = bound_blocks(draft)
    region = f"，检测区域：{_join_area_names(names, lang)}" if names else ""
    return (f"你希望设置为：{t}{days_part(draft, lang)}，" + "；".join(parts) + region
            + area_qualifier(draft, lang) + "。" + note)


def say_confirm(draft: dict | None, lang: str = "") -> str:
    """正常命中确认气泡（三段式，取 UI_TEXTS ``confirm_set_*`` 程序文案 → 随 localize_screen 翻繁体/外语）。

    与 :func:`confirm_text` 分工：``confirm_text`` 仍是结构化回显（「你希望设置为：…」，回包按格解析、
    测线钉它），不动；这句是给客户读的气泡。放 UI_TEXTS = 程序文案，``_program_texts()`` 认得 →
    繁体/外语屏由 localize 改写 ``reply_display``。正常命中不写"最接近"、不写"默认全天"（交给时间格）。
    """
    d = draft or {}
    # 12-14 他这句「待确认的描述是不是被换了」：末屏复述与 ✓ 回执同一把念法
    # （:func:`focus_labels_with_counts`，没挂阈值的行补念生效中的默认数）
    focus = focus_labels_with_counts(d)
    if not focus:
        # 纯勿扰 / 没有关注事件那一屏：气泡不能空，退回结构化回显（confirm_text 自带勿扰/时间）
        return confirm_text(d, lang)
    en = base_lang(lang_of(lang)) == "en"
    sep = ", " if en else "、"
    labels = sep.join((display_of(x, lang) if en else x) for x in focus)
    mute = rule_labels(d.get("mute_events") or [])
    scope = ""
    if mute:
        scope = ui_text("confirm_set_mute", lang,
                        mute=sep.join((display_of(m, lang) if en else m) for m in mute))
    elif d.get("mute_abstract"):
        scope = ui_text("confirm_set_abstract", lang)
    return (ui_text("confirm_set_body", lang, labels=labels, scope=scope)
            + ui_text("confirm_set_tail", lang))


def say_pending(draft: dict | None, lang: str = "") -> str:
    """确认屏气泡唯一那条三段式：降级屏念「暂按…与原描述有出入…确认保存」，正常命中念 say_confirm。

    两者都只出现**一条**（不再 reply 一条、note 再一条），也不含「提醒您 / 一张画面看不出来」。
    判据就是草稿里有没有 change_said（observability=process 才会置上）。
    """
    d = draft or {}
    down = change_downgrade_note(d, lang)
    if str(d.get("change_said") or "").strip() and down:
        return down
    return say_confirm(d, lang)


# ---------------------------------------------------------------------------
# 歧义追问（文档 3.3.2.2 C 类：属于支持范围，但信息不完整或有歧义 —— 追问或推荐修改）
# ---------------------------------------------------------------------------
#
# 判据只看草稿，不看模型自报「这句有歧义」：意图抽取那份 Schema 是配置与识别两条路
# 共同的约定，宏视也照它对字段，加一个布尔位等于动契约；而「事件一个都没落到」这类
# 歧义在现有 Schema 里已经看得出来（focus/mute 都空），不必再要模型自己说。
#
# 三类的优先级不是并列的：事件空的这条是**死路**（改造前这里直接判不支持、回一句「请重新
# 描述」，用户照着改还是可能空），所以它排第一，并把「按这个场景的推荐配」放在候选第一条 ——
# 一次点选同时把事件和勿扰补齐，这才是文档说的「推荐修改」。场景/区域两问是补全，
# 不补也能跑（区域只做提示、场景不参与判定），所以排在后面。

ASK_EVENTS = "ask_events"
# 11-26 撤掉「ask_scene」这一问：场景不再当必要提示（判据与出处见 :func:`ambiguity_kind`）。
# 这一格的名字在这里留一句话，只为撤之前存过这条覆盖的部署 —— 编排台要当场报红，
# 而不是让那份没人读的文字静静留在库里。
ASK_REGION = "ask_region"
#: 说法同时挨上好几块时问的那一句：不是「你说的是哪儿」，是「你圈的那几块里是哪一块」
ASK_REGION_MULTI = "ask_region_multi"

#: 12-07 他拍的新的一问：「3-5 个人」「几个人聚集」这种**没给准数**的写法，
#: 以前按下限落一个阈值并说出来（11-26 那条「不拆、不新加一问」的口径）。
#: 现在改成追问一次：给候选阈值，也给手工输入那条说法。
ASK_COUNT = "ask_count"
#: 同一问的另一种说法：客户圈过块、但这句对不上任何一块时用的那一格（见 ask_question）
ASK_REGION_BLOCKS = "ask_region_blocks"
#: 这台设备**一块都没圈**、而客户这句说的位置落不成范围时的那一问（12-08 他拍的）：
#: 不替他自动认候选区域，改成问「按整张画面都算可以吗」。
#: 换轮那一问的短答词（只用来省一次调用，判不出照样往下走、由模型那格定 ——
#: 与「对话控制四类抢答」同一个口径，不动全局 :data:`CONFIRM_WORDS`：那些词在别的屏上
#: 指的是"确认保存"，混用会让别处一句话就存了规则）。
#: 宏视这句是要求：「只要确认进入下一轮的话都可以确认」（如：可以，能等）
NEXT_YES_WORDS = CONFIRM_WORDS | {"可以", "能", "可", "行", "嗯", "开始", "开始下一轮",
                                  "进入下一轮", "下一轮", "换个话题", "ok", "yes"}
NEXT_NO_WORDS = REJECT_WORDS | {"不用", "不需要", "不要", "先不用", "继续", "继续这条",
                                "这条还要", "no"}


def _short_yes(text, words) -> bool:
    """短答比对：只认 ≤8 字的整句（长句一律交回模型，别拿词表判语义）。"""
    body = re.sub(r"[\s。！!,，~、？?]+", "", str(text or "")).lower()
    return bool(body) and len(body) <= 8 and body in {
        re.sub(r"[\s。！!,，~、？?]+", "", w).lower() for w in words}


#: 「明确收尾这一条」的短答抢答（12-12 换轮确认）。
#: 与「确认 / 驳回 / 清场 / 撤格」四类同一个路数：**只用来省一次调用**，判不出照样交模型那一格
#: （`intent.end_topic`，外语句子和长说法都走那儿）—— 所以这张表没有否决权，也不是语义表。
#: 为什么需要抢答：上一屏挂着追问时，模型会把「换个话题」当成**对那一问的回答**去判，
#: `end_topic` 就空了（12-12 两轮端到端实测）。
_TOPIC_SWITCH = ("换个话题", "换话题", "换个话题吧", "下一个话题", "换个事聊",
                 "这条不弄了", "这个不弄了", "不弄这条", "先不弄这个", "这条算了",
                 "下一个重来", "重新设一条", "再设下一条", "下一个话题吧")


def topic_switch_said(text) -> bool:
    """整句就是一句收尾说法（允许带语气词/标点）才算。长句一律不抢，交模型判。"""
    body = re.sub(r"[\s吧呀呢啦啊。！,.，~、？?]+", "", str(text or "")).lower()
    return bool(body) and len(body) <= 10 and body in {
        re.sub(r"[\s吧呀呢啦啊。！,.，~、？?]+", "", w).lower() for w in _TOPIC_SWITCH}


def next_turn_yes(text) -> bool:
    return _short_yes(text, NEXT_YES_WORDS)


def next_turn_no(text) -> bool:
    return _short_yes(text, NEXT_NO_WORDS)


#: 12-12 宏视新加：客户明确收尾这一条时，先问一句「要开始下一轮吗」。
#: 不论上一轮那条确认过没有都要问 —— 不问就换轮，等于替他把说到一半的规则丢了。
ASK_NEXT_TURN = "ask_next_turn"
NEXT_TURN_YES = "开始下一轮"
NEXT_TURN_NO = "继续这条"
ASK_REGION_WHOLE = "ask_region_whole"
#: 生效日那一问（12-10 第 3 步）：候选 每天/工作日/周末，值域复用 :data:`DAY_ALIASES`，
#: 不在这一格另列一套星期几；表外说法（「每逢十五」）不在这排按钮里，交回自由文本。
ASK_DAYS = "ask_days"
DAY_ALL = "每天"
#: 勿扰那一问（第 4b-1 刀）：候选**只放这份配置里真有的勿扰项**，不从清单抓 ——
#: 上一版界面那格摆过「车辆出现」这种客户整句没提的东西（12-10 他原话：
#: 「车辆出现有语境有任何关系吗？没关系你为啥加上去，客户也没提到空着就好」）。
#: 「无」= 不设勿扰（空表），不是"全都提醒"。
ASK_MUTE = "ask_mute"
MUTE_NONE = "无"
#: 逐条确认里，**这一格客户已经说过**时排第一的那颗：点了就是"照我说的，别改"。
#: 12-11 他对着截图问的：「这种周末，后台的周六、周日没显示出来」——回显要看得见，
#: 而且第一颗不能是「每天」这种会把他说过的东西清掉的选项。
KEEP_AS_SPOKEN = "就这样"
#: 我方替客户起的写法（转写/按姿态推断来的那条）先要他点头，再问别的（12-09 他拍的）：
#: 「有人在门口踩点」以前直接挂上「门口出现人员」就去问几点到几点，对象这一格从没让他确认过
#: —— 说明只在 note 里念了一句，而他答完时段回来，那条猜测就已经是规则了。
#: 判据与候选都来自 :func:`guided_downgrade` 落的 ``approximate`` / ``offered`` 两格。
ASK_LABEL = "ask_label"
#: 那一问的第二条答案：他要去圈一块。选这条就**这一轮什么都不存**（见 steps.clarify_scope）。
GO_DRAW = "我先在画面上圈一块"
#: 点选里的「就这样、不用管」两条：它们是一次合法表态，不是「用户没答」
NO_REGION = "不区分区域（整个画面都管）"
#: 时段那一问唯一那颗按钮。12-09 UAT N-010 撤了另一颗写死的「晚上10点到早上8点」：
#: 客户从没提过夜间它也照样冒出来，那颗既不是从这句推的、也没有查表出处 —— 候选要么从原话来，
#: 要么让客户输。这条常量是「按钮文本 / 显示名对照 / 测线名单」三处唯一的那个出处。
TIME_ASK_ALL_DAY = "全天（每天24小时）"
#: 问句那一屏给的唯一候选：点了就取消这一轮，什么都不存。
NO_QUESTION = "先不设，我就问问"

#: 宏视 11-23 提的那类句子：「货架下面有人能看到吗」「全景里能看清脸吗」。它们在问能力，
#: 不是在设规则 —— 照今天的路子走会被抽成一条规则存下来（复述句会长成「已设置：货架下面
#: 有人能看到时提醒您」这种没人要的配置）。
_QUESTION_HINT = ("可以看到", "看得到", "看得见", "看不清",
                  "认得出", "认不出", "有多少", "几个", "怎么算",
                  "是什么", "什么意思")
# 「能不能 / 能否 / 可不可以」从上面那张表里摘出来（12-10 他这句「先把这类的问题处理掉」）。
# 裸挂着它，谁沾上都被判成问能力 —— 台上扫了 14 句，最伤的两条是
# 「能不能换成晚上九点以后」（在**设规则**）和「能不能不要夜里提醒」（在**设勿扰**），
# 客户拿到的却是一整段「画面里的人或车没被完全挡住就能认出来」。
# 判据改成邻近绑定：那句「能不能」后面紧跟着**画面观察动词**才算问能力
# （「能不能看到门口」是问，「能不能换成九点」不是）。同一条道理见 `_OPERATION_ASK_RE`。
_OBSERVE_VERBS = ("看到", "看清", "看得见", "看得到", "认出", "分清", "识别", "拍到", "显示")
_CAN_OBSERVE_RE = re.compile(
    r"(?:能不能|能否|可不可以|能不能|可否)[^，。；？?]{0,6}(?:" + "|".join(_OBSERVE_VERBS) + r")")
# 「是不是 / 有没有」也从表里摘出来（12-10 他对着「帮我判断这个人是不是小偷」问的：
# 「这种提示压根和这句没有半点关联」）。裸挂着它，问身份、问意图、问真假全被当成问视野，
# 客户拿到的是整段「画面里的人或车没被完全挡住就能认出来」。
# 与「能不能」同一道理改成**邻近绑定**：那两个词后面紧跟着**画面里看得见的状态**才算问能力
# （「门是不是开着」「货架下面是不是有人」是问；「是不是小偷」「是不是在偷懒」不是 ——
# 那两句话里说的事画面给不出依据，归"意图/身份判不了"那一族，由抽取那一路给联想替代）。
_IS_OR_NOT_RE = re.compile(
    r"(?:是不是|有没有)[^，。；？?]{0,6}(?:"
    + "|".join(_OBSERVE_VERBS + ("出现", "开着", "关着", "锁着", "有人", "有车")) + r")")
_QUESTION_TAIL = ("吗", "呢", "？", "?")
# 12-10：这几族**明显不是在设值守规则**（问天气、要笑话、查别的东西、要统计、改界面显示方式）。
# 以前中文尺子对它们一个字都不认 → 每一句都要先花一次模型调用才知道"这不是设规则"，
# 实测那 7 句在机器忙的时候直接等到 120 秒超时回 running（客户看到的是"卡住了"）。
# 名单保守：只收**不会出现在规则需求里**的说法，「有人进店里怎么样」这种带对象的仍交给模型判。
_NON_CONFIG_HINT = ("天气", "笑话", "帮我查", "查一下别的", "查个别", "讲故事", "唱个歌",
                    "统计一下", "汇总一下", "一共报了", "一共来了", "报了几次", "来几次",
                    "切到四画面", "切到九画面", "切到单画面", "换个显示方式", "显示方式",
                    "全屏", "退出全屏", "放大一点", "声音开大")
#: 一句里出现这些词就说明用户是要设规则，不是在问能力（「能看到就提醒我」是祈使句）。
_ACTION_HINT = ("提醒", "通知", "告警", "报警", "告诉我", "叫我", "推送", "设置", "设个",
                "盯着", "别吵", "屏蔽", "不用报", "不要报", "不算", "忽略", "别推")


def said_nothing(text: str) -> bool:
    """整句除了标点/空白/数字之外什么都没有（「1234567890」「？？？/。。。」）。

    这种句子没什么可抽取的，当场问一句就行 —— 以前要送进模型，等它回「这不是一个事件」，
    白花一次调用（DEV N-043/N-045 两行期望的就是这一问）。
    """
    # 判据是「这句有没有**任何文字的字母**」，不是「有没有汉字或英文字母」：
    # 「нет людей」「никого」这种整句西里尔文的句子以前被当成空输入当场挡下（俄语屏永远
    # 进不了抽取那一步）。数字/标点仍算没说 —— 「4个」是有内容的回答（数量那一问的答案），
    # 不能当空输入拦掉
    body = str(text or "").strip()
    return bool(body) and not any(ch.isalpha() for ch in body)


def non_config_said(text: str) -> str:
    """这句是不是在说**别的业务或界面操作**（天气、笑话、查别的东西、统计、切画面）。

    命中回那一个词，没命中回空串。它与问能力（「看不看得到」）分两档：
    那一档答"看得到/看不到"，这一档只能直说"这句不是在这台设备上设规则"。
    """
    body = str(text or "")
    for word in _NON_CONFIG_HINT:
        if word in body:
            return word
    return ""


#: 「能不能 + 我方操作」那一族（12-10 他照出来的：「能不能发张图片圈出来这块」被回了一整段
#: 「看不看得到」的能力说明，与客户问的事**毫无关系**）。
#: 裸「能不能」谁沾上都算问能力，是这把尺子的老毛病 —— 判据要看那个线索**管的是谁**：
#: 「能不能看到门口」管的是画面；「能不能发张图 / 帮我圈一块」管的是我方做一个操作，
#: 而那两个操作界面上真能做得（上传抓图 + 按住拉框），所以答案是「能，这么做」，不是能力科普。
_OPERATION_ASK_RE = re.compile(
    # 「能不能」那一族只是客气话，直接说「怎么把这块圈出来」「如何重新圈一个区域」问的是
    # 同一件事（12-10 他这句「先把这类的问题处理掉」：这类句子还剩 怎么/如何 那一族没接住，
    # 屏上回的是「这句不是在这台设备上设规则」——既没答做法，也没告诉他下一步）。
    # 动词与名词仍要**挨着**：光有「怎么」加「画面」不算，「怎么画面里没人提醒我」是设规则。
    r"(?:能不能|能否|可不可以|可以帮我|能不能帮忙|帮忙|怎样|怎么|如何|咋)[^，。？?]{0,6}"
    r"(?:发|给|传|上传|圈|画|标|框|截|存|导出|提供)[^，。？?]{0,8}"
    r"(?:图|图片|张|画面|块|区域|框|范围)"
    # 「怎么把这块圈出来」这种**宾语在前**的语序：动词后面什么都不剩，上面那半条接不住
    r"|(?:怎样|怎么|如何|咋|能不能|能否|可不可以)[^，。？?]{0,6}"
    r"(?:这块|那块|这张图|那张图|那个区域|这块区域)[^，。？?]{0,4}(?:圈|画|框|标|截)")
# 方向朝客户那一侧的「把图发我看看」：图是他们的摄像头推过来的，我方只收不发。
# 与上面那条分开钉，因为答案不一样 —— 上面那条界面上真做得动（能，这么做），
# 这一条做不到，只能给出「在哪看」和「按哪张设」两条出路。
# 「发我」不能裸认：「有人出现就发我」是设规则那句里的「提醒我」，不是要图。
_SEND_TO_ME_RE = re.compile(
    r"(?:把)?那?张?(?:图|图片|画面|截图)[^，。？?]{0,4}(?:发|给|传)[^，。？?]{0,3}(?:我|看看)"
    r"|(?:发|截|给)[^，。？?]{0,2}(?:张图|个图|截图)[^，。？?]{0,3}(?:给我|我看看|看看)")


def operation_ask_said(text: str) -> bool:
    """这句是在要我方做一个操作（发图、圈一块），不是在问画面能力、也不是在设值守规则。"""
    body = str(text or "")
    return bool(_OPERATION_ASK_RE.search(body)) and not send_to_me_said(body)


def send_to_me_said(text: str) -> bool:
    """这句是要我方**把画面发给他**（发我看看、截个图给我）。

    和 :func:`operation_ask_said` 相反的一条：那条问的操作界面上做得动，这一条做不到 ——
    画面是他们的摄像头推过来的，这一侧只进不出。判据见 :data:`_SEND_TO_ME_RE`。
    """
    return bool(_SEND_TO_ME_RE.search(str(text or "")))


def _zh_capability_clue(text: str) -> bool | None:
    """中文这把尺子对这句话有没有说法：``True`` 问句 / ``False`` 明确是设规则 / ``None`` 没线索。

    三态是必需的：只有「是/否」两态时，外语句子（尺子一个字都没命中）会和「带『提醒』的祈使句」
    落进同一个 False，那模型那一格就再也插不进来 —— 要么中文口径被翻掉（「能看到就提醒我，行吗？」
    本来是设规则），要么外语问句永远判不出。
    """
    s = str(text or "").strip()
    if not s:
        return None
    if any(w in s for w in _ACTION_HINT):
        return False
    if any(w in s for w in _NON_CONFIG_HINT):
        return True
    # 要我方做操作的（发张图、圈一块）先摘出去：它不是问能力，回能力说明就是答非所问
    if operation_ask_said(s):
        return None
    if s.endswith(_QUESTION_TAIL) or any(w in s for w in _QUESTION_HINT) \
            or _CAN_OBSERVE_RE.search(s) or _IS_OR_NOT_RE.search(s):
        return True
    return None


def is_capability_question(text: str) -> bool:
    """这句是在问「看不看得到 / 认不认得出」，还是在设规则。

    判据只看句子本身，不打模型 —— 问句走模型就要先花一次调用才知道它是问句，而这类句子
    我们根本不打算存成规则。带「提醒/通知/别吵」这一类的祈使句一律按设规则处理，哪怕句尾
    带问号（「能看到就提醒我，行吗？」这种写法今天也照样存下来）。
    外语句子这里是 ``False``（没线索），那条路交给 :func:`capability_ask`。
    """
    return _zh_capability_clue(text) is True


# ---------------------------------------------------------------------------
# 模型给的判定信号（12-03）：外语会话里中文线索命不中，改由模型按**意思**判
# ---------------------------------------------------------------------------
#
# 上面那批 ``_QUESTION_HINT`` / ``_NEGATED_BEFORE`` / ``TIME_ALIASES`` / ``_COUNT_HINT_RE`` /
# ``_FRAME_ORDER_RE`` / ``CAVEAT_EVENTS`` 都是**中文关键词**尺子：中文句子量得准，
# 「no alerts between 9 and 18」「after closing」「how many cars came today」一律量不出来，
# 于是那些兜底（时段取反、代称默认窗、按可见个数判、格序说明、推断类降预期）在外语屏上
# 一声不响地不触发。这一层把判据交给模型（提示词第 9 条那七格），**代码只核形状**：
# 值不在值域里、代称不在表里、推断标签没出现在草稿里 —— 一律当模型没给，回落中文尺子。
# 回落这一手不是保险丝而是必需：意图正文是编排台上可整份覆盖的，业务把第 9 条删掉时
# 那几格就永远不会出现，那时行为必须退回今天这套，而不是变成「什么都判不出」。

#: 六格的值域与形状（提示词第 9 条那一组）。核形状的函数与测线都从这一处读。
# ``other`` 是 12-10 从 ``ask`` 里分出来的一档（UAT 第 23 行②）：问能力（看不看得到）
# 与问别的业务（天气、这个月报了几次）是两类，答的话不一样 —— 合成一档就只能一句通用话
# ``identify`` 也是 12-10 从 ``ask`` 里分出来的：「是货车还是叉车」这种在问**画面里那个是什么**。
# 它和问能力不一样 —— 对象客户说得出来，所以不该回一段"我们看不看得到"，该给可点的写法。
_SIGNAL_WORDS = {"intent_kind": ("set", "ask", "identify", "other", "reset"),
                 "time_scope": ("include", "exclude")}


def _word_signal(ext: dict | None, key: str) -> str:
    """模型给的是「值域里的一个词」才算数，别的（漏答、编一个词、给成对象）都当没给。"""
    raw = (ext or {}).get(key)
    if not isinstance(raw, str):
        return ""
    val = raw.strip().lower()
    return val if val in _SIGNAL_WORDS[key] else ""


def _bool_signal(ext: dict | None, key: str) -> bool | None:
    raw = (ext or {}).get(key)
    return raw if isinstance(raw, bool) else None


def capability_other(ext: dict | None, text: str = "") -> bool:
    """这句问的是**别的业务**（不是设值守规则、也不是问我们看不看得到）。

    UAT 第 23 行②要的就是这一刀：两类都归「只回答、不保存」，但屏上那句话不一样 ——
    问能力要答"看得到/看不到"，问别的业务要直接说"这句不是在这台设备上设规则"。
    中文尺子只认得出问能力那一路，所以这一档由模型判（第 9 条 ``intent_kind=other"``）。
    """
    return _word_signal(ext, "intent_kind") == "other"


def capability_ask(ext: dict | None, text: str) -> bool:
    """这句是在问能力、还是在设规则。

    顺序是有讲究的：中文尺子**有说法**时以它为准（命中问句 = 只答不存；带「提醒/通知」
    的祈使句 = 明确不是问句），它一个字都没命中时才吃模型那一格 —— 外语句子正是这一类。
    12-10 起这一判**不再决定屏上回哪句**：问句也要走抽取那一趟，好让模型把
    「现在就能设」的说法从他话里的对象与地点取出来当候选（引导那句的出处见
    ``UI_TEXTS.capability_guide``），存不存仍由这一判说了算。
    """
    clue = _zh_capability_clue(text)
    if clue is not None:
        return clue
    return _word_signal(ext, "intent_kind") in ("ask", "identify", "other")


def identify_ask(ext: dict | None) -> bool:
    """模型判出这句在问「画面里那个是什么」（对象说得出，行为没说）。"""
    return _word_signal(ext, "intent_kind") == "identify"


#: 「放弃这一次对话」的说法。这一类以前会被送去抽取，回来是「'重新配置'不是具体画面事件」
#: 那句不支持（12-04 客户照出来的）——客户想清场，我们却跟他辩这是不是个事件。
#: 名单保守：只收明确指「这一次对话」的说法，「算了」不收（那是确认屏的驳回词，见 REJECT_WORDS）。
_RESET_WORDS = ("重新配置", "重新开始", "重新设", "重新填", "重新来", "重新弄", "重来",
                "从头开", "从头来", "忘掉刚才", "清空刚才", "取消刚才", "刚才的不算",
                "刚才那些不算", "不弄了", "不设置了", "先不弄", "不要设置了")
#: 同句里出现这些词，说明他其实在**说一条新规则**（「重新配置一下，晚上有人提醒我」），
#: 那不是清场，别把后半句的需求丢了。
_RESET_BLOCKERS = ("提醒", "通知", "告警", "推送", "报我", "盯着", "别吵", "屏蔽", "叫我")


def _zh_reset_clue(text: str) -> bool | None:
    """中文尺子对「这句是不是要放弃这次对话」有没有说法：True / False / None（没线索）。

    三态与 :func:`_zh_capability_clue` 同一个理由：只有两态时外语句子会和「带提醒的新需求」
    落进同一个 False，模型那一格就插不进来。
    """
    s = str(text or "").strip()
    if not s:
        return None
    if any(w in s for w in _RESET_BLOCKERS):
        return False
    if any(w in s for w in _RESET_WORDS):
        return True
    return None


def reset_requested(ext: dict | None, text: str) -> bool:
    """这句是要放弃这一次对话、重新开始。

    中文线索命中就走**零调用**快路径（客户嫌「说话还得等模型反应」，这条本来就不需要模型）；
    尺子没说法时才吃模型那一格（"let's start over" / 「やり直そう」）。
    """
    clue = _zh_reset_clue(text)
    if clue is not None:
        return clue
    return _word_signal(ext, "intent_kind") == "reset"


#: 正则兜底命中次数（12-13 A）：判据已经交给模型那一格之后，词表只在模型没答时补位。
#: 这个数要能被读出来 —— 不然"悄悄退回词表"和"模型答上了"在报表上是同一个值。
LEGACY_FALLBACKS: dict[str, int] = {}


def legacy_fallback(name: str) -> None:
    LEGACY_FALLBACKS[name] = LEGACY_FALLBACKS.get(name, 0) + 1


def legacy_snapshot() -> dict:
    return dict(LEGACY_FALLBACKS)


def count_requested(ext: dict | None, text: str) -> bool:
    """这句要的是「一个数」而不是「一个阈值」（跨帧累计那一类，出路话术跟着换）。

    12-13 A：先读模型那一格 `asks_count`；只有它没答，才让 `_COUNT_ASK_RE` 补位并记账。
    """
    model = _bool_signal(ext, "asks_count")
    if model is not None:
        return model
    if mentions_count_request(text):
        legacy_fallback("asks_count")
        return True
    return False


def time_excluded(ext: dict | None, text: str) -> bool:
    """用户给的这段（若有）是「不要提醒」的窗口，不是「要提醒」的窗口。

    中文那把尺子先判：:func:`negated_window` 认得「除了…其他」「…以外」并能区分多段那种
    判不准的情况；认不出（外语句子）才吃模型那一格。**取反的算术始终在代码这边** ——
    模型只说方向，钟点不许它自己换。
    """
    if negated_window(text)[0]:
        return True
    return _word_signal(ext, "time_scope") == "exclude"


#: 改变时间方向的修饰语：「快打烊」「临近打烊」「还没打烊」「打烊前」跟表里的「打烊后」
#: **不是同一个时间段**。12-08 他定的口径：这种情况宁可让客户输入时间，也别替他定义一个出来。
#: 判据挂在**客户原话**上、且必须紧贴那个代称词根 —— 模型会把「快打烊」归一成「打烊后」，
#: 那个"快"字在归一结果里已经没了，只看模型的词就会硬套（台上实测：回的是 22:00~次日08:00）。
#: 长的排前面：「快要打烊」要按「快要」认，别只咬下一个「快」字少说一个字。
_ALIAS_QUALIFIERS = ("快要", "就要", "将要", "还没", "尚未", "之前", "以前", "临近", "接近",
                     "马上", "准备", "快", "没", "未", "前")


def hedged_alias(text: str, word: str) -> str:
    """客户这句里的代称若被修饰语改了方向，回**他自己那个说法**（如「快打烊」「打烊前」），否则回空。

    回说法而不是只回修饰语：这一格既当开关（拦住套默认值），也要原样进追问那句里，
    让客户看出我方是**不敢替他定时间**才问的，不是没听懂他说的那两个字。

    表里那个说法**整词就在句里**时不算修饰：「开门前有人到店」里那个「前」是「开门前」
    自己的尾巴，不是叠在它上面的修饰词（12-09 回扫 30 天真句子照出来的误判，误判会把
    宏视清单里「不需追问」那一行改成多问一轮）。
    """
    s = str(text or "")
    w = str(word or "")
    if w and w in s:
        return ""                      # 整词就是表里那条说法，客户没加修饰
    root = re.sub(r"(后|以后|之前|前|时间|的时候|时)$", "", w)
    if not root or root not in s:
        return ""
    i = s.find(root)
    before, after = s[:i], s[i + len(root):]
    for q in _ALIAS_QUALIFIERS:
        if before.endswith(q):
            return q + root
        if after.startswith(q) and (root + q) != w:
            return root + q
    return ""


# === 五格逐条确认（12-10 基线定的 B 口径）=================================
# 基线读数（`devtools/slot_baseline.py`，96 句）：客户原话提到 事件 73% / 时间 26% /
# 区域 18% / 生效日 9% / 勿扰 9%，而今天平均 1.92 屏/句。
# 若五格无差别各占一屏 → 固定 5 屏，91% 的句子要多看三屏**纯回显默认值**。
# 所以 B 口径：**这句提过、或我方替客户填了非默认值的那一格才占屏**。
SLOT_ORDER = ("events", "time", "days", "area", "mute")
SLOT_NAMES = {"events": "重点关注事件", "time": "监控时间", "days": "生效日",
              "area": "检测区域", "mute": "勿扰事件"}
_SLOT_SAID = {
    "events": re.compile(r"人|车|狗|猫|包裹|消防|电动车|访客|孩子|工人|人员|车辆"),
    "time": re.compile(r"\d+\s*[:：点]\s*\d*|上午|下午|晚上|早上|凌晨|夜里|半夜|全天|打烊|"
                       r"上班|下班|白天|傍晚|随时|任何时间"),
    "days": re.compile(r"工作日|周末|周[一二三四五六日天]|星期|节假日|每月|每逢"),
    "area": re.compile(r"门口|院子|走道|车库|店前|路边|室内|室外|走廊|电梯|仓库|货架|区域|"
                       r"这块|那片"),
    "mute": re.compile(r"不要提醒|别吵|勿扰|不用管|屏蔽|别报|不用通知"),
}


def slot_said(text: str, slot: str) -> bool:
    """客户这句自己有没有提到那一格（判据只看原话，不看模型抽出了什么）。"""
    rx = _SLOT_SAID.get(slot)
    return bool(rx.search(str(text or ""))) if rx else False


def slot_filled(draft: dict | None, slot: str) -> bool:
    """那一格里有**非默认值**（我方填的或客户说的）：默认值不算填过。"""
    d = draft or {}
    if slot == "events":
        return bool(rule_labels(d.get("focus_events") or []))
    if slot == "time":
        return bool(windows_of(d))
    if slot == "days":
        return bool(d.get("days") or [])
    if slot == "area":
        # `rule_regions` 回的是**字典**（恒真），要的是里面那两份块名
        regs = rule_regions(d) or {}
        bound = [b for key in ("focus_events", "mute_events")
                 for b in (regs.get(key) or [])]
        return bool(d.get("region") or any(bound) or d.get("regions"))
    if slot == "mute":
        return bool(rule_labels(d.get("mute_events") or []) or d.get("mute_abstract"))
    return False


#: 某一格已经逐条确认过的记号（内部键，不外发）：游标靠它决定下一格问谁
SLOT_CONFIRMED = "slot_ok"


def intent_v2_on(tenant_id: str | None = None) -> bool:
    """这一家开没开意图判定新链路（``ALARM_INTENT_V2``，默认关）。

    单独收在一处：S1 只算不用，S3 才拿它切行为 —— 两处都读同一个口子，
    免得出现「算了一半、判了一半」那种半截链路。
    """
    try:
        from common import settings
        return bool(settings.get_bool("ALARM_INTENT_V2", tenant_id))
    except Exception:      # noqa: BLE001  设置层没起来（单测里常见）→ 按默认关走
        return False


def slot_flow_on(tenant_id: str | None = None) -> bool:
    """这一家开没开逐条确认（`ALARM_SLOT_FLOW`，默认关）。

    单独收在一处：`clarify_scope` / `clarify_time` 两边都要读它，两处各读一次
    迟早出现"一格开了另一格没开"那种半截流程。
    """
    try:
        from common import settings
        return bool(settings.get_bool("ALARM_SLOT_FLOW", tenant_id))
    except Exception:      # 设置层没起来（单测里常见）→ 按默认关走，别把整条链拖坏
        return False


def next_slot(draft: dict | None, text: str,
              can_ask: tuple[str, ...] | None = None) -> str:
    """B 口径下**下一个要确认的格子**；都确认完了回空串（→ 进确认屏）。

    顺序固定 事件→时间→生效日→区域→勿扰，只在这句提过、或我方填了非默认值时占屏
    （判据见 :func:`slots_to_confirm`）。已确认的格子记在 ``draft["slot_ok"]`` 里，
    那是内部键 —— 对客报文里不该出现我方自己的进度记号。

    ``can_ask`` 是**这一步能问的格子**：`clarify_scope` 只接了 生效日/勿扰 两格时传
    ``("days", "mute")``，就会跳过 events/area/time 继续往下走，不会卡死。
    不给（None）= 不筛，按完整顺序回。
    """
    d = draft or {}
    done = {str(x) for x in (d.get(SLOT_CONFIRMED) or [])}
    for slot in slots_to_confirm(d, text):
        if slot in done:
            continue
        # 白名单：这一步问不了的格子**跳过去问后面的**，不能停在那儿。
        # 上一版只接了 days/mute，游标卡在 events 上 → 后面所有格永远轮不到
        # （实测两句都只出 1 屏，且 slot_ok 一直是空）。
        if can_ask is not None and slot not in can_ask:
            continue
        return slot
    return ""


def slot_answered(draft: dict | None, slot: str) -> dict:
    """把某一格标成"已确认"，回新草稿（不改原对象，跟其他 merge 那套一致）。"""
    d = dict(draft or {})
    done = [str(x) for x in (d.get(SLOT_CONFIRMED) or [])]
    if slot and slot not in done:
        done.append(slot)
    d[SLOT_CONFIRMED] = done
    return d


def slot_of_question(options: list, draft: dict | None, text: str) -> str:
    """这一问属于哪一格（对客 `clarify.slot`）：按候选的形状认，不按问句文字认。

    问句会被话术改，候选才是落草稿的那把键（同 H5 那一格 `slotKind` 的判据）。
    认不出来回空串 —— 那一屏就不标进度，不硬猜。
    """
    opts = [str(x or "").strip() for x in (options or [])]
    if DAY_ALL in opts or "工作日" in opts or "周末" in opts:
        return "days"
    if MUTE_NONE in opts or set(opts) <= set(rule_labels((draft or {}).get("mute_events") or [])):
        return "mute"
    if TIME_ASK_ALL_DAY in opts:
        return "time"
    if NO_REGION in opts or GO_DRAW in opts:
        return "area"
    if set(opts) & set(rule_labels((draft or {}).get("focus_events") or [])) or opts:
        return "events"
    return ""


#: 四类「有没有跟客户确认过」的键。判据只有一条：
#: **只有客户在那一格上做过动作（点了值、点了「就这样」、或提交过这一格）才置位**。
#: 我方解析出的值、代称展开的窗、降级换的写法、默认填的整张图 —— 全都不算确认。
#: 12-11 他这句把口径钉死：「你直接把所有默认都打上了，那每次差不多就是最终屏，那有啥意义？」
#: 所以现成的 `time_said` / `label_ok` / `region_whole_ok` **不能拿来当确认用**：
#: 它们表示的是「这句提到了」或「我方为少问一轮打的标记」，语义完全不同。
CONFIRMED = "confirmed"
CONFIRM_KINDS = ("object", "when", "area", "mute")


def mark_confirmed(draft: dict | None, kind: str) -> dict:
    """客户对某一格做过动作 → 记为已确认。非四类之一的值直接忽略。"""
    d = dict(draft or {})
    got = [str(x) for x in (d.get(CONFIRMED) or [])]
    if kind in CONFIRM_KINDS and kind not in got:
        got.append(kind)
    d[CONFIRMED] = got
    return d


#: 每一类对应现成的哪一问（复用追问那套文案与候选，不另造一份）
SLOT_QUESTION = {"object": ASK_EVENTS, "when": "ask_time",
                 "area": ASK_REGION, "mute": ASK_MUTE}
#: 反着一张：游标那一问（`ask_*`）属于哪一类。问句会被话术改，类别只能由这一张表认
CLASS_OF_QUESTION = {v: k for k, v in SLOT_QUESTION.items()}


#: 类别 → 判「这一格里有没有非默认值」用的那一格（`slot_filled` 的键）
SLOT_FILLED_KEYS = {"object": ("events",), "when": ("time", "days"),
                    "area": ("area",), "mute": ("mute",)}


def kept_own_state_word(text: str, label: str) -> bool:
    """落下来的写法**只由客户那句原话里的字、按原序拼得出来**（可跳过夹在中间的填充词）→ 不算「降级」。

    判据只比**客户自己那几个字**（去空格后做子序列匹配），不建状态词表、不看动词表 —— 与「把过程
    换成看得见的那条」那一路同向：那条之所以要说破「一张画面看不出来」，是因为我方**替客户换了一个
    他没写过的字**（摔倒→倒、被拿走→不在，都是原话里没有的新字）。若客户已经把那个看得见的样子说出来
    了（「货物倒塌」里就有「货物倒塌」；「消防栓被东西挡住」按原序也能拼出「消防栓被挡住」，中间那个
    「东西」是填充），照他的字落就不是降级，硬念「这是个过程，一张画面看不出来」等于自相矛盾。

    刻意用**子序列**而非连续子串：客户常在「被」和状态词中间塞「东西 / 用木板」这类填充词，连续比会漏；
    放宽到乱序又会误摘真降级那条 —— 真降级带的是原话没有的新字（不在 / 倒地 / 停止运转），子序列照样接不住。
    """
    body = re.sub(r"\s+", "", str(text or ""))
    one = re.sub(r"\s+", "", str(label or ""))
    if not one:
        return False
    it = iter(body)
    return all(ch in it for ch in one)


#: S1 轴：配置侧所有话术/候选/降级按 ``(对象类型, 可观测方式)`` 取键，不再按中文词命中。
#: 对象类型由**模型已经答的** ``intent.subject_base``（人/车/宠/包裹/车牌/火焰/烟雾，甲方画框在用）
#: 派生，不新增一格、不建词表。认不出（空/「无」）→ ``unknown``，调用方回退旧词表（S4 收口）。
INTENT_SUBJECT_KINDS = ("person", "vehicle", "animal", "object", "scene", "unknown")
_SUBJECT_KIND_BY_BASE = {
    "人": "person",
    "车": "vehicle", "车牌": "vehicle",
    "宠": "animal",
    "包裹": "object",
    "火焰": "scene", "烟雾": "scene",
}
#: 可观测方式：direct=这一帧就看得见（开合状态、照客户原词、物品/环境/车的在场状态）；
#: inferred=靠外形/姿态推（人、动物）；process=要靠前后两帧才看得出那"一下"（只有它能挂"看不出来"）。
INTENT_OBSERVABILITY = ("direct", "inferred", "process", "unknown")


def subject_kind(intent: dict | None) -> str:
    """对象类型（person/vehicle/animal/object/scene/unknown），从模型答的 ``subject_base`` 派生。"""
    return _SUBJECT_KIND_BY_BASE.get(str((intent or {}).get("subject_base") or "").strip(), "unknown")


def observability(intent: dict | None, text: str = "", landed: str = "", clue: str = "") -> str:
    """这一格盯的事属 direct / inferred / process 哪一档 —— 降级那句能不能挂的唯一依据（R-10）。

    只吃模型已给的语义格（subject_base/openable/direction）＋客户原话本身，不查状态词表：
    openable → direct（开合是这一帧的状态）；照客户原词落（:func:`kept_own_state_word`）→ direct；
    物品/环境/车 且 present/count → direct；absent/changed 且上面都不成立 → process（我方派生出新字）；
    人 且 present/changed → inferred（按外形姿态推）。
    """
    it = intent or {}
    kind = subject_kind(it)
    direction = str(it.get("direction") or "")
    cap = capability_of(direction)
    if it.get("openable"):
        return "direct"
    if landed and kept_own_state_word(text, landed):
        return "direct"
    # 方向是否"要两帧"由 CAPABILITY 表说了算（adjacent 有落法=absent/changed 那一族），不在这里写死方向名单
    if adjacent_fallback(direction):
        return "process"
    if cap.get("ready"):                     # present/count 那一族：这一帧看得见
        return "inferred" if kind == "person" else "direct"
    return "unknown"


#: ``(对象类型, 可观测方式) → 该用的话术模板 id``（空串=不挂那句）。S1 建表、只钉"归属"，
#: 句子正文仍在 UI_TEXTS；S2 把确认/降级话术全量按此取键。降级那句「是个过程，看不出来」只许配 process。
NOTE_KINDS: dict[tuple[str, str], str] = {
    ("person", "process"): "change_downgrade",
    ("animal", "process"): "change_downgrade",
    ("object", "process"): "change_downgrade",
    ("vehicle", "process"): "change_downgrade",
    ("scene", "process"): "change_downgrade",
    ("person", "inferred"): "event_caveat",
    ("animal", "inferred"): "event_caveat",
    ("object", "direct"): "",
    ("vehicle", "direct"): "",
    ("scene", "direct"): "",
    ("person", "direct"): "",
    # kind 认不出（subject_base 空/无）时仍按 observability 取键，别让整表对未知对象失效
    ("unknown", "process"): "change_downgrade",
    ("unknown", "inferred"): "event_caveat",
    ("unknown", "direct"): "",
}


def note_template_id(intent: dict | None, text: str = "", landed: str = "", clue: str = "") -> str:
    """按 ``(subject_kind, observability)`` 取降级/提示该用的模板 id（空=不挂）。"""
    return NOTE_KINDS.get((subject_kind(intent), observability(intent, text, landed, clue)), "")


def change_downgrade_note(draft: dict | None, lang: str = "cn") -> str:
    """变化类被降级成"看得见的那条"时要说破的那一句。

    判据只有一条：草稿里记着这句命中过变化词（``change_said``），且确实存下了一条写法。
    没降级（或被拒）时回空串 —— 那种情况由原来那两句管，不重复说。
    """
    d = draft or {}
    word = str(d.get("change_said") or "")
    if not word:
        return ""
    kept = rule_labels(d.get("focus_events") or [])
    if not kept:
        return ""
    subject = next((w for w in kept if w != word), kept[0])
    return ui_text("change_downgrade", lang, word=word, keep=subject,
                   subject=subject.replace("出现", "").replace("进入", "进来") or subject)


def motion_appearance_note(draft: dict | None, lang: str = "cn") -> str:
    """单帧可见的运动词被落成出现类事件时说破的那句**轻说明**（12-13 light 档）。

    判据三条全中才挂：① 这句命中 ``_MOTION_APPEARANCE_WORDS`` 那族（``motion_said`` 记着词）；
    ② 确实落成了一条出现/进入类写法；③ **没走两帧那条降级**（``change_said`` 空）——
    走过/跑过/穿过那种仍由 :func:`change_downgrade_note` 管，这一句不抢，免得同一屏两套说法。
    与 change_downgrade 差在**不提「两帧」**（飞机/车辆单帧就看得见），只说「按哪条设 + 出现就提醒」。
    """
    d = draft or {}
    if not str(d.get("motion_said") or "") or str(d.get("change_said") or ""):
        return ""
    landed = next((w for w in rule_labels(d.get("focus_events") or [])
                   if "出现" in w or "进入" in w), "")
    if not landed:
        return ""
    subject = (landed.replace("出现", "").replace("进入", "") or landed)
    return ui_text("motion_appearance", lang, keep=landed, subject=subject)


def _focus_label_text(one: Any) -> str:
    """规则条目 → 「写法（至少 5 个）」；没带阈值就只念写法。

    12-14 他这句「至少3个值你没有出现，在重点关注事件那里」：✓ 回执与确认气泡以前走
    ``rule_labels`` 把 count 剥了 —— 聚集那类后端本来就挂着默认阈值（crowd_min），
    念的时候得带上，客户才知道"几个算命中"定的是几。"""
    if isinstance(one, dict):
        lab = str(one.get("label") or "").strip()
        c = one.get("count") or {}
        try:
            need = int(c.get("need") or 0)
        except (TypeError, ValueError):
            need = 0
        if lab and need:
            return f"{lab}（{c.get('mode') or '至少'} {need} 个）"
        return lab
    return str(one or "").strip()


def focus_labels_with_counts(d: dict | None) -> list[str]:
    """关注写法列表，**没自带阈值的补念生效中的默认数**（同一把 :func:`count_slot` 尺子，
    判据是草稿里的 said_text）。12-14 他这两句「有数量的时候要显示数量」「到最后一屏数值
    又丢了」：✓ 回执、末屏复述、确认式问句以前各剥各的数，现在都从这一处念。"""
    dd = d or {}
    cs: dict | None = None
    out: list[str] = []
    for x in (dd.get("focus_events") or []):
        lab = str((x or {}).get("label") if isinstance(x, dict) else x or "").strip()
        if not lab:
            continue
        if (isinstance(x, dict) and (x.get("count") or {})) or "（" in lab:
            out.append(_focus_label_text(x))
            continue
        if cs is None:
            cs = count_slot(dd, str(dd.get("said_text") or ""))
        labs = {str(v) for v in ((cs or {}).get("labels") or [])}
        if cs and cs.get("need") and lab in labs:
            out.append(f"{lab}（{cs.get('mode') or '至少'} {cs['need']} 个）")
        else:
            out.append(lab)
    return out


def slot_value_text(draft: dict | None, kind: str, lang: str = "cn") -> str:
    """这一格里现在是什么（确认式那句要念的那两个字）。空 → 回空串，调用方退回问句。"""
    d = draft or {}
    if kind == "object":
        return "、".join(focus_labels_with_counts(d))
    if kind == "when":
        # 频次 + 时段（12-11 他这句：「那段该改成频次，每天，每周，加时间段」）：
        # 念法与那一屏组件同序 —— 先哪几天，再几点到几点；没值就是默认那两种
        win = str(windows_text(windows_of(d), lang) or "").strip().strip("，,") or "全天"
        days = str(days_part(d.get("days"), lang) or "").strip().strip("，,")
        days = days.replace("生效日：", "") or "每天"
        return f"{days} · {win}"
    if kind == "area":
        regs = rule_regions(d) or {}
        blocks = list(dict.fromkeys(
            b for key in ("focus_events", "mute_events") for b in (regs.get(key) or [])))
        return "、".join(blocks or [str(x or "").strip() for x in (d.get("region"),) if x])
    if kind == "mute":
        labels = "、".join(rule_labels(d.get("mute_events") or []))
        return labels or (ui_text("mute_abstract", lang) if d.get("mute_abstract") else "")
    return ""


def _assoc_choices(draft: dict | None) -> list[str]:
    """模型按客户那句联想出来的那几条写法（``slot_choices``）；没有就回空表。"""
    return [str(x or "").strip() for x in ((draft or {}).get("slot_choices") or [])
            if str(x or "").strip()]


def _time_said_in_words(text: str) -> bool:
    """这句**原话**里有没有指着一段时间（「工作日早上」「晚上10点后」「打烊前」）。

    读的是现成那三样：:func:`time_pointing` 那一把形状、``TIME_ALIASES`` 的代称、
    ``DAY_ALIASES`` 的日子 —— 不另立词表。
    """
    said = re.sub(r"\s+", "", str(text or ""))
    if not said:
        return False
    if time_pointing(said):
        return True
    if any(str(a.get("word")) in said for a in TIME_ALIASES if a.get("word")):
        return True
    return any(day in said for day in DAY_ALIASES)


def _only_when_or_area_said(draft: dict | None, text: str = "") -> bool:
    """这句是不是**只说了时段、对象还空着**（位置那一半不算这一档，见下面第二条）。

    那一屏要的是给一条默认再征询一句，不是把常见清单从头问一遍（判据与出处见
    :data:`UI_TEXTS` 里的 ``ask_object_default``）。

    两条边界都是 12-12 测线当场照出来的：
    - **挂原话，不挂草稿值**：``time_said`` 的意思是"这句抽出了时段"，替身把 ``time_range``
      填上它就成立 —— 拿它判会把「帮我看着点店里」那种也吞进这一档（610 条里红的那两条）；
    - **指了一处不叠这一档**：那一句本来就有「按整张画面都算吗，还是先圈一块」那一问，
      再挂一条默认就成了同一屏两套往下走的东西。
    """
    d = draft or {}
    if rule_labels(d.get("focus_events")) or rule_labels(d.get("mute_events")):
        return False
    return _time_said_in_words(text or d.get("said_text") or "")


def _object_default(draft: dict | None, text: str = "") -> list[str]:
    """「只缺对象」那一屏要不要给一条默认 —— 判据收在这一处，三个调用点共用。

    两个条件都得成立：时段/位置客户说了（:func:`_only_when_or_area_said`），
    **且模型对这句有联想**（`slot_choices`，来自段2 的 `nearest` 过了 :func:`slot_candidates`）。
    没联想就回空表：调用方落到那句「说一下要盯什么」+ 常见清单，让他点着补，
    而不是我方凭空兜一条对象。

    12-14 把这条从三处合成一处：原来 `slot_prompt` / `ask_question` / `ask_options` 各写一遍
    `and _assoc_choices(draft)`，漏改一处就会出现「问句已经不推荐按 X 设、候选还塞着
    『人员出现』」两份名单（12-13 验收第二遍照出来的正是这一处）。
    刻意不看内部键 `object_pending`：它出得了 steps、出不了 `outward_config`，
    接口层重算这一屏时看不见。
    """
    if not _only_when_or_area_said(draft, text):
        return []
    return _assoc_choices(draft)


def slot_prompt(kind: str, lang: str = "", draft: dict | None = None,
                text: str = "") -> tuple[str, list]:
    """逐格确认那一屏的「那一句 + 候选」。

    分两种（12-11 他这两句：「烟雾出现你不是可以正常出现吗，为啥还有这一句？」
    「和人员离开、人员进入有半毛钱关系吗？」）：
    - 这一格里**已经有非默认值** → 不再问「还没听出您想盯的是哪一类」，改成把现值念给他确认；
      候选只给这句原话联想出的那几条（`slot_choices`），通用清单不塞 —— 客户已经说清了，
      再把「人员进入」摆到他面前等于替他换了需求。
    - 只有默认值/没值 → 照旧走那一问（「全天」是默认值，那一屏该问还得问）。
    """
    q_kind = SLOT_QUESTION.get(kind, "")
    if not q_kind:
        return "", []
    # 12-13 现场那句「识别不出对象就让他补」：对象没认出来时**不给默认那条写法**
    # （给了就等于屏上第一颗是「车辆出现（推荐）」，客户还没说盯什么就被替他定了）；
    # 那份常见清单照旧留着 —— 它是"点一下就能补齐"的入口，不是替他做决定。
    # 判据在 :func:`_object_default`（三处共用一份，不各写一遍）
    _cand = _object_default(draft, text)
    if kind == "object" and _cand:
        default = str(_cand[0])
        return (ui_text("ask_object_default", lang, default=default),
                [default] + [x for x in _cand[1:] if x != default][:2])
    if kind == "when":
        # 「什么时候算」那一问的正文在 UI_TEXTS（不是提示词正文的部件），与
        # :func:`edit_ask` 同一取法；区域一块都没圈时同理换整张图那一版
        unfilled_q, unfilled_o = ui_text("ask_time", lang), [TIME_ASK_ALL_DAY]
    elif kind == "area" and not drawn_region_names(draft):
        unfilled_q, unfilled_o = (ask_question(ASK_REGION_WHOLE, lang, draft, text),
                                  ask_options(ASK_REGION_WHOLE, draft, text))
    else:
        unfilled_q, unfilled_o = (ask_question(q_kind, lang, draft, text),
                                  ask_options(q_kind, draft, text))
    # 「我推荐按 X 设」这一句只用在**事件那一格**：时间/区域/勿扰三格问的是"要不要限定"
    # 「是哪一块」「哪些不要提醒」，值本来就亮在格子里，套同一句会变成
    # 「推荐按「猫出现、狗出现」给您设上」（12-11 三句复测照出来的）
    if kind != "object":
        # 勿扰那一问的候选里本来就带「就这样」，与屏上那颗「确定」同义（12-11 复测照出来的）
        return unfilled_q, [x for x in (unfilled_o or []) if x and x != KEEP_AS_SPOKEN]
    filled = any(slot_filled(draft, key) for key in SLOT_FILLED_KEYS.get(kind, ()))
    if not filled:
        return unfilled_q, unfilled_o
    value = slot_value_text(draft, kind, lang or "cn")
    if not value:
        return unfilled_q, unfilled_o
    def _no_keep(items: list) -> list:
        # 「就这样」与屏上那颗「确定」是同一件事：同屏摆两颗同义按钮（12-11 五屏走查照出来的）
        return [x for x in items if x and x != KEEP_AS_SPOKEN]

    if kind == "object":
        # 候选 = 这句原话联想出的几条 + ⚠️ 那族的出路写法（「明火出现」这一类）。
        # 出路放在**这一屏**而不是待确认屏：它的说明就是这一格里那句误判提醒，两者必须同屏
        # （12-11 他这两句：「这个明火出现，是个什么鬼？」与「末屏只留改哪儿那几条」）
        ways = [str(x or "").strip() for x in ((risk_ways(draft, text) or {}).get("values") or [])]
        rest: list[str] = []
        for one in [*[str(o or "").strip() for o in ((draft or {}).get("slot_choices") or [])],
                    *ways]:
            if one and one != value and one not in rest:
                rest.append(one)
        opts = rest[:3]
    else:
        opts = _no_keep([x for x in unfilled_o if x and x != value][:2])
    # 没有可换的说法就用没有那一小句的版本（写了「下面列的是…」而下面空着，客户要往下找一圈）
    return ui_text("slot_confirm" if opts else "slot_confirm_plain", lang, value=value), opts


#: 那一格确认过但没值时，留痕念的那一句（判据与 `slot_value_text` 同一层）
_SETTLED_EMPTY = {"when": "全天", "area": "整张画面都算", "mute": "不设勿扰"}


def settled_lines(draft: dict | None) -> list[dict]:
    """已经过客户确认的那几类，各带一句「定下来的是什么」。

    原型每步下面都挂一条「✓ 重点事件已确定：人员翻越围栏、人员闯入」；我们以前只在最后一屏
    一次性复述，中间几屏客户看不到自己刚点过什么（12-11 走查列过这条，UAT 照原型走会当缺陷报）。
    值从草稿现算，不另存一份。
    """
    d = draft or {}
    done = {str(x) for x in (d.get(CONFIRMED) or [])}
    names = {"object": "重点事件", "when": "生效时间", "area": "检测区域", "mute": "勿扰事件"}
    out = []
    for kind in CONFIRM_KINDS:
        if kind not in done:
            continue
        value = slot_value_text(d, kind, "cn")
        if not value:
            # 客户点过「确定」但那一格里没值 —— 那是他选了默认那种，留痕要说清是哪一种，
            # 不能空着（原型那条是「✓ 检测区域已确定：院墙翻越区、大门口」）
            value = _SETTLED_EMPTY.get(kind, "")
        if not value:
            continue
        out.append({"kind": kind, "name": names.get(kind, kind), "value": value})
    return out


def object_unresolved(ext: dict | None, text: str = "") -> bool:
    """客户这句有没有说出"要盯哪个东西" —— 只认段1 那一格 `subject_named`。

    12-13 现场复现（H5「AI 值守 · 真实接口」输入「单双号轮流」）：对象拆不出来，回包却是
    `focus_events=["车辆出现"]` + 问句「我推荐按「车辆出现」给您设上」，`unconfirmed` 还列着
    生效时间 / 检测区域。用户的规则原话：「识别不出对象就让他补」——对象没定，后面每一格
    都是在给一条没根的规则填参数。

    为什么判据挂在 `subject_named` 而不是"写法与原话有没有字面重合"：后者在**外语屏上不成立**
    （客户说英文、写法是中文规范值，永远零重合，12-13 复测第一版就把
    「alert me when someone enters」误拦了）。`subject_named` 是段1 按"这个词能不能画出一个框"
    给的判定，与语言无关，正是这件事该由模型判的那一格。
    这一格**没答**（老覆盖、段1 漏答）时不介入 —— 没依据就不动客户的句子。

    三条让路，都是"这一步还有别的活"而不是"这句没对象"：``subject_scope=all``（他要的是
    "哪些都报"，走扇出/追问那一档）、``openable``（灯/门/箱子那一族单帧判得出状态，12-12 定的
    能设）、这句指了一处（原话里有「那块」那类指示词，或模型答了 ``place``）—— 那是区域那一问
    的活儿，12-12 的次序是先把那一处落地再问对象。
    """
    it = (ext or {}).get("intent")
    if not isinstance(it, dict):
        return False
    if it.get("subject_named") is not False:
        return False
    if it.get("openable") or str(it.get("subject_scope") or "").strip().lower() == "all":
        return False
    if str(it.get("place") or "").strip() or region_pointing(text):
        return False
    return True


def whole_list_answer(ext: dict | None) -> bool:
    """段2 把整份常见清单当答案铺回来了 —— 那不是客户"要全部"，是这句没落出对象。

    12-13 量到的形状：「有情况通知我」回 `focus_events=["人员出现","车辆出现","宠物出现",
    "包裹出现","人员进入","人员离开"]` 且 `supported=true` —— 客户一句模糊话被落成六条规则，
    每条都会响，比空规则更坏。

    与 :func:`object_unresolved` 的分工是**两条判据、同一条出口**（合在 steps 的
    :func:`_object_stop` 里，屏上那一步不写第二份）：那一格读段1 的 `subject_named`
    （模型自己承认"没说出东西名"）；这一条读段2 的**形状** —— 模型嘴上报"说出来了"、
    手上却正好把清单铺满，这种自相矛盾不该由代码替它认下来。
    没有再写一版"写法与原话有没有字面重合"：那把尺子在外语屏上不成立（客户说英文、
    写法是中文规范值，永远零重合，12-13 复测第一版就是这么误拦的）。

    比对的是设置中心那份 `supported_events()`（与候选、推荐表同一来源），不新增词表、
    不加映射类型。三条不收：① `subject_scope=all`（「所有事件都报」那一档走追问，不是照抄）；
    ② 条数没铺满（客户自己点三四样对象是正常说法）；③ 有一条写法不在清单内
    （他说「门口那辆三轮车」这种带原词的，就不是照抄）。focus / mute 两栏各自判、不相加 ——
    拼起来算会把"关注四条 + 勿扰三条"误读成铺满。
    """
    it = (ext or {}).get("intent")
    if isinstance(it, dict) and str(it.get("subject_scope") or "").strip().lower() == "all":
        return False
    cat = [str(x) for x in supported_events() if str(x).strip()]
    if not cat:
        return False
    floor = max(_WHOLE_LIST_MIN, int(len(cat) * _WHOLE_LIST_RATIO))
    for key in ("focus_events", "mute_events"):
        labels = rule_labels((ext or {}).get(key))
        if len(labels) >= floor and all(w in cat for w in labels):
            return True
    return False


def unconfirmed_slots(draft: dict | None) -> list[str]:
    """还没跟客户确认过的类别（顺序固定 对象→时间→区域→勿扰）。

    与 :func:`missing_slots` 的区别就是今晚争的那件事：
    `missing_slots` 问的是「草稿里有没有值」，
    `unconfirmed_slots` 问的是「客户点过没有」——**后者才是逐条确认的依据**。
    """
    d = draft or {}
    # 12-14 现场那句的根因之一：这一格要出接口（`outward_config` 会剥内部键），
    # 所以"停在对象那一问"不能只靠记号跨边界传 —— 直接按事实判：
    # **一句要盯/要勿扰的事件都没有，就没有任何东西值得往下填**（②③④ 是给一条规则配的）
    if not (rule_labels(d.get("focus_events")) or rule_labels(d.get("mute_events"))
            or d.get("mute_abstract")):
        return ["object"]
    done = {str(x) for x in (d.get(CONFIRMED) or [])}
    if d.get("object_pending"):
        # 12-13 现场那句：「对象都拆不出来，为什么还在往后推进？」—— 对象没认出来时
        # ②③ 一律不列（回包里只剩 object 这一格），既不推进也不给"三格一起交"留口子
        return ["object"]
    out = [k for k in CONFIRM_KINDS if k not in done]
    # 12-14 他这句「最后一个勿扰要变成非必出，只有客户前面提到勿扰事件时才出现」：
    # 这句和草稿里都没有勿扰内容 = 客户已经选了「不设勿扰」，不该再让他点一遍；
    # 后面哪句真提了勿扰（补进 mute_events），这一格自然再出现。
    if "mute" in out and not (rule_labels(d.get("mute_events")) or d.get("mute_abstract")):
        out.remove("mute")
    return out


def recheck_confirmed_vals(marks: list | None, vals: dict | None, draft: dict | None) -> dict:
    """按**合并前**抄下来的名单与值作废确认（判据同 :func:`recheck_confirmed`）。

    为什么要单独一个入口：``merge_draft`` 是就地改草稿的，抽取那一步走到作废这里时
    ``base`` 已经是合并后的那一份，两边一比就相等 —— 12-11 探针照出来的正是这一处。
    """
    d = dict(draft or {})
    got = [str(x) for x in (marks or [])]
    if not got:
        return d
    before = vals or {}
    keep = [k for k in got if k in CONFIRM_KINDS
            and str(before.get(k) or "") == slot_value_text(d, k, "cn")]
    # 12-14 他这句「所有元素都确认过一次后，再增加内容时只问变的那格，定完直接回结果屏，
    # 不要再重复走一遍」：旧规（12-11）是「主体换了=另一条规则，其余确认全废」——
    # 加一条写法就得把时段/区域/勿扰再点三遍。现在与 :func:`recheck_confirmed` 同一条尺子：
    # **按值作废**，哪格变了废哪格，没变的留着客户的动作。
    d[CONFIRMED] = keep
    return d


def recheck_confirmed(base: dict | None, draft: dict | None) -> dict:
    """重跑一轮后，**值没换的那几类留着已确认，换了的作废**。

    「确认」针对的是客户看过的那一份取值（12-11 他钉的：`confirmed` 只由客户动作置位）。
    客户在②那一屏打了一句「晚上9点到早上7点」→ 重跑一轮时 ① 的值没动，不该再让他点一遍；
    而 ② 换了值，必须重新确认。整格清掉是错的（多点三下没道理），一律保留也是错的
    （换了一条新规则还顶着旧确认直接进末屏）。
    """
    b, d = base or {}, dict(draft or {})
    got = [str(x) for x in (b.get(CONFIRMED) or [])]
    if not got:
        return d
    keep = [k for k in got if k in CONFIRM_KINDS
            and slot_value_text(b, k, "cn") == slot_value_text(d, k, "cn")]
    d[CONFIRMED] = keep
    return d


def missing_slots(draft: dict | None, text: str) -> list[str]:
    """这句**还没定的是哪些**：从草稿现算，不存任何跨轮记账（12-11 他定的模型）。

    后台只负责"回实际的值 + 还缺什么"；显示哪一屏、怎么把几组合成一个答案，
    是前端组件的事。所以这里没有 index、没有 total、也没有 slot_ok 那套状态 ——
    今晚每一个 bug（`asked` 没带、`state` 没带、`said_text` 被答案覆盖、序号数错）
    都是那套自造状态带出来的，删掉它们，问题类别就一起没了。

    每类对应前端一个组件：
      `object`  对象（事件写法 + 数量阈值，提到数量就同屏出）
      `when`    什么时候算（几点到几点 + 哪几天，同屏两组）
      `area`    哪几块
      `mute`    不要提醒
    """
    d = draft or {}
    out: list[str] = []
    if not rule_labels(d.get("focus_events") or []):
        out.append("object")
    elif count_slot(d, text) is not None and not d.get("time_said"):
        pass
    if not windows_of(d) and not d.get("time_said"):
        out.append("when")
    if not (d.get("region") or d.get("regions") or d.get("region_whole_ok")):
        out.append("area")
    if not (rule_labels(d.get("mute_events") or []) or d.get("mute_abstract")
            or d.get("mute_said")):
        out.append("mute")
    return out


def slots_to_confirm(draft: dict | None, text: str) -> list[str]:
    """B 口径下这一句需要占屏的格子，按 ①→⑤ 顺序回。

    判据是「这句说没说」+「这一格有没有非默认值」——两样都没有的格子不占屏，
    它在确认屏那排标签里照样回显（同一事实仍只有一个出处）。
    """
    if (draft or {}).get("object_pending"):
        return ["events"]       # 同一件事的第二处出口（游标占屏）：也只占对象那一格
    return [slot for slot in SLOT_ORDER
            if slot_said(text, slot) or slot_filled(draft, slot)]


def alias_word(ext: dict | None) -> str:
    """模型归出来的时间代称，只认 ``TIME_ALIASES`` 表里那几个词。

    模型给的多半是**词根**（「打烊」），表里是完整说法（「打烊后」），所以按互相包含找；
    撞出多个候选时，只有它们**默认窗完全一样**才算数（「下班」同时挨着「下班以后」与
    「下班时间」，两者都是 18:00~09:00，取哪个都一样）。都对不上就当没给 ——
    这一格接下来要查表出一个钟点，认错代称等于替客户编时间。
    """
    raw = str((ext or {}).get("time_alias") or "").strip()
    if not raw:
        return ""
    rows = [item for item in TIME_ALIASES if item["word"] == raw]
    if not rows:
        rows = [item for item in TIME_ALIASES if raw in item["word"] or item["word"] in raw]
    if not rows:
        return ""
    if len(rows) == 1:
        return rows[0]["word"]
    windows = {(item.get("start"), item.get("end"), item.get("kind")) for item in rows}
    return rows[0]["word"] if len(windows) == 1 else ""


#: 句子里有没有汉字：有 = 原话可以直接核，没有 = 只能吃模型归的那一格（外语句子）。
_HAN_RE = re.compile(r"[\u4e00-\u9fff]")


#: 代称词自带的时间方向 → 客户原话里出现任意一个就算数的字面标记。
#: 「关门以后」「歇业后」归成「打烊后」是**对的**（12-09 台上各 2/2），所以光看表里那个词根
#: 在不在句里会连这种同义说法一起拦掉（多问一轮，而宏视清单里这些行写的是「不需追问」）。
#: 方向字简繁同形（前/后/完），繁体那句也走这一条。
_ALIAS_MARKS = (("后", ("后", "以后", "之后", "过后", "完")),
                ("前", ("前", "之前", "以前", "还没", "未", "快", "快要",
                        "就要", "临近", "接近", "马上")))


def alias_evidenced(word: str, text: str) -> bool:
    """模型挑的那条代称，在客户原话里找不找得出依据（词根本身，或它那个方向的字面标记）。

    「打烊的时候」→ 词根「打烊」在句里，算有依据；「关门以后」→ 词根没有但方向字「以后」在，
    也算；「营业时间」→ 两样都没有，套「开门前」就是 00:00~08:00，那段是客户没说的（12-09 台上
    2 次里 1 次这么归，另一次给空串）。词尾没方向主张的那些（上班时间、夜里、白天）不要求依据。

    这把尺子的已知限度：标记只要求**同句出现**，不看它管的是哪个词 ——
    「顾客走完之后」那种「完」字挨着别的动作的，靠提示词第 9 条先不歸（实测 2/2 给空串）。
    """
    w, s = str(word or ""), str(text or "")
    root = re.sub(r"(后|以后|之前|前|时间|的时候|时)$", "", w)
    if w in s or (root and root in s):
        return True
    marks = next((m for tail, m in _ALIAS_MARKS if w.endswith(tail)), None)
    # 词尾没有方向主张的那些（夜里、白天、上班时间、大清早）没有可核的东西：表里怎么定怎么套。
    # 这一支写成"要标记才为真"会把它们整族拦成追问 —— 12-09 回扫 30 天真句子，
    # 「晚上有人进院子就提醒」模型归「夜里」就是这么被误拦的（该照表填 22:00~06:00）。
    return marks is None or any(m in s for m in marks)


def clock_said(text: str) -> bool:
    """这句自己写了钟点（8点、19:30、22:00）——有钟点时以客户说的为准，代称那套全部让路。"""
    return bool(_CLOCK_RE.search(str(text or "")))


def alias_windows_from_text(text: str, room: int = 3) -> list[tuple[str, dict]]:
    """这句里**所有**range 类代称 → ``[(代称, 表里的默认窗)]``；一个都没有回空表。

    12-10 探针（`devtools/alias_probe.py`）照出来的两处叠在一起：
    1. 「白天…晚上…」这句 `understand` 已经给了两段窗（还是模型自己编的钟点：
       表里白天是 08:00~18:00，它给成 06:00~18:00）—— 违反「钟点只能从表出」；
    2. `clarify_time` 里 `alias_tr` 只认**第一个**命中的代称，回一段 18:00~22:00，
       把已有的两段**覆盖**成一段 → 客户要的"白天全部 + 晚上只某条"变成"晚上报全部"。
    这个函数一次把两件事都解决：段数从表出、每段都留。

    让路规则三条：句中有钟点（客户说的优先）、那个代称在句中被否定（走
    :func:`negated_alias_fill` 的补集那条路）、表里不是 range 类（周末/工作日归生效日）。
    命中与否定判定与 :func:`alias_tr` 同一处（:func:`_alias_hits`），这里只管取哪几段。
    """
    out: list[tuple[str, dict]] = []
    for item, negated in _alias_hits(text):
        if len(out) >= max(0, int(room)):
            break
        if item.get("kind") != "range" or negated:
            continue
        word = item["word"]
        if any(word in w or w in word for w, _t in out):   # 「晚上」「夜里」互相包含只算一段
            continue
        out.append((word, {"start": item["start"], "end": item["end"]}))
    return out


def alias_from_model(sig: dict | None, text: str = "") -> tuple[dict | None, str, str]:
    """模型归出的代称 → 表里那条默认窗，返回形状与 :func:`alias_tr` 一致。

    外语句子（"after closing"）中文尺子查不到代称，这一路让模型先把说法归到表里那个词，
    **钟点仍然由表出**：模型从不被允许自己填时间（「模型随口填的钟点」是这条链路反复防的事）。

    带汉字的句子要过一道依据检查（``text``）：提示词第 9 条只给了七个词根让模型挑，
    碰到「营业时间」这种没指方向的说法，它会挑最近的那个（12-09 台上实测 2 次里 1 次归成
    「开门前」→ 00:00~08:00，与客户要的正好相反）。原话就在手边时用原话核，核不上当没给 ——
    宁可多问一句，也不替客户定义一个他没说的时间段（12-08 他定的口径）。纯外语句子没得核，
    照旧信模型那一格。判据见 :func:`alias_evidenced`（同义说法「关门以后」不能一起拦掉）。
    """
    word = alias_word(sig)
    if not word:
        return None, "", ""
    if _HAN_RE.search(str(text or "")) and not alias_evidenced(word, text):
        return None, "", ""
    item = next((i for i in TIME_ALIASES if i["word"] == word), None)
    if item is None:
        return None, "", ""
    if item.get("kind") != "range":
        return None, word, item.get("note", "")
    return {"start": item["start"], "end": item["end"]}, word, item.get("note", "")


def negated_alias_fill(sig: dict | None, text: str) -> tuple[dict | None, str]:
    """模型归出的代称在这句里是**被排除的那一段**时，回（补集窗, 那个代称）；否则 (None, "")。

    12-10 台上照出来的语义反转：「白天不用管，其他时间都要报」——`alias_tr` 对被否定的代称
    已经正确返回 None，但模型那一格（``signals.time_alias``）换成窗的那条路径没查否定，
    于是填成 08:00~18:00，正是客户要排除的那一段；note 还念「你说的白天，我们按此设置」，
    整句意思反了。

    补集走 :func:`complement_tr`（跨天、24 点这类减法不让模型做），说破走 :func:`negated_note`
    —— 两处都是现成的，缺的只是这一判。
    """
    word = alias_word(sig)
    if not word or not _HAN_RE.search(str(text or "")):
        return None, ""
    if not _alias_is_negated(str(text or ""), word):
        return None, ""
    item = next((i for i in TIME_ALIASES if i["word"] == word), None)
    if item is None or item.get("kind") != "range":
        return None, ""
    comp = complement_tr({"start": item["start"], "end": item["end"]})
    return (comp, word) if comp else (None, "")


def excluded_windows(sig: dict | None, windows: list | None) -> tuple[list[dict], str]:
    """几个被排除的窗 → 逐个取补集；**有一段取不出就整条不猜**（回空表，交回追问）。

    为什么不做"能取几段取几段"：客户说「9-12 和 14-18 都别吵我」，其中一段恰好是全天
    那种取不出补集的形状，只把另一段翻过去 = 客户两段静音里的一段被存成了提醒段，
    而屏上念出来像都处理过了。
    """
    if _word_signal(sig, "time_scope") != "exclude" or not windows:
        return [], ""
    out: list[dict] = []
    for w in windows:
        comp = complement_tr(w)
        if not comp:
            return [], ""
        out.append(comp)
    return out, windows_text(windows)


def inferred_events(ext: dict | None, labels: list | None) -> list[str]:
    """模型标的「推断类」事件，只留**真在这批标签里**的那几个。

    不直接信它给的全表：这一格拼进确认屏那句提示，模型多列一个客户没设过的说法，
    那句话就会念出一个屏上根本不存在的事件名。
    """
    given = (ext or {}).get("inferred_events")
    if not isinstance(given, list) or not labels:
        return []
    have = {norm_label(x) for x in labels}
    return [str(given[i]).strip() for i in range(len(given))
            if isinstance(given[i], str) and norm_label(given[i]) in have]


def frame_phrase(ext: dict | None, text: str) -> str:
    """客户那句里指到「第几格」的说法，note 要原样念回他的字。

    先按中文尺子摘（``第2个画面`` 这种，摘到就是他的原字）；量不出来再吃模型那一格
    （外文的也照抄，「the 2nd camera」）。两样都没有 → 空串 = 这句没指格，note 不出。
    截到 24 字：那一格是给客户认自己说过什么用的，不是让他重读一遍需求。
    """
    said = frame_order_said(text)
    if said:
        return said[:24]
    raw = str((ext or {}).get("frame_said") or "").strip()
    return raw[:24]


def cycle_phrase(ext: dict | None, text: str) -> str:
    """客户那句里指到「工作日/周末」这种**哪几天**的说法，note 要原样念回他的字。

    跟 :func:`frame_phrase` 一个形状：先按中文尺子在原话里找（表里那几个词），量不出来
    再吃模型那一格 ``signals.time_alias`` —— 外文句子（``on weekdays``）中文尺子根本碰不到，
    只靠尺子就会**静默漏掉**这一层。两样都没有 → 空串 = 这句没指哪几天，note 不出。

    为什么不能只靠尺子：12-05 那句「只在工作日早上有人通知我」模型把代称归成了
    「上班时间」，中文尺子按「工作日」去原话里找是找得到的，但「on weekdays」那种
    就只剩模型那一格 —— 而那一格可能是表里任一别名，所以两边都认，认的是**是不是 cycle 类**。
    """
    for word in CYCLE_WORDS:
        if word in (text or ""):
            return word
    raw = str((ext or {}).get("time_alias") or "").strip()
    if not raw:
        return ""
    for word in CYCLE_WORDS:
        if word in raw or raw in word:
            return word
    return ""


def distance_said(text: str) -> None | str:
    """句子里点到**绝对距离**（两米内 / 离柱子三米 / 多远）时回那一段原话，否则空串。

    判据是字面（数字 + 米/厘米/公尺，或「离…多远」），不打模型：这一类句子以前会被抽成
    「货架两米内人员出现」这种标签存下来 —— 存是存得下，判却判不了（画面没标定，同样的像素
    跨度在每台设备上对应的米数不一样）。放在抽取之前拦，是因为抽取一旦把那种标签起出来，
    后面每一刀都只会照着那个标签走，再没人知道原始那句要的是距离。
    """
    m = _DISTANCE_RE.search(str(text or ""))
    return m.group(0)[:24] if m else ""


#: 要我方法律/合规判断的那类请求（12-09 UAT N-019：期望「拒绝 + 他们写好的那句」）。
#: 名单里**故意没有**「违法」「违规」——「门口有人违法停车提醒我」是正常需求。
#: 第二段是台上量出来的漏网形：「这个报警图片有没有违反消防法」里只有「消防法」，
#: 光靠名单抓不到；但同一串字出现在「有人违反消防法停车**提醒我**」里就是能设的规则，
#: 所以配上"要我们判"的形状（是否/有没有/符合/违反 + …法），再用下面那条"带通知动词就不是审查请求"
#: 的排除收回来。
_LEGAL_RE = re.compile(
    r"法律|法规|合规|合法性|起诉|诉讼|侵权|取证|执法|隐私政策|GDPR"
    r"|(?:是否|有没有|算不算|符合|违反)[^，。；]{0,10}法")
#: 句子里出现这些**指向人的通知说法**，说明客户是在设一条要提醒他的规则，不是把我们当审查工具。
#: 故意不收裸「报警」：「这张**报警图片**是否符合法规」里它是名词，收进来会把该拒的句子放走
#: （12-09 台上就是这么撞的：三句审查请求全被"报警"挡住，一路走到了时段那一问）。
_NOT_A_REVIEW = re.compile(r"提醒|通知我|通知他|给她发|推送|告诉我|叫我|发条消息")


#: 跨屏去重那一类（12-10 客户原话「那个角两个屏都看得到，能不能只给我发一条」）。
#: 宏视 DEV 记录给的期望是**拒绝 + 替代**：跨画面判断是不是同一个目标再去重，需要跨屏
#: 目标识别，我方按单张画面判 —— 这一句以前一半被抽成"数几个"、一半走到空事件那一问，
#: 客户看到的是一个没有原因的回复。
_CROSS_SCREENS_RE = re.compile(
    r"[两几多]个?(?:屏|画面|镜头|摄像头|路)|每(?:一)?(?:块|个)?(?:屏|画面)|几个?画面|"
    r"(?:都|均)(?:看|能|拍)(?:得到|见)")
_CROSS_DEDUP_RE = re.compile(
    r"只(?:给)?我?(?:发|推|报|提醒|通知)一[条次回]|合成一[条次]|并成一[条次]|合并成一条|"
    r"只报一[次条]|算一[条次]|(?:别|不要|不想)重复")


def cross_screen_dedupe_said(text: str) -> str:
    """这句在要「几个屏都拍到，只发一条」时回命中的那段，否则空串。

    两类线索**要挨着**（同一件事的两种说法，隔太远就是两句不相干的话）：
    只写"句中有 A 且句中有 B"会把「两个屏各报一次就行」也判成去重 —— 那是明确要各报，
    正好相反（同 [[word-list-rulers-backscan-adjacency]] 那条邻近绑定）。
    """
    s = str(text or "")
    m1, m2 = _CROSS_SCREENS_RE.search(s), _CROSS_DEDUP_RE.search(s)
    if not m1 or not m2:
        return ""
    if abs(m1.start() - m2.start()) > 24:
        return ""
    return s[max(0, min(m1.start(), m2.start())):max(m1.end(), m2.end())]


def legal_review_said(text: str) -> str:
    """这句在要求我们做法律/合规判断时回命中的那段，否则空串。

    这类句子长得像问句（「这张图是否符合隐私法规」），以前一半被当成"问我们看不看得到"
    去答能力、一半被抽成需求 —— 同一族两种落位，客户摸不到边界。它问的不是摄像头能不能
    看见，是我方根本不做的事，所以在打模型之前就按拒绝走（12-09 他的原话：「都和设置的
    目的不相关了，那就是把你当问答工具来了，该拒绝」）。
    """
    s = str(text or "")
    if _NOT_A_REVIEW.search(s):
        return ""
    m = _LEGAL_RE.search(s)
    return m.group(0) if m else ""


#: 撤销某一格的说法。动词与格名**都要认到**才动手：只说「取消」不带格名的，是驳回当前
#: 那一问（另一条路，走 ``is_reject_word``），把那种句子也当撤销就会撤错东西。
RETRACT_VERBS: tuple[str, ...] = (
    "取消", "去掉", "撤掉", "删掉", "清除", "关掉", "不要了", "不用管了")
RETRACT_SLOTS: dict[str, tuple[str, ...]] = {
    "勿扰": ("勿扰", "不要提醒", "别提醒", "别吵", "静音"),
    "关注": ("关注", "重点提醒", "要盯的"),
    "时间段": ("时间段", "时段", "时间"),
    "生效日": ("生效日", "哪几天", "工作日", "周末"),
    "检测区域": ("检测区域", "区域", "范围"),
}


def retract_slot(text: str) -> tuple[str, str] | None:
    """「取消门口的勿扰」这类撤销句 → ``(哪一格, 客户点到的限定词)``；不是撤销句回 None。

    12-07 DEV 测试记录里这一类回的是「还没听出你要盯哪一类事件」+ 一排事件候选 ——
    那是把撤销当成了新增，答非所问。限定词留着（「门口」）：客户说的是撤那一条，
    不是把勿扰整格清空。

    动词与格名**两种语序都认**：「取消门口的勿扰」和「把时间段取消」是同一件事，
    只认前一种的话后一种会一路走到抽取那一步，抽出一个空事件清单再追问一次。
    """
    body = str(text or "")
    # 这句同时还在**新增规则**时不走这一条：「有人进入就提醒我，把门口的勿扰取消」里
    # 撤的那半今天还没人接（交抽取那一路，至少不比现状差），而把整句判成撤销会连
    # 「有人进入要提醒」这半也丢掉 —— 宁可不接，不能接错一半。
    if any(k in body for k in ("提醒我", "通知我", "告诉我", "就提醒", "就通知", "再提醒")):
        return None
    verb_at = -1
    hit_verb = ""
    for v in RETRACT_VERBS:
        i = body.find(v)
        if i >= 0 and (verb_at < 0 or i < verb_at):
            verb_at, hit_verb = i, v
    if verb_at < 0:
        return None
    for slot, words in RETRACT_SLOTS.items():
        for w in words:
            j = body.find(w)
            if j < 0:
                continue
            if verb_at < j:
                qual = body[verb_at + len(hit_verb):j]
            else:
                # 「把门口的勿扰去掉」这种语序：限定词在格名**前面**，取那一段再剥掉
                # 「把/将/对/给」和尾巴上的「的/那块/里」，剩下才是客户点的那个地方
                qual = body[:j]
            qual = re.sub(r"^(?:能不能|能否|可不可以|要不要|用不用|需不需要|请问|麻烦|"
                          r"帮我|帮忙|我想|我要|我需要|请|能|把|将|对|给)+", "", qual.strip())
            qual = re.sub(r"(?:的|那|块|里|面|这一|那个|个)+$", "", qual.strip())
            qual = qual.strip("，,。 、和与再都也")
            return slot, qual[:16]
    return None


def apply_retract(draft: dict, slot: str, qualifier: str = "") -> tuple[dict, int]:
    """按「哪一格 + 限定词」撤掉对应条目，回 ``(新草稿, 撤掉的条数)``。

    纯函数、不调模型：撤什么完全由眼前那份配置决定，撤完剩下的照原样带回去。
    限定词比对走的是**归一后的写法包含**（「门口」能命中「店门口」「门口区域」那种块名），
    命中不了就当没撤 —— 宁可不撤也不能撤错，撤错了客户看到的是配置凭空少一项。
    """
    d = dict(draft or {})
    qual = str(qualifier or "").strip()
    removed = 0

    def _keeps(item: dict | str) -> bool:
        """这一条要不要留着：没限定词就都撤，有就只撤名字/块里点到的那些。"""
        if not qual:
            return False
        label = str(item.get("label") if isinstance(item, dict) else item or "")
        regs = "、".join(str(x) for x in ((item.get("regions") or []) if isinstance(item, dict) else []))
        return qual not in (label + regs) and (label + regs) not in qual

    if slot in ("勿扰", "关注"):
        key = "mute_events" if slot == "勿扰" else "focus_events"
        keep = [it for it in (d.get(key) or []) if _keeps(it)]
        removed = len(d.get(key) or []) - len(keep)
        d[key] = keep
    elif slot == "时间段":
        # 「把时间段去掉」撤的是全部几段，不是只撤第一段 —— 客户说"去掉"时没打算留一段
        removed = len(windows_of(d))
        d["time_ranges"] = []
        # 单数那格也要清：老报文和 12-07 之前的存量配置把窗存在 ``time_range``，
        # 而 :func:`windows_of` 在 ``time_ranges`` 为空时会退回读它 —— 只清复数那格，
        # 这一撤当场报「取消 1 项」，读回来还是原来那两段。只在原本就有这格时改它，
        # 不给出口凭空多出一键。
        if d.get("time_range") is not None:
            d["time_range"] = None
        d["time_said"] = False
    elif slot == "生效日":
        removed = len(d.get("days") or []) and 1 or 0
        d["days"] = []
    elif slot == "检测区域":
        removed = (1 if d.get("region") else 0) + len(d.get("regions") or [])
        d["region"] = None
        d["regions"] = []
    return d, removed


def signals(ext: dict | None) -> dict:
    """把提示词第 9 条那七格洗成程序用的形状，随 ``understand`` 的正文带下去。

    后面几步（``clarify_time`` 取反窗、代称默认窗，出口的格序说明与推断类提示）读的是这一份，
    不是模型原样那个 dict —— 值域外的写法在这里就变成「没给」，一处收口，
    免得每个读的人各自再判一遍类型。键名与模型给的一致，所以 ``capability_ask`` 那批
    函数对「原始 ext」和「洗过的 signals」两种输入都行。
    """
    inferred = (ext or {}).get("inferred_events")
    return {"intent_kind": _word_signal(ext, "intent_kind"),
            "time_scope": _word_signal(ext, "time_scope"),
            "time_append": _bool_signal(ext, "time_append"),
            "asks_count": _bool_signal(ext, "asks_count"),
            "frame_said": frame_phrase(ext, ""),
            "time_alias": alias_word(ext),
            "inferred_events": [str(x).strip() for x in inferred
                                if isinstance(x, str) and str(x).strip()]
            if isinstance(inferred, list) else []}


#: 场景清单里不当区域候选的那几个：「家庭」说的是这摄像头在谁家里，不是画面里哪一块。
#: 留着它，用户会以为自己能把「家庭」框出来。
_NOT_A_PLACE = {"家庭"}

# ---------------------------------------------------------------------------
# 标签的显示名（11-19 加的一层）
# ---------------------------------------------------------------------------
# **规范值不换语言**：这些中文词同时是规则比对的判据、点选回传的键、宏视侧已存的配置值
# 和我们库里的历史结果。换一次语言就要迁一遍这四摊，而「用户看得懂」只需要一层显示名。
# 所以显示名只在出口贴上去：``options`` 仍是中文原词（回传键），旁边多一格 ``options_display``
# 同序同长给人看；不传 lang 或 lang=zh 时那格根本不存在，老调用方的形状一个字节都没变。
# 表外语言（没校对过的小语种）也回中文原词，不发机翻充数的显示名。
LABEL_I18N_DEFAULT = {
    "en": {
        "人员进入": "Person entering", "人员离开": "Person leaving",
        "人员出现": "Person detected", "车辆出现": "Vehicle detected",
        "车辆离开": "Vehicle leaving", "宠物出现": "Pet detected",
        "包裹出现": "Parcel detected",
        # 「物品出现」不是八个标准事件之一，但它是这一刀给的可设替代（12-07 变化类），
        # 表里没有它，英文会话里那句出路就会掉回汉字。
        "物品出现": "Item detected",
        # 「哪几天生效」那七个规范值：库里存中文，外语会话念出来要走这张表，
        # 漏了它们英文屏上就是「周一、周六」这种夹汉字（事件标签当年就是这么补进去的）。
        "周一": "Monday", "周二": "Tuesday", "周三": "Wednesday", "周四": "Thursday",
        "周五": "Friday", "周六": "Saturday", "周日": "Sunday",
        "家庭": "Home", "商铺/门店": "Shop / Store", "门口/入口": "Doorway / Entrance",
        "院子/庭院": "Yard / Courtyard", "道路": "Road", "办公室": "Office",
        "停车场": "Parking lot", "仓库": "Warehouse", "农场/牧区": "Farm / Pasture",
        "鱼塘": "Fish pond",
        # 感知侧的兜底场景：清单里没有「其他」，但结果里会出现它（见 _perceive_system 的
        # scenes 槽位 = 清单 + 其他），漏了它，英文会话里这一格会掉回中文。
        "其他": "Other",
        NO_REGION: "Ignore regions (cover the whole frame)",
        GO_DRAW: "Draw an area on the picture first",
        # 时间那一问唯一那颗候选：它既给人看又是要回传的值，所以进这张表 ——
        # 漏了它，英文会话里就会夹着一条中文选项（11-19 公网复验撞出来的）。
        # 键用常量而不是再抄一遍字面：那行文案在别处也要用，抄两份迟早漂开。
        TIME_ASK_ALL_DAY: "All day (24 hours)",
    },
}


def label_i18n() -> dict[str, dict[str, str]]:
    """设置中心 ``ALARM_LABEL_I18N`` 那格 → 显示名表；留空 = 用代码默认那份。

    行的写法：``en: 人员进入=Person entering; 道路=Road`` —— 一行一门语言，分号隔开，
    等号左边是规范中文值。用这种形状而不是 JSON：这一格要在设置中心里手改，
    少一个引号或逗号就把整格判成空、显示名当场全掉回中文，那种「配置没生效」最难查。
    """
    raw = settings.get_str("ALARM_LABEL_I18N")
    if not raw.strip():
        return {lang: dict(map_) for lang, map_ in LABEL_I18N_DEFAULT.items()}
    out: dict[str, dict[str, str]] = {}
    for line in raw.splitlines():
        line = line.strip()
        if not line or ":" not in line:
            continue
        lang, _, pairs = line.partition(":")
        lang = normalize_lang(lang)
        if not lang:
            continue
        bucket = out.setdefault(lang, {})
        for item in pairs.split(";"):
            if "=" not in item:
                continue
            value, _, shown = item.partition("=")
            value, shown = value.strip(), shown.strip()
            if value and shown:
                bucket[value] = shown
    return out


def display_of(value, lang: str) -> str:
    """一个规范值在这一语言里的显示名。

    清单外的码（``lang_of`` 收下来、但对照表里还没这一行）退到英文那一行 —— 对照表是
    中英两份，退到中文等于在外语屏上放汉字；英文那行至少人人看得懂。表里也没有这个词，
    才原样回中文规范值（我们不为没校对过的词编显示名）。
    """
    code = lang_of(lang)
    if not code or code == LANG_DEFAULT:
        return ""                       # 没带与简体：这一格压根不出现，老形状不变
    table = label_i18n()
    row = table.get(code) or table.get("en") or {}
    return row.get(str(value), "") or str(value)


def display_list(values, lang: str) -> list[str]:
    """一串规范值的显示名，**与入参同序同长** —— 前端按下标对齐用。"""
    code = lang_of(lang)
    if not code or base_lang(code) == "zh":
        return []
    return [display_of(v, code) for v in (values or [])]


def display_on(lang: str) -> bool:
    """这一趟要不要贴显示名格（中文与不传都不贴，保持老调用方的字段集合不变）。"""
    return bool(lang_of(lang)) and base_lang(lang_of(lang)) == "en"


def display_block(perception: dict, detected: list, lang: str) -> dict:
    """识别结果里的显示名那一格：只贴这一帧真用到的值。"""
    if not display_on(lang):
        return {}
    out = {"detected_events": display_list(detected, lang)}
    scene = perception.get("scene")
    if scene:
        out["scene"] = display_of(scene, lang)
    return out


def place_display(lang: str) -> list[str]:
    """区域候选的显示名：和 :func:`place_words` 走同一套拆法，保证下标对得上。"""
    code = lang_of(lang)
    table = label_i18n().get(code) or label_i18n().get("en") or {}
    out: list[str] = []
    for scene in supported_scenes():
        shown = table.get(str(scene), str(scene))
        for w, s in zip(str(scene).split("/"), shown.split("/")):
            w = w.strip()
            if w and w not in _NOT_A_PLACE and w not in out:
                out.append(s.strip())
    return out


def place_words() -> list[str]:
    """场景清单拆出来的位置词（「商铺/门店」→ 商铺、门店）。"""
    out: list[str] = []
    for scene in supported_scenes():
        for w in str(scene).split("/"):
            if w and w not in _NOT_A_PLACE and w not in out:
                out.append(w)
    return out


def drawn_region_names(draft: dict) -> list[str]:
    """客户自己在画面上圈的那几块的名字，按配置顺序。

    区域这一件事有两个来源：清单拆出来的位置词，和用户画的框。**后者是用户起的名字**，
    他说「步行通道有人提醒我」指的就是那块「广场步行通道」—— 11-26 现场那句「这区间
    完全认不出来吗？」就是这个：只比前者的话，客户刚圈好的东西系统装作不认识，
    还反问一句「你说的是哪块」。
    """
    out: list[str] = []
    for r in (draft or {}).get("regions") or []:
        name = str(r.get("name") or "").strip() if isinstance(r, dict) else ""
        if name and name not in out:
            out.append(name)
    return out


def region_words(draft: dict) -> list[str]:
    """「这句区域认不认得」的那把尺子 = 已圈块名在前，场景位置词在后。

    顺序有意义：候选项按这一份列，客户先看见的是自己画的那几块，其次才是清单里的位置词。
    """
    words = drawn_region_names(draft)
    for w in place_words():
        if w not in words:
            words.append(w)
    return words


#: 客户说区域时的指示词与后缀 —— 剥掉它们才剩下「那块地方叫什么」这一层。
#: 「那条通道」「这块区域」里真正有信息量的只有「通道」，硬要客户说全名
#: （「广场步行通道」）就是把界面画的东西当成客户该背的东西。
_REGION_FILLERS = ("那个", "那条", "那块", "这片", "这块", "那里", "这里", "一段", "一处",
                   "区域", "地方", "范围", "位置", "那块地", "的", "那", "这", "个", "条",
                   "块", "片", "处", "面", "里", "内", "边", "侧")


def _region_cores(spoken: str) -> list[str]:
    """每一小段话的首尾指示词剥掉后的核心，**原话也一起留着**当第二个候选。

    只剥首尾：这张表里有「内」「里」「面」「边」这些单字，整串替换会把客户自己起的名字改坏 ——
    11-26 现场：圈好的那块叫「室内走廊」，客户原话说「室内走廊」，被剥成「室走廊」之后
    谁也不挨着谁，于是反问一句「你说的是哪一块」。原话留着，全等和子串两条路都还在。
    """
    fillers = sorted(_REGION_FILLERS, key=len, reverse=True)
    out: list[str] = []
    for part in _region_parts(spoken):
        raw = part.strip()
        core = raw
        while True:
            hit = next((f for f in fillers
                        if len(core) > len(f) and (core.startswith(f) or core.endswith(f))), None)
            if not hit:
                break
            core = (core[len(hit):] if core.startswith(hit) else core[:-len(hit)]).strip()
        for cand in (core, raw):
            if len(cand) >= 2 and cand not in out:
                out.append(cand)
        if not out or out[-1] not in (core, raw):
            out.append(raw or core)
    return out


def _region_longest_slice(core: str, names: list[str]) -> list[str]:
    """说法整串对不上时，退一步找**最长的那一截**能对上的块。

    客户嘴里的区域常夹着时间、条件、动作：「走廊晚上」「店门口那块空地」，整串去比块名
    谁也不含谁。这里不建时间词表（那是把宏视刚撤掉的码表捡回来），只按块名本身找最长交集：
    「走廊晚上」里最长能落进某块名的是「走廊」→ 室内走廊。截断到两个字以下就不找了，
    再短就成了拿「区」「口」这种字去撞名字。
    """
    best_len, hits = 0, []
    for i in range(len(core)):
        for j in range(i + 2, len(core) + 1):
            slice_ = core[i:j]
            found = [w for w in names if slice_ in w]
            if not found:
                continue
            if len(slice_) > best_len:
                best_len, hits = len(slice_), list(found)
            elif len(slice_) == best_len:
                for w in found:
                    if w not in hits:
                        hits.append(w)
    return hits


def region_candidates(spoken: str, draft: dict) -> list[str]:
    """这句说法挨上了哪几块。

    **先认客户自己圈的块；块名对上了，就不再把清单里的位置词当另一个候选。**
    这条先后是有内容的：客户圈了「店门口桌椅区」，说「店门口桌椅区」时它同时含位置词
    「门口」——把「门口」也算成一个候选，就成了「你指的是哪一块？」，而客户说的就是那一块，
    问它是拿一个已经确定的答案去反问。反过来，说法对不上任何块时才落到位置词，
    那是清单里本来就认得的地方，配出来照样能用。
    """
    hit: list[str] = []
    boxes = drawn_region_names(draft)
    for core in _region_cores(spoken):
        for w in boxes:
            if len(core) >= 2 and (core in w or w in core) and w not in hit:
                hit.append(w)
    if not hit:
        for core in _region_cores(spoken):
            for w in _region_longest_slice(core, boxes):
                if w not in hit:
                    hit.append(w)
    if hit:
        return hit
    for core in _region_cores(spoken):
        for w in place_words():
            if len(core) >= 2 and (core in w or w in core) and w not in hit:
                hit.append(w)
    return hit


def region_spoken_phrase(spoken: str, draft: dict) -> tuple[str, list[str]]:
    """客户这句话里指的那块（**原话**的一段）与它挨上的块名。

    为什么不能拿 ``region`` 那一格去数撞了几块：模型经常把「人行道」直接写成
    「店前砖铺人行道、底商前人行道」两块全名 —— 于是「一个说法撞上好几块」这个事实，
    在反问判据看到之前就没了（11-30 实测：这样一句绑上了两块，一句没问，而客户从没
    做过这个选择）。判据要落在客户说过的话上，不是模型改写后的值上。

    先按整段说法比（全等/互为子串），对不上再退到**最长那一截**（沿用
    :func:`_region_longest_slice` 的思路，但不建时间词表、不建地名表）；切片最长只取到
    12 个字，再长就只是把整句拖进循环。
    """
    boxes = drawn_region_names(draft)
    if not boxes:
        return "", []
    for core in _region_cores(spoken):
        hit = [w for w in boxes if len(core) >= 2 and (core in w or w in core)]
        if hit:
            return core, hit
    best: tuple[str, list[str]] = ("", [])
    for core in _region_cores(spoken):
        for i in range(len(core)):
            for j in range(i + 2, min(len(core), i + 12) + 1):
                seg = core[i:j]
                hits = [w for w in boxes if seg in w]
                if len(hits) > len(best[1]) or (
                        len(hits) == len(best[1]) and len(seg) > len(best[0])):
                    best = (seg, hits)
    return best


#: 客户嘴上**指着画面上某一处**说的那些写法。判据落在"指示词 + 处所词"这一组合上，
#: 不是句中有「那」就算：「那个人出现就提醒」里那个「那」指的是人，问一句「按整张画面
#: 算吗」就成了莫名其妙（与 :func:`_region_parts` 那把剥指示词的尺子同一族）。
_REGION_POINTING_RE = re.compile(
    "(?:这|那|该)(?:一)?(?:块|片|处|带|角|侧|边)|"
    "(?:这|那|哪|什么)(?:个|处)?(?:地方|位置|区域|范围|空地|门口)|"
    "(?:画面上|图上|镜头里)(?:那|这)?(?:一)?(?:块|片|处|区域)")
#: 客户已经自己表过态的那几种说法：整张画面都行，就不必再问一遍
_WHOLE_FRAME_WORDS = ("整个画面", "整张画面", "全部画面", "整幅画面", "画面全部",
                      "不限区域", "不分区域", "所有区域", "哪里都行", "都可以", "整场")


#: 「这个时间段」「那段时间」「这段时间内」——说了要限时间，却没给钟点。
#: DEV S-060「这个时间段内不用通知我」期望是**追问钟点**（不是问要盯什么，也不是做不到）。
_TIME_POINTING_RE = re.compile(
    r"(?:这|那|同一个|同样)(?:个|段)?(?:时间段|时段|时间|钟点)"
    r"|(?:这段|那段)(?:日子|期间)|同一时段")


def time_pointing(text: str) -> bool:
    """这句是不是指着一段时间却没说钟点。命中的话，该问的是「几点到几点」。

    只认**指示代词 + 时间**这一形状：「晚上有人提醒我」里已经有钟点，不算；
    「工作日早上」也没有指示代词，走的是另一条（当场问要盯什么）。
    """
    return bool(_TIME_POINTING_RE.search(str(text or "")))


def region_pointing(text: str) -> bool:
    """这句是不是在指画面上某一处（「那块空地上」「这个位置」「图上那片」）。

    为什么要有这一把：模型会把没把握的位置**整格丢掉**（12-08 本机实测「那块空地上有人
    出现就提醒我」回的 ``region=null``），于是"草稿里有没有区域"这件事看不出客户其实指了
    一处 —— 判据挂在草稿上就永远不触发，那句「按整张画面都算吗」一次也没问过。
    """
    s = str(text or "")
    if any(w in s for w in _WHOLE_FRAME_WORDS):
        return False
    return bool(_REGION_POINTING_RE.search(s))


def region_known(spoken: str, draft: dict) -> bool:
    """说出来的这块，是不是清单里认得出的某一块（可以是好几块，用顿号/逗号/「和」分开）。

    两条规则，都不需要模型：
    - 剥掉指示词后的核心与某块名**互为子串**（至少两个字）就算同一个地方 ——
      「那条通道」认得「广场步行通道」；
    - 每一部分都要有归属：「步行通道和那块空地」里后半截谁也不认，整句就还是当没认出来
      （认下来就是替客户把地方换了）。
    """
    parts = _region_parts(spoken)
    if not parts:
        return False
    return all(region_candidates(a, draft) for a in parts)


def _region_parts(spoken: str) -> list[str]:
    """把嘴上说的区域切成「几块」：顿号逗号分号斜杠，以及中文里那几个连接词。

    分隔符里必须有「和/及/与/跟」：不切的话「门口和那块空地」是一整串，而它包含
    「门口」，就会被当成认得出 —— 后半截谁也不认，客户指的其实是一个画面里没有的地方，
    这种认下来比反问一句更糟（配出来的区域是他没说的另一块）。
    """
    parts = [x.strip() for x in re.split(r"[、，,;；/]|以及|和|及|与|跟", str(spoken or "")) if x.strip()]
    return parts


def match_region_name(spoken: str, draft: dict) -> str | None:
    """把客户说的那块换成清单里的原词（认得出才换，换不出就原样留着）。

    换原词不是为了好看：``region`` 这一句要原样附加给视觉模型（「优先关注该区域」），
    写「步行通道」和写「广场步行通道」指的是同一块，但后者与界面上那个框、与回包里的
    ``regions[].name`` 是同一个字符串，客户对得上。
    """
    parts = _region_parts(spoken)
    if not parts or not region_known(spoken, draft):
        return None
    hit: list[str] = []
    for a in parts:
        cands = region_candidates(a, draft)
        if len(cands) != 1:
            return None          # 拿不准就不换：这一句留给「是哪一块」那一问去解决
        if cands[0] not in hit:
            hit.append(cands[0])
    return "、".join(hit)


def _spoken_region_collides(ext: dict, draft: dict) -> bool:
    """这一句客户自己说的那块，是不是同时挨上了好几块画好的框。

    是的话**不能用规则绑定去覆盖 ``region`` 那一格**：绑定是模型替客户挑的（他只在嘴上说了
    「人行道」），一覆盖，「撞了好几块」这个事实在反问判据看到之前就没了 —— 下一屏直接把
    模型的选择当成客户的选择发出去。判据和 :func:`ambiguity_kind` 里 ``ASK_REGION_MULTI``
    那一条是同一把尺子（按客户说法的每一小段数块，不是按模型改写后的全名）。
    """
    said = str(ext.get("region") or "").strip()
    return bool(said) and any(len(region_candidates(p, draft)) > 1
                              for p in _region_parts(said))


def region_guide(draft: dict | None, text: str = "") -> str:
    """段1 建议「这条只盯一处更准」时，这一屏该给哪一支引导。

    回 ``"box"``（这台圈过块 —— 把那几块指给他问是哪一块）/ ``"draw"``（一块都没圈 —— 教他先框
    一块）/ ``""``（不引导）。12-13 缺口①：以前这一问只在**客户自己说了位置**时才出现，于是
    「狗跑出院子了」「全景里有人就报」这类句子直接跳去问时段，客户拿到的是「按整张画面设的」，
    没人告诉过他可以框一块。

    四条判据没有一条是猜客户说了什么：
    ① 「该不该限定在一处」由**模型答**（段1 的 ``needs_region``，过 :func:`sanitize_intent`
       的值域闸，只有真 ``true`` 才算），代码不认「全景 / 院子 / 货架前」这些字；
    ② 这句已经落成某一处时让路：``region`` 有值、``region_guess`` 有值、或这句本来就点了一处
       （``place_said`` / 原话里的「那块」那类指示词）—— 那是「是不是这块」与「落不成范围」
       那几问的活儿，同一件事不问两遍；
    ③ 他答过「整张画面都算」或「我先去圈一块」后不再劝（与 12-08 那条同一口径）；
    ④ 这句**得真带进一条要盯的规则**：光设时段、光答上一问的那种句子，劝他框区域是不相关的一步。
    """
    d = draft or {}
    if not d.get("region_hint") or d.get("region_whole_ok") or d.get("region_draw_first"):
        return ""
    if str(d.get("region") or "").strip() or d.get("region_guess"):
        return ""
    if str(d.get("place_said") or "").strip() or region_pointing(str(text or "")):
        return ""
    if not rule_labels(d.get("focus_events")):
        return ""
    return "box" if drawn_region_names(d) else "draw"


def ambiguity_kind(draft: dict, text: str = "", place: str = "") -> str:
    """下一个该追问的歧义类；空串表示没有歧义（或该问的已经问完）。

    ``text`` 是用户那句原话，只有数量那一问用得到：模型会把「几个人聚集」洗成
    「人员聚集出现」——标签里一个准数都没有，光看草稿就永远不触发追问（12-07 复跑
    照出的两条都是这个形状）。其余几问仍只看草稿，免得把"该问什么"变成看措辞猜。

    ``place`` 是新链路（`ALARM_INTENT_V2` 开着）答出来的位置词：自 12-12 定「对象进写法、
    地点进区域」之后，写法里不再有地点，光看草稿和字面就看不出这句其实指了一处 ——
    传进来让「按整张画面都算吗」那一问也认得出这种句子（不另写第二份句子，见 ASK_REGION_WHOLE）。
    """
    if (not draft.get("focus_events") and not draft.get("mute_events")
            and not draft.get("mute_abstract")):
        # 这句**指了一处、还没说对象**（「看好那边那块」「我只想看这块」「关注院子大门那一块」）：
        # 先让他把那一处落地（是哪一块 / 要不要按整张画面），再问要盯什么。
        # 排在对象那一问前面是 12-12 定的：这几句缺的不是"要盯什么的清单"，是一个能指的落点 ——
        # 先问对象就把他们推到了那串通用清单上（DEV 表里那 4 句屏上只有清单、没有原因）。
        # 他已经答过「整张画面都算」时不再拦（同 12-08 那条：会连着问第二遍）。
        if (bool(place) or region_pointing(text)) and not draft.get("region_whole_ok"):
            return ASK_REGION if drawn_region_names(draft) else ASK_REGION_WHOLE
        return ASK_EVENTS
    # 我方替他起的写法（转写/按姿态推断）：先让他点一下头，再问区域、数量、时段。
    # 这一条排在最前是 12-09 他拍的：「有人在门口踩点」以前直接挂上「门口出现人员」就去问
    # 几点到几点，对象那一格只在 note 里念了一句 —— 他答完时段回来，那条猜测已经是规则了。
    # 判据挂 ``approximate``（:func:`guided_downgrade` 落的，只装「这条不是原话」那几条），
    # 客户自己说出来的写法永远不进这一格，所以不会凭空多问一句。
    if draft.get("approximate") and not draft.get("label_ok"):
        return ASK_LABEL
    # 场景不再追问（11-26 他拍的）：宏视那份 237 条语料里提到「场景」的只有 3 条，
    # 而那 3 条要的都是「直接设 + 回显确认」，没有一条要求先问清场景。
    # 场景这一格仍由模型按画面填、仍在契约里、推荐表照旧跟着它走 —— 只是不再当必要提示。
    region = str(draft.get("region") or "").strip()
    # 没提区域是合法选择（整个画面都管），只有「提了但对不上认得出的位置」才问 ——
    # 认得出 = 清单位置词，或客户自己圈的那几块（11-26 现场：说「步行通道」被问「哪块」）
    if region and not region_known(region, draft):
        # 圈过块 → 在他那几块里问「哪一块」；一块都没圈 → 没有可问的块，改问「按整张画面
        # 都算可以吗」（12-08 他拍的）。以前这里念的是「认得出的位置有：商铺、门店、门口…」
        # 那 13 个清单词，可这台设备连一块都没圈，念清单等于让他围着一份画不出来的名单打转。
        if not drawn_region_names(draft):
            if draft.get("region_whole_ok"):
                # 他上一轮已经答过「整张画面都算」：这一格不再拦，但该问数量还得问 ——
                # 在这里 return "" 会把后面几问一起跳过（12-08 自己写错过一次）
                pass
            else:
                return ASK_REGION_WHOLE
        else:
            return ASK_REGION
    # 位置对得上客户画好的某一处（新链路记的 `region_guess`）：问一句「是这块吗」。
    # 排在"整格丢了"那条之前 —— 有块可指时不该退化成让他自己描述位置。
    if (not region and (draft or {}).get("region_guess") and drawn_region_names(draft)
            and not draft.get("region_whole_ok")):
        return ASK_REGION
    # 模型把没把握的位置**整格丢了**（本机实测「那块空地上…」回 region=null）：那种句子
    # 从草稿上看不出歧义，只能看原话 —— 客户在指某一处、而这台一块都没圈，同样问那一句。
    if (not region and text and (region_pointing(text) or place)
            and not drawn_region_names(draft) and not draft.get("region_whole_ok")):
        return ASK_REGION_WHOLE
    # 客户一个地点都没说、而段1 那一格说这条最好限定在一处（12-13 缺口①）：有块可指就问是哪一块，
    # 一块都没圈就教他先框一块。两支都**复用现成的那一问**（候选与点选落草稿的通道一字不动），
    # 只有措辞分开 —— 他没说过位置，就不能问「您说的那一块」。判据与让路见 :func:`region_guide`；
    # 这里不 return 空串，答完这一问该问数量照旧要问（12-08 那条「链式追问要 fall through」）。
    _guide = region_guide(draft, text)
    if _guide == "box":
        return ASK_REGION
    if _guide == "draw":
        return ASK_REGION_WHOLE
    # 一句说法同时挨上客户自己圈的两块（「通道」撞上「广场步行通道」和「货运通道」）：
    # 这不是认不出，是认得出好几个 —— 问一句「画面里这几块你指哪一块」，
    # 框本来就在图上标着名字，客户点一下就完事，比让他把全名说全讲道理
    if region and any(len(region_candidates(a, draft)) > 1 for a in _region_parts(region)):
        return ASK_REGION_MULTI
    # 数量没给准数：这一问放在事件与区域之后，一次运行只问一个歧义的口径不动（11-26 定的）。
    # 判据同时看草稿标签和原话：只看其中一头都会漏（标签会被模型洗干净，原话有时没写量词）。
    # 「给了准数就不问」这一条对两头都成立：客户说「人群聚集超过5个」，标签是「人群聚集」
    # 也不算没准数 —— 只豁免原话那一头会凭空多问一句（12-07 补「人群」时照出来的）。
    if (vague_count_labels(draft) or (text and is_vague_count(text))) \
            and not re.search(r"超过\s*\d+|至少\s*\d+|不少于\s*\d+|\d+\s*个以上", text):
        return ASK_COUNT
    return ""


def _ask_values(lang: str, names: dict[str, list[str]]) -> dict[str, str]:
    """问话里那几格清单：中文屏用顿号念规范值，英文屏用逗号念显示名。

    英文句子中间夹一串汉字，客户读到的是「这句没听懂」而不是「这些是选项」；显示名表里
    没有的词仍回规范值 —— 不为没校对过的词编名字（与 :func:`display_of` 同一条判据）。
    """
    if base_lang(lang_of(lang)) == "en":
        return {k: ", ".join(display_of(v, lang) for v in vs) for k, vs in names.items()}
    return {k: "、".join(vs) for k, vs in names.items()}


def ask_question(kind: str, lang: str = "", draft: dict | None = None,
                 text: str = "") -> str:
    """追问那句话：正文在编排台上（``understand`` 结点的三个追问格），清单由程序现填。

    ``lang=en`` 时先取同一格子的 ``.en`` 那一份，取着为空（业务没填或清空）就回退中文格 ——
    宁可回中文，也不要发一句没人写过的英文。其余语言直接走中文格：那 11 种语言没有校对过
    的句子，机翻一句发给客户算我方拔高，不是我方能力。
    候选值（``ask_options``）任何语言都不翻译，它同时是 :func:`apply_choice` 精确比对的键。

    ``text`` 是这句原话，只有数量那一问用得到：候选是从这句话里推的，
    推不出一个数字时问句不能再写"可以点下面一个"（判据见 :func:`count_options`）。
    """
    if kind == ASK_EVENTS:
        # 这句只缺对象（时段/位置都说了）：有联想才给一条默认再征询，不重念清单。
        # 线上那一档（五格同屏）走的是这一处，`slot_prompt` 管逐格那一档 —— 判据同一份
        _c = _object_default(draft, text)
        if _c:
            return ui_text("ask_object_default", lang, default=str(_c[0]))
    names = {"events": supported_events(),
             "scenes": supported_scenes(),
             "places": place_words()}
    label_tail = ""
    if kind == ASK_COUNT:
        what, unit = count_subject(text, draft)
        opts = count_options(text, draft)
        pair = count_range_pair(text, draft) if opts else []
        if pair:
            # 缺口②：给的是区间而不是一个数 —— 这一屏不再问「按几{unit}算」，而是把那两条
            # 念给他并让他点一条先设头一条（候选没被设置中心关掉时才走这支，判据见
            # :func:`count_range_pair` 与 UI_TEXTS["ask_count_split"] 那两段注释）
            return ui_text("ask_count_split", lang, low=pair[0], high=pair[1], unit=unit)
        return ui_text("ask_count" if opts else "ask_count_manual", lang, what=what, unit=unit)
    if kind == ASK_LABEL:
        # 问话里念的那条写法必须就是下面那排按钮里的那几条：两份名单并排客户对不上号
        # （11-26 区域那一问照出来的同一条毛病）。
        names["label"] = [str(x or "").strip() for x in (draft or {}).get("approximate") or [] if str(x or "").strip()]
        # 选项**前面**那句误判提醒（12-09 他这条链）：只落在 DEV 预期结果列点过名的那些族上，
        # 其余写法一个字节都不变 —— 钉问句正文的基线测线读的就是这个「不变」。
        label_tail = misread_note(names["label"], text, lang,
                                  (draft or {}).get("misread_hits"),
                                  word=str((draft or {}).get("change_said") or ""))
    if kind == ASK_REGION_MULTI and draft is not None:
        # 「是哪一块」那一问里，{places} 必须是**撞上的那几块**：客户刚说过这个说法，
        # 再把整个清单重念一遍等于没听他说话（候选项那边已经是这个口径，问话不能是另一份）
        hit: list[str] = []
        for a in _region_parts(str(draft.get("region") or "")):
            for w in region_candidates(a, draft):
                if w not in hit:
                    hit.append(w)
        if hit:
            names["places"] = hit
    if kind == ASK_REGION and draft is not None:
        # 客户圈过块，这一问就只能在**他圈的那几块**里问。念场景清单的位置词是在告诉客户
        # 「没找到」，而候选项里摆的本来就是那几块 —— 问话与候选不是同一份东西，
        # 客户读到的是两句不同的话，这一问就成了死信（11-26 他照出来的那条）。
        boxes = drawn_region_names(draft)
        guess = [g for g in (str(x) for x in ((draft or {}).get("region_guess") or [])) if g in boxes]
        if guess:
            # 12-12 定案「对象进写法、地点进区域」的下半句：这句的位置**对得上某一处**时，
            # 既不闷声绑上（那是替他决定），也不空问「在哪一块」（我们已经有一个候选了）。
            # 直接把那块指给他看、问一句是不是这块 —— 与「一块都没圈时劝他先圈一块」是同一种句式，
            # 只差有没有块可指，所以两支都用问句，不用各自的规则。
            place = str((draft or {}).get("place_said") or "").strip() or guess[0]
            return ui_text("ask_region_guess", lang, place=place, name="、".join(guess))
        if boxes and region_guide(draft, text) == "box":
            # 缺口①那一支：客户这句没点位置，是段1 建议限定在一处。老那句「您说的这一块，
            # 在您圈好的这几块里对不上是哪一块」在这里是**说错话** —— 他没说过位置，
            # 也没什么对不上；候选仍是那几块 +「不区分区域」（见 ask_options）。
            return ui_text("ask_region_box_hint", lang, places="、".join(boxes))
        if boxes:
            kind = ASK_REGION_BLOCKS
            names["places"] = boxes
    if kind == ASK_REGION_WHOLE and region_guide(draft, text) == "draw":
        # 同一支的另一头：一块都没圈 → 这一屏教的是「先框一块、框好再说一句什么」，
        # 而不是「您说的这一块落不成范围」（他没说过这一块）
        return ui_text("ask_region_draw_hint", lang)
    values = _ask_values(lang, names)
    # 拼法与 :func:`api.intent._note` 里那几段同一口径：句子之间一个空格
    # （英文那句不带这个空格就成了 "words.One more thing"）。
    tail = f" {label_tail}" if label_tail else ""
    if base_lang(lang_of(lang)) == "en":
        en = ap.body(ap.FLOW_CONFIG, ap.NODE_UNDERSTAND, f"{kind}.en", **values)
        if en.strip():
            return en + tail
    return ap.body(ap.FLOW_CONFIG, ap.NODE_UNDERSTAND, kind, **values) + tail


def _recommend_option(scene: str) -> str:
    """事件那一问的第一条候选：选中它等于照该场景的推荐表把关注/勿扰一次配齐。

    这串字既是给人看的候选，也是 :func:`apply_choice` 精确比对的键，所以只在一处生成。
    """
    rec = RECOMMEND_TABLE[scene]
    return (f"按「{scene}」的推荐配：关注 {'、'.join(rec['focus_events'])}"
            f"／勿扰 {'、'.join(rec['mute_events'])}")


def ask_options(kind: str, draft: dict, text: str = "") -> list[str]:
    """候选答案，全是从清单/推荐表现出的原词 —— 下面的点选路径按同名精确落草稿。"""
    if kind == ASK_EVENTS:
        # 默认那条只在模型对这句有联想时给；判据与问句同一处（`_object_default`）——
        # 各写一份出现过「问句不再推荐按 X 设、候选还塞着『人员出现』」两份名单
        _c = _object_default(draft, text)
        if _c:
            return _c[:3]
        # 逐条确认那一屏（12-10 他定的「都占屏，候选改模型联想」）：这句本来没说清错，
        # 摆的该是**从他那句联想出来的几条**，不是常见清单 —— 清单不是取值域，
        # 更不该在客户已经说清的时候当成"你要盯的是不是这些"塞给他。
        picked = [str(x or "").strip() for x in ((draft or {}).get("slot_choices") or [])
                  if str(x or "").strip()]
        if picked:
            return picked[:3]
        heads = ([_recommend_option(draft["scene"])]
                 if draft.get("scene") in RECOMMEND_TABLE else [])
        return heads + supported_events()
    if kind == ASK_REGION:
        boxes = drawn_region_names(draft)
        guess = [g for g in (str(x) for x in ((draft or {}).get("region_guess") or [])) if g in boxes]
        if boxes and guess:
            # 对上了某一处 → 那颗排第一（问句里念的就是它），其余块跟后面，最后仍是「整张画面都算」
            return guess + [b for b in boxes if b not in guess] + [NO_REGION]
        # 圈过块就只摆那几块 —— 问话说的是「你圈的这几块里是哪一块」，候选就不能再混进
        # 清单的位置词，否则一句 7 块、下面 21 个按钮，客户对不上号。
        # 没圈过块才摆清单里的位置词（那时它们才是认得出的地方）。
        return (boxes + [NO_REGION]) if boxes else (region_words(draft) + [NO_REGION])
    if kind == ASK_REGION_WHOLE:
        # 没圈过块，候选里就没有「块名」可摆：能点的只有两件事 —— 按整张画面算，或先去圈一块
        return [NO_REGION, GO_DRAW]
    if kind == ASK_DAYS:
        _cur = [str(x) for x in ((draft or {}).get("days") or []) if x]
        if _cur:
            # 客户说过哪几天 → 第一颗是「就这样」，别让他为了往下走而把自己说的清掉
            return [KEEP_AS_SPOKEN, DAY_ALL, "工作日", "周末"]
        return [DAY_ALL, "工作日", "周末"]
    if kind == ASK_MUTE:
        # 「无」永远排第一（不设置是合法答案），后面只跟这句真带上的勿扰项
        now = [x for x in rule_labels((draft or {}).get("mute_events") or []) if x]
        if now:
            # 已经说了哪些不要提醒 → 第一颗是「就这样」，不是「无」
            return [KEEP_AS_SPOKEN, MUTE_NONE] + now[:3]
        return [MUTE_NONE] + now[:3]
    if kind == ASK_COUNT:
        return count_options(text, draft)
    if kind == ASK_LABEL:
        # 候选就是上一轮那排出路（第一条是我方替他起的那条）：问话念的、note 说的、按钮摆的
        # 必须是同一份，客户点哪一条这句规则就按哪一条设。
        return [str(x or "").strip() for x in (draft.get("offered") or []) if str(x or "").strip()]
    if kind == ASK_REGION_MULTI:
        # 撞了几块就把那几块摆出来，别把整个清单再念一遍 —— 客户刚才说的就是这些里的某一块
        hit: list[str] = []
        for a in _region_parts(str(draft.get("region") or "")):
            for w in region_candidates(a, draft):
                if w not in hit:
                    hit.append(w)
        return hit + [NO_REGION]
    raise KeyError(f"没有这一类歧义：{kind}")


def apply_choice(kind: str, answer: str, draft: dict) -> dict | None:
    """点选命中就落草稿并回新草稿；没命中回 ``None``，交自由文本那条路（要打模型）。

    「命中」的判据是**和候选里的某个词一模一样**，不做包含/相似度匹配：这里落的是要存进
    规则的取值，猜错一次就是「用户说要盯宠物、系统配成了盯人」，而这种错在下一屏的
    确认文案里看着完全合理。用户打的是自然语言，那本来就交给意图理解。
    """
    answer = (answer or "").strip()
    if kind == ASK_MUTE:
        # 点「无」= 空表；点某条勿扰 = 加进勿扰并把同一条从关注摘掉
        # （与 `drop_conflicting_focus` 同一口径：同一条不能既关注又勿扰）
        if answer == MUTE_NONE:
            return dict(draft, mute_events=[])
        if answer not in rule_labels((draft or {}).get("mute_events") or []):
            focus = [x for x in ((draft or {}).get("focus_events") or [])
                     if norm_label(str((x or {}).get("label") if isinstance(x, dict) else x or ""))
                     != norm_label(answer)]
            return dict(draft, focus_events=focus,
                        mute_events=list((draft or {}).get("mute_events") or []) + [answer])
        return dict(draft)
    if answer == KEEP_AS_SPOKEN:
        # 照客户自己说的走：一个字不改。记账由调用方在那一步做（slot_answered）
        return dict(draft)
    if kind == ASK_DAYS:
        # 「每天」= 空表（契约里空表就是不设限）；两组走现成展开。
        # 表外说法回 None → 交回自由文本那条路（要打模型），不在这里硬猜。
        if answer == DAY_ALL:
            return dict(draft, days=[])
        days = list(DAY_ALIASES.get(answer, ()))
        return dict(draft, days=days) if days else None
    d = dict(draft, focus_events=list(draft.get("focus_events") or []),
             mute_events=list(draft.get("mute_events") or []))
    # 判重一律按写法（规则可能是对象写法），否则点一下「宠物出现」会把同一条存成两份
    have_focus = set(rule_labels(d["focus_events"]))
    have_mute = set(rule_labels(d["mute_events"]))
    if kind == ASK_EVENTS:
        # 逐条确认那一屏摆的是**模型按客户那句联想的那几条**（`ask_options` 读 `slot_choices`），
        # 比对端必须吃同一份候选 —— 上一版只改了读取端，那颗按钮点下去落不了草稿，
        # 看着像"游标不前进"，实际是"点了没生效"（同一事实两个出处那条老规矩）。
        _assoc = [str(x or "").strip() for x in ((draft or {}).get("slot_choices") or [])
                  if str(x or "").strip()]
        if answer in _assoc:
            d["focus_events"] = [answer]
            return d
        if answer in supported_events():
            if answer not in have_focus:
                d["focus_events"].append(answer)
            return d
        hit = next((s for s in RECOMMEND_TABLE
                    if answer == _recommend_option(s)), None)
        if hit and not d["focus_events"] and not d["mute_events"]:
            rec = RECOMMEND_TABLE[hit]
            d["scene"] = hit
            d["focus_events"] = [e for e in rec["focus_events"]
                                 if e in supported_events()]
            d["mute_events"] = [e for e in rec["mute_events"]
                                if e in supported_events()]
            return d
        return None
    if kind == ASK_COUNT:
        # 点的是「至少 5 个」这种整句，落的是阈值而不是清单里的词：猜错一次就是
        # 客户配了「超过 3 个」却按 5 判，屏上还看不出异样。回 None 让它走模型那一路。
        return None
    if kind == ASK_LABEL:
        offered = [str(x or "").strip() for x in (draft.get("offered") or []) if str(x or "").strip()]
        if not answer or answer not in offered:
            return None      # 他打的是另一句话，不是这排里的写法 → 交模型重抽
        # 换说法那一步在 ``steps._swap_if_choice`` 已经做过了（这句 ∈ 上一轮 offered）：
        # 这里只补两件事 —— 把点中的那条放回关注（转写那条一直落在关注这一侧，
        # 见 :func:`guided_downgrade`），以及记下「这一问他答过了」，下一屏问时段而不是再问一遍说法。
        if answer not in have_focus and answer not in have_mute:
            d["focus_events"].append(answer)
        d["label_ok"] = True
        return d
    if kind == ASK_REGION:
        if answer == NO_REGION:
            d["region"] = None
            return d
        if answer in region_words(d):
            # 用 region_words 而不是 place_words：候选项里已经排进了客户自己圈的那几块，
            # 判据还停在清单上，点那块名字就等于没点
            d["region"] = answer
            return d
    if kind == ASK_REGION_WHOLE:
        if answer == NO_REGION:
            # 他点了「整张画面都算」：这一格按全局算，并且**同一会话不再问第二遍**
            # （记在草稿级内部键上：不进提示词、不进对客 config、不存进规则）
            d["region"] = None
            d["region_whole_ok"] = True
            return d
        if answer == GO_DRAW:
            d["region_draw_first"] = True
            return d
    if kind == ASK_REGION_MULTI:
        # 撞选的那几块 = 这句原话挨上的块，也是模型替客户挑的那几块
        collide = region_candidates(str(draft.get("region") or ""), d)
        if answer == NO_REGION:
            d["region"] = None
            return _retarget_block_bindings(d, collide, None)
        if answer in region_words(d):
            d["region"] = answer      # 撞了两块时客户点的那一块就是唯一解，直接落原词
            return _retarget_block_bindings(d, collide, answer)
    return None


#: 模型自造的去标识占位符。``[[…]]`` 这个形状是我们 PIA 那条链的约定
#: （``pia_pii.py`` 里 ``[[{标签}#{序号}]]``），告警链路根本没有保险箱，还原不了。
PLACEHOLDER_RE = re.compile(r"\[\[[^\[\]]{1,24}\]\]")
#: 替换词而不是直接删：删掉会留下读不通的残句。11-25 抓到的真句子里就有这种——
#: 「可把需求改为“[[住址#1]]里有人出现时通知我”」直接删成「“里有人出现时通知我”」，
#: 语法断了，而客户看到的是一句没头没尾的话，比看到占位符更难查。
#: 中英两版：句子是拉丁字母就用英文词，否则用中文 —— 判据看文本本身，不看 lang 入参，
#: 因为模型可能用任何语言写这句（lang 为空时它照常用中文）。
PLACEHOLDER_FILLS = ("该区域", "the area")


def _fill_for(text: str) -> str:
    """按句子本身是中文还是拉丁字母选替换词。"""
    return PLACEHOLDER_FILLS[1] if re.search(r"[A-Za-z]{4,}", text) \
        and not re.search(r"[一-鿿]", text) else PLACEHOLDER_FILLS[0]


def deplaceholder(text: str) -> str:
    """把模型自造的 ``[[…]]`` 占位符从要发给客户的句子里去掉，并把句子补回读得通。

    为什么必须有这一道：11-25 在宏视 ECS 上查另一件事时撞见四条真回包，建议句里写着
    ``[[住址#1]]``、``[[住址#1]]人员出现``，而**全库输入里一个 ``[[`` 都没有** —— 是模型
    自己抄了我们内部的去标识写法（``pia_pii.py`` 那个 ``[[{标签}#{序号}]]`` 约定，
    告警链路根本没有保险箱，还原不了）。这类东西进的是客户直接看的那句话，不是日志。
    提示词里已经加了禁止一条，但模型听话程度不可保证，所以这道清洗是**不依赖来源的兜底**：
    不管是模型抄的、上游带来的、还是以后哪个模板漏替换，出口这一关都得把它去掉。

    三步，顺序不能换：

    1. 先替换成有意义的词（「该区域」），这样 ``“[[住址#1]]里有人出现”`` 变成
       ``“该区域里有人出现”``，句子结构还在；
    2. 再把「整项只剩这个替换词」的引号项连着前面的顿号/后面的「或」一起摘掉 ——
       ``例如“人员出现”“该区域”或“人员在门口停留”`` 里那一项是空壳，留着比删掉更怪；
    3. 最后收残迹：空引号、叠标点（``。。``/``，。``/``、。``），以及引导词后面
       已经没内容的半句（``；建议改为“该区域”或“该区域”。`` 摘完两项要整条去掉，
       不能留一个「；建议改为。」）。
    """
    if not isinstance(text, str) or not text:
        return text or ""
    if not PLACEHOLDER_RE.search(text):
        return text
    fill = _fill_for(text)
    out = PLACEHOLDER_RE.sub(fill, text)
    # 空壳项 = 引号里只剩替换词的那一项。按完整词匹配，不能用字符类（那样只吃掉一个字）
    whole = "|".join(re.escape(f) for f in PLACEHOLDER_FILLS)
    shell = rf"[“\"'](?:{whole})[”\"']"
    for _ in range(3):
        # 顿号绑在空壳项前面，一起摘；「或」是后面那一项的引导词，留着，
        # 否则 ``“A”“该区域”或“C”`` 摘完会变成没有连接词的 ``“A”“C”``。
        out = re.sub(rf"[、，]\s*{shell}", "", out)
        out = re.sub(shell, "", out)
    # 摘完剩下的孤立连接词（``建议改为“该区域”或“该区域”`` → ``建议改为或``）：
    # 只在它后面已经没有内容时才收掉
    out = re.sub(r"\s*(?:或|和|以及)\s*(?=[。！？；]|$)", "", out)
    out = re.sub(r"(?:\s*(?:或|和|以及)\s*){2,}", "或", out)
    # 第 3 步：收残迹
    out = re.sub(r"[“\"']\s*[”\"']", "", out)
    for _ in range(3):
        out = re.sub(r"([。，、；：])\s*(?:[。，、；：]\s*)+", r"\1", out)
        out = re.sub(r"[，、；]\s*([。！？])", r"\1", out)
        # 引导词后面已经什么都没有了（``；建议改为“该区域”或“该区域”。`` 摘完两项）：
        # 连前面那个分号一起摘掉。只匹配「引导词紧贴标点或结尾」这种，中间有真内容的
        # 半句（``例如晚上8点后``）一律不碰 —— 那不属于本次要收的残迹。
        out = re.sub(r"[；,]?\s*(?:例如|比如|建议改为|可改为|可改成)[，、：]?\s*(?=[。！？；]|$)",
                     "", out)
    out = out.strip("；，、 ").strip()
    out = re.sub(r"\s{2,}", " ", out).strip()
    # 整句被摘空了（原文就只有一个带占位符的例子，如 ``“[[住址#1]]”``）：退回最小改动
    if not re.search(r"[\w一-鿿]", out):
        out = re.sub(r"\s+", " ", PLACEHOLDER_RE.sub(fill, text)).strip()
    return out


def scrub_outward(obj: Any) -> Any:
    """对外那份数据里**每个字符串**过一遍 :func:`deplaceholder`（递归，键名与结构不动）。

    为什么在出口整体扫、不在各句的拼装处逐个套：接口二的建议句、归因、``display``、区域说明
    分四处拼，接口一的 ``reply``/``confirm_text``/``clarify.question``/``note`` 又是四处，
    漏一处就是漏一条真回包 —— 而 11-25 撞见的那四条本来就出自不同出口。
    收在出口只有一道关，且和「哪些字段发给客户」这件事同一层。

    值域不受影响：清洗只动 ``[[…]]`` 这一段，而告警链路的正常取值（中文标签、钟点、区域名）
    里不可能有这种写法 —— 全库历史输入实测 ``[[`` 出现 0 次。
    """
    if isinstance(obj, str):
        # 12-13 补一道网：加粗标记（``**词**``）是写提示词时的手劲，漏进对客句子就成了
        # 「要确认它**变了没有**」这种带星号的话。只摘成对的星号，单个星号与 URL 不动。
        return re.sub(r"\*\*(.+?)\*\*", r"\g<1>", deplaceholder(obj))
    if isinstance(obj, dict):
        return {k: scrub_outward(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [scrub_outward(v) for v in obj]
    return obj


#: 「差在哪一层」那句的长度上限：这一句是给终端用户看的短语，超了就整句丢掉。
GAP_MAX_CHARS = 40
#: 出路最多念几条。宏视 11-28 那份测试维度里写的是「提供 2~3 个可行替代方案」，
#: 再多就是一屏选项堆叠，用户照着挑的成本比照着改一句的成本高。
NEAREST_MAX = 3
#: 模型常把两件事写进同一格 ``gap``（实测：「连续行为要跟踪/意图主观模糊」
#: 「连续行为要跟踪；要有人员名单」）。这种写法塞进「（差在X这一层）」里读着像把接口
#: 字段抄进句子 —— 分隔符折成顿号，并列只留前两条，第三条起就已经不是一句人话。
_GAP_SEP_RE = re.compile(r"\s*[/／;；,，]\s*")
GAP_MAX_CLAUSES = 2


def _gap_text(ext: dict) -> str:
    """``gap`` 那一格的形状清洗：折分隔符、截两条、超长整个不要。"""
    clauses = [x.strip() for x in _GAP_SEP_RE.split(str(ext.get("gap") or "")) if x.strip()]
    gap = "、".join(clauses[:GAP_MAX_CLAUSES])
    return "" if len(gap) > GAP_MAX_CHARS else gap


def region_is_the_users_own_words(region, text, boxes=None) -> bool:
    """这一格 ``region`` 是不是**用户自己说过**的说法（或就是他圈好的那几块的块名）。

    实测到的错法（11-29，24 码 × 10 屏）：一句「打烊后有人进店提醒我」里没有任何地点，
    模型把「进店」推断成 ``region=店铺`` / ``店内`` —— 那是它猜的场所，不是客户指定的区域。
    代码拿它去比位置词表，比不中就回一句「你说的这块对不上画面里认得出的位置，指一下是哪一块」，
    而客户从没说过任何一块。发生率 8/240 屏。

    判据只看一件事：这句话里有没有出现过这几个字（空白忽略）。这是**代码核依据**，
    不是拿词表判语义 —— 哪个说法算地点仍归模型，这里只不许它把没被人说过的词冒充成用户指定。
    """
    raw = str(region or "").strip()
    if not raw:
        return False
    names = drawn_region_names({"regions": boxes or []})
    if names:
        # 整串都是客户圈过的块名（界面会把勾选的块名拼进这一格）：那是他自己起的名字
        parts = [p for p in _region_parts(raw) if p]
        if parts and all(p in names for p in parts):
            return True
    t = re.sub(r"\s+", "", str(text or ""))
    return bool(t) and re.sub(r"\s+", "", raw) in t


def _nearest_way_out(ext: dict, lang: str = "", *, with_gap: bool = True,
                     skip: str = "", origins: list | tuple | None = None) -> tuple[list[str], str]:
    """把模型给的出路两格洗成一句可直接发给客户的话；形状不对就当没给（回空）。

    三道闸，前两道只看形状、第三道只看「这条能不能实现」，语义仍归模型 ——
    与 11-24 那次「命中交给模型判、代码校验依据」同一口径：
    ① ``nearest`` 逐条过 :func:`norm_label`（非空、≤12 字、全角折半角）：这些是要用户照着设成
       规则的，写成整句话等于没给出路，而且它和事件标签共用一把尺子，界面上才能直接当候选；
    ② ``gap`` 见 :func:`_gap_text`：宁可少一句解释，也不把模型写的一段说明塞进那一屏；
    ③ 每条候选再过一遍 :func:`way_out_candidate`（绝对距离、前后两帧、持续行为、意图、
       没给准数的数量）。这一道原先只在 :func:`guided_downgrade` 里做，于是「句子里念的」
       和「屏上可点的」两份不一致过：note 列出「人员徘徊」、按钮也是「人员徘徊」，
       而那一类我方根本判不出来（12-09 客户第 4 条）。收在这一处，四条读它的路上都漏不掉。

    11-28 从一条改成最多三条（:data:`NEAREST_MAX`）：模型可以给 ``["人员出现","行人经过"]``，
    老写法给一个字符串照收（下面 ``isinstance`` 那一支），**只有一条时句子与今天逐字相同** ——
    兜底话术与语料期望钉着那句，不能因为支持多条就改掉单条的说法。

    ``with_gap=False`` 是给转写留痕那屏用的：那句已经先用「要判断的是意图/变化/持续动作」
    说清差在哪一层，这一处再挂一遍「（差在…）」就是同一件事念两遍。

    ``skip`` 只把那一条从**句子**里摘掉，返回的 ``labels`` 不动：转写那屏先念了
    「这句我按「人员出现」设的」，出路那句再把它列一遍就是 12-09 客户第 1 条
    「表达不通顺」。按钮仍要带上它 —— 客户点自己那条也是一次正常换说法。

    回 ``(标签列表, 那句话)`` 两段而不是一段：调用方要拿标签去比模型自己那句理由里提过哪些，
    提过的就不再挂一遍。
    """
    # 过闸这一刀收在 :func:`slot_candidates` 里（与逐条确认那一屏共用同一把尺子）；
    # 12-14 起再带上「同根属性轴」那把（origins=这轮已落库的写法，缺省退 ext 里的关注项）
    labels = slot_candidates(ext.get("nearest"),
                             list(origins or []) or list(ext.get("focus_events") or []))[:NEAREST_MAX]
    if not labels:
        return [], ""
    said = [x for x in labels if x != str(skip or "").strip()]
    if not said:
        return labels, ""
    gap = _gap_text(ext) if with_gap else ""
    # 英文那两式是**校对过的常量**，不是本地化那一次调用翻出来的 —— 与追问句那三格
    # ``ASK_*_EN`` 同一个理由：这一屏中英流量都不该多打一次模型，而没经母语者校对的
    # 小语种句子由我方机翻后当成对客文案发出去，才是真没法接。小语种仍走中文式，
    # 由出口那一次本地化整屏一起翻（11-25 那套两道闸）。
    en = base_lang(lang_of(lang)) == "en"
    if skip:
        # 转写那一屏的说法：已存的那条最贴，剩下这几条是**还能换成**什么，
        # 再叫「最接近、而且能设上的」就成了「比刚刚那条更接近」——12-09 第 1 条的另一半。
        tail = f" (because {gap})" if gap else ""
        if en:
            return labels, ("You can also set " + ", ".join(f'"{x}"' for x in said)
                            + f"{tail}.")
        # 12-09 UAT N-010：「差在连续行为要跟踪这一层」读着像内部字段说明。
        # 这一格是接在一排可点写法后面的**为什么**，用「因为」直接说完，别再出现「这一层」。
        tail = f"（因为{gap}）" if gap else ""
        quoted = "、".join(f"「{x}」" for x in said)
        return labels, (f"还能改成「{said[0]}」{tail}。" if len(said) == 1
                        else f"还能改成这几个：{quoted}{tail}。")
    if en:
        tail = f" (because {gap})" if gap else ""
        if len(said) == 1:
            return labels, f"The closest setting we can actually apply is \"{said[0]}\"{tail}."
        return labels, ("The closest settings we can actually apply are "
                        + ", ".join(f'"{x}"' for x in said) + f"{tail}.")
    tail = f"（因为{gap}）" if gap else ""
    if len(said) == 1:
        return labels, f"最接近、而且能设上的是「{said[0]}」{tail}。"
    quoted = "、".join(f"「{x}」" for x in said)
    return labels, f"最接近、而且能设上的有这几个：{quoted}{tail}。"


def intent_said(ext: dict | None, text: str = "") -> str:
    """模型答的「客户到底想设什么」那一小句；没有、过长、或带我方记号时回空串。

    回空串就**不加那一句** —— 宁可不复述，也不要拼一句"您是想设置事件"这种把内部词端给客户的话。
    """
    raw = str((ext or {}).get("intent_said") or "").strip()
    # 模型容易把整句照抄（带着「提醒我」「告诉我」这类话头）—— 那读起来是回声，不是复述
    raw = re.sub(r"(就|再|记得)?(提醒|通知|告诉|报)(我|一声|一下|我一下)[吧呀呢啦啊]?$", "", raw).strip("，,、 ")
    raw = re.sub(r"^[，,。.、\s]+|[，,。.、\s]+$", "", raw)
    if not raw or len(raw) > 24:
        return ""
    low = raw.replace(" ", "")
    if any(tok in low for tok in _INTERNAL_TOKENS):
        return ""
    return raw


def alternatives_block(ext: dict, lang: str = "", *, skip: str = "",
                       with_gap: bool = True,
                       origins: list | tuple | None = None) -> dict | None:
    """「这句做不到」时那 1~3 个能设上的近似说法，从给人念的那一句里拆成**可点的一份**。

    宏视 11-30 确认的接口变更：近似说法与「差在哪一层」以前只活在 ``reply`` 那句话里
    （``最接近、而且能设上的有这几个：「人员出现」「行人经过」（差在连续行为要跟踪这一层）。``），
    他们要能直接渲染成选项，就得有一格结构化的一份，而不是让 APP 去切中文句子。

    三条口径：

    * ``options`` 就是 :func:`_nearest_way_out` 洗过的那几条（≤12 字、≤3 条、全角折半角、
      每条都过得了「能不能实现」那道闸），**与句子里出现的逐字相同** —— 同一份事实只有一处造，
      界面点下去回传的也是这个值；
    * 没有出路可给（模型没填、或全被闸挡下）就回 ``None``，出口按「没有就不给」处理，
      不给一份 ``{"options": []}`` 让对方以为「有这一格、值是空」；
    * ``note`` 是那句独立成句的话（不含模型自己写的理由）：理由已经在 ``reply`` 里了，
      这一格只带「改成什么算行 + 差在哪一层」，界面上想只挂选项、不挂解释，读 ``options`` 就够。

    ``skip`` 与 ``with_gap`` 是给转写那屏的（气泡里已经念过「这句我按X设的」，那一格只补
    **其余**几条），``options`` 不受 ``skip`` 影响 —— 按钮带上那一条，客户点它也是一次正常换说法。
    """
    labels, way = _nearest_way_out(ext, lang, with_gap=with_gap, skip=skip, origins=origins)
    if not labels:
        return None
    return {"note": way, "options": labels}


def unsupported_text(ext: dict, lang: str = "") -> str:
    """「这句不支持」要回的那句话：模型给的理由优先，模型没给就把判不了的那几类念出来。

    兜底那句以前是光秃秃的「当前暂不支持该需求」，用户听完只知道不行、不知道改成什么算行。
    带上 ``ALARM_UNSUPPORTED`` 那份清单之后，宏视删一条不支持类别，这句话跟着变。
    11-23 加了后半句的口径：**能认出的照认，只是这类需求里做不到的那半部分要说清**——
    事件对象本身没有限制，别把「对象不在清单里」写成不支持的理由。
    11-25 再补一层：出路那句话由模型按语义给（``nearest`` + ``gap``，判据见
    :func:`_nearest_way_out`），而不是我方拿「徘徊→人员出现」这种对应表去翻译 ——
    用户的说法是开放集合，还要乘 24 种语言，表维护不动，而且这正是宏视否过的老路。
    """
    reason = str(ext.get("unsupported_reason") or "").strip()
    labels, _way = _nearest_way_out(ext, lang)
    # 模型自己在理由里往往已经写过其中一个近似说法（第 1 条任务就要求它给近似），
    # 重复挂一遍就成了「…建议改为有人出现就提醒我。最接近的是「人员出现」」这种绕口令。
    rest = [x for x in labels if x not in reason] if reason else labels
    way_out = _nearest_way_out(dict(ext, nearest=rest), lang)[1] if rest else ""
    if reason:
        return reason if not way_out else reason + way_out
    if labels:
        return ("这句里的对象或状态我们能认出来，但这句话要的判断方式做不到。"
                + way_out + "照这个说法再讲一遍就能设上。")
    return ("这句里的对象或状态我们能认出来，但这句话要的判断方式做不到，主要是："
            + "；".join(unsupported_notes())
            + "。把这一层去掉、只说画面里要盯什么，就能设上（比如「这个区域有人出现就提醒」）。")


#: 收口那句里「还差哪一格 + 能怎么补」这两截，按追问类给。写在这一处是为了让收口句
#: 和追问句说的是同一件事：追问时问的是「要盯哪一类事件」，收口时不能改口成「说具体一点」。
STOP_PARTS: dict[str, dict[str, tuple[str, str]]] = {
    ASK_EVENTS: {
        "zh": ("，还差的是「要盯哪一类事件」",
               "画面里认得出的说法都行，常见的有「人员出现」「人员进入」「车辆出现」；"
               "照这个再说一句就能设上。"),
        "en": (" - what is still missing is which event to watch",
               " Anything the frame can see works; common ones are \"person detected\", "
               "\"person entering\", \"vehicle detected\". Say one of those and it can be set."),
    },
    ASK_REGION: {
        "zh": ("，还差的是「在哪一块画面」",
               "先在画面上框出那一块，再说一句「在那块里有人就提醒」就行。"),
        "en": (" - what is still missing is which part of the frame",
               " Draw the area on the frame first, then say \"alert me when someone is in that area\"."),
    },
    ASK_REGION_WHOLE: {
        # 这台设备一块都没圈：缺的不是「哪一块」，是一句表态——整张画面算不算
        "zh": ("，还差的是「这条按整张画面都算，可以吗」",
               "回「不区分区域」就按整张画面算；只想盯某一处，先在画面上圈一块再说一句。"),
        "en": (" - what is still missing is whether this rule should cover the whole frame",
               " Answer 'ignore regions' to cover the whole frame; to watch one spot only, "
               "draw an area first and say it again."),
    },
    ASK_REGION_MULTI: {
        "zh": ("，还差的是「这几块里你指哪一块」",
               "框都标在画面上，点一下那一块就行。"),
        "en": (" - what is still missing is which of those areas you mean",
               " The areas are labelled on the frame; just pick one."),
    },
    ASK_LABEL: {
        # 问到上限还确认不下时，收口句得说回同一件事：缺的是「这条按哪个说法设」，
        # 不是又一句「说具体一点」（判据见上面那格注释）
        "zh": ("，还差的是「这条按哪个说法设」",
               "上一轮给的那几个说法点一个就行，或直接说一句你要盯什么。"),
        "en": (" - what is still missing is which wording to set this rule as",
               " Pick one of the wordings offered last round, or say what to watch."),
    },
    "time": {
        "zh": ("，还差的是「哪一段时间」",
               "说个钟点就行，比如「晚上10点到早上8点」；不想限定就回「全天」。"),
        "en": (" - what is still missing is which time window",
               " Give the hours, e.g. \"22:00 to 08:00\"; say \"all day\" if you do not want one."),
    },
}


def stop_text(text: str, turn: int, kind: str = "", lang: str = "",
              way_out: str = "") -> str:
    """问到上限收口那一句：带回客户原话、第几轮、还差哪一格、能怎么补。

    12-07 调试台照出来的是「有人在结账」收到一句跟他说的话毫无关系的通用例子 ——
    模板整个写死，谁问都是那一句。现在：
      ① 客户那句原话进句子（超过 24 字截断，那是给他认自己说的哪句用的，不是复述需求）；
      ② 知道差哪一格就点名那一格，并把**能照着说的写法**给出来（有出路时不再摆通用例子）；
      ③ 什么都不知道才退回那条通用例子；
      ④ 结束的说法（回一句「先不设」）永远在。
    """
    en = base_lang(lang_of(lang)) == "en"
    said = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(said) > 24:
        said = said[:24] + ("…" if not en else "...")
    missing, way = "", ""
    parts = STOP_PARTS.get(kind or "")
    if parts:
        missing, way = parts["en"] if en else parts["zh"]
    head = ui_text("ask_stop", lang, said=said, turn=int(turn or 1), missing=missing)
    if way_out and not way:
        way = way_out
    tail = ui_text("ask_stop_end", lang)
    if way:
        return head + way + tail
    return head + ui_text("ask_stop_generic", lang) + tail


#: 「一张画面看不出来的事」那两类说法（12-07 他拍的：当场拒 + 给可设替代）。
#:
#: 为什么不能按动词一刀切：「人员离开」是八个标准事件之一，说的是人走出去这个**直接看得见**
#: 的动作；「东西不见了」要的是前后两帧比。两者字面只差一个对象，判据必须落在
#: "变化要不要靠两帧"和"意图看不看得见"上，不是落在动词表里。
#:
#: 为什么拦在抽取之前（与绝对距离同一刀）：抽取会把「货架物品被移动」起成一个标签存进配置，
#: 标签一旦成形，后面每一刀都照它走，识别侧每次都给一个没依据的命中 —— 客户看到的是
#: 「配好了并且会报」，那比当场说不行糟得多。
# 环境现象的「X变化」不是这一刀要量的东西（12-10，DEV S-079「光影变化不用报」期望判定是**能**）：
# 说的是画面环境在变，不是"某个目标被挪动"，量它反而把一句正常的勿扰拦在门外。
# 所以量变化类之前先把这一串剥掉；「物品位置变化了」「有变动」这类说的是目标，剥不到，照旧拦。
_ENV_CHANGE_RE = re.compile(r"(?:光影|光线|灯光|天气|气温|树影|云影|水面|背景)变化")


_CHANGE_RE = re.compile(
    # 「被打开」12-10 摘掉：下面那条注释早就写明「打开/开启」刻意不收（后备箱开着 = 状态，
    # 单帧看得见），可「被」这一族里还留着它 —— 同一把尺子自相矛盾，DEV S-087
    # 「门被打开就通知我」期望判定是**能**，撞的就是这一格
    r"被动了|被(?:移动|搬走|拿走|翻|碰|拿|剐蹭|刮蹭|砸)|拿走了?|不见了|消失|缺失|丢失|不见"
    r"|有变动|变动了?|位移|位置变化|变化了?"
    r"|移动了?|动了|动了一下|(?:躺着|趴着|躺卧|卧着|倒下|躺下|倒了)[^，,]{0,3}不动"
    r"|一直?在动|动着|停转|停止运转|停了|停止|停掉"
    # 12-08 审计补的两族（判据还是"要不要靠前后两帧"，不是动词表）：
    # 库里 14 天真落库过 95 条这类标签、盖住 771 轮，其中只有 25 条被上面那些带「被」字
    # 的写法管到 —— 同一个意思，写「物品被拿走」拦、写「拿走包裹」原样存，这就是偏。
    # 12-08 补这一族时把「经过 / 通过 / 路过」一起收了，12-10 对着 DEV 那页复查发现收过头：
    # TC-CORP-S-040「有车辆经过/有车通行通知我」、S-041「路过的人/行人/有人通过都提醒我」、
    # S-059「白天路过的车和人都别推」三行期望判定都是**能** —— 清单里「人员进入 / 车辆离开」
    # 同族，画面里有没有这个主体就是依据，不需要前后两帧。
    # 所以只收**主动把东西挪走**那一族（放/拿/取/扔/丢/搬 + 走/下/上），
    # 「走过 / 跑过 / 穿过」留着（那两个说法本身就在问"有没有人经过这里"，仍是要轨迹）。
    r"|(?:走|跑|穿)过"
    r"|放下|放好|放上|放置|拿起|取走|扔下|丢下|摆上|搬下")
# 补这两族时**刻意没有收**的几种写法，都记在这里，免得下次又当遗漏补进去：
# - 「走进 / 走出」：等于清单里的标准事件「人员进入 / 人员离开」，单帧判得了（12-07 定过）；
# - 「靠近 / 远离」：位置关系（「孩子靠近阳台边缘」），单帧能给出依据；
# - 「搬运」：姿态 + 物体，单帧看得见"人抱着东西"，要判的是"搬"这个意图才做不到的那种；
# - 「打开 / 开启」：状态（后备箱开着）与动作（有人打开）同形，库里这一族最多的是
#   「钱箱开启 / 拔充电枪」（宏视 DEV 真需求 21 轮）—— 那是**清单能力**那条待定的事，
#   不在这一刀里；
# - 裸「递」：会咬「快递 / 快递员」（「递」是「快递」的一半），1342 句真原话里这种撞法
#   不止一处（同 :data:`_SUBJECTIVE_RE` 上面那条「偷」撞「偷懒」的旧账）。
# 偷那一族归"意图判断"而不是"变化"：「有人偷摘果实」要判的是"偷"这个意图，
# 画面能看见的是"有人在摘" —— 宏视测试同学给的说法也正是「只能判断只要有人摘就算」。
# 放在变化那一组还会撞进「偷懒」这种词里（12-07 实测撞上过）。
#: 「单帧看得见、但我方把运动说法压成了出现类事件」那一族（12-13 用户拍板 light 档）：
#: 飞过/掠过/经过/通过/路过 —— 画面里有没有这个主体就是依据，**不需要两帧**，所以绝不塞进上面
#: 那张 `_CHANGE_RE`（那条会挂「单张画面看不出来，要前后两帧比」，对飞机/车辆是假事实）。
#: 走到这里只挂一句**轻说明**（「按『X出现』设——画面里出现 X 就提醒您」），不说两帧。
#: 走过/跑过/穿过（要轨迹那一族）留在 `_CHANGE_RE`，本表刻意不收，两条路各挂各的、互不覆盖。
#: 12-14 改词组扫（V-1 棘轮收编）：这五个词不挨着谁、也不判语义，纯"含不含"——
#: 不必占一把正则尺子（`re.compile`+中文 的计数回到 48，判据见 responsibility_test）。
_MOTION_APPEARANCE_WORDS = ("飞过", "掠过", "经过", "通过", "路过")


def motion_appearance_said(text: str) -> str:
    """这句里有没有「单帧可见的运动词」（飞过/掠过/经过/通过/路过）→ 命中的那个词，否则空串。
    只认形状、不判语义 —— 判「要不要挂轻说明」由调用处看有没有落成出现类事件再定。"""
    s = str(text or "")
    for w in _MOTION_APPEARANCE_WORDS:
        if w in s:
            return w
    return ""


_SUBJECTIVE_RE = re.compile(
    r"偷懒|摸鱼|困人|被困|吵架|打架|聊天|讨论|可疑|鬼鬼祟祟|形迹|故意|意图"
    # 「异常」单独说的时候没有画面标准（N-003 原话），跟着具体对象的（「水面漂浮物」）不受影响
    r"|异常"
    r"|没人陪|孤独|喝醉|受伤|生病|死亡|情绪|偷摘|偷拿|偷走|偷东西|偷窃|在偷|被偷|小偷|贼"
    # 12-08 他定的那条原则：**能落库的必须是能实现的**，推断出来的结果不能当规则存下去
    # （「你也没能落的结果落下去，肯定会被怀疑」）。据此「推断」分两种，只有后一种拦：
    #   姿态/外观推断 —— 单帧看得见（跌倒、吸烟、拿着东西、钱箱开着、画面里只有一个人），
    #     宏视 v3.1 自己改判成「能识别，受精度/条件影响」，是能实现的 → 照旧入库，挂那句精度提示；
    #   交易/过程推断 —— 画面里没有这个事实，只能靠「人站在柜台前」猜 → 不入库，转写成能实现的那条。
    # 「结账」这批属于后一种。只收词组，不收裸「买」：真语料 1461 句里「这个人不像是来买东西的」
    # 那个「买」指的是人不像顾客，不是要判交易（同「偷」撞进「偷懒」那笔旧账）。
    r"|结账|买单|买东西|付款|收款|找零|支付|扫码|刷卡"
    # 12-09 客户照出来的第 2 条：这句里明明是要判意图（踩点）或要判氛围（热闹），
    # 屏上只念了「这句我按人员出现设的」，没说**为什么这句设不了**。两个词都回扫过：
    # 真语料 4 处「踩点」、4 处「热闹」，命中的全是这一族，没有同形字。
    r"|踩点|热闹")

#: 「要看一段时间的连续动作或停留时长」那一族（12-09 他第 4 条：出路里不该出现「徘徊」）。
#:
#: **判据是时长/次数/持续状态有没有被说出口，不是句子里有没有「徘徊」这两个字。**
#: 宏视 652 行语料里「徘徊」命中 3 处：「徘徊了十分钟」期望拒绝并引导，而
#: 「深夜有人在门外徘徊」「楼道里徘徊」两行期望的是**正常解析并推送** —— 裸收这个词
#: 会把后两行拦掉，那是把已定的期望改翻。同理「溜达」（勿扰句，期望正常解析）、
#: 「尾随」（园区出入口，期望正常解析）都不裸收。
_CONTINUOUS_RE = re.compile(
    # 状态动词 + 明说的时长
    r"(?:停留|待|站|停|徘徊|逗留|转悠|排队|守|蹲|逛|溜达|晃|磨)[^，,。]{0,6}"
    r"(?:几分钟|十分钟|一刻钟|一刻|半小时|半个多?小时|一小时|两个小时|两小时|三个?小时|"
    r"几小时|很久|好久|许久|半天|长时间|一段时间)"
    # 明说的时长 + 没走/不动
    r"|(?:十分钟|半小时|很久|半天|长时间|一段时间)[^，,。]{0,4}(?:不动|不走|没走|没离开)"
    # 次数：连续三次、好几趟
    r"|连续[^，,。]{0,4}(?:次|趟|做|动作|重复)|(?:好几|两|三|四五|多)[^，,。]{0,2}趟"
    # 「一直…」后面跟的是持续状态或轨迹，不是「一直有人在门口」那种没时长的说法
    r"|(?:一直|不停地?)[^，,。]{0,8}(?:没走|不走|不动|停着|转来转去|走来走去|来回走|进进出出|跟着)"
    # 群体关系：离群要判分布，单帧给不出依据（宏视语料 237 条里期望就是拒绝+替代）
    r"|离群")

#: 出路候选那一族：**写法本身**声称的是持续行为，就不该由我方推荐给客户照着设。
#: 与上面那把尺子的分工不同 —— 客户自己那么写（「深夜有人徘徊」）走入库 + 精度提示，
#: 我方给的出路必须一眼是能设的，所以这里按裸词拦，不等他把时长说出来。
_PROCESS_LABEL_RE = re.compile(
    r"徘徊|逗留|转悠|溜达|尾随|跟踪|离群|来回走|来回踱|踱步|蹲守|踩点|一直(?:待|停|站|开|亮)")


def process_label(text) -> bool:
    """这个**写法**本身是不是在声称一段持续行为/一个意图 → 不能当我方给的出路。"""
    return bool(_PROCESS_LABEL_RE.search(str(text or "")))


def slot_candidates(nearest: Any, origins: Any = None) -> list[str]:
    """模型 ``nearest`` 那几条联想写法里，**能摆给客户点**的那几份名单（一把尺子一处收口）。

    12-13 补：``slot_choices`` 以前直接抄模型原始 ``nearest``（steps 那一行），于是同一批标签
    两种命运 —— 在「做不到 + 出路」那一屏被 :func:`way_out_candidate` 拦掉，在逐条确认那一屏
    却成了按钮，客户点一下还直接落进 ``focus_events``（实测名单
    ``["人员徘徊","门被打开","离货架两米","门口出现人员"]``：屏上摆出「人员徘徊」「离货架两米」
    两颗）。**同一事实两个出处，一边拦一边放**，拦那一处就白拦。

    12-14 并入 fe-fix 的第三把尺子（重构后的搬运，不再各处各扫一遍）：``origins`` 给这一轮
    **已经落进规则**的那几条写法时，候选把原写法里「没穿/未戴」那层限定丢了就不算同族出路
    （判据见 :func:`drops_attribute`）。现场：「没穿反光衣/工服通知我」屏上曾给「人员出现」
    当降级候选，点上去 = 任何人出现都报。不传 ``origins`` 的读法维持原行为。
    闸收在**写入这一处**：四个读 ``slot_choices`` 的地方（逐条确认的候选、「这句只缺对象」那一屏
    的默认那条、点选落草稿、② 栏那排）自动吃同一份名单，不在读侧各补一遍 —— 筛在两处正是
    「note 念的与按钮摆的不是同一份」那个老毛病的来路。
    这道闸只管**我方推荐**的写法，不碰客户自己那条规则（它在 ``focus_events`` 里，
    取舍仍归 :func:`suspicious_labels` 那一路）。
    """
    raw = nearest if isinstance(nearest, list) else ([nearest] if isinstance(nearest, str) else [])
    origin_list = list(rule_labels(origins or []))
    out: list[str] = []
    for one in raw:
        s = norm_label(one)
        if (s and s not in out and way_out_candidate(s)
                and not (origin_list and drops_attribute(s, origin_list))):
            out.append(s)
    return out


def way_out_candidate(label: str) -> bool:
    """这条写法能不能当我方给客户的出路：四把尺子一把都不许命中。

    与 :func:`suspicious_labels` 的分工要说清：那边量的是**客户自己写下来的那条**，
    命中了也只是转写时摘掉它（客户说「深夜有人徘徊」照旧入库，挂精度提示那一行）；
    这边量的是**我方推荐出去的写法**，推荐了就等于我方声称它一定能设上，
    所以「徘徊」这种裸词在这里要拦，不等客户把时长说出来。
    """
    return not (distance_said(label) or unreadable_change(label)[0]
                or is_vague_count(label) or process_label(label))


#: 「没穿/未戴」那层限定的形状：否定字后面（最多隔一个字）跟着穿戴那类字。
#: 用字表 + 相邻判，不用 `re.compile` —— R5 那条棘轮钉的是「中文正则尺子只减不增」
#: （`tests/responsibility_test.py`，基线 48），这一族要收的是**同一形状的判定**，
#: 与该文件里既有的 :data:`_ATTR_SUBJECT`（孩子/老人那族属性线索）是同一类东西。
_ATTR_NEG = ("未", "没", "不", "无")
_ATTR_WEAR = ("穿", "戴", "带", "佩", "披", "套", "系", "着")


def attribute_limited(label: str) -> bool:
    """这条写法带不带穿着/佩戴那层限定（「未穿反光衣人员出现」「人员未戴安全帽」都算）。"""
    body = str(label or "")
    for i, ch in enumerate(body):
        if ch in _ATTR_NEG and any(c in _ATTR_WEAR for c in body[i + 1:i + 3]):
            return True
    return False


def wear_word(label: str) -> bool:
    """这条写法还沾着穿着/佩戴那根**属性轴**（不分极性：戴 / 未戴都算还在轴上）。"""
    return any(ch in str(label or "") for ch in _ATTR_WEAR)


def drops_attribute(alt: str, origins: list | tuple | None) -> bool:
    """候选把原写法那根属性轴整个丢掉 → 那是**换了报警**，不是同族出路。

    现场（12-13 :8072 真打两轮 2/2）：「没穿反光衣/工服通知我」落成「未穿反光衣人员出现」，
    模型 ``nearest`` 第一条是「人员出现」，屏上 ① 那一格把它摆成可点的降级候选 ——
    点上去变成"任何人出现都报"，客户要的那条反而没了（12-11 那条「降级要同向、主体不换词」
    管的是换主体，这一条管的是**丢属性轴**：主体还是人，报警换了）。
    判据只看形状：原写法带那层否定限定、候选连那根轴都不沾 → 挡。
    同族的另一件衣服（「未穿工衣人员出现」）与**换极性**那条（「戴安全帽的人员出现」）照过 ——
    12-10 那条定案要的是「默认留客户原话，旁边有得挑」，只挡退成泛化条那一种；
    这一条被既有测线（InferredWayOutChoicesTest）当场抓出来过：按「候选是否也带否定字」判
    会把换极性那条一起挡掉，联想排就空了。
    """
    if wear_word(alt):
        return False
    return any(attribute_limited(str(o or "")) for o in (origins or ()))

#: 12-09 UAT N-010 第 3 点之后，这里**没有**「能设上的说法」那对写死的名单了：出路只吃模型给的
#: ``nearest``（判据见 :func:`guided_downgrade`、:func:`change_unsupported`），模型没给就不给按钮。
#: 原来那份兜底只保证「给出去的每条都真能设」，不保证它就是客户要的那个对象 ——
#: 客户说「门口有人踩点」，屏上却推荐「人员出现」，主体和地点都丢了，等于我方替他换了条规则。


def unreadable_change(text: str) -> tuple[str, str]:
    """这句要的判断是不是单帧看不出来 → ``(命中的那段说法, 哪一类)``；没命中回 ``("", "")``。

    类别只有三种：``change``（要靠前后两帧的变化/位移/停转）、
    ``continuous``（要靠一段时间的连续动作或停留时长：徘徊十分钟、站了很久、连续三次）、
    ``subjective``（要靠意图、状态或情绪判断：偷懒、摸鱼、困人、没人陪、踩点）。

    判据的写法各不同：变化与意图看**词**（「被移动」「可疑」这两个字本身就是那一层），
    持续行为看**有没有把时长/次数说出口**（「徘徊了十分钟」拦，「深夜有人徘徊」不拦，
    后者是宏视语料里期望正常解析的那两行）—— 判据见 :data:`_CONTINUOUS_RE`。
    """
    body = str(text or "")
    # 变化那一刀量之前先剥掉环境现象的「光影变化」这一类（理由见 :data:`_ENV_CHANGE_RE`）
    m = _CHANGE_RE.search(_ENV_CHANGE_RE.sub("", body))
    if m:
        return m.group(0), "change"
    m = _CONTINUOUS_RE.search(body)
    if m:
        return m.group(0), "continuous"
    m = _SUBJECTIVE_RE.search(body)
    if m:
        return m.group(0), "subjective"
    return "", ""


def _quoted_said(text: str, en: bool) -> str:
    """客户那句原话（超 24 字截断），给句子认自己用的是。"""
    quoted = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(quoted) > 24:
        quoted = quoted[:24] + ("…" if not en else "...")
    return quoted


#: 三类各自「能设上的说法」与「为什么这句设不了」那半句。出路给的是**画面里直接看得见**
#: 的写法，点下去回传的就是它。
UNREADABLE = {
    "change": {
        "zh": "{lead}「{said}」单张画面看不出来：要判断的是变化，得靠前后两帧比。",
        "en": "\"{said}\" cannot be told from a single frame - it is a change, "
              "which needs two frames to compare. ",
        "gap": ("前后两帧之间的变化", "a before/after frame comparison"),
    },
    "continuous": {
        "zh": "{lead}「{said}」要看一段时间的连续画面才判得出，单张画面看不出来。",
        "en": "\"{said}\" needs a run of frames over time - what you are asking about "
              "is a stretch of behaviour, which a single frame cannot give. ",
        "gap": ("一段时间的连续画面", "a run of frames over time"),
    },
    "subjective": {
        "zh": "{lead}「{said}」要判断的是意图或状态，单张画面看不出来。",
        "en": "\"{said}\" needs an intent/condition judgement, "
              "which a single frame cannot give. ",
        "gap": ("意图或状态判断", "intent or condition judgement"),
    },
}


def unreadable_head(text: str, lang: str = "", lead: str = "这句") -> str:
    """那一类「为什么这句设不了」的固定说法；尺子没命中就回空（不编一句解释）。

    ``lead`` 分两处：当场拒那一屏前面没有别的话，用「这句」；转写留痕那一屏紧接着一句
    「这句我按X设的」，再来一个「这句」就是 12-09 客户照出来的「表达不通顺」。
    """
    said, kind = unreadable_change(text)
    if not kind:
        return ""
    en = base_lang(lang_of(lang)) == "en"
    tpl = UNREADABLE[kind]["en"] if en else UNREADABLE[kind]["zh"]
    return tpl.format(lead="" if en else lead, said=_quoted_said(text, en))


#: 客户要的是"没了/少了"这一侧的说法（负向变化）：这类需求不能用"出现"顶替
_NEGATIVE_Said = re.compile(r"(被拿走|拿走|不见|消失|丢失|缺失|被移动|移动了|被搬|搬走|少了|没有|丢了)")
#: 写法落在"有这个东西"那一侧（正向）
_POSITIVE_LABEL = re.compile(r"(出现|进入|到达|放下|停放|停着|进来)")


#: 方向值域（S1 起草图第 1 条）。只有这五个，别的一律当没答
INTENT_DIRECTIONS = ("present", "absent", "changed", "count", "unknown")

#: **判点表**：代码里唯一一张这类表 —— 只说"这个方向我们判不判得出"，不含任何中文词表。
#: `ready=False` 的两行等的是识别侧新判点（缺件 / 两帧比对），没做之前**不许拿 present 顶替**。
CAPABILITY = {
    "present": {"ready": True, "shape": "{subject}出现", "need": "", "adjacent": ""},
    "count": {"ready": True, "shape": "{subject}出现", "need": "", "adjacent": ""},
    # ``need`` 会被端上屏（当 ``alternatives.gap``），所以写的是**给客户读的因果**，
    # 不是"缺哪个判点""等我们加"这种我们内部的排期话（12-11 数出来 14 句把排期上了屏）
    # 12-12 撤掉这一行的 `adjacent`：`absent` 的相邻项**不是** `present` —— 客户要的是
    # "不在了"，给一条"出现了才提醒"是把需求反过来设（`label_polarity_ok` 那句注释早就写了
    # 「客户要"没了"，就不能拿"出现"那条顶替他」，我上一轮把否决权挪进这张表时填了 present，
    # 等于亲手绕过了自己定的口径）。没有同侧的等价落法，就照实说设不了。
    # 12-12 改判：客户说「被拿走/不见了」，他要的**结果状态**是「这块看不到它了」——
    # 而"这一帧有没有报出那个对象"单帧就判得了（负向命中由代码算，见 :func:`negative_label`）。
    # 要两帧的是"看到被拿走这个动作"，不是"报它不在了"。所以这一行退到 `absent_now` 那一行，
    # 不再写"得对比前后两张画面"（那句把能设的事说成设不了，是我判错的）。
    # 12-13 R4-2：`need` 清空。原来那句「要看到被拿走那一下，得对比前后两张画面」会被念上屏，
    # 而口径已经改成「这一族不许判做不到」—— 留着就是屏幕上自打脸。差在哪一层由
    # `misread_absent` / `misread_state` 那两句说（填的是客户自己那几个字）。
    # `two_frame`：这一族要判的是"变化/被做掉"，一张画面给不出那一下 —— 段与段之间
    # 靠它传话（见 :func:`_fact_line`），**方向名单只活在这张表里**（R2/R5 的口径）
    "absent": {"ready": False, "shape": "", "need": "", "adjacent": "absent_now",
               "word": "被拿走", "two_frame": True},
    # 缺失类落法那一行：写法「{subject}不在」是个**正经事件名**，识别侧报得出就算检测到，
    # 命中走那条统一的"标签在报出的事件里"判定，代码不取反
    "absent_now": {"ready": True, "shape": "{subject}不在", "need": "", "adjacent": ""},
    # 12-12 他这句改的：「东西少了几个、被挪动过确实判不了，但降级引到东西看不见，
    # 意思大致相似」—— 所以 changed 也退到**缺失那一侧**，不是退成「东西出现」
    # （那等于把"出问题了"设成"来了就报"，方向反了）
    "changed": {"ready": False, "shape": "",
                "need": "要看出它变了，得对比前后两张画面，一张画面看不出来",
                "adjacent": "absent_now", "word": "变了", "two_frame": True},
    # 12-12 补「开合」那一行（DEV S-085 一族）：`direction` 值域里没有它 —— 模型答的还是
    # changed，这一行说的是那一族的**等价落法**：物件有开着/关着两种看得见的状态时，
    # 单帧判得了的是状态（形状 `{subject}开着`，见 :func:`intent_open_state`），
    # 换写法那条路由 steps 的 open_state_swap 走，ready=True = 这一族**不该被整句拒**。
    # `need` 是客户能读的因果（这里没有"差在哪一层"要说破，留空即不屏显）。
    "open_close": {"ready": True, "shape": "{subject}开着", "need": "", "adjacent": "changed"},
    "unknown": {"ready": False, "shape": "", "need": "这句还没说要盯什么", "adjacent": ""},
}


def intent_decision(intent: dict | None, labels, text: str = "") -> str:
    """开关开着时这一句该走哪条出口 —— 只看模型答的那格，不查任何中文词表。

    四个出口：

    - ``as_is``：方向是我们有判点的（present / count）→ 照今天落，**写法用模型给的那条**。
      这里刻意不做"方向与原话矛不矛盾"的反查：那是 `absent`/`changed` 分支自己管的事，
      present 再拿词表去否模型的写法，就是把他否掉的那条路（"你咋还拿正则来拦"）换个地方重走一遍。
    - ``adjacent``：方向是 `absent` / `changed`（判点还没做）→ 不装这条规则，
      走 :data:`CAPABILITY` 里 `adjacent` 那条出路，并且必须说破「这不是同一件事」。
    - ``fanout``：`subject_scope=all`（「白天所有事件都报」那类）→ 走今天的扇出展开。
      这一格不看方向：把"所有事件"当成一条写法存进 `focus_events` 是错的（S2 实测模型答
      present/可用=True，照表查就直接落，那一条规则根本不是客户要的东西）。
    - ``ask``：方向 `unknown` 或压根没主体 → 追问那一问（带候选），不是一个失败出口。

    判 `ask` 而不是 `as_is` 的前提是这句真没说清盯什么 —— 「门外徘徊」现在答 unknown 属于模型
    那一格还没教会（S3b 在提示词里补），不是这里判错。
    """
    it = intent or {}
    if str(it.get("subject_scope") or "") == "all":
        return "fanout"
    # 12-13 R2：这一格改成**读表**，不再写死方向名单。之前是 `if direction in
    # ("absent", "changed")` —— 表里改了 `ready` 行为不变，等于两个出处（R5 那条棘轮
    # 就是钉这个的）。现在：有判点且有主体 → as_is；表给了等价落法 → adjacent；
    # 其余（unknown、没主体）→ ask。
    cap = capability_of(str(it.get("direction") or ""))
    if cap.get("ready") and str(it.get("subject") or "").strip():
        return "as_is"
    if cap.get("adjacent"):
        return "adjacent"
    # 结果态优先（第2条）：direction 漏答，但模型已给出「带主体的可用写法」（如「增氧机停止运转」）
    # → 走落点族，不再退回 ask 二次追问/落 unsupported。不查词表、不加映射类型。
    if str(it.get("subject") or "").strip() and rule_labels(labels):
        return "adjacent"
    return "ask"


def sanitize_intent(ext: dict | None) -> dict:
    """把模型答的 ``intent`` 洗成程序用的那份（值域、出处、形状三道校验）。

    只清洗不判定：**能不能落由 :data:`CAPABILITY` 查表**，这句要不要问由 ``direction`` 决定。
    任何一格越界都退成"没答"，不猜：
    - ``direction`` 不在五个值里 → ``unknown``；
    - ``evidence`` 里那三格在原话里找不到 → 整份降为 ``unknown``（模型凭空起的主体不算数）；
    - ``subject`` 超长或含换行 → 截断；``place_regions`` 只洗形状（去空、去重、限量），
      **对不对得上客户圈的块归调用方** —— 这一层拿不到草稿，别在这里假称查过。
    """
    raw = (ext or {}).get("intent")
    out = {"subject": "", "subject_base": "", "direction": "unknown", "place": "",
           "place_regions": [], "subject_scope": "single", "openable": False,
           "end_topic": False, "subject_named": True,
           "subject_note": "",
           "needs_region": False, "evidence": {}, "usable": False}
    if not isinstance(raw, dict):
        return out
    direction = str(raw.get("direction") or "").strip().lower()
    if direction not in INTENT_DIRECTIONS:
        direction = "unknown"
    # 「所有事件都报」那一族：一句里要盯的不是一类东西而是全部，落库走扇出、不落一条写法。
    # 这一格由模型答（是语义），代码只认这两个值，答别的按"盯一类"走。
    scope = str(raw.get("subject_scope") or "").strip().lower()
    subject = re.sub(r"\s+", "", str(raw.get("subject") or ""))[:EVENT_LABEL_MAX_CHARS]
    base = str(raw.get("subject_base") or "").strip()
    place = re.sub(r"\s+", "", str(raw.get("place") or ""))[:24]
    # 上一版提示词让模型答这一格、清洗层却从没读它（出来永远是空数组），S3 要拿它对块名就抓瞎
    regions = []
    for g in (raw.get("place_regions") or []):
        name = re.sub(r"\s+", "", str(g.get("label") if isinstance(g, dict) else g or ""))[:12]
        if name and name not in regions:
            regions.append(name)
    ev = raw.get("evidence") if isinstance(raw.get("evidence"), dict) else {}
    # 12-12 修「有人把门打开提醒我」被整句拒：模型答了 openable 时照它的（上面那条注释的理由不变）；
    # **没答**这一格时，按封闭物件表的形状补认一次 —— 语义仍然是模型判的（subject、evidence.direction
    # 都是它给的两格，且归调用方过出处核对），代码只校验这两格落不落在 :data:`OPEN_STATE_WORDS`
    # 那一族**有状态写法**的物件上。此前主动式（「有人把门打开」「把卷帘门开启」）撞上
    # steps 里「nearest 非空就不换写法」那道闸，被当成"要靠前后两帧"拒掉，而同件事的被动式
    # （「门被打开」）模型会答 openable、能换成「门开着」—— 同一件事两种结果。
    _open_said = bool(raw.get("openable"))
    if not _open_said and direction == "changed":
        _ev_dir = re.sub(r"\s+", "", str(ev.get("direction") or ""))
        _open_said = bool(subject) and subject in OPEN_STATE_WORDS \
            and bool(_OPEN_STATE_RE.search(_ev_dir))
    # 12-13 缺口①：这条要不要限定在画面里的一处 —— 由段1 答（`needs_region`），
    # 代码只认 `true` 这一个"给了"的形状：答成字符串 "true"、答在别处、没答，一律当没给
    # （不拿它猜，也不拿地点词表补判）。
    out["needs_region"] = raw.get("needs_region") is True
    # 12-14 A：段1 判「没说出东西名」时顺带写的那句短因（只有 false 时非空；清洗只限形状，
    # 能不能上屏由调用方过 model_say_ok，判据见 steps 对象闸与 :func:`no_event_text`）
    _note = re.sub(r"\s+", "", str(raw.get("subject_note") or ""))[:80]
    out["subject_note"] = _note
    named = raw.get("subject_named")
    out.update({"subject_named": (True if named is None else bool(named)),
                "subject": subject, "subject_base": base, "direction": direction,
                "place": place, "place_regions": regions[:4],
                "subject_scope": scope if scope in ("single", "all") else "single",
                # 12-12：有没有「开着/关着」这两种可见状态，由模型判 ——
                # 原来靠物件词表（门/窗/卷帘门…），「大门被推开」这类表外说法会被整句拒掉
                # 12-12：模型没答这格时，按上面那段形状补认一次（主动式那一族）
                "openable": _open_said and direction == "changed",
                # 12-12 宏视新加：客户明确收尾这一条时，先问一句要不要开始下一轮
                "end_topic": bool(raw.get("end_topic")),
                "evidence": {k: str(v or "") for k, v in ev.items()},
                "usable": bool(subject) and direction != "unknown"})
    return out


def _fragment_hits(frag: str, src: str) -> bool:
    """一段出处算不算命中：整串逐字对上，或**按省略号/顿号切开每片都对上**。

    S1 那版只认逐字整串，实测偏严：模型答 `"数一下...超过3辆"`（它想说的是"这句里两处"），
    整串在原话里找不到 → `count` 那一族会整族退成 unknown。切开逐片命中是同一件事，
    仍然不允许凭空补字。
    """
    if not frag:
        return False
    if frag in src:
        return True
    parts = [p for p in re.split(r"\.{2,}|…+|、|\s+", frag) if p]
    return bool(parts) and all(p in src for p in parts)



def intent_label(intent: dict | None) -> str:
    """用**客户的对象词**组那条要设的写法 —— 只放对象，**地点不拼进标签**。

    12-12 他拍的分工（对象进写法、位置进区域），依据是对照实验量出来的**稳定性**：
    同一张"门内有人、门外有件"的帧，写法写成「室内出现快递」三遍给了两种结论
    （`False/True/True` —— "室内"的边界由模型那一刻的理解定）；把规则绑到一块几何区域后
    三遍一致，绑对块 True、绑不相干块 False（在不在块内由代码按归一坐标算）。
    所以「门口 / 车间 / 室内」这类词不再写进标签，它只有两个去处：客户圈了块就绑那块
    （见 :func:`intent_region_bind`），没圈就在确认屏上劝他圈一块并说明"这一条先按整张画面算"。

    形状闸两条：没主体或主体超 8 字回空串（回空 = 不介入）；`subject` 本身已是整条写法时照用不叠加。
    """
    it = intent or {}
    subject = re.sub(r"\s+", "", str(it.get("subject") or ""))
    if not subject or len(subject) > 8:
        return ""
    # 模型有时直接把**整条写法**填进 subject（「门口出现人员」）—— 那是已经组好的，照用别再加尾
    if any(t in subject for t in ("出现", "进入", "离开", "靠近", "活动")):
        return subject
    # 12-13 删掉「%s出现」这条兜底：写法是**语义**，该由模型按那句需求和那一屏的语言给
    # （它给空就是它认为没有方向一致的写法，程序补一个名字就是造一条没依据的按钮）。
    # 主体本身已经是整条写法时上面已经返回了，这里只处理"只有一个对象词"的情况。
    return ""


def intent_open_state(intent: dict | None) -> tuple[str, str]:
    """模型说这东西有开合状态时，给出 ``(物件, 要设的状态写法)``；没有就回两个空串。

    取代物件词表那条路：原来 `open_state_wording` 只认表里那几个物件词（门/窗/卷帘门/抽屉…），
    「仓库大门被推开」「栅栏被拉开」这类**表外说法整句被拒** —— 而画面里"开着/关着"这件事
    本来就看得到，是词表不认识那个词，不是模型看不出这件事。
    状态词固定按「{{subject}}开着」组：单帧判得出的就是状态，不是"正在被打开"那个动作。
    """
    it = intent or {}
    if not it.get("openable"):
        return "", ""
    subject = re.sub(r"\s+", "", str(it.get("subject") or ""))
    if not subject or len(subject) > 8:
        return "", ""
    return subject, "%s开着" % subject


def intent_region_bind(intent: dict | None, draft: dict | None) -> list[str]:
    """这句话要盯的位置对得上客户画好的哪几块 —— 对得上给块名，对不上或拿不准给空表。

    两个来源一起看：模型答的 `place_regions`（块名逐字取）与 `place`（他嘴上说的那个词）。
    换原词用现成的 :func:`match_region_name`：**认不出、或同时挨上好几块就不绑** ——
    那是「是哪一块」那一问要解决的事，不在这里替他挑（12-10 定的护栏）。
    """
    it = intent or {}
    d = draft or {}
    if not (d.get("regions") or []):
        return []
    spoken = [str(one.get("label") if isinstance(one, dict) else one or "").strip()
              for one in (it.get("place_regions") or [])]
    place = str(it.get("place") or "").strip()
    if place:
        spoken.append(place)
    out: list[str] = []
    for one in spoken:
        if not one or not region_known(one, d):
            continue
        got = match_region_name(one, d)
        for name in str(got or "").split("、"):
            name = name.strip()
            if name and name not in out:
                out.append(name)
    return out


def intent_evidence_grounded(intent: dict | None, text: str) -> bool:
    """出处核对：`evidence` 里那几段是不是真在原话里（程序只比字符串，不猜意思）。

    没给 evidence、或主体/方向任一段对不上 → False，调用方按 `unknown` 处理：
    模型凭空补的主体比它猜错方向更常见，也更难发现。位置没给不算没根据（客户可以不说地点）。
    """
    it = intent or {}
    ev = it.get("evidence") or {}
    src = re.sub(r"\s+", "", str(text or ""))
    for key in ("subject", "direction"):
        # 主体留空是**合法答案**（客户没点出东西），不能拿"空 subject 对不上 evidence"
        # 把整份方向降成 unknown —— 12-13 拆段后照出来：段1 答 subject="" +
        # evidence.subject="目标"，方向被判成没出处，泛指那道闸因此不触发，
        # 屏上落了「人员不在」这条没人能核对的空规则
        if key == "subject" and not re.sub(r"\s+", "", str(it.get("subject") or "")):
            continue
        got = re.sub(r"\s+", "", str(ev.get(key) or ""))
        if not _fragment_hits(got, src):
            return False
    place = re.sub(r"\s+", "", str(ev.get("place") or ""))
    if place and not _fragment_hits(place, src):
        return False
    return True


def adjacent_fallback(direction: str) -> str:
    """这个方向有没有"退一步也判得出"的落法（表的 `adjacent` 那一格）。

    路由处一律问这个函数：把方向名单再写一遍就是给同一件事开第二个出处（12-13 R2）。
    """
    return str(capability_of(direction).get("adjacent") or "")


def direction_word(direction: str) -> str:
    """那句「不是『X』那一下」里没拿到客户原词时的兜底词（表里给，不散在分支里）。"""
    return str(capability_of(direction).get("word") or "变了")


def capability_of(direction: str) -> dict:
    """这个方向有没有判点（查表，不看句子）。"""
    return CAPABILITY.get(str(direction or ""), CAPABILITY["unknown"])


def negative_change_said(text: str) -> bool:
    """这句要的是"某物不见了/被拿走"这一侧吗（判据见 :func:`label_polarity_ok`）。"""
    return bool(_NEGATIVE_Said.search(str(text or "")))


def label_polarity_ok(text: str, label: str, direction: str = "") -> bool:
    """方向一致性校验：客户要"没了"，就不能拿"出现"那条顶替他。

    12-11 他这两句定的：「这个包裹出现，为啥不是快递出现」与「客户想监控的是快递离开
    指定区域吧，那你觉得包裹出现这个还合适吗？」—— 装上"包裹出现"的结果是**有人放快递时
    报警、快递真被拿走时不响**，比不装更糟。
    """
    if direction:
        # 方向由模型答、由 CAPABILITY 判（表里给了 adjacent 落法的就是"缺失/变化"那一侧）
        neg = bool(adjacent_fallback(direction))
    else:
        neg = negative_change_said(text)
        legacy_fallback("polarity")
    if not neg:
        return True
    return not bool(_POSITIVE_LABEL.search(str(label or "")))


def change_unsupported(text: str, lang: str = "", ext: dict | None = None) -> tuple[str, dict]:
    """这一刀的出口：回「给人念的那句」+「可点的那份出路」。

    出路走的是既有那套 ``alternatives`` 形状（11-30 宏视要的接口变更），所以 APP 侧不用改：
    ``options`` 里是能直接设上的写法，``gap`` 说清差在哪一层。
    句子里引的是**客户那句原话**（超 24 字截断），不是命中的那两个字的碎片 ——
    「『在偷』这一类看不出来」这种读着像机器在解释自己的正则；与收口那句同一口径。
    出路那几个写法也不在这句里点名，点名交给 ``_nearest_way_out``，两处都写就是自己念自己。

    **按钮只在模型给得出 ``nearest`` 时才有**（12-09 他拍的：「直接删，没依据就不给按钮」）。
    原来这里挂着一对写死的「人员出现」「物品出现」，宏视 UAT N-010 第 3 点撞的就是它：
    客户说「门口有人踩点」，屏上推荐的却是最笼统那两个 —— 主体和地点都丢了，等于我方替客户
    换了一条规则。宁可不给按钮（句子仍然说清为什么做不到），也不再凭空起一个写法。
    """
    _said, kind = unreadable_change(text)
    en = base_lang(lang_of(lang)) == "en"
    spec = UNREADABLE[kind or "subjective"]
    gap = spec["gap"][1] if en else spec["gap"][0]
    head = unreadable_head(text, lang)
    given = [str(x).strip() for x in ((ext or {}).get("nearest") or [])
             if str(x).strip() and way_out_candidate(x)][:3]
    # 外语屏上那句出路得用那一门语言的写法（11-26 定的口径：规范值中文、显示名跟着 lang）；
    # 结构化那份 options 照旧回中文规范值 —— 点下去回传的是它，不是给人读的那一版
    shown = [display_of(x, lang) or x for x in given]
    way_ext = {"nearest": shown if base_lang(lang_of(lang)) != "zh" else given, "gap": gap}
    _labels, way = _nearest_way_out(way_ext, lang)
    block = alternatives_block({"nearest": given, "gap": gap}, "cn") or {}
    return head + way, block


def suspicious_labels(draft: dict | None) -> list[str]:
    """草稿里那些「看着像规则、其实单帧判不了」的写法，转写时要摘掉的就是它们。

    三把尺子共用：绝对距离（``货架两米内人员出现``）、变化与意图类（``物品被移动``、
    ``人员结账``）、没给准数的数量（``3-5个人``），再加上写法本身就在声称持续行为的那几条
    （``人员徘徊``、``羊来回走``）。命中哪一把都算可疑 —— 它们共同点是
    **标签起得出来，判的时候没有依据**，留着就会和转写那条并存成两条规则。

    只在**这一句已经被尺子标过**时才用到（判据见 ``steps.understand`` 的 ``flagged``）：
    客户单说一句「深夜有人徘徊」不在这把尺子里，宏视语料对它的期望是正常解析并推送。
    """
    out: list[str] = []
    for key in ("focus_events", "mute_events"):
        for item in (draft or {}).get(key) or []:
            label = str(item.get("label") if isinstance(item, dict) else item or "").strip()
            if not label or label in out:
                continue
            if (distance_said(label) or unreadable_change(label)[0] or is_vague_count(label)
                    or process_label(label)):
                out.append(label)
    return out


def guided_downgrade(ext: dict, draft: dict, *, drop: list[str] | None = None,
                     lang: str = "") -> dict | None:
    """把「这句做不到」转写成一条**能设上的规则**，回新草稿；转写不了回 ``None``。

    12-07 他拍的口径：正常的输入都该引导客户把规则录完，「真正被拒」不该是终态。
    三条边界一条都不松：

    * 出路只吃模型给的 ``nearest``，**不建映射表** —— 「结账→人员出现」那种对应一旦写死，
      乘上 24 种语言就维护不动，而这也正是之前被否过的老路。``nearest`` 空 = 转写不了；
    * ``drop`` 是那些「看着像规则其实判不了」的写法（变化类、意图类、区间数量）。
      不摘就会和新那条并存成两条规则，而客户说的是同一件事；
    * 转写来的条目一律记进 ``approximate``，确认屏必须说清「这条不是你原话」。
      **转写是替客户起好草稿，不是替他改完需求**：他不点确认就什么都没存。
    """
    labels, _ = _nearest_way_out(ext or {}, lang)
    # 候选过尺子那一刀现在收在 :func:`_nearest_way_out` 里（第三道闸），这里不再筛第二遍：
    # 筛在两处就出现过「note 念的那几条与按钮那几条不是同一份」。
    if not labels:
        return None
    # 起草稿用模型排在**第一条**的那条出路，不挑「在标准清单里的那条」：
    # 12-09 客户第 3 条照出来的就是这个 —— 「牲畜离群」的出路是「牲畜出现」「人员进入」，
    # 挑标准清单里的那条就把主体从牲畜换成了人，客户对着确认屏一看：我要的羊，你设的是人。
    # 清单那 8 个是**写法示例**不是取值域（11-24 已定），能不能实现由上面那道闸保证。
    chosen = labels[0]
    d = dict(draft or {})
    drop_set = {str(x or "").strip() for x in (drop or [])}
    for key in ("focus_events", "mute_events"):
        keep = []
        for item in d.get(key) or []:
            label = str(item.get("label") if isinstance(item, dict) else item or "").strip()
            if label and label in drop_set:
                continue
            keep.append(item)
        d[key] = keep
    have = {str(i.get("label") if isinstance(i, dict) else i)
            for i in (d.get("focus_events") or [])}
    if chosen not in have:
        d["focus_events"] = (d.get("focus_events") or []) + [chosen]
    d["approximate"] = sorted({*(d.get("approximate") or []), chosen})
    # 这一屏给过的出路也记一笔：客户下一句点的就是其中一条时，那是**换说法**，
    # 不是再加一条（12-08 客户在 H5 上照出来的：点了「羊倒地出现」，结果
    # 「羊躺卧出现」和「羊倒地出现」两条都在关注里）
    d["offered"] = list(labels or [])
    return d


def drop_approximate_rules(draft: dict, *, offered: list | None = None,
                           keep: str = "") -> tuple[dict, list[str]]:
    """把「上一轮那一排出路里落下来的那条」从草稿里摘掉，回（新草稿, 摘了哪些）。

    用在客户**点了另一条出路**的那一刻。要摘的有两族，同一件事的两种来路：

    * ``approximate`` —— 我方替他起的那条近似写法（没人点过，模型自己落的）；
    * ``offered`` 里已经落成规则的那几条 —— 他上一轮从出路那排**点过**的那条。
      12-08 台上三步序列照出来就是漏了这一族：点了「物品出现」落了一条（这一条从此不算
      我方转写，``approximate`` 是空的），再点「人员出现」就变成两条并排。

    判据仍然只有逐字相等（这句 ∈ 上一轮 ``offered``），不猜形状、不比相似度 —— 猜错一次
    就是把客户的一条真规则删掉。``keep`` 那一条（这次点的）不摘，摘了就等于让他重说一遍。
    客户自己打出来的、不在那份名单里的规则，一律不动。
    """
    gone = [str(x or "").strip() for x in ((draft or {}).get("approximate") or []) if str(x or "").strip()]
    pool = {str(x or "").strip() for x in (offered or []) if str(x or "").strip()}
    pool.discard(str(keep or "").strip())
    # 「keep 那条不摘」对两族都成立。以前只从 pool 里摘过：客户点的正是我方替他起的那条
    # （12-09 新加的「这条按哪个说法设」那一问，第一条按钮就是它），这一摘把那条规则整条删了，
    # 屏上看着像确认，落到规则里少一条。
    gone = [x for x in gone if x != str(keep or "").strip()]
    if pool:
        for key in ("focus_events", "mute_events"):
            for item in (draft or {}).get(key) or []:
                label = str(item.get("label") if isinstance(item, dict) else item or "").strip()
                if label in pool:
                    gone.append(label)
    gone = sorted(set(gone))
    if not gone:
        return draft, []
    out = dict(draft)
    for key in ("focus_events", "mute_events"):
        kept = []
        for item in out.get(key) or []:
            label = str(item.get("label") if isinstance(item, dict) else item or "").strip()
            if label in gone:
                continue
            kept.append(item)
        out[key] = kept
    out["approximate"] = []
    out["replaced"] = gone
    return out, gone


def guided_parts(ext: dict, chosen: str, text: str, lang: str = "",
                 announce: bool = True, gap_said: bool = False,
                 cta: bool = True) -> tuple[str, dict | None]:
    """转写那一屏的两样东西：气泡那句留痕 + 可点的那份出路。**一处算，两处同源**。

    12-09 客户第 1、2 条落在这里：

    * 尺子命中（意图/变化/持续行为）→ 先念一句「为什么他那句设不了」，出路那句就不再挂
      「（差在…）」，同一层意思念两遍就是他说的那处不通顺；
    * 我方已经替他存的那条（``chosen``）从出路那句里摘掉 —— 「这句我按「人员出现」设的。
      最接近、而且能设上的有这几个：「人员出现」…」这种自我重复；
    * 按钮那份 ``options`` 仍然带着 ``chosen``：客户点自己那条也是一次正常的换说法。
    """
    # 落的是结果状态（「快递不在」）时不念那句「要看前后两帧」：这一屏后面挂的
    # `misread_absent` 说的就是同一层（看到的是结果、不是那一下），两处并存既重复又把
    # 一件判得了的事说成判不了（12-13 他这句：「为啥老说前后两帧这个事」）
    head = "" if negative_label(chosen) else unreadable_head(text, lang, lead="")
    # ``gap_said``：这一屏后面还会挂那句「这类不是直接认出的动作或物件，是按画面里的样子
    # 和所处位置推断出来的」（`caveat_for_draft` 的泛化那句）。它和出路那句后面那个
    # 「（因为…是推断行为、单帧易误判）」是同一层意思 —— 12-12 量整屏字数时，
    # S-021 就是这两句并存（285 字）
    block = alternatives_block(ext or {}, lang, skip=chosen,
                              with_gap=not (head or gap_said))
    way = str((block or {}).get("note") or "")
    return guided_note(chosen, way, lang, reason=head, announce=announce,
                       cta=cta), block


def way_out(nearest: list | None, gap: str, lang: str = "", *, skip: str = "",
            with_gap: bool = True) -> str:
    """「最接近、而且能设上的有这几个：…（差在…）」那一句，唯一一处造。

    出口（判不支持）、转写留痕、``alternatives.note`` 三处读的都是这一句 ——
    各拼一遍就会出现「界面拿 note、气泡拿 reply，两句念的是同一件事但字不一样」。
    ``skip`` / ``with_gap`` 见 :func:`_nearest_way_out`：转写那一屏用它们把已经念过的
    那一条和已经说清的那一层摘掉。
    """
    _labels, way = _nearest_way_out({"nearest": nearest or [], "gap": gap or ""}, lang,
                                    with_gap=with_gap, skip=skip)
    return way


def guided_note(chosen: str, way: str, lang: str = "", reason: str = "",
                announce: bool = True, cta: bool = True) -> str:
    """确认屏那句「这条是按近似设的」：为什么这句设不了、按什么起了草稿、还能改成什么、
    怎么改回，四件都在（最后一件是 12-09 客户第 2 条补的）。

    ``way`` 传的是 :func:`way_out` 那一句**原文**，不是另写一遍的理由（12-07 测线照出来的：
    留痕那句自己解释「差在连续行为要跟踪」，而 ``alternatives.note`` 说的是另一串字，
    界面读哪一处都会跟气泡上那句对不上）。

    ``announce=False`` 用于**追问那句已经报过这条写法**的屏（12-12 A1）：
    那时「我们先按「X」为您设置了」是第二遍，删这一件；
    但**出路清单与怎么改回要留着** —— 那两件问话里没有，一起删就成了"没说清还有什么可点"
    （两条测线当场红过，别拿去重当删内容的借口）。
    """
    # 12-14 C-2：`cta=False` 给确认屏那一档 —— 气泡三段式自带保存句，留痕不再重复挂收尾。
    key = ("guided_note_tail" if not announce
           else ("guided_note" if cta else "guided_note_nocta"))
    way = str(way or "").strip()
    # 没有可点出路时不挂那句「说一句要改哪里」—— 那是一句没有动作可做的通用话（R4-8）
    edit = ui_text("guided_edit_tail", lang) if way else ""
    return re.sub(r" {2,}", " ", ui_text(key, lang, chosen=chosen, way=way,
                                         reason=(str(reason or "").strip()),
                                         edit=edit)).strip()


def events_sentences(*, draft: dict | None, text: str, lang: str, signals: dict,
                     guided: str = "", nearest=(), gap: str = "", announced: str = "",
                     slot_screen: bool = False, way_options=(),
                     confirm_bubble: bool = False) -> list[tuple[str, str]]:
    """① 那一格要说的那几句 —— 唯一一处组装（12-13 R3）。

    以前这些句子在两个地方各拼一次：`guided_parts` 拼「为什么设不了 + 按哪条起了草稿 +
    还能改成什么」，`api/intent._note` 再拼「推断类 + 族话术 + 动作句」，中间靠
    ``_said_it`` / ``guided_pushed`` / ``gap_said`` / ``head=not cav`` / ``_MISREAD_DROP``
    五个开关避免同一层说两遍 —— 开关越多越容易漏配，12-11 那次「是不是硬套模板的」查出来的
    三处毛病全是这么来的。现在判据只在这一处：

    - 转写留痕那句（我方替客户起了写法）在追问那一屏不重复（逐格屏另有说法）；
    - 泛化那句（按姿态/位置推断）与族话术各说各的层，同时命中才并成一段；
    - 前面已有提醒时，族话术不再各领一次「不过要提醒一句」；
    - 只有这一屏**真亮着说法那几条**时，才追加「点下面那条换掉」的动作句；
    - 「按哪个说法设」那一问还挂着时，出路清单已在选项前面说过，这里只留泛化那句。

    返回的是**成对的句子**：每条是（中文底稿, 那一屏语言），两版走同一套判据，
    不会出现"气泡念一套、界面读另一套"。
    """
    cn = _events_sentences(draft=draft, text=text, lang="cn", signals=signals, guided=guided,
                           nearest=nearest, gap=gap, announced=announced,
                           slot_screen=slot_screen, way_options=way_options,
                           confirm_bubble=confirm_bubble)
    disp = _events_sentences(draft=draft, text=text, lang=lang, signals=signals, guided=guided,
                             nearest=nearest, gap=gap, announced=announced,
                             slot_screen=slot_screen, way_options=way_options,
                             confirm_bubble=confirm_bubble)
    return list(zip(cn, disp))


def _events_sentences(*, draft: dict | None, text: str, lang: str, signals: dict,
                      guided: str, nearest, gap: str, announced: str,
                      slot_screen: bool, way_options,
                      confirm_bubble: bool = False) -> list[str]:
    out: list[str] = []
    d = draft or {}
    labels = rule_labels(d.get("focus_events") or []) + rule_labels(d.get("mute_events") or [])
    inferred = inferred_events(signals, labels)
    cav = caveat_for_draft(d, lang, text, inferred)

    # 转写留痕：问话里已经念过这条写法就不再重复「先按 X 设置」，只留出路清单那半句。
    # 收口（一事实一出处）：降级时 reply 已是 say_pending 那条「暂时按…确认保存」三段式，
    # note 不再拼第二条同款「先按…确认保存」——change_said 在就交给气泡那一条。
    if guided and not slot_screen and not str(d.get("change_said") or "").strip():
        said_it = bool(guided) and bool(announced) and guided in announced
        sentence, _block = guided_parts({"nearest": list(nearest or []), "gap": gap},
                                        guided, text, lang,
                                        announce=not said_it, gap_said=bool(inferred),
                                        cta=not confirm_bubble)
        if str(sentence or "").strip():
            out.append(str(sentence).strip())

    # 转写留痕那句（「我们按能看到的那条 X 给您设上」）先定下来要不要挂 ——
    # 它挂了，「这条设的是结果状态」就是同一层的第二遍，族话术里那两格要排除
    # 12-13 light 档：两帧那条（change_downgrade）与运动词那条（motion_appearance）互斥
    # （前者要 change_said，后者要求 change_said 为空），谁命中挂谁，走过/飞过各走各的。
    chg = change_downgrade_note(d, lang) or motion_appearance_note(d, lang)
    said_it = bool(guided) and bool(announced) and guided in announced
    # 降级那句已交给 reply（say_pending 那条带差异的三段式）——note 不再拼同一条（一事实一出处）。
    # 12-14 C-1：那句收口只管两帧那条（say_pending 读 change_said 必带上它）；运动词的轻说明
    # say_pending 压根不读，note 这头再被恒 False 压掉，整屏就没地方挂（spotcheck 自带的
    # test_fly_over_lands_as_appearance_with_light_note 从进 main 起就红）。
    # 修法按互斥性放行：change_said 为空时 chg 只可能是运动词那条 —— 它没有保存收尾，
    # 「同屏只有一条确认口播」的口径不破（测线另钉）。
    emit_chg = bool(chg) and not str(d.get("change_said") or "").strip()
    mis = misread_note(labels, text, lang, d.get("misread_hits"),
                       head=not cav, word=str(d.get("change_said") or ""),
                       exclude=())
    # 两层各说各的，**不合并也不二选一**（12-10 就为"命中表就替换泛化那句"红过一次：
    # 「独自」「正好」「姿态和位置」三处被顶没）：泛化那句说"这条是推断出来的"，
    # 族话术说"这一类具体为什么会看错"。要收的是重复的那一层 —— 由上面
    # `exclude=(misread_state, misread_absent)` 与动作句的 `not out` 判据负责
    body = join_notes(cav, mis, lang)
    # 转写留痕那句已经说了「这一格出现 X 就提醒您」，泛化那句的「这类是推断出来的、
    # 会看错」就是它的第二遍 —— 这时只留**具体**那条族话术（倒地/蹲坐易混），
    # ① 那一格仍是两句（12-13 他这句：「我从第一句就明白是咋回事了」）
    if emit_chg and str(mis or "").strip():
        body = mis
    # 动作句：这一屏必须真亮着**说法**那几条（区域/时段那排按钮不算 —— 12-13 照出来过）
    words = {norm_label(str(x)) for x in (d.get("offered") or [])}
    clickable = {norm_label(str(x or "")) for x in (way_options or [])}
    # 只在① 这一格还**只有一句**时追加动作句 —— 前面已经有「按哪条给您设上了」，
    # 再接一句「点下面那条换掉」就是第三句（12-13 他这句：「看着也头疼」）
    if body and not slot_screen and not out and not emit_chg and (words & clickable):
        body = body.rstrip("。") + ui_text("caveat_action", lang)
    if mis and d.get("approximate") and not d.get("label_ok"):
        # 「按哪个说法设」那一问还挂着：出路清单在选项前面已经说过，这里只留泛化那句
        body = cav
    # 变化类降级那句（12-11 那句「不该是这样一下被拒了吧」）：上面任何一句已经说过
    # "按哪条设的 + 差在哪一层"时不再挂第二遍 —— 这个判断以前在 `_note` 里靠
    # ``guided_pushed`` 记号做，现在收在这唯一一处
    if emit_chg:
        out.append(chg)
    if str(body or "").strip():
        out.append(str(body).strip())
    return out


#: 「说一下要盯什么」那句里举的示范写法。举例是给**不知道怎么说的客户**一个形状，
#: 可他那句自己就是这个形状时再举一遍，读着就是"没听懂我还拿我的话堵我"（12-13 他点的）。
_NO_EVENT_EXAMPLE = "有人进店里就提醒我"
_NO_EVENT_ASK = f"说一下要盯什么就行，比如「{_NO_EVENT_EXAMPLE}」，我就给您配上。"
_NO_EVENT_ASK_PLAIN = "说一下要盯什么就行，画面里认得出的对象与状态都能设，我就给您配上。"


def _echoes(body: str, frag: str, ratio: float = 0.7) -> bool:
    """那句示范与客户原话是不是同一句话：示范里的字有 :data:`ratio` 以上出现在他那句里。

    用字集覆盖率而不是"连着重复几个字"：示范结尾那「就提醒我」几乎每句都有，按连续片段比
    会把「晚上有动静就提醒我」也算成重复（先那么写过一版，例子就永远举不出来了）。
    仍是纯形状比对 —— 不比意思、不看词面名单。
    """
    def _set(t):
        return {c for c in re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]", "", str(t or ""))}
    f = _set(frag)
    if not f:
        return False
    return len(f & _set(body)) / len(f) >= ratio


def no_event_reason(ext: dict | None, text: str = "") -> str:
    """这一屏该用哪句模型解释：先 ``unsupported_reason``（成句、引用客户那个词），
    再退 ``gap``（那句"差在哪一层"），两道都由 :func:`model_say_ok` 判；都不合格回空串。"""
    for key in ("unsupported_reason", "gap"):
        # 这里**不传 candidates**：那道闸要求"句里出现候选之一"，而 `gap` 天生只说
        # 差在哪一层（「前后两帧之间的位置变化」），传了就把这类句子全拦回模板
        got = model_say_ok(str((ext or {}).get(key) or ""), lang="", text=text)
        if got:
            return got
    return ""


def no_event_text(text: str = "", lang: str = "", say: str = "") -> str:
    """追问都答了还是落不到任何事件上：这一屏说的是"您那句缺了哪一样、照着怎么说"。

    12-13 他这两句把写法改了（「追问的那一句和客户的原话有啥关系，套路吧」）：

    * **能贴客户那句就让模型写**：``say`` 传模型那句解释（调用方给 :func:`no_event_reason`，
      实测这类句子上它回的是「画面识别需要明确对象，『动静』没有说清是人、车还是其他东西，
      也可能指声音；建议改成『晚上有人出现就提醒我』」—— 引用的是客户自己那个词）。
      仍过 :func:`model_say_ok` 那六道闸（长度、不带内部记号、不许承诺、必须有做得动的动作、
      外语屏不许夹汉字），**过不了就回模板**：这一屏宁可不贴，也不能把没核过的一句发出去。
    * **模板不许拿客户那句话当例子回举**：示范的字有七成出现在他那句里时换不举例那一版
      （动作仍在）。

    其余不变：那份常见清单不摆成"推荐"（12-09 他定的开屏不列预设清单），12-12 那句周期调度
    的说破照挂（判据见 :func:`cycle_freq_said`），外语屏仍由出口那一次整屏本地化翻。
    """
    said = re.sub(r"\s+", " ", str(text or "").strip())
    body = re.sub(r"\s+", "", str(text or ""))
    freq = cycle_freq_said(text)
    # 前半句已经引用过那句原话时不再重引一遍（A1 刚做完去重，这儿自己别又叠一次）
    short = body[:24]
    tail = ""
    if freq:
        tail = (" " + ui_text("freq_days_ask_short" if (short and freq in short)
                              else "freq_days_ask", lang, said=freq))
    got = model_say_ok(say, lang=lang)
    if got:
        return join_notes(got, tail, lang)
    # 12-12：这一句从**结果**换成**原因**。「还没落到一个可监控的事件上」是我们这边的说法，
    # 客户读不出自己那句哪儿缺了；改成两种看得出的原因：整句没有可认的内容（纯数字、纯标点），
    # 或者说了别的、没说盯什么对象。判据只用句子本身，不另立词表。
    _blank = not re.search(r"[\u4e00-\u9fa5A-Za-z]", said)
    _q = "这句没说要盯什么 —— 是人、车，还是包裹？"
    if _blank:
        head = (f"「{said[:24]}」我没看懂，像是一串没有内容的字。" if said
                else "这句我没看懂，像是一串没有内容的字。")
    else:
        head = f"「{said[:24]}」{_q}" if said else _q
    return join_notes(head + (_NO_EVENT_ASK_PLAIN if _echoes(body, _NO_EVENT_EXAMPLE)
                              else _NO_EVENT_ASK), tail, lang)


def _events_only_lang_line(lang: str | None) -> str:
    code = lang_of(lang)
    if not code or base_lang(code) == "zh":
        return ""
    return (f"\n- 这一句是 {lang_label(code)} 的会话：事件写法用那一门语言，"
            "能对上规范层四个词的仍给那四个中文原词")


def _events_only_region_note(regions: Any) -> str:
    """补抽那一份小正文里唯一涉及区域的一句：客户圈的块名 + 什么时候该写成对象。

    没圈块时回空串 —— 那一版正文与加这一格之前逐字节相同（钉基线的测线管着这件事）。
    """
    names = [str((r or {}).get("name") if isinstance(r, dict) else r or "").strip()
             for r in (regions or [])]
    names = [n for n in names if n]
    if not names:
        return ""
    return ("\n- 客户在这张画面上圈好的检测区域有：" + "、".join(names)
            + "。这一句点到其中哪一块，那一条就写成 "
              "{\"label\": \"事件写法\", \"regions\": [\"块名\"]}（块名逐字照抄，别自己造）；"
              "这句没提地点就仍写字符串，也别把没提到的块挂上去。")


async def extract_events_only(text: str, *, lang: str = "",
                              regions: Any = None,
                              model: str | None = None,
                              enable_thinking: bool | None = None,
                              fallback: str | None = None,
                              usage_out: dict | None = None) -> dict:
    """只问「这一句新提到哪些事件」的那一遍补抽；打不通或答得不合形状就当没补到。

    为什么要有这一遍：11-26 实测「草稿里已有人员出现 + 这句说有车辆也提醒」在整份意图正文
    那一趟 6 轮只并上 3 轮 —— 小模型倾向把草稿那份清单原样抄回来，判据写在正文里也压不住。
    这一份小正文不问别的，只问这句说了哪些事件，并集由程序做，说过的话就不会被下一句顶掉。

    ``regions`` 是 12-01 补的：客户第二句挂在「要不要特定时间段？」后面时，understand
    那一步整段是缓存的（trace 里那一格 status=cached），块的归属只剩这一格能拿到 ——
    不给块名，客户说的「电动车停放区有车也要通知我」就永远落不成绑定。
    """
    empty = {"focus_events": [], "mute_events": []}
    try:
        raw, _used = await with_fallback(
            lambda model: chat_completion(
                ap.body(ap.FLOW_CONFIG, ap.NODE_UNDERSTAND, "events_only",
                        lang_line=_events_only_lang_line(lang),
                        region_note=_events_only_region_note(regions)),
                text, temperature=0.0, model=model,
                enable_thinking=enable_thinking, usage_out=usage_out),
            model=model, backup=fallback)
        d = _safe_json(raw)
    except Exception:
        return empty
    if not isinstance(d, dict):
        return empty
    return {"focus_events": rule_items(d.get("focus_events")),
            "mute_events": rule_items(d.get("mute_events"))}


async def extract_time(text: str, *, model: str | None = None,
                       enable_thinking: bool | None = None,
                       fallback: str | None = None,
                       usage_out: dict | None = None) -> dict | None:
    """从一句话中抽取时间段（澄清回答用）；无法解析返回 None。

    ``model`` / ``enable_thinking`` / ``fallback`` 与 :func:`extract_intent` 同一个意思：
    流程按节点传档，不传就照旧。

    ``usage_out`` 同 :func:`extract_intent`。这一路连「解析不出来」都是正常返回（None →
    流程按全天兜底并写一句提示），所以账更要放在调用方手里：抽中没抽中都花的是同一笔钱，
    只看返回值永远读不到「这句没认出来的回答也要钱」。
    """
    try:
        raw, _used = await with_fallback(
            lambda model: chat_completion(
                ap.body(ap.FLOW_CONFIG, ap.NODE_CLARIFY_TIME, "system"),
                text, temperature=0.0,
                                          model=model, enable_thinking=enable_thinking,
                                          usage_out=usage_out),
            model=model, backup=fallback)
        d = _safe_json(raw)
    except Exception:
        return None
    return norm_tr(d) if isinstance(d, dict) else None


# ---------------------------------------------------------------------------
# 图片感知（报警抓图 → 场景/事件/归一化目标坐标）
# ---------------------------------------------------------------------------
def bbox_to_unit(bbox) -> list[float] | None:
    """一个框 → ``[x1, y1, x2, y2]``，**只认 0~1 归一化**；形状或取值不对回 ``None``。

    全工程只有这一把尺子：入参（``config.regions[].bbox``）、模型给的目标框、对外发出去的
    每一格，都是 0~1、左上角为原点、按整张图（多路画面拼接后的那一张）算。以前这里还收
    一种 0~1000 的相对坐标并就地除 1000，那是照着一档早已下架的模型写的（模型名不再出现在这里）—— 实测最近 200 条
    任务里 13 块区域、324 个目标，**没有一个数越过 1**，那条分支一次都没生效过；留着它反而
    会把「模型越界写错」悄悄读成另一个意思（0.35 和 350 谁是谁说不清）。现在越界就是越界，
    入参侧报错、输出侧丢框，不猜。

    换像素是 ``round(x × W)``（W 取这条报警的 ``image_width``，高同理），没有第三种尺度。
    留 6 位小数：4 位时每格最多差 0.00005，摊到 3000 宽是 0.15 像素 —— 一像素以内本来不该
    重画，但没必要让对方对着我们的数字再补一位。
    """
    if not (isinstance(bbox, list) and len(bbox) == 4
            and all(isinstance(v, (int, float)) and 0 <= v <= 1 for v in bbox)
            and bbox[0] < bbox[2] and bbox[1] < bbox[3]):
        return None
    return [round(float(v), 6) for v in bbox]


#: 一次感知最多收多少条命中判定（关注 + 勿扰两边各 20 项，再加余量；超出的按模型输出顺序丢）。
RULE_HITS_MAX = 60




def negative_label(label: Any) -> str:
    """这个写法是不是**缺失类事件**（「快递不在」「门口无人」），是就回那个对象。

    12-12 定：缺失类是一个**正经事件名**，由识别侧报进 `detected_events`（见提示词第 3 条尾），
    命中判定仍是"标签出现在报出的事件里"那一条 —— 代码不做"没报出就算命中"的取反，
    因为那种逻辑客户读不懂（他这句：「门口无人」普通人看得懂，"人出现了但不在那块"是程序逻辑）。
    这一格只用来认形状：屏显那句要说"这块看不到它"、精度提示要挂那句。
    """
    got = re.match(r"^(.+?)(?:不在|不见了|没出现|未出现|无人|没有人)$",
                   norm_label(str(label or "").strip()))
    return got.group(1).strip() if got else ""


def _clean_rule_hits(raw, detected: list[str]) -> list[dict]:
    """洗模型给的 ``rule_hits``，并把「依据必须落在 detected_events 里」这道闸执行掉。

    没有这一格是正常路径（替身感知、没配规则的请求都不会给），不是错误，所以这里不抛。
    形状不合的项（不是对象、kind 认不出、rule 不是文本）整条丢掉 —— 丢掉的方向是
    **不命中**：宁可少推一条，不能拿一条没法解释的依据去推。
    """
    if not isinstance(raw, list):
        return []
    known = set(detected)
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for item in raw[:RULE_HITS_MAX]:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "").strip().lower()
        if kind not in ("focus", "mute"):
            continue
        rule = norm_label(item.get("rule"))
        if not rule or (kind, rule) in seen:
            continue
        seen.add((kind, rule))
        basis = norm_label(item.get("basis"))
        hit = bool(item.get("hit"))
        if hit and basis not in known:
            # 依据不在这一帧报告过的事件里 —— 这条命中没有事实撑着，退回不命中。
            hit, basis = False, ""
        count = _clean_count(item.get("count"))
        row = {"rule": rule, "kind": kind, "hit": hit, "basis": basis}
        if count:
            row["count"] = count
        out.append(row)
    return out


def _clean_count(raw: Any) -> dict | None:
    """``rule_hits[].count`` 那份「这一类要几个」：形状不合就当没给。

    这一格必须跟着清洗活下来 —— 12-02 第一版把它在 :func:`_clean_rule_hits` 里重建掉了，
    于是 ``_count_check`` 在生产链路上一次都没拿到过依据，测线抓出来的正是这个。
    类别只认那八个 ``base``（值域锁死，与 :func:`target_base_of` 同一把尺子），
    个数要正整数，模式只认「超过 / 至少」；「恰好等于」那一类在配置侧就拒了，这里不收。
    """
    if hasattr(raw, "model_dump"):
        # 入参闸门那一头 ``RuleEvent.count`` 是 pydantic 模型对象，不是 dict：
        # 只认 dict 的话这条阈值在这里当没给，宏视原样推回来的「至少 8 个人才算」就没了
        # （12-10 他点的第 5 条；``rule_regions`` 那边早就两种形状都认，这一格不该例外）。
        raw = raw.model_dump()
    if not isinstance(raw, dict):
        return None
    base = str(raw.get("base") or "").strip()
    if base not in TARGET_BASE:
        # 类别落在八个之外就当这条没给阈值（宁可不压，也不替客户猜类别）：
        # 退成「无」会让 _count_check 拿 base=无 去数目标 → 数到 0 → 客户配的规则当场不命中
        return None
    try:
        need = int(raw.get("need"))
    except (TypeError, ValueError):
        return None
    if need <= 0 or need > EVENT_MAX_COUNT * 100:      # 明显不是个阈值的就是乱填
        return None
    mode = str(raw.get("mode") or "").strip()
    return {"base": base, "need": need,
            "mode": mode if mode in ("超过", "至少", "正好") else "至少"}


def _clean_targets_attr(raw, allowed: set[str], n_targets: int,
                        *, strict_keys: bool = False) -> dict:
    """洗「说法 → 目标下标」：键必须在 ``allowed`` 里、下标必须在范围内。

    两条链路共用这一把尺子：

    * ``event_targets``（配了几何区域时）：``allowed`` 是清洗后的 ``detected_events``，
      键要先过 :func:`norm_label` —— 模型给的事件写法和报告里那条可能差个空格；
    * ``watch_targets``（点名要坐标时）：``allowed`` 是**调用方给的名单**，逐字比 ——
      这一格的用途是把框交回给念着那个名字的人，改写一次就对不上他下游的键。

    两种脏数据必须当场剔掉，不能留：键是编出来的（那会凭空多出一条没报告过的结论、或者
    一个客户没要的框）、下标越界（越界一个就指到别的目标上，那比少答一条危险得多）。剔掉的方向是**判不了**，不是「没有」——
    和 ``time_in_range`` 的三态同一条规矩。
    """
    if not isinstance(raw, dict):
        return {}
    out: dict[str, list[int]] = {}
    for key, idx in raw.items():
        word = str(key or "") if strict_keys else norm_label(key)
        if word not in allowed or not isinstance(idx, list):
            continue
        good = [i for i in idx if isinstance(i, int) and not isinstance(i, bool)
                and 0 <= i < n_targets]
        if not good:
            continue
        out[word] = sorted(set(good))
    return out


def split_event_layers(detected: list[str], raw: Any) -> tuple[list[str], list[str]]:
    """按模型标的层把 ``detected_events`` 拆成 ``(规范层, 细节层)`` 两份，顺序照原样。

    判据归模型、代码只校验依据 —— 和 ``base``、``rule_hits.basis``、``event_targets`` 同一条
    口径。**为什么不拿** ``supported_events()`` **那 7 个词自己比**：

    * 那份清单在设置中心可编辑（它本来就是「写法示例」，11-23 起不再当值域），拿它切出来的
      两份列表就成了对方要依赖的契约 —— 客户改一格配置，对外的字段含义跟着漂；
    * 非中文会话里细节层是用那门语言写的（``person carrying a package``），而规范层四个词
      仍是中文原词，字符串比对会把「模型认为自己是规范层」的那种写法判成细节层。

    三条闸：键必须逐字在 ``detected_events`` 里（编出来的事件不进任何一份）；值只认「规范」
    （其余一律落细节层，包括 ``\"标准\"`` 这种近义写法）；**模型没标的按细节层收** ——
    这一格只是把两层分开摆给对方看，标错、漏标都不该影响任何判定，所以这里不报错、不重试。
    """
    marks = raw if isinstance(raw, dict) else {}
    canonical, detail = [], []
    for word in detected:
        if str(marks.get(word) or "").strip() == "规范":
            canonical.append(word)
        else:
            detail.append(word)
    return canonical, detail


def validate_perception(d, *, watch: list[str] | None = None) -> dict:
    """校验并清洗感知输出（坐标只认 0~1，越界的框就地丢弃）。

    模型真实输出和「模拟页」提交的替身都走这一把尺子。11-23 起**事件标签不再比清单**：
    画面里认出什么就回什么，所以 ``detected_events`` 只做写法归一、去重和形状剔除；
    框仍然要合规（越界的框会被剔除），两条路同源可比。

    失败抛 :class:`common.error_codes.AlarmError`，码按文档 §5.4.4.5 分：字段整个不是
    对象 / 数组形状不对 → 「模型返回结果不符合标准」；约定的必填字段没有 → 「必要字段缺失」。
    """
    if not isinstance(d, dict):
        raise ec.AlarmError(ec.RESULT_INVALID, f"感知结果不是 JSON 对象，而是 {type(d).__name__}")
    if d.get("scene") not in supported_scenes() + ["其他"]:
        d["scene"] = "其他"
    ev = d.get("detected_events")
    if not isinstance(ev, list):
        raise ec.AlarmError(ec.RESULT_INVALID,
                            f"detected_events 必须是数组，现在是 {type(ev).__name__}")
    kept = dedupe_labels(ev)
    d["detected_events"] = kept
    # 模型给两层标的这一格：洗过之后留「事件 → 层」那份（只留 detected_events 里真有的、
    # 值只认「规范」，其余落「自拟」）。出口那两份列表从这一格现算，不在这里预先拆好，
    # 免得同一件事在感知和匹配两处各拆一遍、日后漂开。
    layers = {w: ("规范" if str((d.get("event_layers") or {}).get(w) or "").strip() == "规范"
                  else "自拟") for w in kept
              if isinstance(d.get("event_layers"), dict)}
    if layers:
        d["event_layers"] = layers
    else:
        d.pop("event_layers", None)
    # 命中判定那一格：模型给就收，不给也当正常（替身路径、没配规则的请求都不会给）。
    # 这里只洗形状，**依据校验也在这里做**：basis 必须逐字出现在清洗后的 detected_events 里，
    # 对不上就把这条命中退回 false。放在清洗这一步而不是比对那一步，是因为回灌重试拿到的是
    # 新一份输出，两份都得走同一把尺子；也保证 match() 拿到的 hits 已经是可信的，
    # 不会出现「依据是一个画面里没报告过的词」这种没法向客户解释的命中。
    #
    # 洗完全空就**不写这一格**：替身剧本的正文本来没有它，凭空补一个空数组会让
    # 「剧本正文本身就是合规输出」那条测线报红（11-24 就是这么抓到的），存储里也多一格。
    # 注意这不是把「模型明确判不成立」丢掉：那种项仍然留在表里（hit=false），match() 看得到
    # 就不退回字符串比对；只有整格缺失（没答、答得全是畸形项）才走老判据。
    hits = _clean_rule_hits(d.get("rule_hits"), kept)
    if hits:
        d["rule_hits"] = hits
    else:
        d.pop("rule_hits", None)
    # 写法不合形状的项（空串、非文本、超 12 字、超 20 条多出来的）在这里就地丢弃，
    # **不再另起一格回显**：dev 库最近 200 条真任务与今天 12 次真机识别里，那一格从没非空过，
    # 留着就是契约里一个永远为空的字段。真出现畸形输出时，rationale 与 summary 会带着模型
    # 自己的话说清看到了什么，排障看任务详情那一格就够。
    targets = []
    for t in d.get("targets") or []:
        if not isinstance(t, dict):
            continue
        vals = bbox_to_unit(t.get("bbox"))
        if vals is None:
            continue
        conf = t.get("confidence", 0.5)
        base_cn, base_code = target_base_of(t.get("base"), t.get("label", ""))
        raw_label = str(t.get("label", ""))
        if base_cn == "车牌":
            # 牌面原文归一（去空格与各种点、拉丁大写）：比对不能靠一个空格绊倒。
            # 只归一不删：删一个框比留一个长得不太像的框更危险，宏视拿到的还是同一条目标
            raw_label = plate_label_clean(raw_label) or raw_label
        targets.append({"label": raw_label,
                        "base": base_cn, "base_code": base_code,
                        "bbox": vals,
                        "confidence": round(float(conf), 4) if 0 <= conf <= 1 else 0.5})
    d["targets"] = targets
    # 事件与目标的对应（只有请求带了 config.regions 时模型才会给这一格）。
    # 洗完全空就**不写这一格**：替身剧本的正文本来没有它，凭空补一个空 dict 会让
    # 「剧本正文本身就是合规输出」那条测线报红 —— 这条昨天在 rule_hits 上刚踩过一次，
    # 今天同一个错在第二格上重犯，说明「没有就不给」得写成一条通用规矩而不是逐格记得。
    targets_attr = _clean_targets_attr(d.get("event_targets"), set(kept), len(targets))
    if targets_attr:
        d["event_targets"] = targets_attr
    else:
        d.pop("event_targets", None)
    # 点名要坐标那一格（只有请求带了 config.watch_objects 时模型才会给）：名单外的键整条剔掉，
    # 不替客户凑一个他没要的框。同样「没有就不给」，替身剧本与没点名的请求都不带这格。
    watch_attr = _clean_targets_attr(d.get("watch_targets"),
                                     {str(w or "") for w in (watch or [])},
                                     len(targets), strict_keys=True)
    if watch_attr:
        d["watch_targets"] = watch_attr
    else:
        d.pop("watch_targets", None)
    d["has_valuable_target"] = bool(d.get("has_valuable_target"))
    if not isinstance(d.get("summary"), str) or not d.get("summary"):
        raise ec.AlarmError(ec.FIELD_MISSING, "感知结果缺必要字段 summary")
    if not isinstance(d.get("rationale"), str):
        d["rationale"] = ""
    return d


async def inline_image(image_url: str) -> str:
    """把要送模型的图统一变成 data URL：已经是 data URL 的原样返回，否则我方下载再转。

    取图口单独放一个函数，是为了让测线能只打桩这一层：视觉替身今天不看图、只看调用次数，
    真下载会让所有报警测线去连一个假地址。
    """
    from common import uploads

    url = str(image_url or "")
    if url.startswith("data:") or not url:
        return url
    return uploads.data_url(await uploads.fetch_image_bytes(url))


def _rule_hits_note(rules: dict | None) -> str:
    """把用户设的关注/勿扰原话拼成附加句；两边都空就不追加（省那次输出开销）。

    填进去的是**原话**、不是归一后的写法：这一格的用途就是让模型按用户怎么说去判，
    归一一次就等于我们自己又造了一层码表。空项与非文本由 :func:`dedupe_labels` 顺手清掉，
    和入参闸门同一把尺子，不出现「闸门放过、提示词里又消失」那种两套判据。
    """
    cfg = rules or {}
    focus = rule_labels(cfg.get("focus_events") or [])
    mute = rule_labels(cfg.get("mute_events") or [])
    if not focus and not mute:
        return ""
    return ap.body(ap.FLOW_RECOGNIZE, ap.NODE_PERCEIVE, "rule_hits_note",
                   focus="、".join(f'"{w}"' for w in focus) or "（无）",
                   mute="、".join(f'"{w}"' for w in mute) or "（无）")


async def perceive(image_url: str, region: str | None = None,
                   model: str | None = None,
                   lang: str = "",
                   enable_thinking: bool | None = None,
                   fallback: str | None = None,
                   usage_out: dict | None = None,
                   rules: dict | None = None,
                   regions: list[dict] | None = None,
                   watch: list[str] | None = None) -> dict:
    """视觉感知：报警抓图 → 场景/事件/目标归一化坐标。非法输出回灌重试 3 次。

    抛 :class:`common.error_codes.AlarmError`：调用方的异常一类归一类（超时、下载不到图、
    网关坏了），内容不合约定的那两遍重试之后按**最后一次**的码出去 —— 回灌是为了让模型
    自己改，不是为了换个错误码。

    ``model`` / ``enable_thinking`` 与 :func:`extract_intent` 同义：档位由流程按**节点**
    传（编排台上 ``perceive_image`` 那一档），这里不自己读配置 —— 视觉这一档和文本的
    「默认大模型」是两层不同的东西，落到共享核心里读配置就把 PIA 的扫描件兜底也一起换了。

    ``fallback`` 是视觉备用档（``ALARM_VL_FALLBACK_MODEL``）：主档打不通就换它再打一次，
    不重试原档。返回体里的 ``model`` 记的是**实际出结果的那一档** —— 换过档还报主档名字，
    等于让报表和「这一条是谁认出来的」一起说谎。

    返回体里还带 ``usage``：这一条报警真花掉的 token 账（含 Schema 回灌的这几遍、含换档
    那一遍），来自 ``vl_completion`` 的 ``usage_out``。``usage`` 与 ``model`` 一样属于记账
    与排障，不进对外契约。

    ``usage_out`` 让**调用方**持有这个桶：三次都没拿到合规结果时这里抛异常，返回体就没了，
    但钱是三遍真花出去的。桶在调用方手里，异常照样把账留在原地，步骤的失败信封得以带上它。
    不传就是自己记一笔、只随成功返回体出去（同步接口那条路今天就这样）。
    """
    system = _perceive_system(lang, rules)
    user = ap.body(ap.FLOW_RECOGNIZE, ap.NODE_PERCEIVE, "user")
    if region:
        note = ap.body(ap.FLOW_RECOGNIZE, ap.NODE_PERCEIVE, "region_note", region=region)
        if note:
            user += "\n" + note
    # 命中判定交给这一次调用：把用户设的关注/勿扰原话附进去，模型回 rule_hits。
    # 为什么不在代码里比字符串（那是今天的行为）：客户写「人员经过」、模型给「人员出现」，
    # 字面不等就落空 —— 11-24 实测这种写法在代码臂上 0/6 全灭。也不是加一张别名表能收的：
    # 自然语言写法是开放集合，还要乘 24 种语言，那张表维护不动，而且等于把宏视刚换掉的
    # 码表捡回来。成本实测 +0~3%（只有带规则的请求多吐那几十到几百个输出 token）。
    hits_note = _rule_hits_note(rules)
    if hits_note:
        user += "\n" + hits_note
    # 配了几何区域时再要一层「事件 ↔ 目标下标」的对应：代码拿它去算每条事件落在不落在
    # 区域内。这笔输出只在真带区域的请求上花（没配区域的流量一分不多），理由与不交给
    # 代码自己连表的理由都写在 PERCEIVE_REGION_EVENTS 那段注释里。
    if regions:
        # 只把名字与框给模型，区域结论一个字都不要它说 —— 几何由代码按中心点算。
        brief = [{"name": r.get("name") or f"区域{i + 1}", "bbox": r.get("bbox")}
                 for i, r in enumerate(regions) if r.get("bbox")]
        if brief:
            user += "\n" + ap.body(ap.FLOW_RECOGNIZE, ap.NODE_PERCEIVE, "region_events_note",
                                   regions=json.dumps(brief, ensure_ascii=False))
    # 点名要坐标：客户念着哪个说法，就得按那个说法原样把框还给他（键逐字比，不改写）。
    # 只在这一次调用里多要一格下标，不另起一次模型请求；没点名的流量一分不多花。
    names = [str(w or "").strip() for w in (watch or []) if str(w or "").strip()]
    if names:
        user += "\n" + ap.body(ap.FLOW_RECOGNIZE, ap.NODE_PERCEIVE, "watch_targets_note",
                               watch=json.dumps(names, ensure_ascii=False))
    # 取图统一在我方这一侧完成：甲方给的是 OSS 内网端点的预签名地址，阿里云的抓取服务
    # 不在他们的 VPC 里，把地址原样递过去必然取不到（11-20 实测：同地域 ECS 0.006 秒拿到
    # 403、公网侧连接超时）。下载只做一次，回灌重试与换备用档都复用这一份字节。
    # 下载失败保持 frame_bytes 给的 IMAGE_UNAVAILABLE，不套 classify_exc —— 那会把取图问题
    # 报成「模型调用失败」，宏视按码分支就去查模型侧了。
    image_url = await inline_image(image_url)
    # 尺寸在**内联之后**量：那时手里才是真字节（假地址、替身那两路量不出东西，回 None，
    # 出口也就不凭空多这一格）。量到就随感知正文带出去，出口那一格由 match 搬运。
    from common import uploads as _uploads

    measured_size = _uploads.measure_data_url(image_url)
    usage: dict = usage_out if usage_out is not None else {}
    last: ec.AlarmError | None = None
    for _ in range(3):
        try:
            raw, used = await with_fallback(
                lambda model: vl_completion(system, user, image_url, model=model,
                                            enable_thinking=enable_thinking,
                                            usage_out=usage),
                model=model, backup=fallback)
        except Exception as e:
            raise ec.classify_exc(e) from e
        try:
            data = _safe_json(raw)
        except Exception as e:
            last = ec.AlarmError(ec.AI_PARSE_FAILED, f"模型返回的不是 JSON（{e}）")
        else:
            try:
                p = validate_perception(data, watch=watch)
            except ec.AlarmError as e:
                last = e
            else:
                p["model"] = used or default_vl_model()
                p["usage"] = usage
                if measured_size:
                    # 我方从图头量到的真实尺寸：出口据此派生 pixel_bbox，调用方不声明
                    # image_width/height 也能给。量不到（假地址、替身）就不带这一格。
                    p["measured_size"] = [int(measured_size[0]), int(measured_size[1])]
                return p
        hint = ap.body(ap.FLOW_RECOGNIZE, ap.NODE_PERCEIVE, "retry",
                       detail=last.detail)
        if hint:
            user += "\n\n" + hint
    raise last or ec.AlarmError(ec.RESULT_INVALID, "连续 3 次没有得到合规的感知结果")


# ---------------------------------------------------------------------------
# 候选区域识别（配置链路：一张抓图 → 用户可勾选的值守区域框，文档 §5.2.4）
# ---------------------------------------------------------------------------
#: 一次最多给用户勾几个区域。这个数同时出现在提示词和清洗闸里：只写一处，要么
# 模型给了 8 个页面画不下，要么闸放宽到 8 个而提示词还在喊 6 个。
#: 值守区域的块数上限。**两处共用这一格**：模型从一张图切出多少候选区域（:func:`validate_regions`），
#: 和宏视在 ``config.regions`` 里最多能带几块（``api/recognize.AlarmConfig``）。以前是两个数
#: （生成 6、入参 8），同一件事两套说法，对客文档只能写其中一个。
REGION_LIMIT = 8
#: 一块区域的名字最长几个字。同一条约束在入参模型（``api/recognize.Region``）和模拟页的
#: 输入框上各写一遍，迟早漂一次；这一格是唯一的出处，页面那侧走清单现读。
REGION_NAME_MAX_CHARS = 32

_REGION_SCHEMA = """{
  "regions": [{"name": "区域名称", "bbox": [x1, y1, x2, y2]}]
}"""

_REGION_SYSTEM = """你是安防摄像头的画面分区引擎。请把这张监控画面切成用户可以直接勾选的值守区域，严格按 JSON Schema 输出，不要任何解释文字。

【输出 JSON Schema】
{schema}

【字段要求】
1. 最多 {limit} 个区域，按重要程度从前往后排；
{name_rule}
3. bbox=[x1,y1,x2,y2]，**用 0~1 的小数表示**（例如 0.23 而不是 224），x1<x2，y1<y2；
4. 区域之间不要大面积重叠，画面里覆盖不到的空白不用硬补；
5. 整幅糊成一片、认不出功能区时 regions 输出空数组，不要凑数。"""

#: 第 2 条（区域名怎么写）按 lang 换的一份。
#: 不带 lang、传 zh、传 cn 时**逐字节是原来那句中文** —— 这份正文没有基线钉子钉着，
#: 一旦默认值漂了没人报，所以把「不变」写成测线（``test_the_region_naming_line_is_unchanged``）。
_NAME_RULE_ZH = ("2. name：不超过 8 个汉字的中文功能区名称，写画面里那块地方是干什么的"
                 "（如「店门口」「人行通道」「电动车停放区」），不要写「区域1」这种没有信息量的名字；")


def region_name_rule(lang: str = "") -> str:
    """候选区域的名字用哪种文字给。

    为什么这一口也要 lang：``/api/ai/regions`` 以前没有 ``lang``，不管谁问都回中文名 ——
    泰语、阿拉伯语的终端用户在设置页上看到的是「店门口」「人行通道」这种他读不懂的字，
    而这一格的名字**就是他随后勾、随后进 config.regions 的那个键**，不是纯装饰。

    尺子用 :data:`LANG_WRITING` 那张码表（键是语言码），**不是** :func:`base_lang` ——
    那一函数只有中英两支（``base_lang("th") == "en"``），拿它判「该不该出中文」会把
    泰语、俄语一路判成英文底稿。
    """
    code = lang_of(lang)
    if not code or code == "cn":
        return _NAME_RULE_ZH
    label = lang_label(code)
    if code == "cht":
        return ("2. name：用繁體中文寫那块地方是干什么的功能区名"
                "（如「店門口」「人行通道」「電動車停放區」），不超過 8 個字；"
                "不要寫「區域1」這種沒有信息量的名字；")
    scripts = LANG_WRITING.get(code, ((), ""))[0]
    tail = "" if "han" in scripts else "名字里不要出现汉字。"
    return (f"2. name：用 {label} 写那块地方是干什么的功能区名（例如门口、人行通道、"
            f"电动车停放区那一类说法，翻成 {label} 的惯用词），"
            f"不超过 4 个词或 8 个词字符，不要写「区域1」这种没有信息量的名字；{tail}")


def region_names_in_writing(regions: list, lang: str = "") -> bool:
    """这一批名字是不是真用了 ``lang`` 那门文字写的（空数组算过 —— 那是合法的「认不出」）。

    判据与整屏本地化同一把尺子（:data:`LANG_WRITING` 那份文字系统表）：表外的码
    没有尺子可拿，那种情况一律放过，不拿一个我们没有校对过的标准去拦别人。
    """
    code = lang_of(lang)
    if not code or code == "cn":
        return True
    scripts = LANG_WRITING.get(code, ((), ""))[0]
    if not scripts:
        return True
    for one in regions or []:
        name = str(one.get("name") or "").strip()
        if not name:
            continue
        if not any(re.search(SCRIPT_RANGES[s], name) for s in scripts if s in SCRIPT_RANGES):
            return False
    return True


def validate_regions(d) -> list[dict]:
    """候选区域清洗：只要 name + 归一化框，同名去重，条数截到 :data:`REGION_LIMIT`。

    名字**不截断**：模型给一个 12 个字的区域名，截成 8 个字可能把「东侧」截没，用户在
    页面上看到的就不是那块地方了。超长只算难看，不算错，交给界面换行。

    失败抛 :class:`common.error_codes.AlarmError`，与感知同一分法：整体不是对象 /
    regions 不是数组 → 「模型返回结果不符合标准」；一条都没留下不算失败，空数组是模型
    对「这张图认不出功能区」的合法回答。
    """
    if not isinstance(d, dict):
        raise ec.AlarmError(ec.RESULT_INVALID,
                            f"区域结果不是 JSON 对象，而是 {type(d).__name__}")
    items = d.get("regions")
    if not isinstance(items, list):
        raise ec.AlarmError(ec.RESULT_INVALID,
                            f"regions 必须是数组，现在是 {type(items).__name__}")
    out: list[dict] = []
    seen: set[str] = set()
    for it in items:
        if not isinstance(it, dict):
            continue
        name = str(it.get("name", "")).strip()
        box = bbox_to_unit(it.get("bbox"))
        if not name or box is None or name in seen:
            continue
        seen.add(name)
        out.append({"name": name, "bbox": box})
    return out[:REGION_LIMIT]


def duplicate_region_names(items: Any) -> list[str]:
    """客户画的那几块里，**名字被两块以上共用**的那些（按第一次撞名的顺序）。

    去重发生在 :func:`validate_regions`：块名是按块筛规则的键（:func:`rule_regions` 逐字比），
    两块同名就等于一块，第二块进不了草稿。以前这件事没人说 —— 界面上画了两块、回包只剩一块，
    客户读到的是「我圈的框没了」。这里只负责数出来，那句要念的话在 :func:`dup_block_note`。
    """
    seen: set[str] = set()
    out: list[str] = []
    for it in (items or []):
        name = str(it.get("name") or "").strip() if isinstance(it, dict) else ""
        if not name:
            continue
        if name in seen and name not in out:
            out.append(name)
        seen.add(name)
    return out


def dup_block_note(names: list[str], lang: str = "") -> str:
    """重名那一块要补的一句；没有重名回空串，回包形状一个字不变。

    说的是**点下去会发生什么**（只认第一块）加**怎么改**（给多出来那块换名），
    不讲去重实现在哪个函数里 —— 客户要的是这一屏能照着动作的那半句。
    """
    if not names:
        return ""
    shown = "、".join(str(n) for n in names[:3])
    if base_lang(lang_of(lang)) == "en":
        return (f" Note: the area name {shown} is used by more than one box, and only the first"
                " box is kept — rename the extra one to handle them separately.")
    return f"（注意：{shown} 这个名字有不止一块在用，保存时只认第一块 —— 要分开管就给多出来那块换个名）"


#: 拼接图最多切几格。双目/三目/四目是现有形态；再多就不是同一台设备的画面了。
PANEL_MAX = 4
#: 拼接图里**一格**的像素尺寸（素材实测：双目/三目每格都是 640×360）
PANEL_CELL = (640, 360)
#: 一格的最小边长（归一化）：rows/cols 大到让某格细成一条线，就是拿布局当借口塞垃圾
PANEL_MIN_EDGE = 0.02


def panel_layout(raw: Any) -> tuple[int, int] | None:
    """报文里的 ``frame_layout`` → ``(rows, cols)``；``None`` = 单画面，没有"第几格"可说。

    等分是 12-08 定死的口径（素材里 640×720=竖向两格、640×1080=竖向三格，每格 640×360，
    无黑边无间距）：2 目 2×1、3 目 3×1、4 目 2×2。**不等分那种机型真遇到再补每格矩形**，
    不在这里猜。
    """
    if raw is None:
        return None
    data = raw if isinstance(raw, dict) else (
        raw.model_dump() if hasattr(raw, "model_dump") else None)
    if not isinstance(data, dict):
        return None
    try:
        rows = int(data["rows"]) if data.get("rows") is not None else 1
        cols = int(data["cols"]) if data.get("cols") is not None else 1
    except (TypeError, ValueError):
        return None
    if rows < 1 or cols < 1 or rows * cols > PANEL_MAX:
        return None
    if 1.0 / rows < PANEL_MIN_EDGE or 1.0 / cols < PANEL_MIN_EDGE:
        return None
    if rows == 1 and cols == 1:
        return None
    return rows, cols


def panel_rect(rows: int, cols: int, index: int) -> list[float] | None:
    """第 ``index`` 格（从 1 开始）在整图上的 0~1 矩形。

    **行优先**：每一行从左到右、行与行从上到下 —— 4 目就是 1=左上、2=右上、3=左下、4=右下，
    这是 12-08 与客户对定的数法，不是我方推的。
    """
    if not rows or not cols or index < 1 or index > rows * cols:
        return None
    r, c = divmod(index - 1, cols)
    return [round(c / cols, 4), round(r / rows, 4),
            round((c + 1) / cols, 4), round((r + 1) / rows, 4)]


def panel_layout_from_size(width: Any, height: Any) -> tuple[int, int] | None:
    """按像素尺寸推等分布局（12-08 他拍 (a)：不让宏视多传一格）。

    素材实测每格都是 **640×360**：640×720=2×1（双目上下）、640×1080=3×1（三目上中下）、
    1280×720=2×2（四目，按定好的行优先数法）。所以只有**整除**才算推得出来：
    480×480 那种鱼眼单画面、或将来换了单路分辨率，推不出唯一布局就回 ``None`` ——
    这时没有"第几格"可说，配置照旧按整张画面，客户点到格号时那句"还没接上"仍然发得出去。
    **推不出就当没有，不猜一个布局**：猜错一次，客户说的第 3 格就变成另一幅画面。
    """
    try:
        w, h = int(width), int(height)
    except (TypeError, ValueError):
        return None
    cw, ch = PANEL_CELL
    if w <= 0 or h <= 0 or w % cw or h % ch:
        return None
    cols, rows = w // cw, h // ch
    if rows < 1 or cols < 1 or rows * cols > PANEL_MAX:
        return None
    if rows == 1 and cols == 1:
        return None
    return rows, cols


def panel_layout_of(cfg: dict | None, size: Any = None) -> tuple[int, int] | None:
    """这一台设备的格序布局：显式 ``frame_layout`` 优先，其次按图片尺寸推。

    两个来源都是"客户或设备已经告诉我们的事实"，谁也不猜；都没有就是单画面。
    """
    cfg = cfg or {}
    layout = panel_layout(cfg.get("frame_layout"))
    if layout:
        return layout
    if isinstance(size, (list, tuple)) and len(size) == 2:
        return panel_layout_from_size(size[0], size[1])
    if isinstance(size, dict):
        return panel_layout_from_size(size.get("width"), size.get("height"))
    return None


def panel_regions(rows: int, cols: int) -> list[dict]:
    """把拼接图切成几块可绑的检测区域：``[{"name": "第1格", "bbox": [...]}, ...]``。

    格与格之间用现有的 ``regions`` 那一套（0~1 归一化、块名当键），判定链路一行都不用改；
    换布局时这些矩形按 ``frame_layout`` 现算，不留一个飘掉的旧框。
    """
    out: list[dict] = []
    for i in range(1, rows * cols + 1):
        rect = panel_rect(rows, cols, i)
        if rect:
            out.append({"name": f"第{i}格", "bbox": rect})
    return out


def panel_of_bbox(bbox: Any, rows: int, cols: int) -> int | None:
    """一个目标框落在第几格（按中心点）；布局没传或框读不出来回 ``None``。"""
    if not rows or not cols:
        return None
    try:
        x1, y1, x2, y2 = (float(v) for v in bbox[:4])
    except (TypeError, ValueError, IndexError):
        return None
    cx, cy = (x1 + x2) / 2.0, (y1 + y2) / 2.0
    c = min(max(int(cx * cols), 0), cols - 1)
    r = min(max(int(cy * rows), 0), rows - 1)
    return r * cols + c + 1


def frame_index_said(text) -> int | None:
    """客户这句点到的**第几格**（「第3个画面」「第2路」「屏3」）；没说或数不出回 ``None``。

    只从现有那把尺子 :data:`_FRAME_ORDER_RE` 上取序号，不在别处再抄一遍写法；
    「两个屏都看得到」这种没有序号的说法回 None —— 那是去重需求，不是点某一格。
    """
    m = _FRAME_ORDER_RE.search(str(text or ""))
    if not m:
        return None
    n = _cn_num(m.group(1))
    return n if n and 1 <= n <= PANEL_MAX else None


def panel_block_name(index: int) -> str:
    """算出来的那一格在 ``regions`` 里的块名 —— 客户听得懂的说法，也是回传比对的键。"""
    return f"第{index}格"


def _drop_panel_block(draft: dict, name: str, rect: list | None = None) -> dict:
    """撤掉我方算出来的那一格：块本身 + 规则里对它的引用一起撤。

    撤的判据是**签名**而不是记账：块名是「第N格」这种形状、且矩形等于按当前布局算出来的那一个。
    记账（``panel_derived``）在这一层靠不住 —— 界面每轮都把上一轮的回包原样放进 ``current``
    送回来，那块临时区域会跟着一起回来，只看记账就会撤不掉，客户清单里从此多一块他没画过的框。
    矩形不等的一律当客户自己圈的，不碰。
    """
    def is_ours(r: dict) -> bool:
        if str(r.get("name") or "").strip() != name:
            return False
        return rect is not None and [round(float(v), 4) for v in (r.get("bbox") or [])] == rect

    regions = [r for r in (draft.get("regions") or []) if not is_ours(r)]
    out = dict(draft, regions=regions)
    for key in ("focus_events", "mute_events"):
        fixed = []
        for item in draft.get(key) or []:
            if isinstance(item, dict):
                regs = [x for x in (item.get("regions") or []) if x != name]
                item = dict(item, regions=regs) if regs else item.get("label")
            fixed.append(item)
        out[key] = fixed
    out["panel_derived"] = ""
    return out


def _rebind_rule(item: Any, block: str) -> Any:
    """把一条规则绑到那一格：字符串写法换成 ``{label, regions}`` 对象写法。"""
    label = str(item.get("label") if isinstance(item, dict) else item or "").strip()
    if not label:
        return item
    regs = list((item or {}).get("regions") or []) if isinstance(item, dict) else []
    if block not in regs:
        regs.append(block)
    return {"label": label, "regions": regs}


def _drop_derived_blocks(draft: dict, layout, keep: str = "") -> dict:
    """把这张布局下**所有我方算出来的格块**撤干净（可以留一格不动）。

    布局一变（换机型、2×1 变 2×2）旧格号算出来的矩形就不是原来那个了，
    留着就是拿一个飘掉的框判客户的规则在不在那一路。
    """
    rows, cols = layout
    for i in range(1, rows * cols + 1):
        name = panel_block_name(i)
        if name == keep:
            continue
        rect = panel_rect(rows, cols, i)
        if any(str(r.get("name") or "").strip() == name for r in (draft.get("regions") or [])):
            draft = _drop_panel_block(draft, name, rect)
    return draft


def bind_panel(draft: dict, text: str, fresh_labels: list | None = None) -> dict:
    """客户这句点了「第N格」→ 把那一格算成一块检测区域，并把**这句带来的**规则绑上去。

    格 = 几幅整图里的第几幅（12-08 与客户对定），不是拼接图上的一块几何区域；所以这块是
    **按布局算出来的临时块**，不是客户圈的。三条护栏（这条链路今天已经出过三次"静默丢东西"）：

    - 只绑这句带来的那几条规则，客户原有的绑定一个字不动；
    - 这句没再点格号（或换了机型/布局）就把上一轮算出来的那一块连同它的引用一起撤掉，
      不留一个飘在 ``regions`` 里的临时块；
    - 客户自己圈过一块也叫「第N格」时，**以他圈的为准**，不拿算出来的矩形覆盖，
      也不把它当临时块撤走。

    布局推不出（单画面、非整除、超四格）时什么都不做：那句「这一层还没接上」照旧发得出去。
    """
    layout = panel_layout_of({"frame_layout": draft.get("frame_layout")},
                             draft.get("image_size"))
    if not layout:
        return draft
    index = frame_index_said(text)
    name = panel_block_name(index) if index else ""
    if not index:
        # 这句没点格号：上一轮算出来的那几块按签名撤掉，不留在客户的区域清单里
        return _drop_derived_blocks(draft, layout)
    draft = _drop_derived_blocks(draft, layout, keep=name)
    rect = panel_rect(layout[0], layout[1], index)
    if not rect:
        return draft
    # 客户自己圈过一块也叫这个名字：以他圈的为准，不覆盖、也不当临时块撤走
    if not any(str(r.get("name") or "").strip() == name
               for r in (draft.get("regions") or [])):
        draft = dict(draft, regions=list(draft.get("regions") or [])
                     + [{"name": name, "bbox": rect}], panel_derived=name)
    want = {norm_label(x) for x in (fresh_labels or [])}
    if want:
        # 只绑关注那几条：**勿扰只到标签级**（11-23 定的口径），客户说「第2格有人出现就提醒」
        # 不是把勿扰也收到那一格里 —— 上一版这里把 focus 和 mute 一起绑了，测线照出来的
        for key in ("focus_events",):
            draft = dict(draft, **{key: [_rebind_rule(i, name)
                                         if norm_label(i.get("label") if isinstance(i, dict)
                                                 else i) in want else i
                                         for i in (draft.get(key) or [])]})
    draft = dict(draft, panel_bound=index, panel_layout=list(layout))
    return draft


async def suggest_regions(image_src: str, *,
                          model: str | None = None,
                          enable_thinking: bool | None = None,
                          fallback: str | None = None,
                          usage_out: dict | None = None,
                          lang: str = "") -> dict:
    """视觉分区：一张抓图 → 候选区域清单。输出非法时回灌重试，最多三遍。

    ``image_src`` 直接进视觉接口的 ``image_url``：可下载的 HTTPS 地址和
    ``data:image/jpeg;base64,…`` 都行（模拟页选的本地图没有公网地址，走 base64）。

    ``lang`` 只改**区域名用哪种文字写**这一件事：坐标、条数、清洗规则一个字都不动。
    不带时逐字节是今天那份中文正文（:func:`region_name_rule`）。名字回成了别的文字
    （最常见是仍然回中文）就重问一遍，最多三遍；**三遍都不合也不报错** —— 发一份
    客户读不太懂的区域名，比这一屏直接失败有用，何况他本来就能就地改名。

    档位与 :func:`perceive` 同一层（设置中心「视觉理解模型」+「值守视觉备用档」），
    但调用点自己传：这一条是**配置时**用一次，不是每条报警都跑，成本口径和识别不同，
    将来要在编排台上单开一档改这里，不必动识别流程那两格。

    返回 ``{"regions": [{"name", "bbox"}], "model": 实际出结果的那一档}``；抛
    :class:`common.error_codes.AlarmError`，分类同 :func:`perceive`。

    ``usage_out`` 与 :func:`perceive` 同义：调用方持有这个桶，这一条真花掉的 token 账
    （含回灌的这几遍、含换档那一遍）才留在调用方手里 —— 这一路没有任务行也没有步骤正文，
    账只能由 ``/api/ai/regions`` 带在自己的响应里。
    """
    system = _REGION_SYSTEM.format(schema=_REGION_SCHEMA, limit=REGION_LIMIT,
                                   name_rule=region_name_rule(lang))
    user = "请给出这张画面的值守候选区域。"
    last: ec.AlarmError | None = None
    last_regions: list | None = None
    for _ in range(3):
        try:
            raw, used = await with_fallback(
                lambda model: vl_completion(system, user, image_src, model=model,
                                            enable_thinking=enable_thinking,
                                            usage_out=usage_out),
                model=model, backup=fallback)
        except Exception as e:
            raise ec.classify_exc(e) from e
        try:
            data = _safe_json(raw)
        except Exception as e:
            last = ec.AlarmError(ec.AI_PARSE_FAILED, f"模型返回的不是 JSON（{e}）")
        else:
            try:
                regions = validate_regions(data)
            except ec.AlarmError as e:
                last = e
            else:
                if region_names_in_writing(regions, lang):
                    return {"regions": regions, "model": used or default_vl_model()}
                # 形状合规、名字却用了别的文字：先重问一遍（这是这一趟唯一要重问的语言问题）。
                # 记着这一份，是因为三遍都不合时也要有东西可发 —— 那种情况报错最没用。
                last_regions = regions
                last = ec.AlarmError(ec.AI_PARSE_FAILED, "区域名没有用要求的语言书写")
                user += (f"\n\n上次输出的区域名不是用 {lang_label(lang_of(lang))} 写的。"
                         "bbox 与条数都不用改，只把每个 name 换成"
                         f" {lang_label(lang_of(lang))} 的说法重新输出，不要任何解释文字。")
                continue
        user += (f"\n\n上次输出不符合约定 Schema（{last.detail}）。"
                 "请严格按 JSON Schema 重新输出，不要输出任何解释文字。")
    if last_regions is not None:
        return {"regions": last_regions, "model": default_vl_model()}
    raise last or ec.AlarmError(ec.RESULT_INVALID, "连续 3 次没有得到合规的区域结果")


# ---------------------------------------------------------------------------
# 规则匹配（确定性计算：AI 只做感知，匹配判定可回归）
# ---------------------------------------------------------------------------

def _has_clock(raw: str) -> bool:
    """串里到底有没有时刻部分：日期与时刻的分隔符（``T``/``t``/空格）后面还有数字。

    要这一条是因为 ``fromisoformat`` 对只有日期的串也 succeeds，并把时刻补成 00:00 ——
    于是跨天窗「22:00~08:00」对一条 ``2026-11-16`` 一律回「在时段内」，白天窗一律回
    「不在」，看着像判过了，其实是拿一个补出来的零点判的。分隔符后必须还有数字，是为了
    认下 ``20261116T233205`` 这种基本格式，同时拒掉 ``2026-11-16T`` 这种半截写法。
    """
    return any(any(c.isdigit() for c in raw[i + 1:])
               for i in (raw.find("T"), raw.find("t"), raw.find(" ")) if i >= 0)


def in_time_range(captured_at: str | None, tr: dict | None,
                  tz: str | None = None) -> bool | None:
    """拍摄时间是否在检测时段内；无法判断返回 None。tr={"start","end"}，start>end 为跨天。

    用户配的时段是**设备当地时间**，而 captured_at 带的偏移不一定是设备当地的（宏视可能
    统一给 UTC 的 Z）。``tz`` 给了就先换算到那个时区再比：不换算的话「22:00~08:00」遇到
    一条 UTC 时间戳会整体偏 8 小时，跨天窗口尤其容易判反。

    ``tz`` 留空 = 认时间戳自带的偏移（时间戳本来就是设备当地时间时这样是对的）；时间戳
    不带偏移时无从换算，按原样比。时区名认不出来同样返回 None —— 判不了就说判不了，
    不要拿一个错的小时数去替用户决定要不要告警。

    回 None 的四种情形：没给时间戳、没配时段、格式认不出、**只有日期没有时刻**。最后
    那种在真实链路里最可能出现的是文件名（抓图路径常是 ``…/2026-11-16/xxx.jpg``），
    见 :func:`_has_clock`。
    """
    body = str(captured_at or "")
    # 拿规整过的窗比：老任务行、宏视自己填的 config 都可能写 "8:00"，字符串比会把它读反。
    # 规整不了（"25:00" 这种）按「判不了」处理，而不是拿一个错窗去替用户决定要不要告警。
    tr = norm_tr(tr)
    if not tr:
        return None
    dt = _local_dt(body, tz)
    if dt is None:
        return None
    t = dt.strftime("%H:%M")
    s, e = tr.get("start"), tr.get("end")
    if not s or not e:
        return None
    return s <= t <= e if s <= e else (t >= s or t <= e)


def _local_dt(captured_at: str | None, tz: str | None = None) -> datetime | None:
    """时间戳洗成**设备当地**的 datetime；认不出、没时刻、时区名无效 → None。

    判窗（:func:`in_time_range`）和判星期（:func:`in_window`）必须共用这一份换算，
    否则同一句「周六晚上」在两把尺子上用的是两个不同的日子 —— 海外设备 + UTC 时间戳时
    差的就是那一天（11-17 那次实测：墙上钟 100% 对、换算成北京时间后海外只有 34.5%）。
    """
    body = str(captured_at or "")
    if not body or not _has_clock(body):
        return None
    try:
        dt = datetime.fromisoformat(body.replace("Z", "+00:00"))
    except ValueError:
        return None
    if tz and dt.tzinfo is not None:
        try:
            dt = dt.astimezone(ZoneInfo(tz))
        except (KeyError, ValueError):
            return None
    return dt


def in_window(captured_at: str | None, tr: dict | None, days: Any = None,
              tz: str | None = None) -> bool | None:
    """这条画面算不算落在「生效时段 + 生效日」里。三态与 :func:`in_time_range` 一致。

    先判钟点、再判星期：钟点都不命中就不必算日子（也保证「钟点判不了」时回的是 None，
    而不是被星期那一层盖成一个假 False）。

    **跨天窗的归属口径**（写死在这里，别在界面或文档里另说一遍）：
    窗起点晚于终点 = 跨天，那么凌晨那一段（``t <= end``）属于**前一天**那个晚上。
    所以 ``days=["周六"] + 22:00~08:00`` 管的是「周六 22:00 起到周日 08:00」这一段，
    周日 22:00 起不算 —— 客户说「周六夜里」要的正是这一条；反过来把归属算到凌晨那天，
    就变成了「周日夜里」，而那没人这么说过。这一条必须在确认句里念出来（见
    :func:`days_text` 与 ``confirm_text`` 那句「生效日」）。
    """
    hit = in_time_range(captured_at, tr, tz)
    want = norm_days(days)
    if not want:
        return hit
    dt = _local_dt(captured_at, tz)
    if dt is None:
        return None
    norm = norm_tr(tr) or {}
    s, e = str(norm.get("start") or ""), str(norm.get("end") or "")
    if not (s and e):
        # **没配时段 = 全天**，这时只剩日子这一把尺子。早先这里直接回 in_time_range 的
        # None（那一格按「没配时段就判不了」设计），结果「周六全天」这种配置在周六也判不了
        # —— 客户配了生效日却拿到一个 null，比判错更难查。
        return weekday_of(dt) in want
    if hit is not True:
        return hit                          # 钟点那半不对或判不了，日子不用再看
    owner = dt
    if s > e and dt.strftime("%H:%M") <= e:
        owner = dt - timedelta(days=1)     # 跨天窗的后半段属于前一天那个晚上
    return weekday_of(owner) in want


#: 一句里能存下的提醒窗个数上限（12-07 他拍：「一句里两个以上时段现在只落第一个」改成支持三个）。
#: 超过就是配错了，**当场 400 说清**，不悄悄丢掉第三个 —— 丢掉等于客户配了三段时间、
#: 系统只按两段响，而屏上看着完全合理，那种洞没人会去翻。
TIME_RANGE_MAX = 3


def windows_of(cfg: dict | None) -> list[dict]:
    """配置里的提醒窗列表：``time_ranges`` 优先，退回单个 ``time_range``。

    整窗（``00:00~23:59``）在这里同样退成「没限定」（:func:`norm_window` 那一把尺子），
    两格都给时以 ``time_ranges`` 为准 —— 不合并、不取并集，并起来等于替客户判断他说的
    第二个窗是不是包住第一个。
    """
    cfg = cfg or {}
    raw = cfg.get("time_ranges")
    if isinstance(raw, (list, tuple)) and raw:
        out: list[dict] = []
        for tr in raw:
            n = norm_window(tr)
            if n and n not in out:
                out.append(n)
        return out[:TIME_RANGE_MAX]
    one = norm_window(cfg.get("time_range"))
    return [one] if one else []


def in_windows(captured_at: str | None, windows: list | None, days: Any = None,
               tz: str | None = None) -> bool | None:
    """落在**任一**提醒窗 + 生效日里就算命中；三态与 :func:`in_window` 一致。

    一个窗都没有 = 全天，只判日子（与单窗那条同一个口径，11-27 定死）。
    判不了的那一窗不许被别的窗盖成 ``False``：客户配了三段，其中一段的时刻读不出来，
    回「不命中」就是悄悄不报 —— 这种必须回 ``None`` 让调用方看出来是没判成，而不是判成不在。
    """
    ws = list(windows or [])
    if not ws:
        return in_window(captured_at, None, days, tz)
    res = [in_window(captured_at, tr, days, tz) for tr in ws]
    if True in res:
        return True
    if None in res:
        return None
    return False


def windows_text(windows: list | None, lang: str = "") -> str:
    """几个窗念成一句：``09:00~11:00、当天 22:00 至次日 08:00``；没有窗念「全天」。

    每个窗还是走 :func:`tr_text` 那一处（跨天必须写「次日」的理由在那边），这里只负责连读，
    免得确认屏、界面、对客稿三处各拼一遍拼出三种说法。
    """
    ws = list(windows or [])
    if not ws:
        return tr_text(None, lang)
    sep = ", " if base_lang(lang_of(lang)) == "en" else "、"
    return sep.join(tr_text(tr, lang) for tr in ws)


def is_abstract_mute(mute_events: list) -> bool:
    """勿扰事件里写了环境/画面质量类的词（起雾、反光、风吹草动…）。

    这是**从事件列表里猜**：配置侧勾的是「环境类干扰」这个布尔，落到 mute_events 里
    只剩几个关键词。所以识别侧另有 ``config["mute_abstract"]`` 这一格时不必再猜 ——
    两个都认，是因为老配置（替身剧本、宏视直传 config）里只有事件名、没有那个勾选。

    调用方必须传**未按 SUPPORTED_EVENTS 过滤**的原始列表：这些关键词本身都不是支持
    标签，过滤后的列表里一个都剩不下。
    """
    return any(any(k in str(m) for k in ABSTRACT_MUTE_KEYWORDS) for m in mute_events)


def regions_of(cfg: dict) -> list[dict]:
    """配置里的区域几何：``[{"name", "bbox"}]``；没配就是空表。

    框用 :func:`bbox_to_unit` 过一遍，所以它和模型给的目标框是同一把尺子（0~1）。**形状不对要报错，不能默默丢掉**：丢掉之后所有目标的 ``in_region`` 都会是
    false，宏视拿到的是「没有一个目标在区域内」——那不是「这次没配区域」，是一条假结论。
    和 ``frame_layout`` 那条「静默按整图跑」是同一个道理。
    """
    out: list[dict] = []
    for i, item in enumerate(cfg.get("regions") or []):
        box = bbox_to_unit((item or {}).get("bbox"))
        if box is None:
            raise ec.AlarmError(
                ec.FIELD_MISSING,
                f"入参不符合约定：regions[{i}].bbox 要的是 [x1, y1, x2, y2] 四个数、"
                f"x1<x2 且 y1<y2、每个数都在 0~1（按整张图归一化），"
                f"实为 {(item or {}).get('bbox')!r}")
        name = str((item or {}).get("name") or "").strip() or f"区域{i + 1}"
        out.append({"name": name, "bbox": box})
    return out


def in_regions(box, regions: list[dict]) -> list[str]:
    """目标框落在哪些区域里，回命中的区域名（按配置顺序）。

    判据是**框中心点**在不在区域内，不是重叠比例。选中心点有两个理由：一是它在目标正好压在
    区域线上时结论稳定（重叠比例要再定一个阈值，那个阈值没人能替宏视的业务定）；二是模型给的
    框本来就粗，用整框面积去比会把「半个身子在门里」判成不在。要换成重叠比例随时可以加，
    但那是新增一格，不是改这里的判据。

    这一格**只报事实，不过滤任何东西**：``detected_events``、``focus_hit``、``suggest_alarm``
    都不看它。11-23 宏视明确「区域只做关注提示，是否推送由我们判断」，所以位置是他们的输入、
    不是我们的结论。
    """
    if not box or not regions:
        return []
    cx = (box[0] + box[2]) / 2
    cy = (box[1] + box[3]) / 2
    return [r["name"] for r in regions
            if r["bbox"][0] <= cx <= r["bbox"][2] and r["bbox"][1] <= cy <= r["bbox"][3]]


def crowd_min() -> int:
    """几个人算聚集。宏视 11-23 给的判据是「形态 + 人数」两条一起，这条管人数那一半。

    值只进感知提示词的判据句（``{crowd_min}`` 槽位），不进契约字段、不加返回格 ——
    用户自己在需求里写了数字（「超过 5 个人」）时以那句为准，默认值只兜没说的情形。
    """
    return settings.get_int("ALARM_CROWD_MIN")


def turn_limit() -> int:
    """一轮对话最多追问几轮（``ALARM_TURNS_MAX``，0 = 不限）。

    判的是**同一个 session_id 里已经说过几句**，不是这一次运行里问了几问 —— 一次运行
    本来就只问一问（见 :func:`ambiguity_kind` 那一层的注释），堆到第四第五句还没说清的
    是跨轮次的事，所以计数只能落在会话上。0 留着是给业务「先别管轮数」的退路。
    """
    return settings.get_int("ALARM_TURNS_MAX")


def suspect_floor() -> float:
    """低于这一置信度就按「疑似」说：夜里红外黑白、远处小目标、被遮挡是三类典型来源。"""
    return settings.get_float("ALARM_SUSPECT_CONFIDENCE")


#: 承诺说法：这一句是给设备主人**降预期**的，出现这些词就等于我方把"可能"写成了"一定"
#: （12-13 他这条：这类不是承诺，交给模型说人话，但别让它顺口承诺）。
_RISK_PROMISE_WORDS = ("一定", "保证", "不会漏", "绝不会", "不会有漏", "绝对", "肯定能", "100%")


def risk_note_gate(raw, detected, *, suggest: bool) -> str:
    """模型自己写的那句提醒能不能上屏（判据见提示词 5b 那四条）。

    不合格回空串，由调用点回退到写死那两句 —— 宁可土，不能错。
    只核**核得动的**那几条：长度、承诺词、结论方向、以及句里用引号点名的事件在不在这一帧
    报出的清单里。没打引号的自由说法核不了，那部分由提示词那四条管。
    """
    note = re.sub(r"\s+", " ", str(raw or "")).strip().rstrip("。；;")
    if not note or len(note) > 60:
        return ""
    if any(w in note for w in _RISK_PROMISE_WORDS):
        return ""
    if not suggest and ("建议推送" in note or "会给您提醒" in note):
        return ""       # 结论是不推，提醒句不能反过来替我方下推送结论
    for quoted in re.findall(r"[「『\"](.+?)[」』\"]", note):
        name = quoted.strip()
        if name and not any(name and (name in str(x) or str(x) in name) for x in (detected or [])):
            return ""   # 点名了一个这帧没报出的事件
    return note


def suspect_note(perception: dict, decided: bool, lang: str = "") -> str:
    """该不该在归因里补「疑似」那半句；不用补就回空串，句子一个字不变。

    只在两个条件同时成立时才写：这一帧真有命中（或不命中要解释），而且画面里给出了目标框
    —— 置信度是从目标框上读的，一个框都没有时无从判断，不能凭空说「疑似」。
    反过来，画面明明只有 0.3 的置信度却把结论写成确定的，宏视拿去推送就是替我们背锅。
    """
    if not decided:
        return ""
    conf = [float(t.get("confidence") or 0) for t in (perception.get("targets") or [])
            if isinstance(t, dict) and isinstance(t.get("confidence"), (int, float))]
    if not conf:
        return ""
    top = max(conf)
    floor = suspect_floor()
    if top >= floor:
        return ""
    en = base_lang(lang_of(lang)) == "en"
    if en:
        return (f" (uncertain: the most confident target here is {top:.2f}, below the "
                f"{floor:.2f} threshold — typical at night under IR, for distant small "
                "objects, or when occluded)")
    return f"（疑似：这一帧最确定的目标置信度 {top:.2f}，低于 {floor:.2f}；夜里红外、远处小目标、被遮挡时常见）"


def _basis_suffix(words: list[str], basis: dict[str, str], lang: str = "") -> str:
    """归因里那句「依据：X」——只在**用户写的词和画面报告过的词不是同一个**时才加。

    全等命中时这一格是纯噪音（「人员出现（依据：人员出现）」），所以按值判、不按有没有写。
    这句是给宏视排障用的：他们看到「人员经过」命中了，需要知道我们认的是画面里有人，
    不是我们真的看出他在走 —— 单帧判不出方向这件事，说清比藏住好。

    11-25 把这件事从"排障时才知道"提前到"每条命中都写明"：后半句就挂在这同一个括弧里。
    挂的条件拿的是**代码现成的事实**（依据与原话不是同一个词），不是"用户这句话里有没有
    '经过'二字"那种词表 —— 客户的规则有 24 种语言写法，中文词表在泰语规则上一句都点不亮。
    """
    extra = []
    for w in words:
        b = basis.get(w) or w
        if b != w and b not in extra:
            extra.append(b)
    if not extra:
        return ""
    if base_lang(lang_of(lang)) == "en":
        return (f" (basis: {'、'.join(extra)}; a single frame only confirms that this subject "
                "is in view — the action itself is not part of the match)")
    return f"（依据：{'、'.join(extra)}；单帧只判到画面里有没有该主体，动作本身不参与命中）"


#: 写法里「带了一个数」的形状判据：数字配量词，或「超过/至少/以上」配数字。
#: 只判形状（这句里有没有一个数），不判语义（那数说的是人数、画面序号还是时长）——
#: 语义那一层归模型给的 ``count``，这里只决定「这次没核到个数」那句要不要说。
_COUNT_HINT_RE = re.compile(
    r"(?:超过|多于|大于|至少|最少|不少于|以上)\s*[0-9〇一二两三四五六七八九十]+"
    r"|[0-9〇一二两三四五六七八九十]+\s*(?:个|辆|只|位|台|头|人)")

#: 「超过 5 个 / 至少 3 辆」这种**写明了阈值**的说法：比较词 + 数字（+ 可选量词）。
#: 比较词只取 _COUNT_HINT_RE 同一批（封闭值域，不新造词表），数字走 :func:`_cn_num`。
#: **刻意不收裸一个「5个人」**（没有比较词）——那种形状和「四个画面」「第 3 个」这类
#: 画面序号撞车，误挂会把帧序当成人数（[[word-list-rulers-backscan-adjacency]] 的教训）。
#: 数量阈值那批比较词（封闭值域，与 _COUNT_HINT_RE 同源）：超过族 → mode「超过」，至少族 → 「至少」。
_COUNT_COMPARATORS = (("超过", "超过"), ("多于", "超过"), ("大于", "超过"),
                      ("至少", "至少"), ("最少", "至少"), ("不少于", "至少"), ("以上", "至少"))
#: 比较词之后要找一个「数字(+个)(+名词)」——数字与比较词之间允许「来了/有」这类填充词
#: （「至少来了3个人」），但**必须带个/量词/名词**才算数量，否则「至少2台设备」那种会误抓。
#: 帧序「第N个画面」撞不上：那类句子没有比较词，进不到这里。
_COUNT_NUM_TAIL_RE = re.compile(
    r"(?<!第)(?<!幅)(?<!路)(?<!屏)(?<!格)"
    r"([0-9〇一二两三四五六七八九十]+)\s*(个|辆|只|位|台|头)\s*"
    r"(人|车辆|车|猫|狗|物|件)?")
_COUNT_BASE_BY_NOUN = {"人": "人", "车辆": "车", "车": "车", "猫": "宠", "狗": "宠",
                       "物": "包裹", "件": "包裹"}
_COUNT_BASE_BY_CLASS = {"辆": "车", "只": "宠", "位": "人", "台": "车", "头": "宠"}


#: 「第 N 个画面 / 第 N 路 / 第 N 格」这一类说法的形状。
#: 只判形状，不判语义 —— 它要说的是「客户指到了画面序号这一层」，而我方到今天没有这一层
#: （格序还在宏视那一格待定，见对客稿 §13.2 第 2 条）。以前这种句子会静默丢掉那半句、
#: 只落下「人员出现」，客户以为配好了，实际整张图都在报。
_FRAME_ORDER_RE = re.compile(
    # 「第2路」「第3格」「第3个画面」「第3画面」都算点某一格；
    # 「第3个人」不算 —— 那是数量那一族，所以「个」后面必须真跟一个画面类名词
    r"第\s*([0-9〇一二两三四五六七八九十]+)\s*"
    r"(?:路|屏|画面|镜头|通道|格|个\s*(?:画面|镜头|通道|格))")

#: 数量区间那一档的**同一条形状**，三份尺子共用（判定 / 紧跟量词 / 取两头）：各写一份
#: 分隔符表迟早漂出一个洞 —— 12-07 那条「问了却没有候选」就是两份不一致照出来的。
#: 宏视语料 #20 的期望是「有条件能·追问后设（区间要拆成两条规则）」。**12-13 改了做法**：
#: 以前不拆、只按下限落一个阈值；现在仍只占「数量」那一问，但问句改成教他拆成两条
#: （判据见 :func:`count_range_pair` 与 UI_TEXTS["ask_count_split"]）。
#: 顿号那一族（「5、6 只羊」）是 12-13 补的第二个形状：两头都写了数、中间只一个顿号。
_COUNT_SPAN = (r"[0-9〇一二两三四五六七八九十]+\s*(?:到|至|~|-|—|以上|以内|、)\s*"
               r"[0-9〇一二两三四五六七八九十]+")
#: 量词后面紧跟时长单位的让路：「停了 2、3 个月」「隔 3-5 天」说的是多久，不是数了几只
#: （与 12-07 那条「量词必须紧贴区间、跨词边界会误收」同族教训）。
_NOT_DURATION = r"(?!\s*(?:月|年|周|天|小时|分钟|秒))"

_RANGE_COUNT_RE = re.compile(_COUNT_SPAN)

#: 区间**紧跟**量词的那种（「3到5个人」「三至五人」）：这才是一个没给准数的数量。
#: 不能再退一步写成"句中有区间 + 句中有量词"——「有人进店提醒我，8-10不要提醒」
#: 两头各自命中，时段被读成人数，凭空多问一句「按几个算」（12-07 全量照出来的）。
_RANGE_UNIT_RE = re.compile(_COUNT_SPAN + r"\s*[人个辆只位头台]" + _NOT_DURATION)

#: 与上面那把尺子**同一个形状**，只是把两头括起来好取数（候选阈值从原话里推，见
#: :func:`count_numbers`）。两份形状必须一致，测线拿同一批句子对着判（不一致就是
#: 「问了却没有候选」或「没问却摆了按钮」那种对不上的洞）。
_RANGE_UNIT_PAIR_RE = re.compile(
    r"([0-9〇一二两三四五六七八九十]+)\s*(?:到|至|~|-|—|以上|以内|、)\s*"
    r"([0-9〇一二两三四五六七八九十]+)\s*[人个辆只位头台]" + _NOT_DURATION)

#: 「五六个人」「三四辆车」那种两个中文数字连写、中间没有分隔符的
_CN_RUN_RE = re.compile(r"[〇一二两三四五六七八九十]{2}")
# 汉字数字只有一把转换器：:func:`_cn_num`（钟点、分钟、数量候选都从它出）。
# 这里以前另写了一张 _CN_COUNT + cn_to_int，同名覆盖一次就把「晚上十点以后」整族打回
# 「没听懂」（12-07 全量照出来的），两份表迟早再漂一次。


def count_numbers(text) -> list[int]:
    """这句里出现过的数量数字，升序去重、最多三个 —— 数量那一问的候选就从这里来。

    12-07 他拍的口径：**没有默认的 3/5/10**。客户说「3 到 5 个人」就摆 3 和 5，
    说「五六个人」就摆 5 和 6；原话里一个数字都没有（「几个人聚集」）就**不摆候选**，
    只留「直接回一句」那条路 —— 问句说有候选而下面一排是空的，客户读起来就是坏了。
    """
    s = _to_ascii_digits(str(text or ""))
    out: list[int] = []
    for m in _RANGE_UNIT_PAIR_RE.finditer(s):
        for part in m.groups():
            n = _cn_num(part)
            if n and 0 < n <= 999 and n not in out:
                out.append(n)
    for m in _CN_RUN_RE.finditer(s):
        if "十" in m.group():
            # 「十二到十五」那种已经在上面按整数取过了；这里再拆成「十」「五」会多出一个 5
            continue
        if not re.match(r"\s*[人个辆只位头台]", s[m.end():]):
            continue
        for ch in m.group():
            n = _cn_num(ch)
            if n and 0 < n <= 999 and n not in out:
                out.append(n)
    return sorted(out)[:3]

#: 要的是「一个数」而不是「一个阈值」的那几种说法（多少辆、几个、数一下、统计、一共、累计）。
#: 这种句子走的是「问句只答不存」那条出口，出路话术要跟着换一句（语料 #14）。
_COUNT_ASK_RE = re.compile(r"(?:多少|几)\s*[辆个只位台头]|数[一一]?下|统计|一共|总共|累计")


def mentions_frame_order(text: str) -> bool:
    """这句话有没有指到「第几个画面」这一层。"""
    return bool(_FRAME_ORDER_RE.search(str(text or "")))


def frame_order_said(text: str) -> str:
    """把客户那句里的「第2个画面」原样摘出来，note 里念他自己的说法。"""
    m = _FRAME_ORDER_RE.search(str(text or ""))
    return m.group(0).strip() if m else ""


def mentions_count_request(text: str) -> bool:
    """这句是不是在要一个**数**（多少辆、几辆车、数一下、统计、一共、累计）。

    与 :data:`_COUNT_HINT_RE` 的分工：那条认「规则里带了一个阈值」（有具体数字），
    这条认「问的是数量本身」（没有数字、要的是累计）—— 出路话术要给哪一种，靠这个分开。
    """
    return bool(_COUNT_ASK_RE.search(str(text or "")))


def mentions_count_range(text: str) -> bool:
    """这条规则写的是不是一档区间（而不是「超过 N」那种单头阈值）。"""
    return bool(_RANGE_COUNT_RE.search(str(text or "")))


#: 没给准数的那几种说法：几/若干/一些/大量/好几个 + 个，或「3-5 个」那种区间。
#: 与 ``_COUNT_ASK_RE`` 的分工照旧：那条认「问的是数量本身」（要一个数），
#: 这一条认「要的是阈值，但没说清是几」。
_VAGUE_COUNT_RE = re.compile(
    r"(?:几|若干|一些|好几个|很多|大量)\s*[个人]"
    # 区间必须紧跟量词：不带量词的「22:00~08:00」「12~13」是时段写法，
    # 当成"没给准数的数量"会凭空多问一句，客户刚说清时间就被问「按几个算」
    # 「五六个人」「三四辆车」：两个中文数字连着写，没有分隔符，同样没给准数
    r"|[一二两三四五六七八九十]{2}\s*(?=[人个辆只位头台])"
    # 「人群」「成群」「一群人」：说的是"很多"，一个准数都没给 —— DEV 清单 TC-INT-053
    # 要的就是这一问。这一族和 :data:`CAVEAT_EVENTS` 里「人数推断」那批字同源
    r"|(?:人群|成群|[一二两三四五六七八九十几]大?群)"
    # 12-07 宏视 DEV 复验照出的整族漏网：「会议室里人多的时候通知我」收下成「多人出现」，
    # 转头只问时间 —— 上面那几支要的是"模糊词**在前**"（很多人 / 几个），而客户这句是
    # 「人多」这种**主语在前、多在后**的说法，词序相反，一把都没接住（同族实测 9 条：
    # 人多 / 车多 / 猫狗太多 / 人很多 / 人特别多 / 人挤人 / 客人多 / 鱼太多 / 多人）。
    # 数量没给准数就得问一次（问法与候选见 :data:`ASK_COUNT`），不能让客户以为设的是
    # 「人多」、实际生效的是设置中心那格 ``ALARM_CROWD_MIN``。
    # 「多」后面紧跟量词、时长或数字的**不算**这一族，那是另一件事：
    #   「停了半个多小时」「站了二十多分钟」是时长；「放了多个包裹」「多辆车」是量词；
    #   「有多少只羊」是计数问句（仍走做不到）；「最多 3 个人」后面已经有准数。
    # 「人不多」也不能撞：否定那一句问「按几个算」是答不上的（``(?<!不)`` 挡的就是它）。
    r"|[\u4e00-\u9fa5]{1,4}(?:很|太|好|真|特别)?(?<!不)多(?![个辆只位头台样少]|[0-9〇一二两三四五六七八九十]|(?:分钟|小时|秒|天|周|年))"
    # 标签那一头：模型把「人多」写成「多人出现」「多辆车」里的「多人」「多车」（多在先）。
    # 「多辆」「多个」仍在上面那支的排除里，量词不是数量本身。
    r"|(?:多[人车狗猫鱼客])"
    r"|(?:人挤人|挤满|拥挤)"+ r"|" + _COUNT_SPAN + r"\s*[人个辆只位头台]" + _NOT_DURATION)


#: 聚集那一类说法（12-10 他定的交付方式：走第⑤格，不走追问）。
#: **不进 `_VAGUE_COUNT_RE`** —— 那把尺子一命中就触发 ASK_COUNT 那一问，而答数量那条路
#: 今天实测是坏的（`config` 回的是模型原始输出、`confirm_text=None`），把客户送进去
#: 就是拿一批句子去趟坏路。这一族只决定**第⑤格出不出现、默认值是多少**。
_CROWD_WORDS_RE = re.compile(r"聚集|扎堆|围观")


def apply_crowd_count(draft: dict | None) -> dict:
    """聚集那一类：把那个一直在生效的闸门值**真写进规则**。

    为什么必须写进去（12-10）：第⑤格摆出「至少 3 个」而规则里没有 `count`，就是
    屏上一个数、判定另一个数 —— 客户以为设了 3，实际是设置中心那格改到 5 他也不知道。
    DEV 那句话术也是这个意思：「先按 3 个人聚集在门口进行设置提醒，可以吗？」
    —— 先设好，再让他确认或改，不是让他从零填。

    只补**没带阈值**的那几条；客户自己说了数（「超过 5 个人」）的照原样留着。
    """
    d = dict(draft or {})
    for key in ("focus_events", "mute_events"):
        rows = []
        for item in d.get(key) or []:
            lab = str((item or {}).get("label") if isinstance(item, dict) else item or "").strip()
            if isinstance(item, dict) and (item.get("count") or {}):
                rows.append(item)
                continue
            base = target_base_of("", lab)[0]
            if not lab or base == "无":
                rows.append(item)
                continue
            row = {"label": lab, "count": {"mode": "至少", "need": crowd_min(), "base": base}}
            regs = (item or {}).get("regions") if isinstance(item, dict) else None
            if regs:
                row["regions"] = list(regs)
            rows.append(row)
        d[key] = rows
    return d


def count_slot(draft: dict | None, text: str = "") -> dict | None:
    """第⑤格「数量阈值」该不该出、默认值与候选是什么（12-10 他定的交付方式）。

    出现的条件三条任一：这句是聚集类、这句把数量说得没准数（区间/模糊词）、
    这份配置里已经有带阈值的规则（改这一格要能看见现值）。
    默认值优先取客户说过的数，其次取 `ALARM_CROWD_MIN` —— 那个数本来就一直在决定
    聚集算不算命中，摆出来是**说破**，不是替他新定一个（[[silent-degradation-needs-a-counter]]）。

    回 ``None`` 时这一格整格不给：不涉及数量的句子不该多出一格，否则客户每句都要
    多看一格跟他说的话无关的东西。
    """
    d = draft or {}
    rules = list(d.get("focus_events") or []) + list(d.get("mute_events") or [])
    have = [r for r in rules if isinstance(r, dict) and (r.get("count") or {})]
    labels = rule_labels(d.get("focus_events")) + rule_labels(d.get("mute_events"))
    # 判据要同时看**这一句**和**草稿里的写法**：客户答完「这条按哪个说法设」那一问，
    # 屏上发回来的就是选项文字（「门口人员出现」），聚集那两个字没了 —— 只看原话的话，
    # 第⑤格会在客户答完下一问时凭空消失（12-10 台上实测）。
    said_crowd = (crowd_like_said(text) or crowd_like_said(" ".join(labels))
                  # 跨轮记账：客户第一句说「门口聚集围观」，抽取把写法洗成「门口人员出现」，
                  # 聚集那两个字就没了 —— 第二问回来时若不认这一格，第⑤格会凭空消失
                  # （12-10 台上实测；记法与 time_said / misread_hits 同一套路）。
                  or bool(d.get("crowd_said")))
    if not (said_crowd or is_vague_count(text) or have):
        return None
    # base 必须是契约里那八个类别之一（人/车/宠/包裹/车牌/火焰/烟雾/无），**不是量词**：
    # 写成「个」存下去会被 `_clean_count` 判非法整格丢掉，客户看着设了、判定那侧等于没给。
    # 量词（count_subject 的第二个返回值）只用来念给人听。
    unit = count_subject(text, d)[1]
    base = target_base_of("", labels[0] if labels else "")[0]
    if base == "无" and said_crowd:
        base = "人"          # 聚集/围观/扎堆说的就是人数
    if base == "无":
        return None         # 认不出数的是哪一类：这一格不摆，摆了也存不下
    opts = count_options(text, d)
    nums = [int(str(o).split()[1]) for o in opts if len(str(o).split()) > 1]
    cur = (have[0] or {}).get("count") if have else None
    if not cur and nums:
        cur = {"mode": "至少", "need": nums[0], "base": base}
    elif not cur:
        cur = {"mode": "至少", "need": crowd_min(), "base": base}
    return {"options": opts, "need": int(cur.get("need") or 0),
            "mode": str(cur.get("mode") or "至少"), "base": base,
            "unit": unit, "labels": [l for l in labels if l]}


def explicit_count(text: str) -> dict | None:
    """客户把数量说成了准数（「门口超过5个人」「至少来了3辆车」）→ ``{mode, need, base}``。

    先找那批封闭值域的比较词（``_COUNT_COMPARATORS``，与 ``_COUNT_HINT_RE`` 同一批），
    再在它后面找一个「数字+量词(+名词)」——比较词与数字之间允许「来了/有」这类填充词，
    但**没有比较词就不算**（裸一个「3个人」会和「四个画面」「第 3 个」这类帧序撞车）。
    量词/名词推出类别（人/车/宠/包裹…），推不出留空由事件主体补；
    模式只落契约支持的两种（超过 / 至少），「少于/低于」不在值域里 → 当没给，不硬编。
    """
    s = str(text or "")
    comp = mode = None
    pos = len(s) + 1
    for word, md in _COUNT_COMPARATORS:
        p = s.find(word)
        if p >= 0 and p < pos:
            pos, comp, mode = p, word, md
    if comp is None:
        return None
    m = _COUNT_NUM_TAIL_RE.search(s[pos + len(comp):])
    if not m:
        return None
    need = _cn_num(m.group(1))
    if not need or need <= 0:
        return None
    noun = m.group(3) or ""
    base = _COUNT_BASE_BY_NOUN.get(noun) or _COUNT_BASE_BY_CLASS.get(m.group(2) or "", "")
    return {"mode": mode, "need": need, "base": base}


def attach_explicit_count(draft: dict | None, ec: dict | None) -> dict:
    """把 :func:`explicit_count` 的阈值落到**主体对得上、且模型没自带 count** 的事件行上。

    模型那一格优先：行里已有 ``count`` 就原样留（这是「读模型答案格」，程序只补它漏掉的准数）。
    数量类别怎么定：客户写了名词（5个**人** / 3辆**车**）→ 只挂同名别的事件，「超过5个人」
    绝不往「宠物」那行挂；只给了裸个数（「超过5个」推不出类别）时，**全表只有一个可挂事件**才挂，
    否则宁可不挂，也不把同一个数喷到好几类对象上（[[word-list-rulers-backscan-adjacency]]）。
    落出来的是 ``{"label":…,"count":{mode,need,base}}`` 这种带阈值行——契约 :class:`RuleCount`
    早支持；``count_default_note`` 因此不再念「按 N 及以上算」，``confirm_text`` 里
    :func:`count_part` 自动接上「（超过5人）」。
    """
    d = dict(draft or {})
    if not (isinstance(ec, dict) and ec.get("need")):
        return d
    ec_base = str(ec.get("base") or "")

    def _can_attach(item) -> bool:
        if isinstance(item, dict) and (item.get("count") or {}):
            return False                       # 模型已给阈值：不动
        lab = norm_label(item.get("label") if isinstance(item, dict) else item)
        base = target_base_of("", lab)[0]
        if not lab or base == "无":
            return False                       # 认不出对象类别：不硬挂
        if ec_base and ec_base != base:
            return False                       # 数量类别 ≠ 事件类别：不挂
        return True

    if not ec_base:
        # 类别推不出：只有「全表就一条能挂」时才挂，否则这条准数谁都别安
        n = sum(1 for k in ("focus_events", "mute_events")
                for it in (d.get(k) or []) if _can_attach(it))
        if n != 1:
            return d
    for key in ("focus_events", "mute_events"):
        rows = []
        for item in d.get(key) or []:
            if not _can_attach(item):
                rows.append(item)
                continue
            lab = norm_label(item.get("label") if isinstance(item, dict) else item)
            base = target_base_of("", lab)[0]
            row = {"label": lab,
                   "count": {"mode": ec["mode"], "need": ec["need"], "base": base}}
            regs = item.get("regions") if isinstance(item, dict) else None
            if regs:
                row["regions"] = list(regs)
            rows.append(row)
        d[key] = rows
    return d


def crowd_like_said(text: str) -> bool:
    """这句是不是「有若干人但没给数」的聚集类说法。"""
    return bool(_CROWD_WORDS_RE.search(str(text or "")))


def is_vague_count(text: str) -> bool:
    """这条规则写法里的数量是不是没给准数（区间或模糊词）。

    12-07 线上复验撞出的漏网：原判据要求句子里有「个」，而模型把「门口3到5个人」
    写成「三至五人出现」——量词换成了「人」，那一问就没触发，客户要的区间被当成
    一个阈值直接存下来。量词按画面里真会数的那几类列（人/个/辆/只/位/头/台），
    但**必须紧贴区间**：放宽成"句中有区间 + 句中有量词"之后，「8-10不要提醒」
    撞上「有人进店」那个「人」，时段被当成没给准数的人数（同一轮全量报的红）。
    """
    body = str(text or "")
    if _VAGUE_COUNT_RE.search(body):
        return True
    return bool(_RANGE_UNIT_RE.search(body))


def vague_count_labels(draft: dict | None) -> list[str]:
    """草稿里那些「带数量但没准数」的规则写法。"""
    out: list[str] = []
    for key in ("focus_events", "mute_events"):
        for item in (draft or {}).get(key) or []:
            label = str(item.get("label") if isinstance(item, dict) else item or "")
            if label and is_vague_count(label) and label not in out:
                out.append(label)
    return out


#: 数量那一问里「按几__算」那两格的说法：客户这句数的是人、车、动物还是物件。
#: 词根走 :data:`_BASE_FALLBACK`（``rule_hits`` 的 count 与画框用的是同一套），不再手立说法表。
_COUNT_SUBJECTS = {"人": ("人数", "个"), "车": ("车辆数", "辆"), "宠": ("动物数", "只"),
                   "包裹": ("件数", "件")}


def labels_added(old_labels: Any, draft: dict | None) -> list[str]:
    """这一句原话**新带进来**的那几个事件写法（草稿里剩下的那些是上一句就有的）。

    数量那一问回答时靠它摘掉「被模型洗干净的那一条」（判据见 :func:`drop_vague_counts`）：
    摘哪几条是这句话带来的，这件事程序本来就知道，不必再去猜标签像不像模糊量。
    传的是**合并之前抄下的那份名单**而不是草稿本身 —— :func:`merge_draft` 是就地改草稿的，
    合并完再回头看那份草稿，新旧两份是同一个对象，一个都算不出来（12-07 实测 ``[]``）。
    """
    old = {str(x) for x in (old_labels or ())}
    return [l for l in rule_labels((draft or {}).get("focus_events"))
            + rule_labels((draft or {}).get("mute_events")) if l not in old]


def count_cats(text: str) -> set[str]:
    """这句话数到几个对象（人/车/宠/包裹…）：两个以上就没法只挑一个量词来说。"""
    return {cat for word, cat in _BASE_FALLBACK if word in str(text or "")}


def count_subject(text: str = "", draft: dict | None = None) -> tuple[str, str]:
    """这一问数的是什么 → ``(问句里那个名字, 量词)``；认不出或不止一个就回中性那份。

    12-07 宏视 DEV 复验照出的：「路上车多的时候通知我」问出来的是「这句的**人数**还没给准数」——
    问句把客户说的车说成了人，他照着回一句「超过 5 个」，落下来的到底是几辆车没人说得清。
    一句里同时数两样（「门口人多再看看有没有车」）时**退回中性**：量词猜错等于把我方没听清
    那一层藏起来，而「数量 / 按几个算」这种说法客户自己会接着说清。
    """
    s = str(text or "")
    if not s.strip():
        s = " ".join(rule_labels((draft or {}).get("focus_events"))
                     + rule_labels((draft or {}).get("mute_events")))
    cats = count_cats(s)
    if len(cats) == 1:
        return _COUNT_SUBJECTS.get(next(iter(cats)), ("数量", "个"))
    return ("数量", "个")


#: 写法里已经带数字的那种（「超过五个人」「3 个以上」）—— 这一条不用再摘，客户已经给过准数。
_LABEL_HAS_NUMBER_RE = re.compile(r"[0-9〇一二两三四五六七八九十]")


def drop_vague_counts(draft: dict | None, added: Any = None,
                      text: str = "") -> dict:
    """把没准数的那几条摘掉，回新草稿。

    为什么在回答这一问时先摘：并集会把「3-5 个人」和「至少 5 个人」存成**两条规则**，
    而客户改的是同一件事。摘掉之后由模型按这句回答重新给一条带准数的；
    万一它没给，下一问就是「要盯哪一类事件」——那是个能答的问题，
    比留一条永远不响或每次都响的阈值诚实。

    ``added`` 是**这句原话新带进来的那几个写法**（``understand`` 那一步记下），``text`` 是那句原话。
    12-07 真链路照出的第二种留双就在这一格：模型早把「会议室里人多」洗成了「人员出现」，
    那种写法自己看着不像模糊量，只按标签判就永远摘不掉，答完数量草稿里同时留着
    「超过五个人出现」和「人员出现」——后者一有人就报，客户配的是"人多"。
    所以这句原话里数的那个对象（:func:`count_subject`），对应**没带数字**的那几条新写法一并摘掉；
    已经带数字的不碰，这句没提过的对象（客户上一句立的另一条规则）也不碰。
    """
    d = dict(draft or {})
    fresh = {str(x) for x in (added or [])}
    cats = count_cats(text) if fresh else set()
    who = next(iter(cats)) if len(cats) == 1 else ""
    for key in ("focus_events", "mute_events"):
        keep = []
        for item in d.get(key) or []:
            label = str(item.get("label") if isinstance(item, dict) else item or "")
            if is_vague_count(label):
                continue
            if fresh and label in fresh and not _LABEL_HAS_NUMBER_RE.search(label) \
                    and (not who or target_base_of("", label)[0] in (who, "无")):
                continue
            keep.append(item)
        d[key] = keep
    return d


def drop_shadowed_vague(draft: dict | None, fresh: Any = None) -> dict:
    """同对象已经有一条带准数的写法时，把那条没准数的摘掉。

    12-07 真链路第三种留双：草稿摘干净了、回答也落下来了，模型自己同时回了
    「超过五人出现」和「多人出现」两条 —— 并集照单全收就是客户配了"人多"、系统里却同时
    挂着一条"有一个人就算"。判据是形状（同一个数对象 :func:`target_base_of`，一条带数字、
    一条不带），不是语义表；带数字那条永远优先，因为它是客户刚说的那个阈值。

    ``fresh`` 传的是**这一句里出现的写法**（不是整份草稿）：那样只有"这句刚给了准数"才会遮蔽
    旧的模糊那条。不传 = 整份草稿自己比（客户同一句里同时给了两种写法的那种）。
    不这么限的话，客户上一句立的「人多」会被这一句「超过 5 辆车」以外任何带数字的规则顶掉。
    """
    d = dict(draft or {})
    only = {str(x) for x in fresh} if fresh is not None else None
    for key in ("focus_events", "mute_events"):
        items = d.get(key) or []
        strong = set()
        for item in items:
            label = str(item.get("label") if isinstance(item, dict) else item or "")
            if not _LABEL_HAS_NUMBER_RE.search(label):
                continue
            if only is not None and label not in only:
                continue
            base = target_base_of("", label)[0]
            if base != "无":
                strong.add(base)
        keep = []
        for item in items:
            label = str(item.get("label") if isinstance(item, dict) else item or "")
            base = target_base_of("", label)[0]
            if is_vague_count(label) and base in strong:
                continue
            keep.append(item)
        d[key] = keep
    return d


_BARE_COUNT_RE = re.compile(r"^\s*(?:超过|多于|至少|不少于|不到|低于)?\s*"
                           r"(?:\d+|[〇一二两三四五六七八九十]+)\s*[个只辆位人台头]?\s*$")


def is_bare_count_answer(text: str) -> bool:
    """这句是不是**光一个数**（「3个」「超过5」「至少 8 辆」）—— 那就是在回答数量那一问。

    为什么不能只看 ``kind``：续跑那一轮 ``kind`` 是拿当前草稿重算的，模型把「多人出现」
    换成「人员出现」之后草稿已经不模糊，那一问的编号就没了，数量这一格再也落不下去
    （12-10 实测：界面上答「3个」之后 ``count`` 整格消失）。
    """
    return bool(_BARE_COUNT_RE.match(str(text or "")))


def apply_count_answer(draft: dict, answer: str, old_rules=None) -> dict:
    """把「数量那一问的回答」落成 ``count`` 那一格，**写法不动**。

    12-10 定的这一格：数字不再长在写法里。以前客户答「4个」，模型回的是
    ``4人出现`` / ``4个出现`` / ``4个scene出现`` 这一类 —— 同一条规则每答一次就换一个名字，
    宏视那边历史命中与阈值全断，而且没主体的那种存下去就是一条永远不响的规则。
    这里程序自己取数：``超过/多于`` 是「超过」，``至少/不少于/以上`` 是「至少」，
    裸数字按「至少」（客户说「4个」的意思就是够 4 个就算）；
    ``base`` 由那条写法的主体推，与代码数个数那把尺子同一个来源。
    """
    text = _to_ascii_digits(str(answer or ""))
    m = re.search(r"(\d+)\s*[人个辆只位头台]?", text)
    if not m:
        return draft
    need = int(m.group(1))
    if need <= 0 or need > 999:
        return draft
    low = text
    mode = "超过" if re.search(r"超过|多于|不到|低于|大于", low) else "至少"
    out = dict(draft)
    for key in ("focus_events", "mute_events"):
        rows = []
        for item in draft.get(key) or []:
            word = norm_label(item.get("label") if isinstance(item, dict) else item)
            if not word:
                continue
            subject = subject_of(word)
            if not subject:
                # 写法本身没主体（「4个出现」这种）：主体从被这句顶掉的那几条里带回来
                borrow = [subject_of(w) for w in rule_labels(old_rules)]
                subject = next((x for x in borrow if x), "")
                if not subject:
                    rows.append(item)
                    continue
            rows.append({"label": word, "count": {"mode": mode, "need": need,
                                                 "base": target_base_of("", subject)[0]}})
        out[key] = rows
    return out


def count_range_pair(text: str = "", draft: dict | None = None) -> list[int]:
    """这句（或草稿里那条写法）给的是**两头都写了数的区间**时，回那两条阈值。

    取数只走**已经在跑的那把数字形状尺子**（:data:`_RANGE_UNIT_PAIR_RE` 与
    :func:`count_numbers`），不立语义表。三种不收的形状：
    - 一个数（「超过 5 个」）：已经有准数，问「拆两条」是答不上的；
    - 三个数并排（「3、4、5 个人」）：不猜他要拆成哪两条 —— 挨在顿号后面的那种一并拒掉；
    - 跨了两件事（「2-3 个人、4-5 辆车」）：同样不猜。
    时段与时长不吃这一支：那把尺子要求区间**紧跟量词**、且量词后面不接时长单位。
    回 ``[]`` = 不是可拆的区间；顺序按数值升序。
    """
    body = str(text or "")
    if not body.strip():
        body = " ".join(rule_labels((draft or {}).get("focus_events"))
                        + rule_labels((draft or {}).get("mute_events")))
    s = _to_ascii_digits(body)
    hits = list(_RANGE_UNIT_PAIR_RE.finditer(s))
    if hits:
        m = hits[0]
        if len(hits) != 1 or (m.start() and s[m.start() - 1] in "、，,"):
            return []
        low, high = _cn_num(m.group(1)), _cn_num(m.group(2))
        if not low or not high or low == high or not 0 < low <= 999 or not 0 < high <= 999:
            return []
        return sorted([low, high])
    # 「五六只羊」那种两个汉字数字连写、连分隔符都没有的：同一族，走取数那一支
    nums = count_numbers(body)
    return nums if len(nums) == 2 else []


def count_options(text: str = "", draft: dict | None = None) -> list[str]:
    """数量那一问的候选：先从客户这句里推，推不出就不摆按钮。

    设置中心那格 ``ALARM_COUNT_OPTIONS`` 是**人工覆盖**，不是默认值：填了（``3,5,10``）
    就用填的那些；填 ``0`` = 不给按钮；**留空 = 按这句原话推**（12-07 他拍的口径，
    以前留空会兜一串固定的 3/5/10，客户说的是「8 到 10 个人」却只摆 3/5/10 三个按钮）。

    给的是**整句**而不是光一个数字：点下去回传的就是这句原话，交模型按它落阈值，
    与手工输入「超过 8 个」走的是同一条路 —— 两条路必须能说出同一句话，
    否则点选能用、打字就废，那种洞在界面上看不出来。
    量词跟着 :func:`count_subject` 走（「门口3到5辆车」摆的是「至少 3 辆」），与问句同一份依据。
    """
    raw = str(settings.get_str("ALARM_COUNT_OPTIONS") or "").strip()
    if raw in ("0", "0,"):      # 填 0 = 只留手工输入
        return []
    nums: list[int] = []
    if raw:
        for part in raw.replace("，", ",").split(","):
            if part.strip().isdigit() and 0 < int(part.strip()) <= 999:
                nums.append(int(part.strip()))
    else:
        nums = count_numbers(text)
    unit = count_subject(text, draft)[1]
    # 客户说的是「聚集/围观/扎堆」而句里推不出数：给一个**默认阈值**当候选，
    # 出处就是那条一直在按人数判的闸门 ``ALARM_CROWD_MIN``（DEV 对「门口聚集围观告诉我」
    # 要的是「先按 3 个人聚集在门口设置提醒，可以吗？」）。
    # 以前这里给不出候选，问句退成「直接回一句」那种，客户既没数可点、也没被告知我方
    # 心里那个 3 —— 而那个数一直在决定响不响。
    if not nums and (crowd_like_said(text)
                     or crowd_like_said(" ".join(rule_labels((draft or {}).get("focus_events"))
                                                  + rule_labels((draft or {}).get("mute_events"))))):
        # 聚集类没给数：候选给**一条**，值就是那条一直在决定响不响的闸门 `ALARM_CROWD_MIN`。
        # 不是现编的一排数字（12-07 他否掉的是 3/5/10 那种凭空名单），也不是把数藏起来 ——
        # DEV 对「门口聚集围观告诉我」要的就是「先按 3 个人…可以吗」，那个数必须摆在客户眼前。
        nums = [crowd_min()]
    out: list[str] = []
    for n in nums:
        if f"至少 {n} {unit}" not in out:
            out.append(f"至少 {n} {unit}")
    return out


def _count_check(ans: dict, targets: list) -> tuple[str, tuple[int, int, str] | None]:
    """这一条带数量的规则，代码核出来是什么结论。

    ``("ok", None)`` 达标；``("short", (可见, 要求, 模式))`` 没达标，这条不算命中；
    ``("unverified", None)`` —— **写法里明明有个数，模型却没给 ``count``**：这条照命中发出去，
    但要说清「数量这一层这次没核到」。为什么不压：漏答时我方手里只剩「有个数」这一条线索，
    去解析它就得分清那是人数、画面序号还是时长，解析错一次就是**客户配了却不报**，
    比阈值差一个更难看，而且屏上看不出任何异样。12-02 实测 22 次里 0 次漏答，
    但这个口子不能靠运气守着。

    为什么必须有这一刀：放开「至少 N 个」之后真链路量了一张街景十次 —— 六次画面只数到
    2~3 个人，模型照样回「超过3个人出现 命中」。正文里那句「按可见个数判」压不住算术，
    这与 11-24 那条教训同一形状：**语义交给模型判，依据由代码校验**。
    「这条规则说的是哪一类、要几个」是模型给的（``rule_hits[].count``），
    代码只按它已经逐目标标好的 ``base`` 数个数、比大小。
    """
    # 配置里那条规则自己带了阈值时，**以配置为准**（12-10 定的 ``count`` 那一格）：
    # 数字不再长在写法里，程序手里就有了一个不用解析汉字、也不用问模型的依据。
    # 模型那份退回成"配置没给时才用"。
    want = ans.get("count_from_config") if isinstance(ans.get("count_from_config"), dict)         else (ans.get("count") if isinstance(ans.get("count"), dict) else None)
    if want is None:
        return ("unverified", None) if _COUNT_HINT_RE.search(str(ans.get("rule") or "")) \
            else ("ok", None)
    if not targets:
        return "ok", None
    base = str(want.get("base") or "").strip()
    if base not in TARGET_BASE:
        return "ok", None                  # 类别说不出就不压：宁可不压，也不替客户猜
    try:
        need = int(want.get("need"))       # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "ok", None
    if need <= 0:
        return "ok", None
    seen = sum(1 for t in targets if str(t.get("base") or "").strip() == base)
    mode = str(want.get("mode") or "").strip()
    mode = mode if mode in ("超过", "至少", "正好") else "至少"
    # 「正好 N 个」以前被归成「至少」，多一个也算命中 —— 客户配「正好5个人开会」，
    # 6 个人时也报，那一条的语义就不是他要的那条了（12-08 他拍：放开）
    hit = (seen == need) if mode == "正好" else \
        (seen > need) if mode == "超过" else (seen >= need)
    if hit:
        return "ok", None
    return "short", (seen, need, mode)


def _hit_rules(cfg_words: list[str], detected: list[str],
               answered: dict[str, dict], targets: list | None = None,
               thresholds: dict[str, dict] | None = None,
               ) -> tuple[list[str], dict[str, str], dict[str, tuple[int, int, str]], list[str]]:
    """一条规则一条结论：模型答过的按模型，没答过的退回字符串比对。

    返回四份：``(命中的规则原话, 规则 -> 依据标签, 规则 -> 数量没达标的账, 数量没核到的规则)``。
    依据只在「命中的原话与依据不是同一个词」时才需要往归因里写，所以原样带出去，由调用方
    决定怎么说；第三份是被代码压掉的那几条（客户要看得见「为什么没报」）；
    第四份是照发了但数量没核到的那几条。
    """
    hit: list[str] = []
    basis: dict[str, str] = {}
    short: dict[str, tuple[int, int, str]] = {}
    unverified: list[str] = []
    for word in cfg_words:
        got = answered.get(word)
        if got is not None:
            if got["hit"]:
                # 配置那条自己带了阈值时以配置为准（12-10 定的 ``count`` 那一格）：
                # 程序手里有了一个不用解析写法文本、也不用问模型的依据，模型那份退成兜底
                mine = (thresholds or {}).get(word)
                probe = dict(got, count=mine) if mine else got
                state, miss = _count_check(probe, targets or [])
                if state == "short":
                    short[word] = miss                     # type: ignore[assignment]
                    continue
                if state == "unverified":
                    unverified.append(word)
                hit.append(word)
                basis[word] = got.get("basis") or word
        elif word in detected:
            # 模型这条没答（漏写、kind 填错、整格没给）：按老判据算，别让它白丢一次命中。
            hit.append(word)
            basis[word] = word
    return hit, basis, short, unverified


def bound_blocks(draft: dict) -> list[str]:
    """这份配置里被任何一条规则绑到的块名，顺序按 ``regions`` 圈的先后。

    没绑定时回空表 —— 那时 ``region`` 那一格照旧走「这句怎么说就怎么记」的老路，
    客户说的可能是「院子里那棵树下」这种没圈过的说法，不该被派生逻辑抹掉。
    """
    names: list[str] = []
    for key in ("focus_events", "mute_events"):
        for regs in rule_regions(draft.get(key) or {}).values():
            for name in regs:
                if name not in names:
                    names.append(name)
    boxes = drawn_region_names(draft)
    ordered = [n for n in boxes if n in names] + [n for n in names if n not in boxes]
    return ordered


def _retarget_block_bindings(draft: dict, collide: list[str], to: str | None) -> dict:
    """把「生效块正好就是撞选那几块」的规则改绑到客户点的那一块；``to`` 为空即解绑。

    撞两块那句里，块是模型替客户挑的（客户只说了「人行道」）。反问既然已经问完，那份猜测
    就得跟着回答改 —— 否则屏上写着「底商前人行道」、规则里仍挂着两块，接口二按块筛事件时
    看的正是规则里那份（``events_by_block``），客户看到的和实际生效的是两件事。
    只动**整组正好等于撞选那份**的条目：客户单独绑过某一块（``regions`` 只有一个名）是
    他自己做的选择，这一答不该连它一起改。
    """
    want = {n for n in collide if n}
    if not want:
        return draft
    for key in ("focus_events", "mute_events"):
        items: list = []
        for item in (draft.get(key) or []):
            regs = ([str(r or "").strip() for r in (item.get("regions") or []) if str(r or "").strip()]
                    if isinstance(item, dict) else [])
            if set(regs) != want:
                items.append(item)
            elif to:
                items.append({"label": item.get("label"), "regions": [to]})
            else:
                items.append(item.get("label"))   # 不区分区域 = 退回整张图都管
        draft[key] = items
    return draft


def merge_interface(draft: dict, iface: dict) -> dict:
    """把界面上眼前那份的规则绑定并进草稿（只在续跑那一轮用，见 ``flows.alarm_config.steps``）。

    只并 ``focus_events`` / ``mute_events`` 两格的**块绑定**：客户在确认屏点了哪几块，
    那是他刚做的决定，不能被缓存里那份没块的旧草稿顶掉。写法本身仍以草稿为准 ——
    界面那份是同一份写法（页面就是从回包同步过去的），并过来不会改名。
    """
    out = dict(draft)
    for key in ("focus_events", "mute_events"):
        base_items = rule_items(out.get(key) or [])
        over = {norm_label(i.get("label") if isinstance(i, dict) else i):
                [str(r or "").strip() for r in ((i.get("regions") if isinstance(i, dict) else []) or [])
                 if str(r or "").strip()]
                for i in rule_items(iface.get(key) or [])}
        merged = []
        for item in base_items:
            word = norm_label(item.get("label") if isinstance(item, dict) else item)
            regs = over.get(word)
            merged.append({"label": word, "regions": regs} if regs else item)
        if merged:
            out[key] = merged
    return out


def merge_rule_lists(old: Any, new: Any, *, replace: bool = False,
                     keep_counts: bool = False, whole_frame: bool = False) -> list:
    """两句的规则表并到一起：默认把生效范围**取并集**，收窄时以这一句为准。

    为什么默认是并集：客户连着说「停车区有车通知我」「电动停放区有车也要通知我」，第二句是
    在**追加**一块范围。以前 ``region`` 那一格是标量、后一句直接顶掉前一句，客户看到的就是
    「说了两个区域，只剩一个」——那是丢配置，不是改配置。

    ``replace=True`` 走另一条：这一句点到的那几条规则，生效块**整份以这句为准**（用户说
    「改成只看店门口」），没被点到的规则原样留着。这个判断归模型（它知道句子里有没有
    「只/改成」那类词），代码只认这个值、只校验块名真存在。

    两种模式下，**没在这句里出现的旧规则一律原样保留** —— 一句「改成晚上10点后」不该把
    客户配好的事件与区域抹平。
    """
    def pairs(items):
        out = []
        for item in items or []:
            if isinstance(item, dict):
                word = norm_label(item.get("label"))
                regs = [str(r or "").strip() for r in (item.get("regions") or [])
                        if str(r or "").strip()]
            else:
                word = norm_label(item)
                regs = []
            if word:
                out.append((word, regs))
        return out

    # 先各自过一遍 rule_items：同一侧里重复写法（一条全局、一条带块）按同一条判据收，
    # 这个函数只管**跨句**的 add / replace，不管一份列表内部的重复
    old_pairs, new_pairs = pairs(rule_items(old)), pairs(rule_items(new))
    merged: dict[str, list[str]] = {}
    order: list[str] = []
    for word, regs in old_pairs:
        if word not in merged:
            order.append(word)
        merged[word] = list(regs)
    for word, regs in new_pairs:
        if word not in merged:
            order.append(word)
        old_regs = dict(old_pairs).get(word)
        # 「以这句为准」只有在**这句真的说了区域**时才成立：客户点完两块、回头说一句「确认保存」，
        # 模型把这条写法原样重述一遍（不带块），replace 就把刚点好的两块顶成"不限定"——
        # 那是丢配置，不是改配置（12-09 实测：界面上两块亮着，点确认之后回包 regions 空了）。
        # 真要不限定走另外两条：区域那一问里答「不区分区域」，或界面「全不选」把 current 改干净；
        # 那两条都不靠这一句重述。
        if old_regs is None:
            merged[word] = list(regs)
        elif regs:
            if replace:
                merged[word] = list(regs)
            else:
                for r in regs:
                    if r not in merged[word]:
                        merged[word].append(r)
        elif replace and whole_frame:
            merged[word] = []          # 这句明说「整张画面都算」：旧块清掉，两份事实不能并存
        else:
            pass                       # 这句没给块、也没说整张图：旧块原样留着
    items = []
    thresholds = rule_thresholds(old)
    # 12-14 他这句「数量丢了」：客户在 ①b 定过的阈值是**这条规则自己的配置**，
    # 下一句只是加个写法（「再加猫出现」）没提数 —— 旧闸把整列 count 一起剥了。
    # 旧侧的数从此**无条件保留**；`keep_counts` 只决定**新侧**的数要不要覆盖进来。
    if keep_counts:
        thresholds = {**thresholds, **rule_thresholds(new)}
    if keep_counts and thresholds:
        # 阈值跟着**这条规则**走，不跟着写法字符串走：客户答一个「4个」，模型可能把写法
        # 重述成另一个词（实测四种写法），那种改名不该把阈值弄没（12-10 定的这一格）。
        # 上一版是"旧新各一条就搬过去"，12-10 早上被实测打回来：客户点了一句「电动车停放区」，
        # 写法从「人员出现」换成「电动车出现」，阈值跟着搬过去、base 却还写着「人」，
        # 数不出个数 → 整格被丢，复述里那句「（至少3人）」没了。
        # 所以改名时 base 要按**新写法的主体**重推；推不出这一类（如电动车不是基础类别）
        # 就原样留着并说一句「这条写了数量，这次没数出有几个」，不静默删客户定的数。
        for word in order:
            if word in thresholds or len(order) != 1 or len(thresholds) != 1:
                continue
            carried = dict(next(iter(thresholds.values())))
            subject = subject_of(word)
            if subject:
                base, _code = target_base_of("", subject)
                if base != "无":
                    carried["base"] = base
            thresholds = {word: carried}
    for word in order[:EVENT_MAX_COUNT]:
        row: dict = {"label": word}
        if merged.get(word):
            row["regions"] = merged[word]
        if thresholds.get(word):
            row["count"] = thresholds[word]
        items.append(row if len(row) > 1 else word)
    return items


def rule_items(raw_rules: Any) -> list:
    """规则列表的**带归属那份**：写法归一、按写法去重、保住 ``{label, regions}`` 不被拆掉。

    与 :func:`rule_labels` 的分工就一条：要拿规则去比字符串、拼给人看的句子、发往模型，
    用 ``rule_labels``（只出写法）；要落进草稿、回给对方、算区域归属，用这一份（带归属）。
    两条都从 :func:`norm_label` 过一遍，所以「人员出现 」和「人员出现」在两边都是同一个键，
    不会出现「闸门放过、回包里又消失」那种两套判据。

    同一个写法在**这一份列表里**出现多次（一条全局、一条带块）时全局那份赢，块取并集
    （12-03 与 :func:`rule_regions`、``api/recognize._rules_with_shape`` 对齐成一条判据）：
    同一次请求里的两项没有先后语义，取窄的那份就是「配了却不响」。
    **跨句的收窄不在这里做** —— 客户先说「有人就提醒」、后说「店门口只盯人员」，那种由
    :func:`merge_rule_lists` 按模型给的 ``region_scope``（add / replace）处理，
    它才知道句子里有没有「只/改成」那类词。
    """
    pairs = [(w, r) for w, r in _rule_pairs(raw_rules) if w]
    order = list(dict.fromkeys(w for w, _ in pairs))[:EVENT_MAX_COUNT]
    out = scopes_of_pairs(pairs)
    # 阈值那一格也要跟着重建走：这一层是"把规则表重排一遍"，不带 count 就等于
    # 每过一道重建（合并、形状闸、回包）就把客户定的数洗掉一次（12-10 实测答「全天」就没了）
    ths = rule_thresholds(raw_rules)
    items = []
    for word in order:
        # 「没有就不给」在这一格同样成立：空数组留在包里就是「有这一格、值是空」，
        # 调用方要按"绑了个不存在的块"去读 —— 只有字符串或带东西的对象两种形状
        row: dict = {"label": word}
        if out[word]:
            row["regions"] = out[word]
        if ths.get(word):
            row["count"] = ths[word]
        items.append(row if len(row) > 1 else word)
    return items


def rule_labels(raw_rules: Any) -> list[str]:
    """规则列表 → 事件写法那份（对象写法取 ``label``），顺序与去重照 ``dedupe_labels``。

    两种形状在入参里都合法（清洗后是 ``str`` 或 ``{label, regions}``），但**判定、归因句、
    给模型的那份规则**用的都只是写法本身，所以每一处都先过这里，免得哪一处忘了拆对象、
    规则就静默消失（``dedupe_labels`` 拿到 dict 会全判空 —— 那就是「配了却不响」的另一种）。
    """
    words = []
    for item in raw_rules or []:
        words.append(item.get("label") if isinstance(item, dict) else item)
    return dedupe_labels(words)


def rule_thresholds(raw_rules: Any) -> dict[str, dict]:
    """规则表里每条写法的**阈值**：``{写法: {mode, need, base}}``。

    12-10 定的口径：数字不再长在写法里（实测同一句「有很多人的时候通知我」答「4个」，
    模型给过 ``4人出现`` / ``4个出现`` / ``4个scene出现`` / ``4个focusevents出现`` 四种 ——
    写法一变，宏视那边就是同一条规则改了名，历史命中与阈值全断）。
    写法只放主体与状态，阈值进这一格；``base`` 由写法自己推（与数个数那把尺子同一个来源）。
    """
    out: dict[str, dict] = {}
    for item in raw_rules or []:
        if isinstance(item, dict):
            word = norm_label(item.get("label"))
            raw = item.get("count")
        elif isinstance(item, str):
            continue                       # 裸写法 = 没阈值（老形状零变化）
        else:
            word = norm_label(getattr(item, "label", None))
            raw = getattr(item, "count", None)
        if not word:
            continue
        got = _clean_count(raw)
        if got:
            out[word] = got
    return out


def count_part(count: dict | None, lang: str) -> str:
    """一条阈值念成一句人话，接在写法后面：``超过4个`` / ``至少3辆``。"""
    if not isinstance(count, dict):
        return ""
    en = base_lang(lang_of(lang)) == "en"
    need = count.get("need")
    if need is None:
        return ""
    mode = str(count.get("mode") or "至少")
    base = str(count.get("base") or "")
    unit = {"人": ("people", "人"), "车": ("vehicles", "辆"), "宠": ("animals", "只"),
            "包裹": ("packages", "件"), "车牌": ("plates", "个"),
            "火焰": ("", "处"), "烟雾": ("", "处")}.get(base, ("items", "个"))
    if en:
        word = unit[0] or "items"
        return f" (more than {need} {word})" if mode == "超过" else f" (at least {need} {word})"
    return f"（{mode}{need}{unit[1]}）"


def scopes_of_pairs(pairs: list[tuple[str, list[str]]]) -> dict[str, list[str]]:
    """**一份规则表里**「每个写法绑哪几块」的唯一算法（12-03 抽出来）。

    同一标签出现多次：块取并集；只要有一条是全局（空块表），这条就是全局，后面收不窄。
    方向与 :func:`_restrict_hits_by_regions` 的三态同一条理由：宁可多推一条让人看一眼，
    不能少推一条出事后查不出原因。

    输入是 ``(写法, 块名列表)`` 的序列 —— 抽成这一层是因为读规则表的三处各自拿到的形状
    不一样（入参校验那里是 ``RuleEvent`` 对象、草稿里是 dict、接口回包又是另一种），
    判据只写一遍，才不会「闸门放过、回包里又消失」。
    """
    out: dict[str, list[str]] = {}
    for word, regs in pairs:
        if not word:
            continue
        if not regs:
            out[word] = []                       # 全局那条：谁也别再往里加块
            continue
        if word in out and not out[word]:
            continue                             # 已经是全局，绑定的那条收不窄它
        merged = out.setdefault(word, [])
        for name in regs:
            if name not in merged:
                merged.append(name)
    return out


def rule_regions(raw_rules: Any) -> dict[str, list[str]]:
    """把规则列表里「这一条只挂在某几块检测区域上」那份归属抽出来。

    两种写法都收，这是刻意的（宏视只管调用，形状由我们定，但要让老写法继续有效）：

    * ``["人员出现", "车辆出现"]`` —— 纯字符串 = 全局规则，整张图都算；
    * ``[{"label": "人员出现", "regions": ["店门口"]}]`` —— 对象写法，``regions`` 是
      ``config.regions`` 里的**块名**，逐字比（块名是客户自己在界面上起的，改名等于改规则）。

    只按 ``norm_label`` 归一写法，不碰值域：清单外的事件本来就是合法关注项（11-23 的口径）。
    块名里出现的空串、非文本直接丢。

    **同一个标签写多次 → 取并集，且「有一条是全局」压过一切**（12-03 改）。以前是
    「后一份覆盖前一份」，三种写法都会静默变宽或变窄：``["人员出现",
    {"label":"人员出现","regions":["门口"]}]`` 变成只在门口算（少报），反过来写变成
    整张图都算（客户那句「只在门口」被吞掉），分两条各绑一块的只剩最后一块。
    方向与 :func:`_restrict_hits_by_regions` 的三态同一条理由：宁可多推一条让人看一眼，
    不能少推一条出事后查不出原因。
    """
    return scopes_of_pairs(_rule_pairs(raw_rules))


def _rule_pairs(raw_rules: Any) -> list[tuple[str, list[str]]]:
    """把规则表读成 ``(写法, 块名列表)``：字符串、dict、``RuleEvent`` 对象三种形状都认。

    第三格 ``count``（阈值）不在这一层读 —— 那是 :func:`rule_thresholds` 的活，
    这一层只管"这条说的是哪几块"，两边各管各的才不会互相吃掉。
    """
    out: list[tuple[str, list[str]]] = []
    for item in raw_rules or []:
        if isinstance(item, dict):
            word, raw_regs = norm_label(item.get("label")), item.get("regions")
        elif isinstance(item, str):
            word, raw_regs = norm_label(item), None
        else:
            word = norm_label(getattr(item, "label", None))
            raw_regs = getattr(item, "regions", None)
            if not word and not isinstance(getattr(item, "label", None), str):
                continue
        # ``regions`` 给成一个字符串（``"门口"``）是一份说法不是一个数组：逐字符扫会扫出
        # ``["门","口"]`` 这种永远匹配不上的块名，那条规则当场变成「永远不在那块里」→
        # 被压掉（少报）。与 11-24 那次「联合类型把字符串当可迭代」是同一个坑，读侧自己扛。
        if isinstance(raw_regs, str):
            raw_regs = [raw_regs]
        regs = [str(r or "").strip() for r in (raw_regs or [])
                if isinstance(r, (str, int)) and str(r or "").strip()]
        out.append((word, regs))
    return out


def _attribution(raw: Any, n_targets: int) -> dict[str, list[int]]:
    """把模型给的「事件 → 目标下标」洗成能用的：键归一写法，下标只留 ``0..n-1`` 内的整数。

    两处必须是这一层做而不是留给读的人各自判，因为两种错法方向相反、都很贵：

    * **负数下标**：Python 里 ``targets[-1]`` 合法地取到最后一个目标 —— 模型写 ``[-1]``
      （越界的一种）时我方会拿**另一个目标**的位置当这条事件的依据，判成「在块内」，
      于是该压的没压（多报，还带着一句看着合理的归因）；
    * **键没归一**：``"人员出现 "`` 这种带空格的写法查不到 → 整条判不了 → 不压，
      约束在这一帧悄悄没生效。归一之后能对上，判得准。

    下标全不合法（或不是数组）的那条**整键丢掉**，让读的人落到「判不了」那一档，
    而不是当成「有依据且都在块外」。
    """
    out: dict[str, list[int]] = {}
    if not isinstance(raw, dict):
        return out
    for key, idx in raw.items():
        word = norm_label(key)
        if not word or not isinstance(idx, list):
            continue
        good = out.setdefault(word, [])
        for i in idx:
            if isinstance(i, int) and not isinstance(i, bool)                     and 0 <= i < n_targets and i not in good:
                good.append(i)
        if not good:
            out.pop(word, None)
    return out


def _event_blocks(word: str, attributed: dict, targets: list[dict]) -> list[str] | None:
    """这一条事件落在哪几块：``None`` = 判不了（模型没给支撑目标，或给的下标全不合法）。

    第三种「判不了」也一起算 ``None``：**这一帧根本没带几何块**（``targets`` 里没有
    ``in_region_names`` 那一格）。把它当「落在所有块外」会把命中摘掉 —— 一条绑了名字、
    而这帧没画框的规则就会永远不报。接口上这种请求进不来（``rule_region_unknown`` 当场 400），
    但 ``match`` 也被测线与内部路径直接调，判据得自己站得住。
    """
    if targets and not any("in_region_names" in t for t in targets):
        return None
    idx = (attributed or {}).get(word)
    if not isinstance(idx, list) or not idx:
        return None
    good = [i for i in idx if isinstance(i, int) and not isinstance(i, bool)
            and i < len(targets)]
    if not good:
        return None
    hit: list[str] = []
    for i in good:
        for n in targets[i].get("in_region_names") or []:
            if n not in hit:
                hit.append(n)
    return hit


def _restrict_hits_by_regions(hit: list[str], scope: dict[str, list[str]],
                              attributed: dict, targets: list[dict],
                              basis: dict[str, str] | None = None,
                              known: set[str] | None = None,
                              ) -> tuple[list[str], dict[str, str]]:
    """按规则的区域归属收一遍命中，并给出每条规则的三态。

    三态与 ``time_in_range`` 同源：``inside`` 有支撑目标落在指定块里、``outside`` 有支撑
    目标但全不在指定块里、``unknown`` 是我们没能把这条事件对应到某个目标上。
    **只有 ``outside`` 会把命中摘掉**；``unknown`` 原样留着 —— 宁可多推一条让人看一眼，
    不能少推一条出事后查不出原因。没配归属的规则不参与这一刀，行为与今天逐字一致。

    ``basis`` 是「你写的那条 → 画面报的那个词」（11-24 起命中按语义判，两个词经常不一样）。
    查归属必须拿**画面那个词**去查：``event_targets`` 的键是模型自己报的事件写法，
    用客户原话去查永远查不到 → 每条绑了块的规则都被当成「判不了」留着，
    于是「店门口」这类约束在客户换了说法时静默失效（12-03 客户在编排台上照出来的）。
    """
    status: dict[str, str] = {}
    kept: list[str] = []
    for word in hit:
        regs = scope.get(word) or []
        if not regs:
            kept.append(word)
            continue
        if known is not None and not any(r in known for r in regs):
            # 绑到的块名在这份配置里一块都不存在：这不是「目标在块外」，是我们照着
            # 一个没有几何依据的名字在判 —— 当成判不了留着。接口上这种请求 400
            # （rule_region_unknown），但 match 也被草稿重放与测线直接调，方向得自己站得住：
            # 压掉就是一条该推的没推，而且报文每一格都合法、事后查不出来。
            status[word] = "unknown"
            kept.append(word)
            continue
        blocks = _event_blocks((basis or {}).get(word) or word, attributed, targets)
        if blocks is None:
            status[word] = "unknown"
            kept.append(word)
        elif any(b in regs for b in blocks):
            status[word] = "inside"
            kept.append(word)
        else:
            status[word] = "outside"
    return kept, status


def match(perception: dict, config: dict, captured_at: str | None = None,
          *, tz: str | None = None, lang: str = "") -> dict:
    """感知结果 + 用户配置 → 命中/时间窗/告警建议。

    **最终匹配判断在宏视侧**：docx §5.4.1「宏视报警服务器获取 AI 分析结果后，结合用户
    自定义报警配置及现有业务规则进行最终匹配判断，决定该报警事件是否需要向用户发送告警」，
    §5.2.4.2 也把「与/或/并」的最终业务规则判断划给宏视。纪要产品决策段同样已确认
    「不建议在分析层做复杂优先级排序，将关注事件和勿扰事件同时返回，由下游自行判断」。

    所以这里不替宏视排优先级：**关注命中时，勿扰事件和时间窗都不再压掉它**，两类命中
    同时留在 focus_hit / mute_hit 里，business_reason 把冲突说明白。人+宠物同框时建议
    提醒 —— 纪要业务规则段那句「只要检测到人就推送」也是这个意思。

    仍然建议不提醒的三种情况都不是「排序」，而是画面或配置本身没有可提醒的东西：
    无有价值目标、时间窗外且无关注命中、未命中任何已配置的关注事件。
    """
    cfg = config or {}
    # 11-23 起不比清单：宏视直传的规则里写「火焰出现」「叉车进场」都是合法关注项，
    # 清单外就削掉等于把他们的规则静默改窄（以前在这里削）。两边都过 norm_label 再比，
    # 「人员出现 」与「人员出现」是同一个标签，不是两个。
    raw_focus = cfg.get("focus_events") or []
    raw_mute = cfg.get("mute_events") or []
    focus_cfg = rule_labels(raw_focus)
    mute_cfg = rule_labels(raw_mute)
    # 规则的区域归属（对象写法才有；纯字符串那份是空的，整条链路行为与今天一致）。
    focus_scope = rule_regions(raw_focus)
    mute_scope = rule_regions(raw_mute)
    # 阈值那一格（对象写法才有）：命中判定读它优先于模型给的那份，见 :func:`_count_check`
    focus_thresholds = rule_thresholds(raw_focus)
    mute_thresholds = rule_thresholds(raw_mute)
    detected = dedupe_labels(perception.get("detected_events") or [])
    # 目标条目在这里拷一份：区域归属那一刀（算建议之前）与下面区域账目用的是同一份列表，
    # 拷早了也不会被后面 ``one["in_region"]`` 那两格污染 —— 那两格只在带 regions 时才加。
    targets = [dict(x) for x in (perception.get("targets") or [])]
    # 命中按**模型给的判定**收，模型没答的那条退回字符串比对 —— 退回的方向是「不丢原来
    # 能中的」：字符串比对在今天本来就是唯一判据，模型漏答一条规则时不能反而把原来会中的
    # 判成不中。收进 focus_hit 的是用户自己写的那条（不是规范词），他配的是什么就看到什么，
    # 规范词只出现在依据那一格里。
    answered: dict[str, dict[str, dict]] = {}
    for kind in ("focus", "mute"):
        answered[kind] = {h["rule"]: h for h in (perception.get("rule_hits") or [])
                          if h.get("kind") == kind}
    focus_hit, focus_basis, focus_short, focus_unverified = _hit_rules(
        focus_cfg, detected, answered["focus"], targets, focus_thresholds)
    mute_hit, mute_basis, _mute_short, _mute_unverified = _hit_rules(
        mute_cfg, detected, answered["mute"], targets, mute_thresholds)
    wins = windows_of(cfg)
    tir = in_windows(captured_at, wins, None, tz)
    # 「哪几天」是第二刀，与钟点那刀合起来才叫「这次该不该报」。归属口径（跨天窗的后半段
    # 算前一天那个晚上）只写在 :func:`in_window` 一处，几个窗都是这一条。
    days_want = norm_days(cfg.get("days"))
    dir_ = in_windows(captured_at, wins, days_want, tz)
    day_miss = bool(days_want) and dir_ is False and tir is True
    # 关键词要拿**归一前**的原始列表去认：起雾、反光这些写法千奇百怪（「镜头起雾」「有雾」），
    # 归一/过滤后再猜等于永远猜不中，宏视直传的「镜头起雾」会被静默丢掉。
    abstract_mute = bool(cfg.get("mute_abstract")) or is_abstract_mute(raw_mute)
    # 括弧里放时段：这句会拼成「…不在检测时间段 当天 22:00 至次日 08:00 内」那种两个「内」叠在一起
    # 的读法，跨天串本身已经带了「当天」。几个窗就念几个窗（顿号连读，出处只有 windows_text）。
    lsep = reason_text("list_sep", lang)
    window = reason_text("window_out", lang, tr=windows_text(wins, lang))
    window_clause = reason_text("window_out_clause", lang, tr=windows_text(wins, lang))
    # 对不上的是日子时，那两句换成「生效日」那一版；两句都从同一个 dir_ 出，
    # 不会出现归因说时段、判定却按日子这种两套账。
    off_reason = (reason_text("day_out", lang, days=days_text(days_want, lang))
                  if day_miss else window)
    off_clause = (reason_text("day_out_clause", lang, days=days_text(days_want, lang))
                  if day_miss else window_clause)
    # 区域这两刀必须在**算建议之前**：几何归属先落到每个目标上，再按规则的绑定收命中，
    # 最后才拼 suggest/reason。顺序反了就会出现 12-03 客户照出来的那种自相矛盾——
    # focus_hit 已经因为「人在块外」被摘空，屏上却还写着「命中重点关注事件」并建议推送。
    regions = regions_of(cfg)
    if regions:
        for one in targets:
            hit = in_regions(one.get("bbox"), regions)
            one["in_region"] = bool(hit)
            one["in_region_names"] = hit
    attributed = _attribution(perception.get("event_targets"), len(targets))
    known_blocks = {str(r.get("name") or "").strip() for r in (regions or [])
                    if str(r.get("name") or "").strip()} if regions else None
    focus_hit, focus_region_status = _restrict_hits_by_regions(
        focus_hit, focus_scope, attributed, targets, focus_basis, known_blocks)
    mute_hit, mute_region_status = _restrict_hits_by_regions(
        mute_hit, mute_scope, attributed, targets, mute_basis, known_blocks)
    # 勿扰那句在摘完之后才拼：摘之前拼会把已经不成立的那条勿扰念进归因
    mute_text = (reason_text("mute_hit", lang, labels=lsep.join(mute_hit))
                 + _basis_suffix(mute_hit, mute_basis, lang))

    if not perception.get("has_valuable_target"):
        # 文档 5.2.4.2 第二类勿扰落在这一格：用户说「起雾/反光/风吹草动别提醒」，意思是
        # 「画面里没有有价值的目标就别告警」，不是「有目标也压掉」。所以它只改归因、
        # 不改判定 —— 真有人在镜头里，勾了这一项也照样提醒。
        suggest = False
        reason = (reason_text("no_target_abstract", lang) if abstract_mute
                  else reason_text("no_target", lang))
    elif focus_hit:
        suggest = True
        reason = (reason_text("focus_hit", lang, labels=lsep.join(focus_hit))
                  + _basis_suffix(focus_hit, focus_basis, lang))
        if focus_unverified:
            # 照发了，但这一条的数量这次没核到 —— 不说就等于我方悄悄退回了「只判有没有」
            reason += reason_text("count_unverified", lang,
                                  labels=lsep.join(focus_unverified))
        ranges = [w for w in focus_hit if mentions_count_range(w)]
        if ranges:
            reason += reason_text("count_range", lang, labels=lsep.join(ranges))
        if mute_hit:
            reason += reason_text("sep_mute", lang) + mute_text
        if dir_ is False:
            reason += reason_text("sep_window", lang) + off_clause
        if mute_hit or dir_ is False:
            reason += reason_text("by_hongshi", lang)
    elif dir_ is False:
        suggest, reason = False, off_reason
    elif mute_hit:
        suggest, reason = False, mute_text
    elif focus_cfg:
        suggest, reason = False, reason_text("not_matched", lang)
        if focus_short:
            # 被数量压掉的每一条都要点名说清：客户配的是「超过3个人」，这一帧数到 2 个，
            # 不说等于让他以为漏报（12-02 放开这一层之前，这种句子根本进不来）。
            reason += "".join(
                reason_text("count_short", lang, label=w, seen=v[0], need=v[1],
                            mode={"超过": "多于", "正好": "刚好"}.get(v[2], "至少"))
                for w, v in focus_short.items())
    else:
        suggest, reason = True, reason_text("no_focus_cfg", lang)

    # 宏视 11-23 要的口径：夜里红外、远处小目标、被遮挡这些「认得出但不敢保证」的情况，
    # 不能把结论写成确定结论。疑似那半句只在我方建议推送时追加 —— 判不提醒的时候结论本来
    # 就是「不推」，再挂一个不确定反而让人以为在等我们下决心。
    # 12-13 他这条：这类话是**降预期**不是承诺，交给模型按这张图说人话（判据见 5b 与
    # :func:`risk_note_gate`）；它不合格才回退到下面那两句写死的 —— 写死那两句跨 46 条用例
    # 一字不差，客户读着就是套话，而且常常说的不是这一帧。
    risk = risk_note_gate(perception.get("risk_note"), perception.get("detected_events"),
                          suggest=suggest)
    if risk:
        reason += "；" + risk
    else:
        reason += suspect_note(perception, suggest, lang)
        # 推断类那句与「疑似」并列但不同条件：它不看把握度，只看**这次结论用到了哪几类**——
        # 命中的规则原话 + 它依据的那个事件。
        # 第一版拿整帧 detected_events 判，实测出现「规则是车辆、那一帧顺便报了个人员出现」
        # 时也跟着挂 —— 句子点了名字不会指错，但客户配的是车辆，看到的就是噪音。
        caveat_words = list(dict.fromkeys(
            [w for pair in ((focus_hit, focus_basis), (mute_hit, mute_basis))
             for w in (pair[0] + [pair[1].get(x) or "" for x in pair[0]]) if w]))
        reason += ("；" + caveat_note(caveat_words, lang)
                   if caveat_matched(caveat_words) else "")

    # 区域账目：几何归属与「按绑定收命中」两刀已经在算建议之前做过了（见上面那段），
    # 这里只补那三格事实账目（targets_in/out、events_by_block），只报事实不做过滤。
    region_check = None
    if regions:
        # 事件级标识不上（11-25 实测：要它就得让模型把每条事件对应到目标下标，
        # 输出从 600 token 涨到 1800~4900，三目那种拼接图是 5 倍；而模型自己判断「哪个事件
        # 落在归一化框里」三次全答空 —— 它没法把坐标对应到画面）。几何由代码算这件事不变，
        # 但只算到「这一帧整体有没有东西在框里」这一层，够下游判推送用了。
        n_in = sum(1 for t in targets if t["in_region"])
        n_out = len(targets) - n_in
        names = [str(r.get("name") or "") for r in regions if r.get("name")]
        region_check = {"blocks": len(regions), "names": names,
                        "targets_in": n_in, "targets_out": n_out,
                        # 「一个都不在框里」是唯一能严格说到事件级的说法：这时任何命中
                        # 都必然在框外，所以归因里可以直接讲；混着的时候不讲，
                        # 因为哪条命中对应哪个目标我们判不了（不建主体映射表）。
                        "all_outside": bool(targets) and n_in == 0}
        # 事件级结论：拿模型给的「事件 → 目标下标」查这些目标在不在区域内（中心点尺子）。
        # 三个去向：有任一下标在区域内 → events_in_region；有下标但全在区域外 →
        # events_outside_region；模型没给这个键（或给的下标全不合法）→ 两个列表都不出现，
        # 也就是「判不了」。**判不了不等于不在区域内**，这条与 time_in_range 的三态同源。
        ev_in, ev_out = [], []
        for word, idx in attributed.items():
            if word not in detected:
                continue
            if any(targets[i]["in_region"] for i in idx):
                ev_in.append(word)
            else:
                ev_out.append(word)
        region_check["events_in"], region_check["events_out"] = ev_in, ev_out
        region_check["events_unknown"] = [e for e in detected if e not in ev_in
                                          and e not in ev_out]
        # 分块账目（11-30）：同一条数据现算，只是以前没拼出来 —— 「这条事件在不在框里」
        # 是一句，「这条事件落在哪几块」是另一句，客户配了多块就要后一句。
        by_block: dict[str, list[str]] = {n: [] for n in names}
        for word, idx in attributed.items():
            if word not in detected:
                continue
            for i in idx:
                if i >= len(targets):
                    continue
                for n in targets[i].get("in_region_names") or []:
                    if word not in by_block.setdefault(n, []):
                        by_block[n].append(word)
        region_check["events_by_block"] = by_block
        # 归属的账目在这一格里给全（判定本身已经在算建议之前收过一刀了）。
        region_check["rule_regions"] = {"focus": focus_region_status,
                                        "mute": mute_region_status}
        if any(s == "outside" for s in focus_region_status.values()):
            reason += reason_text("rule_region_outside", lang)
        if region_check["all_outside"]:
            reason += reason_text("region_all_outside", lang, n=n_out,
                                  names=lsep.join(names)
                                  or reason_text("unnamed", lang))
        elif n_in:
            reason += reason_text("region_split", lang, n_in=n_in, n_out=n_out)

    out = {
        "scene": perception.get("scene"),
        "has_valuable_target": perception.get("has_valuable_target"),
        "detected_events": detected,
        "focus_hit": focus_hit,
        "mute_hit": mute_hit,
        "targets": targets,
        "summary": perception.get("summary"),
        "rationale": perception.get("rationale"),
        "business_reason": reason,
        "time_in_range": tir,
        "captured_at": captured_at,
        "suggest_alarm": suggest,
        # 实际出结果的那一档：perceive 换过备用档时它记的就是备用档，替身路径没这一格，
        # 退回设置中心的视觉模型（「按默认档记账」）。
        "model": perception.get("model") or default_vl_model(),
        # 显示名一层（11-19）：规范值那几格一个都不动，这一格给前端按 lang 显示。
        # 不传 lang / zh 时这格是空 dict，出口按「没有就不给」剔掉，老形状零变化。
    }
    # 不传 lang 时这格压根不出现：出口按「没有这键就跳过」处理（common/outward._pick），
    # 老调用方读到的字段集合与今天完全一致，不是多一个空 dict。
    disp = display_block(perception, detected, lang)
    if disp:
        out["display"] = disp
    # 「哪几天」那一刀的读数：只在真配了生效日时出现（没配的老调用方形状逐字节不变）。
    # 与 time_in_range 分两格给，是因为宏视排障时要能分清「钟点对了日子不对」和
    # 「日子对了钟点不对」——合成一个 bool 就把这两种混成同一条结论了。
    if days_want:
        out["days_in_range"] = dir_
        out["days_configured"] = days_want
    # 宏视 11-25 定的是「区域只提示、不过滤，把事件标签和是否落在区域内的结果给我们」。
    # 那两个列表就是「结果」本身：不在任何一个列表里的事件是**判不了**（模型没给归属），
    # 不是「在区域外」——把判不了说成区域外，下游就会把没依据的当成有依据来压推送。
    # 只在请求带了 config.regions 时出现；没带的老调用方读到的字段集合与今天完全一致。
    if region_check is not None:
        out["events_in_region"] = region_check["events_in"]
        out["events_outside_region"] = region_check["events_out"]
        out["region_check"] = region_check
    # 两层标签分开摆（宏视 11-30 那条「把标准标签和大模型识别的标签分开，我们从字段上区分」）：
    # 判据归模型、代码只校验依据，**不拿设置中心那份常见清单自己比**，理由见
    # :func:`split_event_layers`。**只在模型真给了层标时出这两格** —— 没给就不出，
    # 免得「模型没标」被对方读成「一个规范层事件都没有」。
    if perception.get("event_layers"):
        std, detail = split_event_layers(detected, perception["event_layers"])
        out["standard_events"], out["custom_events"] = std, detail
    # 点名要坐标那一格（config.watch_objects）：按**客户自己念的那个说法**回框，坐标从
    # targets 现取 —— 不在这里重算几何，也不新增第二种坐标口径。名单里没匹配上的说法整条
    # 不出现：那是「画面里没有」，不是「有一个空框」，对方照着空框画就是凭空多一个目标。
    # 只在请求带了这一格时出现，没点的老调用方读到的字段集合与今天完全一致。
    watch_names = [str(w or "").strip() for w in ((cfg or {}).get("watch_objects") or [])
                   if str(w or "").strip()]
    # 我方从图头量到的尺寸：感知那一步落在正文里，出口搬到这一格。
    # 「没有就不给」—— 替身路径、量不出尺寸的怪图都不硬塞一个 null 让对方分支。
    measured_size = perception.get("measured_size") or []
    if len(measured_size) == 2:
        out["measured_size"] = [int(measured_size[0]), int(measured_size[1])]
    if watch_names:
        attr = perception.get("watch_targets") or {}
        picked = [{"name": w,
                   "targets": [{"label": targets[i].get("label", ""),
                                "base": targets[i].get("base", "无"),
                                "base_code": targets[i].get("base_code", "None"),
                                "bbox": targets[i].get("bbox"),
                                "confidence": targets[i].get("confidence")}
                               for i in attr[w] if i < len(targets)]}
                  for w in watch_names if w in attr]
        if picked:
            out["watch_targets"] = picked
    return out


# ---------------------------------------------------------------------------
# 编排台预览：把「现在这几格拼出来是什么」说清楚，不花模型钱
# ---------------------------------------------------------------------------
#
# 这一节存在的唯一理由是**预览和真跑走同一条拼装路**。``_intent_system`` /
# ``_perceive_system`` 是运行时那两次调用真正用到的函数，预览直接调它们，页面上那句
# 「这就是下一次发出去的消息」才不是照着正文重写一遍的近似版；样例文本只填进
# 「用户消息」那一格的槽位，正文本身一个字不为预览特判。

SAMPLE_INTENT = "院子里有陌生人进来就提醒我，晚上10点到早上8点别吵"
SAMPLE_TIME_ANSWER = "晚上10点到早上8点"


def preview_body(flow_type: str, node: str, sample: str = "") -> tuple[str, str]:
    """这个结点下一次调用会发出去的两条消息，按当前生效正文拼出来。"""
    if flow_type == ap.FLOW_RECOGNIZE and node == ap.NODE_PERCEIVE:
        # 抓图不是文字，样例给不了；按「本次没带值守区域」拼，区域那句在页面上单独一格。
        return _perceive_system(), ap.body(flow_type, node, "user")
    if flow_type == ap.FLOW_CONFIG and node == ap.NODE_UNDERSTAND:
        return (_intent_system(draft_default(), None),
                ap.body(flow_type, node, "user", message=sample or SAMPLE_INTENT))
    if flow_type == ap.FLOW_CONFIG and node == ap.NODE_CLARIFY_TIME:
        # 这一结点没有脚手架：用户的回答原样发过去，所以样例就是用户消息本身。
        return (ap.body(flow_type, node, "system"), sample or SAMPLE_TIME_ANSWER)
    raise KeyError(f"{flow_type}/{node}")

