# -*- coding: utf-8 -*-
"""把对客屏上「一句不改地重复出现」的话术清出来 —— 套话的机器判据。

判据（两条一起看，不靠人读感觉）：
1. **原句逐字相同**且跨多条不同用例出现 → 这句话里没有客户自己那几个字，也没有这一屏的
   具体值，就是通用句（套话候选）；
2. 把「」『』"" 里的内容挖掉之后骨架相同、但**原句不同** → 那是带填空的说破句，
   填的是他的原词或落下去的写法，不算套话。

读数来源是 224 行 DEV 语料那一轮跑出来的屏上文字（确认句 / 屏上追问 / note 三格），
每句再回代码里找出处（UI_TEXTS / REASON_TEXTS / 提示词里写死的 ASK_* 常量）。

跑法（项目根）：
    .venv/Scripts/python.exe devtools/boilerplate_audit.py
产物：logs/boilerplate.csv（机器读数）+ deliverables/AI值守-套话清单-1213.html（给人看的名单）
"""
import csv
import html
import io
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _s in (sys.stdout, sys.stderr):
    _s.reconfigure(encoding="utf-8", errors="replace")

SRC = os.path.join(ROOT, "logs", "devcase_copy_1212.csv")
CSV_OUT = os.path.join(ROOT, "logs", "boilerplate.csv")
HTML_OUT = os.path.join(ROOT, "deliverables", "AI值守-套话清单-1213.html")
FIELDS = ("确认句", "屏上追问", "note")
MIN_ROWS = 6                      # 跨这么多条不同用例还一字不差，就是通用句
SPLIT = re.compile(r"[。！？；;\n]+")
BRACKET = re.compile(r"[「『“\"].*?[」』”\"]")

SEARCH_IN = ("app/common/alarm_core.py", "app/common/alarm_prompts.py",
             "app/api/intent.py", "app/flows/alarm_config/steps.py")


def sentences(cell: str):
    for raw in SPLIT.split(str(cell or "")):
        s = raw.strip(" ，,、-—")
        if len(s) >= 10:
            yield s


def key_of(sent: str, sources: str) -> str:
    """回代码里找这句的出处（取能唯一定位的那段字面）。"""
    probe = sent[:18]
    for path in SEARCH_IN:
        text = io.open(os.path.join(ROOT, path), encoding="utf-8").read()
        if probe and probe in text:
            return path
    return ""


def main():
    rows = list(csv.DictReader(io.open(SRC, encoding="utf-8-sig")))
    seen, order = {}, []
    for i, row in enumerate(rows):
        for field in FIELDS:
            for sent in sentences(row.get(field, "")):
                rec = seen.get(sent)
                if rec is None:
                    rec = seen[sent] = {"sent": sent, "rows": set(), "fields": set()}
                    order.append(sent)
                rec["rows"].add(i)
                rec["fields"].add(field)

    hits = []
    for sent in order:
        rec = seen[sent]
        n = len(rec["rows"])
        if n < MIN_ROWS:
            continue
        skeleton = BRACKET.sub("X", sent)
        # 同一骨架下有几条不同的原句：只有一条 = 这句压根没有填空
        variants = {s for s in order if BRACKET.sub("X", s) == skeleton}
        hits.append({"句子": sent, "出现用例数": n, "出现在哪几格": "、".join(sorted(rec["fields"])),
                     "同骨架变体数": len(variants),
                     "带客户原词或具体值": "否" if len(variants) == 1 else "是",
                     "出处文件": key_of(sent, "")})
    hits.sort(key=lambda r: (-int(r["出现用例数"]), r["句子"]))

    with io.open(CSV_OUT, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(hits[0].keys()))
        w.writeheader()
        w.writerows(hits)

    def row_html(h):
        cls = "hot" if h["带客户原词或具体值"] == "否" else ""
        return ("<tr class=\"%s\"><td>%s</td><td class=\"num\">%s</td><td>%s</td>"
                "<td class=\"num\">%s</td><td>%s</td><td class=\"src\">%s</td></tr>" % (
                    cls, html.escape(h["句子"]), h["出现用例数"], html.escape(h["出现在哪几格"]),
                    h["同骨架变体数"], h["带客户原词或具体值"], html.escape(h["出处文件"])))

    body = "\n".join(row_html(h) for h in hits)
    io.open(HTML_OUT, "w", encoding="utf-8", newline="").write(HTML_TMPL % {
        "rows": len(rows), "min": MIN_ROWS, "total": len(hits),
        "hot": sum(1 for h in hits if h["带客户原词或具体值"] == "否"),
        "body": body})
    print("语料 %d 行，命中 %d 句（其中一字不差、无填空的 %d 句）" % (
        len(rows), len(hits), sum(1 for h in hits if h["带客户原词或具体值"] == "否")))
    print("机器读数", CSV_OUT)
    print("名单", HTML_OUT)
    return 0


HTML_TMPL = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>对客屏上的通用句清单（12-13）</title>
<style>
 body{margin:0;background:#f6f7f9;color:#1c2024;font:14px/1.65 "Microsoft YaHei","PingFang SC",system-ui,sans-serif}
 .wrap{max-width:1180px;margin:0 auto;padding:22px 20px 70px}
 h1{font-size:20px;margin:0 0 6px}
 .meta{color:#5a6470;font-size:12.5px;margin-bottom:14px}
 .rule{background:#fff;border:1px solid #d8dee6;border-radius:6px;padding:12px 14px;font-size:12.5px;color:#5a6470;margin-bottom:16px}
 .rule b{color:#1c2024}
 table{width:100%%;border-collapse:collapse;background:#fff;border:1px solid #d8dee6;font-size:13px}
 th,td{border-bottom:1px solid #e8ecf1;padding:8px 10px;text-align:left;vertical-align:top}
 th{background:#f3f5f8;font-weight:600;white-space:nowrap}
 td.num{text-align:center;font-variant-numeric:tabular-nums}
 td.src{color:#8b96a2;font-size:11.5px;white-space:nowrap}
 tr.hot td:first-child{border-left:3px solid #b4483f}
 tr:not(.hot) td:first-child{border-left:3px solid #2f7d5b}
 .k{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:6px;vertical-align:1px}
</style></head><body><div class="wrap">
<h1>对客屏上的通用句清单</h1>
<div class="meta">语料 %(rows)d 行 DEV 用例（12-12 那一轮跑完的屏上文字）· 阈值：跨 %(min)d 条以上用例仍一字不差 · 命中 %(total)d 句，其中无填空的 %(hot)d 句</div>
<div class="rule">
  <b>判据</b>：把每格屏上文字按句切开，统计「在不同用例里逐字相同」的句子。<br>
  <span class="k" style="background:#b4483f"></span>红条 = 同骨架下<b>只有一种写法</b>（句中没有客户原词、也没有这一屏的具体值）—— 这就是套话，说什么都一样；<br>
  <span class="k" style="background:#2f7d5b"></span>绿条 = 骨架相同但填了不同内容（他说的「被拿走」、落下去的「快递不在」），是带出处的说破句，不算套话。<br>
  阈值以下（&lt;%(min)d 条）的句子没列进来：那些只在个别族里出现，属于话术而不是套话。
</div>
<table>
<tr><th style="width:46%%">屏上那句</th><th>跨用例数</th><th>出现在哪几格</th><th>同骨架变体</th><th>带原词/具体值</th><th>出处</th></tr>
%(body)s
</table>
</div></body></html>
"""

if __name__ == "__main__":
    raise SystemExit(main())
