"""AI值守 - 设备报警识别流程步骤（与 /api/ai/recognize 共用 alarm_core）。

输入约定（text 字段）：直接粘贴报警图片 URL，或 JSON：
    {"image_url": "...", "captured_at": "...", "event_id": "...",
     "model_tier": "high|mid|low",
     "config": {"focus_events": [...], "mute_events": [...],
                "time_range": {"start","end"}, "region": "..."}}
只给 URL 时使用内置演示配置。

``model_tier`` 是宏视自己点的档（三个词换成设置中心三档对照表里的模型名）；不传就吃
「视觉理解模型」那一格钉死的档。程序不给三档分配角色，也不按档位改任何判定。

``image_width`` / ``image_height`` 是**我方从图头量到**的像素尺寸（11-30 起不再是入参，
参与任何判断，只在三个出口原样回显（非正数按没传处理）：前端要把 0~1 的 ``bbox`` 换算
成像素框时拿它当尺子。

``frame_layout`` 从今天起**不参与处理**。宏视 11-23 定的口径是「整张拼接图按一张图算一次」，
双目、三目、四目都不切：这一格照收、照原样带进任务行（排障时要知道对方传了什么），但不再
解析、不再切图，也不再因为 "3×3" 这种写法拒单 —— 既然不做事，拒它就是「传了不做事还挨一顿」。
切图机制留在 :mod:`flows.alarm_recognize.tiles` 里没删：这条口径三个月内改过三轮，真要回摆时
不该从头再写一遍。取消切片也**不改变取件方式**：11-20 起 ``core.perceive`` 一律先由我方下载
再转 base64 内联送模型（百炼的网关取不到 OSS 内网端点），取图那一步在 :func:`common.uploads.fetch_image_bytes`，
拼接图和单画面本来就是同一条路。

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


@step(desc="接收报警事件：解析图片URL / 本地上传件 / 拍摄时间 / 用户配置（画面布局照收不处理）")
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
    # 11-23 口径改了：整张拼接图按一张图算一次，双目、三目、四目都不切。
    # ``frame_layout`` 照收、照原样往下带（排障时要知道对方传了什么），但不再解析、不再切图，
    # 也不再因为 "3x3" 这种写法拒单 —— 一格既然不参与处理，拒它就是「传了不做事还挨一顿」。
    # 切图那套机制留在 ``flows/alarm_recognize/tiles.py`` 里没删：这条口径三个月内改过三轮，
    # 真要回摆时不该重写一遍。
    return StepResult.success({
        "image_url": image_url,
        "image_file_id": image_file_id,
        "captured_at": payload.get("captured_at"),
        "event_id": payload.get("event_id"),
        "device_id": payload.get("device_id"),
        # lang 必须在这一步往下带：match_rules 读的是这一步的输出，不是请求体 ——
        # 11-19 公网复验时接口二的 display 一直没出现，就是漏在这一格。
        "lang": core.lang_of(payload.get("lang")),
        "model_tier": tier,
        "frame_layout": payload.get("frame_layout"),
        "config": payload.get("config") or dict(_DEMO_CONFIG),
        "perception_stand_in": stand_in,
    }, valuetype="json")


@step(desc="视觉感知：整张图一次调用 → 场景/事件/归一化目标坐标",
      requires=["receive_alarm"])
async def perceive_image(ctx: dict) -> StepResult:
    a = ctx["receive_alarm"]
    stand_in = a.get("perception_stand_in")
    if stand_in:
        # 模型没参与，但清洗规则参与：写法不合形状的标签照样被剔、越界的框照样归一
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
    if not image_url and a.get("image_file_id"):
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
    cfg = a["config"] or {}
    region = cfg.get("region")
    try:
        p = await core.perceive(image_url, region=region, usage_out=usage,
                                  lang=core.lang_of(a.get("lang")),
                                  # 命中判定交给这一次调用：带规则才追加那段附加句
                                  rules=cfg,
                                  # 带了几何区域再多要一层「事件 ↔ 目标下标」，
                                  # 区域结论由代码算（见 core.match 与 region_events_note）
                                  regions=cfg.get("regions") or None,
                                  # 点名要坐标同理：多要一层「说法 ↔ 下标」，框由代码现取
                                  watch=cfg.get("watch_objects") or None, **llm)
    except ec.AlarmError as e:
        # 三次都没出合规结果 = 三次真打了模型。桶在调用方手里，异常照样把钱留在原地。
        return StepResult.fail(e.as_text(), valuetype="json", data=billed(usage))
    except Exception as e:
        # 没预料到的一律归进码表再出去：这一路以前会把「DASHSCOPE_API_KEY 未设置」这种
        # 重跑多少次都不会好的异常交给引擎重试三遍，钱花了、错误码反而丢了。
        return StepResult.fail(ec.classify_exc(e).as_text(),
                               valuetype="json", data=billed(usage))
    return StepResult.success(p, valuetype="json")


@step(desc="时间窗检查：拍摄时间是否在用户配置的检测时段与生效日内",
      requires=["receive_alarm"])
async def check_time_window(ctx: dict) -> StepResult:
    a = ctx["receive_alarm"]
    cfg = a["config"] or {}
    wins = core.windows_of(cfg)
    out: dict = {"time_in_range": core.in_windows(a.get("captured_at"), wins, None, _tz())}
    # 生效日是第二刀，单独一格：配了才给（没配时步骤正文与今天逐字节相同）。
    # 两刀分开记是因为「这次没报」的成因有两种，混在一格里就没法回答客户那句
    # 「我配的是周六，画面是周三晚上拍的，为什么没报」。几个窗都是这两刀：任一窗内就算时段命中。
    days = core.norm_days(cfg.get("days"))
    if days:
        out["days_in_range"] = core.in_windows(a.get("captured_at"), wins, days, _tz())
        out["days_configured"] = days
    return StepResult.success(out, valuetype="json")


@step(desc="规则匹配：关注/勿扰命中 + 告警建议（最终推送由宏视规则引擎判定）",
      requires=["perceive_image", "check_time_window"])
async def match_rules(ctx: dict) -> StepResult:
    a, p = ctx["receive_alarm"], ctx["perceive_image"]
    measured = p.get("measured_size") or []
    lang = core.lang_of(a.get("lang"))
    cfg = a["config"] or {}
    data = core.match(p, cfg, a.get("captured_at"), tz=_tz(), lang=lang)
    data["event_id"] = a.get("event_id")
    data["device_id"] = a.get("device_id")
    # 这两格从入参挪到了出口：尺寸是我方从图头量到的（``measured_size`` 同一份事实），
    # 不再让对方补两个我们既不核对、也用不上的数。留着这两个键名是为了已在读它们的前端
    # 一行代码都不用改；量不到时回 null（替身演示那条），识别照跑、不报错。
    W, H = (measured[0], measured[1]) if len(measured) == 2 else (None, None)
    data["image_width"], data["image_height"] = W, H
    # 像素框：宏视 11-27 那条明确「要原坐标」（如 640×720 图上的 120,160），判定用的
    # 归一值他们还得自己乘一次宽高。这一格是**出口派生**：量到尺寸才给，
    # 判定、区域归属、命中一律仍按 0~1 的 ``bbox`` 算（与 ``cross_day`` 同一做法 ——
    # 派生值不落库、不参与算，免得同一件事出现两份说法）。
    if W and H:
        for one in data.get("targets") or []:
            box = one.get("bbox")
            if isinstance(box, list) and len(box) == 4:
                one["pixel_bbox"] = [round(box[0] * W), round(box[1] * H),
                                     round(box[2] * W), round(box[3] * H)]
    # 归因句和显示名是程序拼的对客文字，非中英在这一步改写成本屏那门语言（中英流量一次
    # 调用都不多发，和接口一同一把尺子：改写不过闸就留中英底稿，宁可看不懂也不能说错钟点）。
    #
    # 为什么做在步骤里而不是三个出口各接一次：直调回执、回调体、按 event_id 查询读的都是
    # 这一份步骤正文。落在这里三出口自然一份；落在出口就要写三遍，而漏抄一格的事已经发生过
    # 一次（11-19 公网复验时接口二的 display 一直不出现）。
    # 模型写的 summary / rationale 不在改写清单里 —— 那两句本来就按 lang 出，再翻一遍是替模型
    # 重写答案。token 由 worker 绑好的那本任务总账自动记（llm_client._task_usage），
    # 任务耗时也一样：这一步在流程内，不像接口一那样要手动补 elapsed_ms 与 add_usage。
    # 12-03 统一方向：``business_reason`` 恒中文底稿，``business_reason_display`` 恒这一屏
    # 读的那一版（与 options / options_display 同一条规则）。所以先把屏语言版挪进 _display 格，
    # 让本地化只改写它，再把主格换成中文底稿。
    #
    # 中文底稿用「拿同一份感知结果再判一遍 lang=cn」而不是拆一份中英常量表：
    # :func:`common.alarm_core.match` 是纯函数（不调模型、不看时钟以外的外部事实），两次调用
    # 只差最后一串 ``reason_text`` 的取词语言 —— 拆常量等于把命中判据抄第二遍，那才会漂。
    if core.wants_display(lang):
        data["business_reason_display"] = data.get("business_reason") or ""
    if core.needs_localize(lang):
        data = await core.localize_screen(data, lang, config=cfg,
                                          model=nr.tier_model("low"),
                                          enable_thinking=False)
    if core.wants_display(lang):
        data["business_reason"] = core.match(
            p, cfg, a.get("captured_at"), tz=_tz(), lang="cn")["business_reason"]
    return StepResult.success(data, valuetype="json")


def build_flow() -> Flow:
    return (
        Flow("设备报警识别")
        .add(receive_alarm)
        .add_parallel([perceive_image, check_time_window],
                      name="AI 并行分析", desc="视觉感知与时间窗检查同时进行")
        .add(match_rules)
    )
