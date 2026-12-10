# -*- coding: utf-8 -*-
"""提示词漂移 harness：同一批语料、同一档模型、每句连打 N 遍，量「形状」和「稳不稳」。

为什么要有它（12-09 他拍的）：正文里九条规则挤在一格，改一条会不会碰坏别条，全凭人读。
12-09 那天台账重钉三次、正文 2,910 → 7,005 字节，谁也说不出「第 8 条改了之后第 6 条还灵吗」。
有了基线号，拆块/改措辞就变成**同一批句子对拍**，而不是「看着没问题」。

三条约定，都是为了让读数可比：
1. **不走 HTTP、不写任务库**：直接调 ``flows.alarm_config.steps.understand``，ctx 是手搭的
   普通 dict。共享的是那台开发 RDS，跑一次 harness 往里灌 250 条任务行是不可接受的。
2. **档位钉死**：``pp.llm_args`` 就地换成固定 ``{model, enable_thinking, fallback: None}``。
   不钉的话，模型档跟着设置中心走（页面改一次，第二天的漂移率就换了测量对象），
   备用档会让「打不通」变成悄悄多打一次 —— 这两件事都得由 harness 自己说破。
   设置中心那些格（``ALARM_TURNS_MAX`` 等）走 **.env + 代码默认**，不读 DB 覆盖。
3. **一案一号 = 一次全新会话**：``turn=1`` 且不传 ``__decision__``，句与句之间不共享状态。

跑法（项目根；这两个文件放在 ``devtools/`` 而不是 ``scripts/``——发布包带的是
``app/`` + ``scripts/`` + H5 那一份，harness 和语料不该上台）：
    PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe devtools/intent_harness.py --pilot
    PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe devtools/intent_harness.py --repeat 3 > logs/_harness.out 2>&1
    PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe devtools/intent_harness.py --compare logs/intent_harness_1209_baseline.json
"""
import argparse
import asyncio
import csv
import hashlib
import io
import json
import os
import statistics
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))
for _s in (sys.stdout, sys.stderr):
    _s.reconfigure(encoding="utf-8", errors="replace")

from common import alarm_core as core  # noqa: E402
from common import alarm_prompts as ap  # noqa: E402
from common import db_config  # noqa: E402,F401  （导入即把 .env 读进进程，和台上同一把钥匙）
from common import llm_client  # noqa: E402
from flows.alarm_config import prompt_parts as pp  # noqa: E402
from flows.alarm_config import steps  # noqa: E402
from flows.engine import FlowSuspend  # noqa: E402

CORPUS = os.path.join(ROOT, "devtools", "intent_corpus.jsonl")
#: 逐句比对的读数键：对客可见那几格（含复述句）+ 模型那六格信号。
#: 之所以两样都记：对客格是「客户看到的结果」，信号格漂了而对客格没漂 = 代码那层收住了，
#: 只有两个数一起看，才知道下一刀该动提示词还是动尺子。
READ_KEYS = ["outcome", "ask", "focus", "mute", "tr", "days", "region", "scene",
             "approx", "confirm", "sig.intent_kind", "sig.time_scope", "sig.asks_count",
             "sig.frame_said", "sig.time_alias", "sig.inferred"]


def flat_sig(sig: dict) -> dict:
    """模型那六格信号（键名不带前缀，比对时由 :func:`canon` 加 ``sig.``）。"""
    return {"intent_kind": sig.get("intent_kind") or "",
            "time_scope": sig.get("time_scope") or "",
            "asks_count": bool(sig.get("asks_count")),
            "frame_said": sig.get("frame_said") or "",
            "time_alias": sig.get("time_alias") or "",
            "inferred": list(sig.get("inferred_events") or [])}


def shape_of(draft: dict) -> bool:
    """这份草稿过不过对客那张模型（契约形状）。取不到校验器就退到结构自检。"""
    try:
        from api.recognize import AlarmConfig
    except Exception:
        need = {"scene", "focus_events", "mute_events", "time_ranges", "days", "regions"}
        return isinstance(draft, dict) and need <= set(draft)
    try:
        AlarmConfig.model_validate(core.outward_config(draft))
        return True
    except Exception:
        return False


def rule_pairs(raw: list) -> list:
    """``rule_items`` 两种形状都发：没挂块的是裸字符串，挂了块才是 dict。"""
    out = []
    for item in core.rule_items(raw or []):
        if isinstance(item, dict):
            out.append([str(item.get("label") or ""),
                        sorted(str(r) for r in (item.get("regions") or ()))])
        else:
            out.append([str(item), []])
    return sorted(out, key=lambda p: (p[0], p[1]))


async def one(case: dict) -> dict:
    """一句跑一遍，只回读数和账（异常不外抛：harness 要把「这句炸了」当成一种读数）。"""
    ctx = {"text": case["text"], "lang": case.get("lang", ""), "turn": 1}
    if isinstance(case.get("draft"), dict):
        ctx["draft"] = json.loads(json.dumps(case["draft"]))
    bucket = llm_client.open_task_usage()
    t0 = time.time()
    read = {"outcome": "", "ask": "", "focus": [], "mute": [], "tr": [], "days": [],
            "region": None, "scene": "", "approx": [], "confirm": "",
            "sig": flat_sig({}), "shape": None, "err": ""}
    try:
        res = await steps.understand(ctx)
        if res.ok:
            data = res.data or {}
            draft = data.get("draft") or {}
            read["outcome"] = "ok"
            read["focus"] = rule_pairs(draft.get("focus_events"))
            read["mute"] = rule_pairs(draft.get("mute_events"))
            read["tr"] = [f"{t.get('start')}-{t.get('end')}"
                          for t in (draft.get("time_ranges") or [])]
            read["days"] = list(draft.get("days") or [])
            read["region"] = draft.get("region") or None
            read["scene"] = draft.get("scene") or ""
            read["approx"] = list(draft.get("approximate") or [])
            read["confirm"] = core.confirm_text(draft)
            read["sig"] = flat_sig(data.get("signals") or {})
            read["shape"] = shape_of(draft)
        else:
            read["outcome"] = "fail"
            read["ask"] = str(res.error or "")
    except FlowSuspend as s:
        read["outcome"] = "suspend"
        read["ask"] = str(s.reason or "")
        if s.options:
            read["ask"] += " | " + "、".join(
                str(o.get("label") if isinstance(o, dict) else o) for o in s.options)
    except Exception as e:  # 网关、超时、代码里没接住的：都算一种读数，别让一句带走整轮
        read["outcome"] = "error"
        read["err"] = "%s: %s" % (type(e).__name__, str(e)[:160])
    read["ms"] = round((time.time() - t0) * 1000)
    read["usage"] = {k: v for k, v in (bucket or {}).items() if isinstance(v, (int, float))}
    return read


def canon(read: dict) -> dict:
    """比对的形状：列表 → 可哈希的稳定串。"""
    out = {}
    for k in READ_KEYS:
        v = read.get(k)
        if k.startswith("sig."):
            v = (read.get("sig") or {}).get(k[4:])
        if k in ("focus", "mute"):
            out[k] = json.dumps([[a, list(b)] for a, b in v], ensure_ascii=False)
        elif k == "sig.inferred":
            out[k] = json.dumps(sorted(v or []), ensure_ascii=False)
        elif isinstance(v, list):
            out[k] = json.dumps(v, ensure_ascii=False)
        elif v is None:
            out[k] = ""
        else:
            out[k] = v
    return out


def majority(vals: list) -> tuple:
    """出现最多的那个取值（并列取先出现的）：对拍比的是多数，不是首次。"""
    counts: dict = {}
    for v in vals:
        counts.setdefault(v, 0)
        counts[v] += 1
    best = max(counts.items(), key=lambda kv: (kv[1], -vals.index(kv[0])))
    return best


def summarize(cases: list, runs: dict, repeat: int, args) -> dict:
    """把每句的 N 遍收成两个数：形状命中率 + 逐键稳定率（分族）。"""
    per_case, fam_rows = [], {}
    for case in cases:
        reads = runs[case["id"]]
        cands = [canon(r) for r in reads]
        stable = {k: len({json.dumps(c[k], ensure_ascii=False) for c in cands}) == 1
                  for k in READ_KEYS}
        shapes = [r["shape"] for r in reads if r["shape"] is not None]
        row = {"id": case["id"], "text": case["text"], "fams": case.get("fams", []),
               "outcomes": [r["outcome"] for r in reads],
               "shape_ok": (sum(1 for s in shapes if s), len(shapes)),
               "stable": stable,
               "drift_keys": [k for k, ok in stable.items() if not ok],
               "values": {k: sorted({json.dumps(c[k], ensure_ascii=False)
                                     for c in cands if k in ("outcome", "focus", "tr", "confirm")})
                          for k in ("outcome", "focus", "tr", "confirm")},
               "majority": {k: majority([c[k] for c in cands])[0] for k in READ_KEYS},
               "ms": [r["ms"] for r in reads],
               "usage": [r["usage"] for r in reads]}
        per_case.append(row)
        for f in case.get("fams", ["?"]):
            fam_rows.setdefault(f, []).append(row)

    all_keys = [k for r in per_case for k in r["drift_keys"]]
    per_key = {k: sum(1 for r in per_case if k in r["drift_keys"]) for k in set(all_keys)}
    fam_stat = {}
    for f, rows in sorted(fam_rows.items()):
        n = len(rows)
        fam_stat[f] = {
            "cases": n,
            "all_stable": sum(1 for r in rows if not r["drift_keys"]),
            "shape_hit": sum(r["shape_ok"][0] for r in rows),
            "shape_total": sum(r["shape_ok"][1] for r in rows),
            "unstable_cases": sum(1 for r in rows if r["drift_keys"]),
        }
    return {"per_case": per_case, "per_key": per_key, "fam": fam_stat}


def report(summary: dict, runs: dict, args) -> None:
    per_case = summary["per_case"]
    reads = [r for rows in runs.values() for r in rows]
    ms = sorted(r["ms"] for r in reads)
    tin = sum(int(r["usage"].get("prompt", 0)) for r in reads)
    tout = sum(int(r["usage"].get("completion", 0)) for r in reads)
    cached = sum(int(r["usage"].get("cached", 0)) for r in reads)
    think = sum(int(r["usage"].get("reasoning", 0)) for r in reads)
    calls = sum(int(r["usage"].get("calls", 0)) for r in reads)
    outs = {}
    for r in reads:
        outs[r["outcome"]] = outs.get(r["outcome"], 0) + 1
    shape_hit = sum(r["shape_ok"][0] for r in per_case)
    shape_total = sum(r["shape_ok"][1] for r in per_case)
    print("\n== 这一次")
    print("  句子 %d ｜ 每句 %d 遍 ｜ 实际 %d 次调用 ｜ 模型 %s（思考 %s）"
          % (len(per_case), args.repeat, len(reads), args.model,
             "关" if not args.thinking else "开"))
    print("  出口分布 %s" % json.dumps(outs, ensure_ascii=False))
    print("  契约形状命中 %d/%d%s" % (shape_hit, shape_total,
          "" if shape_hit == shape_total else "  <-- 有形状不合的"))
    if ms:
        print("  墙钟 P50 %.1fs ｜ P95 %.1fs ｜ 最慢 %.1fs"
              % (statistics.median(ms) / 1000, ms[int(0.95 * (len(ms) - 1))] / 1000,
                 ms[-1] / 1000))
        print("  token 输入 %d ｜ 输出 %d ｜ 命中缓存 %d（缓存率 %s）"
              % (tin, tout, cached,
                 "%.3f" % (cached / tin) if tin else "取不到"))
    err = [r for r in reads if r["outcome"] == "error"]
    if err:
        print("  异常读数 %d 条，例：%s" % (len(err), err[0]["err"][:120]))

    print("\n== 分族稳定率（N 遍取值全一样的句子占比）")
    print("  %-12s %4s %10s %10s %10s" % ("族", "句数", "整句全稳", "形状命中", "有漂移"))
    for f, st in sorted(summary["fam"].items(), key=lambda kv: -kv[1]["cases"]):
        print("  %-12s %4d %9.0f%% %9d/%-3d %9d"
              % (f, st["cases"], 100.0 * st["all_stable"] / st["cases"],
                 st["shape_hit"], st["shape_total"] or 0, st["unstable_cases"]))

    print("\n== 漂的是哪一格（N 遍取值不一致的句子数）")
    for k, n in sorted(summary["per_key"].items(), key=lambda kv: -kv[1])[:10]:
        if n:
            print("  %-16s %d 句" % (k, n))

    bad = [r for r in per_case if r["drift_keys"]]
    print("\n== 漂移样例（最多列 12 句）")
    for r in bad[:12]:
        print("  [%s] %s" % (r["id"], r["text"][:34]))
        for k in r["drift_keys"][:4]:
            vals = sorted({json.dumps(canon(x)[k], ensure_ascii=False)
                           for x in runs[r["id"]]})
            print("      %-14s %s" % (k, " ｜ ".join(v[:110] for v in vals)))
    if not bad:
        print("  无")


def compare(summary: dict, base_path: str) -> None:
    base = json.load(io.open(base_path, encoding="utf-8"))
    old = {c["id"]: c for c in base["summary"]["per_case"]}
    diff = []
    for row in summary["per_case"]:
        ref = old.get(row["id"])
        if not ref:
            continue
        changed = [k for k in READ_KEYS
                   if k in ref["majority"] and ref["majority"][k] != row["majority"][k]]
        if changed:
            diff.append((row, changed, ref))
    print("\n== 与基线对拍（基线 %s｜正文指纹 %s/%s）"
          % (os.path.basename(base_path), base["meta"]["prompt_sha12"],
             base["meta"]["prompt_chars"]))
    print("  多数读数与基线不同：%d/%d 句" % (len(diff), len(summary["per_case"])))
    for row, changed, ref in diff[:20]:
        print("  [%s] %s" % (row["id"], row["text"][:30]))
        for k in changed[:3]:
            print("      %-14s 旧 %s\n      %-14s 新 %s"
                  % (k, json.dumps(ref["majority"][k], ensure_ascii=False)[:100],
                     "", json.dumps(row["majority"][k], ensure_ascii=False)[:100]))
    base_drift = sum(1 for c in base["summary"]["per_case"] if c["drift_keys"])
    now_drift = sum(1 for r in summary["per_case"] if r["drift_keys"])
    print("  漂移句数：基线 %d → 现在 %d（越少越稳；持平但上面有改动=取值换了）"
          % (base_drift, now_drift))


async def run_all(cases, args, runs):
    gate = asyncio.Semaphore(max(1, args.concurrency))

    async def worker(case):
        async with gate:
            return case["id"], await one(case)

    jobs = [worker(c) for c in cases for _n in range(args.repeat)]
    done = 0
    for fut in asyncio.as_completed(jobs):
        cid, read = await fut
        runs[cid].append(read)
        done += 1
        if done % 25 == 0:
            print("  …%d/%d" % (done, len(jobs)), flush=True)


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--repeat", type=int, default=3)
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--family", default="", help="只跑带这个族标的句子")
    p.add_argument("--pilot", action="store_true", help="每族取前 1 句，先验 harness 自己")
    p.add_argument("--model", default="")
    p.add_argument("--thinking", action="store_true")
    p.add_argument("--concurrency", type=int, default=3)
    p.add_argument("--compare", default="")
    p.add_argument("--out", default="")
    args = p.parse_args()

    args.model = args.model or os.getenv("DASHSCOPE_MODEL", "").strip() or "qwen3.8-flash"
    if not llm_client.get_api_key():
        print("[harness] 没有模型钥匙（.env 的 DASHSCOPE_API_KEY），停。")
        return 2
    # 档位就地钉死：understand 里那一行 **pp.llm_args("understand") 是属性查找，换掉即生效
    pp.llm_args = lambda node, tier="": {"model": args.model,
                                         "enable_thinking": bool(args.thinking),
                                         "fallback": None}

    cases = [json.loads(l) for l in io.open(CORPUS, encoding="utf-8") if l.strip()]
    if args.family:
        cases = [c for c in cases if args.family in c.get("fams", [])]
    if args.pilot:
        seen, picked = set(), []
        for c in cases:
            f = c["fams"][0]
            if f not in seen:
                seen.add(f)
                picked.append(c)
        cases = picked
    if args.limit:
        cases = cases[:args.limit]

    body = ap.INTENT_SYSTEM
    meta = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "repeat": args.repeat,
            "model": args.model, "thinking": bool(args.thinking),
            "prompt_sha12": hashlib.sha1(body.encode("utf-8")).hexdigest()[:12],
            "prompt_chars": len(body.encode("utf-8")),
            "corpus_sha12": hashlib.sha1(io.open(CORPUS, "rb").read()).hexdigest()[:12],
            "turns_max": core.turn_limit(), "crowd_min": core.crowd_min(),
            "cases": len(cases)}
    print("[harness] %s" % json.dumps(meta, ensure_ascii=False), flush=True)
    print("[harness] 预计调用 %d 次（带草稿那几路每遍多打一次补抽），并发 %d"
          % (len(cases) * args.repeat, args.concurrency), flush=True)

    runs = {c["id"]: [] for c in cases}
    t0 = time.time()
    asyncio.run(run_all(cases, args, runs))
    meta["wall_secs"] = round(time.time() - t0, 1)
    summary = summarize(cases, runs, args.repeat, args)
    report(summary, runs, args)

    # **先落盘再对拍**：上一版顺序反了，基线路径写错抛 FileNotFoundError，
    # 288 次调用的逐句数据跟着一起没了 —— 重跑一次的钱本来可以省掉。
    out = args.out or os.path.join(
        ROOT, "logs", "intent_harness_%s.json" % time.strftime("%m%d_%H%M"))
    json.dump({"meta": meta, "summary": summary, "runs": runs},
              io.open(out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print("[harness] 本轮逐句数据已写入 %s" % out, flush=True)

    if args.compare:
        if not os.path.exists(args.compare):
            # 基线找不到只说一声，别把已经跑完的这轮判成失败
            print("[harness] 没对拍：基线文件不存在 -> %s（本轮数据已在上面那个文件里）"
                  % args.compare, flush=True)
        else:
            compare(summary, args.compare)
    print("\n[harness] 基线写到 %s" % out, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
