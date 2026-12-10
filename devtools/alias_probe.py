# -*- coding: utf-8 -*-
"""同句两段时间只落一段：把 `clarify_time` 那四个操作数一次打出来，定位是谁先返回。

不写库、不走 HTTP、档位就地钉死（与 intent_harness 同一套约定）。
跑法（项目根）：.venv/Scripts/python.exe devtools/alias_probe.py > logs/_alias_probe.out 2>&1
"""
import asyncio
import os
import sys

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

TEXT = "白天所有事件都通知，晚上只通知有人靠近收银台"
TABLE = {i["word"]: (i.get("kind"), i.get("start"), i.get("end"))
         for i in core.TIME_ALIASES}


def show(label, val):
    print("  %-22s %s" % (label, val))


async def main():
    if not llm_client.get_api_key():
        print("[probe] 没有模型钥匙（.env 的 DASHSCOPE_API_KEY），停。")
        return 2
    pp.llm_args = lambda node, tier="": {"model": "qwen3.8-flash",
                                         "enable_thinking": False, "fallback": None}
    print("表里有哪些代称（kind/start/end）：")
    for w, v in TABLE.items():
        print("   ", w, v)

    ctx = {"text": TEXT, "lang": "", "turn": 1}
    res = await steps.understand(ctx)
    draft = (res.data or {}).get("draft") or {}
    sig = (res.data or {}).get("signals") or {}
    print("\n== understand 之后 ==")
    show("事件", core.rule_labels(draft.get("focus_events")))
    show("draft.time_ranges", [(w.get("start"), w.get("end"))
                               for w in core.windows_of(draft)])
    show("draft.alias_said", draft.get("alias_said"))
    show("draft.note", str(draft.get("note") or "")[:90])
    show("signals.time_alias", sig.get("time_alias"))
    show("signals.time_scope", sig.get("time_scope"))

    print("\n== 各判据单独跑 ==")
    show("alias_tr(text)", core.alias_tr(TEXT))
    show("alias_from_model", core.alias_from_model(sig, TEXT))
    show("negated_alias_fill", core.negated_alias_fill(sig, TEXT))
    have = core.windows_of(draft)
    show("windows_of(draft)", [(w.get("start"), w.get("end")) for w in have])
    if hasattr(core, "extra_alias_windows"):
        show("extra_alias_windows", core.extra_alias_windows(TEXT, have, room=3 - len(have)))
    else:
        show("extra_alias_windows", "（这个 helper 已撤，探针里现算）")
        out = []
        for item in core.TIME_ALIASES:
            w = item["word"]
            if item.get("kind") != "range" or w not in TEXT:
                continue
            if (str(item.get("start")), str(item.get("end"))) in {
                    (str(x.get("start")), str(x.get("end"))) for x in have}:
                continue
            out.append((w, item.get("start"), item.get("end")))
        show("现算的候选段", out)

    print("\n== 真跑 clarify_time ==")
    ctx2 = {"text": TEXT, "lang": "", "turn": 1,
            "understand": res.data,
            "clarify_scope": {"draft": draft}}
    try:
        r2 = await steps.clarify_time(ctx2)
        d2 = (r2.data or {}).get("draft") or {}
        show("ok", r2.ok)
        show("clarified", (r2.data or {}).get("clarified"))
        show("alias", (r2.data or {}).get("alias"))
        show("返回的 time_ranges", [(w.get("start"), w.get("end"))
                                    for w in core.windows_of(d2)])
        show("返回的 note", str((r2.data or {}).get("note") or "")[:100])
    except FlowSuspend as s:
        show("挂起", str(s.reason)[:100])
        show("挂起候选", getattr(s, "options", None))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
