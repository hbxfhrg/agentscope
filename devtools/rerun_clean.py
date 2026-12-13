# -*- coding: utf-8 -*-
"""把已经跑完的一批重读表**离线**洗一遍：剔掉说明文字行、按现行口径更正过期期望，再重算读数。

为什么要离线洗：那 224 行的屏上读数是 12-12 一次跑批出来的（同一枚代码），重跑要烧机时也不该
重跑。这一脚本只做两件事，都不接口、不调模型：
1. 用 `devcase_rerun.PSEUDO_RE` 认「格子里写的是测试维度说明」那一族 → `是否一样=剔除`；
2. 用 `devcase_rerun.EXPECT_FIX` 改期望判档，改完拿**同一个** `devcase_rerun.judge()` 重算
   `是否一样`（判据不在这里抄第二份）。

跑法（项目根）：
    .venv/Scripts/python.exe devtools/rerun_clean.py \
        --src logs/devcase_rerun_1212.csv --out logs/devcase_rerun_1213.csv
"""
import argparse
import csv
import io
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from devcase_rerun import EXCLUDED, EXPECT_FIX, FIX_PREFIX, judge, pseudo_ruler  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
#: 被点名要剔的两行（宏视写的说明文字）；尺子另外命中的两行是同一个缺陷，见 `PSEUDO_RE` 那段回扫记录
NAMED = {"TC-CORP-S-053", "TC-CORP-S-081"}


def rejudge(row, verdict):
    """只拿表里存着的重读结果重算判档。

    更正后的档位若不是「能」，`judge()` 要读 `config.approximate` 这类**没落进 CSV** 的字段，
    离线重算就会静默判错 —— 当场报错，不猜。
    """
    st = row.get("业务状态") or ""
    if verdict != "能":
        raise SystemExit("用例 %s 的更正档位是「%s」，而表里没存 config.approximate，离线重算判不了"
                         "这一档（要么把这列补进表，要么单句重跑）" % (row["用例"], verdict))
    if st in ("", "（未跑）"):
        raise SystemExit("用例 %s 没有业务状态读数，无法重算判档" % row["用例"])
    return judge(verdict, {"status": st, "config": {}})


def clean(rows, only=None):
    """洗一份副本出来，返回 (新行, 剔除名单, 更正名单)。原始批次文件不动。

    `only` 给一组用例号时只按它剔行（用来量「只剔被点名那 2 行」这个对照口径），
    期望列更正照做 —— 更正与分母是两件事，别搅在一起。
    """
    out, dropped, fixed = [], [], []
    for src in rows:
        r = dict(src)
        ruler = pseudo_ruler(r.get("输入文本"))
        fix = EXPECT_FIX.get(str(r.get("用例")))
        if ruler and (only is None or r["用例"] in only):
            r["是否一样"] = EXCLUDED
            r["判定依据"] = "%s｜剔除：抓的是宏视那一格里的测试维度说明（命中「%s」），不是客户" \
                          "会打的句子，不进一致率" % (r.get("判定依据", ""), ruler)
            dropped.append(r["用例"])
        elif fix and r.get("期望判定") != fix["verdict"]:
            same, why = rejudge(r, fix["verdict"])
            if fix["why"] not in (r.get("期望结果") or ""):
                r["期望结果"] = "%s 原期望判定「%s」：%s；下面保留宏视原文 ｜ %s" % (
                    FIX_PREFIX, r.get("期望判定"), fix["why"], r.get("期望结果", ""))
            r["期望判定"] = fix["verdict"]
            r["是否一样"], r["判定依据"] = same, "%s（期望列按 12-08 口径更正后重算）" % why
            fixed.append(r["用例"])
        out.append(r)
    return out, dropped, fixed


def stat(rows, label):
    """报数：整体 + 按期望档位的不一致名单（名单比百分比有用）。"""
    pool = [r for r in rows if r["是否一样"] != EXCLUDED]
    same = sum(1 for r in pool if r["是否一样"] == "一样")
    diff = [r["用例"] for r in pool if r["是否一样"] != "一样"]
    print("%-24s 行 %3d ｜ 一致 %3d ｜ 不一致 %2d ｜ 一致率 %.1f%%"
          % (label, len(pool), same, len(diff), 100.0 * same / len(pool)))
    for verd in ("能", "不能", "有条件能"):
        sub = [r for r in pool if r["期望判定"] == verd]
        hit = sum(1 for r in sub if r["是否一样"] == "一样")
        print("      %-6s %3d / %3d 一致 ｜ 不一致：%s"
              % (verd, hit, len(sub), "、".join(r["用例"] for r in sub if r["是否一样"] != "一样") or "无"))
    return {"行": len(pool), "一致": same, "diff": diff, "率": round(100.0 * same / len(pool), 1)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default=os.path.join(ROOT, "logs", "devcase_rerun_1212.csv"))
    ap.add_argument("--out", default=os.path.join(ROOT, "logs", "devcase_rerun_1213.csv"))
    args = ap.parse_args()

    raw = list(csv.DictReader(io.open(args.src, encoding="utf-8-sig")))
    if not raw:
        print("没读到行：", args.src)
        return 1
    print("[洗表] 读入 %s ｜ %d 行" % (os.path.basename(args.src), len(raw)))
    diff_before = stat(raw, "修正前（原样）")

    rows, dropped, fixed = clean(raw)
    print("\n[洗表] 剔除说明文字 %d 行：%s（被点名的 %d 行：%s）"
          % (len(dropped), "、".join(dropped), len(NAMED & set(dropped)), "、".join(sorted(NAMED))))
    print("[洗表] 期望列更正 %d 行：%s" % (len(fixed), "、".join(fixed)))
    print()
    named_rows, named_drop, _ = clean(raw, only=NAMED)
    diff_named = stat(named_rows, "修正后·只剔点名 2 行")
    diff_after = stat(rows, "修正后·尺子命中全剔")

    with io.open(args.out, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(raw[0].keys()))
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in w.fieldnames})
    # 前后读数一起落到同名 json：出表脚本（make_rerun_xlsx）要摆这行对照，
    # 让它去数原表就等于把判据抄第二份 —— 抄一次飘一次。
    stat_path = os.path.splitext(args.out)[0] + "_stat.json"
    with io.open(stat_path, "w", encoding="utf-8") as f:
        json.dump({"src": os.path.basename(args.src), "out": os.path.basename(args.out),
                   "抓到行数": len(raw), "剔除": dropped, "点名的剔除": sorted(NAMED & set(dropped)),
                   "期望更正": fixed,
                   "修正前": {k: v for k, v in diff_before.items()},
                   "修正后": {k: v for k, v in diff_after.items()},
                   "只剔点名2行": {k: v for k, v in diff_named.items()}},
                  f, ensure_ascii=False, indent=1)
    print("\n[洗表] 表已写出：%s ｜ %d 行（原始批次文件未改）" % (args.out, len(rows)))
    print("[洗表] 读数已落：%s" % stat_path)
    print("[洗表] 不一致名单：消掉 %s ｜ 新增 %s"
          % ("、".join(sorted(set(diff_before["diff"]) - set(diff_after["diff"]))) or "无",
             "、".join(sorted(set(diff_after["diff"]) - set(diff_before["diff"]))) or "无"))
    print("[洗表] 两种分母（只剔点名 2 行 / 尺子命中全剔）读数：一致率 %.1f%% vs %.1f%% ｜ "
          "不一致名单差：%s" % (diff_named["率"], diff_after["率"],
                              "、".join(sorted(set(diff_named["diff"]) ^ set(diff_after["diff"]))) or "无"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
