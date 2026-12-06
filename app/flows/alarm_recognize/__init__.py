"""AI值守 - 设备报警识别流程（报警处理链路，文档 3.4 / 5.4）。

报警输入 -> 并行[视觉感知 | 时间窗检查] -> 规则匹配 -> 告警建议。
与 /api/ai/recognize 共用 common/alarm_core 核心。

``output`` 是对外契约：直调回执、回调体、按 event_id 查询三个出口都只发这些字段
（见 common/outward.py）。判据是纪要技术接口段约定的「事件类型、坐标、置信度、时间、
标签」加上 docx §5.4.4.2/3 的关注/勿扰命中，以及 §5.4.1 那句「最终匹配判断由宏视做」
所需的依据。

``model`` 11-18 起进契约：宏视要按条对账，而三档单价差一个数量级 —— 不知道这一帧实际
是哪一档认的，token 数就换不出钱。三档型号本来就在《识别接口档位追加说明》里发给他们了，
这一格只是把「按对照表应该跑哪一档」换成「真跑了哪一档」：换备用档、我们升级型号，
这一格跟着变，不用他们猜。

``usage_outward`` 是另一个开关：这一条流程的结果出口额外带一格 ``usage``（这一次任务真
烧掉的 token 四格，取自 ``flow_tasks.usage_*``）。按条结算的口才需要它，所以由流程自己声明，
不在通用的回调体上默认打开。
"""
from .steps import build_flow

FLOW_META = {
    "name": "AI值守-设备报警识别",
    "description": "报警图片URL → 并行[视觉感知+时间窗] → 规则匹配 → 告警建议",
    "input": "text",
    "input_hint": "贴上报警识别的 JSON 报文（image_url / event_id / config…）…",
    "api": "POST /api/ai/recognize",
    "usage_outward": True,
    "output": {
        "node": "match_rules",
        # 出口文本清洗（见 common/outward._sent）：这条链没有去标识保险箱，模型抄进来的
        # [[…]] 占位符还原不了，只能发出去之前去掉。PIA 那两条流程带同样的形状但**是合法的**，
        # 所以这个开关按流程声明，不做全局默认。
        "clean_placeholders": True,
        "fields": [
            "event_id", "device_id", "captured_at",
            "scene", "has_valuable_target", "detected_events",
            "focus_hit", "mute_hit", "targets",
            # 区域那三格只在请求带了 config.regions 时出现（出口按「没有这键就跳过」处理，
            # 没带区域的调用方读到的字段集合一格不变）。判据与三态口径见 alarm_core.match。
            "events_in_region", "events_outside_region", "region_check",
            # 同理，只在请求带了 config.watch_objects 时出现：按客户自己写的说法回目标框。
            "watch_targets",
            # 同理，只在模型给了「这个事件属于哪一层」的标注时出现（11-30 宏视那条
            # 「标准标签与模型自拟标签要从字段上分开」）：两份加起来就是 detected_events。
            "standard_events", "custom_events",
            # 同理，只在真打了模型、我方从图头量到尺寸时出现：[宽, 高]。
            # 11-30 起 ``image_width`` / ``image_height`` 就是这一格的两个数拆开摆（不再是入参）。
            "measured_size",
            "summary", "rationale", "business_reason",
            # 同理，只在「这一屏不是中文系」时出现（12-03 统一方向）：这一屏读的那一版判定依据。
            # 主格 ``business_reason`` 恒中文底稿，与 options / options_display 同一个方向。
            "business_reason_display",
            "time_in_range", "suggest_alarm",
            # 「哪几天生效」那一刀的两格：只在 config 真配了 days 时出现（没配的老形状不变）。
            # 与 time_in_range 分开给，是为了让宏视排障时能分清「钟点对、日子不对」。
            "days_in_range", "days_configured",
            "image_width", "image_height",
            "model", "display",
        ],
    },
}

__all__ = ["build_flow", "FLOW_META"]
