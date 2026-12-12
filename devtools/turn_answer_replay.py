# -*- coding: utf-8 -*-
"""换轮那一问的**答案轮**探针：按界面真实发的报文形状走一遍。

为什么要它：命令行早期那轮答的是「可以」，界面上点的是那颗按钮自己的文本
「开始下一轮」—— 两个值走没走同一条分支，只有照界面的形状发才看得出来。

跑法（先起隔离实例）：
    NO_PROXY= PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe -u devtools/turn_answer_replay.py
"""
import json
import os
import time
import urllib.request

B = os.environ.get("PROBE_BASE", "http://127.0.0.1:8037")
CUR = {"scene": "未提及", "focus_events": [], "mute_events": [], "mute_abstract": False,
       "region": None, "time_ranges": []}
ANSWERS = ("开始下一轮", "继续这条", "可以")


def call(msg, sid, cur=None):
    body = {"message": msg, "session_id": sid, "wait_secs": 110}
    if cur is not None:
        body["current"] = cur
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
    print("    %-8s status=%-17s sid=%-14s focus=%s" % (
        tag, d.get("status"), d.get("session_id"), cfg.get("focus_events")))
    print("       ", str(d.get("reply") or d.get("confirm_text") or "")[:110])


def main():
    for with_cur in (True, False):
        print("\n### 带 current=%s（界面上那颗按钮发的就是这一种）" % with_cur)
        for ans in ANSWERS:
            sid = "rp-%s-%s" % ("cur" if with_cur else "nocur", ans)
            first = ans == "开始下一轮"
            call("门口有快递被拿走" if first else "门口有人出现就提醒我", sid,
                 CUR if with_cur else None)
            asked = call("换个话题", sid, CUR if with_cur else None)
            print("  答「%s」" % ans)
            brief("问", asked)
            brief("答", call(ans, sid, CUR if with_cur else None))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
