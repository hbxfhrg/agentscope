# -*- coding: utf-8 -*-
"""把两个接口的分支画成流程图（生成内嵌 SVG）。

为什么用脚本而不是手写 SVG 坐标：分支有四十多个，连线一多，手写的 x/y 一定会撞；
脚本只吃「第几列第几行 + 折线怎么走」，坐标、折点和箭头由它算。
排布约定：出口屏放在它来源的正上方或正下方一格，且中间那格留空 —— 竖线才不穿过别的框。

跑法（项目根）：
    .venv/Scripts/python.exe devtools/make_flow_svg.py
    .venv/Scripts/python.exe devtools/assemble_flow_html.py
"""
import html
import io
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "logs")

CELL_W, CELL_H = 250, 104
BOX_W, BOX_H = 224, 82
OX, OY = 26, 40

KIND_COLOR = {
    "model": "#2f6fb5",
    "code": "#2f7d5b",
    "word": "#9a6b12",
    "zero": "#6b5296",
    "out": "#3a4148",
    "gap": "#b4483f",
}
KIND_TAG = {"model": "模", "code": "码", "word": "表", "zero": "零", "out": "屏", "gap": "缺"}


def _wrap(text, width):
    lines, cur, w = [], "", 0
    for ch in text:
        cw = 2 if ord(ch) > 0x2E80 else 1
        if ch == "\n" or w + cw > width:
            lines.append(cur)
            cur, w = "", 0
            if ch == "\n":
                continue
        cur += ch
        w += cw
    if cur:
        lines.append(cur)
    return lines


class Lane:
    def __init__(self, cols, rows, title):
        self.cols, self.rows, self.title = cols, rows, title
        self.nodes, self.edges = {}, []

    def node(self, nid, col, row, title, body="", kind="code", h=BOX_H, w=BOX_W):
        self.nodes[nid] = {"id": nid, "x": OX + col * CELL_W, "y": OY + row * CELL_H,
                           "w": w, "h": h, "title": title, "body": body, "kind": kind}
        return self

    def edge(self, a, b, label="", style="h", dash=False):
        self.edges.append({"a": a, "b": b, "label": label, "style": style, "dash": dash})
        return self

    def svg(self):
        W = OX * 2 + self.cols * CELL_W
        H = OY * 2 + self.rows * CELL_H + 10
        p = ['<svg viewBox="0 0 %d %d" xmlns="http://www.w3.org/2000/svg" role="img" '
             'aria-label="%s" class="flow-svg">' % (W, H, html.escape(self.title, quote=True))]
        p.append('<defs><marker id="ah" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" '
                 'markerHeight="7" orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" '
                 'fill="#7a8492"/></marker></defs>')
        for e in self.edges:
            a, b = self.nodes[e["a"]], self.nodes[e["b"]]
            if e["style"] == "h":
                x1, y1 = a["x"] + a["w"], a["y"] + a["h"] / 2
                x2, y2 = b["x"], b["y"] + b["h"] / 2
                mid = (x1 + x2) / 2 if x2 > x1 else x1 + 26
                d = "M%.0f,%.0f L%.0f,%.0f L%.0f,%.0f L%.0f,%.0f" % (x1, y1, mid, y1, mid, y2, x2, y2)
                lx, ly = mid + 4, (y1 + y2) / 2 - 3
            else:
                if b["y"] + b["h"] <= a["y"]:          # 目标在上方：源顶 → 目标底
                    x1, y1, x2, y2 = a["x"] + a["w"] / 2, a["y"], b["x"] + b["w"] / 2, b["y"] + b["h"]
                else:                                   # 目标在下方：源底 → 目标顶
                    x1, y1, x2, y2 = a["x"] + a["w"] / 2, a["y"] + a["h"], b["x"] + b["w"] / 2, b["y"]
                mid = (y1 + y2) / 2
                d = "M%.0f,%.0f L%.0f,%.0f L%.0f,%.0f L%.0f,%.0f" % (x1, y1, x1, mid, x2, mid, x2, y2)
                lx, ly = x1 + 5, mid - 4
            dash = ' stroke-dasharray="5 4"' if e["dash"] else ""
            p.append('<path d="%s" fill="none" stroke="#9aa6b4" stroke-width="1.4"%s '
                     'marker-end="url(#ah)"/>' % (d, dash))
            if e["label"]:
                p.append('<text x="%.0f" y="%.0f" class="elabel">%s</text>'
                         % (lx, ly, html.escape(e["label"])))
        for n in self.nodes.values():
            c = KIND_COLOR[n["kind"]]
            p.append('<g class="node"><rect x="%.0f" y="%.0f" width="%.0f" height="%.0f" rx="5" '
                     'fill="#fff" stroke="%s" stroke-width="1.3"/>' % (n["x"], n["y"], n["w"], n["h"], c))
            p.append('<rect x="%.0f" y="%.0f" width="4" height="%.0f" fill="%s"/>'
                     % (n["x"], n["y"], n["h"], c))
            p.append('<text x="%.0f" y="%.0f" class="ntitle">%s</text>'
                     % (n["x"] + 12, n["y"] + 19, html.escape(n["title"])))
            p.append('<text x="%.0f" y="%.0f" class="ntag" fill="%s">%s</text>'
                     % (n["x"] + n["w"] - 26, n["y"] + 19, c, KIND_TAG[n["kind"]]))
            for i, line in enumerate(_wrap(n["body"], 30)[:4]):
                p.append('<text x="%.0f" y="%.0f" class="nbody">%s</text>'
                         % (n["x"] + 12, n["y"] + 36 + i * 14, html.escape(line)))
        p.append("</svg>")
        return "\n".join(p)


def lane1():
    L = Lane(6, 7, "接口一主干")
    L.node("o_run", 0, 0, "running", "wait_secs 到点转异步\n带 task_id 与排队三格", "out", h=68)
    L.node("in", 0, 1, "① 入参 / 额度", "按家按分钟计\n挡在登记之前", "zero", h=68)
    L.node("sess", 0, 2, "② 会话与语种", "取上一行、判 resume\nlang 沿用链", "code", h=68)
    L.node("fast", 0, 3, "③ 七类零调用屏", "重新开始 / 撤销 / 摘数量\n改哪儿 / 三格点齐\n已保存重放 / 逐格下一格", "zero", h=76)
    L.node("pre", 0, 4, "④ 打模型前的闸", "空文本、换轮答案轮、轮次上限\n法务、跨屏去重、无内容\n操作类、问句只答不存", "word", h=76)
    L.node("o_unsup", 0, 6, "unsupported", "做不到 + alternatives\nconfig 沿用上一份不清空", "out", h=68)
    L.node("model", 1, 4, "⑤ 模型一次", "understand\n结构化 + intent 那几格", "model", h=68)
    L.node("wash", 2, 4, "⑥ 洗格子", "三个依据必须能在原话里\n找到字面；对不上整份退 unknown", "code", h=68)
    L.node("fam", 3, 3, "⑦ 族处理：落结果状态", "被推开 → 门开着\n停了 → 停止运转\n被拿走 → 不在（确认屏念它）", "model", h=76)
    L.node("route", 3, 5, "⑧ 方向路由", "intent_decision 查表\nas_is / ask / adjacent / fanout", "code", h=68)
    L.node("gap1", 3, 6, "fanout 没有落点", "档位算得出，流程里没人读\n今天靠抽取那条规则兜", "gap", h=68)
    L.node("o_clarify", 4, 1, "clarify", "追问屏：问句 + 可点那排\n+ 本屏语言那一版 display", "out", h=68)
    L.node("scope", 4, 3, "⑨ 还差哪一格", "一次只问一格：区域 › 对象\n› 写法 › 哪一块 › 数量", "code", h=76)
    L.node("time", 4, 5, "⑩ 时段那一格", "代称窗、否定代称填补集\n只说半边接当天边界\n「全天」存空表不存伪窗", "word", h=76)
    L.node("o_confirm", 5, 1, "pending_confirm", "复述五格 + 改哪儿三条", "out", h=68)
    L.node("confirm", 5, 3, "⑪ 确认那一步", "确认 → 落库\n驳回 → CANCELED\n别的句子 → 重挂两选项", "code", h=76)
    L.node("o_saved", 5, 4, "saved", "落库，映射清单只在这屏给", "out", h=68)

    L.edge("in", "sess", "", "v")
    L.edge("sess", "fast", "", "v")
    L.edge("fast", "pre", "没命中", "v")
    L.edge("pre", "model", "没命中")
    L.edge("model", "wash")
    L.edge("wash", "fam")
    L.edge("wash", "route")
    L.edge("fam", "scope")
    L.edge("route", "time")
    L.edge("route", "gap1", "", "v", dash=True)
    L.edge("time", "scope", "问完", "v")
    L.edge("scope", "confirm")
    L.edge("scope", "o_clarify", "挂起", "v")
    L.edge("confirm", "o_confirm", "挂起", "v")
    L.edge("confirm", "o_saved", "跑完", "v")
    L.edge("pre", "o_unsup", "命中即回", "v")
    L.edge("in", "o_run", "超时", "v")
    return L


def lane2():
    L = Lane(7, 5, "接口二：一帧过哪几刀")
    L.node("gate", 1, 0, "出站地址闸", "拒私网 / 回环 / 100.100/16\n域名解析出的每个 IP 都判", "code", h=72)
    L.node("recv", 0, 2, "① 收单", "event_id 作幂等键\n带回调或 wait=0 只回回执", "zero", h=72)
    L.node("fetch", 1, 2, "② 取图", "我方下载转 base64\n不跟重定向、封顶 8MB", "code", h=72)
    L.node("imgerr", 1, 4, "IMAGE_UNAVAILABLE", "401/403/404/超时/空字节\n各有各的句，不静默重试", "out", h=72)
    L.node("perc", 2, 2, "③ 感知一次", "追加三段：规则命中\n区域下标、点名坐标", "model", h=72)
    L.node("retry", 3, 0, "非法输出回灌", "至多 3 遍，带上一遍原因\n主档不通换备用档一次", "code", h=72)
    L.node("tiles", 2, 4, "双目四目：今天不切", "frame_layout 照收照存\n切片层在 tiles.py 没接回", "gap", h=72)
    L.node("valid", 3, 2, "④ 校验", "坐标只有 0~1，越界丢框\n下标越界剔除", "code", h=72)
    L.node("region", 4, 2, "⑤ 区域三去向", "中心点在块内 = in\n全在外 = outside\n没给下标 = 判不了", "code", h=76)
    L.node("win", 5, 0, "⑥ 时段（全归代码）", "三态：判不了 ≠ 不命中\n跨天凌晨归窗起点那天", "code", h=72)
    L.node("hit", 5, 2, "⑦ 命中", "模型答过的按模型；依据不在\n报出的事件里就不命中\n「快递不在」当正经事件名", "model", h=76)
    L.node("sugg", 6, 2, "⑧ 建议与风险句", "勿扰与时窗不压 focus 命中\n推断类 / 低置信 / 换词才挂句", "code", h=72)
    L.node("cb", 6, 4, "⑨ 投递与取消", "投之前再过一次出站闸\nHMAC 签名；投满只标投递失败\n取消是协作式（心跳续约）", "code", h=76)

    L.edge("recv", "fetch")
    L.edge("fetch", "gate", "", "v")
    L.edge("fetch", "imgerr", "取不到", "v")
    L.edge("fetch", "perc")
    L.edge("perc", "retry")
    L.edge("perc", "valid")
    L.edge("valid", "region")
    L.edge("region", "hit")
    L.edge("hit", "win", "", "v")
    L.edge("hit", "sugg")
    L.edge("sugg", "cb", "", "v")
    L.edge("valid", "tiles", "", "v", dash=True)
    return L


def lane3():
    L = Lane(6, 5, "换轮、重放与收口")
    L.node("said", 0, 1, "这句说「换个话题」", "中文尺子命中；外语那句\n等模型那一格判", "word", h=68)
    L.node("model", 0, 3, "模型答 end_topic", "且这句没带新需求\n（对着上一轮草稿比新增事件）", "model", h=68)
    L.node("pass", 1, 0, "不问，按新需求走", "这一会话本来就是空的", "out", h=68)
    L.node("had", 1, 2, "这一轮说过内容吗", "事件 / 区域 / 时段 / 生效日\n任一非空", "code", h=68)
    L.node("ask", 2, 2, "挂「要开始下一轮吗」", "两个按钮，零调用", "out", h=68)
    L.node("yes", 3, 0, "答「可以 / 开始下一轮」", "换新会话号 + 空草稿\n带「上一轮这条没保存」", "word", h=68)
    L.node("no", 3, 3, "答「不用 / 继续这条」", "读上一屏存进任务行的信封\n原样回放，只换会话号与耗时", "zero", h=68)
    L.node("cap", 4, 2, "问到第 8 轮还没齐", "按类别收口一句 NEED_MORE_INFO\n上限 0 = 不限", "code", h=68)
    L.node("expire", 4, 4, "挂起没人答", "后台按天关成 canceled\n关后再发就当新会话", "code", h=68)
    L.node("again", 5, 3, "已保存的会话再点确认", "读 confirm_save 那份正文重发\n不重跑任何一步", "zero", h=68)

    L.edge("said", "had")
    L.edge("model", "had")
    L.edge("had", "pass", "没有", "v")
    L.edge("had", "ask", "有")
    L.edge("ask", "yes", "是")
    L.edge("ask", "no", "否")
    L.edge("ask", "cap", "还没表态")
    L.edge("cap", "expire", "", "v", dash=True)
    L.edge("no", "again")
    return L


def main():
    for name, lane in (("flow_lane1.svg", lane1()), ("flow_lane2.svg", lane2()),
                       ("flow_lane3.svg", lane3())):
        io.open(os.path.join(OUT, name), "w", encoding="utf-8", newline="").write(lane.svg())
        print(name, len(lane.nodes), "boxes", len(lane.edges), "edges")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
