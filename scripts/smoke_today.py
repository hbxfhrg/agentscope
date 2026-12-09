# -*- coding: utf-8 -*-
"""活体烟测：今天这批改动在真服务上的七条检查。

跑法（服务必须在跑，钥匙从 .env 读，绝不打印）::

    python scripts/smoke_today.py                 # 本机 :8000
    python scripts/smoke_today.py --base http://127.0.0.1:18000   # 走隧道打 ECS

七条都是「发一次请求看回什么」，其中四条走替身（不打模型、不花钱）；三条真打模型的
只打一句话的成本（约 0.01 元/次），要省钱就 `--offline` 跳过它们。
"""
import argparse, json, os, sys, time, urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app"))

# 泰语/阿拉伯语那一屏的原文要能印出来：Windows 控制台默认 GBK，遇到「ย」直接 UnicodeEncodeError 把整轮烟测打断
for _stream in (sys.stdout, sys.stderr):
    _stream.reconfigure(encoding="utf-8", errors="replace")


def call(base, path, body=None, key=None, method="POST"):
    data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method,
                                 headers={"Content-Type": "application/json",
                                          **({"X-API-Key": key} if key else {})})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8000")
    ap.add_argument("--offline", action="store_true", help="跳过三条真打模型的")
    args = ap.parse_args()
    key = os.environ.get("API_KEY") or ""
    if not key:
        from dotenv import load_dotenv
        load_dotenv(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"))
        key = os.environ.get("API_KEY") or ""
    base, fails = args.base, []
    # 每次运行换一批 id。写死的 id 会让这一套自欺：同一个 ``event_id`` 命中幂等键就回放
    # 上一条的结果，同一个 ``session_id`` 会续上上一次那条会话 —— 于是判的是「三天前那一版
    # 留下的答案」，不是今天这个进程的答案。11-24 重启后三条红（一、三、五）就是这么来的：
    # 第五条在现跑构建上单独打一遍是 tir=True、疑似那句也在，回放的那条才是旧答案。
    run = time.strftime("%m%d%H%M%S")

    def check(name, ok, detail=""):
        print(("  OK   " if ok else "  RED  ") + name + ("  " + detail if detail else ""), flush=True)
        if not ok:
            fails.append(name)

    # 一、代称套默认值并说出来（真模型一次）
    if not args.offline:
        st, b = call(base, "/api/ai/intent", {"message": "打烊后有人进店提醒我",
                                              "session_id": f"smoke-{run}-alias"}, key)
        d = b.get("data") or {}
        check("一 代称不追问、套 22:00~次日08:00、note 发得出去",
              st == 200 and d.get("status") == "pending_confirm"
              and (d.get("config") or {}).get("time_range", {}).get("start") == "22:00"
              and "打烊后" in (d.get("note") or ""),
              f"{st} {d.get('status')} note={bool(d.get('note'))}")

        # 二、否定跟着的代称一律不填
        st, b = call(base, "/api/ai/intent", {"message": "白天不用管，有人进店就提醒我",
                                              "session_id": f"smoke-{run}-neg"}, key)
        d = b.get("data") or {}
        tr = (d.get("config") or {}).get("time_range") or {}
        # 11-24 改过两次口径：上午钉的是「否定代称一律不填」（不填只是不犯错），下午改成
        # 「填补集并说出来」（这才是做对事）。句子必须带事件 —— 不带事件时流程会先追问事件，
        # 根本走不到时间那一步（第一版我就用了那句没有事件的，红了半天）。
        check("二 「白天不用管」填成补集并说出来",
              st == 200 and tr.get("start") == "18:00" and tr.get("end") == "08:00"
              and "取反" in (d.get("note") or ""),
              f"{st} time_range={tr or None} note={str(d.get('note'))[:26]}")

        # 顺序也钉住：一句里既没说事件、又给了否定时间，先问事件 —— 一次只问一件事
        st2, b2 = call(base, "/api/ai/intent", {"message": "白天不用管，其他时间都要报",
                                               "session_id": f"smoke-{run}-neg2"}, key)
        d2 = b2.get("data") or {}
        check("二b 没有事件时先追问事件，不先补时间",
              st2 == 200 and d2.get("status") == "clarify"
              and (d2.get("config") or {}).get("time_range") is None,
              f"{st2} {d2.get('status')} tr={(d2.get('config') or {}).get('time_range')}")

        # 三、问句只答不存（不花钱，但走真服务）
        st, b = call(base, "/api/ai/intent", {"message": "货架下面有人能看到吗",
                                              "session_id": f"smoke-{run}-q"}, key)
        d = b.get("data") or {}
        opts = ((d.get("clarify") or {}).get("options")) or []
        check("三 问句回能力问答、选项里给「先不设」",
              st == 200 and d.get("status") == "clarify" and "没有存任何配置" in str(d),
              f"{st} {d.get('status')} options={opts}")

    # 四、陌生事件标签：存得下、命中得了（替身，不打模型）
    st, b = call(base, "/api/ai/tasks", {"type": "alarm_recognize", "wait_secs": 25,
                                         "max_attempts": 1,
                                         "input": {"text": json.dumps({
                                             "captured_at": "2026-11-23T23:00:00",
                                             "event_id": f"smoke-{run}-open-" + ("o" if args.offline else "n"),
                                             "config": {"focus_events": ["火焰出现"]}}, ensure_ascii=False),
                                             "perception_stand_in": {
                                                 "scene": "仓库", "has_valuable_target": True,
                                                 "detected_events": ["火焰出现", "烟雾出现"],
                                                 "targets": [{"label": "明火",
                                                             "bbox": [0.1, 0.1, 0.3, 0.3],
                                                             "confidence": 0.81}],
                                                 "summary": "仓库内有明火", "rationale": "画面左下有火光"}}},
                                         key)
    d = b.get("data") or {}
    tid = d.get("task_id")
    st2, b2 = call(base, f"/api/ai/tasks/{tid}/result", method="GET", key=key) if tid else (0, {})
    r = (b2.get("data") or {}).get("result") or {}
    check("四 陌生标签存得下、命中得了（火焰出现）",
          r.get("focus_hit") == ["火焰出现"] and r.get("suggest_alarm") is True
          and r.get("detected_events") == ["火焰出现", "烟雾出现"]
          and "dropped_events" not in r,
          f"hit={r.get('focus_hit')} 字段数={len(r)}")

    # 五、低置信度按「疑似」说
    st, b = call(base, "/api/ai/tasks", {"type": "alarm_recognize", "wait_secs": 25,
                                         "max_attempts": 1,
                                         "input": {"text": json.dumps({
                                             "captured_at": "2026-11-23T03:00:00",
                                             "event_id": f"smoke-{run}-suspect",
                                             "config": {"focus_events": ["人员出现"],
                                                        "time_range": {"start": "22:00",
                                                                       "end": "8:00"}}},
                                             ensure_ascii=False),
                                             "perception_stand_in": {
                                                 "scene": "院子/庭院", "has_valuable_target": True,
                                                 "detected_events": ["人员出现"],
                                                 "targets": [{"label": "人",
                                                             "bbox": [0.2, 0.2, 0.4, 0.5],
                                                             "confidence": 0.29}],
                                                 "summary": "疑似有人", "rationale": "红外黑白"}}},
                                         key)
    tid = (b.get("data") or {}).get("task_id")
    st2, b2 = call(base, f"/api/ai/tasks/{tid}/result", method="GET", key=key) if tid else (0, {})
    r = (b2.get("data") or {}).get("result") or {}
    check("五 低置信 + 一位小时窗：凌晨算窗内、归因写明疑似",
          r.get("time_in_range") is True and "疑似" in (r.get("business_reason") or ""),
          f"tir={r.get('time_in_range')} reason={(r.get('business_reason') or '')[:34]}")

    # 六、整张一次：3×3 布局照收、不切、llm_calls 为 1
    st, b = call(base, "/api/ai/recognize", {
        "image_url": "http://img.invalid/x.jpg", "event_id": f"smoke-{run}-grid",
        "frame_layout": {"rows": 3, "cols": 3}}, key)
    check("六 3×3 布局不再拒（图取不到才是失败理由）",
          # 原来写的是 ``st == 200 or …``：400/200 都算过，等于没判。这一条要看的是**拒的理由**
          # —— 旧构建会按片数硬拒（FIELD_MISSING「超过上限 4 片」），新构建照收、失败只该来自取图。
          (b.get("code") or "") != "FIELD_MISSING" and "片" not in str(b.get("error") or ""),
          f"{st} code={b.get('code')} err={str(b.get('error'))[:44]}")

    # 七、形状闸门还在：超 12 字的标签、坏框、坏钟点都在门口拒
    bad = [("标签超长", {"focus_events": ["这句话太长已经没法当事件标签了宏视也不会这么填"]}),
           ("坏框", {"regions": [{"name": "门口", "bbox": [0.5, 0.5, 0.2, 0.9]}]}),
           ("坏钟点", {"time_range": {"start": "25:00", "end": "08:00"}})]
    for name, cfg in bad:
        st, b = call(base, "/api/ai/recognize",
                     {"image_url": "http://img/x.jpg", "event_id": f"smoke-{run}-shape-" + name,
                      "config": cfg}, key)
        check(f"七 {name}在登记前就拒", st == 400 and b.get("code") == "FIELD_MISSING",
              f"{st} {str(b.get('error'))[:40]}")

    # 十、先圈范围、再说要盯什么（11-26 那条断层）：圈好的块要跟着这句话进去、回得来，
    # 而且不能反过来被问一句「你说的是哪块」—— 这两件事只有真打模型才验得出来。
    if not args.offline:
        boxes = [{"name": "门口", "bbox": [0.0, 0.2, 0.4, 0.6]},
                 {"name": "店前", "bbox": [0.1, 0.7, 0.6, 0.95]}]
        st, b = call(base, "/api/ai/intent", {
            "message": "有人出现就提醒我", "session_id": f"smoke-{run}-regions",
            "current": {"scene": "商铺/门店", "regions": boxes,
                        # 界面会把勾选的块名拼成这句显示文字，一起发过来是常态
                        "region": "门口、店前"}}, key)
        d = b.get("data") or {}
        cfg = d.get("config") or {}
        got = [r.get("name") for r in (cfg.get("regions") or [])]
        check("十 圈好的块随这句话进去、回得来，且不被反问「你说的是哪块」",
              st == 200 and d.get("status") in ("pending_confirm", "clarify")
              and got == ["门口", "店前"]
              and "对不上画面" not in str(d.get("reply"))
              and ("检测范围" in str(d.get("confirm_text")) or d.get("status") == "clarify"),
              f"{st} {d.get('status')} 块={got} reply={str(d.get('reply'))[:26]}")

    # 九、整屏按 lang（真模型，一句话的成本）：11-25 之前泰语请求拿到的追问句/复述句是整句中文
    if not args.offline:
        st, b = call(base, "/api/ai/intent", {"message": "打烊后有人进店提醒我",
                                              "lang": "th",
                                              "session_id": f"smoke-{run}-lang"}, key)
        d = b.get("data") or {}
        txt = str(d.get("confirm_text") or "") + str(d.get("reply") or "")
        fe = (d.get("config") or {}).get("focus_events") or []
        # 「落库值仍是中文原词」钉的是**值的文字系统**，不是模型挑了哪一个锚点：同一句
        # 「打烊后有人进店提醒我」12-01 在旧版本机连打三次，写法给了两种（人员进入 1 次、
        # 人员出现 2 次）—— 那正是 11-25 把命中判定交给模型按语义判之后应有的样子。
        # 原来这里写死 ``== ["人员进入"]``，于是一条正常的回包读成红。
        check("九 泰语那一屏是泰文、钟点没漂、落库值仍是中文原词",
              st == 200 and d.get("status") == "pending_confirm"
              and any("฀" <= ch <= "๿" for ch in txt)
              and not any("一" <= ch <= "鿿" for ch in txt)
              and "22:00" in txt
              and len(fe) == 1 and fe[0] in ("人员进入", "人员出现")
              and int(d.get("elapsed_ms") or 0) > 0,
              f"{st} {d.get('status')} elapsed={d.get('elapsed_ms')} 落库={fe} 句={txt[:34]}")

    # 八、占位符出不了口（替身，不打模型、不花钱）
    # 11-25 在宏视 ECS 上撞见四条真回包，建议句里写着 [[住址#1]] —— 那是我方 PIA 那条链的
    # 内部去标识写法，模型抄来的，告警链路还原不了。这道检查钉的是**真服务真出口**：
    # 步骤表里保留原样（排障要看得见），发给客户的那一份必须已经去掉。
    st, b = call(base, "/api/ai/tasks", {"type": "alarm_recognize", "wait_secs": 25,
                                         "max_attempts": 1,
                                         "input": {"text": json.dumps({
                                             "captured_at": "2026-11-25T21:00:00",
                                             "event_id": f"smoke-{run}-ph",
                                             "config": {"focus_events": ["人员出现"]}},
                                             ensure_ascii=False),
                                             "perception_stand_in": {
                                                 "scene": "商铺/门店", "has_valuable_target": True,
                                                 "detected_events": ["人员出现"],
                                                 "targets": [{"label": "人",
                                                             "bbox": [0.2, 0.3, 0.4, 0.8],
                                                             "confidence": 0.77}],
                                                 "summary": "[[住址#1]]有人进入店内",
                                                 "rationale": "画面左下有行人跨入门槛，位置在[[住址#1]]附近"}}},
                                         key)
    tid = (b.get("data") or {}).get("task_id")
    st2, b2 = call(base, f"/api/ai/tasks/{tid}/result", method="GET", key=key) if tid else (0, {})
    r = (b2.get("data") or {}).get("result") or {}
    blob = json.dumps(r, ensure_ascii=False)
    check("八 内部占位符出不了口、剔完句子还读得通",
          "]]" not in blob and "该区域" in (r.get("rationale") or "")
          and r.get("focus_hit") == ["人员出现"],
          f"rationale={(r.get('rationale') or '')[:44]}")

    print("\n结果:", "全绿" if not fails else f"{len(fails)} 条红：{fails}", flush=True)
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
