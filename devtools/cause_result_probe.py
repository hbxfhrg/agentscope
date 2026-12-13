# -*- coding: utf-8 -*-
"""12-13 因果→结果那一改的活体读数：模型给的是不是「结果状态」写法。

跑法（先起隔离实例）：
    NO_PROXY= PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe -u devtools/cause_result_probe.py
"""
import json
import os
import time
import urllib.request

B = os.environ.get("PROBE_BASE", "http://127.0.0.1:8044")
CUR = {"scene": "未提及", "focus_events": [], "mute_events": [], "mute_abstract": False,
       "region": None, "time_ranges": []}

CASES = [
    ("cr01", "门口有快递被拿走提醒我", "zh"),
    ("cr02", "羊不见了告诉我", "zh"),
    ("cr03", "增氧机停了告诉我", "zh"),
    ("cr04", "门被推开了提醒我", "zh"),
    ("cr05", "车位空着就提醒我", "zh"),
    ("cr06", "目标消失了提醒我", "zh"),
    ("cr07", "tell me when the parcel is gone", "en"),
    ("cr08", "告訴我快遞被拿走了", "cht"),
]


def call(msg, sid, lang):
    body = {"message": msg, "session_id": sid, "wait_secs": 110, "lang": lang, "current": CUR}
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


def main():
    for cid, sentence, lang in CASES:
        sid = "cr-" + cid
        for turn in (1, 2):
            d = call(sentence if turn == 1 else "就按你说的这样设", sid, lang)
            cfg = d.get("config") or {}
            print("%s/%s %s  status=%s code=%s" % (
                cid, turn, sentence, d.get("status"), d.get("code")))
            print("     focus=%s" % (cfg.get("focus_events"),))
            ext = d.get("intent") or (d.get("debug") or {}).get("intent") or cfg.get("intent")
            if ext:
                print("     intent=%s" % json.dumps(ext, ensure_ascii=False)[:220])
            for key in ("nearest", "gap"):
                if d.get(key) or cfg.get(key):
                    print("     %s=%s" % (key, d.get(key) or cfg.get(key)))
            for key in ("reply", "confirm_text", "note"):
                txt = str(d.get(key) or "")
                if txt:
                    print("     %-12s %s" % (key, txt[:160].replace("\n", " / ")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
