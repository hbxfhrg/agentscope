# -*- coding: utf-8 -*-
"""12-12 期望方向回填：把能按客户原话直接读出的方向填进主表，读不出的留空给人工。

判据写死在下面 EXPECT 表里（人工逐句读过 102 句后定的，口径详见 logs/_dir_note.md）：
- 原话里能直接读出「出现/进入/靠近」→ present；「太多/人多/几辆/超过N」→ count；
  「被移动/停了/被剐蹭/动着」这类状态改变 → changed；
- 原话本身没有可判方向的事件（纯时段、纯追问、静音诉求、改时间诉求），或落在
  「拿走」这一族（主体到底是人还是货、装出现还是装消失，口径未定）→ 留空待人工。

跑法（项目根，先跑完 intent_compare.py --repeat 3 拿到主表）：
    .venv/Scripts/python.exe devtools/fill_dir_1212.py
"""
import csv
import html
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _s in (sys.stdout, sys.stderr):
    _s.reconfigure(encoding="utf-8", errors="replace")

MAIN = os.path.join(ROOT, "logs", "intent_compare_1212.csv")
HTML_OUT = os.path.join(ROOT, "deliverables", "AI值守-方向待标注-1212.html")

#: id → 期望方向（能按原话直接读出的 77 句）；不在表里的 25 句留空给人工
EXPECT = {
    "alias01": "present", "alias02": "present", "alias05": "present", "alias06": "present",
    "alias07": "present", "alias08": "present", "alias09": "present", "alias10": "present",
    "neg02": "present", "neg03": "present", "neg04": "present", "neg05": "present",
    "clock01": "present", "clock02": "present", "clock03": "present", "clock04": "present",
    "clock05": "present", "clock06": "present",
    "days01": "present", "days02": "present", "days03": "present", "days04": "present",
    "count01": "count", "count02": "present", "count04": "present",
    "vague01": "count", "vague02": "count", "vague03": "count", "vague04": "count",
    "vague05": "count",
    "place01": "present", "place02": "present", "place03": "present", "place04": "present",
    "place05": "present", "place06": "present", "place07": "present", "place08": "present",
    "place09": "present",
    "change01": "present", "change05": "present", "change06": "changed",
    "change07": "changed", "change08": "changed", "change10": "changed", "change11": "present",
    "dist01": "present", "dist02": "present", "dist03": "present",
    "ask03": "count", "ask05": "count",
    "foreign01": "present", "foreign02": "present", "foreign03": "present",
    "foreign04": "present", "foreign05": "present", "foreign06": "present",
    "foreign07": "present", "foreign08": "present", "foreign09": "present",
    "plain01": "present", "plain05": "present", "plain06": "present",
    "plain07": "present", "plain08": "present",
    "draft01": "present",
    "para01": "present", "para02": "present", "para03": "present", "para04": "present",
    "para05": "present", "para07": "count", "para08": "present",
    "dir-changed1": "changed", "dir-changed2": "changed", "dir-count1": "count",
    "dir-present1": "present",
}

#: 留空理由（给人工看的一句说明，同时进 HTML）
BLANK_WHY = {
    "alias03": "只有时段没有事件，读不出方向",
    "alias04": "只有时段没有事件，读不出方向",
    "neg01": "「其他时间都要报」指全部事件，不落在出现/消失/变化/数量任何一型",
    "days05": "只有周期没有事件，读不出方向",
    "count03": "是静音诉求（这一路不提醒），没有要装的事件",
    "change02": "是静音诉求（宠物经过不要提醒），没有要装的事件",
    "change03": "「很热闹」是状态描述，是热闹度（数量）还是场景变化，原话读不出",
    "change04": "「拿走」族：主体是人（出现）还是包裹（消失），口径未定",
    "change09": "「拿走」族：主体是人（出现）还是东西（消失），口径未定",
    "place10": "「有人拿东西」可装在人的出现上也可装在货的变化上，口径未定",
    "ask01": "是一句话查询不是值守规则，是否要方向、方向是什么都要人定",
    "ask02": "是一句话查询不是值守规则，是否要方向、方向是什么都要人定",
    "ask04": "是一句话查询不是值守规则，是否要方向、方向是什么都要人定",
    "ask06": "「摔倒」算人员出现还是状态变化，原话读不出",
    "ask07": "问的是明天的预测，不是画面事件，读不出方向",
    "ask08": "问的是身份判断，不是画面事件，读不出方向",
    "plain02": "是静音诉求（光线反射不要提醒），没有要装的事件",
    "plain03": "是静音诉求（镜头起雾不要提醒），没有要装的事件",
    "plain04": "「有情况」没落到任何一型，读不出方向",
    "draft02": "只改时段，不涉及事件方向",
    "draft03": "是排除诉求（别把宠物算进来），方向跟上一轮草稿走",
    "draft04": "只改日期，不涉及事件方向",
    "para06": "「拿走」族：主体是人（出现）还是包裹（消失），口径未定",
    "dir-absent1": "「拿走」族：主体是人（出现）还是快递（消失），口径未定",
    "dir-absent2": "「拿走」族：主体是人（出现）还是包裹（消失），口径未定",
}

DIR_CN = {"present": "出现（present）", "absent": "不在/消失（absent）",
          "changed": "状态改变（changed）", "count": "数量（count）", "": "（空）"}


def main():
    if not os.path.exists(MAIN):
        print("[填列] 主表不存在，先跑 intent_compare.py --repeat 3：%s" % MAIN)
        return 1
    with open(MAIN, encoding="utf-8-sig", newline="") as f:
        rdr = csv.DictReader(f)
        cols = rdr.fieldnames
        rows = list(rdr)
    if "期望方向" not in cols:
        print("[填列] 主表没有「期望方向」这一列。")
        return 1
    unknown = [r["id"] for r in rows if r["id"] not in EXPECT and r["id"] not in BLANK_WHY]
    if unknown:
        print("[填列] 这些 id 既不在填列表也不在留空表：%s" % "、".join(unknown))
        return 1
    for r in rows:
        r["期望方向"] = EXPECT.get(r["id"], "")
    with open(MAIN, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)
    blank = [r for r in rows if not r["期望方向"]]
    print("[填列] 共 %d 行，填 %d 行，留空待人工 %d 行。" % (len(rows), len(rows) - len(blank), len(blank)))

    tr = []
    for r in blank:
        tr.append("<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td>"
                  "<td><span class=\"fill\">待填</span></td></tr>" % (
                      html.escape(r["id"]), html.escape(r["客户那句"]),
                      html.escape(DIR_CN.get(r["intent.方向"], r["intent.方向"] or "（空）")),
                      html.escape(r["旧链落库写法"] or "（未装规则）")))
    page = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>AI 值守 · 方向待标注（12-12）</title>
<style>
body{font:14px/1.75 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif;color:#1f2328;
max-width:1080px;margin:32px auto;padding:0 20px}
h1{font-size:21px;margin:0 0 4px}
p{margin:8px 0}
table{border-collapse:collapse;width:100%%;margin:14px 0}
th,td{border:1px solid #d0d7de;padding:7px 9px;text-align:left;vertical-align:top}
th{background:#f6f8fa;font-weight:600}
td:nth-child(2){min-width:200px}
.fill{color:#8c959f}
.note{background:#f6f8fa;border-left:3px solid #0969da;padding:9px 12px;margin-top:12px}
.foot{color:#57606a;font-size:12.5px;margin-top:30px;border-top:1px solid #d0d7de;padding-top:10px}
</style></head><body>
<h1>AI 值守 · 方向待标注（12-12）</h1>
<p>配置接口 <code>POST /api/ai/intent</code>。102 句客户原话每句连跑三遍，其中
<b>%d</b> 句的方向能从原话直接读出，我方已按读出的结果先填进对拍表；剩下 <b>%d</b> 句
原话里读不出唯一方向（只有时段/周期没有事件、静音诉求、一句话查询、以及「被拿走」这一族
到底装在人的出现还是货的消失上），列在下面这一页，请逐句填一格「人工判定」。</p>
<p>方向共四种：<b>出现（present）</b>——主体出现在画面里就算，如「有人进店」；
<b>不在/消失（absent）</b>——主体不在了才算，如「包裹不见了」；
<b>状态改变（changed）</b>——主体还在但状态变了，如「东西被移动」「机器停了」；
<b>数量（count）</b>——按个数门槛算，如「超过 5 个人」「人太多」。
这一句确实给不出方向的，写「无」并附一句理由。</p>
<table><thead><tr><th>用例</th><th>客户原话</th><th>我方现在判出的方向</th>
<th>屏上落的写法</th><th>人工判定</th></tr></thead><tbody>%s</tbody></table>
<p class="note">「我方现在判出的方向」「屏上落的写法」均为同一份代码每句连跑三遍的第一遍读数，
未加人工修饰；三遍结果不一致的行在对拍表（<code>logs/intent_compare_1212.csv</code>）
「三遍方向」一列里可见。填完这一页，方向一致率才有分母可对。</p>
<div class="foot">样本：102 句语料（96 句语料表 + 6 句方向补充），每句连跑三遍，
代码口径以 12-12 对拍表为准。读数与留空理由见 <code>logs/_dir_note.md</code>。</div>
</body></html>
""" % (len(rows) - len(blank), len(blank), "\n".join(tr))
    with open(HTML_OUT, "w", encoding="utf-8") as f:
        f.write(page)
    print("[填列] 标注页已写出：%s" % HTML_OUT)
    return 0


if __name__ == "__main__":
    sys.exit(main())
