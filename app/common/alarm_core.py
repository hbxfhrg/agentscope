"""AI 值守共享核心：能力边界 / 意图理解 / 图片感知 / 规则匹配 / 场景推荐。

api 层路由（/api/ai/intent、/api/ai/recognize、/api/ai/recommend）与
flows 层流程（alarm_config、alarm_recognize）共用本模块，
保证能力边界规则表与业务规则**单一来源**（文档 3.3.2.1：边界由宏视定义）。
"""
import re
from datetime import datetime
from zoneinfo import ZoneInfo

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
# 场景与事件同时是意图抽取的值域、感知输出的过滤尺子、规则匹配的判据 —— 一份数据
# 三处用，不在提示词里另抄一遍。
# ---------------------------------------------------------------------------
SUPPORTED_EVENTS = [
    "人员进入", "人员离开", "人员出现",
    "车辆出现", "车辆离开",
    "宠物出现", "包裹出现",
]  # 徘徊/逗留等连续行为暂不支持（文档 3.3.2.2）
SUPPORTED_SCENES = [
    "家庭", "商铺/门店", "门口/入口", "院子/庭院", "道路",
    "办公室", "停车场", "仓库", "农场/牧区", "鱼塘",
]
#: 明确判为超出边界的需求类别。语料里「应正常通过」但我们做不到的那几类都在这儿，
#: 写成数据是为了宏视确认能做了就删一条，而不是去改提示词里的散文。
UNSUPPORTED_NOTES = [
    "徘徊、逗留、一直在走动等连续/持续性行为",
    "主观模糊表达（摸鱼、很热闹、鬼鬼祟祟）",
    "需要多帧视频/行为分析的事件（跌倒、聚集、打架）",
    "数量阈值与统计（来了几辆车、超过3个人、帮我统计）",
    "身份归属（是不是快递员、认出是谁、区分熟人与陌生人）",
    "外观与携带属性（戴帽子、背着包、拿着包裹、穿红衣服）",
    "具体动作过程（翻墙、撬门、奔跑、挥手、撑伞）",
]
ABSTRACT_MUTE_KEYWORDS = ["起雾", "雾", "反光", "反射", "光线", "风吹", "晃动", "模糊"]
CONFIRM_WORDS = {"确认", "确认保存", "保存", "确定", "ok", "OK", "Yes", "yes", "是"}


def _boundary_list(key: str, default: list[str]) -> list[str]:
    """值域配置项 → 清单。空值/全是分隔符时回落代码默认，不让提示词出现空值域。"""
    items = [p.strip() for p in re.split(r"[、,，]", settings.get_str(key)) if p.strip()]
    return list(dict.fromkeys(items)) or list(default)


def supported_events() -> list[str]:
    return _boundary_list("ALARM_EVENTS", SUPPORTED_EVENTS)


def supported_scenes() -> list[str]:
    return _boundary_list("ALARM_SCENES", SUPPORTED_SCENES)


def unsupported_notes() -> list[str]:
    return _boundary_list("ALARM_UNSUPPORTED", UNSUPPORTED_NOTES)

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
_INTENT_SYSTEM = """你是智能摄像头 App 的告警配置助手，负责把用户的自然语言告警需求转换为结构化配置。

【能力边界】
支持的场景：{scenes}
支持的事件标签：{events}
不支持（判为超出边界）：{unsupported}。
画面质量类表达（起雾、反光）按勿扰兜底处理，不作为关注事件。

【你的任务】
1. supported：判断需求是否属于能力边界。不属于时 supported=false，unsupported_reason
   用一句中文解释原因，并给出一句修改建议（参考支持的事件标签）；
2. 抽取：场景、关注事件(focus_events)、勿扰事件(mute_events)、时间条件(time_range)、区域(region)；
3. 时间标准化为 24 小时制 "HH:MM"，**两端都由用户说明了才输出**；跨天用 start>end
   表达（"晚上10点到早上8点"→22:00~08:00）；
   只说了起点（"晚上8点以后"）或只说了终点（"早上7点前"）时，另一端用户没说明，
   不许自己补一个钟点，time_range 输出 null 交澄清；
   一句话里有多个不连续时段（"早上7点前和晚上10点后"）也输出 null；
   无法确定的时间表达（如下班以后、一会儿）输出 null；
4. mute_abstract：勿扰表达属于环境/画面质量类（镜头起雾、光线反射、风吹草动等）时为 true，此时 mute_events 可为空；
5. 输入语种：需求要用中文说。句子里用外文单词或拼音**替代了本该用中文说的词**
   （"有人 enter 我的 shop"、"you ren jin ru dian pu"、"有人进店就 notify me"）时，
   不要猜译，supported=false，unsupported_reason 提示用户改用中文重新描述；
   输出的事件标签一律用上方中文标签；
6. focus_events / mute_events 只能从支持标签中选择，无法对应的目标不要强行映射；
   一次可以给多个标签。「同时、并且、一起、都」这类组合关系由下游规则引擎判定，
   本身不是拒绝理由：目标认得出来就照常给出这几个标签（"院子里同时有人和狗"→
   focus_events=["人员出现","宠物出现"]）；上面不支持清单里的那几类仍然判不支持；
7. summary：用一句中文复述用户需求。

【当前会话状态】
已确认草稿配置：{draft}
当前待澄清问题：{pending}
若存在待澄清问题，用户输入通常是其回答，请据此抽取更新；若同时包含新需求，一并抽取。

【输出 JSON Schema】只输出 JSON：
{{"understood": true, "supported": true, "unsupported_reason": "",
  "scene": "{scene_enum}|未提及", "focus_events": [], "mute_events": [],
  "mute_abstract": false, "time_range": null, "region": null, "summary": ""}}
time_range 结构：{{"start": "HH:MM", "end": "HH:MM"}} 或 null。
"""

_TIME_SYSTEM = """从用户输入中抽取告警检测时间段。24 小时制，跨天如 22:00~08:00，全天为 00:00~23:59。
两端都由用户说明了才输出：只说起点（"晚上8点以后"）或只说终点（"早上7点前"）时不许自己补另一端，
多个不连续时段（"早上7点前和晚上10点后"）同样输出 null。
无法确定时输出 null。只输出 JSON：{"start": "HH:MM", "end": "HH:MM"} 或 null"""


def draft_default() -> dict:
    return {"scene": "未提及", "focus_events": [], "mute_events": [],
            "mute_abstract": False, "time_range": None, "region": None}


def norm_tr(tr) -> dict | None:
    """时间结构合法性校验（HH:MM），不合法返回 None。"""
    if not isinstance(tr, dict):
        return None
    s, e = tr.get("start"), tr.get("end")

    def ok(v):
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", str(v or ""))
        return bool(m) and 0 <= int(m.group(1)) <= 23 and 0 <= int(m.group(2)) <= 59

    return {"start": s, "end": e} if ok(s) and ok(e) else None


async def extract_intent(message: str, draft=None, pending=None, *,
                         model: str | None = None,
                         enable_thinking: bool | None = None,
                         fallback: str | None = None) -> dict:
    """LLM 意图理解（含能力边界判断）。输出非法时回灌重试，最终失败抛
    :class:`common.error_codes.AlarmError`（码见 §5.4.4.5：不是 JSON 归「AI结果无法解析」，
    缺 understood 字段归「必要字段缺失」）。

    ``model`` / ``enable_thinking`` 是给流程按**节点**传档用的：``flows/alarm_config``
    在编排台上配了这一步打哪个模型，就把解析出来的档位传进来；同步接口
    ``/api/ai/intent`` 不传，两个默认值保持今天的行为（落默认大模型、不碰思考这个键）。
    共享核心的这两个函数同时被流程和接口用，档位不能在这里自己读配置 —— 那样一改
    就是两条路一起改，而这两条路的成本和延迟要求并不一样。

    ``fallback`` 是备用档（同样由流程传，见 ``ALARM_FALLBACK_MODEL``）：主档**调用失败**
    时换它再打一次，不重试原档。回灌那三遍管的是「答得不对」，换档管的是「打不通」，
    两件事各走各的，不会叠成六次调用。
    """
    scenes = supported_scenes()
    system = _INTENT_SYSTEM.format(
        scenes="、".join(scenes), events="、".join(supported_events()),
        unsupported="；".join(unsupported_notes()), scene_enum="|".join(scenes),
        draft=draft or draft_default(), pending=pending,
    )
    msg = message
    last: ec.AlarmError | None = None
    for _ in range(3):
        raw, _used = await with_fallback(
            lambda model: chat_completion(system, f"用户输入：{msg}", temperature=0.1,
                                          model=model, enable_thinking=enable_thinking),
            model=model, backup=fallback)
        try:
            cand = _safe_json(raw)
        except Exception as e:
            last = ec.AlarmError(ec.AI_PARSE_FAILED, f"意图理解返回的不是 JSON（{e}）")
        else:
            if not isinstance(cand, dict) or "understood" not in cand:
                last = ec.AlarmError(ec.FIELD_MISSING, "意图理解结果缺必要字段 understood")
            else:
                return cand
        msg += "\n\n（系统提示：请严格按 JSON Schema 输出，不要任何解释文字。）"
    raise last or ec.AlarmError(ec.RESULT_INVALID, "连续 3 次没有得到合规的意图理解结果")


def merge_draft(draft: dict, ext: dict) -> dict:
    """增量合并：标量以后者为准，事件列表追加新项（文档 3.1）。"""
    scenes, events = supported_scenes(), supported_events()
    if ext.get("scene") in scenes:
        draft["scene"] = ext["scene"]
    for key in ("focus_events", "mute_events"):
        for item in ext.get(key) or []:
            if item in events and item not in draft[key]:
                draft[key].append(item)
    if ext.get("mute_abstract"):
        draft["mute_abstract"] = True
    tr = norm_tr(ext.get("time_range"))
    if tr:
        draft["time_range"] = tr
    if ext.get("region"):
        draft["region"] = str(ext["region"])
    return draft


def confirm_text(draft: dict) -> str:
    tr = draft.get("time_range") or {}
    t = f"{tr.get('start')}~{tr.get('end')}" if tr else "全天"
    parts = []
    if draft.get("focus_events"):
        parts.append(f"重点关注：{'、'.join(draft['focus_events'])}")
    if draft.get("mute_events"):
        parts.append(f"勿扰事件：{'、'.join(draft['mute_events'])}")
    if draft.get("mute_abstract"):
        parts.append("画面只有环境类干扰（起雾/反光等）、没有有效目标时不提醒")
    region = f"，值守区域：{draft['region']}" if draft.get("region") else ""
    return f"你希望设置为：{t}，" + "；".join(parts) + region + "。"


async def extract_time(text: str, *, model: str | None = None,
                       enable_thinking: bool | None = None,
                       fallback: str | None = None) -> dict | None:
    """从一句话中抽取时间段（澄清回答用）；无法解析返回 None。

    ``model`` / ``enable_thinking`` / ``fallback`` 与 :func:`extract_intent` 同一个意思：
    流程按节点传档，不传就照旧。
    """
    try:
        raw, _used = await with_fallback(
            lambda model: chat_completion(_TIME_SYSTEM, text, temperature=0.0,
                                          model=model, enable_thinking=enable_thinking),
            model=model, backup=fallback)
        d = _safe_json(raw)
    except Exception:
        return None
    return norm_tr(d) if isinstance(d, dict) else None


# ---------------------------------------------------------------------------
# 图片感知（报警抓图 → 场景/事件/归一化目标坐标）
# ---------------------------------------------------------------------------
_PERCEPTION_SCHEMA = """{
  "scene": "从下方场景清单里选一个，认不出填其他",
  "has_valuable_target": true,
  "detected_events": ["只允许从支持标签中选择"],
  "targets": [{"label": "目标名称", "bbox": [x1, y1, x2, y2], "confidence": 0.95}],
  "summary": "一句话中文摘要",
  "rationale": "判定依据"
}"""

_PERCEPTION_SYSTEM = """你是安防摄像头的报警图像分析引擎。请分析这张报警抓图，严格按 JSON Schema 输出，不要任何解释文字。

【能力边界】只能输出以下事件标签，画面中超出该范围的行为不要强行映射：
{labels}

【输出 JSON Schema】
{schema}

【字段要求】
1. scene：根据画面判断使用场景（{scenes}）；
2. has_valuable_target：画面是否存在有价值目标或有效事件。起雾、反光、纯环境、空场景、无法辨识的画面一律为 false；
3. detected_events：画面中实际发生的事件（从支持标签中选，可为空数组）；
4. targets：**必须**为画面中每个可辨识目标（人/车/宠物/包裹等）输出条目及归一化坐标
   bbox=[x1,y1,x2,y2]，**用 0~1 的小数表示**（例如 0.23 而不是 224），x1<x2，y1<y2；
   没有任何可辨识目标时 targets 为空数组；confidence 为 0~1 置信度；
5. summary / rationale：中文，简明扼要。"""


def validate_perception(d) -> dict:
    """校验并清洗感知输出（含 0~1000 相对坐标自动归一化）。

    模型真实输出和「模拟页」提交的替身都走这一把尺子：替身里不认识的标签会被
    丢掉、越界的框会被剔除，所以模拟页推出来的结论和实图路径同源可比。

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
    events = supported_events()
    d["detected_events"] = [e for e in ev if e in events]
    targets = []
    for t in d.get("targets") or []:
        if not isinstance(t, dict):
            continue
        bbox = t.get("bbox")
        if not (isinstance(bbox, list) and len(bbox) == 4
                and all(isinstance(v, (int, float)) and v >= 0 for v in bbox)
                and bbox[0] < bbox[2] and bbox[1] < bbox[3]):
            continue
        vals = [float(v) for v in bbox]
        if any(v > 1 for v in vals):
            if all(v <= 1000 for v in vals):  # Qwen-VL 原生 0~1000 相对坐标
                vals = [v / 1000 for v in vals]
            else:
                continue
        conf = t.get("confidence", 0.5)
        if isinstance(conf, (int, float)) and conf > 1:
            conf = conf / 1000 if conf <= 1000 else 0.5
        targets.append({"label": str(t.get("label", "")),
                        "bbox": [round(v, 4) for v in vals],
                        "confidence": round(float(conf), 4) if 0 <= conf <= 1 else 0.5})
    d["targets"] = targets
    d["has_valuable_target"] = bool(d.get("has_valuable_target"))
    if not isinstance(d.get("summary"), str) or not d.get("summary"):
        raise ec.AlarmError(ec.FIELD_MISSING, "感知结果缺必要字段 summary")
    if not isinstance(d.get("rationale"), str):
        d["rationale"] = ""
    return d


async def perceive(image_url: str, region: str | None = None,
                   model: str | None = None,
                   enable_thinking: bool | None = None,
                   fallback: str | None = None) -> dict:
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
    """
    system = _PERCEPTION_SYSTEM.format(
        labels="、".join(supported_events()), schema=_PERCEPTION_SCHEMA,
        scenes="、".join(supported_scenes() + ["其他"]),
    )
    user = "请分析这张报警抓图。"
    if region:
        user += f"\n值守区域：{region}（优先关注该区域，但不局限于该区域）"
    last: ec.AlarmError | None = None
    for _ in range(3):
        try:
            raw, used = await with_fallback(
                lambda model: vl_completion(system, user, image_url, model=model,
                                            enable_thinking=enable_thinking),
                model=model, backup=fallback)
        except Exception as e:
            raise ec.classify_exc(e) from e
        try:
            data = _safe_json(raw)
        except Exception as e:
            last = ec.AlarmError(ec.AI_PARSE_FAILED, f"模型返回的不是 JSON（{e}）")
        else:
            try:
                p = validate_perception(data)
            except ec.AlarmError as e:
                last = e
            else:
                p["model"] = used or default_vl_model()
                return p
        user += (f"\n\n上次输出不符合约定 Schema（{last.detail}）。"
                 "请严格按 JSON Schema 重新输出，不要输出任何解释文字。")
    raise last or ec.AlarmError(ec.RESULT_INVALID, "连续 3 次没有得到合规的感知结果")


# ---------------------------------------------------------------------------
# 规则匹配（确定性计算：AI 只做感知，匹配判定可回归）
# ---------------------------------------------------------------------------

def in_time_range(captured_at: str | None, tr: dict | None,
                  tz: str | None = None) -> bool | None:
    """拍摄时间是否在检测时段内；无法判断返回 None。tr={"start","end"}，start>end 为跨天。

    用户配的时段是**设备当地时间**，而 captured_at 带的偏移不一定是设备当地的（宏视可能
    统一给 UTC 的 Z）。``tz`` 给了就先换算到那个时区再比：不换算的话「22:00~08:00」遇到
    一条 UTC 时间戳会整体偏 8 小时，跨天窗口尤其容易判反。

    ``tz`` 留空 = 认时间戳自带的偏移（时间戳本来就是设备当地时间时这样是对的）；时间戳
    不带偏移时无从换算，按原样比。时区名认不出来同样返回 None —— 判不了就说判不了，
    不要拿一个错的小时数去替用户决定要不要告警。
    """
    if not captured_at or not tr:
        return None
    try:
        dt = datetime.fromisoformat(str(captured_at).replace("Z", "+00:00"))
    except ValueError:
        return None
    if tz and dt.tzinfo is not None:
        try:
            dt = dt.astimezone(ZoneInfo(tz))
        except (KeyError, ValueError):
            return None
    t = dt.strftime("%H:%M")
    s, e = tr.get("start"), tr.get("end")
    if not s or not e:
        return None
    return s <= t <= e if s <= e else (t >= s or t <= e)


def is_abstract_mute(mute_events: list) -> bool:
    """勿扰事件里写了环境/画面质量类的词（起雾、反光、风吹草动…）。

    这是**从事件列表里猜**：配置侧勾的是「环境类干扰」这个布尔，落到 mute_events 里
    只剩几个关键词。所以识别侧另有 ``config["mute_abstract"]`` 这一格时不必再猜 ——
    两个都认，是因为老配置（替身剧本、宏视直传 config）里只有事件名、没有那个勾选。

    调用方必须传**未按 SUPPORTED_EVENTS 过滤**的原始列表：这些关键词本身都不是支持
    标签，过滤后的列表里一个都剩不下。
    """
    return any(any(k in str(m) for k in ABSTRACT_MUTE_KEYWORDS) for m in mute_events)


def match(perception: dict, config: dict, captured_at: str | None = None,
          *, tz: str | None = None) -> dict:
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
    events = supported_events()
    focus_cfg = [e for e in cfg.get("focus_events") or [] if e in events]
    raw_mute = cfg.get("mute_events") or []
    mute_cfg = [e for e in raw_mute if e in events]
    detected = perception.get("detected_events") or []
    focus_hit = [e for e in detected if e in focus_cfg]
    mute_hit = [e for e in detected if e in mute_cfg]
    tir = in_time_range(captured_at, cfg.get("time_range"), tz)
    # 关键词要拿过滤**前**的列表去认：起雾、反光这些词一个都不在 SUPPORTED_EVENTS 里，
    # 用 mute_cfg 猜等于永远猜不中，宏视直传的「镜头起雾」会被静默丢掉。
    abstract_mute = bool(cfg.get("mute_abstract")) or is_abstract_mute(raw_mute)
    tr = cfg.get("time_range") or {}
    out_of_window = f"拍摄时间不在检测时间段 {tr.get('start')}~{tr.get('end')} 内"
    mute_text = f"命中勿扰事件：{'、'.join(mute_hit)}"

    if not perception.get("has_valuable_target"):
        # 文档 5.2.4.2 第二类勿扰落在这一格：用户说「起雾/反光/风吹草动别提醒」，意思是
        # 「画面里没有有价值的目标就别告警」，不是「有目标也压掉」。所以它只改归因、
        # 不改判定 —— 真有人在镜头里，勾了这一项也照样提醒。
        suggest = False
        reason = ("按你设置的环境类勿扰：画面无有价值目标或有效事件，不提醒"
                  if abstract_mute else "画面无有价值目标或有效事件（勿扰兜底）")
    elif focus_hit:
        suggest = True
        reason = f"命中重点关注事件：{'、'.join(focus_hit)}"
        if mute_hit:
            reason += f"；同时{mute_text}"
        if tir is False:
            reason += f"；{out_of_window}"
        if mute_hit or tir is False:
            reason += "。是否提醒由宏视规则引擎判定"
    elif tir is False:
        suggest, reason = False, out_of_window
    elif mute_hit:
        suggest, reason = False, mute_text
    elif focus_cfg:
        suggest, reason = False, "未命中任何重点关注事件"
    else:
        suggest, reason = True, "未配置关注事件，画面存在有效目标"

    return {
        "scene": perception.get("scene"),
        "has_valuable_target": perception.get("has_valuable_target"),
        "detected_events": detected,
        "focus_hit": focus_hit,
        "mute_hit": mute_hit,
        "targets": perception.get("targets") or [],
        "summary": perception.get("summary"),
        "rationale": perception.get("rationale"),
        "business_reason": reason,
        "time_in_range": tir,
        "captured_at": captured_at,
        "suggest_alarm": suggest,
        # 实际出结果的那一档：perceive 换过备用档时它记的就是备用档，替身路径没这一格，
        # 退回设置中心的视觉模型（「按默认档记账」）。
        "model": perception.get("model") or default_vl_model(),
    }
