# -*- coding: utf-8 -*-
"""逐条确认后每句要几屏 —— 对拍第 1 步基线（今天平均 1.92 屏/句）。

只读：跑 `understand` 拿草稿，再按 B 口径数格子，不改任何流程。
跑法：.venv/Scripts/python.exe devtools/slot_screens.py > logs/_screens.out 2>&1
"""
import asyncio
import io
import json
import os
import sys
from collections import Counter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))
for _s in (sys.stdout, sys.stderr):
    _s.reconfigure(encoding="utf-8", errors="replace")

from common import alarm_core as core          # noqa: E402
from common import db_config                   # noqa: E402,F401
from common import llm_client                  # noqa: E402
from flows.alarm_config import prompt_parts as pp   # noqa: E402
from flows.alarm_config import steps           # noqa: E402
from flows.engine import FlowSuspend           # noqa: E402

OUT = io.open(os.path.join(ROOT, "logs", "slot_screens_1210.json"), "w", encoding="utf-8")


async def one(case, sem):
    text = case["text"]
    async with sem:
        try:
            res = await steps.understand({"text": text, "lang": "", "turn": 1})
            draft = (res.data or {}).get("draft") or {} if res.ok else {}
        except FlowSuspend:
            draft = {}
        except Exception:  # noqa: BLE001
            draft = {}
    slots = core.slots_to_confirm(draft, text)
    return {"id": case.get("id", ""), "text": text, "slots": slots,
            "screens": len(slots) + 1}     # +1 = 确认屏


async def main():
    if not llm_client.get_api_key():
        print("[screens] 没有模型钥匙，停。")
        return 2
    pp.llm_args = lambda n, t="": {"model": "qwen3.8-flash", "enable_thinking": False,
                                   "fallback": None}
    cases = []
    for line in io.open(os.path.join(ROOT, "devtools", "intent_corpus.jsonl"), encoding="utf-8"):
        try:
            d = json.loads(line)
        except Exception:
            continue
        if d.get("text"):
            cases.append(d)
    sem = asyncio.Semaphore(3)
    recs = await asyncio.gather(*(one(c, sem) for c in cases))
    for r in recs:
        OUT.write(json.dumps(r, ensure_ascii=False) + "\n")
    OUT.close()
    n = len(recs) or 1
    dist = Counter(r["screens"] for r in recs)
    avg = sum(r["screens"] for r in recs) / n
    print("\n== 逐条确认后每句几屏（B 口径，96 句真模型）==")
    for k in sorted(dist):
        print("  %4d 句  %d 屏" % (dist[k], k))
    print("\n  平均 %.2f 屏/句   基线（今天）1.92 屏/句   差 +%.2f" % (avg, avg - 1.92))
    per = Counter()
    for r in recs:
        for s in r["slots"]:
            per[s] += 1
    print("  各格占屏次数：", dict(per))
    worst = sorted(recs, key=lambda r: -r["screens"])[:5]
    print("  屏数最多的五句：")
    for r in worst:
        print("    %d 屏  %s  ← %s" % (r["screens"], r["text"][:22], "、".join(r["slots"])))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
