# -*- coding: utf-8 -*-
"""「原因→结果」落到屏上的那一条路：一句话进去，看它走不走到确认屏、确认屏念的是不是结果。

12-13 为什么要它：上一版那一屏只回「可以先设成…」，客户点完那颗下一轮又被同一刀拒回去
（实测第二轮仍 unsupported）。这一版把结果态写法直接落进草稿，所以要看的是**整条路**：
第一句 → 追问时段那一屏（focus 已带「快递不在」）→ 答「全天」→ 待确认 → 确认 → saved。

跑法（先起隔离实例）：
    NO_PROXY= PYTHONIOENCODING=utf-8 PROBE_BASE=http://127.0.0.1:8044 .venv/Scripts/python.exe -u devtools/cause_land_probe.py > logs/cr_land.out 2>&1
"""
import json
import os
import time
import urllib.request

B = os.environ.get("PROBE_BASE", "http://127.0.0.1:8044")
CUR = {"scene": "未提及", "focus_events": [], "mute_events": [], "mute_abstract": False,
       "region": None, "time_ranges": []}
SENTS = [("门口有快递被拿走提醒我", "cn"), ("车位空着就提醒我", "cn"),
         ("羊不见了告诉我", "cn"), ("tell me when the parcel is gone", "en"),
         ("告訴我快遞被拿走了", "cht")]


def call(msg, sid, lang, cur=None):
    body = {"message": msg, "session_id": sid, "wait_secs": 110, "lang": lang,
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


def show(tag, d):
    cfg = d.get("config") or {}
    print("  %-6s status=%-16s focus=%s tr=%s" % (
        tag, d.get("status"), cfg.get("focus_events"), cfg.get("time_ranges")))
    for key in ("reply", "confirm_text", "note"):
        txt = str(d.get(key + "_display") or d.get(key) or "")
        if txt:
            print("         %-13s %s" % (key, txt[:190].replace("\n", " / ")))


def main():
    for idx, (sent, lang) in enumerate(SENTS):
        sid = "ld%d" % idx
        print("\n### %s (%s)" % (sent, lang))
        d1 = call(sent, sid, lang)
        show("第1句", d1)
        d2 = call("全天", sid, lang, d1.get("config") or CUR)
        show("答全天", d2)
        d3 = call("确认", sid, lang, d2.get("config") or CUR)
        show("确认", d3)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
