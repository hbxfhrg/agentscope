"""AI值守 —— 自然语言配置告警流程步骤（与 /api/ai/intent 共用 alarm_core）。

四步：意图理解 → 歧义澄清（事件/场景/区域，文档 3.3.2.2 C 类）→ 时间澄清 → 确认保存。
两处澄清都是 FlowSuspend 挂起等回答：看板「确认」(approve) 对时间那一问答"全天"，
API 调用可传任意回答文本（decision 参数）。歧义那一问的候选直接来自设置中心的清单和
场景推荐表，点选不花模型钱。
"""
import re

from flows.engine import Flow, FlowSuspend, StepResult, step

from common import alarm_core as core
from common import alarm_prompts as ap
from common import error_codes as ec
from common.result import billed

# 档位按节点取：这里配的档只影响流程跑这一步的那一次调用。同一个抽取函数也被
# 同步接口 /api/ai/intent 用，那条路不传档位、继续吃默认大模型。
from flows.alarm_config import prompt_parts as pp


def _pair(key: str, zh: str, disp: str, lang: str) -> dict:
    """一组「中文底稿 + 本屏语言」：外语屏多给一格 ``<key>_display``，中文屏只给原格。

    两版同源（同一个 ``ui_text`` / ``ask_question`` / ``confirm_text`` 按两种语言各取一遍，
    纯查表），一次模型都不多打。不给第二格 = 那一屏读的就是主格这一版；繁中 12-07 起要给
    （底稿是简体，不给就成了「简体问句 + 繁体候选」混着）。
    """
    out = {key: zh}
    if core.wants_display(lang) and str(disp or "").strip():
        out[f"{key}_display"] = disp
    return out


def _dead_end(usage: dict, ext: dict, lang: str = "") -> dict:
    """「这句做不到」那一步的正文：账 + 模型给的两格出路**原样**（清洗前）。

    回包只带拼好的那句人话，事后查「为什么这条没给出路」会什么都看不到：分不清是模型
    没填、还是被形状闸（≤12 字、最多 3 条）挡下了。所以这里存清洗前那份，排查时在步骤
    正文里就能对。11-28 起 ``nearest`` 可以是一个列表，看板上按顿号连成一格显示。
    """
    raw = ext.get("nearest")
    if isinstance(raw, list):
        raw = "、".join(str(x) for x in raw)
    # 同一份出路的**结构化那份**（洗过形状、可直接当候选）：主格给中文底稿，
    # 这一屏语言的那句说明另存一格（候选词两版相同，只有「差在哪一层」跟着语言）
    return {**billed(usage), "nearest": str(raw or ""),
            "gap": str(ext.get("gap") or ""),
            "alternatives": core.alternatives_block(ext, "cn"),
            "alternatives_screen_note": (
                str((core.alternatives_block(ext, lang) or {}).get("note") or "")
                if core.wants_display(lang) else "")}


def _finalize_draft(draft: dict, text: str, landed: str = "", clue: str = "",
                    intent: dict | None = None) -> dict:
    """草稿成形后的常规收尾：生效日兜底、判不准的否定摘窗、被明说"不要"的对象摘出关注。

    抽成一处是因为转写那一路也要过（12-07 复跑照出：「只在工作日早上」被转写之后
    跳过了生效日兜底，``days`` 落成空的 —— 同一件常规收尾写在两条路上，迟早只有一条走到）。
    """
    # 生效日这一格按原话收一次（漏给就兜底、给反了就按「周末不算」取补），判据与三种形状
    # 都在 :func:`common.alarm_core.reconcile_days` —— 收成一处，转写那一路也走这里。
    draft = core.reconcile_days(draft, text)
    # 「8点到10点不要提醒，14点到16点也不要提醒」这类**判不准的否定**：模型给的窗
    # 正是被排除的那一段，留着它往下走，挂起屏与确认屏都会带着一个反了的窗。
    # 能确定取补集的那种不摘，交给 clarify_time 补 note。
    negated = core.negated_window(text)[2]
    if negated:
        draft = dict(draft, time_ranges=[])
    # 这句说了「全天」：合并规则是"没给值就留草稿那份"，而"全天"给的正是个整窗
    # （退成没填之后就是没给值）——不主动摘掉，客户说「把时间段改成全天」就会存下改动前
    # 那个 22:00~08:00，正是这条测线当年盯的那个「改动被静默吞掉」的形状。
    if core.all_day_said(text):
        draft = dict(draft, time_ranges=[])
    # 「不要监控宠物」这种句子：同一个对象不该既在关注又在勿扰。摘掉并记下摘了哪几条，
    # 由确认屏那句说出来（判据与为什么不靠那句提示兜着，见 core.drop_conflicting_focus）
    draft, _dropped = core.drop_conflicting_focus(draft)
    # 客户这句里说了几段、存下来几段，两边都要数：模型自己把第四段吞了时，
    # merge_draft 那一头看不见溢出（它收到的就是三段），但客户的话里明明有四段 ——
    # 只在"已经存满三段、句里还更多"时说一句，别把多段否定那种也扯进来。
    kept = len(core.windows_of(draft))
    if kept == core.TIME_RANGE_MAX and not negated:
        said_n = core.count_ranges(text)
        if said_n > kept:
            draft = dict(draft, time_overflow=max(int(draft.get("time_overflow") or 0),
                                                  said_n - kept))
    # 这句命中的「易漏/易错」族记一格：客户答完「全天」之后，往下的屏传进来的句子已经不是那句
    # 原话，落库那一屏要念的那句只能从这格里读（族表与为什么不每轮重扫，见 core.misread_note）
    # **族跟着这条规则走**：只在这一次要存的写法仍然是那些（或又加了几条）时才带上一轮的族。
    # 客户改说一条新的需求（「孩子在书桌前学习」）时写法换了，上一句的「初起小火可能漏看」
    # 就不该再挂 —— 12-11 端到端实测：走「回答那一轮」的闸门挡不住它，因为新的一句也是
    # 在挂起的会话上发出来的，判据得看规则本身换没换（记的那份写法见 ``misread_labels``）。
    fresh = core.misread_keys(core.rule_labels(draft.get("focus_events") or []), text)
    # 按「原因→结果状态」落下去的那一条由这里记账：缺失形状（「快递不在」）与换了词的状态
    # （「增氧机停止运转」）说的不是同一层，两句各挂各的；`clue` 是客户自己那几个字，
    # 出口那句要填它（填不出整句不挂，判据见 core.misread_note）
    if landed:
        key = "misread_absent" if core.negative_label(landed) else "misread_state"
        if key not in fresh:
            fresh = fresh + [key]
        # 那句「是个过程，一张画面看不出来」只在 observability=process（我方确实派生出客户没写的字，
        # 摔倒→倒地、被拿走→不在）时才挂；照客户原词落的状态（货物倒塌）、开合状态（卷帘门）、
        # 物品/环境/车的在场状态都不算降级（判据见 core.observability）。有 intent 走轴，没有就退回旧判据。
        if clue and not str(draft.get("change_said") or ""):
            _obs = core.observability(intent, text, landed, clue) if intent else (
                "direct" if core.kept_own_state_word(text, landed) else "process")
            if _obs == "process":
                draft = dict(draft, change_said=clue)
    # S4 轴落库：把对象类型/可观测方式随草稿带着走，供话术/候选装配按轴取键（内部格，不外发）
    if intent is not None:
        draft = dict(draft, _subject_kind=core.subject_kind(intent),
                     _observability=core.observability(intent, text, landed, clue))
    _now = core.rule_labels(draft.get("focus_events") or []) + \
        core.rule_labels(draft.get("mute_events") or [])
    _was = [str(x or "") for x in (draft.get("misread_labels") or [])]
    # 没记过写法的老草稿一律不带：分不清是新需求还是答追问，宁可少挂一句也不能挂错一句
    _keep = [str(k or "") for k in (draft.get("misread_hits") or [])] if (
        _was and set(_was) <= set(_now)) else []
    hits = list(dict.fromkeys(fresh + _keep))
    draft = dict(draft, misread_hits=hits, misread_labels=_now)
    # ⚠️ 那几族的出路也记进 ``offered``：客户在确认屏点「明火出现」时那是**换说法**，
    # 不是再并一条。不记的话点一下屏上就同时留着「烟雾出现」和「明火出现」两条，
    # 正是 12-08 那三步序列照出来的形状（判据见 :func:`common.alarm_core.risk_ways`）。
    ways = core.risk_ways(draft, text)
    if ways["values"]:
        draft = dict(draft, offered=list(dict.fromkeys(
            [*(draft.get("offered") or []), *ways["values"]])))
    # 客户把数量说成了准数（「门口超过5个人」）：那个数必须落到规则里的 count 那一格，
    # 否则屏上「超过5个」和实际判定用的闸门是两回事（12-13 F-3）。放在聚集兜底**之前**：
    # 写明准数的先占住 count，:func:`core.apply_crowd_count` 只补没带阈值的那几条，不会盖掉它。
    _ec = core.explicit_count(text)
    if _ec:
        draft = core.attach_explicit_count(draft, _ec)
    # 聚集那一类的记号要跨轮留着：写法会被洗成「门口人员出现」，第⑤格不能跟着消失
    # （判据与记法同 time_said / misread_hits，见 core.count_slot）
    draft = dict(draft, crowd_said=bool(draft.get("crowd_said")) or core.crowd_like_said(text))
    # 聚集那一类：把闸门值真写进规则，别让第⑤格显示的数和判定用的数是两回事
    # （判据与出处见 core.apply_crowd_count）
    if draft.get("crowd_said"):
        draft = core.apply_crowd_count(draft)
    # 12-13 light 档：这句有「单帧可见的运动词」（飞过/掠过/经过/通过/路过）且没走两帧那条降级
    # → 记一格，出口那一句「按『X出现』设——出现就提醒您」由 core.motion_appearance_note 挂。
    # 走过/跑过/穿过那族命中过 change_said，这里让路，绝不双挂。
    _mv = core.motion_appearance_said(text)
    if _mv and not str(draft.get("change_said") or ""):
        draft = dict(draft, motion_said=_mv)
    # 「时段这一格客户说没说」的记账，放在摘窗**之后**：被摘掉的那种就是没说明白，
    # 连"说过"这一条一起撤销 —— 模型给过窗不等于客户定过窗，那种窗恰恰是要问清楚的那一段
    # （全量照出来的：不撤销就变成"多段否定不再追问时段"，直接进确认屏）。
    # 判据三条凑一条即算说过：给了真窗、这句里出现「全天」那一族代称、上一轮答过时段那一问。
    return dict(draft, time_said=(bool(core.windows_of(draft)) or core.all_day_said(text)
                                 or bool(draft.get("time_said"))) and not negated)


def _swap_if_choice(draft: dict, said: str) -> dict:
    """客户这句正好是上一轮**给过的出路之一** = 换说法，不是再加一条。

    判据只有逐字相等（这句 == 上一轮 ``offered`` 里的一条），不猜形状、不比相似度 ——
    猜错一次就是把客户的一条真规则删掉。要换掉的那一条有两族（判据在
    :func:`common.alarm_core.drop_approximate_rules`）：我方替他起的近似写法，以及他
    上一轮**从那排里点过**的那条 —— 后者 ``approximate`` 是空的，12-08 台上三步序列
    （点「物品出现」→ 再点「人员出现」）照出来就是漏了这一族，两条并排。

    这一条要挂在**每一条回答路径**上：出路那排在追问屏和确认屏都画，客户在哪一屏点它都
    该是同一个结果。同一天台上实测还漏过一处 —— 那一屏在问时段，客户点的出路被当成
    "对时段那一问的回答"走了 ``clarify_time``，换说法那条没生效。
    """
    offered = [str(x or "").strip() for x in (draft.get("offered") or [])]
    said = str(said or "").strip()
    if offered and said in offered:
        draft, _gone = core.drop_approximate_rules(draft, offered=offered, keep=said)
        # ⚠️ 那几族的出路换掉的是**同族那条按原话正常抽出来的写法**，上面那一刀接不住
        # （它只摘"我方起的近似"与"上一轮点过的"两族来路）。不补这一刀，点「明火出现」
        # 之后屏上是「烟雾出现」+「明火出现」两条并排 —— 12-10 台上照出来的。
        draft, _risk_gone = core.drop_risk_replaced(draft, said)
    return draft


def _stop_asking(ctx: dict, kind: str = ""):
    """问到上限还问不清时该回的那一句；没到上限回 ``None``（照今天继续问）。

    上限判的是会话累计轮数（``ALARM_TURNS_MAX``，由 ``api/intent.py`` 数任务行带进来）。
    确认屏**不在**这里管：那一屏问的是「按不按保存」，不是「还要问几轮」—— 在它上面收口
    等于让人永远存不下。

    ``kind`` 是这一步正打算追问的那一类（事件/区域/时段）。收口句必须带上它：12-07 调试台
    照出来的是「有人在结账」收到一句写死的通用例子（讲的是「晚上10点到早上8点有人进店里」），
    跟客户那句话一点关系都没有，判据见 :func:`common.alarm_core.stop_text`。
    """
    limit = core.turn_limit()
    if limit <= 0 or int(ctx.get("turn") or 1) <= limit:
        return None
    lang = core.lang_of(ctx.get("lang"))
    return StepResult.fail(
        f"{ec.NEED_MORE_INFO}: {core.stop_text(ctx.get('text') or '', ctx.get('turn') or 1, kind, lang)}",
        valuetype="json", data={"usage": {"calls": 0}})


#: 五格逐条确认里「那一格 → 哪一类追问」（12-10 他定的形状）。收在一处：
#: 游标要问谁、答完要记谁，两头都读这份，不然会出现「问的是区域、记的是时段」。
SLOT_KIND = {"events": core.ASK_EVENTS, "days": core.ASK_DAYS,
             "area": core.ASK_REGION, "mute": core.ASK_MUTE}
SLOT_OF = {v: k for k, v in SLOT_KIND.items()}


def _slot_said_text(ctx: dict, draft: dict) -> str:
    """游标数格子该看的那句**原话**：答题那一轮 ctx["text"] 已是「全天」这种答案。"""
    return str((draft or {}).get("said_text") or ctx.get("text") or "")


def _ask_screen(ctx: dict, kind: str, draft: dict, said: str) -> StepResult:
    """挂「这一问」等客户回答（点选零调用）。两个调用点：第一句之后问第一格、
    答完一格之后接着问下一格 —— 同一件事只有一处写法，否则两屏的话术迟早漂。

    业务把这一格清空白（合法写法）时不给空按钮屏：回 success 放过，按用户原话往下走。
    """
    lang = core.lang_of(ctx.get("lang"))
    cls = core.CLASS_OF_QUESTION.get(kind, "")
    if cls and core.slot_flow_on(ctx.get("tenant_id")):
        # 逐格确认那一屏：这一格里**已经有非默认值**就说「这条按 X 设」，不再用
        # 「还没听出您想盯的是哪一类」那一问，也不把通用清单塞进候选
        # （12-11 他这两句；判据见 core.slot_prompt）
        question_cn, options = core.slot_prompt(cls, "cn", draft, said)
        question = question_cn if lang == "cn" else core.slot_prompt(cls, lang, draft, said)[0]
    else:
        question = core.ask_question(kind, lang, draft, said)
        question_cn = core.ask_question(kind, "cn", draft, said)
        options = core.ask_options(kind, draft, said)
    if not question:
        return StepResult.success({"draft": draft, "asked": kind, "via": "",
                                   "note": "", "usage": {"calls": 0}}, valuetype="json")
    stopped = _stop_asking(ctx, kind)
    if stopped is not None:
        return stopped
    raise FlowSuspend(question_cn,
                      options=options,
                      asked=kind,
                      state=draft,
                      display=question if core.wants_display(lang) else "")


def _keep_spoken_region(ext: dict, text: str, draft: dict) -> dict:
    """一个说法撞上好几块时，把 ``region`` 这一格退回客户自己的原话。

    模型遇到「人行道」这种半截名称，习惯把两块全名一起写回来（``region`` 写成
    「店前砖铺人行道、底商前人行道」，甚至直接挂到事件的 ``regions`` 上）。那样「撞了几块」
    这个事实活不到反问判据面前（12-01 实测：这样一句绑上两块、一句没问，而客户从没做过
    这个选择）。:func:`common.alarm_core.ambiguity_kind` 那条「指哪一块」读的是草稿里的
    ``region``，所以这里换回原话，并把模型挑的块名一并退掉。
    客户自己把两块全名都说出来了（「A区和B区」）时不算歧义：那种并列是他做的选择。
    """
    phrase, hits = core.region_spoken_phrase(text, draft)
    if len(hits) < 2:
        return ext
    return {**ext, "region": phrase, "region_choice": []}


def _capability_answer(ctx: dict, lang: str, text: str, ext: dict | None = None):
    """「这句只是在问我们能不能看」那一屏：把答案问回去、一步都不存。
    到轮次上限要收口时回一个 ``StepResult``，否则当场抛 ``FlowSuspend``。

    两个调用点共用这一个出口（12-03 起）：
    ① 中文线索当场认出（今天的路，**一次模型都不打**）；
    ② 外语句子过不了中文尺子，由模型第 9 条那一格认（这一次调用已经花了，
       但比「把客户的问话存成一条规则」便宜得多）。
    「数一下有多少辆车」这一类补的那句替代说法也同源：中文尺子先判，再吃模型那一格。
    """
    stopped = _stop_asking(ctx)
    if stopped is not None:
        return stopped
    asks_count = core.count_requested(ext, text)
    tail = core.ui_text("capability_count_tail", "") if asks_count else ""
    # 两档两句话（UAT 第 23 行②）：问别的业务时不答能力，直接说这句不在这里设、什么都没存
    # 中文尺子先判（零调用那一路 ext 是 None，只能看句子本身），模型那一格兜外语
    _nc_word = core.non_config_said(text)
    if _nc_word or core.capability_other(ext, text):
        # 尺子认得出这句说的是什么（天气 / 笑话 / 切画面…）就把那个词说出来：客户读到的是
        # 「我们听懂了这句在问别的」，而不是同一句通用回绝（12-12 那 7 句屏上只有后者）
        raise FlowSuspend(_ask_other_text(_nc_word, "cn") + tail,
                          options=[core.NO_QUESTION],
                          display=(_ask_other_text(_nc_word, lang)
                                   if core.wants_display(lang) else ""))
    cands = _capability_candidates(ext)
    if cands:
        # 答一句 + 把引导做成能点的候选（候选就是这句里那些词，不是清单里那八个）
        # 这一支的引导是**能点的那一排**，所以数量那句只留回答那一小段（判据见上面注释）
        tail2 = (core.ui_text("capability_count_note", "cn") if asks_count else tail)
        raise FlowSuspend(core.ui_text("ask_capability", "cn") + tail2
                          + core.ui_text("capability_guide", "cn"),
                          options=cands + [core.NO_QUESTION],
                          display=(core.ui_text("ask_capability", lang)
                                   + core.ui_text("capability_guide", lang)
                                   + (core.ui_text("capability_count_note", lang)
                                      if asks_count else ""))
                          if core.wants_display(lang) else "")
    raise FlowSuspend(core.ui_text("ask_capability", "cn") + tail,
                      options=[core.NO_QUESTION],
                      display=(core.ui_text("ask_capability", lang)
                               + (core.ui_text("capability_count_tail", lang)
                                  if asks_count else ""))
                      if core.wants_display(lang) else "")


def _capability_boundary(ctx: dict, lang: str, text: str, ext: dict | None) -> None:
    """P4 能力边界（SET 句做不到、只给了替代）：说清做不到 + 候选只作可选项（选了才落）。

    只吃 `supported=False + intent_kind=set + 有 nearest + 没落任何事件` 这一支：
    既**不串**天气/预测/意图的 :func:`_capability_answer`（那是问句），也**不走**下面 guided
    转写的「先按 X 列进规则」——因为那是"设不了"，不该显示成"已设了"。
    「为什么做不到」复用模型这句的结构化 reason（单双号自带"读不了车牌/日期奇偶"），
    不写死例子；无 reason 退中性句。全程无「提醒您 / 看不出来」。
    """
    cands = core.rule_labels((ext or {}).get("nearest") or [])[:3]
    if not cands:
        return
    why = str((ext or {}).get("unsupported_reason") or "").strip()
    tail_cn = core.ui_text("capability_boundary", "cn")
    lead = ("%s %s" % (why, tail_cn)) if why else tail_cn
    lead_disp = ""
    if core.wants_display(lang):
        rd = str((ext or {}).get("unsupported_reason_display") or why).strip()
        lead_disp = ("%s %s" % (rd, core.ui_text("capability_boundary", lang)))
    raise FlowSuspend(lead, options=cands, asked=core.ASK_EVENTS, display=lead_disp)


def _ask_other_text(word: str, lang: str) -> str:
    """「这句不是在这里设规则」那一屏的正文。

    认得出是哪个话题（:func:`common.alarm_core.non_config_said` 返回命中的那个词）时，
    第一句换成说破它的那一句，**后半段（怎么引回设置）照旧用编排台那份** —— 正文在台上可改，
    这里只换第一句，不另抄一份引导话。
    """
    body = ap.body(ap.FLOW_CONFIG, ap.NODE_UNDERSTAND,
                   "ask_other.en" if core.base_lang(core.lang_of(lang)) == "en" else "ask_other")
    if not word:
        return body
    _first, sep, rest = body.partition("。")
    head = core.ui_text("ask_other_specific", lang or "cn", word=word)
    # 自己那句已带句号，这里只接**后半段**，别把原句那个句号再补一遍
    return head + (rest.strip() if sep else body)


def _capability_candidates(ext: dict | None) -> list[str]:
    """问能力那一句里"现在就能设"的说法：模型从他话里的对象与地点取，取不出就没有这一排。

    12-10 他这句：「能不能看到门口／货架下面有人能看到吗，那这种不能引导吗？…
    我要引导按可以设置的方向去讲…就是不要回那个默认的话术」。
    以前那句默认话术末尾带的是**与他无关的例子**（「比如「有人进院子就提醒我」」），
    现在换成能点的候选（「门口有人出现」），点下去就按那条设。
    """
    out: list[str] = []
    for x in (ext or {}).get("nearest") or []:
        word = str(x or "").strip()
        if word and word not in out:
            out.append(word)
    return out[:3]


# 死码日期（12-13 R4-5）：`ALARM_INTENT_V2` 开着时这一屏已经走不到 —— absent/changed
# 都直接落结果状态，只有开关关着（正则旧档，:func:`understand` 里 `negative_change_said` 那一处）还会用它。
# 旧档删除时一并删掉这个函数，别再当现役路径读。
@step(desc="意图理解：问句先答不存 + 能力边界判断 + 结构化抽取")
def _adjacent_exit(usage, lang, word, near, extra=(), intent=None, direction="changed",
                   subject="", label="", said=""):
    """「要前后两张画面才看得出来」那一族的出口：征询式那句 + 一排**真过得了闸**的出路。

    两个调用点（v2 关着走正则、开着走判点表）共用这一处，理由有两条：
    - 句子说「可以先按「X」设」，屏上就必须真有 X 可点 —— 上一版关着那条回的是空 options，
      而对外那层 `options` 一空整块 `alternatives` 都不发，客户读完找不到那颗（12-11 台上照到）；
    - 先造按钮、再拿**活下来的第一条**填进句子，而不是先说一个名字再指望它能过闸。
      一条都活不下来时换那句不承诺按钮的说法。
    """
    shape = str((core.CAPABILITY.get(core.capability_of(direction).get("adjacent") or "")
                 or {}).get("shape") or "{subject}出现")
    cands = ([str(label)] if str(label or "").strip() else [])          # 客户自己的词组的那条排第一
    gap = str(core.capability_of(direction).get("need") or "")
    for one in [near] + list(extra or ()):
        one = str(one or "").strip()
        if one and one not in cands:
            cands.append(one)
    # 标准事件那条（「{subject}出现」）排到**模型联想那几条之后**：12-12 他这句
    # 「先理解客户想设置啥，再推荐该如何说，不要局限于标准事件」—— 客户说的是「老人从屋里走出去」，
    # 第一颗该是贴他那句的「老人朝门口走」，而不是把动作丢掉、退成「老人出现」
    # 12-13 删掉按形状补一条（「{subject}出现」）的兜底：写法由模型给，
    # 它给空就照实说做不到 —— 代码拼出来的必然要么方向不对、要么与那一屏的语言打架
    block = core.alternatives_block({"nearest": cands, "gap": gap}, "cn") or {}
    opts = [str(o.get("label") if isinstance(o, dict) else o).strip()
            for o in (block.get("options") or [])]
    opts = [o for o in opts if o]
    _lead = core.ui_text("adjacent_intent", lang, said=said) if said else ""
    if opts:
        sentence = _lead + core.ui_text("change_adjacent", lang, word=word, near=opts[0])
    else:
        sentence = _lead + core.ui_text("change_adjacent_only", lang,
                                        word=word, subject=subject or near)
    data = {**billed(usage)}
    if opts:
        data["alternatives"] = {**block, "gap": gap}
    if intent is not None:
        data["intent"] = intent
    return StepResult.fail(f"{ec.NOT_SUPPORTED}: " + sentence, valuetype="json", data=data)


def _no_way_out(usage, lang, word, intent):
    """模型一条写法都没给时那一屏：照实说做不到，不编名字、不给按钮。"""
    return StepResult.fail(
        f"{ec.NOT_SUPPORTED}: " + core.ui_text("change_no_way_out", lang, word=word),
        valuetype="json", data={**billed(usage), "intent": intent})


def _way_out_block(intent_v2: dict | None, ext: dict) -> dict | None:
    """「这句设不了」那一屏的可点出路：模型给了联想就用它，一条都没给就拿客户的对象词兜底。

    12-12 数「没给写法」19 句里有 8 句是这个形状（距离族、意图族）：那句确实设不了，
    但屏上只留一句拒绝、一颗可点的都没有 —— 客户只能自己从头再说一句。
    兜底那条来自 `intent.subject`（已过出处核对），不是新造的写法表。
    """
    cands = [str(x).strip() for x in (ext.get("nearest") or []) if str(x).strip()]
    if not cands and intent_v2:
        label = core.intent_label(intent_v2)
        cands = [label] if label else []
    if not cands:
        return None
    return core.alternatives_block({"nearest": cands, "gap": ""}, "cn")


def _ask_next_turn(ctx: dict, draft: dict, lang: str):
    """挂「要开始下一轮吗」那一问（点选零调用）。到轮次上限时返回收口那个结果。"""
    stopped = _stop_asking(ctx, core.ASK_NEXT_TURN)
    if stopped is not None:
        return stopped
    raise FlowSuspend(core.ui_text("ask_next_turn", "cn"),
                      options=[core.NEXT_TURN_YES, core.NEXT_TURN_NO],
                      asked=core.ASK_NEXT_TURN, state=draft,
                      display=(core.ui_text("ask_next_turn", lang)
                               if core.wants_display(lang) else ""))


def _object_stop(ext: dict, text: str, base: dict | None) -> bool:
    """这句是不是「该停下问对象」：模型没说出东西名**或**把整份清单铺回来了，
    **且这句是在开一条新规则**。

    两条判据一条出口：`object_unresolved` 读段1 的 `subject_named`（模型自己承认没说东西名），
    `whole_list_answer` 读段2 的形状（嘴上说说了、手上正好铺满清单）。合成一处判断，
    屏上那一步（清写法、游标只剩对象、不兜默认）就只有一份，不会两处各修各的。

    后半个条件不能省：客户回答时段那一问时回的是「晚上10点后」，段1 对这句当然答
    "没说出东西名" —— 那时上一句立好的规则还在草稿里，照这个判据去清就等于**抹掉已有规则**。
    """
    if not (core.object_unresolved(ext, text) or core.whole_list_answer(ext)):
        return False
    d = base or {}
    return not (core.rule_labels(d.get("focus_events"))
                or core.rule_labels(d.get("mute_events")) or d.get("mute_abstract"))


async def understand(ctx: dict) -> StepResult:
    text = (ctx.get("text") or "").strip()
    if not text:
        return StepResult.fail(f"{ec.FIELD_MISSING}: 缺少必要字段 text（自然语言输入）")
    lang = core.lang_of(ctx.get("lang"))
    # 12-12 宏视新加：上一屏问的是「要开始下一轮吗」→ 这一句就是答案，**在开头判掉**：
    # 是 → 走现成的换轮出口（会话号重开、旧挂起取消都在接口那一处做，步骤只留记号）；
    # 否 → 回上一轮那一屏（`resend_last`，一次模型都不打）；
    # 答的是别的话 → 当成新的一句往下走，不重复追问（追问第二遍才是骚扰）。
    if ctx.get("_suspend_asked") == core.ASK_NEXT_TURN:
        # 答案轮传进来的 `text` 是**上一句存下来的原话**（引擎按任务行的 input 重放），
        # 客户这一句在 `__decision__` 里 —— 读错格会让「可以」被判成没答（12-12 三轮端到端实测）
        _ans = ctx.pop("__decision__", None)
        # 号牌也要摘：留着它，后面的追问步骤把「换轮那一问」当成自己那一格的问题（12-12 浏览器
        # 实测：任务行 error = 'alarm_config:understand/ask_next_turn'，那一屏退成「没听出…」）。
        # **先取答案再摘**：只摘不取会让 `text` 退回上一句原话，而「换个话题」本身在"是"的名单里
        # → 答「继续这条」也被判成开新一轮（12-12 同一轮实测）
        ctx.pop("_suspend_asked", None)
        text = str(_ans or text or "").strip()
        prev = ctx.get("_suspend_state")
        draft = prev if isinstance(prev, dict) and prev else {}
        _pend = (core.rule_labels(draft.get("focus_events"))
                 + ["（勿扰）" + x for x in core.rule_labels(draft.get("mute_events"))])[:2]
        pending = "、".join(_pend)
        if core.next_turn_no(text):
            return StepResult.success({"resend_last": True, "draft": draft,
                                       "usage": {"calls": 0}}, valuetype="json")
        if core.next_turn_yes(text):
            return StepResult.success({"draft": core.draft_default(), "reset": True,
                                       "summary": "", "signals": {}, "next_turn": True,
                                       "unconfirmed_label": pending,
                                       "usage": {"calls": 0}}, valuetype="json")
    answer = ctx.get("__decision__")
    if answer is not None:
        ctx.pop("__decision__", None)
        # 挂在「这句是问能力」那一屏时，回来的这句要么是不设了（驳回），要么就是用户
        # 接着说的那句真需求 —— 两种都不该被当成上一句的回答再抽一遍。
        if core.is_reject_word(answer):
            return StepResult.fail(f"{ec.CANCELED}: 已取消：这句只当是问能力，没有存配置")
        text = str(answer).strip() or text
    # 12-12 宏视新加：客户明确收尾这一条 → 先问「要开始下一轮吗」，**在把这句当答案消费之前**。
    # 短答抢答放在这里（而不是只等抽取之后判 `end_topic`）：上一屏挂着追问时，模型会把
    # 「换个话题」判成对那一问的回答，那一格就空了 —— 两轮端到端实测过（12-12）。
    if ctx.get("_suspend_asked") != core.ASK_NEXT_TURN and core.topic_switch_said(text):
        _carried = ctx.get("draft") if isinstance(ctx.get("draft"), dict) else {}
        # **这一会话确实有过内容才问**：新会话第一句就说「换个话题」时问"上一轮那条没保存"，
        # 客户听到的是我们在说他没说过的事（12-12 线上现跑照出来的）
        _has = bool(_carried) and (
            core.rule_labels(_carried.get("focus_events"))
            or core.rule_labels(_carried.get("mute_events"))
            or _carried.get("region") or _carried.get("regions")
            or core.windows_of(_carried) or core.norm_days(_carried.get("days")))
        if _has:
            stopped = _ask_next_turn(ctx, _carried, lang)
            if stopped is not None:
                return stopped
    # 12-09 UAT N-019：要我方法律/合规审查的那类请求 —— 他 12-09 的话是「他是把你当问答工具
    # 来了，都和设置的目的不相关了，那就该拒绝」。放在「问能力」那一支**前面**：同一句话
    # 原来一半被拒、一半被当成「你看不看得清」去答（台上实测两句两种落位），差别就在这一格顺序。
    # 这一族没有「改成什么就能设」那条路（不是精度问题，是不做），所以当场拒、一次模型都不打。
    if core.legal_review_said(text):
        return StepResult.fail(f"{ec.NOT_SUPPORTED}: {core.ui_text('legal_unsupported', lang)}",
                               valuetype="json", data=billed({}))
    # 跨屏去重那一类（「那个角两个屏都看得到，能不能只给我发一条」）：宏视 DEV 那行的期望就是
    # **拒绝 + 给替代**，而这一句以前会走到「没落到可监控事件」那一问，客户拿到的是一个
    # 没有原因的回复（12-10 他这句：「不能做也没原因，随便给了一个回复」）。同样当场拒、
    # 一次模型都不打 —— 判据在两处线索挨着（见 core.cross_screen_dedupe_said）。
    if core.cross_screen_dedupe_said(text):
        return StepResult.fail(
            f"{ec.NOT_SUPPORTED}: {core.ui_text('unsupported_cross_screen', lang)}",
            valuetype="json", data=billed({}))
    # 「1234567890」「？？？」这种整句没有可解析内容的：当场问一句，一次模型都不打
    # （DEV N-043/N-045 期望就是这个；以前要等模型回「这不是一个事件」，白花一次调用）
    if core.said_nothing(text):
        return StepResult.fail(f"{ec.NEED_MORE_INFO}: {core.no_event_text(text)}",
                               valuetype="json", data=billed({}))
    if core.send_to_me_said(text):
        # 方向朝客户那一侧的操作（把那张图发我看看、截个图给我）：界面上做得动的只有"上传"，
        # 我方发不出图 → 说做不到 + 给两条做得动的出路，一次模型都不打。
        # 判据与出处见 core.send_to_me_said / UI_TEXTS.operation_send_image。
        return StepResult.fail(
            f"{ec.NEED_MORE_INFO}: {core.ui_text('operation_send_image', lang)}",
            valuetype="json", data=billed({}))
    if core.operation_ask_said(text):
        # 客户在要一个操作（发张图、圈一块），不是在问画面能力，也不是在设规则。
        # 回那句「能，这么做」并什么都不存：一次模型都不打，也不拿能力说明答非所问
        # （判据与出处见 core.operation_ask_said / UI_TEXTS.operation_upload_draw）。
        return StepResult.fail(
            f"{ec.NEED_MORE_INFO}: {core.ui_text('operation_upload_draw', lang)}",
            valuetype="json", data=billed({}))
    # 问句那一路以前在这里**零调用当场答**，代价是只能回那句通用话术，末尾的例子还与客户那句无关。
    # 12-10 他要的是引导（「这种不能引导吗…我要引导按可以设置的方向去讲」），引导的候选得由模型
    # 从他话里的对象与地点取 → 这里不再拦，让抽取那一趟跑完，在出口处按 `capability_ask` 那一档答，
    # 并把候选带上。**判据没换地方**：仍是那把中文尺子先判（外语句子才吃模型那一格），
    # 所以模型就算把这句抽成事件也不会被存下来（只答不存这条不动）。
    # 代价说清：问能力那一路从 0 次变 1 次调用（语料 96 句里 8 句 = 8%，摊到全部约 +0.24%）。
    if core.is_capability_question(text) and core.non_config_said(text):
        # 「今天天气怎么样」这种问别的业务：没有可设的方向可引导，照旧当场答、一次都不打
        out = _capability_answer(ctx, lang, text)
        if out is not None:
            return out
    # 两把尺子在这里**只标记，不当场拒**（12-07 他拍的口径：正常的输入都该引导客户把规则
    # 录完，「真正被拒」不该是终态）。要给出「改成什么就能设」，那条出路是模型给的
    # （``nearest``，判据见 :func:`common.alarm_core.guided_downgrade`），所以必须先让它跑一遍。
    # 代价说清：这类句子从「零调用当场拒」变成「一次调用后转写进确认屏」，
    # 每句多约 0.03 元，换来的是客户拿到一条能确认的规则，而不是一句不行。
    flagged = bool(core.distance_said(text) or core.unreadable_change(text)[0])
    # 确认屏上说的「修改」句子会带着上一份草稿重跑这一步（路由在 ``api/intent.py``）。
    # 没有这一格就是新会话，草稿从默认值起；seed 先过一遍 merge_draft，顺手把老库里
    # 的 "8:00" 补成 "08:00"（:func:`common.alarm_core.norm_tr`），改完存回去的是规整那份。
    seed = ctx.get("draft")
    base = core.merge_draft(core.draft_default(),
                            seed if isinstance(seed, dict) else {},
                            force_counts=True)   # 库里带回的草稿，①b 定过的数不能在这被剥
    base = _swap_if_choice(base, text)
    # 作废确认要用的那两份，必须在**合并之前**抄：`merge_draft` 就地改 base，
    # 事后再读就是同一份草稿，比出来永远"没变"（12-11 探针照出来的）
    _marks0 = [str(x) for x in (base.get(core.CONFIRMED) or [])]
    _vals0 = {k: core.slot_value_text(base, k, "cn") for k in core.CONFIRM_KINDS}
    # 合并前先抄一份名单：``merge_draft`` 就地改 ``base``，事后再看就是同一份草稿（added 会算空）
    base_labels = core.rule_labels(base.get("focus_events")) \
        + core.rule_labels(base.get("mute_events"))
    usage: dict = {}
    try:
        ext = await core.extract_intent(text, draft=base,
                                        pending=core.confirm_text(base) if seed else None,
                                        usage_out=usage, lang=lang,
                                        **pp.llm_args("understand"))
    except ec.AlarmError as e:
        return StepResult.fail(e.as_text(), valuetype="json", data=billed(usage))
    except Exception as e:
        # 上面那句「超出能力边界」是业务结论、不带码；能走到这儿的是模型侧真出事了，
        # 按 §5.4.4.5 归一类出去，宏视才分得清「这句需求不支持」和「这次调用挂了」。
        return StepResult.fail(ec.classify_exc(e).as_text(),
                               valuetype="json", data=billed(usage))
    # S1：多算一格 `intent`（**只算不用**，判据见 core.sanitize_intent / CAPABILITY）。
    # 关着时这一格压根不产生，回包与判据都跟今天逐字节相同；开着时也只是随步骤输出带着，
    # 供双跑对拍（主体一致率 / 方向一致率 / 误拒率）。切行为在 S3。
    intent_v2 = core.sanitize_intent(ext) if core.intent_v2_on(ctx.get("tenant_id")) else None
    if intent_v2 is not None and not core.intent_evidence_grounded(intent_v2, text):
        # 出处对不上：模型凭空补的主体不算数，整份退成 unknown（宁可说没说清，不猜）
        intent_v2 = {**intent_v2, "direction": "unknown", "usable": False}
    # 挂在 ctx 上的一份读数：`understand` 的出口有八九个，逐个塞 `data` 迟早漏一个
    # （实测「增氧机停了」走的追问出口就没带，对拍读不到 changed 那一族）。
    # 回包形状与此无关 —— 关着时这一格是 None，切行为前也只是给对拍/审计看。
    ctx["intent"] = intent_v2
    # 12-13 现场复现（H5「AI 值守 · 真实接口」输入「单双号轮流」）：对象根本拆不出来，屏上却给了
    # 「车辆出现（推荐）」，还把 ② 生效时间、③ 检测区域一起列进待确认。按他这条规则 ——
    # **识别不出对象就让他补** —— 命中就把这份"半识别"摘回没识别的形状：凭空补的写法不落进答案，
    # 后面那些格一格都不推进。判据三条都是形状、读的是模型答的那几格（见 core.object_unresolved），
    # 代码不立「单双号 / 动静」那种语义词表。放在这里是因为再往下就有"补贴的候选""降级转写"
    # 好几条路会把那条猜测写法又捡回来。
    # 只在**这句是在开一条新规则**时挡：草稿里已经有客户定过的对象（上一句立的规则、或
    # 这一轮他只是在回答时段/区域那一问），就不能因为段1 对这句答"没说出东西名"而把已有
    # 规则整条抹掉 —— 答题那一轮客户回的是「晚上10点后」，那本来就不是对象
    _pending_object = _object_stop(ext, text, base)
    if _pending_object:
        ext = {**ext, "focus_events": [], "mute_events": [], "nearest": []}
    # 记号写在 `base` 上：这一步有八九个出口（转写成功那一档、五格同屏那一档…）各自从 base
    # 派生草稿，只在你最后那个 return 前写就会漏掉前面的出口 —— 12-13 验收第一遍就漏在这里：
    # 「晚上有动静」走了转写那条早出口，标记没跟上，屏上照旧列 ②③ 并兜了一条「人员出现」。
    # `merge_draft` 原样带住这个键（测线钉住），所以一处写、每条出口都有。
    base = dict(base, object_pending=bool(_pending_object))
    # 正则兜底命中了几次（判据见 core.LEGACY_FALLBACKS）：只进内部读数，不上对客报文
    ctx["legacy_fallbacks"] = core.legacy_snapshot()
    # 12-12 刀 B：出路/降级那几条的**第一位**先用客户自己的词组一条。模型给的候选常是「人员出现」
    # 这种泛称，把他说过的「车间」「员工」「快递」洗掉了（224 句里 63 句缺这一条，且**不是选错、
    # 是压根没给过贴的**）。这里补一条，用的两格都过了出处核对；回空串就完全不介入。
    # 12-13 R4-3：`subject_scope=all`（「白天所有事件都报」）那一档**接上行为** ——
    # 那句要的是全部，不是某一条写法，所以这里不补"贴的那条候选"（补了等于替客户把
    # 全部收成一条）。事件清单由抽取那条规则给全，方向否决也不参与（见下面的 fanout）。
    _fanout = bool(intent_v2) and str(intent_v2.get("subject_scope") or "") == "all"
    if intent_v2 and intent_v2.get("usable") and not _fanout:
        _lab = core.intent_label(intent_v2)
        _nearest = [str(x) for x in (ext.get("nearest") or [])]
        # 次序：**模型给了联想就把它的排前面**，模板那条只作兜底 —— 「人出现」这种形状
        # 本身就比「货架旁出现人员」泛，抢在第一颗等于用模板盖掉更贴句子的那条
        # （12-12 测线照出来的：兜底排到了模型候选前面）。
        # 一条都没给、或模板那条已经在了，才不动名单。
        if _lab and _lab not in _nearest and _lab not in core.rule_labels(ext.get("focus_events")):
            ext = dict(ext, nearest=(_nearest + [_lab]) if _nearest else [_lab])
        # 对象进写法、地点进区域（12-12 定案）：这句的位置对得上客户画好的某几块时，
        # **不闷声绑上**，而是记进草稿，让区域那一问把那块指给他确认（措辞见 ask_region_guess）；
        # 一块都没圈时仍走现成那句「按整张画面都算吗，或先圈一块」
        _bind = core.intent_region_bind(intent_v2, base)
        if _bind:
            ctx["intent_guess"] = {"regions": _bind,
                                   "place": str(intent_v2.get("place") or "")}
    # 12-12 宏视新加：客户明确说这条不聊了 → 先问一句「要开始下一轮吗」。
    # **不论上一轮那条确认过没有都要问**（他这句）：不问就换轮，等于替客户把说到一半的规则丢了。
    # 只在"这句没带新需求"时问 —— 「再加一条」是追加，走现有的合并，不该被打断（次序在此定死，
    # 免得同一句既被当追加又被问换轮）。
    # 「这句没带新需求」要**对着上一轮草稿比**，不能看它空不空：正文第 6 条要求
    # 「没提到的格子原样保留」，所以客户说「换个话题」时模型会把旧的那几条照抄回来，
    # 判空就等于永远不触发（12-12 三轮端到端实测）。同样要求**这一会话有过内容**才问。
    _had_f = set(core.rule_labels(base.get("focus_events")))
    _new_f = [x for x in core.rule_labels(ext.get("focus_events")) if x not in _had_f]
    _had_m = set(core.rule_labels(base.get("mute_events")))
    _new_m = [x for x in core.rule_labels(ext.get("mute_events")) if x not in _had_m]
    _had_any = bool(_had_f or _had_m or base.get("region") or base.get("regions")
                    or core.windows_of(base) or core.norm_days(base.get("days")))
    if intent_v2 and intent_v2.get("end_topic") and _had_any \
            and not _new_f and not _new_m and not ext.get("mute_abstract"):
        stopped = _ask_next_turn(ctx, base, lang)
        if stopped is not None:
            return stopped
    # 方向校验也管**模型直接给的写法**（上一轮只挡了降级候选那条路，12-11 实测被绕开）：
    # 客户要的是"东西没了/被拿走"这一侧，模型给的却是「人员出现」「店内人员出现」——
    # 那是同一处地方能盯的**另一头**，不是等价降级。装上它等于"有人经过就报警"，
    # 比不装更误导（他这句：「你觉得包裹出现这个还合适吗？」）。
    _given = core.rule_labels(ext.get("focus_events"))
    if intent_v2 is None and _given and core.negative_change_said(text) and all(
            not core.label_polarity_ok(text, w) for w in _given):
        return _adjacent_exit(usage, lang, core.unreadable_change(text)[0] or "被拿走",
                              _given[0], ext.get("nearest") or [],
                              said=core.intent_said(ext, text))
    # 可开合物件那一族（12-10 他这三句定的：「降级替写法，也说有精度识别说明」→
    # 「为啥不是门开着做推荐？」）。客户说的是「门被打开」——那是**要两帧才知道的变化**，
    # 这一帧能判的是状态「门开着」；DEV S-085/086/087 三行期望判定都是**能**，所以不拒。
    # 12-10 定的落点：**默认位给判得了的那条**（换成状态写法入库，原话那条进出路那排可点回来），
    # 而不是原话入库、判得了的那条排在第二个当"建议"。判据与三条护栏见 core.open_state_swap。
    # 「这一族已经有能判的等价写法了」那一格**只认流程自己留的记号**：先前读 `ext.label_ok`，
    # 而 `ext` 是模型答的那份 —— 它自己回一个同名字段就能把下面那刀绕开（12-11 自查照出来的）。
    _family_swapped = False
    _result_landed = False
    _landed_word = ""
    _landed_clue = ""
    _open_obj, _open_state = core.open_state_wording(text)
    # 词表没认出来的说法交给模型那一格（12-12）：原来「仓库大门被推开」「栅栏被拉开」因为
    # 物件词表里没有那个词，整句被当成做不到 —— 可"开着/关着"在画面里本来就看得到。
    # 词表那条路照旧（关着时行为一字不变），这里只补它认不出的那些。
    if not _open_state and intent_v2:
        _open_obj, _open_state = core.intent_open_state(intent_v2)
    # 「这一族优先于降级候选」由模型的 `openable` 定，**不看 nearest 空不空、也不看物件词是谁认出来的**：
    # 12-12 现跑照出来的回归 —— 物件词表认得出「门」，可模型顺手给了联想候选，
    # 旧前提 `not ext.nearest` 就把换写法整段跳过，句子转而被"做不到"那一刀拒掉（本该是「门开着」入库）。
    _open_from_intent = bool(intent_v2 and intent_v2.get("openable")) and bool(_open_state)
    if _open_state and (_open_from_intent or not (ext.get("nearest") or [])):
        # 这句**就是在挑上一轮给过的那条写法**时不再换：上一轮我方把「门被打开」换成了
        # 「门开着」，客户不认、又照自己那句打一遍「门被打开」——再换一次就等于他改不回
        # 自己的词（台上实测：点那颗按钮走得通，打字这条路被这一行堵死过）。
        _prev_offered = {core.norm_label(str(x)) for x in (base.get("offered") or [])}
        _now = {core.norm_label(str((one or {}).get("label") if isinstance(one, dict) else one))
                for one in (ext.get("focus_events") or []) + (ext.get("mute_events") or [])}
        if not (_now & _prev_offered):
            ext, _swapped = core.open_state_swap(ext, _open_obj, _open_state)
        if _swapped:
            # 原话那条并进出路那排（① 那格与 note 那句都从这一格现算，不另造一份），
            # 换过去那条按"我方起的写法"留痕（宏视规则列表要标出这不是客户原话）。
            # ``offered`` 必须一起记：那一排点下去走的是"换说法"那条通道
            # （:func:`common.alarm_core.drop_approximate_rules`），只记 ``nearest`` 的话
            # 客户回头说「门被打开」会变成**两条并存** —— 台上实测就是这样。
            ext = dict(ext, nearest=[_swapped], approximate=[_open_state],
                       offered=[_swapped],
                       # ``label_ok``：这一族**不再另问一句「按哪个说法设」**。
                       # 那条追问是 12-10 为「我方凭空起了个词」定的，而这里换过去的那条
                       # 不是猜的——是同物件的状态写法，且原话那颗按钮就在同一屏 ① 那一格里
                       # （点了就换回来，台上实测）。多问一句只会把「几点到几点」往后推一轮。
                       label_ok=True)
            _family_swapped = True
    # 「学习/写作业」这一族（12-10 他这三句连着定的：「算能判」→「按这种方式：说破判不了、
    # 先按降级那条设」→「或者儿童玩手机或儿童看书都可以，反正是让客户选有啥关系？」）。
    # 落点：**默认那条是判得了的，其余几条在同一格里可点**，不替客户定死哪条对；
    # 替代写法优先取模型给的那几条（「儿童玩手机」「儿童看书」这种我方剥不出来），
    # 模型没给才退到"剥掉行为"那条（剥不出位置就不换）。判据与护栏见 core.study_swap。
    if core.study_said(text):
        _prev_offered = {core.norm_label(str(x)) for x in (base.get("offered") or [])}
        _now = {core.norm_label(str((one or {}).get("label") if isinstance(one, dict) else one))
                for one in (ext.get("focus_events") or []) + (ext.get("mute_events") or [])}
        if not (_now & _prev_offered):          # 这句就是在挑上一轮摆过的那条：不再换
            ext, _study_old, _study_rest = core.study_swap(ext, text)
            if _study_old:
                # 换过去的那条按「我方起的写法」留痕；其余几条（模型给的 + 他的原话）
                # 进 offered，点下去走现成那条换说法通道，不会变成两条并存。
                # ``_study_kept`` 是这一屏实际设上的那条，出口那句「先按 X 设置了，
                # 还能改成 Y、Z」要说破的就是它（他要的是当场说清，不是悄悄换个写法）。
                _study_kept = [x for x in core.rule_labels(ext.get("focus_events"))
                               if core.norm_label(x) != core.norm_label(_study_old)]
                ext = dict(ext, nearest=_study_rest, offered=_study_rest,
                           approximate=_study_kept, guided=(_study_kept or [""])[0],
                           label_ok=True)
                _family_swapped = True
    # S3 切的那一刀：**方向这一族的否决权从三把正则挪到 `intent` 查表**（开关开着时才生效）。
    # 上面那把 `negative_change_said` + `label_polarity_ok` 只在关着时管（同一个出口、两条路）。
    # 已经在这一屏给了"换个能判的写法 + 说破"那两族（开合状态 / 学习）不参与这一刀 ——
    # 记号是流程自己上的 `_family_swapped`，不是模型那格的 `label_ok`（模型能自己填同名字段）。
    if intent_v2 is not None:
        now = core.rule_labels(ext.get("focus_events"))
        decision = core.intent_decision(intent_v2, now, text)
        ctx["intent_decision"] = decision
        # `fanout` 的落点（12-13 他定的口径）：「所有事件都报」里**哪些事件他没说**，
        # 这跟"没说"是同一件事 —— 所以不替他填常见清单，而是当场问「是指哪几类」。
        # 时段本来就是一条规则共享、区域可按事件分别挂，所以不需要拆成多条规则。
        if decision == "fanout":
            raise FlowSuspend(core.ask_question(core.ASK_EVENTS, lang, core.draft_default(), text),
                              options=core.ask_options(core.ASK_EVENTS, core.draft_default(), text),
                              asked=core.ASK_EVENTS)
        # 写法本身已经是状态形式（「卷帘门开启」「门开着」）：那没有"要前后两帧"这件事可拒
        _state_already = any(
            core.open_state_wording(x)[1] and core.norm_label(core.open_state_wording(x)[1])
            == core.norm_label(x) for x in now)
        _dir = str(intent_v2.get("direction") or "")
        _subj = str(intent_v2.get("subject") or "").strip()
        # 泛指对象（「目标消失了」）不进这两档：落「目标不在」是一条没人能核对的空规则，
        # 让它往下走到"没落到对象"那一问 —— 那一问问的正是「是样什么东西」
        # 泛指对象**不由代码列词判**：提示词第 6 条要求客户说「目标/那个」这类没点出东西时，
        # `subject` 留空 —— 空就是"这句还不知道要盯什么"，走问对象那一屏
        # 泛指这一格由模型答（`subject_named`）：上一版只看 subject 是否为空，
        # 实测同一句两次答案不同（一次留空、一次答「目标」）—— 靠字段留空当判据太脆
        _generic = (not _subj) or (intent_v2.get("subject_named") is False)
        # 模型答"这句没点出具体东西"(`subject_named=false`)时**一律先问对象**，
        # 不看方向有没有算成 unknown —— 出处核对把方向降掉是另一回事，
        # 而"没主体"这条判据已经由模型答在这一格里（不靠词表，也不靠字段留空）
        if (intent_v2.get("subject_named") is False) or (_generic and core.adjacent_fallback(_dir)):
            # 「目标消失了」这种连"是什么东西"都没说：落任何写法都是替客户编一条。
            # 上一版让它往下走，结果装了模型给的「人员出现」—— 客户整句没提人，比空规则更坏。
            # 所以当场问清对象（那一问的判据与候选见 core.ask_options / no_event_text）
            # 这一屏要带着「对象没说出来」那个记号去算问句与候选：拿干净草稿算，`ask_options` 里
            # 那道「不兜默认写法」的闸就不生效，屏上照样出「先按『人员出现』给您设上」+ 一颗
            # 「人员出现」—— 12-13 现场那句问的就是这一处（对象都拆不出来，为什么还在往后推进）
            # 记号要挂在**带得住的那份草稿上**：这一屏挂起时不带 `state`，回包里的
            # `unconfirmed` 是从挂起前那份草稿算的（没有记号 → ②③ 照样列出来），
            # 12-13 真模型验收第一遍就是这样未达标的。带上 `state=_stop` 之后
            # 游标与"三格一起交"那颗都只剩对象这一格。
            # 为什么用 `base` 而不是新草稿：答题那一轮（客户回「晚上10点后」）base 里
            # 有上一句立好的规则，拿干净草稿覆盖就等于把已有规则抹了。
            _has_rule = bool(core.rule_labels(base.get("focus_events"))
                             or core.rule_labels(base.get("mute_events"))
                             or base.get("mute_abstract"))
            if _has_rule:
                # 客户这是在**回答上一问**（回的是「晚上10点后」这种，段1 对它当然答
                # "没说出东西名"）：此时对象早就定好了，记号一立就等于把游标永远卡在①，
                # 所以这一轮只按今天的形状问一句候选，不改游标、也不动已有规则
                _stop = dict(base)
            else:
                _stop = dict(base, object_pending=True, focus_events=[], mute_events=[])
            # 12-14 他这句「所有没对象的回复都成了统一模板，很生硬」：这一闸挂起时，
            # 解释来源按序：段2 那句过闸的 `unsupported_reason`/`gap` → 段1 判没对象时
            # 顺带写的 `subject_note`（也要过六道闸）→ 都没有才退回固定问句。
            # 屏上那句从此带着「您说的哪个词为什么对不上」（判据见 no_event_text / model_say_ok）。
            _say = core.no_event_reason(ext, text) or core.model_say_ok(
                str((intent_v2 or {}).get("subject_note") or ""), lang=lang)
            _q = (core.no_event_text(text, lang, _say) if _say
                  else core.ask_question(core.ASK_EVENTS, lang, _stop, text))
            raise FlowSuspend(_q,
                              options=core.ask_options(core.ASK_EVENTS, _stop, text),
                              state=_stop,
                              asked=core.ASK_EVENTS)
        if decision == "adjacent" and not _family_swapped and not _state_already \
                and not _generic and (core.adjacent_fallback(_dir) or now):
            # 12-13 他把这一条提成关键规则（提示词第 6 条）：客户说的是**原因**，落的是它导致的、
            # 这一帧看得见的**结果状态**（「快递被拿走」→「快递不在」、「增氧机停了」→
            # 「增氧机停止运转」），确认屏跟客户念的就是这个结果。
            # 上一版这里回的是「可以先设成…」那一屏，客户点了那颗之后下一轮又被同一刀拒回去
            # （12-13 实测第二轮仍 unsupported）—— 那一屏不落草稿，`offered` 记不住。
            # changed 与 absent 同一条口：实测模型对「增氧机停了」已经把结果态写进 focus_events
            # （`增氧机停止运转`、`车辆不在原位`），是代码只看 nearest 才把它丢掉的。
            _clue = str(((intent_v2.get("evidence") or {}).get("direction") or "")).strip()
            _word = _clue or core.direction_word(_dir)

            def _same_side(one):
                s = str(one or "").strip()
                if not s or not core.label_polarity_ok(text, s, _dir):
                    return False      # 客户要"没了"就不能拿"出现"顶替他
                # 照抄客户那句动作线索的（「门被打开」原样回来）不是结果状态，落下去是一条
                # 永远不会命中的规则；模型真给出状态写法时不带那个尾巴
                _echo = bool(_clue) and (core.norm_label(s).endswith(core.norm_label(_clue))
                                         or core.norm_label(s) == core.norm_label(_subj + _clue))
                if _echo:
                    # 12-14 热修：两把让路，都是**平台已有的轴**，不新立词表——
                    # ① 段1 已把它答成结果状态写法（「货物倒塌」「消防栓被挡住」族）；
                    #    段1 那一轮没答上时清单是空的，老过滤器会连原词状态一起误杀（现场：
                    #    同一句三次跑两次直解一次「做不到」），所以还有②；
                    # ② 照客户原词落（子序列，判据同 :func:`kept_own_state_word` 在观测轴那处）
                    #    = 这句本来就说的这一帧看得见的样子，不是我方复读动作原话。
                    #    「门被打开」那族轮不到这里：openable 在前一步已换成「门开着」。
                    if core.kept_own_state_word(text, s):
                        return True
                    if core.norm_label(s) in {core.norm_label(x)
                                              for x in (ext.get("step_events") or [])}:
                        return True
                    return False
                return True

            _way = [x for x in now if _same_side(x)]
            _way += [x for x in (str(one or "").strip() for one in (ext.get("nearest") or []))
                     if x not in _way and _same_side(x)]
            if not _way:
                # 一条同向写法都没有：照实说做不到。**不能退回 `_adjacent_exit`** —— 那条会拿
                # focus_events 里的「X出现」组一句"可以先设成…"，正是把相反的事包装成退一步方案
                return _no_way_out(usage, lang, _word, intent_v2)
            _family_swapped = True
            _result_landed = True
            _landed_word = _way[0]
            _landed_clue = _clue
            # 第一条当默认落点，其余几条仍是可点的出路（同「联想那几条」的口径）
            ext = dict(ext, focus_events=_way[:1],
                       offered=list(dict.fromkeys([*(ext.get("offered") or []), *_way])),
                       approximate=list(dict.fromkeys([*(ext.get("approximate") or []),
                                                       _way[0]])),
                       # ``label_ok``：这条写法不是凭空猜的，是客户那句的结果状态，
                       # 不再另问一句「按哪个说法设」（多问一轮只把「几点到几点」往后推）
                       label_ok=True)
        if decision == "adjacent" and not _family_swapped and not _state_already and not _generic:
            # 「差在哪一层」那句念的是**客户自己那几个字**（`evidence.direction` 是照抄原话、
            # 且过了出处核对的那格），不再由正则从字表里挑一个词
            word = str(((intent_v2.get("evidence") or {}).get("direction") or "")).strip() or "被拿走"
            subject = str(intent_v2.get("subject") or "").strip()
            # 写法这一刻可能还没落进 focus_events（真模型走的是 `nearest` 那条降级），
            # 空着就由出口按判点表的形状现算（「快递」→「快递出现」）并过一遍出路那道闸
            return _adjacent_exit(usage, lang, word, (now or [""])[0],
                                  ext.get("nearest") or [], intent=intent_v2, subject=subject,
                                  said=core.intent_said(ext, text),
                                  # 变化/缺失这两档**不拿「X出现」领排**：客户问的是"不在了/变了"，
                                  # 把主体出现放第一个就是把需求反过来设（12-13 他这条：
                                  # 「这明明是两个相反的事情，你不是在忽悠谁」）
                                  label=("" if core.adjacent_fallback(_dir)
                                         else core.intent_label(intent_v2)),
                                  direction=str(intent_v2.get("direction") or "changed"))
    if core.reset_requested(ext, text):
        # 外语句子（"let's start over"）中文尺子量不出来，由模型这一格认。
        # 这里只留一个记号，不自己拼那一屏：会话号换新的、旧挂起当场取消，这些事
        # 接口层只有一处做（_reset_screen），步骤再写一遍就成了两套行为。
        return StepResult.success({"draft": core.draft_default(), "reset": True,
                                   "summary": "", "signals": core.signals(ext),
                                   "usage": usage}, valuetype="json")
    if core.identify_ask(ext):
        # 「是货车还是叉车」这一档（12-10 他拆的）：客户在问识别结果，但**对象他自己说得出**，
        # 所以不回那段「看不看得到」，而是把他说的那几个对象写成能直接设的说法让他点。
        # 写法由模型给（``nearest``，第 9 条 identify 那一档），程序只核形状；
        # 模型给不出（话里确实没有认得出的对象）才落回能力说明那句。
        cands = [str(x or "").strip() for x in (ext.get("nearest") or []) if str(x or "").strip()]
        cands = list(dict.fromkeys(cands))[:3]
        if cands:
            raise FlowSuspend(core.ui_text("identify_pick", "cn", names="、".join(cands)),
                              options=cands,
                              display=(core.ui_text("identify_pick", lang, names="、".join(cands))
                                       if core.wants_display(lang) else ""))
        # 一个对象都没点出来：说出**缺的是哪一块**并引导他补，而不是回那段能力说明，
        # 也不是拿清单里那八个词摆一排按钮（「门口那个是啥」→「人员出现/车辆出现/宠物出现」
        # 那种就是没依据的按钮，12-09 他定过「没依据就不给按钮」）。
        raise FlowSuspend(core.ui_text("identify_need_object", "cn"),
                          options=[core.NO_QUESTION],
                          display=(core.ui_text("identify_need_object", lang)
                                   if core.wants_display(lang) else ""))
    if core.capability_ask(ext, text):
        # 外语句子（"can you see behind the shelf?"）中文尺子量不出来，由模型那一格认。
        # 认成问句就按「只答不存」那一屏走 —— 比把它抽成一条规则存下去便宜得多：
        # 客户本意是问一句，配置却被改掉，而下一屏的复述句看着完全合理，没人会发现。
        out = _capability_answer(ctx, lang, text, ext)
        if out is not None:
            return out
    if not ext.get("understood") or not ext.get("supported"):
        # P4：能力边界 SET 句（做不到、只有替代、没落事件）→ 说清做不到 + 候选作选项，
        # 不走下面 guided 的「先按X列进规则」。判据只用现有结构化信号，不加词表、不改段1。
        if (ext.get("supported") is False
                and str(core.signals(ext).get("intent_kind") or "") == "set"
                and not (ext.get("focus_events") or ext.get("mute_events"))
                and (ext.get("nearest") or [])):
            _capability_boundary(ctx, lang, text, ext)
        # 先试转写：这句做不到、但模型给了「改成什么就能设」，那就替客户起好草稿、
        # 进确认屏（12-07 他拍：能引导完成的就别当拒绝）。转写不了才回不支持。
        draft0 = core.merge_draft(base, ext, text)
        drop = core.suspicious_labels(draft0) or core.rule_labels(ext.get("focus_events") or [])
        guided = core.guided_downgrade(ext, draft0, drop=drop, lang=lang)
        if guided is not None:
            # 转写那一路也要过一遍常规收尾：以前只有正常路径过，于是「只在工作日早上」
            # 这种句子被转写之后就跳过了生效日兜底，days 落成空的（12-07 复跑照出的第 4 条）
            guided = _finalize_draft(guided, text)
            chosen = (guided.get("approximate") or [""])[0]
            # 气泡那句与可点那排由同一处算（core.guided_parts）：12-09 客户第 1 条
            # 「这句我按「人员出现」设的。最接近、而且能设上的有这几个：「人员出现」…」
            # 那种自我重复，就是两处各拼一遍拼出来的
            _sentence, block = core.guided_parts(ext, chosen, text, "cn")
            _sentence_disp, block_disp = (
                core.guided_parts(ext, chosen, text, lang) if core.wants_display(lang)
                else ("", None))
            return StepResult.success({"draft": guided,
                                       "intent": intent_v2,
                                       "summary": ext.get("summary", ""),
                                       "signals": core.signals(ext),
                                       "nearest": ext.get("nearest") or [],
                                       "gap": ext.get("gap") or "",
                                       "guided": chosen,
                                       # 其余几条近似说法照旧带出去（11-30 那个接口变更不缩）：
                                       # 转写只替客户起了一条，别的还在 ``alternatives.options`` 里，
                                       # 客户不认可点另一条，不用重录
                                       "alternatives": block,
                                       "alternatives_screen_note": (
                                           str((block_disp or {}).get("note") or "")),
                                       "usage": usage}, valuetype="json")
        if flagged:
            # 尺子命中而模型没给出路：这才回真正的那句「做不到」。句子按哪一把尺子分开说，
            # 米数和「东西被移动」不是一回事，混成一句客户就不知道下一步该做什么。
            dist = core.distance_said(text)
            if dist:
                # 米数量不出来，但客户的对象词就在手上：给一颗能点的出路，别只留一句拒绝（A5）
                way = _way_out_block(intent_v2, ext)
                return StepResult.fail(
                    f"{ec.NOT_SUPPORTED}: {core.ui_text('distance_unsupported', lang, said=dist)}",
                    valuetype="json",
                    data={**billed(usage), **({"alternatives": way} if way else {})})
            # 模型一个联想都没给时，用客户对象词补一条（A5）：这一屏不能只剩一句"做不到"
            way_ext = dict(ext)
            _lab = core.intent_label(intent_v2) if intent_v2 else ""
            if _lab and not (way_ext.get("nearest") or []):
                way_ext["nearest"] = [_lab]
            sentence, block = core.change_unsupported(text, lang, way_ext)
            return StepResult.fail(f"{ec.NOT_SUPPORTED}: {sentence}", valuetype="json",
                                   data={**billed(usage), "alternatives": block})
        # 「这句不支持」是模型答完才判的，那一次调用的钱照样花出去了 —— 语料里三成输入
        # 走的就是这条出口，不带上账就成了「越多人问不支持，越说不清烧了多少」。
        # 环境现象那句勿扰（「光影变化不用报」「镜头反光别吵我」）：模型没勾 ``mute_abstract``
        # 时程序按词表兜一次 —— 这一族本来就是"整类都别报"，落到事件清单上是错的，
        # 判方向靠句子里那个"别/不用"，不猜别的
        if (not (ext.get("focus_events") or ext.get("mute_events") or ext.get("mute_abstract"))
                and core.is_abstract_mute([text])
                and re.search(r"别|不用|不要|不提醒|免打扰", text)):
            ext = dict(ext, mute_abstract=True)
        # 这句没说到任何一个要盯的对象（「工作日早上」「中英文混输的提醒设置」）。
        # 分两种走法（DEV S-047/S-053 与 S-060/S-075 四行的期望不一样）：
        # ① 这句里**还有别的需求要素**（指了一处、说了时段、说了"别推"）—— 客户是在设规则，
        #    只是没说对象 → 交回追问那一问（带可点的候选），不是一个失败出口；
        # ② 整句除了时间、场景什么都没有 → 当场问一句，一次模型都不再多打。
        if not (ext.get("focus_events") or ext.get("mute_events") or ext.get("mute_abstract")
                or ext.get("nearest")):
            # 「每天傍晚」这类只说了周期/代称的也算"还有别的要素"（DEV S-048 期望=能、
            # 动作是追问后设）：客户确实在设规则，只是没说对象
            if (core.region_pointing(text) or core.windows_of(ext) or core.time_pointing(text)
                    or core.is_abstract_mute([text]) or core.cycle_phrase({}, text)
                    or core.days_from_text(text) or core.alias_tr(text)[0]
                    or core.alias_tr(text)[1]):
                ext = dict(ext, understood=True, supported=True)
            else:
                # 屏上那句优先用模型自己的解释（引用客户那个词），过不了闸才回模板
                return StepResult.fail(
                    f"{ec.NEED_MORE_INFO}: {core.no_event_text(text, lang, core.no_event_reason(ext, text))}",
                                       valuetype="json", data=billed(usage))
        # 上面那一档认到了"这句还有别的要素"时，ext 已经被改回 understood/supported=True：
        # 那就**别再回做不到**，带着空事件往下走，由追问那一问把对象问出来（S-060/S-075）。
        if ext.get("understood") and ext.get("supported"):
            pass
        else:
            # 带 NOT_SUPPORTED 码：宏视那句「按异常状态做业务兜底」要的是能判值的码，
            # 而模型给的业务文案是会为了让人看懂而改的句子，不能当分支条件。
            return StepResult.fail(f"{ec.NOT_SUPPORTED}: {core.unsupported_text(ext, lang)}",
                                   valuetype="json", data=_dead_end(usage, ext, lang))
    if base["focus_events"] or base["mute_events"]:
        # 草稿里已经有事件 = 这是接着说的一句。整份意图正文那一趟倾向把草稿那份清单原样
        # 抄回来（11-26 实测 6 轮只并上 3 轮），所以再拿一份只问「这句新提到哪些事件」的
        # 小正文补抽一遍，并集由程序做 —— 客户说的「有车辆也提醒」不该被下一句顶掉。
        # 代价只在追问轮付：第一句没有草稿，这一步一次都不多打。
        more: dict = {}
        ext2 = await core.extract_events_only(text, lang=lang, usage_out=more,
                                              regions=base.get("regions"),
                                              **pp.llm_args("understand"))
        for k, v in more.items():
            usage[k] = usage.get(k, 0) + v if isinstance(v, (int, float)) else v
        for key in ("focus_events", "mute_events"):
            # merge_rule_lists 而不是 rule_items(两份拼一起)：补抽那一份的小正文只问「这句
            # 说了哪些事件」，回的是裸字符串，直接拼接会把主正文好不容易标好的
            # {"label":..., "regions":[...]} 拍平成字符串 —— 真链路两句连调（12-01）实测
            # 到的正是这个：客户第二句换了块，检测区域还停在第一句那块。
            # rule_items 只负责把不合形状的条目丢掉，这里交给按标签并集的那一个。
            ext[key] = core.merge_rule_lists(ext.get(key), ext2[key])
    # 模型偶尔会把句子里的动作推断成一个地点（「有人进店」→ region=「店铺」），而用户从没说过
    # 任何一块 —— 那种说法不算用户指定的区域，否则下一问就是「你说的这块对不上画面」，
    # 客户只会莫名其妙（判据与实测见 :func:`common.alarm_core.region_is_the_users_own_words`）。
    if ext.get("region") and not core.region_is_the_users_own_words(
            ext["region"], text, base.get("regions")):
        ext = {**ext, "region": None}
    ext = _keep_spoken_region(ext, text, base)
    # 同一道检查也管正常那一路：这句自己给出的写法没主体时，主体从上一份草稿带过来
    draft = _finalize_draft(core.reseat_count_subject(
        core.merge_draft(base, ext, text), base)[0], text,
        landed=_landed_word, clue=_landed_clue, intent=intent_v2)
    # 「学习」那一族在程序侧换过去的那条也走这一格说破（上面 study_swap 那段设的 ``guided``）：
    # 出口那句「先按 X 设置了，还能改成 Y、Z」读的就是这里，不另起一句。
    guided_from = str(ext.get("guided") or "")
    # 已经按「原因→结果状态」落好写法的那一句不再过这把尺子：尺子说的是"这动作单帧判不了"，
    # 而落下去的已经是判得了的结果状态（「增氧机停了」→「增氧机停止运转」）。再过一遍会把
    # 刚落的写法当成"模型把判不了的一层写进了标签"，退成那句「没说要盯什么」
    if flagged and not _result_landed:
        # 尺子命中而模型说「能设」：它按字面起出了标签（「货架两米内人员出现」「人员结账」），
        # 存下来就是「配好了，但每一帧都给一个没依据的命中」。转写成它能给的近似说法并留痕；
        # 给不出路时才回那句「做不到」（同一句为什么做不到，两把尺子分开说）。
        guided = core.guided_downgrade(ext, draft, drop=core.suspicious_labels(draft), lang=lang)
        if guided is None:
            dist = core.distance_said(text)
            if dist:
                # 米数量不出来，但客户的对象词就在手上：给一颗能点的出路，别只留一句拒绝（A5）
                way = _way_out_block(intent_v2, ext)
                return StepResult.fail(
                    f"{ec.NOT_SUPPORTED}: {core.ui_text('distance_unsupported', lang, said=dist)}",
                    valuetype="json",
                    data={**billed(usage), **({"alternatives": way} if way else {})})
            # 模型说「能设」却把判不了的那一层写进了标签里（「增氧机停了/水面有漂浮物」→
            # 它给 ["增氧机停止","水面漂浮物出现"]）：这句里**自己就有能设的那条**。
            # 摘掉踩尺子的那条，剩下的按转写留痕走 —— 出路仍全部来自模型这份输出，
            # 我方不建映射表、不凭空起写法（DEV A-035 期望的就是「水面出现漂浮物」+说明）
            # 12-11 他把这条口径改回来了：「后面不是说用大模型来判定吗？你咋还拿正则来拦？」
            # 「拿走了」确实是个过程，但正常语义理解可以降级成「包裹移出这块区域」——
            # 那是单帧判得出的。所以**不再用变化词把模型的候选摘掉**：给什么就按它降级，
            # 能不能落地由"画面里有没有那个主体"判（见 common/alarm_say 的 watch），
            # 而"这要靠前后两帧"这件事由下面那句说破，不靠拒。
            keep = [w for w in (core.rule_labels(ext.get("focus_events"))
                                + core.rule_labels(ext.get("mute_events")))
                    if core.way_out_candidate(w) and core.label_polarity_ok(text, w)]
            if keep:
                guided = core.guided_downgrade(dict(ext, nearest=keep, gap=""), draft,
                                               drop=core.suspicious_labels(draft), lang=lang)
        if guided is None:
            # 模型一个联想都没给时，用客户对象词补一条（A5）：这一屏不能只剩一句"做不到"
            way_ext = dict(ext)
            _lab = core.intent_label(intent_v2) if intent_v2 else ""
            if _lab and not (way_ext.get("nearest") or []):
                way_ext["nearest"] = [_lab]
            sentence, block = core.change_unsupported(text, lang, way_ext)
            # 出路一个都给不出（「看好那边那块」「我只想看这块」这种指代不明）：
            # 那不是在说"这件事判不了"，是**还没说清要盯什么** —— DEV 那页 S-047/S-053/A-023
            # 三行期望的是追问一句，不是回「做不到」。有出路时照旧（那句说清了差在哪一层）。
            if not (block or {}).get("options"):
                # 同上：这一屏也优先贴客户那句的模型解释（判据与上面同一处，不另写一份）
                return StepResult.fail(
                    f"{ec.NEED_MORE_INFO}: {core.no_event_text(text, lang, core.no_event_reason(ext, text))}",
                                       valuetype="json", data=billed(usage))
            return StepResult.fail(f"{ec.NOT_SUPPORTED}: {sentence}", valuetype="json",
                                   data={**billed(usage), "alternatives": block})
        draft = guided
        guided_from = (draft.get("approximate") or [""])[0]
        if core.unreadable_change(text)[0]:
            # 变化类降级成功：把"这句要靠前后两帧"记进草稿，出口那句说破读它
            # （判据见 :func:`common.alarm_core.change_said_note`）
            draft = dict(draft, change_said=core.unreadable_change(text)[0])
    # 「第N格」这一层：这句点了格号且布局推得出来时，把那一格算成一块临时检测区域，
    # 只绑**这句带来的**那几条规则（三条护栏与撤块时机见 core.bind_panel）
    # 逐条确认那一屏的候选来源（12-10 定的「候选改模型联想」）：`nearest` 只活在模型这一份
    # 输出里，追问那一步拿不到 —— 存进草稿（内部键，对客报文里不出现）才能被 `ask_options` 读到。
    # 12-13：这一行以前直接抄模型原始 `nearest` —— 同一批标签在出路那一屏被拦、在这一屏成了
    # 按钮（点一下还直接进 focus_events）。闸挪到写入这一处，四个读的人共用一份名单
    # （判据见 :func:`common.alarm_core.slot_candidates`）
    # 12-14 并入 fe-fix 那把同族尺子：这句落成的写法带「没穿/未戴」那层限定时，丢了限定的
    # 候选挡掉（现场「没穿反光衣/工服通知我」曾给「人员出现」当降级候选；判据见
    # core.drops_attribute，闸已收进 slot_candidates，这里只把落库写法递进去）
    _sc = core.slot_candidates(ext.get("nearest"),
                               core.rule_labels(ext.get("focus_events"))
                               + core.rule_labels(ext.get("mute_events")))
    if _sc:
        draft = dict(draft, slot_choices=_sc)
    # 位置对上了某一处块：记进草稿（内部键，对客报文里不出现）给区域那一问用 ——
    # 绑不绑由客户点一下决定，不在这里替他定
    _g = ctx.get("intent_guess") or {}
    if _g.get("regions"):
        draft = dict(draft, region_guess=_g["regions"], place_said=_g.get("place") or "")
    # 12-13 缺口①要读的两格记账（都是内部键，不进对客 config、不进提示词）：
    # - ``place_said`` 以前只在**对上某一块**时才记，可"他说了一处但对不上"与"一个地点都没说"
    #   是两句不同的话 —— 问句要分清，措辞不能都写成「您说的那一块」；
    # - ``region_hint`` 记段1 那一格的答案（``needs_region``），**只在这句真带进一条新规则时**记：
    #   挂着「要不要几点到几点」时客户回一句「全天」，那一轮不该被劝去框区域。
    #   每次现算、不无条件留旧账（缓存那一轮不重跑，挂起回来的那一屏仍带同一格）。
    _it = intent_v2 or core.sanitize_intent(ext)
    if _it.get("place") and not str(draft.get("place_said") or "").strip():
        draft = dict(draft, place_said=str(_it["place"])[:24])
    draft = dict(draft, region_hint=bool(_it.get("needs_region")
                                         and core.labels_added(base_labels, draft)))
    # 原话存进草稿：游标和「这句提过哪几格」的判据必须看**客户那句**，不能看当轮 text
    # —— 答题那一轮 text 已是「全天」这种答案，数不出他提过事件和区域
    # （12-10 端到端实测：开关开着时第一问仍是 time，events/area 两格根本没问）
    # 原话只在**开新规则**那一句写；答题那一轮 `text` 是「人员进入」「全天」这种答案，
    # 覆盖上去会让游标在第二轮数不出他原话提过哪些格（12-10 端到端照出来的）
    # 原话只在**开新规则**那一句写。两种情况不算开新规则：
    # ① 草稿里已经带着上一句的原话（跨轮续跑）；
    # ② 这一轮是在**回答刚才那一问**（`_suspend_asked` / `__decision__` 有值）——
    #    此时 text 是「人员进入」「每天」这种答案，覆盖上去会让游标在下一轮数不出
    #    客户原话提过哪些格（12-11 真点实测：`slot_total` 从 3 缩成 2，
    #    「周末」「宠物不要提醒」两格没进序列，末屏 days/mute 全空 = 客户说的被丢了）
    _answering = bool(ctx.get("_suspend_asked") or ctx.get("__decision__"))
    _kept = str(base.get("said_text") or "").strip()
    draft = dict(draft, said_text=(_kept or ("" if _answering else text) or text))
    if not _answering and core.slot_flow_on(ctx.get("tenant_id")):
        # 重跑一轮后按**值**作废确认：换掉的那一类要重新确认，没换的留着
        # （12-11 走查实测两件事：同一会话再说一句新需求，四类不用再点就直接落末屏；
        #  而整格清掉会让「在②打了一句时间」这种改动把已经点过的①也退回去）
        draft = core.recheck_confirmed_vals(_marks0, _vals0, draft)
    draft = core.bind_panel(draft, text, core.labels_added(base_labels, draft))
    # 这一格只在这一句里有效：每次 understand 现算，不无条件写就会留旧账（上一句没认出来、
    # 这一句认出来了还挡着游标）。挂起续跑那一轮缓存不重跑，所以答同一问时标记仍在，不会跳格
    draft = dict(draft, object_pending=bool(_pending_object))
    return StepResult.success({"draft": draft, "intent": intent_v2,
                               "summary": ext.get("summary", ""),
                               # 这一句新带进来的那几个写法：回答数量那一问时要摘的就是它们
                               # （模型洗干净标签之后，光看写法认不出"这句没给准数"，判据见
                               #  :func:`common.alarm_core.drop_vague_counts`）
                               "added": core.labels_added(base_labels, draft),
                               # 「这句是按姿态推断的」那一类，模型同时给的可设写法也要带下去：
                               # 确认屏要把它们做成可点选项（12-07 他拍的「建议 + 点选」）。
                               # 存的是模型那两份原文，出口那一条路（判不支持）读的是同一份，
                               # 不在这里做形状闸 —— 闸在 alternatives_block 那一处，只有一处。
                               "nearest": ext.get("nearest") or [],
                               "gap": ext.get("gap") or "",
                               # 模型判的那六格（时段方向、代称、推断类…）随正文带下去，
                               # clarify_time 与出口都读这一份，不各自再问一遍模型
                               "signals": core.signals(ext),
                               # 转写来的那条是哪一条（出口那句「这条不是你原话」读它，
                               # 没有转写就是空，出口不加那一句）
                               "guided": guided_from,
                               "usage": usage}, valuetype="json")


@step(desc="歧义澄清：事件/场景/区域说不准时追问，点选不花钱（文档 3.3.2.2 C 类）",
      requires=["understand"])
async def clarify_scope(ctx: dict) -> StepResult:
    """一次运行最多问一个歧义，答完就不再问第二个。

    为什么不做多轮：挂起回来的只有一个答案字符串，步骤重入时没有任何地方记「刚问过哪类」，
    挨个问下去会出现「答完 A 又把 A 问一遍」。这里也不需要那个记录 —— 草稿来自
    ``understand`` 的缓存、一个字没变，把判据重算一遍得到的就是刚才那一类，于是
    「答完这一问还剩别的歧义」这件事交给用户下一句自然语言，比再造一层状态便宜。

    点选路径一次模型都不打：候选本来就是清单/推荐表里的原词，程序照同名落草稿；
    只有用户改成自由文本时才回到 ``understand`` 那套抽取（带着刚才那句问话进
    ``{pending}``，模型才知道这句是在回答什么）。
    """
    draft = ctx["understand"]["draft"]
    # 续跑时上一次挂起那一刻的草稿比缓存的 ``understand`` 那份**更新**：逐条确认在一轮里
    # 连着问几格，前一格点的那条写法和游标记账只在那一刻成形（12-11 端到端实测：不带回来
    # 就是「点了人员进入、回包还是人员出现」，且下一句又退回问第一格）
    _carried = ctx.get("_suspend_state")
    if isinstance(_carried, dict) and _carried:
        draft = {**draft, **_carried}
    # 原话一起传：模型会把「几个人聚集」洗成「人员聚集出现」，只看标签就永远不触发数量那一问
    # `place` 是新链路答出的位置词：写法里不再拼地点之后，"这句指了一处"只能从这一格看出来
    _place = str((((ctx.get("understand") or {}).get("intent") or {}).get("place")) or "")
    kind = core.ambiguity_kind(draft, str(ctx.get("text") or ""), place=_place)
    # 逐条确认（`ALARM_SLOT_FLOW`，默认关）。答题那一轮的 kind **不能重算**：
    # 那时 text 已是答案，重算会得到另一个值 —— 用挂起时带回的那一格。
    _resumed = ctx.get("_suspend_asked") or ""
    if _resumed and ctx.get("__decision__") is not None:
        kind = _resumed
    elif core.slot_flow_on(ctx.get("tenant_id")) and ctx.get("__decision__") is None:
        kind = kind or SLOT_KIND.get(
            core.next_slot(draft, _slot_said_text(ctx, draft), tuple(SLOT_KIND)), "")
    decision = ctx.get("__decision__")
    if decision is None:
        if not kind:
            # 三个条件用户第一句就说清了：这一步没惊动模型，记账要写 0 次而不是不给这格
            return StepResult.success({"draft": draft, "asked": "", "via": "",
                                        "note": "", "usage": {"calls": 0}},
                                       valuetype="json")
        return _ask_screen(ctx, kind, draft, str(ctx.get("text") or ""))
    ctx.pop("__decision__", None)  # 已消费，防同次续跑里后面的步骤误读为已确认
    answer = str(decision)
    # 出路那排在追问屏上也画，客户点它就走这一条回答路径 —— 同样得是换说法
    draft = _swap_if_choice(draft, answer)
    usage: dict = {}
    if kind == core.ASK_COUNT:
        # 回答这一问时先把没准数那几条摘掉：并集会把「3-5 个人」和「至少 5 个人」存成
        # 两条规则，而客户改的是同一件事（判据与摘错的风险见 core.drop_vague_counts）。
        # 「这句带来的那几个写法」也一并摘：模型会把「人多」洗成「人员出现」，那种标签
        # 自己不像模糊量，只按标签判就摘不掉，答完数量留下两条 —— 后者一有人就报（12-07 真链路）。
        draft = core.drop_vague_counts(draft, ctx["understand"].get("added") or [],
                                       str(ctx.get("text") or ""))
    picked = core.apply_choice(kind, answer, draft) if kind else None
    if picked is not None and picked.get("region_draw_first"):
        # 他在「按整张画面都算吗」那一问里选了「我先去圈一块」：这一轮**什么都不存**。
        # 存了就等于替他选了整张画面 —— 那正是他不要的结果；挂回这一问，圈好再说一句即可。
        lang = core.lang_of(ctx.get("lang"))
        raise FlowSuspend(core.ui_text("region_draw_first", "cn"),
                          options=[core.NO_QUESTION],
                          display=(core.ui_text("region_draw_first", lang)
                                   if core.wants_display(lang) else ""))
    if picked is not None and kind in SLOT_OF:
        # 记账落在**返回的草稿**上（挂起那步没有草稿可留）
        picked = core.slot_answered(picked, SLOT_OF[kind])
    if (picked is not None and kind in SLOT_OF
            and core.slot_flow_on(ctx.get("tenant_id"))):
        # 一屏一问：这一格刚点完，还有没确认的格子就**接着挂下一问**。少了这一刀，
        # 客户答完第一格直接掉到确认屏（12-11 端到端照出来的：该问三格只问了一格）
        _said = _slot_said_text(ctx, picked)
        nxt = core.next_slot(picked, _said, tuple(SLOT_KIND))
        if nxt:
            return _ask_screen(ctx, SLOT_KIND[nxt], picked, _said)
    if picked is not None:
        return StepResult.success({"draft": picked, "asked": kind, "via": "choice",
                                   "answer": answer, "note": "",
                                   "usage": {"calls": 0}}, valuetype="json")
    if not kind:
        # 没有这一问（五格都确认完了）：把这句当新需求放过，别拿空 kind 去取问句正文
        return StepResult.success({"draft": draft, "asked": "", "via": "", "note": "",
                                   "usage": {"calls": 0}}, valuetype="json")
    # 这一句是**回答**（客户自己打的），重述上一问时按这句里的数字走，与点选那条同一判据
    question = core.ask_question(kind, core.lang_of(ctx.get("lang")), draft, answer)
    lang = core.lang_of(ctx.get("lang"))
    try:
        ext = await core.extract_intent(answer, draft=draft, pending=question,
                                        usage_out=usage, lang=lang,
                                        **pp.llm_args("understand"))
    except ec.AlarmError as e:
        return StepResult.fail(e.as_text(), valuetype="json", data=billed(usage))
    except Exception as e:
        return StepResult.fail(ec.classify_exc(e).as_text(),
                               valuetype="json", data=billed(usage))
    if not ext.get("understood") or not ext.get("supported"):
        return StepResult.fail(f"{ec.NOT_SUPPORTED}: {core.unsupported_text(ext, lang)}",
                               valuetype="json", data=_dead_end(usage, ext, lang))
    if ext.get("region") and not core.region_is_the_users_own_words(
            ext["region"], answer, draft.get("regions")):
        ext = {**ext, "region": None}
    merged_src = _keep_spoken_region(ext, answer, draft)
    # 这一句里出现的写法（合并之前看，合并之后新旧两份已经并成一串分不出了）
    merged_fresh = (core.rule_labels(merged_src.get("focus_events"))
                    + core.rule_labels(merged_src.get("mute_events")))
    # 参数顺序是 (基准草稿, 这一句给的增量)：本行原来写反了 —— 把模型的原始输出当基准，
    # 于是 `understood/supported/nearest/gap` 这些内部键一路活到回包里当 `config`，
    # `confirm_text` 也因为草稿形状不对而成 None（12-10 他点「答数量那条是坏的」量的就是这里）。
    merged = core.merge_draft(draft, merged_src, answer)
    # 并完之后还有一道：模型自己同时回了「超过五人出现」和「多人出现」，草稿摘干净了
    # 也会在合并这一环重新留双（12-07 真链路）。不限 kinds：那句被**区域/时段**那一问
    # 顶掉时同样会留双（:8017 实测第 2 轮就是这种），而客户刚给的准数在哪一问里都优先。
    merged = core.drop_shadowed_vague(merged, merged_fresh)
    # 这一句是在回答**数量那一问**：数字归到那条规则的 ``count`` 格里，写法不动。
    # 为什么在这儿补而不是让模型直接给这一格：实测同一句答「4个」，它给的写法有四种
    # （4人出现 / 4个出现 / 4个scene出现 / 4个focusevents出现），数字长在写法里
    # 就等于同一条规则今天叫这个、明天叫那个（12-10 定的这一格）。
    if kind == core.ASK_COUNT or core.is_bare_count_answer(answer):
        # 数字进那条规则的 ``count`` 格，写法保持主体那句（12-10 定的这一格）。
        # 主体取**上一轮那条**而不是这一句新落的那条：12-10 实测答「3个」后模型把写法
        # 重述成「人员出现」，从 merged 自己推主体会推不出，那一格当场消失
        merged = core.apply_count_answer(merged, answer,
                                         core.rule_labels(draft.get("focus_events"))
                                         + core.rule_labels(draft.get("mute_events"))
                                         + core.rule_labels(merged.get("focus_events"))
                                         + core.rule_labels(merged.get("mute_events")))
    # 同一道检查也管这一路：这句自己给出的写法没主体时，主体从被这句顶掉的那几条带回来
    # （补不出就原样留着，不静默删客户刚设的那一格）
    if kind == core.ASK_LABEL:
        # 他没用按钮、自己打了一句：这就算对「按哪个说法设」表过态了，下一屏问时段，
        # 不再拿这句里新的转写痕迹把同一问顶回去（不记这一格会出现「答完又把这句问一遍」，
        # 判据与 :func:`common.alarm_core.ambiguity_kind` 里 ASK_LABEL 那一条同一处）
        merged = dict(merged, label_ok=True)
    if kind == core.ASK_EVENTS and not merged["focus_events"] \
            and not merged["mute_events"] and not merged["mute_abstract"]:
        # 追问都答了还是落不到任何事件上 —— 这才回那句「挑一个再说一句」（带上事件清单），
        # 不再一上来就判不支持。NEED_MORE_INFO 和 NOT_SUPPORTED 的差别就是宏视要的那一步：
        # 前者该把问题问回用户、等他补一句，后者只能显示「这句我们做不到」。
        return StepResult.fail(f"{ec.NEED_MORE_INFO}: {core.no_event_text(ctx.get('text') or '')}",
                               valuetype="json", data=billed(usage))
    if core.slot_flow_on(ctx.get("tenant_id")) and kind in SLOT_OF:
        # 打字回答也算把那一格表过态了：不记这一格，下一句又把同一格问一遍（点选那条同款）
        merged = core.slot_answered(merged, SLOT_OF[kind])
    return StepResult.success({"draft": merged, "asked": kind, "via": "model",
                               "answer": answer, "note": "", "usage": usage},
                              valuetype="json")


@step(desc="时间条件澄清：代称先套默认值，说不清才挂起等回答（看板确认=全天）",
      requires=["clarify_scope"])
async def clarify_time(ctx: dict) -> StepResult:
    draft = ctx["clarify_scope"]["draft"]
    iface = ctx.get("interface")
    if isinstance(iface, dict):
        # 界面上那份是**眼前的事实**（客户刚点了两块、勾了哪几块）。并在这一处而不是
        # ``clarify_scope``：续跑那一步是缓存的、根本不重跑，写在那儿等于没写
        # （12-09 实测：两块亮着点确认，回包 regions 空）。只并规则绑定这两格，
        # 其余照旧由抽取那一步说（判据见 :func:`common.alarm_core.merge_interface`）。
        draft = core.merge_interface(draft, iface)
    # 逐条确认（`ALARM_SLOT_FLOW`，默认关）：这一问该不该由时间发，**听游标的**。
    # 上一版只让 `clarify_scope` 听游标，时间这一步照旧无条件问 —— 于是游标算出的第二格
    # 「检测区域」被时段抢掉（屏上第 2/2 项显示成监控时间，区域那一格根本没出现），
    # 还把事件那格的话带到这一屏（12-10 他照出来的两处）。
    if core.slot_flow_on(ctx.get("tenant_id")):
        # 挂起那一刻的草稿随断点带回来并进来：不并的话续跑又从缓存的 understand 草稿起，
        # 前一格答的「已确认」和取值一起丢 → 答完又回头问同一格（12-11 测线照出来的）
        _carried2 = ctx.get("_suspend_state")
        if isinstance(_carried2, dict) and _carried2:
            draft = core.merge_draft(draft, _carried2, str(ctx.get("text") or ""))
        _said = str(draft.get("said_text") or ctx.get("text") or "")
        _all = core.slots_to_confirm(draft, _said)
        _pending = [x for x in _all if x not in {str(y) for y in (draft.get(core.SLOT_CONFIRMED) or [])}]
        _asked2 = str(ctx.get("_suspend_asked") or "")
        _dec2 = ctx.get("__decision__")
        # 游标点的下一格不是时间 → 由这一步接着问那一格（12-11 测线照出来的：
        # 上一版这里直接返回 success，于是答完事件那一格就一路走到确认屏，
        # 生效日/区域/勿扰 三格根本没机会问 —— 「一问一屏」变成「一问就完」）
        _SLOT_Q = {"events": core.ASK_EVENTS, "days": core.ASK_DAYS,
                   "area": core.ASK_REGION, "mute": core.ASK_MUTE}
        _SLOT_BACK = {v: k for k, v in _SLOT_Q.items()}
        if _dec2 is not None and _asked2 in _SLOT_BACK:
            # 这一问是上一轮由游标发出来的：落草稿 + 记「这一格已确认」，
            # 然后**回到游标接着问下一格**（12-11 测线照出来的：上一版这里直接返回 success，
            # 于是只问到第二格就进确认屏 —— 一问一屏变成一问就完）
            ctx.pop("__decision__", None)
            _applied = core.apply_choice(_asked2, str(_dec2), draft) or draft
            draft = core.slot_answered(_applied, _SLOT_BACK[_asked2])
            _all = core.slots_to_confirm(draft, _said)
            _done = {str(y) for y in (draft.get(core.SLOT_CONFIRMED) or [])}
            _pending = [x for x in _all if x not in _done]
            if _pending and _pending[0] != "time":
                _nxt0 = _SLOT_Q.get(_pending[0])
                if _nxt0:
                    # 与 `_ask_screen` 同一处选句：这两处以前各拼一遍问句，
                    # 于是「已有值 → 说确认句」那条判据只在其中一处生效（12-11 实测）
                    return _ask_screen(ctx, _nxt0, draft, _said)
            elif not _pending and "time" not in _all:
                return StepResult.success({"draft": dict(draft, time_said=True),
                                           "clarified": False, "note": "",
                                           "usage": {"calls": 0}}, valuetype="json")
            else:
                return StepResult.success({"draft": draft, "clarified": False, "note": "",
                                          "usage": {"calls": 0}}, valuetype="json")
        if _pending and _pending[0] != "time":
            _nxt = _SLOT_Q.get(_pending[0])
            if _nxt:
                return _ask_screen(ctx, _nxt, draft, _said)
            return StepResult.success({"draft": draft, "clarified": False, "note": "",
                                       "usage": {"calls": 0}}, valuetype="json")
        if "time" not in _all:
            # 这句没提时间、我方也没填过窗 → 逐条模式下不单独问时段：默认全天，
            # 确认屏那句念得出「全天」，要限时间说一句就行（不占一格废话屏）
            return StepResult.success({"draft": dict(draft, time_said=True),
                                       "clarified": False, "note": "",
                                       "usage": {"calls": 0}}, valuetype="json")
    # 只说了代称（打烊后、凌晨、上班时间…）时不再追问：按宏视 11-23 给的那张默认值表先填上，
    # 把「按 X 默认取 Y，要改直接说」写进 note，让下一屏一定念得出来。
    # 这一步排在「模型给了时间就用」之前。上线当天本机就撞出这一条：同一句
    # 「打烊后有人进店提醒我」，模型一会儿回 null（走查表、note 发得出去），一会儿自己编一个
    # 窗口（直接进确认屏、note 没了）—— 表是宏视定的默认值，模型猜的那一格没有出处，
    # 不能让用户看到的是「模型随口填的钟点」。
    # 反过来，句子里有钟点（8点、19:30）时 alias_tr 一律回 None，那条路仍归模型：
    # 「晚上10点后」不能被"晚上"两个字拽成 18:00~22:00。
    tr, word, inote = core.alias_tr(ctx.get("text") or "")
    hedged = ""
    sig = (ctx.get("understand") or {}).get("signals") or {}
    if not tr and not word:
        # 中文尺子没查到代称（外语句子），再吃模型归的那一格；钟点仍从表里出。
        # 但**先问客户原话一句**：说的是「快打烊」「打烊前」「还没打烊」时，模型会把它
        # 归成表里的「打烊后」，那个"快/前/没"字在归一结果里已经没了 —— 照套就是替客户
        # 定义了一个时间段（12-08 他定的口径：这种情况宁可让客户输入时间）。
        hedged = core.hedged_alias(str(ctx.get("text") or ""),
                                   str(sig.get("time_alias") or ""))
        if not hedged:
            # 带汉字的句子还要拿原话核一道：模型只被允许从七个词根里挑，「营业时间」这种
            # 没指方向的说法它会挑最近的（实测挑「开门前」→ 半夜那段），核不上就当没给。
            tr, word, inote = core.alias_from_model(sig, str(ctx.get("text") or ""))
    # 代称被否定那一族（「白天不用管，其他时间都要报」）：填窗必须填**补集**，
    # 且走说破那句 —— 判据与根因见 core.negated_alias_fill。
    _neg_tr, _neg_word = core.negated_alias_fill(sig, str(ctx.get("text") or ""))
    if _neg_tr:
        # 上面那条 `alias_from_model` 已经把「白天」填成 08:00~18:00 了 —— 这里**覆盖**它：
        # 客户说的是那一段不要报，存的就该是补集。判据与根因见 core.negated_alias_fill。
        tr = None
    if _neg_tr:
        _lang = core.lang_of(ctx.get("lang"))
        return StepResult.success(
            {"draft": dict(draft, time_ranges=[_neg_tr]), "clarified": True,
             "alias": _neg_word, "negated": True,
             **_pair("note", core.negated_note(_neg_word, _neg_tr, "cn"),
                     core.negated_note(_neg_word, _neg_tr, _lang), _lang),
             "answer": "", "usage": {"calls": 0}}, valuetype="json")
    # 这句自己提了代称（且没写钟点）：**段数与钟点一律从表出**，不用 `alias_tr` 的单段覆盖
    # 已有窗，也不留模型自己编的钟点（12-10 探针照出来的两处，判据见 core.alias_windows_from_text）
    _from_text = core.alias_windows_from_text(str(ctx.get("text") or ""))
    if _from_text:
        _lang = core.lang_of(ctx.get("lang"))
        _trs = [t for _w, t in _from_text]
        _note_words = "、".join(w for w, _t in _from_text)
        return StepResult.success(
            {"draft": dict(draft, time_ranges=_trs), "clarified": True, "alias": _note_words,
             **_pair("note", core.alias_note(_note_words, _trs[0], "", "cn"),
                     core.alias_note(_note_words, _trs[0], "", _lang), _lang),
             "answer": "", "usage": {"calls": 0}}, valuetype="json")
    if tr:
        return StepResult.success(
            {"draft": dict(draft, time_ranges=[tr]), "clarified": True, "alias": word,
             **_pair("note", core.alias_note(word, tr, inote, "cn"),
                     core.alias_note(word, tr, inote, core.lang_of(ctx.get("lang"))),
                     core.lang_of(ctx.get("lang"))),
             "answer": "", "usage": {"calls": 0}}, valuetype="json")
    # 「8-10不要提醒」：契约里 time_range 是提醒窗，模型今天填的是 08:00~10:00 —— 用户要静音
    # 的那两小时变成了只在那两小时打搅他。补集由程序算（查表 + 两个钟点互换），note 说清这一跳。
    # 判不准的那三种（多段、全天、两点相同）在这里不管 —— understand 那一步已经把模型那份摘掉了。
    lang = core.lang_of(ctx.get("lang"))
    neg, neg_word, _ambiguous = core.negated_window(ctx.get("text") or "")
    if neg:
        return StepResult.success(
            {"draft": dict(draft, time_ranges=[neg]), "clarified": True, "alias": neg_word,
             "negated": True,
             **_pair("note", core.negated_note(neg_word, neg, "cn"),
                     core.negated_note(neg_word, neg, lang), lang),
             "answer": "", "usage": {"calls": 0}}, valuetype="json")
    # 「no alerts between 9 and 18」这种外语写法，中文那把尺子（除了/以外/别吵…）一个字都
    # 量不出来 —— 于是模型填的正是被排除的那一段，而我们照存，客户要夜间、存成只推白天。
    # 这一跳由模型判方向（提示词第 9 条 time_scope），补集仍旧查表算，两处都不猜。
    sig = (ctx.get("understand") or {}).get("signals") or {}
    neg2, neg2_word = core.excluded_windows(sig, core.windows_of(draft))
    if neg2:
        return StepResult.success(
            {"draft": dict(draft, time_ranges=neg2), "clarified": True, "alias": neg2_word,
             "negated": True,
             **_pair("note", core.negated_note(neg2_word, neg2, "cn"),
                     core.negated_note(neg2_word, neg2, lang), lang),
             "answer": "", "usage": {"calls": 0}}, valuetype="json")
    if core.windows_of(draft) or draft.get("time_said"):
        # 时间说了（真窗）或这格已经答过时段那一问，就不打扰：这一步没惊动模型，
        # 写 0 次而不是不给这格，「确实没花钱」和「这一路没记账」在报表上得是两个值。
        # 光看 ``time_range`` 有过一次事故：接口带进来的整窗 ``00:00~23:59`` 被当成
        # "客户说过时间"，于是"没问时间却存了全天"（12-07 他拍：整窗算没填，该问就问）。
        return StepResult.success({"draft": draft, "clarified": False, "note": "",
                                   "usage": {"calls": 0}}, valuetype="json")
    # 第一句里只说了一端（「晚上十点以后有人出现提醒我」）：模型按硬要求不补另一端，
    # 于是这一格抽成 null → 以前直接去追问时段，客户刚说过的钟点等于白说
    # （12-08 台上实测：这一句回的是「是否需要设置特定时间段」）。
    # 另一端是当天边界，算术不是猜，所以和回答那一问时同一条规则：程序接住、并说破。
    said = core.onesided_window(str(ctx.get("text") or ""))
    if said[0]:
        return StepResult.success(
            {"draft": dict(draft, time_ranges=[said[0]], time_said=True),
             "clarified": True, "alias": said[1],
             **_pair("note", core.onesided_note(said[1], said[0], said[2], "cn"),
                     core.onesided_note(said[1], said[0], said[2], lang), lang),
             "answer": "", "usage": {"calls": 0}}, valuetype="json")
    decision = ctx.get("__decision__")
    if decision is None:
        stopped = _stop_asking(ctx, "time")
        if stopped is not None:
            return stopped
        # 「快打烊」那一路（hedged 非空）问法要换：同一句「是否需要设置特定时间段」在客户
        # 眼里是我方没听懂，而不是「这个说法我方不替你定」。
        ask_key = "ask_time_hedged" if hedged else "ask_time"
        ask_kw = {"said": hedged} if hedged else {}
        raise FlowSuspend(core.ui_text(ask_key, "cn", **ask_kw),
                          options=[core.TIME_ASK_ALL_DAY],
                          display=core.ui_text(ask_key, lang, **ask_kw)
                          if core.wants_display(lang) else "")
    ctx.pop("__decision__", None)  # 已消费，防同次续跑中 confirm_save 误读为已确认
    usage: dict = {}
    answer = str(decision)
    # 这一屏在问时段，客户却点了出路里的一条 —— 那是换说法，不能当成对时段那一问的回答
    draft = _swap_if_choice(draft, answer)
    # 点了那颗现成的选项就是确定答案，不必再打模型：以前这一句也要花一次时间抽取调用。
    if answer == core.TIME_ASK_ALL_DAY:
        # 存「没限定」而不是一个 00:00~23:59 的伪窗：判定等价（:func:`common.alarm_core.in_window`
        # 里没配时段就是全天），而伪窗会让下一轮以为客户说过时间，把时段那一问顶掉
        return StepResult.success({"draft": dict(draft, time_ranges=[], time_said=True),
                                   "clarified": True, "note": "", "answer": answer,
                                   "usage": {"calls": 0}}, valuetype="json")
    # 客户答的是「全天 / 任何时间 / 一整天 / 24小时」这一族：程序那把尺子本来认得
    # （understand 那一路一直在用 `all_day_said`），**这一问以前没接** —— 于是时间抽取器
    # 抽不出钟点就挂那句「未能识别时间段，已默认全天」，把客户明说的东西写成了我方的兜底
    # （12-08 他照出来的：三种答法全中，包括只回「全天」两个字）。
    # 同一件判据写在两条路上、只有一条走到，这是今天第三次照出来（前两次是半边钟点与换说法）。
    # 认得的写法不该花钱，所以这一路一次模型都不打。
    if core.all_day_said(answer):
        fell = core.days_from_text(answer)     # 「全天，周末也算」这种顺手把日子接住
        all_day = dict(draft, time_ranges=[], time_said=True)
        if fell:
            all_day["days"] = fell
        return StepResult.success({"draft": all_day, "clarified": True, "note": "",
                                   "answer": answer, "usage": {"calls": 0}},
                                  valuetype="json")
    tr = await core.extract_time(answer, usage_out=usage,
                                 **pp.llm_args("clarify_time"))
    note = note_cn = ""   # 两条出口各自覆盖；没走到那条就是空串（_pair 不给第二格）
    # 这一句除了时间之外说了什么，必须再抽一遍。判据不能只看 ``tr`` 是不是 None：
    # 时间抽取器把「有车辆也提醒」这种没提钟点的句子答成全天（它的正文写着「全天为
    # 00:00~23:59」），于是那一版实测 5 轮里漂了 2 轮 —— 客户加的项静默消失，
    # 回包看着像答上了，status 还进了待确认。
    #
    # 这一趟只在自由文本上付：选项点击在上面已经短路，「晚上11点到早上7点」这类纯时间回答
    # 多这一次轻量调用换「说过的话不丢」——配置链路每人每天几轮，识别链路（每台日均 100 条）
    # 一分不多花。
    lang = core.lang_of(ctx.get("lang"))
    more: dict = {}
    ext2 = await core.extract_events_only(answer, lang=lang, usage_out=more,
                                          regions=draft.get("regions"),
                                          **pp.llm_args("understand"))
    for k, v in more.items():
        usage[k] = usage.get(k, 0) + v if isinstance(v, (int, float)) else v
    draft = core.merge_draft(draft, ext2, answer)
    # 时间抽取器答「全天」时给的就是 00:00~23:59（它的正文写着「全天为 00:00~23:59」）。
    # 这一格必须过 norm_window 再进草稿：不然确认句念着 00:00~23:59、回包 config 却是空表，
    # 同一件事两种说法（12-07 台上照出来的：「把时间段改成全天」那一屏就是这么混的）。
    # 抽取器的 Schema 只给一段，所以这里是一段；客户一句里说了几段的形状走 understand 那一步。
    one = core.norm_window(tr)
    osaid = side = ""
    if not one:
        # 「晚上10点以后」这种只说一端的回答，模型按 TIME_SYSTEM 的硬要求不补另一端
        # （不许它替客户猜），于是这一格历来抽成 null → 兜全天、还挂一句「未能识别」。
        # 另一端是当天边界，算术不是猜，所以由程序接住并把这一跳说破。
        one, osaid, side = core.onesided_window(answer)
    wins = [one] if one else core.windows_of(draft)
    # 时段这一问里客户常常顺手把「哪几天」也说了（12-07 宏视 TC-CORP-046 答的就是整句原话
    # 「全画面周末有人就提醒，确认保存」）。这一格以前没人接，钟点抽不出来就挂那句
    # 「未能识别时间段」—— 可他明明说了周末，读起来等于没听见。所以这句里的星期先接住，
    # 接住了就不说"没识别"，说真的那半：日子有了、钟点没给。
    said_days = core.days_from_text(answer)
    if said_days:
        draft = dict(draft, days=said_days)
    if not one:
        missing = not wins
        if missing and said_days:
            note = core.ui_text("time_cycle_only", lang, days=core.days_text(said_days, lang))
            note_cn = core.ui_text("time_cycle_only", "cn", days=core.days_text(said_days, "cn"))
        elif missing:
            note = core.ui_text("time_unrecognized", lang)
            note_cn = core.ui_text("time_unrecognized", "cn")
    elif osaid:
        note = core.onesided_note(osaid, one, side, lang)
        note_cn = core.onesided_note(osaid, one, side, "cn")
    # 客户已经答过这一问，不管抽出来的是窗还是「没抽出来」，都记成说过 ——
    # 否则下一句改成别的，时段那一问会再来一遍（他答过一次就是答案）
    draft = dict(draft, time_ranges=wins, time_said=True)
    return StepResult.success({"draft": draft, "clarified": True,
                               **_pair("note", note_cn, note, lang),
                               "answer": str(decision), "usage": usage}, valuetype="json")


@step(desc="用户确认保存：看板确认/驳回，API 传 decision（确认/取消）", requires=["clarify_time"])
async def confirm_save(ctx: dict) -> StepResult:
    decision = ctx.get("__decision__")
    if decision is None:
        raise FlowSuspend(core.ui_text("ask_confirm", "cn"),
                          display=core.ui_text("ask_confirm",
                                               core.lang_of(ctx.get("lang")))
                          if core.wants_display(core.lang_of(ctx.get("lang"))) else "")
    if core.is_reject_word(decision):
        c = ctx["clarify_time"]
        # 驳回是人的决定，不是这次调用坏了：给 CANCELED，宏视按这格知道「不用再重推、
        # 也别当故障报」；裸中文那句仍然留着，它是排查时看得懂的那半句。
        return StepResult.fail(f"{ec.CANCELED}: 已取消保存：{core.confirm_text(c["draft"], core.lang_of(ctx.get("lang")))}")
    if not core.is_confirm_word(decision):
        # 既不是确认也不是驳回的一句：**不能存**。存下去的是 ``clarify_time`` 缓存里那份
        # 旧草稿（这一步没参与抽取，改不了它），回给调用方的却是 ``saved`` —— 改动被吞掉、
        # 还盖了个已保存的章。``/api/ai/intent`` 把这种句子当新一轮需求重跑（见 ``api/intent.py``）；
        # 走到这一条的是看板直投和没改过的老客户端，所以这里只把话问回去，一步模型都不打。
        raise FlowSuspend(core.ui_text("ask_confirm_only", "cn"),
                          options=["确认", "驳回"],
                          display=core.ui_text("ask_confirm_only",
                                               core.lang_of(ctx.get("lang")))
                          if core.wants_display(core.lang_of(ctx.get("lang"))) else "")
    c = ctx["clarify_time"]
    # 界面那份在这里再并一次：续跑是从挂起那一步**之后**起的，``clarify_time`` 命中缓存
    # 根本不重跑，只在那一处并等于没并（12-09 实测：客户点了两块，点确认存下的是没块那份）。
    if isinstance(ctx.get("interface"), dict):
        c = dict(c, draft=core.merge_interface(c["draft"], ctx["interface"]))
    # 内部记账（时段说没说、摘了哪几条、格号算出的那一块…）不跟着存进配置：
    # 存下去就有了「库里的一格」和「对客没有的一格」两套说法，早晚漂
    saved = {k: v for k, v in c["draft"].items()
             if k not in core._PANEL_INTERNAL_KEYS}
    # 保存这一刻给一份映射（12-09 定的标准：正常按语义理解客户原话，只在出口映射给对方对接）
    mapping = core.saved_mapping(saved)
    return StepResult.success({"config": saved, "mapping": mapping,
                               # 存的是中文底稿（这一屏读的那一版由出口按 config 现算）
                               "confirm_text": core.confirm_text(c["draft"], "cn"),
                               "note": c.get("note", ""), "saved": True,
                               "decided_by": str(decision)},
                              valuetype="json")


def build_flow() -> Flow:
    return Flow("自然语言配置告警").add(understand).add(clarify_scope) \
        .add(clarify_time).add(confirm_save)
