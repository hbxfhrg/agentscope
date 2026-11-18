"""AI 值守「模拟实际操作」的替身剧本（全部内容从 alarm_core 的清单现算）。

页面要能推一条报警，但公网真图还没给、每次真打视觉模型又是真钱。这里的替身就是
一份「感知结果形状的 JSON」：流程的 perceive_image 步骤拿到它会跳过模型、只走同
一把清洗尺子（core.validate_perception），规则匹配、时间窗、告警建议与实图路径
逐字节同源。

为什么在公共层而不是前端：剧本清单 = SUPPORTED_EVENTS / SUPPORTED_SCENES /
ABSTRACT_MUTE_KEYWORDS 的函数。前端抄一份标签名，加一个支持事件就会两边不一致 ——
和之前「扇出由 dimensions.py 现算」是同一条规矩。
"""
from datetime import datetime

from common import alarm_core as core

# 空画面与抽象扰动两类：不新增标签，只把「没有事件」和「有扰动没事件」分开摆
_EMPTY = "empty"
_ABSTRACT = "abstract"
_ALL = "all_events"


def _target(label: str, index: int, total: int) -> dict:
    """替身用的归一化框：按目标个数分摊横坐标，任何个数都落在 0~1 内。

    这里要是写死步长，支持事件一加就会算出 x2 > 1 的框 —— 而 ``validate_perception``
    看见大于 1 的数字当成 Qwen-VL 的 0~1000 相对坐标去除，剧本会静默变形。
    """
    stride = 0.9 / max(total, 1)
    x1 = round(0.02 + index * stride, 4)
    x2 = round(min(x1 + stride * 0.8, 0.99), 4)
    return {"label": label, "bbox": [x1, 0.22, x2, 0.81], "confidence": 0.92}


def _body(events: list[str], scene: str, summary: str, *, valuable: bool = True,
          rationale: str = "") -> dict:
    return {
        "scene": scene,
        "has_valuable_target": valuable,
        "detected_events": list(events),
        "targets": [_target(e, i, len(events)) for i, e in enumerate(events)],
        "summary": summary,
        "rationale": rationale or (f"替身剧本：按约定给出 {events}" if events
                                   else "替身剧本：画面内无可确认目标"),
    }


def scripts(scene: str | None = None) -> list[dict]:
    """可推的剧本卡：每个支持事件一张，另加空画面 / 抽象扰动 / 全事件三张。

    ``perception`` 已经是能直接提交的形状（scene 用调用方给的那一个），前端只搬运、
    不拼装，也就没有第二份「什么样的感知结果算人员进入」的事实。
    """
    scenes, events = core.supported_scenes(), core.supported_events()
    sc = scene if scene in scenes else scenes[0]
    out = []
    for ev in events:
        out.append({
            "key": f"event:{ev}", "label": ev, "kind": "事件",
            "hint": f"只识别到「{ev}」：配成关注该报警、配成勿扰则压掉",
            "perception": _body([ev], sc, f"画面中识别到「{ev}」。"),
        })
    out.append({
        "key": _EMPTY, "label": "空画面", "kind": "边界",
        "hint": "什么目标都没有：应走「无有价值目标」兜底，不建议告警",
        "perception": _body([], sc, "画面空旷，未识别到人员、车辆、宠物或包裹。",
                            valuable=False),
    })
    out.append({
        "key": _ABSTRACT, "label": "起雾/反光扰动", "kind": "边界",
        "hint": f"画面被扰动但无可确认目标：走「无有价值目标」兜底压掉告警，"
                f"与有没有把「{'、'.join(core.ABSTRACT_MUTE_KEYWORDS[:2])}」写进勿扰无关",
        "perception": _body([], sc,
                            f"画面出现{'、'.join(core.ABSTRACT_MUTE_KEYWORDS[:2])}类扰动，"
                            "无法确认目标。", valuable=False),
    })
    out.append({
        "key": _ALL, "label": f"同时出现（{len(events)} 个事件）",
        "kind": "组合",
        "hint": "关注与勿扰同时命中：两类命中都如实带出，谁优先由宏视规则引擎判",
        "perception": _body(list(events), sc,
                            f"画面同时出现「{'、'.join(events)}」。"),
    })
    return out


def script_keys() -> list[str]:
    return [s["key"] for s in scripts()]


def perception_for(key: str, scene: str | None = None) -> dict:
    """剧本 → 一份合法替身感知结果；未知剧本当场报错，不做静默兜底。"""
    for s in scripts(scene):
        if s["key"] == key:
            # 再走一遍真实路径的清洗尺子：清单以后收紧，替身也跟着收紧
            return core.validate_perception(dict(s["perception"]))
    raise ValueError(f"未知剧本「{key}」，可选：{'、'.join(script_keys())}")


def _fmt(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def times_for(time_range: dict | None) -> dict:
    """按配置的时间段给出「时段内 / 时段外」两个可点的时间戳。

    逐个分钟试、用 core.in_time_range 判定，而不是自己算中点：跨天时段（22:00~08:00）
    和全天这两种情形就不需要在前端或本模块里再写一遍规则。

    没配时间段就是全天。这时不硬造一个「时段外」，而是把摊开的那一整窗写在
    ``displayed_as`` 里 —— 界面若把回参原样印成「22:00~08:00」，用户会以为自己的配置
    被改了；把「你给的」和「按什么算的」分两格，才看得出是兜底而不是覆盖。
    """
    tr = dict(time_range or {})
    start, end = tr.get("start"), tr.get("end")
    all_day = not start and not end
    if bool(start) != bool(end):
        raise ValueError("时间段不完整："
                         f"start={start} end={end}，两个都要 HH:MM（或都不给 = 全天）")
    probe = {"start": start or "00:00", "end": end or "23:59"}
    inside = outside = None
    for m in range(1440):
        hit = core.in_time_range(f"2000-01-01T{_fmt(m)}:00", probe)
        if hit and inside is None:
            inside = m
        elif hit is False and outside is None:
            outside = m
        if inside is not None and outside is not None:
            break
    today = datetime.now().strftime("%Y-%m-%d")

    def item(minutes, flag):
        if minutes is None:
            return None
        clock = _fmt(minutes)
        return {"time": clock, "captured_at": f"{today}T{clock}:00",
                "time_in_range": flag}

    return {
        # cross_day 走 core 那一处派生，本模块不自己比字符串：界面拿它显示跨天，
        # 与 /api/ai/intent 返回里的同一格必须是同一个算法。
        "time_range": core.with_cross_day(
            {"time_range": {"start": start, "end": end}})["time_range"] if not all_day else None,
        "displayed_as": None if not all_day else {"start": "00:00", "end": "23:59"},
        "in_range": item(inside, True),
        "out_of_range": item(outside, False),
        "note": ("全天都在检测，本来就没有「时段外」；两个时间戳按摊开的 00:00~23:59 给"
                 if all_day or outside is None else ""),
    }
