# -*- coding: utf-8 -*-
"""带 current 再说一句时到底存成几条：从开发库取同一会话的相邻两句，真打 understand 一跳。

三条读数都不需要我当判官：
  A 追加率      —— 第二句之后 focus 从 1 条变 2 条的比例；
  B 整句写法率  —— 新加的那条是不是整句形状（带「提醒/通知/告诉我/的时候」或超过 6 字）；
  C 自相矛盾率  —— 模型自己那句 summary 里只提到一条、focus 却存了两条（= 该换却追加）。

约定与 intent_harness 同一套：不走 HTTP、不写任务库、档位就地钉死、一案一号。
跑法（项目根）：
    .venv/Scripts/python.exe devtools/append_pair_probe.py --pairs 40 > logs/_append_pair.out 2>&1
"""
import argparse
import asyncio
import io
import json
import os
import re
import sys
import time
from collections import Counter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))
for _s in (sys.stdout, sys.stderr):
    _s.reconfigure(encoding="utf-8", errors="replace")

from common import alarm_core as core  # noqa: E402
from common import db_config  # noqa: E402,F401
from common import llm_client  # noqa: E402
from flows.alarm_config import prompt_parts as pp  # noqa: E402
from flows.alarm_config import steps  # noqa: E402
from flows.engine import FlowSuspend  # noqa: E402

OUT = io.open(os.path.join(ROOT, "logs", "append_pair_probe_1210.txt"), "w", encoding="utf-8")
SENTY = re.compile(r"提醒|通知|告诉|报告|的时候|就报|出现时|要我")


def w(s):
    OUT.write(str(s) + "\n")
    OUT.flush()


def load_pairs(limit):
    """同一会话里相邻两句真话（第二句发出去时，界面带的就是第一句那轮的草稿）。"""
    from sqlalchemy import create_engine, text

    eng = create_engine(db_config.sync_url(), pool_pre_ping=True)
    with eng.connect() as c:
        rows = c.execute(text(
            "SELECT session_id, created_at, JSON_UNQUOTE(JSON_EXTRACT(input,'$.text')) t, "
            "JSON_EXTRACT(input,'$.draft') d FROM flow_tasks "
            "WHERE flow_type='alarm_config' AND session_id IS NOT NULL "
            "AND JSON_EXTRACT(input,'$.text') IS NOT NULL "
            "ORDER BY session_id, created_at LIMIT 6000")).all()
    by = {}
    for r in rows:
        by.setdefault(r[0], []).append(r)
    pairs = []
    for sid, seq in by.items():
        for a, b in zip(seq, seq[1:]):
            # 列按**位置**取，不按 `r.t` / `r.d`：别名 `t` 撞上 SQLAlchemy 的 ``Row._t``
            # （已弃用），取到的是整行元组而不是那一列。pilot 那 5 对「全报错」就是这么来的：
            # 喂进模型的句子成了 ``('045dbe…', datetime(…))``，模型回「这句还没落到一个可
            # 监控的事件上」，看着像功能坏了。
            da_raw = a[3]
            da = json.loads(da_raw) if isinstance(da_raw, (str, bytes)) else da_raw
            if not isinstance(da, dict):
                continue
            focus = core.rule_labels(da.get("focus_events"))
            if not focus:
                continue                      # 第一轮还没抽出东西，谈不上"追加"
            tb = str(b[2] or "").strip()
            if not tb or tb == core.TIME_ASK_ALL_DAY or tb in core.EDIT_ASKS:
                continue                      # 答追问的那一句不算"再说一件事"
            pairs.append({"sid": sid, "first": str(a[2] or "")[:40], "second": tb[:40],
                          "base_focus": focus})
            if len(pairs) >= limit:
                return pairs
    return pairs


async def one(pair, sem):
    ctx = {"text": pair["second"], "lang": "", "turn": 2,
           "draft": dict(core.draft_default(), focus_events=list(pair["base_focus"]))}
    async with sem:
        bucket = llm_client.open_task_usage()
        t0 = time.time()
        read = {"focus": [], "summary": "", "err": "", "ms": 0}
        try:
            res = await steps.understand(ctx)
            if res.ok:
                draft = (res.data or {}).get("draft") or {}
                read["focus"] = core.rule_labels(draft.get("focus_events"))
                read["summary"] = str((res.data or {}).get("summary") or "")
            else:
                read["err"] = str(res.error or "")[:120]
        except FlowSuspend as s:
            read["err"] = "suspend:" + str(s.reason or "")[:80]
        except Exception as e:  # noqa: BLE001
            read["err"] = "%s:%s" % (type(e).__name__, str(e)[:100])
        read["ms"] = int((time.time() - t0) * 1000)
        read["usage"] = {k: v for k, v in (bucket or {}).items() if isinstance(v, (int, float))}
    return read


def classify(pair, read):
    """三条读数：追加、整句形状、summary 自相矛盾。"""
    before = set(pair["base_focus"])
    after = list(read["focus"])
    added = [x for x in after if x not in before]
    out = {"appended": len(after) > len(before) and bool(added), "added": added}
    out["sentence"] = [x for x in added if SENTY.search(x) or len(x) > 6]
    # 模型 summary 只提到原来那一条，却把新的也存进去了 = 它自己认为还是同一件事
    s = read["summary"]
    out["summary_conflict"] = bool(s) and len(after) > len(before) and all(
        (a not in s) for a in added)
    return out


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="qwen3.8-flash")
    ap.add_argument("--pairs", type=int, default=40)
    ap.add_argument("--concurrency", type=int, default=3)
    args = ap.parse_args()
    if not llm_client.get_api_key():
        w("[probe] 没有模型钥匙（.env 的 DASHSCOPE_API_KEY），停。")
        OUT.close()
        return 2
    pp.llm_args = lambda node, tier="": {"model": args.model,
                                         "enable_thinking": False, "fallback": None}
    pairs = load_pairs(args.pairs)
    w(f"同一会话的相邻两句 = {len(pairs)} 对（档位 {args.model}、关思考、直接调 understand）")
    sem = asyncio.Semaphore(args.concurrency)
    reads = await asyncio.gather(*(one(p, sem) for p in pairs))
    stat = Counter()
    errs = []
    shown = []
    tok = 0
    for p, r in zip(pairs, reads):
        if r["err"]:
            stat["跑失败"] += 1
            if len(errs) < 6:
                errs.append((p["second"], r["err"]))
            continue
        tok += int((r.get("usage") or {}).get("prompt_tokens") or 0)
        c = classify(p, r)
        stat["有效对"] += 1
        if c["appended"]:
            stat["A 追加成多条"] += 1
        if c["sentence"]:
            stat["B 新加的是整句形状"] += 1
        if c["summary_conflict"]:
            stat["C summary 只提一件事却存了两条"] += 1
        if c["appended"] and len(shown) < 14:
            shown.append((p, r, c))
    n = stat["有效对"] or 1
    w("")
    for k in ("有效对", "A 追加成多条", "B 新加的是整句形状", "C summary 只提一件事却存了两条", "跑失败"):
        if k in stat:
            w(f"  {stat[k]:4d}  {k}" + (f"  = {stat[k] / n * 100:.1f}%" if k != "有效对" else ""))
    w(f"\n账：输入合计 {tok} token")
    if errs:
        w("\n== 跑失败的报错（前 6 条）==")
        for said, e in errs:
            w(f"  「{said}」 → {e}")
    w("\n== 追加了的对（前 14 条）==")
    for p, r, c in shown:
        w(f"  第一句「{p['first']}」→ {p['base_focus']}")
        w(f"  第二句「{p['second']}」→ 新增 {c['added']}"
          + (f"  整句形状 {c['sentence']}" if c["sentence"] else "")
          + ("  ★summary 只提一件事" if c["summary_conflict"] else ""))
        w(f"     summary：{r['summary'][:90]}")
    OUT.close()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
