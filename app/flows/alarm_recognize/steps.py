"""AI值守 - 设备报警识别流程步骤（与 /api/ai/recognize 共用 alarm_core）。

输入约定（text 字段）：直接粘贴报警图片 URL，或 JSON：
    {"image_url": "...", "captured_at": "...", "event_id": "...",
     "model_tier": "high|mid|low",
     "config": {"focus_events": [...], "mute_events": [...],
                "time_range": {"start","end"}, "region": "..."}}
只给 URL 时使用内置演示配置。

``model_tier`` 是宏视自己点的档（三个词换成设置中心三档对照表里的模型名）；不传就吃
「视觉理解模型」那一格钉死的档。程序不给三档分配角色，也不按档位改任何判定。

``image_width`` / ``image_height`` 是宏视带过来的抓图像素尺寸，AI 侧不下载图片、也不
参与任何判断，只在三个出口原样回显（非正数按没传处理）：前端要把 0~1 的 ``bbox`` 换算
成像素框时拿它当尺子。

``frame_layout`` 是**双目/多目拼接图**的画面布局（``{"rows": 2, "cols": 1}`` = 上下叠加的
双目机）。不传 = 单画面，走原来的整图一次调用；传了就把整图按等分切成几片，每片各认一次，
目标框还原到整图后再合并（切法与合并口径见 :mod:`common.alarm_tiles`）。这一格带来的唯一
口径变化是：多目那条路必须**我方**先把整图下载回来才能解像素，而单画面那条路是视觉网关
去下载 —— 出口可达性与预签名有效期因此从「网关能不能下载」变成「我方能不能下载」。

本地上传件（模拟页选的本地图）：JSON 里给 ``image_file_id``（POST /api/upload 的返回值）
代替 ``image_url``，二者只给一个。任务入参里只存这个 id，不存 base64 —— 图在 perceive
那一步才读盘内联，否则一张抓图就把任务行撑大十几万字节。

内部通道（只从 /api/ai/tasks 的 input 进来，/api/ai/recognize 不透出）：
    ctx["perception_stand_in"] = 一份感知结果形状的 JSON。给了它就跳过视觉模型，
    直接用同一把尺子（core.validate_perception）清洗后进规则匹配 —— 页面「模拟
    实际操作」用它省掉真图与模型费用，判定逻辑与实图路径完全一致。
"""
import json

from flows.engine import Flow, StepResult, step

from common import alarm_core as core
from common import alarm_tiles as tiles
from common import error_codes as ec
from common import node_runtime as nr
from common import sanitize
from common import uploads
from common.result import billed

from flows.alarm_recognize import prompt_parts as pp

_DEMO_CONFIG = {
    "focus_events": ["人员进入", "宠物出现"],
    "mute_events": ["车辆出现"],
}


def _tz() -> str | None:
    """用户配的时段按哪个时区判（设置中心 ALARM_TIMEZONE，留空 = 认时间戳自带的偏移）。

    在流程这一层读、传给共享核心，而不是让 alarm_core 自己读：核心同时被两条路用，
    配置读取留在调用侧，单测才能不碰库就把时区口径测全。
    """
    from common import settings

    return settings.get_str("ALARM_TIMEZONE").strip() or None


def _dim(v) -> int | None:
    """抓图尺寸：非正数按没传处理（回 null），识别照跑。

    这两格是纯回显 —— 我们不解码图片，尺寸只是给前端把 0~1 的 ``bbox`` 换算成像素框
    当尺子用。为一个不参与判断的展示值报错或丢事件，代价和收益完全不成比例。
    """
    return v if isinstance(v, int) and v > 0 else None


def _tier(v) -> str | None:
    """请求点名的档位（high/mid/low）；没传回空串 = 这条链路吃下面几层配的档。

    传了却不认识这三个词就当场拒，不能当没传：把 ``modle_tier`` 拼错、或将来宏视加一个
    ``ultra``，静默按钉死档跑完再回一条「成功」，客户以为高档跑过了 —— 那是最贵的一种
    「设了没效果」。走 HTTP 的那条路 ``RecognizeRequest`` 已经把这种值挡在登记之前，
    这里兜的是「看板/任务接口直投 input」那条不进 pydantic 的路。
    """
    raw = str(v or "").strip()
    if not raw:
        return ""
    return nr.norm_tier(raw) or None


@step(desc="接收报警事件：解析图片URL / 本地上传件 / 拍摄时间 / 画面布局 / 用户配置")
async def receive_alarm(ctx: dict) -> StepResult:
    raw = (ctx.get("text") or "").strip()
    if not raw:
        return StepResult.fail(f"{ec.FIELD_MISSING}: 缺少报警输入（text：图片URL 或 JSON）")
    payload = {}
    if raw.startswith("{"):
        try:
            payload = json.loads(raw)
        except Exception as e:
            return StepResult.fail(f"{ec.FIELD_MISSING}: 报警入参不是合法 JSON，"
                                   f"字段取不出来（{e}）")
    stand_in = ctx.get("perception_stand_in")
    image_url = payload.get("image_url") or (raw if raw.startswith("http") else "")
    image_file_id = (payload.get("image_file_id") or "").strip()
    if image_url and image_file_id:
        return StepResult.fail(f"{ec.FIELD_MISSING}: image_url 和 image_file_id 只能给一个："
                               "一个说的是公网抓图、"
                               "一个说的是本地上传件，同时给就不知道喂哪张图")
    # 替身自带场景，没有真图也能跑；实图路径仍然必须有 URL 或上传件
    if not image_url and not image_file_id and not stand_in:
        return StepResult.fail(f"{ec.FIELD_MISSING}: 缺少必要字段 image_url（报警抓图地址）"
                               f"或 image_file_id（本地上传件）")
    tier = _tier(payload.get("model_tier"))
    if tier is None:
        # 回显实值要过清洗：这一句是「把调用方给的东西原样吐回给他」的写法，串长什么样
        # 我方管不着，而它会进 error 列、查询响应和后台列表三个地方。正常取值逐字节不变。
        got = sanitize.text(repr(payload.get("model_tier")))
        return StepResult.fail(
            f"{ec.FIELD_MISSING}: model_tier 只能是 {' / '.join(nr.TIER_CHOICES)} "
            f"（三档对照表在设置中心），实为 {got}；"
            f"不传 = 用设置中心钉死的那一档")
    # 画面布局：双目/多目拼接图说清几行几列，识别按片切开后各认一次。不传就是单画面。
    # 在这里解析而不是在 perceive 里：宏视写 "3x3" 这种超上限的布局，该在第一步就拒掉，
    # 不该等图都下载完了才说 —— 那时候钱里已经含一次下载。
    try:
        grid = tiles.grid_of(payload.get("frame_layout"))
    except ec.AlarmError as e:
        return StepResult.fail(e.as_text())
    return StepResult.success({
        "image_url": image_url,
        "image_file_id": image_file_id,
        "captured_at": payload.get("captured_at"),
        "event_id": payload.get("event_id"),
        "device_id": payload.get("device_id"),
        # lang 必须在这一步往下带：match_rules 读的是这一步的输出，不是请求体 ——
        # 11-19 公网复验时接口二的 display 一直没出现，就是漏在这一格。
        "lang": core.normalize_lang(payload.get("lang")),
        "image_width": _dim(payload.get("image_width")),
        "image_height": _dim(payload.get("image_height")),
        "model_tier": tier,
        "frame_grid": grid,
        "config": payload.get("config") or dict(_DEMO_CONFIG),
        "perception_stand_in": stand_in,
    }, valuetype="json")


@step(desc="视觉感知：图片（多目先切片）→ 场景/事件/整图归一化目标坐标",
      requires=["receive_alarm"])
async def perceive_image(ctx: dict) -> StepResult:
    a = ctx["receive_alarm"]
    stand_in = a.get("perception_stand_in")
    if stand_in:
        # 模型没参与，但清洗规则参与：不认识的标签、越界的框照样被剔掉
        try:
            p = core.validate_perception(dict(stand_in))
        except ec.AlarmError as e:
            return StepResult.fail(e.as_text())
        p["stand_in"] = True
        # 替身没惊动模型，账上就写 0 次：缺格和零是两件事 —— 报表读「calls: 0」知道这一条
        # 确实没花钱，读到没有 usage 只能当「没记」。
        p["usage"] = {"calls": 0}
        return StepResult.success(p, valuetype="json")
    image_url = a["image_url"]
    grid = a.get("frame_grid")
    if not grid and a.get("image_file_id"):
        # 上传件没有公网地址，读字节内联送模型；取件尺子与 /api/ai/regions 同一份
        try:
            image_url = await uploads.image_data_url(a["image_file_id"])
        except ec.AlarmError as e:
            return StepResult.fail(e.as_text())
        if image_url is None:
            return StepResult.fail(f"{ec.IMAGE_UNAVAILABLE}: uploads/ 里没有这个 file_id 的"
                                   f"图片件（{a['image_file_id']}），重传一次再推")
    usage: dict = {}
    llm = pp.llm_args("perceive_image", tier=a.get("model_tier") or "")
    region = (a["config"] or {}).get("region")
    try:
        if grid:
            # 拼接图：整图我方取回来 → 等分切片 → 每片一次感知 → 框还原到整图后合并。
            # 传进来的是 core.perceive 本体，值域清洗与回灌重试都还是那一套，不另写一份。
            p = await tiles.perceive_stitched(image_url, a.get("image_file_id") or "", grid,
                                              region=region, usage_out=usage,
                                              lang=core.normalize_lang(a.get("lang")),
                                              perceive=core.perceive, **llm)
        else:
            p = await core.perceive(image_url, region=region, usage_out=usage,
                                      lang=core.normalize_lang(a.get("lang")), **llm)
    except ec.AlarmError as e:
        # 三次都没出合规结果 = 三次真打了模型。桶在调用方手里，异常照样把钱留在原地。
        return StepResult.fail(e.as_text(), valuetype="json", data=billed(usage))
    except Exception as e:
        # 没预料到的一律归进码表再出去：这一路以前会把「DASHSCOPE_API_KEY 未设置」这种
        # 重跑多少次都不会好的异常交给引擎重试三遍，钱花了、错误码反而丢了。
        return StepResult.fail(ec.classify_exc(e).as_text(),
                               valuetype="json", data=billed(usage))
    return StepResult.success(p, valuetype="json")


@step(desc="时间窗检查：拍摄时间是否在用户配置的检测时段内", requires=["receive_alarm"])
async def check_time_window(ctx: dict) -> StepResult:
    a = ctx["receive_alarm"]
    tr = (a["config"] or {}).get("time_range")
    return StepResult.success(
        {"time_in_range": core.in_time_range(a.get("captured_at"), tr, _tz())},
        valuetype="json",
    )


@step(desc="规则匹配：关注/勿扰命中 + 告警建议（最终推送由宏视规则引擎判定）",
      requires=["perceive_image", "check_time_window"])
async def match_rules(ctx: dict) -> StepResult:
    a, p = ctx["receive_alarm"], ctx["perceive_image"]
    data = core.match(p, a["config"] or {}, a.get("captured_at"), tz=_tz(),
                      lang=core.normalize_lang(a.get("lang")))
    data["event_id"] = a.get("event_id")
    data["device_id"] = a.get("device_id")
    data["image_width"] = a.get("image_width")
    data["image_height"] = a.get("image_height")
    return StepResult.success(data, valuetype="json")


def build_flow() -> Flow:
    return (
        Flow("设备报警识别")
        .add(receive_alarm)
        .add_parallel([perceive_image, check_time_window],
                      name="AI 并行分析", desc="视觉感知与时间窗检查同时进行")
        .add(match_rules)
    )
