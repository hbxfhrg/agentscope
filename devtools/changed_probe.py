# -*- coding: utf-8 -*-
"""changed 那一族现在到底走到哪一屏：模型给出状态写法时是落草稿，还是又回征询屏。

跑法（先起隔离实例）：
    NO_PROXY= PYTHONIOENCODING=utf-8 PROBE_BASE=http://127.0.0.1:8044 .venv/Scripts/python.exe -u devtools/changed_probe.py > logs/chg.out 2>&1
"""
import json
import os
import time
import urllib.request

B = os.environ.get("PROBE_BASE", "http://127.0.0.1:8044")
CUR = {"scene": "未提及", "focus_events": [], "mute_events": [], "mute_abstract": False,
       "region": None, "time_ranges": []}
SENTS = ["增氧机停了告诉我", "门口那辆车被挪动过提醒我", "货物被搬离货架告诉我"]


def call(msg, sid, cur=None):
    body = {"message": msg, "session_id": sid, "wait_secs": 110, "lang": "cn",
            "current": cur or CUR}
    req = urllib.request.Request(B + "/api/ai/intent",
                                 data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    d = json.loads(urllib.request.urlopen(req, timeout=140).read().decode("utf-8"))
    x = d.get("data") or d
    for _ in range(40):
        if x.get("status") not in ("running", "pending") or not x.get("task_id"):
            break
        time.sleep(3)
        d = json.loads(urllib.request.urlopen(
            B + "/api/ai/tasks/%s/result" % x["task_id"], timeout=60).read().decode("utf-8"))
        x = d.get("data") or d
    return x


def brief(tag, d):
    cfg = d.get("config") or {}
    alt = (d.get("alternatives") or {}).get("options") or []
    print("  %-4s status=%-16s focus=%s alt=%s" % (tag, d.get("status"),
                                                   cfg.get("focus_events"), alt))
    print("      ", str(d.get("reply") or d.get("confirm_text") or "")[:150])


def main():
    for i, sent in enumerate(SENTS):
        sid = "chg%d" % i
        print("\n### %s" % sent)
        d1 = call(sent, sid)
        brief("第1句", d1)
        opts = (d1.get("alternatives") or {}).get("options") or []
        if opts:
            d2 = call(opts[0], sid, d1.get("config") or CUR)
            brief("点出路", d2)
            d3 = call("全天", sid, d2.get("config") or CUR)
            brief("答全天", d3)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
