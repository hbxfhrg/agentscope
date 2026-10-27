"""AI值守 - 设备报警识别流程步骤（与 /api/ai/recognize 共用 alarm_core）。

输入约定（text 字段）：直接粘贴报警图片 URL，或 JSON：
    {"image_url": "...", "captured_at": "...", "event_id": "...",
     "config": {"focus_events": [...], "mute_events": [...],
                "time_range": {"start","end"}, "region": "..."}}
只给 URL 时使用内置演示配置。
"""
import json

from flows.engine import Flow, StepResult, step

from common import alarm_core as core

_DEMO_CONFIG = {
    "focus_events": ["人员进入", "宠物出现"],
    "mute_events": ["车辆出现"],
}


@step(desc="接收报警事件：解析图片URL / 拍摄时间 / 用户配置")
async def receive_alarm(ctx: dict) -> StepResult:
    raw = (ctx.get("text") or "").strip()
    if not raw:
        return StepResult.fail("缺少报警输入（text：图片URL 或 JSON）")
    payload = {}
    if raw.startswith("{"):
        try:
            payload = json.loads(raw)
        except Exception:
            return StepResult.fail("JSON 输入解析失败，请检查格式")
    image_url = payload.get("image_url") or (raw if raw.startswith("http") else "")
    if not image_url:
        return StepResult.fail("缺少报警图片 URL")
    return StepResult.success({
        "image_url": image_url,
        "captured_at": payload.get("captured_at"),
        "event_id": payload.get("event_id"),
        "device_id": payload.get("device_id"),
        "config": payload.get("config") or dict(_DEMO_CONFIG),
    }, valuetype="json")


@step(desc="视觉感知：图片 → 场景/事件/归一化目标坐标", requires=["receive_alarm"])
async def perceive_image(ctx: dict) -> StepResult:
    a = ctx["receive_alarm"]
    try:
        p = await core.perceive(a["image_url"], region=(a["config"] or {}).get("region"))
    except RuntimeError as e:
        return StepResult.fail(str(e))
    return StepResult.success(p, valuetype="json")


@step(desc="时间窗检查：拍摄时间是否在用户配置的检测时段内", requires=["receive_alarm"])
async def check_time_window(ctx: dict) -> StepResult:
    a = ctx["receive_alarm"]
    tr = (a["config"] or {}).get("time_range")
    return StepResult.success(
        {"time_in_range": core.in_time_range(a.get("captured_at"), tr)},
        valuetype="json",
    )


@step(desc="规则匹配：关注/勿扰命中 + 告警建议（最终推送由宏视规则引擎判定）",
      requires=["perceive_image", "check_time_window"])
async def match_rules(ctx: dict) -> StepResult:
    a, p = ctx["receive_alarm"], ctx["perceive_image"]
    data = core.match(p, a["config"] or {}, a.get("captured_at"))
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
