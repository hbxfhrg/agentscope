# -*- coding: utf-8 -*-
"""把三张流程图与逐分支清单合成那份交付 HTML。

清单部分从上一版 HTML 里搬（内容已经逐条核过 file:line），只是折起来 ——
先看图，要抠某一条再展开。
"""
import io
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "logs", "flow_v1_backup.html")
OUT = os.path.join(ROOT, "deliverables", "AI值守-处理流程图-1213.html")
LANES = [os.path.join(ROOT, "logs", n) for n in
         ("flow_lane1.svg", "flow_lane2.svg", "flow_lane3.svg")]

CSS_EXTRA = """
  .lane{margin-top:26px;background:#fff;border:1px solid var(--line);border-radius:6px;padding:16px 18px}
  .lane h2{margin:0 0 4px;font-size:16.5px}
  .lane h2 .no{color:#9aa6b4;font-weight:400;margin-right:8px}
  .lane .lead{color:var(--sub);font-size:12.5px;margin:0 0 12px}
  .canvas{overflow-x:auto;background:#fbfcfd;border:1px solid var(--line);border-radius:5px;padding:8px}
  .flow-svg{display:block;min-width:1180px;width:100%;height:auto}
  .flow-svg text{font-family:inherit}
  .flow-svg .ntitle{font-size:13px;font-weight:600;fill:#1c2024}
  .flow-svg .nbody{font-size:11.5px;fill:#5a6470}
  .flow-svg .ntag{font-size:11px;font-weight:600}
  .flow-svg .elabel{font-size:10.5px;fill:#8b96a2}
  details{margin-top:14px;border:1px solid var(--line);border-radius:5px;background:#fff;padding:0 14px}
  details > summary{cursor:pointer;font-size:13.5px;font-weight:600;padding:10px 0;color:var(--ink)}
  details[open]{padding-bottom:8px}
  section{margin-top:14px;border:none;background:transparent;padding:0}
  .blk{border-top:1px solid var(--line);padding:12px 0 10px}
  .blk > h3{margin:0 0 8px;font-size:13.5px;color:var(--ink)}
  .blk > h3 small{font-weight:400;color:var(--sub);margin-left:8px}
  ul.rows{list-style:none;margin:0;padding:0}
  ul.rows li{display:grid;grid-template-columns:196px 1fr 118px;gap:10px;padding:6px 0;
    border-bottom:1px dotted #e8ecf1;font-size:13px}
  ul.rows li:last-child{border-bottom:none}
  .br{font-weight:600}
  .src{color:#8b96a2;font-size:11.5px;text-align:right;white-space:nowrap}
  .out{color:var(--sub)}
  .out em{font-style:normal;color:var(--ink);font-weight:600}
  .pill{font-size:11px;padding:0 6px;border:1px solid var(--line);border-radius:3px;
    color:var(--sub);margin-left:6px;white-space:nowrap}
  .flow{margin:6px 0 2px;padding:10px 12px;background:#fbfcfd;border:1px solid var(--line);
    border-radius:5px;font-size:12.5px;color:var(--sub)}
  .flow b{color:var(--ink)}
  .note{margin:10px 0 14px;padding:10px 12px;border-left:3px solid var(--word);background:#fdfaf3;
    font-size:12.5px;color:#5f5236}
  table.status{width:100%;border-collapse:collapse;margin:2px 0 14px;font-size:12.5px}
  table.status th,table.status td{border:1px solid var(--line);padding:6px 8px;text-align:left;vertical-align:top}
  table.status th{background:#f3f5f8;font-weight:600}
  .tag{display:inline-block;font-size:11.5px;padding:0 6px;border-radius:3px;
    border:1px currentColor;margin-right:2px}
  .tag.m{color:var(--model)} .tag.c{color:var(--code)} .tag.w{color:var(--word)} .tag.z{color:var(--zero)}
  footer{margin-top:20px;color:#8b96a2;font-size:11.5px}
  @media (max-width:900px){ul.rows li{grid-template-columns:1fr;gap:2px}.src{text-align:left}}
  @media print{.canvas{overflow:visible} details{display:block} details > summary{display:none}}
"""

HEAD = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>AI 值守 · 两个接口的分支流程图（12-13）</title>
<style>
  :root{--ink:#1c2024; --sub:#5a6470; --line:#d8dee6; --bg:#f6f7f9;
        --model:#2f6fb5; --code:#2f7d5b; --word:#9a6b12; --zero:#6b5296; --out:#3a4148; --gap:#b4483f}
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--ink);
    font:14px/1.65 "Microsoft YaHei","PingFang SC","Noto Sans CJK SC",system-ui,sans-serif}
  .wrap{max-width:1280px;margin:0 auto;padding:22px 20px 80px}
  header{background:#fff;border:1px solid var(--line);border-radius:6px;padding:16px 18px}
  h1{margin:0 0 6px;font-size:20px}
  .meta{color:var(--sub);font-size:12.5px}
  .meta b{color:var(--ink);font-weight:600}
  .legend{display:flex;flex-wrap:wrap;gap:16px;margin-top:12px;padding-top:12px;
    border-top:1px dashed var(--line);font-size:12.5px;color:var(--sub)}
  .sw{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:5px;vertical-align:1px}
""" + CSS_EXTRA + """
</style>
</head>
<body>
<div class="wrap">
<header>
  <h1>AI 值守 · 两个接口的分支流程图</h1>
  <div class="meta">
    代码指纹 <b>221ea2355904</b>（已发 ECS）　提交 <b>b6985601</b>　提示词 <b>93b48d654ba2</b> · 12274 字　
    开关 <b>ALARM_INTENT_V2=1</b> · <b>ALARM_SLOT_FLOW=0</b> · <b>ALARM_SAY_LLM=0</b>　出稿 <b>2026-12-13</b>
  </div>
  <div class="legend">
    <span><span class="sw" style="background:var(--model)"></span>模 —— 模型答的那一格，代码只校验形状</span>
    <span><span class="sw" style="background:var(--code)"></span>码 —— 代码算的（算术、几何、逐字比对）</span>
    <span><span class="sw" style="background:var(--word)"></span>表 —— 字表命中（封闭词表，不做语义判断）</span>
    <span><span class="sw" style="background:var(--zero)"></span>零 —— 不打模型的快速屏</span>
    <span><span class="sw" style="background:var(--out)"></span>屏 —— 对外那一屏</span>
    <span><span class="sw" style="background:var(--gap)"></span>缺 —— 现在还没接上的</span>
    <span>虚线 = 这条今天不发生，标出来是为了别把它当成已接</span>
  </div>
</header>
"""

BODY = """
<div class="lane">
  <h2><span class="no">图一</span>接口一：一句话进来，走到哪一屏</h2>
  <p class="lead">竖着读是主干（① → ⑪），往右发散的是出口。框右上角那个字是这一格的判据落在谁身上。</p>
  <!--SVG1-->
</div>

<div class="lane">
  <h2><span class="no">图二</span>换轮、重放与收口：会话这一圈怎么关</h2>
  <p class="lead">「换个话题」和模型答的 end_topic 汇到同一把尺子上；答「不用」不发新屏，读的是上一屏存进任务行的那份。</p>
  <!--SVG3-->
</div>

<div class="lane">
  <h2><span class="no">图三</span>接口二：一帧报警图依次过哪几刀</h2>
  <p class="lead">主干横着走；往下掉的是分支与今天还不发生的那两格。</p>
  <!--SVG2-->
</div>
"""


def main():
    src = io.open(SRC, encoding="utf-8").read()
    body = src[src.index("<section id=\"lane1\""):src.index("</div>\n</body>")]
    # 每张清单折起来，标题用原来的 h2
    parts = re.split(r"(?=<section id=)", body)
    folded = []
    for part in parts:
        if not part.strip():
            continue
        m = re.match(r'<section id="([^"]+)">\s*<h2>(.*?)</h2>', part, re.S)
        title = re.sub(r"<[^>]+>", "", m.group(2)).strip() if m else "附录"
        inner = part[part.index("</h2>") + 5:part.rindex("</section>")] if m else part
        folded.append("<details>\n<summary>%s</summary>\n%s\n</details>" % (html_escape(title), inner))
    svgs = [io.open(p, encoding="utf-8").read() for p in LANES]
    out = HEAD + BODY
    out = out.replace("<!--SVG1-->", '<div class="canvas">' + svgs[0] + "</div>")
    out = out.replace("<!--SVG2-->", '<div class="canvas">' + svgs[1] + "</div>")
    out = out.replace("<!--SVG3-->", '<div class="canvas">' + svgs[2] + "</div>")
    out += ('\n<div class="lane">\n<h2><span class="no">附录</span>逐分支清单（图上每个框展开）</h2>\n'
            '<p class="lead">每条带 file:line；判据标了是模型答的、代码算的还是字表命中。</p>\n'
            + "\n".join(folded) + "\n</div>\n"
            '<footer>框与连线由 devtools/make_flow_svg.py 生成，改流程时改那个脚本再重跑，'
            '图不会和代码漂。</footer>\n</div>\n</body>\n</html>\n')
    io.open(OUT, "w", encoding="utf-8", newline="").write(out)
    print("written", OUT, len(out))
    return 0


def html_escape(s):
    import html as _h
    return _h.escape(s)


if __name__ == "__main__":
    raise SystemExit(main())
