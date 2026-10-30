# -*- coding: utf-8 -*-
"""标签提取与总结流水线 —— 一份 3.1 万字的 prompt 拆成「串行两头 + 两阵并行」的结点。

原来的做法是单次调用让模型把所有维度一次输出完，红线全靠模型自觉，所以经常少维度、
值域漂移、把多选写成逗号合并。这里把「保证」换成结构：

    接收对话 → 切句编号 →（并行）按组提取 → 核对表补齐 →（并行）按标签总结 → 组装

* 一次模型调用只判一组维度，输入短、遵循度高，出错也只废这一组；
* 「不能少维度」不再靠 prompt：``merge_extraction`` 按核对表逐项落位，缺的补
  「未提及」并把原因记进 quality；
* 「格式对不对」不再靠模型：``rules.repair_items`` 校验值域、拆逗号、归同义词、
  去重单值、拦竞品禁词，改不动的定向追问一轮；
* 证据由程序按编号从原文回填，模型只给编号（不复述就不会漂）。

步骤里不写死任何规则文本，也**不写死有几个结点**：并行的扇出、每一步的中文描述、
核对表长度、并行组的名字，全部在 ``build_flow()`` 里按 ``dimensions.py`` 当前的
分组 / 标签 / 维度现场生成。业务加一个维度（归进某个组）或多一个总结标签，改的是
那份数据；重启或热重载后流程自己多出/少掉一个并行子步，依赖关系自己补上，这里没有
需要同步的第二处。数据本身对不对，由 ``dimensions.require_consistent()`` 在建流程
时判一次 —— 不一致就报错，不等到跑任务。
"""
from __future__ import annotations

from common import flow_params as fpr
from common import settings
from flows.engine import Flow, StepResult, step

from . import prompt_parts as pp
from . import rules
from .dimensions import (
    GROUPS,
    SUMMARY_TAGS,
    checklist_ids,
    counts,
    fallback_item,
    require_consistent,
    summary_node,
)


@step(desc="接收待提取标签的销售对话文本")
async def receive_dialogue(ctx: dict) -> StepResult:
    """只做入口检查：有没有正文、超没超上限。

    超上限是业务结论（这段对话该分段提交），不是抖动，所以返回 fail 让任务直接
    终态，不占用重试次数。
    """
    text = (ctx.get("text") or ctx.get("dialogue") or "").strip()
    if not text:
        return StepResult.fail("对话文本为空，请把整段销售对话贴进来", valuetype="text")
    limit = settings.get_int("TAG_INPUT_MAX_CHARS")
    if len(text) > limit:
        return StepResult.fail(
            f"对话 {len(text)} 字，超过单次上限 {limit} 字；请按时间段分段提交",
            valuetype="text",
        )
    return StepResult.success(text, valuetype="text")


@step(desc="按说话人切句并编号：算清这次要送进模型的字数", requires=["receive_dialogue"])
async def split_turns(ctx: dict) -> StepResult:
    """切句 + 按字数预算渲染，只把统计写进结果。

    这里刻意不把 1.9 万字的对话再存一份：步骤正文是按行落库的，正文留在
    ``receive_dialogue`` 那一步，后面每个并行子步自己按同样的规则切一遍（纯正则，
    毫秒级），得到的编号和句子完全一致。
    """
    prepared = rules.load_dialogue(ctx["receive_dialogue"])
    turns = prepared["turns"]
    if not turns:
        return StepResult.fail("对话切不出任何一句，检查一下是不是只传了空白", valuetype="json")
    by_speaker: dict[str, int] = {}
    for t in turns:
        key = "客户" if rules.is_customer(t) else t["speaker"]
        by_speaker[key] = by_speaker.get(key, 0) + 1
    stats = prepared["stats"]
    return StepResult.success({
        "turns": len(turns),
        "by_speaker": by_speaker,
        "speakers_known": prepared["speakers_known"],
        "sent_chars": len(prepared["turns_text"]),
        "budget": rules.dialogue_budget(),
        # 裁剪方式要能被看见：证据是不是被裁掉了，看这一个字段就知道
        "trim_mode": stats.get("mode"),
        "dropped_turns": stats.get("dropped"),
        "truncated_turns": stats.get("truncated"),
    }, valuetype="json")


def make_extract_step(group: dict):
    """造一个「提取某一组维度」的并行子步骤。

    每个分组共用同一段逻辑，只有组不同，所以用工厂而不是照着组数复制若干遍。步骤名
    按组来（``extract_base``……），引擎按注册名缓存，断点续跑时哪一组已出结果就不重跑。
    """
    key = group["key"]

    async def extract_group(ctx: dict) -> StepResult:
        prepared = rules.load_dialogue(ctx["receive_dialogue"])
        out = await rules.extract_group(
            key, prepared["turns"], prepared["turns_text"],
        )
        # 并行子步永远返回 success：不合格的那几维交给核对表补「未提及」。
        # 在这里返回 fail 会让整组作废、连带整条流程失败，把「少两个维度」
        # 升级成「这次什么都没拿到」，不是我们要的取舍。
        return StepResult.success(out, valuetype="json")

    extract_group.__name__ = f"extract_{key}"
    return step(
        desc=f"提取「{group['label']}」：{group['desc']}",
        requires=["split_turns"],
    )(extract_group)


async def merge_extraction(ctx: dict) -> StepResult:
    """核对表补齐 —— 这一步保证「结构上不可能少维度」。

    原来 prompt 里那段「输出前数一遍有没有齐」是要求模型自查，这里改成程序按
    ``dimensions.checklist_ids()`` 逐项落位：有值就用值，没值就补一个「未提及」对象
    并把为什么没值写进 remarks。

    这一步刻意不在函数上写 ``@step(requires=[...])``：依赖清单要跟着分组数据走，
    所以由 ``build_flow()`` 现场套装饰器（见那里的 ``merge``）。
    """
    ids = checklist_ids()
    by_step = {g["key"]: ctx.get(f"extract_{g['key']}") or {} for g in GROUPS}
    grouped: dict[str, list[dict]] = {}
    notes: list[dict] = []
    for key, out in by_step.items():
        for item in out.get("items") or []:
            grouped.setdefault(item["id"], []).append(item)
        for n in out.get("notes") or []:
            notes.append({**n, "group": key})

    detailed: list[dict] = []
    filled: list[dict] = []
    for did in ids:
        d = pp.get_dim(did)
        got = grouped.get(did)
        if got:
            detailed.extend(got)
            continue
        why = next((n["why"] for n in notes
                    if n.get("id") == did and n.get("action") in ("missing", "drop")),
                   f"组「{d['group']}」这一轮没给出该维度的取值")
        item = fallback_item(d, why)
        detailed.append(item)
        filled.append({"id": did, "dimension": d["name"], "why": why})

    actions: dict[str, int] = {}
    for n in notes:
        actions[n.get("action", "?")] = actions.get(n.get("action", "?"), 0) + 1
    split_first = rules.count_checklist(detailed)
    quality = {
        # 三个数字分别回答：补齐了多少、就地修了多少、还有哪儿不满意
        "checklist": {"expected": len(ids),
                      "present_ids": split_first["present"],
                      "filled_missing": [f["id"] for f in filled],
                      "extra_ids": split_first["extra"]},
        "fallbacks": filled,
        "repairs": notes,
        "repair_actions": actions,
        "groups": {k: {"attempts": v.get("attempts"), "items": len(v.get("items") or []),
                       "missing": v.get("missing") or [],
                       "prompt_chars": v.get("prompt_chars"),
                       "model": v.get("model"),
                       # 这一组实际发没发 enable_thinking（None=这个模型不认这个参数）
                       "thinking": v.get("thinking"),
                       # 真实 token 账（含重试的每一遍），不是按字数倒推的估算
                       "tokens": v.get("usage") or {}}
                   for k, v in by_step.items()},
        # 生效提示词的指纹：出问题时先对一下 sha1，能立刻分清「模型没听话」还是
        #「业务把这一段改了」。overridden 为空就是完全跑在代码默认值上。
        "prompts": {k: {"prompt": v.get("prompt"), "retry_prompt": v.get("retry_prompt")}
                    for k, v in by_step.items() if v.get("prompt")},
        # 这次用的是哪几个变量值。正文指纹算的是填完之后，光看 sha1 说不出「品牌名
        # 当时是什么」；事后要复盘「这批结果和上批为什么不一样」，先对这两个字段。
        "params": fpr.effective_prompt_values(pp.FLOW_TYPE),
        # 正文引用了、但参数页上没有的变量：填充是空操作，模型收到的就是字面花括号。
        # 结果照样能用，只是那块值没进去，所以必须留一行账，不能靠人去数花括号。
        "unfilled_params": [f"{w['node']}·{w['part']}" for w in pp.unresolved_refs()],
        # 把整份模板里的槽位展开成了固定文字：这一次改动当场看不出问题，但从这以后
        # 改公共段、改维度值域都不再管到这一块。留一行账，结果对不上时先查这儿。
        "literalized": [f"{w['node']}·{w['part']}:{{{'+'.join(w['slots'])}}}"
                        for w in pp.detached_refs()],
        "dialogue": ctx.get("split_turns") or {},
    }
    return StepResult.success({"detailed_extraction": detailed, "quality": quality},
                              valuetype="json")


def make_summary_step(tag: dict):
    """造一个「写某个总结标签」的并行子步骤。

    输入是已校验的全部维度取值（不是重读原文），所以总结只管把话说通顺，不必再判
    一次「客户到底提没提」。步骤名取标签自己的 ``fn``，不再查第二张对应表。
    """
    key = tag["key"]

    async def summarize(ctx: dict) -> StepResult:
        merged = ctx["merge_extraction"]
        prepared = rules.load_dialogue(ctx["receive_dialogue"])
        out = await rules.summarize_tag(
            key, merged["detailed_extraction"], prepared["turns"],
            prepared["turns_text"],
        )
        # 总结失败不阻断：给一个 is_match=false 的空标签，问题记在 issues 里
        return StepResult.success(out, valuetype="json")

    summarize.__name__ = summary_node(tag)
    return step(
        desc=f"生成「{tag['name']}」：{tag['desc']}",
        requires=["merge_extraction"],
    )(summarize)


async def assemble_result(ctx: dict) -> StepResult:
    """收成业务方要的 JSON 形状，顺带清掉内部字段（``_refs`` 这类下划线开头的）。"""
    merged = ctx["merge_extraction"]
    quality = dict(merged["quality"])
    summary_tags: dict[str, list[dict]] = {}
    issues: dict[str, list[str]] = {}
    summary_attempts: dict[str, int] = {}
    summary_prompts = {}
    summary_tokens: dict[str, dict] = {}
    summary_models: dict[str, str] = {}
    ledger: list[dict] = []
    summary_chars = 0
    for g in (quality.get("groups") or {}).values():
        ledger.append({"model": g.get("model"), "usage": g.get("tokens") or {}})
    for tag in SUMMARY_TAGS:
        out = ctx.get(summary_node(tag)) or {}
        item = dict(out.get("item") or {})
        item.pop("_refs", None)
        if not item:
            item = {"id": tag.get("id") or "", "dimension": tag["name"],
                    "is_match": False, "value": "",
                    "remarks": "该标签步骤没有产出", "original_utterances": ""}
        summary_tags[tag["name"]] = [item]
        summary_attempts[tag["name"]] = out.get("attempts") or 0
        if out.get("prompt"):
            summary_prompts[tag["name"]] = out["prompt"]
        summary_tokens[tag["name"]] = out.get("usage") or {}
        summary_models[tag["name"]] = out.get("model")
        ledger.append({"model": out.get("model"), "usage": out.get("usage") or {}})
        summary_chars += out.get("prompt_chars") or 0
        if out.get("issues"):
            issues[tag["name"]] = out["issues"]
    detailed = [{k: v for k, v in item.items() if not k.startswith("_")}
                for item in merged["detailed_extraction"]]

    group_calls = sum((g.get("attempts") or 0)
                      for g in (quality.get("groups") or {}).values())
    group_chars = sum((g.get("prompt_chars") or 0)
                      for g in (quality.get("groups") or {}).values())
    quality["summaries"] = {
        "generated": sum(1 for v in summary_tags.values() if v[0]["is_match"]),
        "empty": [k for k, v in summary_tags.items() if not v[0]["is_match"]],
        "issues": issues,
        "attempts": summary_attempts,
        "prompt_chars": summary_chars,
        "prompts": summary_prompts,
        "tokens": summary_tokens,
        "model": summary_models,
        "skipped_for_no_fact": [
            tag["fn"] for tag in SUMMARY_TAGS
            if (ctx.get(summary_node(tag)) or {}).get("skipped")
        ],
    }
    # 整条链路的真账：所有调用（含每一遍重试）加起来花了多少 token、其中多少是按
    # 公共前缀命中缓存的。按模型分一份是因为页面现在能让不同节点用不同档，几档单价
    # 差一个数量级，混在一起就算不出钱。
    quality["tokens"] = rules.usage_ledger(ledger)
    n = counts()
    meta = {
        "dimensions": n["dimensions"],
        "summary_tags": n["summary_tags"],
        "extract_groups": n["groups"],
        # 真打了多少次模型：各组的尝试数 + 各标签的尝试数（跳过的那组算 0）
        "model_calls": group_calls + sum(summary_attempts.values()),
        "prompt_chars_total": group_chars + summary_chars,
        "turns": (ctx.get("split_turns") or {}).get("turns"),
        # 这份结果是按哪一版清单跑出来的：维度/分组/标签的个数 + 自检里那些「不影响
        # 跑、但会影响读」的提醒（某维没被任何总结标签引用就是典型的一条）
        "checklist": n | {"ok": True},
        "self_check_warnings": pp.self_check_warnings(),
    }
    return StepResult.success(
        {"detailed_extraction": detailed, "summary_tags": summary_tags,
         "quality": quality, "meta": meta},
        valuetype="json",
    )


def build_flow() -> Flow:
    """按 ``dimensions.py`` 当前的数据把流程拼出来。

    并行扇出、核对表长度、依赖清单、面板上那些中文描述都在这里现算，所以「加一个
    维度」不需要动这个文件 —— 而 ``require_consistent()`` 保证数据自己讲不圆时，
    在建流程这一步就红，不会带着一个永远抽不到值的维度去跑任务。
    """
    require_consistent()
    n = counts()
    extract_steps = [make_extract_step(g) for g in GROUPS]
    summary_steps = [make_summary_step(t) for t in SUMMARY_TAGS]
    # 串行汇合两步的依赖跟着上面的清单走：写死一次，加一个分组就漏等一路结果
    # （新那组的并行子步还没跑完，核对表已经按「没值」补了「未提及」）。
    merge = step(
        desc=f"按 {n['dimensions']} 项核对表落位：缺的补「未提及」，把整条链路的账收进 quality",
        requires=[f"extract_{g['key']}" for g in GROUPS],
    )(merge_extraction)
    assemble = step(
        desc="组装最终结果：detailed_extraction + summary_tags + quality",
        requires=[summary_node(t) for t in SUMMARY_TAGS],
    )(assemble_result)
    return (
        Flow("标签提取与总结")
        .add(receive_dialogue)
        .add(split_turns)
        # 维度分组并行：同一段对话，各判各的那几维，互不依赖
        .add_parallel(extract_steps,
                      name=f"并行提取：{n['dimensions']} 个维度分 {n['groups']} 组",
                      desc="一次调用只判一组，出错只废这一组")
        .add(merge)
        # 总结标签并行：读已补齐的取值，不再回原文重判
        .add_parallel(summary_steps,
                      name=f"并行总结：{n['summary_tags']} 个标签",
                      desc="每个标签只看自己相关的维度")
        .add(assemble)
    )
