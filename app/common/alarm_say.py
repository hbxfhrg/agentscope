# -*- coding: utf-8 -*-
"""话术示例表 + 一次独立的重写调用。

为什么单独一张表（12-11 他这句：「我倾向单独一张表，改话术不该动抽取正文」）：
抽取那一格的正文钉着基线号，改一个字就要重钉、要重跑漂移对比；而"这句话怎么说"是天天要调的。
所以这里只放**示例**，一次独立的小模型调用拿它去重写屏上那一句 —— 抽取正文一字不动。

三件事一次调用办完（返回 JSON）：
1. ``say``：这一屏该说的那一句，学示例的口气，不搬示例的字；
2. ``risk``：这一屏该挂哪几族风险话（值域 = ``MISREAD_WORDS`` 的键）—— 判语义交给模型，
   表外的键一律丢掉，不让它自己编一族出来（12-11 他这句：「不是啥都硬套吧」）；
3. 说完之后由代码校三道闸，任何一条不过就回退现成那句：**屏上永远有字，也不会比现在更差**。

开关：``ALARM_SAY_LLM``（默认关）。关着时这一层完全不参与，回包形状与今天逐字节相同。
"""
from __future__ import annotations

import json
import os
import time

from common import alarm_core as core

#: 这一层的等待上限（秒）：超了就回退现成那句 —— 改文案不值让客户多等
SAY_TIMEOUT = 6

#: 每类一句示例（我方写的口语，不是模板）。要改口气就改这里，不用碰抽取正文。
EXAMPLES = {
    "confirm_filled": (
        "这一格里已经有要存的写法了，别再问「没听出您想盯什么」。要说的是：先说推荐按哪条设，"
        "再交代下面还有更接近他那句话的说法可以点，最后一句告诉他不改就直接点、不用重说整句。"
        "示例：这条规则我推荐按「儿童在书桌前」给您设上，下面还有几条更接近您那句话的说法，"
        "点一条就换成那条；不改就点「确定」，不用重说整句。"),
    "ask_time": (
        "这一格里只有一个默认值（全天），要问的是时段。要说的是：这句要不要限定几点到几点，"
        "给一个能照着说的样子，并告诉他不限定就全天。"
        "示例：这条规则要限定在几点到几点吗？您说一下时间段就行，比如「晚上10点到早上8点」；"
        "不想限定就说「全天」，那全天都算。"),
    "final_edit_row": (
        "这是最后那一屏，只复述结果 + 给「改哪儿」几条。领起那一句要说的是：哪儿不对可以直接点"
        "下面这几条，或者说一句要改哪里。"
        "示例：如果这不是您要的，点下面几条或直接说一句要改哪里；是要的，点「保存设置」就存上。"),
}

#: 越界就回退：风险话只能说「可能看不准」，不能变成承诺
#: 越界就回退。两类：不许把「可能看不准」说成承诺；也不许说这一屏点完就生效/保存了 ——
#: 保存是末屏那颗手工的（12-11 实测重写出来过「直接点「确定」即可生效」）
_PROMISE_WORDS = ("保证", "一定能", "绝对不会", "准确识别", "不会有误", "百分百", "肯定",
                  "即可生效", "就生效", "已生效", "立即生效", "自动保存", "已保存", "自动启用")
#: 没有可点候选时不许引用它们（写了「下面几条」而下面空着，客户要往下找一圈）
_POINT_WORDS = ("下面", "点一条", "这几条", "旁边那条")


#: 临时对照闸：`ALARM_SAY_LLM_OFF=1` 时这一层强制不参与，用来把"慢是不是这层加的"
#: 一次问清楚（12-11 他这句：「前面不慢呀，后面就突然这样了」）。定完就删。
def wanted(tenant_id: str | None = None) -> bool:
    if os.environ.get("ALARM_SAY_LLM_OFF") == "1":
        return False
    try:
        from common import settings
        return bool(settings.get_bool("ALARM_SAY_LLM", tenant_id))
    except Exception:      # noqa: BLE001  设置层没起来（单测里常见）→ 按默认关走
        return False


def _facts_text(facts: dict) -> str:
    lines = [f"客户那句原话：{facts.get('said') or '（无）'}",
             f"这一屏要存的值：{facts.get('value') or '（还没定）'}",
             "这一屏下面真有的可点项：" + ("、".join(facts.get("options") or []) or "（没有）"),
             "这一屏真有的按钮：" + ("、".join(facts.get("buttons") or []) or "（没有）")]
    return "\n".join(lines)


def _ok(text: str, facts: dict) -> bool:
    """三道闸（判据见模块开头第 3 条）。"""
    if not text or len(text) > 160:
        return False
    if any(w in text for w in _PROMISE_WORDS):
        return False
    value = str(facts.get("value") or "")
    if value and value not in text:
        return False
    if not (facts.get("options") or []) and any(w in text for w in _POINT_WORDS):
        return False
    return True


async def polish(kind: str, facts: dict, fallback: str, lang: str = "cn",
                 tenant_id: str | None = None) -> tuple[str, list | None]:
    """按示例口气重写那一句，并让它判该挂哪几族风险话。

    返回 ``(那一句, 族键名单或 None)``：``None`` = 这一层没参与（开关关着、外语屏、调用或
    校验没过），调用方照自己的老判据走；给了名单就以它为准。
    """
    example = EXAMPLES.get(kind)
    # base_lang 回的是 "zh"/"en"（不是 "cn"）：写错这一格的话，中文屏永远不参与、还看不出为什么
    if not example or core.base_lang(core.lang_of(lang)) != "zh" or not wanted(tenant_id):
        return fallback, None
    # 这一屏没有"当前值"可念时不参与重写：12-11 台上实测，勿扰那一屏没有值，模型就自己
    # 抓了事件名写「推荐按「仓库有烟」给您设上」——既不是要存的那条写法，也不是这一屏的事
    if kind == "confirm_filled" and not str(facts.get("value") or "").strip():
        return fallback, None
    from common import llm_client
    system = ("你在给一个中文告警设置界面重写提示语。只改说法，不改事实："
              "上面给的「这一屏」信息是唯一依据，没写在那里的东西一律不许提（不能凭空说"
              "「下面几条」如果下面没有）；不许出现保证、一定、准确识别这类承诺；"
              "口吻照着示例学，别照抄示例的字。另外从给定的族键里挑出这一屏该挂的风险话，"
              "没有就给空表。只回 JSON：{\"say\": \"…\", \"risk\": [\"…\"]}")
    keys = "、".join(sorted(core.MISREAD_WORDS.keys()))
    user = (f"这一类要说的话的示例与要求：\n{example}\n\n{_facts_text(facts)}\n\n"
            f"可以挂的风险族键（只能从这些里挑）：{keys}")
    # 档位必须跟配置链路那一格**同一份**：不传 model 就掉到 `default_model()`，
    # 那是给人当兜底的大模型，一句话多花 20-30 秒（12-11 他这句：「前面不慢呀，
    # 后面就突然这样了」——量出来关掉这层 6.9 秒、开着 36 秒）
    try:
        from flows.alarm_config import prompt_parts as pp
        args = pp.llm_args("understand")
    except Exception:      # noqa: BLE001  拿不到档位就按小模型 + 明确关思考走，不许掉回大模型
        args = {}
    t0 = time.time()
    try:
        raw = await llm_client.chat_completion(
            system, user, temperature=0.4,
            model=args.get("model") or None,
            # **恒关思考**：这一层只是把句子说顺，不需要推理，也不跟着 `ALARM_LLM_THINKING`
            # 走 —— 那一格是给抽取那一步开的，跟着走等于把文案的延迟绑到最贵的那一档
            enable_thinking=False,
            # 硬超时：这一层只是把句子说顺，慢就回退现成那句。12-11 实测它掉到 30 秒以上，
            # 客户看到的是"发一句等半分钟" —— 文案不值这个等待
            timeout=SAY_TIMEOUT)
    except Exception:      # noqa: BLE001  网关不通或超时都用现成那句，不许把这一屏拖坏
        print("[话术] 重写未完成（%.1fs，上限 %ds）→ 用现成那句" % (
            time.time() - t0, SAY_TIMEOUT))
        return fallback, None
    print("[话术] 重写 %.1fs 模型=%s" % (time.time() - t0, args.get("model") or "默认"))
    body = str(raw or "").strip()
    if body.startswith("```"):
        body = body.strip("`").lstrip("json").strip()
    try:
        data = json.loads(body)
    except Exception:      # noqa: BLE001
        return fallback, None
    say = str((data or {}).get("say") or "").strip()
    risk = [str(x or "").strip() for x in ((data or {}).get("risk") or [])
            if str(x or "").strip() in core.MISREAD_WORDS]
    return (say if _ok(say, facts) else fallback), risk
