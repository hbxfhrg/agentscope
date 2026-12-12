# -*- coding: utf-8 -*-
"""引导达成度量尺：那一格「期望结果」是**教客户把预警设准**的动作，不是文案模板。

他这句把方向纠正了：「那个回传『快递出现』才是重点，界面上会完成确认动作」——
所以验收看的不是话像不像，而是这一屏有没有把客户往下一步推。

四条要素（都能从回包里判，不靠人读）：

| 要素 | 判什么 |
| --- | --- |
| **A 说清了为什么判不了/不准** | 屏上出现**画面层**的因果（一张画面 / 前后 / 看不到 / 量不出 / 没标定 / 目标小…），且不出现内部记号与排期话 |
| **B 给出去的那条写法是具体的** | 落库的或可点的那条写法里，至少一条带对象/地点（「门口出现人员」算，光「人员出现」不算） |
| **C 教了一个设准的动作** | 先框区域 / 拆成几条分开设 / 这条按疑似要人工看一眼 / 时段收窄 —— 四类里出现任一类 |
| **D 一步能收尾** | 有点得动的出路（12-12 已验：回传「快递出现」→ 落进 `focus_events` 并接着问下一格），或这一屏已在待确认/已保存 |

**要素不是每条屏都全要**：直接设回显那一屏不该出现「为什么做不到」（那是 A 不适用），
而「做不到 + 给替代」那一屏没有 A 就是不及格。该要哪几条，用宏视自己写的「系统动作」那一格定，
见 :data:`REQUIRED`。`话术相似度` 只当参考列。
"""
import collections
import csv
import io
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from devcase_rerun import EXCLUDED  # noqa: E402  「剔除」那一档的定义只放一份

REASON_WORDS = ("一张画面", "单张", "前后两", "前后两张", "对比前后", "看不到", "看不出",
                "认不出", "量不出", "判不了", "没标定", "目标小", "光线", "画面远", "遮挡",
                "不采集声音", "没有对应", "听不出", "是个范围", "没法保证", "没法承诺",
                "没内容", "没有可识别", "判不出", "要判断位置")
BAD_WORDS = ("判点", "留痕", "降级", "近似说法", "归一", "扇出", "回灌", "等我们加",
             "得等我们", "还没做", "兜底", "口径：", "转写")
GUIDE_ACTIONS = (
    ("框区域", ("框出", "框一块", "框好", "圈一块", "圈出", "画面上框", "框选")),
    ("拆几条", ("拆开", "分开设", "两条", "分成", "各设一条", "分两条")),
    ("按疑似", ("疑似", "线索", "人工看一眼", "复核", "可能看错", "看不准", "会看错")),
    ("收时段", ("几点到几点", "时间段", "全天", "收窄", "只管某", "哪几天")),
    ("找客服", ("找客服", "联系客服", "客服确认")),
)
GENERIC = ("人员出现", "人员进入", "人员离开", "车辆出现", "车辆离开", "宠物出现",
           "包裹出现", "火焰出现", "烟雾出现", "人出现", "东西出现", "目标出现")
PLACE_WORDS = ("门口", "店内", "店里", "车间", "院子", "鱼塘", "收银", "货架", "仓库",
               "走廊", "楼道", "车位", "加油", "卧室", "客厅", "围栏", "畜栏", "鱼缸",
               "后门", "窗", "仓", "区", "这块", "这片")

#: 宏视那格「系统动作」→ 这一屏**必须**有哪几条要素（没列上的要素不计分，避免误伤）
REQUIRED = {
    "不做（拒绝+给替代）": ("A", "B", "D"),
    "部分可做（降级设+说明）": ("A", "B", "C", "D"),
    "追问后设（问清再设）": ("A", "C", "D"),
    "直接设（回显确认）": ("B", "D"),
    "转系统侧（引导找客服）": ("A", "C", "D"),
    "输入引导（无效输入）": ("C", "D"),
}
RE_ACTION = re.compile(r"系统动作[：:]\s*([^|；;]+)")


def screen(row):
    return " ".join(str(row.get(k) or "") for k in
                   ("屏上原句", "确认句", "屏上追问", "note", "追问"))


def pool(row):
    """这一屏给出去的写法：落库的 + 可点的。"""
    got = []
    for key in ("输出标签", "推荐标签", "屏上候选"):
        for x in re.split(r"、", str(row.get(key) or "")):
            x = re.sub(r"^（勿扰）", "", x.strip())
            x = re.sub(r"（.*?）$", "", x).strip()
            if x and x not in got:
                got.append(x)
    return [g for g in got if g]


def action_of(row):
    m = RE_ACTION.search(str(row.get("期望结果") or ""))
    return m.group(1).strip() if m else ""


#: 算"具体"时不算数的通用尾与客套话（这些字出现在几乎每条写法/原话里，匹配上不代表贴原话）
STOP_BIGRAMS = ("提醒", "醒我", "告诉", "诉我", "设置", "就提", "知我", "不要", "不用", "麻烦",
                "帮我", "一个", "这次", "如果", "可以", "我们", "这边")
#: 写法里的这些尾巴剥掉再看对象词（「牛倒地」看「牛倒」，「门口出现人员」看「门口人员」）
TAIL_WORDS = ("出现", "进入", "离开", "活动", "靠近", "停下", "通知", "报警")


def bigrams(text):
    body = re.sub(r"\s+", "", str(text or ""))
    return {body[i:i + 2] for i in range(len(body) - 1)}


#: 这些是"改哪儿"那一排的动作按钮与时间候选，**不是事件写法** —— 拿它们比"具体不具体"是量错东西
#: （12-12 眼看在照出来的：A-017/A-019/S-010/S-031 这几行就是被它们污染成"缺 B"的）
NOT_A_LABEL = ("换个时间段", "改检测区域", "换个事件说法", "先不设，我就问问", "全天",
               "不区分区域（整个画面都管）", "我先在画面上圈一块", "每天24小时")
#: 单字对象词：「羊出现」保住的是客户说的「羊」，一个字的对象也算贴原话
ONE_CHAR_OBJECTS = ("羊", "牛", "狗", "猫", "猪", "马", "鸡", "鸭", "人", "车", "鱼", "门", "窗",
                    "货", "件", "梯", "池", "塘", "箱")


def is_specific(label, said):
    """这条写法是不是**贴着客户原话**：与原话有共同双字片段（客套话除外），
    或带了客户说过的地点/单字对象。

    别用 `[一-龥]{2,4}` 切片去比 —— 非重叠切片会把「牛倒在地里」切成「牛倒在」「地里」，
    于是「牛倒地」永远匹配不上，一整批句子被误判成"写法不具体"（12-12 第一版就栽在这，
    缺 B 一度报成 108 句，修完尺子是 82）。
    """
    text = str(label or "")
    body = str(said or "")
    if any(p in text for p in PLACE_WORDS if p in body):
        return True
    stem = text
    for tail in TAIL_WORDS:
        stem = stem.replace(tail, "")
    if any(w in stem for w in ONE_CHAR_OBJECTS if w in body):
        return True
    shared = bigrams(stem) & (bigrams(body) - set(STOP_BIGRAMS))
    return bool(shared)


def labels_only(row):
    """池子里只留**事件写法**：动作按钮与时间候选不参与 B 的判定。"""
    return [p for p in pool(row) if not any(n in p for n in NOT_A_LABEL)]


def grade_row(row):
    said = str(row.get("输入文本") or "")
    text = screen(row)
    opts = pool(row)
    st = str(row.get("业务状态") or "")
    act = action_of(row)
    a = bool(any(w in text for w in REASON_WORDS)) and not any(w in text for w in BAD_WORDS)
    specific = [o for o in labels_only(row) if o not in GENERIC and is_specific(o, said)]
    b = bool(specific)
    # 单独一问：**默认落进草稿/排在最前**的那条，是不是贴原话的那条。
    # B 只回答"池子里有没有更贴的"，回答不了"选没选它"—— 12-12 就是靠这一列才发现两回事的
    lab = labels_only(row)
    first = (re.split("、", str(row.get("输出标签") or ""))[0].strip() or (lab[0] if lab else ""))
    default_ok = "是" if (first and is_specific(first, said)) else ("否" if first else "（没给写法）")
    c_hits = [name for name, roots in GUIDE_ACTIONS if any(r in text for r in roots)]
    c = bool(c_hits)
    d = bool(opts) or st in ("pending_confirm", "saved")
    got = {"A": a, "B": b, "C": c, "D": d}
    need = REQUIRED.get(act, ("A", "B", "C", "D"))
    hit = [k for k in need if got[k]]
    miss = [k for k in need if not got[k]]
    return {"宏视标的系统动作": act or "（没标）",
            "该屏要求": "+".join(need),
            "要素达成": "+".join(hit) or "无",
            "缺": "+".join(miss) or "—",
            "引导达成": "齐" if not miss else ("缺 %d 条" % len(miss)),
            "默认那条贴原话": default_ok,
            "教的哪几类": "、".join(c_hits),
            "具体写法": "、".join(specific[:3])}


def measure(rows):
    out, dist, miss, defok = [], collections.Counter(), collections.Counter(), collections.Counter()
    for r in rows:
        g = grade_row(r)
        out.append({**r, **g})
        dist[g["引导达成"]] += 1
        defok[g["默认那条贴原话"]] += 1
        if g["缺"] != "—":
            for k in g["缺"].split("+"):
                miss[k] += 1
    return out, {"达成": dict(dist), "最常缺": dict(miss.most_common()),
                 "默认写法": dict(defok), "句数": len(rows)}


def main(argv):
    src = argv[1] if len(argv) > 1 else os.path.join(ROOT, "logs", "devcase_rerun_1212.csv")
    all_rows = list(csv.DictReader(io.open(src, encoding="utf-8-sig")))
    # 同 `talk_gap.py`：说明文字那几行不进分母，命令行读数要和出表那页对得上
    rows = [r for r in all_rows if r.get("是否一样") != EXCLUDED]
    _, agg = measure(rows)
    print("引导达成度 · %d 句（另有 %d 行剔在统计外）（按宏视那格自己标的「系统动作」定该屏要哪几条）"
          % (agg["句数"], len(all_rows) - len(rows)))
    print("  达成情况：%s" % agg["达成"])
    print("  最常缺的要素：%s（A=说清为什么判不了 B=写法具体 C=教设准的动作 D=一步收尾）" % agg["最常缺"])
    for act in sorted({action_of(r) for r in rows}):
        sub = [r for r in rows if action_of(r) == act]
        full = sum(1 for r in sub if grade_row(r)["引导达成"] == "齐")
        print("  %-22s %2d 句 · 全齐 %2d = %3.0f%%" % (act or "（没标）", len(sub), full,
                                              100.0 * full / len(sub)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
