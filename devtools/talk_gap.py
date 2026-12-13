# -*- coding: utf-8 -*-
"""话术量尺：把屏上那句与宏视「话术要点」那一串比对，分三档。

为什么要单独成文件：刀三（把甲方原文做成示例表喂话术层）改完要好几次复算同一件事 ——
**A 档比例**。写一次性脚本就会每次判法悄悄漂一点，数就没法比。

三档判法（只比字符串，不猜意思；阈值改在这里，改了就重跑并报阈值）：
  A 近似复现 —— 与甲方某句的最高滑窗相似度 ≥ `SIM_NEAR`，或甲方那句里的**结论短语**
                （做不到 / 设置不了 / 单张画面看不出…）在我方整屏文字里也出现；
  B 方向对、说法不同 —— 我方整屏既有拒绝语又有出路语，或相似度 ≥ 0.30；
  C 差得远 —— 都不成立。

两条口径提醒（都栽过）：
- 屏上的文字**分三格**：`reply`（拒/说破那整句）、`confirm_text`（"你希望设置为…"）、`note`。
  只读 `note` 会把 103 句"做不到"的句子当成"我们没说"—— 12-11 就这么错过一次；
- 甲方那格是长文本，`话术要点：` 常在 300 字之后，截断读会漏。
"""
import collections
import csv
import difflib
import io
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from devcase_rerun import EXCLUDED  # noqa: E402  「剔除」那一档只有一份定义

SIM_NEAR = 0.45
SIM_FAINT = 0.30
RE_TALK = re.compile(r"话术要点：(.+)")
#: 甲方写结论时用的那些词（也是我们要对上的一类说法）
HEAD_WORDS = ("设置不了", "做不到", "实现不了", "不支持", "暂不", "量不出", "认不出", "判不了",
              "看不准", "看不出", "只按", "只能按", "没法", "识别不了", "没有标定", "不采集声音")
#: 出路/征询的说法。甲方每格几乎都以「可以吗？」收口，这一列单拎出来量
WAY_WORDS = ("建议", "可以改", "要不", "或者", "告诉我", "改成", "换成", "选一个", "直接说")
ASK_WORDS = ("可以吗", "要不要", "行不行", "可不可以", "如果您回复")


def sentences(blob):
    return [s for s in re.split(r"[。；;]", str(blob or "")) if len(s.strip()) >= 6]


def screen_text(row):
    return " ".join(x for x in (row.get("屏上原句") or "", row.get("确认句") or "",
                                row.get("note") or "") if x)


def talk_want(expect_cell):
    m = RE_TALK.search(str(expect_cell or ""))
    return m.group(1).strip() if m else ""


def grade(want, got):
    """返回 ``(档位, 最高相似度, 说明)``。

    梯子要自洽：A 与 B 用同一批词，只是严格度不同。上一版 A 只看"结论短语同族"（松）、
    B 还额外要求"有出路语"（紧），结果 A 虚高、C 虚低，两版数没法比。现在：
      A = 措辞接近（≥`SIM_NEAR`），**或** 结论语 + 征询/出路语都在（说的是甲方那种"做不到 + 建议…可以吗"两句式）；
      B = 方向对（结论语与出路语都有）但相似度不到，或只沾到 0.30 的影子；
      C = 其余（典型是只复述配置、既没说为什么也懒得给替代）。
    """
    if not want:
        return "无", 0.0, "甲方那格没写话术要点"
    best = max((difflib.SequenceMatcher(None, a, b).ratio()
                for a in sentences(want) for b in sentences(got)), default=0.0)
    head_want = [w for w in HEAD_WORDS if w in want]
    head_got = [w for w in HEAD_WORDS if w in got]
    way_got = [w for w in WAY_WORDS + ASK_WORDS if w in got]
    if best >= SIM_NEAR:
        return "A", best, "措辞接近（相似度 %.2f）" % best
    if head_got and way_got:
        return "A", best, "两句式对上了（结论「%s」+ 出路「%s」）" % (head_got[0], way_got[0])
    if best >= SIM_FAINT:
        return "B", best, "方向对、说法不同（最高相似度 %.2f）" % best
    if head_got or way_got or any(w in got for w in WAY_WORDS):
        return "B", best, "只沾到一半（结论或出路缺一半，相似度 %.2f）" % best
    return "C", best, "没接上甲方那句（最高相似度 %.2f）" % best


def measure(rows):
    """对一整批读数打分，返回 (逐行结果, 汇总)。"""
    out, counts = [], collections.Counter()
    for r in rows:
        want, got = talk_want(r.get("期望结果")), screen_text(r)
        k, sim, why = grade(want, got)
        counts[k] += 1
        out.append({**r, "话术档位": k, "话术相似度": round(sim, 2), "话术判据": why})
    compared = sum(v for k, v in counts.items() if k != "无")
    return out, {"各档": dict(counts), "可比行": compared,
                 "A档比例": (round(100.0 * counts["A"] / compared, 1) if compared else 0.0)}


def extras(rows):
    """另外几个客观数：甲方要征询而我们没问、把排期端上屏、堆叠过长。"""
    want_ask = [r for r in rows if re.search(r"可以吗|如果您回复", str(r.get("期望结果") or ""))]
    got_ask = [r for r in rows if any(w in screen_text(r) for w in ASK_WORDS)]
    both = [r for r in rows if r in want_ask and r in got_ask]
    sched = [r for r in rows if re.search(r"得等我们|还没做|等我们加上", screen_text(r))]
    long_ones = [r for r in rows if len(screen_text(r)) > 200]
    posture = [r for r in rows if "姿态和位置" in (r.get("note") or "")
               and not re.search(r"人|员|孩子|小孩|老人|童|妇|翁", str(r.get("输入文本") or ""))]
    return {"甲方要征询": len(want_ask), "我方有征询": len(got_ask), "两边都有": len(both),
            "甲方要问而我们没问": len(want_ask) - len(both),
            "排期上屏": len(sched), "整屏超200字": len(long_ones), "那句挂到不含人的句子": len(posture)}


def main(argv):
    src = argv[1] if len(argv) > 1 else "logs/devcase_rerun_1211.csv"
    rows = list(csv.DictReader(io.open(src, encoding="utf-8-sig")))
    # 「剔除」那几行（宏视写在 输入「…」 里的说明文字）不进分母 —— 命令行和出表要同一批句，
    # 否则同一个数在两个地方对不上
    kept = [r for r in rows if r.get("是否一样") != EXCLUDED]
    _, agg = measure(kept)
    print("话术量尺（阈值 A≥%.2f / B≥%.2f）· %d 句（另有 %d 行剔在统计外）" % (
        SIM_NEAR, SIM_FAINT, len(kept), len(rows) - len(kept)))
    print("  各档 %s ｜ 可比 %d ｜ A 档比例 %.1f%%" % (
        agg["各档"], agg["可比行"], agg["A档比例"]))
    print("  附加读数 %s" % extras(kept))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
