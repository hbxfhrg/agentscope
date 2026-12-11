# -*- coding: utf-8 -*-
"""D 那条前提：屏上问了「可以吗？」，客户答"可以"之后，到底有没有真设上。

问一句却接不住，比不问更坏 —— 客户以为设好了。这一支不通的话，`可以吗？` 这个收口就不该写。
两条口子都验：① 客户回一句「可以 / 好的 / 就这么设」；② 客户点那颗出路（APP 回传的是那条写法本身）。

跑法（项目根；先起隔离实例，`ALARM_INTENT_V2=1`）：
    NO_PROXY= PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe -u devtools/confirm_followup.py > logs/_confirm.out 2>&1
"""
import json
import os
import sys
import urllib.request

BASE = os.environ.get("PROBE_BASE", "http://127.0.0.1:8022")
FIRST = "门口有快递被拿走提醒我"
REPLY = ["可以", "好的，就这么设", "快递出现"]      # 前两条是答话，第三条是点那颗出路


def call(msg, sid, current=None):
    body = {"message": msg, "session_id": sid, "wait_secs": 120}
    if current:
        body["current"] = current
    req = urllib.request.Request(BASE + "/api/ai/intent",
                                 data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    d = json.loads(urllib.request.urlopen(req, timeout=200).read().decode("utf-8"))
    return d.get("data") or d


def brief(tag, d):
    cfg = d.get("config") or {}
    print("  %-12s status=%-16s focus=%s" % (tag, d.get("status"), cfg.get("focus_events")))
    print("     那句：", str(d.get("reply") or d.get("confirm_text") or "")[:110])


def main():
    first = call(FIRST, "d-probe-0")
    print("=== 第一句「%s」" % FIRST)
    brief("触发", first)
    opts = [str((o or {}).get("label") if isinstance(o, dict) else o)
            for o in ((first.get("alternatives") or {}).get("options") or [])]
    print("     出路：", opts)
    print("\n=== 第二轮：客户怎么答")
    for i, reply in enumerate(REPLY, 1):
        sid = "d-probe-0"           # 同一个会话号 = 客户就是接着答这一问
        d = call(reply, sid)
        print("\n[答法 %d] 客户回：%s（会话接得上吗）" % (i, reply))
        brief("原会话", d)
        fresh = call(FIRST, "d-probe-f%d" % i)          # 新会话：先触发那一问
        d2 = call(reply, "d-probe-f%d" % i, current={
            "focus_events": [], "mute_events": [], "time_range": None,
            "region": None, "days": []})                # 再带调用方那份配置答
        brief("带 current", d2)
        if fresh.get("status") != first.get("status"):
            print("     注：新会话第一句的回法与首跑不同（%s vs %s）" % (
                fresh.get("status"), first.get("status")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
