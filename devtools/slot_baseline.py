# -*- coding: utf-8 -*-
"""五格逐条确认改造前的**现状基线**：每句今天实际弹几屏、五格各被这句填了没有。

为什么先跑这个（12-10 他认的顺序里第 1 步）：改完之后要说得出「哪些句子从 1 屏变 5 屏、
哪些本来就要问」，没有基线就只能凭感觉说"多问了几轮"。

约定与 intent_harness 同一套：不走 HTTP、不写任务库、档位就地钉死、一句一号。
跑法（项目根）：
    .venv/Scripts/python.exe devtools/slot_baseline.py > logs/_slot_base.out 2>&1
"""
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
from common import db_config  # noqa: E402,F401  （导入即把 .env 读进进程）
from common import llm_client  # noqa: E402
from flows.alarm_config import prompt_parts as pp  # noqa: E402
from flows.alarm_config import steps  # noqa: E402
from flows.engine import FlowSuspend  # noqa: E402

OUT = io.open(os.path.join(ROOT, "logs", "slot_baseline_1210.json"), "w", encoding="utf-8")
CORPUS = os.path.join(ROOT, "devtools", "intent_corpus.jsonl")
# 每句**自己有没有提到**那一格：只看原话，不看模型抽出了什么（默认值是后来被追问出来的）
SAID = {
    "事件": re.compile(r"人|车|狗|猫|包裹|消防|电动车|访客|孩子|工人|人员|车辆"),
    "时间": re.compile(r"\d+\s*[:：点]\s*\d*|上午|下午|晚上|早上|凌晨|夜里|半夜|全天|打烊|"
                      r"上班|下班|白天|傍晚|随时|任何时间"),
    "生效日": re.compile(r"工作日|周末|周[一二三四五六日天]|星期|节假日|每月|每逢"),
    "区域": re.compile(r"门口|院子|走道|车库|店前|路边|室内|室外|走廊|电梯|仓库|货架|门口|区域|这块|那片"),
    "勿扰": re.compile(r"不要提醒|别吵|勿扰|不用管|屏蔽|别报|不用通知"),
}


def w(obj=None):
    OUT.write(json.dumps(obj, ensure_ascii=False) + "\n")
    OUT.flush()


async def one(case, sem):
    text = case["text"]
    ctx = {"text": text, "lang": "", "turn": 1}
    rec = {"id": case.get("id", ""), "text": text, "said": {}, "outcome": "",
           "screen1": "", "ask": "", "windows": 0, "days": 0, "ms": 0}
    for slot, rx in SAID.items():
        rec["said"][slot] = bool(rx.search(text))
    async with sem:
        t0 = time.time()
        try:
            res = await steps.understand(ctx)
            if res.ok:
                draft = (res.data or {}).get("draft") or {}
                rec["outcome"] = "ok"
                rec["windows"] = len(core.windows_of(draft))
                rec["days"] = len(draft.get("days") or [])
                # 第一屏问的是哪一格：抽不出事件 / 时段那一问 / 直接进确认
                if not core.rule_labels(draft.get("focus_events")):
                    rec["screen1"] = "问事件"
                elif not core.windows_of(draft):
                    rec["screen1"] = "问时段"
                else:
                    rec["screen1"] = "直接确认屏"
            else:
                rec["outcome"] = "fail"
                rec["screen1"] = str(res.error or "")[:40]
        except FlowSuspend as s:
            rec["outcome"] = "suspend"
            rec["ask"] = str(s.reason or "")[:36]
            opts = getattr(s, "options", None) or []
            rec["screen1"] = "挂起：" + ("、".join(str(x) for x in opts[:2]) or "无候选")
        except Exception as e:  # noqa: BLE001
            rec["outcome"] = "error"
            rec["screen1"] = "%s:%s" % (type(e).__name__, str(e)[:40])
        rec["ms"] = int((time.time() - t0) * 1000)
    return rec


async def main():
    if not llm_client.get_api_key():
        print("[baseline] 没有模型钥匙（.env 的 DASHSCOPE_API_KEY），停。")
        return 2
    pp.llm_args = lambda node, tier="": {"model": "qwen3.8-flash",
                                         "enable_thinking": False, "fallback": None}
    cases = []
    for line in io.open(CORPUS, encoding="utf-8"):
        try:
            d = json.loads(line)
        except Exception:
            continue
        if d.get("text"):
            cases.append(d)
    print("[baseline] 语料 %d 句，每句 1 次调用（并发 3）" % len(cases))
    sem = asyncio.Semaphore(3)
    recs = await asyncio.gather(*(one(c, sem) for c in cases))
    for r in recs:
        w(r)

    n = len(recs) or 1
    ok = [r for r in recs if r["outcome"] in ("ok", "suspend")]
    print("\n== 现状：第一屏落在哪 ==")
    for k, v in Counter(r["screen1"] for r in recs).most_common():
        print("  %4d  %s" % (v, k))
    print("\n== 每句自己提到了哪些格（不看默认值） ==")
    for slot in SAID:
        c = sum(1 for r in ok if r["said"][slot])
        print("  %-6s %4d / %d = %2.0f%%" % (slot, c, len(ok), c / len(ok) * 100))
    print("\n== 今天实际弹几屏（第一屏 + 是否还要问） ==")
    screens = Counter()
    for r in ok:
        extra = 0 if r["screen1"] == "直接确认屏" else 1
        screens["%d 屏" % (1 + extra)] += 1
    for k, v in sorted(screens.items()):
        print("  %4d  句 %s" % (v, k))
    avg = sum((0 if r["screen1"] == "直接确认屏" else 1) + 1 for r in ok) / max(1, len(ok))
    print("\n  平均 %.2f 屏/句（今天）  →  逐条确认后固定 5 屏/句，平均多 %.2f 屏"
          % (avg, 5 - avg))
    slow = sorted(ok, key=lambda r: -r["ms"])[:3]
    print("  最慢三句：%s" % "、".join("%s %dms" % (r["text"][:10], r["ms"]) for r in slow))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
