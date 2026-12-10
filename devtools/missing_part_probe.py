# -*- coding: utf-8 -*-
"""「是货车还是叉车」这一类：现在退到哪条默认回复，模型那几格里真有什么。

要分的不是"像不像问句"，是**这句缺哪一块**：缺对象、缺动作、两块都有但判不了、
还是这句根本不是在设规则。四类答案不一样，现在是一句能力说明全兜住。
跑法（项目根）：.venv/Scripts/python.exe devtools/missing_part_probe.py > logs/_missing.out 2>&1
"""
import asyncio
import io
import json
import os
import sys
import time
from collections import Counter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))
for _s in (sys.stdout, sys.stderr):
    _s.reconfigure(encoding="utf-8", errors="replace")

from common import alarm_core as core  # noqa: E402
from common import db_config  # noqa: E402,F401  （导入即把 .env 读进进程）
from common import llm_client  # noqa: E402
from flows.alarm_config import prompt_parts as pp  # noqa: E402
from flows.alarm_config import steps  # noqa: E402
from flows.engine import FlowSuspend  # noqa: E402

OUT = io.open(os.path.join(ROOT, "logs", "missing_part_probe_1210.txt"), "w", encoding="utf-8")

SENTS = [
    "是货车还是叉车", "那里停的是车还是人", "门口那个是啥", "画面里有没有东西",
    "是人是鬼", "那辆是什么车", "今天天气怎么样", "你能看到什么",
    "有辆车", "有人", "车", "不知道要盯什么",
]


def w(s):
    OUT.write(str(s) + "\n")
    OUT.flush()


async def one(text, sem):
    ctx = {"text": text, "lang": "", "turn": 1}
    async with sem:
        t0 = time.time()
        read = {"labels": [], "approx": [], "nearest": [], "gap": "", "kind": "",
                "supported": None, "err": "", "ms": 0}
        try:
            res = await steps.understand(ctx)
            data = res.data or {}
            draft = data.get("draft") or {}
            read["labels"] = core.rule_labels(draft.get("focus_events"))
            read["approx"] = list(draft.get("approximate") or [])
            read["nearest"] = [str(x) for x in (data.get("nearest") or [])]
            read["gap"] = str(data.get("gap") or "")[:40]
            sig = data.get("signals") or {}
            read["kind"] = str(sig.get("intent_kind") or "")
            read["supported"] = sig.get("supported")
        except FlowSuspend as s:
            read["err"] = "suspend:" + str(s.reason or "")[:70]
        except Exception as e:  # noqa: BLE001
            read["err"] = "%s:%s" % (type(e).__name__, str(e)[:70])
        read["ms"] = int((time.time() - t0) * 1000)
    return read


async def main():
    if not llm_client.get_api_key():
        w("[probe] 没有模型钥匙（.env 的 DASHSCOPE_API_KEY），停。")
        OUT.close()
        return 2
    pp.llm_args = lambda node, tier="": {"model": "qwen3.8-flash",
                                         "enable_thinking": False, "fallback": None}
    sem = asyncio.Semaphore(3)
    reads = await asyncio.gather(*(one(t, sem) for t in SENTS))
    stat = Counter()
    for t, r in zip(SENTS, reads):
        w("\n" + t)
        if r["err"]:
            stat["走到挂起/报错"] += 1
            w("   " + r["err"])
        w("   写法=%s  approximate=%s  nearest=%s" % (r["labels"] or "(空)", r["approx"], r["nearest"]))
        w("   intent_kind=%s  supported=%s  gap=%s  %dms"
          % (r["kind"], r["supported"], r["gap"], r["ms"]))
        if not r["labels"] and not r["err"]:
            stat["一条写法都没落上"] += 1
        if r["labels"] and not r["approx"]:
            stat["落上了且没标近似"] += 1
    w("\n== 汇总（%d 句）==" % len(SENTS))
    for k, v in stat.most_common():
        w("  %3d  %s" % (v, k))
    OUT.close()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
