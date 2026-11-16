"""AI值守 —— 自然语言配置告警流程步骤（与 /api/ai/intent 共用 alarm_core）。

时间缺失时 FlowSuspend 挂起；看板「确认」(approve) 视为回答"全天"，
API 调用可传任意回答文本（decision 参数）。
"""
from flows.engine import Flow, FlowSuspend, StepResult, step

from common import alarm_core as core
from common import error_codes as ec
from common.result import billed

# 档位按节点取：这里配的档只影响流程跑这一步的那一次调用。同一个抽取函数也被
# 同步接口 /api/ai/intent 用，那条路不传档位、继续吃默认大模型。
from flows.alarm_config import prompt_parts as pp

_FALLBACK_TR = {"start": "00:00", "end": "23:59"}


@step(desc="意图理解：能力边界判断 + 结构化抽取")
async def understand(ctx: dict) -> StepResult:
    text = (ctx.get("text") or "").strip()
    if not text:
        return StepResult.fail(f"{ec.FIELD_MISSING}: 缺少必要字段 text（自然语言输入）")
    usage: dict = {}
    try:
        ext = await core.extract_intent(text, usage_out=usage,
                                        **pp.llm_args("understand"))
    except ec.AlarmError as e:
        return StepResult.fail(e.as_text(), valuetype="json", data=billed(usage))
    except Exception as e:
        # 上面那句「超出能力边界」是业务结论、不带码；能走到这儿的是模型侧真出事了，
        # 按 §5.4.4.5 归一类出去，宏视才分得清「这句需求不支持」和「这次调用挂了」。
        return StepResult.fail(ec.classify_exc(e).as_text(),
                               valuetype="json", data=billed(usage))
    if not ext.get("understood") or not ext.get("supported"):
        # 「这句不支持」是模型答完才判的，那一次调用的钱照样花出去了 —— 语料里三成输入
        # 走的就是这条出口，不带上账就成了「越多人问不支持，越说不清烧了多少」。
        return StepResult.fail(ext.get("unsupported_reason") or "当前暂不支持该需求",
                               valuetype="json", data=billed(usage))
    draft = core.merge_draft(core.draft_default(), ext)
    if not draft["focus_events"] and not draft["mute_events"] and not draft["mute_abstract"]:
        return StepResult.fail("未识别到需要关注或勿扰的事件，请重新描述",
                               valuetype="json", data=billed(usage))
    return StepResult.success({"draft": draft, "summary": ext.get("summary", ""),
                               "usage": usage}, valuetype="json")


@step(desc="时间条件澄清：缺失时挂起等待用户回答（看板确认=全天）", requires=["understand"])
async def clarify_time(ctx: dict) -> StepResult:
    draft = ctx["understand"]["draft"]
    if draft.get("time_range"):
        # 用户第一句就把时间说了，这一步没惊动模型：写 0 次而不是不给这格，
        # 「确实没花钱」和「这一路没记账」在报表上得是两个值。
        return StepResult.success({"draft": draft, "clarified": False, "note": "",
                                   "usage": {"calls": 0}}, valuetype="json")
    decision = ctx.get("__decision__")
    if decision is None:
        raise FlowSuspend("是否需要设置特定时间段？可点选下方选项，或直接输入回答",
                          options=["全天（每天24小时）", "晚上10点到早上8点"])
    ctx.pop("__decision__", None)  # 已消费，防同次续跑中 confirm_save 误读为已确认
    usage: dict = {}
    tr = await core.extract_time(str(decision), usage_out=usage,
                                 **pp.llm_args("clarify_time"))
    note = ""
    if tr is None:
        tr, note = dict(_FALLBACK_TR), "未能识别时间段，已默认全天"
    draft = dict(draft, time_range=tr)
    return StepResult.success({"draft": draft, "clarified": True, "note": note,
                               "answer": str(decision), "usage": usage}, valuetype="json")


@step(desc="用户确认保存：看板确认/驳回，API 传 decision（确认/取消）", requires=["clarify_time"])
async def confirm_save(ctx: dict) -> StepResult:
    decision = ctx.get("__decision__")
    if decision is None:
        raise FlowSuspend("请确认是否保存该告警配置？（看板点确认保存 / 驳回取消）")
    if str(decision).strip() in ("reject", "驳回", "取消", "no"):
        c = ctx["clarify_time"]
        return StepResult.fail(f"已取消保存：{core.confirm_text(c['draft'])}")
    c = ctx["clarify_time"]
    return StepResult.success({"config": c["draft"],
                               "confirm_text": core.confirm_text(c["draft"]),
                               "note": c.get("note", ""), "saved": True,
                               "decided_by": str(decision)},
                              valuetype="json")


def build_flow() -> Flow:
    return Flow("自然语言配置告警").add(understand).add(clarify_time).add(confirm_save)
