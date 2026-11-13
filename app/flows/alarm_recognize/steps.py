"""AI值守 - 设备报警识别流程步骤（与 /api/ai/recognize 共用 alarm_core）。

输入约定（text 字段）：直接粘贴报警图片 URL，或 JSON：
    {"image_url": "...", "captured_at": "...", "event_id": "...",
     "config": {"focus_events": [...], "mute_events": [...],
                "time_range": {"start","end"}, "region": "..."}}
只给 URL 时使用内置演示配置。

内部通道（只从 /api/ai/tasks 的 input 进来，/api/ai/recognize 不透出）：
    ctx["perception_stand_in"] = 一份感知结果形状的 JSON。给了它就跳过视觉模型，
    直接用同一把尺子（core.validate_perception）清洗后进规则匹配 —— 页面「模拟
    实际操作」用它省掉真图与模型费用，判定逻辑与实图路径完全一致。
"""
import json

from flows.engine import Flow, StepResult, step

from common import alarm_core as core
from common import error_codes as ec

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


@step(desc="接收报警事件：解析图片URL / 拍摄时间 / 用户配置")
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
    # 替身自带场景，没有真图也能跑；实图路径仍然必须有 URL
    if not image_url and not stand_in:
        return StepResult.fail(f"{ec.FIELD_MISSING}: 缺少必要字段 image_url（报警抓图地址）")
    return StepResult.success({
        "image_url": image_url,
        "captured_at": payload.get("captured_at"),
        "event_id": payload.get("event_id"),
        "device_id": payload.get("device_id"),
        "config": payload.get("config") or dict(_DEMO_CONFIG),
        "perception_stand_in": stand_in,
    }, valuetype="json")


@step(desc="视觉感知：图片 → 场景/事件/归一化目标坐标", requires=["receive_alarm"])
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
        return StepResult.success(p, valuetype="json")
    try:
        p = await core.perceive(a["image_url"], region=(a["config"] or {}).get("region"),
                                **pp.llm_args("perceive_image"))
    except ec.AlarmError as e:
        return StepResult.fail(e.as_text())
    except Exception as e:
        # 没预料到的一律归进码表再出去：这一路以前会把「DASHSCOPE_API_KEY 未设置」这种
        # 重跑多少次都不会好的异常交给引擎重试三遍，钱花了、错误码反而丢了。
        return StepResult.fail(ec.classify_exc(e).as_text())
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
    data = core.match(p, a["config"] or {}, a.get("captured_at"), tz=_tz())
    data["event_id"] = a.get("event_id")
    data["device_id"] = a.get("device_id")
    return StepResult.success(data, valuetype="json")


def build_flow() -> Flow:
    return (
        Flow("设备报警识别")
        .add(receive_alarm)
        .add_parallel([perceive_image, check_time_window],
                      name="AI 并行分析", desc="视觉感知与时间窗检查同时进行")
        .add(match_rules)
    )
