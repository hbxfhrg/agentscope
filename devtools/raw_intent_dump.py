# -*- coding: utf-8 -*-
"""12-13 归因：absent 那一族的写法到底是模型填在 `nearest` 还是落进 `focus_events`。

为什么要它：HTTP 那一路失败任务只落 usage+intent，读不到模型原始 JSON，
「提示词那一改有没有效」和「代码认形状那一改有没有用」就分不开。
这里不走 HTTP、不写任务库，直接替身一层包住 `chat_completion` 把原始报文留下来。

跑法（项目根）：
    NO_PROXY= PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe -u devtools/raw_intent_dump.py > logs/raw_intent.txt 2>&1
"""
import asyncio
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))
for _s in (sys.stdout, sys.stderr):
    _s.reconfigure(encoding="utf-8", errors="replace")

from common import alarm_core as core  # noqa: E402
from common import db_config  # noqa: E402,F401
from flows.alarm_config import steps  # noqa: E402
from flows.engine import FlowSuspend  # noqa: E402

SENTS = [("门口有快递被拿走提醒我", ""), ("车位空着就提醒我", ""),
         ("羊不见了告诉我", ""), ("tell me when the parcel is gone", "en")]
RAW = []
_ORIG = core.chat_completion


async def spy(system, user, **kw):
    out = await _ORIG(system, user, **kw)
    RAW.append(out)
    return out


def main():
    core.chat_completion = spy
    for sent, lang in SENTS:
        for rep in (1, 2):
            RAW.clear()
            ctx = {"text": sent, "lang": lang, "turn": 1, "tenant_id": None}
            try:
                res = asyncio.run(steps.understand(ctx))
                said = str(getattr(res, "error", "") or "")[:120]
            except FlowSuspend as susp:
                res, said = None, "SUSPEND " + str(susp)[:100]
            got = {}
            for payload in RAW:
                try:
                    d = json.loads(payload)
                except Exception:
                    continue
                if d.get("nearest") or d.get("focus_events") or d.get("intent"):
                    got = d
            print("[%d] %s (%s)" % (rep, sent, lang or "zh"))
            print("     nearest=%s focus=%s supported=%s" % (
                got.get("nearest"), got.get("focus_events"), got.get("supported")))
            print("     gap=%s" % str(got.get("gap") or "")[:60])
            print("     屏上: %s" % said.replace("\n", " "))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
