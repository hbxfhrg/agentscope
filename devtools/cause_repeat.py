# -*- coding: utf-8 -*-
"""「因果→结果」那条提示词规则的稳定度：同族四句各连打三轮，数 nearest 给没给。

跑法（先起隔离实例）：
    NO_PROXY= PYTHONIOENCODING=utf-8 PROBE_BASE=http://127.0.0.1:8044 .venv/Scripts/python.exe -u devtools/cause_repeat.py > logs/cr_repeat.out 2>&1
"""
import io
import json
import os
import sys
import time
import urllib.request

B = os.environ.get("PROBE_BASE", "http://127.0.0.1:8044")
OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   "logs", "cr_repeat_detail.txt")
CUR = {"scene": "未提及", "focus_events": [], "mute_events": [], "mute_abstract": False,
       "region": None, "time_ranges": []}
SENTS = ["门口有快递被拿走提醒我", "车位空着就提醒我", "羊不见了告诉我",
         "tell me when the parcel is gone"]
REPEAT = int(os.environ.get("CR_REPEAT", "3"))
_log = io.open(OUT, "w", encoding="utf-8")


def call(msg, sid, lang="zh"):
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
    hits = {}
    for rep in range(REPEAT):
        for idx, sent in enumerate(SENTS):
            lang = "en" if sent.isascii() else "zh"
            sid = "rr%d-%d" % (rep, idx)
            d = call(sent, sid, lang)
            text = " ".join(str(d.get(k) or "") for k in ("reply", "confirm_text", "note"))
            import re as _re
            m = _re.findall(r"先设成「(.+?)」|\"(.+?)\"", text)
            _log.write("[%d/%d] %s -> %s  offer=%s\n" % (
                rep + 1, idx + 1, sent, d.get("status"), m[:2]))
            _log.write("   reply: %s\n\n" % text[:150])
            _log.flush()
            a, b = hits.get(sent, (0, 0))
            hits[sent] = (a + (1 if d.get("status") != "unsupported" else 0), b + 1)
    print("\n### 出路给得出（非 unsupported）的比例")
    for k, (a, b) in hits.items():
        print("  %d/%d  %s" % (a, b, k))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
