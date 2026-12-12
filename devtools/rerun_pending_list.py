# -*- coding: utf-8 -*-
"""按洗过的重跑表（`logs/devcase_rerun_1213.csv`）出「待定口径 + 待标注」清单页。

和对照表是同一批读数的两份视图：汇总页给人看整体，这一页给人填「差在哪一维」。
名单、族命中、每屏写法全部现算；定性文字取自 `make_rerun_xlsx.BAD_NOTES`（一份出处、两处显示）。
不接口、不跑模型。跑法（项目根）：
    .venv/Scripts/python.exe devtools/rerun_pending_list.py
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
from make_rerun_xlsx import BAD_NOTES, BAD_TAGS, FAMILY_RE  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.environ.get("RERUN_SRC") or os.path.join(ROOT, "logs", "devcase_rerun_1213.csv")
STAT = os.path.splitext(SRC)[0] + "_stat.json"
OUT = os.environ.get("PENDING_OUT") or os.path.join(
    ROOT, "deliverables", "AI值守-待定口径与待标注清单-1213.html")

STYLE = """
body{font:14px/1.75 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif;color:#1f2328;
max-width:1080px;margin:32px auto;padding:0 20px}
h1{font-size:21px;margin:0 0 4px}
h2{font-size:17px;margin:34px 0 8px}
p{margin:8px 0}
table{border-collapse:collapse;width:100%;margin:14px 0}
th,td{border:1px solid #d0d7de;padding:7px 9px;text-align:left;vertical-align:top}
th{background:#f6f8fa;font-weight:600}
td:nth-child(2){min-width:150px}
.ok{color:#1a7f37}.bad{color:#b3261e}.fill{color:#8c959f}
.note{background:#f6f8fa;border-left:3px solid #0969da;padding:9px 12px;margin-top:12px}
.foot{color:#57606a;font-size:12.5px;margin-top:30px;border-top:1px solid #d0d7de;padding-top:10px}
"""


def act_of(r):
    """宏视在那格末尾自己标的「系统动作」（不做／直接设／追问后设／输入引导／部分可做）。"""
    m = re.search(r"系统动作：([^|｜]+)", r.get("期望结果") or "")
    return m.group(1).strip() if m else ""


def want_cell(r):
    """宏视表里那一格。更正过的行摆**他们的原期望**并注明现在按哪档算，别把我的口径写成他们的。"""
    if FIX_PREFIX in (r.get("期望结果") or ""):
        m = re.search(r"期望判定：([^|｜\s]+)", r.get("期望结果") or "")
        return "原「%s／%s」，12-08 起按标准事件算「%s」" % (
            (m.group(1).strip() if m else "—"), act_of(r), r["期望判定"])
    return "／".join(x for x in (r["期望判定"], act_of(r)) if x)


def written_cell(r):
    """屏上落的写法：没装规则就说没装，别让空列读成「不知道」。"""
    got = (r.get("输出标签") or "").strip()
    return got or ("已拒，给了能点的替代" if r.get("业务状态") == "unsupported" else "（未装规则）")


def tag_of(case):
    """判定列只放标签（四字以内），理由留在对照页那列 —— 一列只说一件事。"""
    if case in BAD_TAGS:
        return BAD_TAGS[case]
    note = BAD_NOTES.get(case) or ""
    return note.split("：", 1)[0][:6] if note else ""


def rows_to_html(rs):
    """每行最后一格是给样式用的 HTML（一致/不一致、待填标记），前面各格按纯文本转义。"""
    out = []
    for r in rs:
        cells = [html.escape(str(x)) for x in r[:-1]] + [str(r[-1])]
        out.append("<tr><td>" + "</td><td>".join(cells) + "</td></tr>")
    return "\n".join(out)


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
    fixed = [r for r in real if FIX_PREFIX in (r.get("期望结果") or "")]
    before = json.load(io.open(STAT, encoding="utf-8")).get("修正前", {}) if os.path.exists(STAT) else {}

    # 一、离开与消失族：两头的口径写在正文，表里只摆读数（第 4 列是样式格）
    fam_rows = [[r["用例"], r["输入文本"], written_cell(r), want_cell(r),
                 '<span class="%s">%s</span>' % ("ok" if r["是否一样"] == "一样" else "bad",
                                                 "一致" if r["是否一样"] == "一样" else "不一致")]
                for r in fam]
    # 二、待标注：屏上读数四列 + 程序判的依据 + 那一列要人来填
    bad_rows = [[r["用例"], r["输入文本"], written_cell(r), r.get("推荐标签") or "—",
                 want_cell(r), r.get("判定依据") or "",
                 ('<span class="fill">%s</span>' % html.escape(tag_of(r["用例"])))
                 if tag_of(r["用例"]) else '<span class="fill">待填</span>']
                for r in bad]
    pseudo_lines = "、".join("「%s」" % r["输入文本"] for r in pseudo)

    body = """<h1>AI 值守 · 两处待定清单</h1>
<p>配置接口 <code>POST /api/ai/intent</code>。样本取自 <b>%d</b> 句有效重跑表（屏上读数出自 12-12 那一次
跑批；另有 <b>%d</b> 行抓的是宏视写在「输入」格里的测试维度说明，已剔出统计）。
第一部分是我方已定的口径，要宏视回一句；第二部分是我方要人工判「差在哪一维」的 <b>%d</b> 句。</p>

<h2>一、离开与消失这一族：两头分开走，要宏视确认一句</h2>
<p>这一族按说法落在哪一头，屏上的结果不同（这一页扫的是字面里带「离开／消失／拿走／不见／没人」
那几句）：<b>「某类主体离开」</b>是标准事件，
一张画面就能给出依据，照客户原话装上；<b>「东西被拿走 / 消失了 / 不在了」</b>要拿前后两张画面比，
单帧给不出依据，判做不到并给一句能设的替代（例如这块看不到它就提醒）。</p>
<p>这一族在有效句里共 <b>%d</b> 句，现在<b>全部判一致</b>；其中 %d 句是期望列按现行口径更正后才一致的（见下面那张表第 4 列）。</p>
<table><thead><tr><th>用例</th><th>客户原话</th><th>屏上落的写法</th><th>宏视表里的期望</th><th>是否一致</th></tr></thead>
<tbody>%s</tbody></table>
<p class="note">要宏视回的就一句：其中 <b>%d</b> 句（%s）在表里原写「期望判定：不能」，那格写在我方
12-08 把离开族定成标准事件之前，这一版已按现行口径更正为「能」。<b>如果宏视要的就是这两句不产出规则</b>，
需要你们提供前后两帧或事件流，请回一句按哪种走；不回就按现行口径（照原话装「离开」）交付。</p>

<h2>二、这 %d 句要人工判一次「差在哪一维」</h2>
<p>有效重跑表里屏上结果与宏视那一格不一致的是 <b>%d</b> 句。程序只能判「一致／不一致」，
判不出差在<b>方向</b>（出现／离开／消失）、<b>范围</b>（一条还是几条）、<b>区域</b>（哪一块），
还是这一句本来就该拦下。这一列要人来定，定完才谈得上改判据。</p>
<table><thead><tr><th>用例</th><th>客户原话</th><th>屏上落的写法</th><th>屏上给的推荐</th>
<th>宏视表里的期望</th><th>程序判的依据</th><th>差在哪一维</th></tr></thead>
<tbody>%s</tbody></table>
<p class="note">最后一列填四种之一即可：方向／范围／区域／该拦；填「不算差」也写一句理由，
下次重跑时这一行就从名单里摘掉。%d 句都已挂了定性标签（%s），%s</p>

<h2>三、这四行不在统计里：要测那一维请给一句真句子</h2>
<p>宏视表里这几行写在「输入」格子中的是这一条要测什么的说明，不是客户会打在对话框里的那句：
%s。照字面发出去测的是「系统对这段说明怎么答」，与那一维无关，所以这四行不进一致率。
要测<b>长文本 / 中英混输 / 小语种 / 空输入</b>这几维，请各给一句真会打出来的话。</p>

<div class="foot">读数以机器跑出的屏上结果为准，未加人工修饰；「宏视表里的期望」取自
《AI值守-测试用例》DEV测试记录那一列。修正前 %s 行 / 一致 %s（%s%%）→ 修正后 %d 行 / 一致 %d（%.1f%%）。
两处口径定了之后，第一部分并入对客功能说明，第二部分按标注结果改判据并只重跑受影响的那几句。</div>
""" % (len(real), len(pseudo), len(bad),
       len(fam), sum(1 for r in fam if FIX_PREFIX in (r.get("期望结果") or "")),
       rows_to_html(fam_rows), len(fixed),
       "、".join("「%s」" % r["输入文本"] for r in fixed),
       len(bad), len(bad), rows_to_html(bad_rows),
       len(bad), "、".join(sorted({tag_of(r["用例"]) for r in bad})),
       "没有待填的行。" if all(tag_of(r["用例"]) for r in bad)
       else "还有 %d 句待填。" % sum(1 for r in bad if not tag_of(r["用例"])),
       pseudo_lines,
       before.get("行", "—"), before.get("一致", "—"), before.get("率", "—"),
       len(real), same_n, round(100.0 * same_n / len(real), 1))

    with io.open(OUT, "w", encoding="utf-8") as f:
        f.write("<!DOCTYPE html>\n<html lang=\"zh-CN\"><head><meta charset=\"utf-8\">\n"
                "<title>AI 值守 · 两处待定清单（12-13）</title><style>%s</style></head>\n"
                "<body>\n%s\n</body></html>\n" % (STYLE, body))
    print("已写出：", OUT)
    print("有效 %d 句 ｜ 一致 %d ｜ 待标注 %d ｜ 族命中 %d ｜ 剔除 %d"
          % (len(real), same_n, len(bad), len(fam), len(pseudo)))
    print("定性已有的：%s ｜ 待填：%s"
          % ("、".join(r["用例"] for r in bad if tag_of(r["用例"])) or "无",
             "、".join(r["用例"] for r in bad if not tag_of(r["用例"])) or "无"))
    print("页面里出现的计数核对：正文「%d 句」应等于有效 %d ｜ 表体行数 %d/%d"
          % (len(real), len(real), len(fam_rows), len(bad_rows)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
