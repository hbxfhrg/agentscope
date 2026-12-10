# -*- coding: utf-8 -*-
"""五格逐条确认（ALARM_SLOT_FLOW）端到端走查：一问一屏是否真的换格、进度对不对。

约定（都是今晚踩过才写死的）：
- 开关经**设置层写库**打开（服务进程环境读不到 shell 的 export），写完等一个缓存周期（TTL 5 秒）；
- 客户端 socket 超时 **大于** `LLM_TIMEOUT_SECS`（默认 120），否则慢模型会让脚本先超时、
  看起来像"流程不通"（12-11 那份 `_slot_e2e_run.out` 就是 120 撞 120）；
- 回包 `status=running` 时按 `task_id` 轮询 `/api/ai/tasks/{id}/result` 拿结论；
- 跑完**把开关还原**（留空 = 撤掉覆盖），别把开发库留在开启状态。

跑法（项目根，服务已在 :8000）：
    .venv/Scripts/python.exe devtools/slot_e2e.py > logs/slot_e2e_1211.out 2>&1
"""
import json
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, "api")
BASE = "http://127.0.0.1:8000"
# 客户端等得比模型超时久一点，避免"超时"被误读成"流程坏了"
SOCK_TIMEOUT = 300


def post_intent(text, sid, key):
    body = {"message": text, "wait_secs": 120, "session_id": sid}
    hd = {"Content-Type": "application/json"}
    if key:
        hd["X-API-Key"] = key
    req = urllib.request.Request(BASE + "/api/ai/intent", data=json.dumps(body).encode("utf-8"),
                                 headers=hd, method="POST")
    return json.loads(urllib.request.urlopen(req, timeout=SOCK_TIMEOUT).read().decode("utf-8"))


def poll_result(task_id, key):
    for _ in range(40):
        hd = {"X-API-Key": key} if key else {}
        req = urllib.request.Request(BASE + "/api/ai/tasks/%s/result" % task_id, headers=hd)
        try:
            d = json.loads(urllib.request.urlopen(req, timeout=60).read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            time.sleep(3)
            continue
        data = (d or {}).get("data") or {}
        if data.get("status") and data.get("status") != "running":
            return data
        time.sleep(3)
    return {"status": "timeout"}


def resolve(d, key):
    """running 就轮询到终态，别的直接回。"""
    data = d.get("data") or {}
    if data.get("status") == "running" and data.get("task_id"):
        return poll_result(data["task_id"], key)
    return data


def main():
    import asyncio
    sys.path.insert(0, "app")
    from common import db_config, settings, task_db   # noqa: E402

    # 本机 .env 没配 API_KEY（本地是放行模式）：没钥匙就不带那个头，别因此不跑
    key = settings.raw_value("API_KEY")[0] or ""

    async def turn(v):
        await task_db.init_db()
        await settings.set_many({"ALARM_SLOT_FLOW": v})
        return settings.get_bool("ALARM_SLOT_FLOW")

    on = asyncio.run(turn("1"))
    print("[e2e] 开关写入 =", on, "（等 20 秒过 5 秒缓存）")
    time.sleep(20)

    cases = [
        ("门口有人出现提醒我", "e2e-11-a"),
        ("周末有人出现，宠物不要提醒", "e2e-11-b"),
        ("晚上10点后门口有车出现通知我", "e2e-11-c"),
    ]
    try:
        for sent, sid in cases:
            print("\n== %s" % sent)
            d = resolve(post_intent(sent, sid, key), key)
            print("  第1问 slot=%s total=%s status=%s 候选=%s" % (
                d.get("slot"), d.get("slot_total"), d.get("status"),
                ((d.get("clarify") or {}).get("options") or [])[:3]))
            print("        note=%s" % str(d.get("note") or "")[:120])
            print("        note_slots=%s" % json.dumps(d.get("note_slots") or {},
                                                       ensure_ascii=False)[:120])
            for turn_no in range(2, 7):
                opts = ((d.get("clarify") or {}).get("options") or [])
                pick = next((o for o in opts if o not in ("先不设，我就问问",)), None)
                if d.get("status") != "clarify" or not pick:
                    break
                d = resolve(post_intent(pick, sid, key), key)
                print("  第%d问 slot=%s status=%s 候选=%s" % (
                    turn_no, d.get("slot"), d.get("status"),
                    ((d.get("clarify") or {}).get("options") or [])[:3]))
                print("        note=%s" % str(d.get("note") or "")[:120])
                print("        note_slots=%s" % json.dumps(d.get("note_slots") or {},
                                                           ensure_ascii=False)[:120])
            print("  末屏复述 = %s" % str(d.get("confirm_text") or d.get("reply") or "")[:90])
    finally:
        off = asyncio.run(turn(""))
        print("\n[e2e] 开关已还原 =", off)
    return 0


if __name__ == "__main__":
    sys.exit(main())
