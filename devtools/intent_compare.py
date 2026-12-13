# -*- coding: utf-8 -*-
"""S2 对拍：一句一次调用，同时读**旧链落库**与新 `intent` 那一格；漂移另测。

为什么不再"两态各跑一遍"（上一版的错）：
`intent_v2` 在 `steps.py:380-383` 只做两件事 —— `sanitize_intent(ext)` 和出处对不上时退成 unknown，
然后**只塞进回包**（`steps.py:500` / `:659` 的 `data["intent"]`）。它既不进提示词、也不进草稿，
所以开关两头发给模型的字节完全相同 → 同一句两次落库不一样**只可能是模型自己漂**，不可能是开关的副作用。
上一版把"A 稳、B 不同"叫"新链路净影响"是错的定义，那 3 条（现测 1 条）读作漂移。

所以这里改成：
1. **开着 v2 跑一遍**：同一次调用里既有旧链的结论与落库写法（判据没切，还是今天那套），
   也有新算出来的 `intent` 五格 —— 一次调用出两份读数，成本减半。
2. **漂移单独量**：`--repeat 3` 把同一句连跑三遍，看落库写法有几种，这才是 S3 定验收阈值的底噪。
3. **标注列**：`期望方向` 留空给人填；填完算主体一致率与方向一致率（不是"跑绿了多少条"）。

跑法（项目根）：
    PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe devtools/intent_compare.py --n 18 > logs/_compare.out 2>&1
    量底噪：--only alias02,neg02,dir-absent1 --repeat 3
"""
import argparse
import asyncio
import csv
import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))
for _s in (sys.stdout, sys.stderr):
    _s.reconfigure(encoding="utf-8", errors="replace")

import common.db_config  # noqa: F401,E402  导入即加载 .env（模型钥匙在这里）
from common import alarm_core as core  # noqa: E402
from common.error_codes import split as split_err  # noqa: E402
from flows.alarm_config import steps  # noqa: E402
from flows.engine import FlowSuspend  # noqa: E402

CORPUS = os.path.join(ROOT, "devtools", "intent_corpus.jsonl")
OUT = os.path.join(ROOT, "logs", "intent_compare.csv")
OUT_NOISE = os.path.join(ROOT, "logs", "intent_drift.csv")

#: 语料表那批以代称/否定为主，方向几乎全是 present。补这几句把 absent / changed / count
#: 拉进来 —— S3 要按方向表切行为，得先知道这三族模型现在答成什么。
EXTRA = [
    {"id": "dir-absent1", "text": "门口有快递被拿走提醒我"},
    {"id": "dir-absent2", "text": "包裹被人拿走了提醒我"},
    {"id": "dir-changed1", "text": "店里东西被移动了提醒我"},
    {"id": "dir-changed2", "text": "增氧机停了提醒我"},
    {"id": "dir-count1", "text": "数一下门口停了几辆车，超过3辆提醒我"},
    {"id": "dir-present1", "text": "鱼缸的水面有漂浮物提醒我"},
]

CALLS = 0


def load_rows(n, only=None):
    """`--only` 在全表里挑（含补的那几句），不受 `--n` 截断。"""
    with open(CORPUS, encoding="utf-8") as f:
        rows = [json.loads(x) for x in f if x.strip()]
    rows = rows + EXTRA
    if only:
        want = [x.strip() for x in only.split(",") if x.strip()]
        rows = [r for r in rows if r.get("id", "") in want or
                any(w in r.get("id", "") for w in want)]
    return rows[:n] if n else rows


async def one(text, model, thinking, v2_on=True):
    """跑一遍：返回 (旧链结论, 旧链落库写法, intent, 秒)."""
    global CALLS
    core.intent_v2_on = lambda tenant_id=None: v2_on
    ctx = {"text": text, "lang": "", "turn": 1, "tenant_id": None}
    real = core.chat_completion

    async def pinned(system, user, **kw):
        global CALLS
        CALLS += 1
        kw["model"] = model
        kw["enable_thinking"] = thinking
        kw.pop("fallback", None)
        return await real(system, user, **kw)

    core.chat_completion = pinned
    t0 = time.time()
    try:
        try:
            res = await steps.understand(ctx)
        except FlowSuspend as e:
            # 挂起那一档是**抛异常**不是返回：不接住的话跑到 ask01 那种句子就整轮崩在这儿
            state = getattr(e, "state", None) or {}
            return ("挂起追问", core.rule_labels((state.get("draft") or {}).get("focus_events")),
                    ctx.get("intent"), time.time() - t0)
    finally:
        core.chat_completion = real
    data = getattr(res, "data", None) or {}
    draft = data.get("draft") or {}
    if getattr(res, "ok", False):
        verdict = "落草稿"
    else:
        code, _ = split_err(str(getattr(res, "error", "")))
        verdict = code or "fail"
    return (verdict, core.rule_labels(draft.get("focus_events")),
            ctx.get("intent") or data.get("intent"), time.time() - t0)


async def run_rows(rows, model, think, delay):
    """开 v2 跑一遍，收集旧链读数 + 新 intent 读数。"""
    out = []
    for r in rows:
        code, labels, intent, secs = await one(r["text"], model, think)
        out.append({"row": r, "code": code, "labels": labels,
                    "intent": intent or {}, "secs": secs})
        it = intent or {}
        print("  %-13s %s | 旧=%s/%s | 主体=%s(%s) 方向=%s 可用=%s | %.1fs" % (
            r.get("id", ""), r["text"][:20], code, "、".join(labels)[:16],
            it.get("subject", "-"), it.get("subject_base", "-"),
            it.get("direction", "-"), it.get("usable", False), secs))
        if delay:
            await asyncio.sleep(delay)
    return out


async def run_drift(rows, model, think, repeat, delay):
    """同句连跑 repeat 遍（单态），数落库写法有几种，并逐遍记下 intent —— 这才是真漂移。

    12-12 增补：每遍的 intent 也留着，方向三遍是否一致直接从这份读数里数，
    主表（含期望方向空列）复用第一遍的结果，不必再单跑一遍单态对拍。
    """
    table = []
    for r in rows:
        runs = []
        firsts = None
        ints = []
        for _ in range(repeat):
            code, labels, intent, _s = await one(r["text"], model, think)
            runs.append("%s|%s" % (code, "、".join(labels)))
            ints.append(intent or {})
            if firsts is None:
                firsts = (code, labels)
            if delay:
                await asyncio.sleep(delay)
        kinds = len(set(runs))
        dirs = [it.get("direction", "") or "-" for it in ints]
        table.append({"row": r, "runs": runs, "kinds": kinds,
                      "first": firsts, "ints": ints, "dirs": dirs})
        print("  %-13s %s | %d 遍出了 %d 种：%s | 方向 %s" % (
            r.get("id", ""), r["text"][:20], repeat, kinds, " / ".join(runs),
            ">".join(dirs)))
    return table


async def run_dual(rows, model, think, delay):
    """S3 之后的双跑：这时开关**真会影响落库**，所以两态各跑一遍才有意义。

    分四类报：两态一致 / 切后不再装这条（旧链装了方向相反的规则）/ 切后放开（旧链当场拒）/
    切后改成追问。误拒率 = 后两类里"旧链本来能落、新链路变成拒或问"的那部分。
    """
    out = []
    for r in rows:
        try:
            a_code, a_labels, a_intent, _s = await one(r["text"], model, think, v2_on=False)
            b_code, b_labels, b_intent, _s = await one(r["text"], model, think, v2_on=True)
        except Exception as exc:      # noqa: BLE001  一句崩不许带崩整轮（13 分钟的账不能丢）
            print("  %-13s %s | 这遍没跑成：%s" % (r.get("id", ""), r["text"][:18], exc))
            out.append({"row": r, "a": ("异常", []), "b": ("异常", []), "intent": {},
                        "kind": "跑挂了"})
            continue
        it = b_intent or {}
        if (a_code == "落草稿") == (b_code == "落草稿"):
            kind = "两态一致"
        elif a_code == "落草稿":
            kind = "切后不装了（旧链装了这条）"
        elif b_code == "落草稿":
            kind = "切后放开（旧链当场拒）"
        else:
            kind = "两态都拒，说法不同"
        out.append({"row": r, "a": (a_code, a_labels), "b": (b_code, b_labels),
                    "intent": it, "kind": kind})
        print("  %-13s %s | 关=%s/%s 开=%s/%s | %s | 方向=%s 范围=%s" % (
            r.get("id", ""), r["text"][:18], a_code, "、".join(a_labels)[:14],
            b_code, "、".join(b_labels)[:14], kind, it.get("direction", "-"),
            it.get("subject_scope", "-")))
        if delay:
            await asyncio.sleep(delay)
    return out


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=18, help="取前 n 句（0 = 全表）")
    ap.add_argument("--model", default="")
    ap.add_argument("--only", default="", help="只跑这些 id（逗号分隔，子串也算）")
    ap.add_argument("--repeat", type=int, default=1, help="同句连跑几遍量漂移（>1 走漂移模式）")
    ap.add_argument("--delay", type=float, default=0.0, help="句间隔秒，给网关喘气")
    ap.add_argument("--dual", action="store_true",
                    help="S3 之后用：开关两态各跑一遍，报「切行为后这句变了什么」")
    ap.add_argument("--out", default="", help="表写到别处（分片并行跑时各写一份，免得互相覆盖）")
    args = ap.parse_args()
    global OUT
    if args.out:
        OUT = args.out if os.path.isabs(args.out) else os.path.join(ROOT, args.out)
    model = args.model or os.getenv("DASHSCOPE_MODEL", "").strip() or "qwen3.8-flash"
    if not os.getenv("DASHSCOPE_API_KEY"):
        print("[对拍] .env 里没有 DASHSCOPE_API_KEY，停。")
        return 1
    rows = load_rows(args.n, args.only)
    if not rows:
        print("[对拍] 没选到句子，--only 给的 id 对不上。")
        return 1
    t_all = time.time()

    if args.dual:
        print("[双跑] %d 句 · 开关两态各一遍 · 模型 %s" % (len(rows), model))
        table = await run_dual(rows, model, False, args.delay)
        by = {}
        for x in table:
            by[x["kind"]] = by.get(x["kind"], 0) + 1
        with open(OUT, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow(["id", "客户那句", "关着", "关着落库", "开着", "开着落库",
                        "切行为后变成", "intent.主体", "intent.方向", "intent.范围",
                        "intent.块名"])
            for x in table:
                it = x["intent"]
                w.writerow([x["row"].get("id", ""), x["row"]["text"], x["a"][0],
                            "、".join(x["a"][1]), x["b"][0], "、".join(x["b"][1]), x["kind"],
                            it.get("subject", ""), it.get("direction", ""),
                            it.get("subject_scope", ""),
                            "、".join(str(one) for one in (it.get("place_regions") or []))])
        print("\n[双跑] 分类：%s" % json.dumps(by, ensure_ascii=False))
        print("[双跑] 共 %d 次调用 / %.0f 秒；表已写出：%s" % (CALLS, time.time() - t_all, OUT))
        return 0

    if args.repeat > 1:
        print("[漂移] %d 句 × 同态 %d 遍 · 模型 %s" % (len(rows), args.repeat, model))
        table = await run_drift(rows, model, False, args.repeat, args.delay)
        loose = [x["row"].get("id", "") for x in table if x["kinds"] > 1]
        dir_loose = [x["row"].get("id", "") for x in table if len(set(x["dirs"])) > 1]
        print("\n[漂移] 同态就不稳：%d/%d %s" % (len(loose), len(table), "、".join(loose)))
        print("[漂移] 方向三遍不一致：%d/%d %s" % (
            len(dir_loose), len(table), "、".join(dir_loose)))
        print("[漂移] 共 %d 次调用 / %.0f 秒；表已写出：%s" % (CALLS, time.time() - t_all, OUT_NOISE))
        with open(OUT_NOISE, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow(["id", "客户那句", "几种结果", "各遍读数", "各遍方向"])
            for x in table:
                w.writerow([x["row"].get("id", ""), x["row"]["text"], x["kinds"],
                            " ／ ".join(x["runs"]), " > ".join(x["dirs"])])
        # 主表复用第一遍的 intent：列与单态对拍一致，尾部加三遍方向与期望方向空列
        with open(OUT, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow(["id", "客户那句", "旧链结论", "旧链落库写法", "intent.主体", "intent.基础类",
                        "intent.方向", "intent.范围", "intent.依据原话", "intent.位置", "intent.块名",
                        "intent.可用", "切行为后会怎么变", "三遍方向", "期望方向"])
            for x in table:
                it = x["ints"][0]
                code, labels = x["first"]
                decision = core.intent_decision(it, labels, x["row"]["text"])
                rejected = code != "落草稿"
                if decision == "adjacent" and not rejected:
                    flip = "切后不再装这条（走相邻出路）"
                elif decision == "ask" and not rejected:
                    flip = "切后改成追问"
                elif decision == "as_is" and rejected:
                    flip = "切后放开（旧链当场拒）"
                else:
                    flip = "不变（%s）" % decision
                w.writerow([x["row"].get("id", ""), x["row"]["text"], code,
                            "、".join(labels), it.get("subject", ""), it.get("subject_base", ""),
                            it.get("direction", ""), it.get("subject_scope", ""),
                            "／".join("%s=%s" % (k, v) for k, v in (it.get("evidence") or {}).items()),
                            it.get("place", ""),
                            "、".join(str(one) for one in (it.get("place_regions") or [])),
                            it.get("usable", False), flip, ">".join(x["dirs"]), ""])
        print("[漂移] 主表已写出：%s" % OUT)
        return 0

    print("[对拍] %d 句 · 模型 %s · 关思考 · v2 开（落库判据未切，一次调用出两份读数）" % (len(rows), model))
    out = await run_rows(rows, model, False, args.delay)

    dist, gap = {}, []
    with open(OUT, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["id", "客户那句", "旧链结论", "旧链落库写法", "intent.主体", "intent.基础类",
                    "intent.方向", "intent.范围", "intent.依据原话", "intent.位置", "intent.块名",
                    "intent.可用", "切行为后会怎么变", "期望方向(待标注)"])
        for x in out:
            it = x["intent"]
            d = it.get("direction", "-")
            dist[d] = dist.get(d, 0) + 1
            # 切行为那天这句会不会变：拿那颗纯函数现算一遍出口，再与旧链的结论对
            decision = core.intent_decision(it, x["labels"], x["row"]["text"])
            rejected = x["code"] != "落草稿"
            if decision == "adjacent" and not rejected:
                flip = "切后不再装这条（走相邻出路）"
            elif decision == "ask" and not rejected:
                flip = "切后改成追问"
            elif decision == "as_is" and rejected:
                flip = "切后放开（旧链当场拒）"
            else:
                flip = "不变（%s）" % decision
            if not flip.startswith("不变"):
                gap.append("%s(%s)" % (x["row"].get("id", ""), flip))
            w.writerow([x["row"].get("id", ""), x["row"]["text"], x["code"],
                        "、".join(x["labels"]), it.get("subject", ""), it.get("subject_base", ""),
                        d, it.get("subject_scope", ""),
                        "／".join("%s=%s" % (k, v) for k, v in (it.get("evidence") or {}).items()),
                        it.get("place", ""),
                        "、".join(str(one) for one in (it.get("place_regions") or [])),
                        it.get("usable", False), flip, ""])

    print("\n[对拍] 方向分布：%s" % json.dumps(dist, ensure_ascii=False))
    print("[对拍] 切行为后会变的句子：%d/%d %s" % (len(gap), len(out), "、".join(gap)))
    print("[对拍] 共 %d 次调用 / %.0f 秒；表已写出：%s" % (CALLS, time.time() - t_all, OUT))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
