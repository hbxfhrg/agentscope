# -*- coding: utf-8 -*-
"""「孩子学习 / 写作业 / 玩手机」这一族：写法保不保得住那个**行为**，跑三遍看漂不漂。

判据不是"像不像"，是三件能对着 DEV 那行核的事：
  ① 落库写法里有没有行为词（学习/写作业/玩手机）——丢了就退化成「儿童出现」；
  ② 有没有被标成 approximate（标了就会多问一句「这条按哪个说法设」，DEV 那行要的是直接设）；
  ③ 出路那一排给的是不是与客户这句无关的写法（「人员进入」就是那种）。
跑法（项目根）：.venv/Scripts/python.exe devtools/study_probe.py > logs/_study_probe.out 2>&1
"""
import asyncio
import io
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
from common import db_config  # noqa: E402,F401  （导入即把 .env 读进进程，和台上同一把钥匙）
from common import llm_client  # noqa: E402
from flows.alarm_config import prompt_parts as pp  # noqa: E402
from flows.alarm_config import steps  # noqa: E402

OUT = io.open(os.path.join(ROOT, "logs", "study_probe_1210.txt"), "w", encoding="utf-8")
SENTS = ["孩子在书桌前学习就提醒我", "小孩在写作业提醒我", "孩子在玩手机通知我",
         "孩子在客厅学习提醒我", "小孩写作业的时候通知我", "孩子在看书提醒我"]
BEHAVIOR = re.compile(r"学习|写作业|玩手机|看书|读书|写作业|做作业")


def w(s):
    OUT.write(str(s) + "\n")
    OUT.flush()


async def one(text, sem):
    ctx = {"text": text, "lang": "", "turn": 1}
    async with sem:
        t0 = time.time()
        try:
            res = await steps.understand(ctx)
        except Exception as e:  # noqa: BLE001
            return {"err": "%s:%s" % (type(e).__name__, str(e)[:90])}
        if not res.ok:
            return {"err": str(res.error or "")[:90]}
        draft = (res.data or {}).get("draft") or {}
        return {"labels": core.rule_labels(draft.get("focus_events")),
                "approx": list(draft.get("approximate") or []),
                "nearest": [str(x) for x in ((res.data or {}).get("nearest") or [])],
                "gap": str((res.data or {}).get("gap") or "")[:60],
                "ms": int((time.time() - t0) * 1000)}


async def main():
    if not llm_client.get_api_key():
        w("[probe] 没有模型钥匙（.env 的 DASHSCOPE_API_KEY），停。")
        OUT.close()
        return 2
    pp.llm_args = lambda node, tier="": {"model": "qwen3.8-flash",
                                         "enable_thinking": False, "fallback": None}
    sem = asyncio.Semaphore(3)
    stat = Counter()
    for text in SENTS:
        runs = await asyncio.gather(*(one(text, sem) for _ in range(3)))
        w("\n" + text)
        for r in runs:
            if r.get("err"):
                stat["跑失败"] += 1
                w("   报错：" + r["err"])
                continue
            labels = "、".join(r["labels"]) or "(空)"
            kept = bool(BEHAVIOR.search(labels))
            stat["保住行为" if kept else "丢掉行为"] += 1
            if r["approx"]:
                stat["标了 approximate（会多问一句）"] += 1
            if not r["labels"]:
                stat["一条都没抽出来"] += 1
            off = [x for x in r["nearest"] if x and not BEHAVIOR.search(x)]
            if off:
                stat["出路给的是无关写法"] += 1
            w("   写法=%s  approximate=%s  出路=%s  gap=%s"
              % (labels, r["approx"], r["nearest"], r["gap"]))
        w("   → 三遍里保住行为 %d/3" % sum(1 for r in runs if BEHAVIOR.search(" ".join(r.get("labels") or []))))
    w("\n== 汇总（%d 句 ×3 遍）==" % len(SENTS))
    for k, v in stat.most_common():
        w("  %4d  %s" % (v, k))
    OUT.close()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
