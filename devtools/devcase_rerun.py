# -*- coding: utf-8 -*-
"""把《AI值守-测试用例.xlsx · DEV测试记录》那批例子在**当前这台、当前这版代码**上重跑一遍。

产出一张能直接给人评的表，六列他要的：输入文本 / 输出标签 / 推荐标签 / note / 期望结果 / 是否一样。
列的摆法按他定过的规矩：**事实列只放机器读数，判定列只放"一样/不一样"**，理由单独一列（不混进判定里）。

三条口径（都是踩过坑写死的）：
- **只打隔离实例**（默认 :8013），不打共享库那个 :8000 —— 12-11 实测同一句在 :8000 第一次没吃到新
  判据、重发才对，因为任务被另一台旧代码领走了（见记忆 [[agentscope-test-invocation-facts]]）。
- **并发 2、`wait_secs:120`，`running` 单独归一类再复跑** —— 12-10 那次 4 并发把 7 条压成 running，
  单跑全部正常，虚报成"不达期望"。
- **判档只看三档业务期望**（能 / 不能 / 有条件能），判档规则本身写在 `judge()` 一处，改规则要报数说明。

两类脏数据在**抓取那一层**修（12-13 起，别再在出表那层点名）：
- 宏视把“这一条要测什么”写进「输入“…”」那格的（约 300 字…、中英文混输…）→ `PSEUDO_RE` 认形状，
  该行 `是否一样=剔除`、**不接口**，不进一致率的分母；
- 期望列写在我方改口径之前的（人离开画面 / 车辆离开）→ `EXPECT_FIX` 只改判档，宏视原文原样留着。
  离线重算老批次走 `devtools/rerun_clean.py`，读的是这同一份尺子与同一张更正表。

跑法（项目根，先起隔离实例）：
    PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe -u devtools/devcase_rerun.py > logs/_rerun.out 2>&1
"""
import argparse
import concurrent.futures
import csv
import io
import json
import os
import re
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
XLSX = os.path.join(ROOT, "deliverables", "AI值守-测试用例.xlsx")
TAB = "DEV测试记录"
COL_CASE, COL_SAID, COL_EXPECT = 0, 7, 9
RE_VERD = re.compile(r"期望判定：([^|]+?)\s*(?:\||$)")
RE_SAID = re.compile(r"输入「(.+?)」")

# ---------------------------------------------------------------------------
# 两类脏数据（都在**抓取那一层**修，不改宏视的原表、也不在出表那层打补丁）
# ---------------------------------------------------------------------------
#: 宏视有几句在「输入“…”」那一格里写的不是客户会打的话，而是**这一条要测什么**：
#: 「约 300 字的一长段描述（含多个事件）」「中英文混输的提醒设置」。照字面发过去，测的是
#: “系统对这句说明文字怎么答”，跟那一行标的维度（长文本 / 混输）没关系 —— 这一行既不该算
#: 一致也不该算不一致，所以抓句子时就认这个形状、直接剔掉（连模型都不调用）。
#: 回扫（12-13）：源表 DEV测试记录 253 句只命中 4 句，另外 249 句没被碰到 —— 真·无效输入
#: 那一族（「1234567890」「？？？/。。。」「有人经过mk」「yǒu rén jīng guò」）都留着，
#: 因为那些形状客户真会打出来，测的就是这个。命中第 4 句（N-044「（空输入：空字符串 / 纯空格）」
#: 与 S-062「用丹麦语等未适配语种设置规则」）不是额外扩大：它们和被点名的那两句是同一个缺陷
#: —— 格子里写的是维度说明、发出去的是字面串，那一维没被跑过。
PSEUDO_RE = re.compile(r"约\s*\d+\s*字|混输|未适配语|(?:含多个|空输入|纯空格|多个事件)")
EXCLUDED = "剔除"          # `是否一样` 的第三种取值：不进一致率分子也不进分母
FIX_PREFIX = "【12-08 口径更正】"

#: 期望列过期（写在**我方**改口径之前）的用例。12-08 把「人员离开 / 车辆离开」定成八个标准
#: 事件之一（单帧判得了，见 `app/common/alarm_core.py` 的 SUPPORTED_EVENTS 与 `_CHANGE_RE`
#: 上面那段注释：「走进 / 走出」等于清单里的标准事件，不在“要前后两帧”那一刀里），
#: 宏视那两格「期望判定：不能」要按现行口径改成「能」。
#: **只改判档，宏视原话一字不动**：`期望结果` 保留原文、只在前面挂一行改的理由。
#: 这一份是唯一的出处 —— `rerun_clean.py`（离线重算已有批次）和这里（新跑一批）共用。
EXPECT_FIX = {
    "TC-CORP-N-025": {"verdict": "能",
                      "why": "「人离开画面」按 12-08 现行口径属八个标准事件（人员离开），单帧判得了"},
    "TC-CORP-N-068": {"verdict": "能",
                      "why": "「车辆离开」按 12-08 现行口径属八个标准事件（车辆离开），单帧判得了"},
}


def pseudo_ruler(said):
    """这句是不是「格子写的是维度说明、不是客户句子」。命中就返回那把尺子，否则空串。"""
    m = PSEUDO_RE.search(str(said or ""))
    return m.group(0) if m else ""


def load_items(limit=0):
    import openpyxl

    wb = openpyxl.load_workbook(XLSX, data_only=True, read_only=True)
    ws = wb[TAB]
    rows = [[("" if c is None else str(c).replace("\n", " ").strip()) for c in r]
            for r in ws.iter_rows(values_only=True)]
    wb.close()
    items, seen = [], set()
    for r in rows[2:]:
        expect = r[COL_EXPECT] if len(r) > COL_EXPECT else ""
        m = RE_VERD.search(expect)
        s = RE_SAID.search(str(r[COL_SAID] or ""))
        if not m or not s:
            continue
        verdict, said = m.group(1).strip(), s.group(1)
        if verdict not in ("能", "不能", "有条件能") or said in seen or len(said) > 40:
            continue
        seen.add(said)
        case = str(r[COL_CASE])
        fix = EXPECT_FIX.get(case)
        if fix:
            verdict = fix["verdict"]
            expect = "%s 原期望判定「%s」：%s；下面保留宏视原文 ｜ %s" % (
                FIX_PREFIX, m.group(1).strip(), fix["why"], expect)
        items.append({"case": case, "verdict": verdict, "said": said, "expect": expect,
                      "pseudo": pseudo_ruler(said)})
        if limit and len(items) >= limit:
            break
    return items


def labels_of(cfg, key):
    """回包里的写法：可能是字符串，也可能是 `{label, regions, count}` 那种两层写法。"""
    out = []
    for one in (cfg.get(key) or []):
        if isinstance(one, dict):
            lab = str(one.get("label") or "")
            cnt = one.get("count") or {}
            if cnt.get("need"):
                lab += "（%s%s个）" % (cnt.get("mode", "至少"), cnt.get("need"))
            out.append(lab)
        else:
            out.append(str(one))
    return [x for x in out if x]


def options_of(d, where):
    """一屏能点的写法分两处：``alternatives`` 是「做不到时给的那排出路」，
    ``clarify`` 是「这一问的候选」（时段那一问的"全天"也算候选，不是推荐写法）。
    两列分开摆，别混成一个"推荐标签" —— 那是把两件事说成一件事。"""
    got = []
    for one in ((d.get(where) or {}).get("options") or []):
        lab = str(one.get("label") if isinstance(one, dict) else one).strip()
        if lab and lab not in got:
            got.append(lab)
    return got


def display_options_of(d, where):
    """屏上**真渲染**的按钮文案：按接口文档那句规矩「读 xxx_display，取不到就用 xxx」——
    中文屏的 options_display 是空数组，屏上看到的就是 options 那些中文字本身。
    取法与 options_of 同形（同样的 label/字符串两种形状、同样去重），不另发明字段。"""
    got = []
    for one in ((d.get(where) or {}).get("options_display")
                or (d.get(where) or {}).get("options") or []):
        lab = str(one.get("label") if isinstance(one, dict) else one).strip()
        if lab and lab not in got:
            got.append(lab)
    return got


def judge(verdict, d):
    """返回 ("一样"/"不一样", 原因)。判定只看业务档位，不看措辞。"""
    st = d.get("status")
    cfg = d.get("config") or {}
    text = " ".join(str(d.get(k) or "") for k in ("reply", "note")) + \
        str((d.get("clarify") or {}).get("question") or "")
    way = bool(options_of(d, "alternatives")) or bool(options_of(d, "clarify")) or \
        bool(cfg.get("approximate"))
    if st == "running":
        return "待复跑", "这一句在 120 秒内没跑完（并发压的，单跑复核）"
    if st == "ERROR":
        return "不一样", "调用失败：" + str(d.get("reply") or "")[:60]
    if verdict == "不能":
        # 12-12 改：这一条原来读的是**屏上字面**（「没有存任何配置」那几句），改一版文案它就
        # 整批认不出来（9 行平白翻成"不一样"）。判据换成事实：这一轮有没有落出任何规则。
        _nothing = not (cfg.get("focus_events") or cfg.get("mute_events")
                        or cfg.get("mute_abstract"))
        if _nothing and st in ("clarify", "unsupported"):
            return "一样", "没落规则，只回答或引导"
        if st == "unsupported":
            return "一样", "拒了" + ("，且给了能点的出路" if way else "，但没给出路")
        if st in ("clarify", "pending_confirm") and cfg.get("approximate"):
            return "一样", "转写进确认屏（留痕在）"
        if st in ("clarify", "pending_confirm"):
            return "不一样", "当成能设直接走了，没留痕也没说做不到"
        return "不一样", "状态=" + str(st)
    if verdict == "有条件能":
        if cfg.get("approximate") or st == "clarify":
            return "一样", "有留痕/有追问"
        if st in ("pending_confirm", "saved"):
            return "不一样", "直接存下，没留痕没追问"
        return "一样" if st == "unsupported" else "不一样", "状态=" + str(st)
    if st == "unsupported":
        return "不一样", "这句期望「能」，被拒了"
    return "一样", "状态=" + str(st)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8013")
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--out", default=os.path.join(ROOT, "logs", "devcase_rerun.csv"))
    ap.add_argument("--only-cases", default="",
                    help="只跑这些用例号（逗号分隔或一个文件，一行一个）—— 补跑用，不重跑全表")
    ap.add_argument("--merge-into", default="",
                    help="把本次读数合并进这张已有 csv（按用例号替换对应行，其余行不动）")
    args = ap.parse_args()
    if not os.path.exists(XLSX):
        print("找不到用例表：%s" % XLSX)
        return 1
    items = load_items(args.limit)
    if args.only_cases:
        raw = (io.open(args.only_cases, encoding="utf-8").read() if os.path.exists(args.only_cases)
               else args.only_cases)
        want = {x.strip() for x in re.split(r"[,\s]+", raw) if x.strip()}
        items = [x for x in items if x["case"] in want]
    print("[重跑] 待测 %d 句（其中说明文字 %d 句不接口）· 接口 %s · 并发 %d" % (
        len(items), sum(1 for x in items if x.get("pseudo")), args.base, args.workers), flush=True)
    url = args.base.rstrip("/") + "/api/ai/intent"

    def one(item):
        if item.get("pseudo"):     # 说明文字那一格不打接口：跑了也只是「对这句说明怎么答」
            print("  %-10s %s → %s（命中「%s」）" % (item["case"], item["said"][:16], EXCLUDED,
                                                  item["pseudo"]), flush=True)
            return {"用例": item["case"], "输入文本": item["said"],
                    "输出标签": "", "推荐标签": "", "屏上候选": "", "屏上原句": "", "确认句": "",
                    "屏上追问": "", "note": "",
                    "期望结果": item["expect"][:700], "期望判定": item["verdict"],
                    "业务状态": "（未跑）", "是否一样": EXCLUDED,
                    "判定依据": "抓的是宏视那一格里的测试维度说明（命中「%s」），不是客户会打的句子"
                              % item["pseudo"]}
        body = {"message": item["said"], "session_id": "rerun-" + str(item["case"] or abs(hash(item["said"])) % 100000,
                                           ).replace(" ", ""), "wait_secs": 120}
        req = urllib.request.Request(url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                     headers={"Content-Type": "application/json"})
        try:
            raw = json.loads(urllib.request.urlopen(req, timeout=200).read().decode("utf-8"))
            d = raw.get("data") or raw
        except Exception as exc:      # noqa: BLE001
            d = {"status": "ERROR", "reply": str(exc)[:120]}
        cfg = d.get("config") or {}
        same, why = judge(item["verdict"], d)
        # 追问那一问的正文在 `clarify.question`：那句「先在画面上圈一块」是引导动作，
        # 不存这一格，量 C（教了设准的动作）会把屏上真说了的话当成没说。
        # 同一轮屏上还出现过的引导句/按钮文案也收进这一格：确认屏的复述 `confirm_text`、
        # 出路那颗按钮 `alternatives.options_display`、这一问的候选 `clarify.options_display`
        # （中文屏 display 格为空，回退读 options，屏上显示的就是它）——S-065 那句
        # 「把'靠近'改成'进入'或'离开'」就散在这几格里，只认 note 会把它误判成缺 C。
        follow_ups = [str((d.get("clarify") or {}).get("question") or "").strip(),
                      str(d.get("confirm_text") or "").strip()]
        follow_ups += display_options_of(d, "alternatives") + display_options_of(d, "clarify")
        uniq_follow = [x for i, x in enumerate(follow_ups) if x and x not in follow_ups[:i]]
        got = {"用例": item["case"], "输入文本": item["said"],
               "输出标签": "、".join(labels_of(cfg, "focus_events") +
                                        ["（勿扰）" + x for x in labels_of(cfg, "mute_events")]),
               "推荐标签": "、".join(options_of(d, "alternatives")),
               "屏上候选": "、".join(options_of(d, "clarify")),
               # 屏上的文字分三格，上一版只存了 note —— 结果「做不到」那类整句在 reply 里没被抓到，
               # 拿空串去比甲方话术，103 句被错算成"我们没说"。三格都存下来。
               "屏上原句": str(d.get("reply") or ""),
               "确认句": str(d.get("confirm_text") or ""),
               "屏上追问": "、".join(uniq_follow),
               "note": str(d.get("note") or ""),
               "期望结果": item["expect"][:700], "期望判定": item["verdict"],
               "业务状态": str(d.get("status") or ""),
               "是否一样": same, "判定依据": why}
        print("  %-10s %s → %s（%s）" % (item["case"], item["said"][:16], same, why), flush=True)
        return got

    out = []
    t0 = time.time()
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        for row in pool.map(one, items):
            out.append(row)

    # 上一版只截 300 字，宏视那格的「话术要点」常常在后面，量话术就抓不到
    fields = ["用例", "输入文本", "输出标签", "推荐标签", "屏上候选", "屏上原句", "确认句",
              "屏上追问", "note", "期望结果", "期望判定", "业务状态", "是否一样", "判定依据"]
    merged = {r["用例"]: r for r in out}
    if args.merge_into and os.path.exists(args.merge_into):
        keep = list(csv.DictReader(io.open(args.merge_into, encoding="utf-8-sig")))
        # 老行缺的新列留空，但按用例号替换成这次重跑的读数
        for old in keep:
            if old["用例"] not in merged:
                merged[old["用例"]] = {k: old.get(k, "") for k in fields}
        print("[合并] 已有 %d 行 · 本次更新 %d 行" % (len(keep), len(out)))
    with io.open(args.out, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for row in merged.values():
            w.writerow({k: row.get(k, "") for k in fields})
    same = sum(1 for r in out if r["是否一样"] == "一样")
    redo = [r["用例"] for r in out if r["是否一样"] == "待复跑"]
    drop = [r["用例"] for r in out if r["是否一样"] == EXCLUDED]
    real = [r for r in out if r["是否一样"] != EXCLUDED]
    print("\n[重跑] 抓到 %d 行 ｜ 剔除说明文字 %d 行（%s）｜ 有效 %d 句 ｜ 一样 %d ｜ 不一样 %d ｜ 待复跑 %d %s ｜ %.0f 秒" % (
        len(out), len(drop), "、".join(drop), len(real), same,
        sum(1 for r in real if r["是否一样"] == "不一样"), len(redo),
        "、".join(map(str, redo[:8])), time.time() - t0))
    print("[重跑] 表已写出：%s" % args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
