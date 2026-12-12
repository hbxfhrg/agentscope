# -*- coding: utf-8 -*-
"""换轮确认的两轮端到端：说「换个话题」→ 问一句 → 分别答"可以"与"不用"，看回包。

要验的是**接口层的真结果**，不是步骤里的字典：
- 答"是"：会话号必须换成新的（旧挂起被取消），并带一句"上一轮那条没保存"；
- 答"否"：上一屏原样再发一次（问题、候选、草稿都一致），且这一轮没多打模型；
- 没答这一问、直接说新需求：按新需求走，不被重复追问。

跑法（先起隔离实例，`ALARM_INTENT_V2=1`）：
    PROBE_BASE=http://127.0.0.1:8037 NO_PROXY= PYTHONIOENCODING=utf-8 \\
      .venv/Scripts/python.exe -u devtools/turn_boundary_probe.py
"""
import json
import os
import time
import urllib.request

BASE = os.environ.get("PROBE_BASE", "http://127.0.0.1:8037")


def poll(task_id, limit=140):
    """答案轮常常先回 running（异步起轮），必须**查到出结果为止**再读 ——
    不查就会把下一句的结果当成这一句的结果（12-12 这脚本先错过一次）。"""
    waited = 0.0
    while waited < limit:
        try:
            req = urllib.request.Request(BASE + "/api/ai/tasks/%s/result" % task_id)
            d = json.loads(urllib.request.urlopen(req, timeout=30).read().decode("utf-8"))
            data = d.get("data") or d
            if data.get("status") and data.get("status") != "running":
                return data
        except Exception:      # noqa: BLE001  结果还没落库，继续等
            pass
        time.sleep(3)
        waited += 3
    return {"status": "TIMEOUT"}


def call(msg, sid, wait=120):
    body = {"message": msg, "session_id": sid, "wait_secs": wait}
    req = urllib.request.Request(BASE + "/api/ai/intent",
                                 data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    for attempt in range(3):
        try:
            d = json.loads(urllib.request.urlopen(req, timeout=wait + 30).read().decode("utf-8"))
            data = d.get("data") or d
            if data.get("status") == "running" and data.get("task_id"):
                return poll(data["task_id"])
            return data
        except Exception as exc:      # noqa: BLE001  隔离实例偶尔慢，重试两次再说
            if attempt == 2:
                return {"status": "ERROR", "reply": str(exc)[:120]}
            time.sleep(4)


def show(tag, d):
    cfg = d.get("config") or {}
    print("  %-12s status=%-15s sid=%s focus=%s" % (
        tag, d.get("status"), d.get("session_id"), cfg.get("focus_events")))
    print("     文案：", str(d.get("reply") or "")[:120])
    print("     候选：", [o.get("label") if isinstance(o, dict) else o
                      for o in ((d.get("clarify") or {}).get("options") or [])][:4])


def main():
    print("目标", BASE)
    for ans, tag in (("可以", "答是"), ("不用", "答否")):
        sid = "tb-" + tag
        print("\n=== %s：先设一条，再说「换个话题」，再答「%s」" % (tag, ans))
        show("第1句", call("门口有人出现就提醒我", sid))
        asked = call("换个话题吧", sid)
        show("换轮问", asked)
        show("答完", call(ans, sid))
        after = call("还有仓库那里也看一下", sid)
        show("再下一句", after)
    print("\n=== 没答这一问、直接说新需求")
    sid = "tb-new"
    call("门口有人出现就提醒我", sid)
    show("换轮问", call("换个话题", sid))
    show("说了新规则", call("车库门被打开就提醒我", sid))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
