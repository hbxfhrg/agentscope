# -*- coding: utf-8 -*-
"""话术示例表 + 一次独立的重写调用。

为什么单独一张表（12-11 他这句：「我倾向单独一张表，改话术不该动抽取正文」）：
抽取那一格的正文钉着基线号，改一个字就要重钉、要重跑漂移对比；而"这句话怎么说"是天天要调的。
所以这里只放**示例**，一次独立的小模型调用拿它去重写屏上那一句 —— 抽取正文一字不动。

一次调用办三件事（返回 JSON）：
1. ``say``：这一屏该说的那一句。**每类给两到三条句式不同的样例**，并写明别沿用样例的句式
   （12-11 他这句：「现规则推荐是不是走的代码，每次都是这么一句」——实测确实是模型写的，
   但三遍下来骨架一模一样，根因是我每类只给了一句整样例，它照着仿）；
2. ``risk``：这一屏该挂哪几族风险话（值域 = ``MISREAD_WORDS`` 的键，表外的丢掉）；
3. ``watch``：列出的每条写法**靠画面里哪个基础物体认出来**（值域 = ``TARGET_BASE`` 那八类）。
   答不出类别的，说明这条在识别侧落不了地 —— 调用方据此把它从候选里摘掉，不摆给客户点
   （12-11 他这句：「关键是你推荐的那个词，在识别的时候能否被识别到」）。

闸门（任何一条不过就回退现成那句，屏上永远有字）：
- 不许出现承诺词（保证 / 一定 / 准确识别…），也不许说这一屏点完就生效或已保存；
- 这一屏没有可点候选时，不许写「下面几条」这类指空处；
- 句子里用「」引起来的名字，必须是这一屏真有的（现值、候选、客户原话里的词、真有的按钮）
  —— 防它自己编一条。
  **原先那条"必须念到要存的写法"撤了**：那是我自加的，你没提过，而它正是把模型钉在样例句式上的原因。

开关：``ALARM_SAY_LLM``（默认关）。关着时这一层完全不参与，回包形状与今天逐字节相同。
"""
from __future__ import annotations

import json
import os
import re
import time
import zlib

from common import alarm_core as core

#: 这一层的等待上限（秒）：超了就回退现成那句 —— 改文案不值让客户多等
SAY_TIMEOUT = 6

#: 每类两到三条**句式不同**的样例：写的是"要说什么 + 可以怎么说"，不是模板
#: 每类两到三条**句式不同**的样例：写的是"要说什么 + 可以怎么说"，不是模板。
#: 12-11 刀三把这几类的句式按《AI值守-测试用例.xlsx · DEV测试记录》「话术要点」那一列重写过一遍 ——
#: 那些句子是宏视测试同学人工定稿的，共同点是我们以前只写了前半截：**给完能设的那条就停了，
#: 少一句「可以吗？」**。他们那句是「建议用：区域里没有牛就提醒，可以吗？如果可以的话，我来进行设置。」
#: 末屏那一类不带这一问（按 12-11 口径：最后一屏只给结果）。
EXAMPLES = {
    "confirm_filled": [
        "这一格里已经有要存的写法了，别再问「没听出您想盯什么」。要说清三件事：先按哪一条设、"
        "还能换成哪几条（有几种就说几种）、不改的话下一步做什么。口气照宏视那种：**给完那条要问一句**。",
        "样例甲：先按「{value}」给您设上，可以吗？想换个叫法的话，旁边还有「{alt}」，点一下我就换过去。",
        "样例乙：您说的这个，画面里能认出来的是「{value}」。建议就按这一条设 —— 可以的话我来进行设置；"
        "想换旁边那几个叫法也行。",
        "样例丙：这条按「{value}」设。觉得不合适就点旁边换一条（比如「{alt}」），或者直接说一句要改哪里；"
        "不改就点「确定」。",
    ],
    "ask_time": [
        "这一格里只有默认值（全天），要问的是时段。说清：要不要限定几点到几点、给一个能照着说的样子、"
        "不限定就按全天算，末尾问一句要不要这样。",
        "样例甲：这条要不要只管某几个小时？比如「晚上10点到早上8点」这样说一句就行；"
        "不限定的话就按全天算，可以吗？",
        "样例乙：时间这一格现在是全天都算。要收窄的话说个起止钟点给我，比如「早上6点到9点」；"
        "就按全天也行，回一句「全天」就好。",
    ],
    "final_edit_row": [
        "这是最后一屏，只复述结果 + 给「改哪儿」几条，不再多问一句。领起那句说的是："
        "哪儿不对可以点下面这几条，或者直接说一句要改哪里。",
        "样例甲：以上就是这条规则。哪一处不对，点下面一条或直接说一句要改哪里；"
        "没问题的话点「保存设置」就存上。",
        "样例乙：都定好了。要再动哪儿，点下面那几条挑一处；不改就点「保存设置」，这条就生效了。",
    ],
}

#: 甲方给的那八类基础物体（``TARGET_BASE`` 的键）。这一份**当示例交给模型**：
#: 什么算"画面里认得出"不由代码猜，也不由我另立一套词表判 —— 它自己按这八类去对画面里的东西。
#: 后面那串常见说法只是提示"客户的哪些词归到哪一类"，不是判定表（判据见 polish 的 system 与 watch）。
WATCH_BASES = tuple(core.TARGET_BASE.keys())
_BASE_HINTS = {
    "人": ("人员", "儿童", "小孩", "孩子", "老人", "男人", "女人", "学生", "快递员", "外卖员"),
    "车": ("车辆", "电动车", "电瓶车", "货车", "叉车", "轿车", "摩托车", "自行车"),
    "宠": ("宠物", "狗", "猫"),
    "包裹": ("包裹", "快递", "纸箱", "货物", "行李"),
    "车牌": ("车牌", "牌照"),
    "火焰": ("火", "明火", "火焰", "火苗", "着火"),
    "烟雾": ("烟", "烟雾", "冒烟", "浓烟"),
    "无": ("偷懒", "可疑", "困人", "很热闹", "家里人"),
}

#: 起手角度轮换（12-11 实测照出来的）：每类给了三条不同句式的样例，模型仍**固定挑同一条**——
#: 两屏（对象不同）都写成「画面里能认出来的叫法是「…」」开头。他这句：「我发现你现规则推荐
#: 是不是走的代码，每次都是这么一句。」光靠"别抄句式"那句压不住，得把**起手角度**当场指定死。
#: 按"这一屏要存的那条写法"取模轮换：同一个值反复问仍稳（不会每次换一种说法），
#: 不同对象自动换起手 —— 客户连着设三条规则看见的是三种句子。
_LEADS = {
    "confirm_filled": (
        "先说结论（这条按哪一句设上）",
        "先说还能换成哪几条（可点的那几个摆在前面）",
        "先问一句要不要换个说法（结论放在后半句）"),
    "ask_time": (
        "先问要不要限定钟点",
        "先说这一格现在算全天",
        "先给一个能照着说的样子（例：晚上10点到早上8点）"),
    "final_edit_row": (
        "先复述这条规则定成什么了",
        "先说哪儿不对可以点哪一条",
        "先给「保存设置」那颗按钮的动作"),
}
#: 越界回退：这类句子是**机器在解释自己**，不是界面在跟人说话（12-11 实测放行过一句
#: 「是我方根据语境归纳的写法，并非直接引用你的原话。请确认是否按此含义记录？」）
_BANNED_TONE = ("我方", "贵方", "并非直接引用", "请确认是否", "按此含义记录", "归纳的写法",
                "根据您的输入", "可继续下一步", "系统提示")
#: 越界就回退。两类：不许把「可能看不准」说成承诺；也不许说这一屏点完就生效或已保存 ——
#: 保存是末屏那颗手工的（12-11 实测重写出来过「直接点「确定」即可生效」）
_PROMISE_WORDS = ("保证", "一定能", "绝对不会", "准确识别", "不会有误", "百分百", "肯定",
                  "即可生效", "就生效", "已生效", "立即生效", "自动保存", "已保存", "自动启用")
#: 没有可点候选时不许引用它们（写了「下面几条」而下面空着，客户要往下找一圈）
_POINT_WORDS = ("下面", "点一条", "这几条", "旁边那条", "另一种叫法", "换个叫法")
_QUOTED = re.compile(r"[「『]([^」』]{1,20})[」』]")
#: 引号里像"一条写法名"的判据：不在这一屏的清单内、长度 ≥3、又不像钟点说法 —— 才算编造。
#: 「明火」「早上」这类两字解释词、以及「晚上10点到早上8点」这种照着说的钟点，都放过；
#: 不能为了句式干净把识别性说明一起回退掉（12-11 他这句：「图像大模型能识别是第一位，
#: 其他的规则都得让路」）
_TIMEISH = re.compile(r"[0-9０-９:：]|点|分|秒")


def wanted(tenant_id: str | None = None) -> bool:
    """这一家开没开话术重写（默认关；关着时一次调用都不打）。"""
    if os.environ.get("ALARM_SAY_LLM_OFF") == "1":
        return False
    try:
        from common import settings
        return bool(settings.get_bool("ALARM_SAY_LLM", tenant_id))
    except Exception:      # noqa: BLE001  设置层没起来（单测里常见）→ 按默认关走
        return False


def _facts_text(facts: dict) -> str:
    opts = [str(x) for x in (facts.get("options") or []) if x]
    return "\n".join([
        "客户那句原话：%s" % (facts.get("said") or "（无）"),
        "这一屏要存的值：%s" % (facts.get("value") or "（还没定）"),
        "这个值是客户自己说的吗：%s" % ("是" if facts.get("spoken") else "不是，是我方起的写法"),
        "这一屏下面真有的可点项：%s" % ("、".join(opts) if opts else "（没有）"),
        "这一屏真有的按钮：%s" % ("、".join(facts.get("buttons") or []) or "（没有）"),
    ])


def _allowed_names(facts: dict) -> set:
    """这一屏"真有的名字"：现值 + 候选 + 客户原话里出现过的词。"""
    names = {str(facts.get("value") or "")}
    names |= {str(x) for x in (facts.get("options") or [])}
    names |= {w for w in re.split(r"[，,。;；、\s]+", str(facts.get("said") or "")) if len(w) >= 2}
    return {n for n in names if n}


def _ok(text: str, facts: dict) -> bool:
    if not text or len(text) > 160:
        return False
    if any(w in text for w in _PROMISE_WORDS) or any(w in text for w in _BANNED_TONE):
        return False
    if not (facts.get("options") or []) and any(w in text for w in _POINT_WORDS):
        return False
    allowed = _allowed_names(facts) | {str(b) for b in (facts.get("buttons") or [])}
    for one in _QUOTED.findall(text):
        # 只有"看起来像一条事件写法"的引号词才要求是这一屏真有的名字；
        # 「明火」「早上」这类解释性用词放过 —— 它们不是一条可存的写法
        # 「被拿走」这类是**客户原话里的片段**，不等于分词后的整词 —— 只按集合全等判会把它当编造，
        # 于是把最需要这句的屏整个回退掉（12-11 刀三接线时照出来的）
        if (one not in allowed and one not in str(facts.get("said") or "")
                and len(one) >= 3 and not _TIMEISH.search(one)):
            return False
    return True


def _lead_for(kind: str, value: str) -> str:
    """这一屏该从哪个角度开口。

    按"要存的那条写法"取模，不按进程随机：同一个值反复问还是同一句（不能漂），
    不同对象自动换开头。混子用 `crc32` 不用 `hash()`（后者每进程随机化，重启一次换一套说法），
    也不用 `sum(ord)`（中文码位 mod 3 偏得厉害，实测 15 个写法里 9 个撞同一档）。
    """
    leads = _LEADS.get(kind) or ()
    if not leads:
        return ""
    return leads[zlib.crc32(str(value or "").encode("utf-8")) % len(leads)]


async def polish(kind: str, facts: dict, fallback: str, lang: str = "cn",
                 tenant_id: str | None = None) -> tuple[str, list | None, dict | None]:
    """按样例口气重写那一句，并让它判该挂哪几族风险话、每条写法靠什么认出来。

    返回 ``(那一句, 族键名单或 None, 写法→类别 或 None)``：``None`` = 这一层没参与
    （开关关着、外语屏、调用或闸门没过），调用方照自己的老判据走。
    """
    samples = EXAMPLES.get(kind)
    # base_lang 回的是 "zh"/"en"（不是 "cn"）：写错这一格的话，中文屏永远不参与、还看不出为什么
    if not samples or core.base_lang(core.lang_of(lang)) != "zh" or not wanted(tenant_id):
        return fallback, None, None
    # 这一格没有值可念时不参与重写：12-11 台上实测，勿扰屏没值，模型就自己抓事件名写
    # 「推荐按「猫出现、狗出现」给您设上」—— 既不是要存的那条写法，也不是这一屏的事
    if kind == "confirm_filled" and not str(facts.get("value") or "").strip():
        return fallback, None, None
    from common import llm_client
    system = (
        "你在给一个中文告警设置界面重写提示语。只改说法，不改事实："
        "下面「这一屏」那几行是唯一依据，没写在那里的东西一律不许提（没有可点项就不许说「下面几条」）；"
        "不许出现保证、一定、准确识别这类承诺；也不许说这一屏点完就生效或已保存——保存是最后一屏另一颗按钮。"
        "口吻照样例学，**别照抄样例的句式**，按这一屏的实际情形组织：可点项有几种就说几种，"
        "值是客户自己说的就照他的话说，是我方起的写法就说是画面里能认出来的那种叫法。"
        "给客户看的那一句里不许出现「我方」「并非直接引用」「请确认是否」这类书面或内部说法"
        "——那是我们在解释自己，不是界面在跟人说话。"
        "另外回答两件事：这一屏该挂哪几族风险提示（只能从给定族键里挑，没有就给空表）；"
        "以及列出的每条写法靠画面里哪个基础物体认出来。识别侧能认的就是甲方给的这八类："
        "人、车、宠、包裹、车牌、火焰、烟雾、无 —— "
        "**按这八类去对，画面里落不到任何一类的写法就填「无」**"
        "（例如「员工偷懒」「看起来很可疑」：单张画面里没有这个物体，填「无」）。"
        '只回 JSON：{"say": "…", "risk": ["…"], "watch": [{"label": "…", "base": "…"}]}')
    keys = "、".join(sorted(core.MISREAD_WORDS.keys()))
    bases = "、".join(WATCH_BASES)
    hints = "；".join("%s：%s" % (b, "、".join(w[:5])) for b, w in _BASE_HINTS.items())
    labels = "、".join([x for x in [str(facts.get("value") or "")] +
                       [str(o) for o in (facts.get("options") or [])] if x])
    leads = _LEADS.get(kind) or ()
    lead = _lead_for(kind, str(facts.get("value") or "")) if leads else ""
    user = ("这一类的要求与样例（句式各不相同，照风格自己组织，别抄句子）：\n" +
            "\n".join(samples) + "\n\n" + _facts_text(facts) +
            ("\n这一句**必须**从这种角度开口（上一屏已经换过别的角度了，别再统一用"
             "「画面里能认出来的叫法是…」那种起手）：%s" % lead if lead else "") +
            "\n\n可以挂的风险族键（只能从这些里挑）：%s" % keys +
            "\n可以填的物体类别（只能从这些里挑，「无」= 画面里没有对应物体）：%s" % bases +
            "\n各类常见的说法举例（只是帮你归类，不是判定表）：%s" % hints +
            "\n要判主体的写法：%s" % (labels or "（无）"))
    try:
        from flows.alarm_config import prompt_parts as pp
        args = pp.llm_args("understand")
    except Exception:      # noqa: BLE001  拿不到档位就按小模型 + 明确关思考走，不许掉回大模型
        args = {}
    t0 = time.time()
    try:
        raw = await llm_client.chat_completion(
            system, user, temperature=0.7,
            model=args.get("model") or None,
            # **恒关思考**：这一层只是把句子说顺，不跟 ALARM_LLM_THINKING 走
            enable_thinking=False,
            timeout=SAY_TIMEOUT)
    except Exception:      # noqa: BLE001  网关不通或超时都用现成那句，不许把这一屏拖坏
        print("[话术] 重写未完成（%.1fs，上限 %ds）→ 用现成那句" % (
            time.time() - t0, SAY_TIMEOUT))
        return fallback, None, None
    print("[话术] 重写 %.1fs 模型=%s" % (time.time() - t0, args.get("model") or "默认"))
    body = str(raw or "").strip()
    if body.startswith("```"):
        body = body.strip("`").lstrip("json").strip()
    try:
        data = json.loads(body)
    except Exception:      # noqa: BLE001
        return fallback, None, None
    say = str((data or {}).get("say") or "").strip()
    risk = [str(x or "").strip() for x in ((data or {}).get("risk") or [])
            if str(x or "").strip() in core.MISREAD_WORDS]
    allowed_base = set(core.TARGET_BASE.keys())
    watch = {}
    for one in ((data or {}).get("watch") or []):
        if not isinstance(one, dict):
            continue
        lab = str(one.get("label") or "").strip()
        base = str(one.get("base") or "").strip()
        if lab and base in allowed_base:
            watch[lab] = base
    return (say if _ok(say, facts) else fallback), risk, (watch or None)
