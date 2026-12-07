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
import os
from pathlib import Path

from common import alarm_core as core

#: H5 设置界面模拟的目录（交付物那份，双击也能离线开）。路径只有这一处定义：
#: 服务挂载它（``main.py``）、样张清单从它列出来（:func:`sample_images`）都读这里，
#: 免得出现「页面能打开但接口报找不到文件」这种两份路径各自演的情形。
#: ``app/common/alarm_sim.py`` 往上三层是仓库根，用 pathlib 写出来比套三个 dirname 好读。
_REPO_ROOT = Path(__file__).resolve().parents[2]
DEMO_DIR = str(_REPO_ROOT / "deliverables" / "AI值守-H5设置界面模拟")
#: 样张在 HTTP 上的前缀：``main.py`` 把 DEMO_DIR 挂在 ``/h5`` 下，这里必须跟它一致。
DEMO_URL_PREFIX = "/h5"
#: 「默认那一张」唯一的出处：H5 的预置画面、门户的默认样张、以及演示用的候选框，
#: 都按这张图归一化。换图只改这一格（候选框的位置在 H5 里是手工标的，换图要一并重标）。
DEFAULT_SAMPLE = "双目-门店广场.jpeg"

#: 样张文件名 → 界面上叫它什么。写名字而不是文件名，是因为文件名里有中文与日期，
#: 客户在页面上要认的是「这是双目门店那张」这种说法。
#: 只留一张是 12-04 定的（这一屏是演示用的，一张默认图 + 一个上传按钮就够，
#: 多一张就得再加选择控件，而选择控件在门户和 H5 两处都要画）；往里丢新图仍然会自动列出来。
_SAMPLE_LABELS = {
    "双目-门店广场.jpeg": "双目 · 门店广场",
}


def sample_images() -> list[dict]:
    """服务自己就能下载到的真实样张（推报警时不必等宏视的预签名地址）。

    为什么要有这一格：界面上「推一条报警」原来只有公网 URL 与本地上传两条路 —— 公网地址
    宏视还没给（预签名一小时就过期），本地上传要先传一次才能框区域，于是这一屏经常
    「参数设不齐」，看着像功能坏了。样张是同一台服务上的真图，``image_url`` 填它就能
    端到端跑通，尺寸也一并现读带过去（``image_width/height`` 是回显给前端换算像素框用的，
    让调用方自己填就会填错）。

    尺寸用 PIL 现读，不写死：写死过一次「640×720」，换图之后前端换算的框就整体偏了。
    """
    out: list[dict] = []
    assets = os.path.join(DEMO_DIR, "assets")
    if not os.path.isdir(assets):
        return out
    # 默认那一张只在这一处定：手机那一屏（H5 的 DEVICES.a）与门户「推一条报警」的默认样张
    # 必须是同一张画面 —— 圈好的框是按这张图归一化的，两处各挑一张就成了「拿 A 图的框判 B 图」
    # （11-26 走查照出来的那个洞）。清单里排在第一位的就是默认，界面直接取第一条。
    names = sorted(os.listdir(assets))
    names.sort(key=lambda n: n != DEFAULT_SAMPLE)
    for name in names:
        if not name.lower().endswith((".jpg", ".jpeg", ".png")):
            continue
        path = os.path.join(assets, name)
        width = height = None
        try:
            from PIL import Image  # 只在列清单时读一次，且失败不影响返回

            with Image.open(path) as im:
                width, height = im.size
        except Exception:
            pass
        out.append({
            "label": _SAMPLE_LABELS.get(name) or os.path.splitext(name)[0],
            "url": f"{DEMO_URL_PREFIX}/assets/{name}",
            "width": width,
            "height": height,
            "bytes": os.path.getsize(path),
            "default": name == DEFAULT_SAMPLE,
        })
    return out


# 空画面与抽象扰动两类：不新增标签，只把「没有事件」和「有扰动没事件」分开摆
_EMPTY = "empty"
_ABSTRACT = "abstract"
_ALL = "all_events"


def _target(label: str, index: int, total: int) -> dict:
    """替身用的归一化框：按目标个数分摊横坐标，任何个数都落在 0~1 内。

    这里要是写死步长，支持事件一加就会算出 x2 > 1 的框 —— 而 ``validate_perception``
    看见大于 1 的数字当成越界丢弃，剧本会静默变形。

    ``base`` 一起写进正文而不是等清洗去补：这套剧本的用途就是「正文本身就是合规输出」，
    清洗那一步（``core.perceive``）对它应当是**恒等**的；靠清洗补出来的形状，剧本和真链路
    对不上，宏视照着剧本写的下游代码会在真回包上撞缺格。
    """
    stride = 0.9 / max(total, 1)
    x1 = round(0.02 + index * stride, 4)
    x2 = round(min(x1 + stride * 0.8, 0.99), 4)
    base_cn, base_code = core.target_base_of("", label)
    return {"label": label, "base": base_cn, "base_code": base_code,
            "bbox": [x1, 0.22, x2, 0.81], "confidence": 0.92}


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

    **这一屏只管钟点，不管生效日（``days``）**：探针用的是 ``2000-01-01`` 这种假日期，
    按星期判会得出「周几都算/都不算」的无意义结论。要看生效日请用接口二推一条真时间戳，
    或看 ``/api/ai/intent`` 回包里的 ``config.days``。
    """
    wins = list(time_range) if isinstance(time_range, list) else [time_range]
    wins = [dict(w or {}) for w in wins if (w or {}).get("start") or (w or {}).get("end")]
    for w in wins:
        if bool(w.get("start")) != bool(w.get("end")):
            raise ValueError("时间段不完整："
                             f"start={w.get('start')} end={w.get('end')}，"
                             "两个都要 HH:MM（或都不给 = 全天）")
    all_day = not wins
    probes = [{"start": w["start"], "end": w["end"]} for w in wins]
    inside = outside = None
    for m in range(1440):
        # 几个窗按**任一窗内**算，判据仍是 core 那一把尺子（in_windows），
        # 本模块不自己比字符串：跨天与多窗这两种情形就不需要在这里再写一遍规则
        hit = core.in_windows(f"2000-01-01T{_fmt(m)}:00", probes) if probes else True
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
        "time_ranges": core.with_cross_day({"time_ranges": wins})["time_ranges"],
        "displayed_as": None if not all_day else {"start": "00:00", "end": "23:59"},
        "in_range": item(inside, True),
        "out_of_range": item(outside, False),
        "note": ("全天都在检测，本来就没有「时段外」；两个时间戳按摊开的 00:00~23:59 给"
                 if all_day or outside is None else ""),
    }
