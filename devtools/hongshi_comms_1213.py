# -*- coding: utf-8 -*-
"""把 1213 那份清洗后的重跑表收成《宏视沟通件》一页（要他们回的话全在最前面）。

与清单页同一批读数：计数一律从 `logs/devcase_rerun_1213.csv` 现算；每条不一致的
初标／归属／依据写在下面 `DISPOSITION`，要他们回的问句写在 `QUESTIONS`。
顶部那一栏是索引（一行一件事），完整可复制的问句只在各节里出现一次。
不接口、不跑模型。跑法（项目根）：
    .venv/Scripts/python.exe devtools/hongshi_comms_1213.py
"""
import csv
import html
import io
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from devcase_rerun import EXCLUDED, FIX_PREFIX  # noqa: E402
from make_rerun_xlsx import FAMILY_RE  # noqa: E402
from rerun_pending_list import (BOUNDARY, SENTENCE_ASKS, act_of,  # noqa: E402
                                written_cell)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.environ.get("RERUN_SRC") or os.path.join(ROOT, "logs", "devcase_rerun_1213.csv")
STAT = os.path.splitext(SRC)[0] + "_stat.json"
OUT = os.environ.get("COMMS_OUT") or os.path.join(
    ROOT, "deliverables", "AI值守-宏视沟通件-1213.html")
#: 问句编号：顶部索引与各节框子共用同一个号，别在两处各排一次
CN = "一二三四五六七八九十"

#: 每条不一致的处置。`mark`：差在哪一维（方向／范围／区域／该拦）；
#: `who` 三种取值 —— 已生效（12-13 实测落定，等下一批重跑从名单里收掉）／我们改／你们定。
#: 第二节导语里三组的句数都按这个取值现算，改归属不用动正文。
DISPOSITION = {
    "TC-CORP-N-018": {"mark": "该拦", "who": "我们改",
                      "why": "屏上第一句就问时段，全程没提「画面里认不出谁是家里人」，也没给你们写的"
                             "那两条替代（同时出现 3 个人不提醒／白天不推其他时间提醒）"},
    "TC-CORP-N-026": {"mark": "该拦", "who": "我们改",
                      "why": "这一句我们没落任何规则，只回了「还没听出要盯哪类事件」；你们要的是点明"
                             "框选在画面里直接做、不用拍照上传——这句说法我们补上"},
    "TC-CORP-N-050": {"mark": "范围", "who": "你们定",
                      "why": "「东西」没指人还是车，我们现在按四类都设上（人员／车辆／宠物／包裹出现），"
                             "你们表里写的是列一批让对方点一个"},
    "TC-CORP-N-077": {"mark": "该拦", "who": "我们改",
                      "why": "这句要的是跨设备联动，我们把它当成给这一台设「人员出现」，没提"
                             "「每台单独判断、要盯哪台」"},
    "TC-CORP-N-083": {"mark": "该拦", "who": "我们改",
                      "why": "句首「按住说」和没闭合的引号是语音输入带出来的形状，我们照普通打字句"
                             "设上了，没引导改成打字"},
    "TC-CORP-S-002": {"mark": "方向", "who": "已生效",
                      "why": "这一批屏上按「倒塌要对比前后两张画面」拒装、只把「货物倒塌」放在出路按钮里；"
                             "按语义推导结果态那条，12 月 13 日真模型实测（每句两轮、另跑三遍同态底噪）"
                             "这句已直接落「货物倒塌」成规则，不再判不了"},
    "TC-CORP-S-063": {"mark": "方向", "who": "已生效",
                      "why": "同「货物倒塌」那句：这一批屏上拒装、结果态写法只在出路按钮里；12 月 13 日"
                             "实测已直接落「消防栓被遮挡」成规则"},
    "TC-CORP-S-085": {"mark": "方向", "who": "已生效",
                      "why": "开合这一族按结果态走（同一批里「柜门开了」落成「柜门开着」、「门被打开」"
                             "落成「门开着」）；这一句 12 月 13 日实测已直接落「卷帘门开启」成规则"},
}
#: 要他们回的问句：`short` 进顶部索引，`full` 在第二节那个框里出现一次（可直接复制）
#: 「货物倒塌 / 消防栓被挡住」不在这里 —— 那两条按已定的结果态规则归我们改（见 `DISPOSITION`）
QUESTIONS = [
    (["TC-CORP-N-050"], "泛指对象那句要不要列清单让对方点选",
     "像「有东西过来通知我」这种没说要盯人还是车的句子，你们要我们<b>列一批写法让对方点一个</b>，"
     "还是<b>按人员／车辆／宠物／包裹四类都设上</b>？"),
]
#: 第三节的 4 行分两批：`BOUNDARY` 那两行归我们（入参层挡、不进模型），`SENTENCE_ASKS`
#: 那两行才要你们补真句子 —— 两份表都在 `rerun_pending_list.py`，清单页与这页共用。

Q_FAMILY_SHORT = "离开那两句按哪种走（照原话装上，还是不产出规则）"
Q_FAMILY = ("「人离开画面告诉我一声」「车辆离开告诉我」这两句，你们表里写的是<b>不产出规则</b>"
            "（理由是要对比前后画面）；我们从 12 月 8 日起把「人员离开」「车辆离开」当作"
            "<b>可直接设置的标准事件</b>，这两句现在就是照原话装上。这两句按哪种走？"
            "如果要的是不产出规则，需要你们提供前后两帧或事件流。")

STYLE = """
body{font:14px/1.8 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif;color:#1f2328;
max-width:1000px;margin:32px auto;padding:0 20px}
h1{font-size:21px;margin:0 0 6px}
h2{font-size:17px;margin:32px 0 8px}
p{margin:8px 0}
ol{margin:10px 0;padding-left:22px}
li{margin:6px 0}
table{border-collapse:collapse;width:100%;margin:14px 0}
th,td{border:1px solid #d0d7de;padding:7px 9px;text-align:left;vertical-align:top}
th{background:#f6f8fa;font-weight:600}
.ask{background:#fff8e6;border-left:3px solid #bf8700;padding:10px 13px;margin:12px 0}
.foot{color:#57606a;font-size:12.5px;margin-top:28px;border-top:1px solid #d0d7de;padding-top:10px}
.q{font-weight:600}
"""


def esc(x):
    return html.escape(str(x))


def tr(cells):
    """每行最后一格允许放样式（一致／不一致），其余按纯文本转义。"""
    last = str(cells[-1]) if str(cells[-1]).startswith("<") else esc(cells[-1])
    return "<tr><td>" + "</td><td>".join(esc(c) for c in cells[:-1]) + "</td><td>" + last + "</td></tr>"


def main():
    all_rows = list(csv.DictReader(io.open(SRC, encoding="utf-8-sig")))
    if not all_rows:
        print("没读到行：", SRC)
        return 1
    real = [r for r in all_rows if r["是否一样"] != EXCLUDED]
    pseudo = [r for r in all_rows if r["是否一样"] == EXCLUDED]
    bad = [r for r in real if r["是否一样"] == "不一样"]
    same_n = len(real) - len(bad)
    fam = [r for r in real if re.search(FAMILY_RE, r["输入文本"])]
    fam_fixed = [r for r in fam if FIX_PREFIX in (r.get("期望结果") or "")]
    before = json.load(io.open(STAT, encoding="utf-8")).get("修正前", {}) if os.path.exists(STAT) else {}

    b_hits = [r for r in pseudo if r["用例"] in BOUNDARY]
    a_hits = [r for r in pseudo if r["用例"] in SENTENCE_ASKS]
    lost = [r["用例"] for r in pseudo if r not in b_hits and r not in a_hits]
    if lost:
        raise SystemExit("这 %d 行剔出统计却没归类：%s" % (len(lost), "、".join(lost)))
    missing = [r["用例"] for r in bad if r["用例"] not in DISPOSITION]
    if missing:
        raise SystemExit("这几条不一致还没有处置：%s" % "、".join(missing))
    ours = [r for r in bad if DISPOSITION[r["用例"]]["who"] != "你们定"]
    want = {r["用例"] for r in bad if DISPOSITION[r["用例"]]["who"] == "你们定"}
    q_ask = [(cases, short, full) for cases, short, full in QUESTIONS if set(cases) & want]
    if not want <= {c for cases, _, _ in q_ask for c in cases}:
        raise SystemExit("标了「你们定」却没配问句的用例：%s"
                         % "、".join(sorted(want - {c for cases, _, _ in q_ask for c in cases})))

    asks = ["<b>问题一</b>（管 %s）%s" % ("、".join(r["用例"] for r in fam_fixed), Q_FAMILY_SHORT)] + \
           ["<b>问题%s</b>（管 %s）%s" % (CN[i + 1], "、".join(cases), short)
            for i, (cases, short, _) in enumerate(q_ask)] + \
           ["<b>补句子 %d 条</b>：表里有 %d 行写的不是客户会打的那句话，各补一句真句子"
            "（另外 %d 行我们按接口入参边界自己收，不用你们补）"
            % (len(a_hits), len(a_hits), len(b_hits))]

    fam_tbl = "\n".join(tr([r["用例"], r["输入文本"], written_cell(r),
                            ("你们原写「不能」，这一列已按标准事件重算" if FIX_PREFIX in (r.get("期望结果") or "")
                             else "／".join(x for x in (r["期望判定"], act_of(r)) if x)),
                            '<b style="color:#1a7f37">一致</b>' if r["是否一样"] == "一样"
                            else '<b style="color:#b3261e">不一致</b>']) for r in fam)
    disp_tbl = "\n".join(tr([r["用例"], r["输入文本"], written_cell(r), DISPOSITION[r["用例"]]["mark"],
                             DISPOSITION[r["用例"]]["who"], DISPOSITION[r["用例"]]["why"]])
                        for r in bad)
    sent_tbl = "\n".join(tr([r["用例"], r["输入文本"], SENTENCE_ASKS[r["用例"]]["dim"],
                             SENTENCE_ASKS[r["用例"]]["ask"]]) for r in a_hits)
    bound_tbl = "\n".join(tr([r["用例"], r["输入文本"], BOUNDARY[r["用例"]]["dim"],
                              BOUNDARY[r["用例"]]["how"]]) for r in b_hits)
    q_boxes = "".join('<div class="ask"><span class="q">问题%s</span>（管 %s）<br>%s</div>'
                      % (CN[i + 1], "、".join(cases), full)
                      for i, (cases, _, full) in enumerate(q_ask))

    page = """<h1>宏视沟通件 · AI 值守配置接口</h1>
<p>这一页三件事，共 <b>__NASK__</b> 项要你们回。计数口径：有效 <b>__TOTAL__</b> 句，判一致
<b>__SAME__</b> 句（<b>__RATE__%</b>）；剩下 <b>__BAD__</b> 句是第二节那份名单，另有 <b>__PSN__</b> 行
不算样本（见第三节）。同一批读数的计数在收口这两件事之前是 __BEFORE__。</p>

<h2>要你们回的，按先后排</h2>
<ol>__ASKS__</ol>

<h2>一、离开与消失这一族（__FAMN__ 句）</h2>
<p>这一族你们表里的说法分两头，我们现在的做法是：<b>「某类主体离开」</b>（人离开画面、车辆离开）
当作标准事件直接设置——一张画面就能给出依据；<b>「东西被拿走 / 消失了 / 不在了」</b>不当作可设事件——
要拿前后两张画面比才判得出，改成给一句能设的替代（例如「这块看不到它就提醒」）。
这一族 __FAMN__ 句现在判一致，其中 __FAMFIX__ 句是按上面这个口径重算之后才一致的。</p>
<table><thead><tr><th>用例</th><th>客户原话</th><th>屏上落的写法</th><th>你们表里的期望</th>
<th>是否一致</th></tr></thead><tbody>__FAMTBL__</tbody></table>
<div class="ask"><span class="q">问题一</span>（管 __FAMFIXCASE__）<br>__QFAMILY__</div>

<h2>二、剩下 __BADN__ 句：我们的初标，和要你们定的 __THEIRS__ 句</h2>
<p>这 __BADN__ 句是屏上结果与你们表里那一格对不上的全部（屏上读数出自 12 月 12 日那一次整批重跑）。
程序只能判「一致／不一致」，判不出差在哪一维，下面每行是我们给的初标（方向／范围／区域／该拦）、
归属和依据。<b>其中 __OURS__ 句归我们：__OURSLIVE__ 句在 12 月 13 日的真模型实测里已按语义推导落成
结果态（这几行下一批重跑就从这份名单里收掉），__OURSFIX__ 句是我们改判点 —— 这些都不用你们回。
剩下 __THEIRS__ 句要你们定一句，就是下面 __QN__ 个问句。</b></p>
<table><thead><tr><th>用例</th><th>客户原话</th><th>屏上落的写法</th><th>我们判差在哪一维</th>
<th>归谁</th><th>依据</th></tr></thead><tbody>__DISPTBL__</tbody></table>
__QLIST__

<h2>三、表里 __PSN__ 行不是客户会打的那句话：__BN__ 行我们自收，__AN__ 行请补一句</h2>
<p>这几行写在「测试步骤/输入」那一格里的，是这一条要测什么的说明（例如「约 300 字的一长段描述」）。
照字面发进接口，系统收到的是这段说明本身，跟要测的那一维没关系，所以这 __PSN__ 行我们先算在样本之外。</p>
<p><b>其中 __BN__ 行归接口入参边界，我们自己收：</b>空值、纯空格（含全角空格）、超过字数上限的句子，
都在入参校验那一层直接挡下（回 400），不进模型、不占模型调用。这一类不用你们造句子。</p>
<table><thead><tr><th>用例</th><th>格子里现在写的</th><th>这一条要测什么</th><th>我们怎么落</th>
</tr></thead><tbody>__BOUND__</tbody></table>
<p><b>剩下 __AN__ 行要你们补：</b>要测的是 __ANDIMS__ —— 这两维只有拿到真句子才测得到。
句子要是客户真会打进对话框的那种，长度 10~40 字。</p>
<table><thead><tr><th>用例</th><th>格子里现在写的</th><th>这一条要测什么</th><th>请你们补的</th>
</tr></thead><tbody>__SENTTBL__</tbody></table>

<div class="foot">计数出自 12 月 12 日那一次整批重跑（同一套环境、同一批句子）。你们回话之后：
归我们的进改动清单，归你们的按你们的定见更新那一列的期望，两边都只重跑受影响的那几句。</div>
"""
    page = (page.replace("__NASK__", str(len(asks)))
            .replace("__TOTAL__", str(len(real))).replace("__SAME__", str(same_n))
            .replace("__RATE__", "%.1f" % (100.0 * same_n / len(real)))
            .replace("__BAD__", str(len(bad))).replace("__PSN__", str(len(pseudo)))
            .replace("__ASKS__", "".join("<li>%s</li>" % a for a in asks))
            .replace("__FAMN__", str(len(fam))).replace("__FAMFIX__", str(len(fam_fixed)))
            .replace("__FAMFIXCASE__", "、".join(r["用例"] for r in fam_fixed))
            .replace("__FAMTBL__", fam_tbl).replace("__QFAMILY__", Q_FAMILY)
            .replace("__QN__", str(len(q_ask)))
            .replace("__BADN__", str(len(bad))).replace("__OURS__", str(len(ours)))
            .replace("__OURSFIX__", str(sum(1 for r in bad
                                            if DISPOSITION[r["用例"]]["who"] == "我们改")))
            .replace("__OURSLIVE__", str(sum(1 for r in bad
                                            if DISPOSITION[r["用例"]]["who"] == "已生效")))
            .replace("__THEIRS__", str(len(want))).replace("__DISPTBL__", disp_tbl)
            .replace("__QLIST__", q_boxes)
            .replace("__SENTTBL__", sent_tbl)
            .replace("__BN__", str(len(b_hits))).replace("__AN__", str(len(a_hits)))
            .replace("__ANDIMS__", "、".join(SENTENCE_ASKS[r["用例"]]["dim"] for r in a_hits))
            .replace("__BOUND__", bound_tbl)
            .replace("__BEFORE__", "%s 句 / %s%%" % (before.get("行", "—"), before.get("率", "—"))))
    if re.search(r"__[A-Z]+__", page):
        raise SystemExit("页面上还有没替换掉的占位：%s" % set(re.findall(r"__[A-Z]+__", page)))

    with io.open(OUT, "w", encoding="utf-8") as f:
        f.write('<!DOCTYPE html>\n<html lang="zh-CN"><head><meta charset="utf-8">\n'
                '<title>宏视沟通件 · AI 值守配置接口（12-13）</title><style>%s</style></head>\n'
                "<body>\n%s\n</body></html>\n" % (STYLE, page))
    print("已写出：", OUT)
    print("要回的项目 %d 项（口径确认 1 + 问句 %d + 补句子 1）" % (len(asks), len(q_ask)))
    print("8 句处置分布：已按结果态生效 %d ＋ 我们改 %d ＝ 归我们 %d ｜ 要你们定 %d"
          % (sum(1 for r in bad if DISPOSITION[r["用例"]]["who"] == "已生效"),
             sum(1 for r in bad if DISPOSITION[r["用例"]]["who"] == "我们改"),
             len(ours), len(want)))
    print("初标分布：方向 %d ｜ 范围 %d ｜ 区域 %d ｜ 该拦 %d"
          % tuple(sum(1 for r in bad if DISPOSITION[r["用例"]]["mark"] == k)
                  for k in ("方向", "范围", "区域", "该拦")))
    print("计数核对：有效 %d ＝ 一致 %d ＋ 不一致 %d ｜ 剔除 %d ｜ 族命中 %d（其中重算 %d）"
          % (len(real), same_n, len(bad), len(pseudo), len(fam), len(fam_fixed)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
