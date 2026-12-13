# -*- coding: utf-8 -*-
"""把洗过的重读表（`logs/devcase_rerun_1213.csv`）排成给人评的 xlsx（对照页 + 汇总页）。

汇总页里所有**计数**都从表里现算，不再手写数字 —— 12-12 那版有几行说明文字（「6 条被拒」
而表里是 4 条）就是这么飘掉的。表本身的清洗在 `devtools/rerun_clean.py`，判档尺子只有一份。
"""
import csv
import io
import json
import os
import sys

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from guidance import REQUIRED as REQUIRED_FOR   # noqa: E402
from guidance import action_of, grade_row   # noqa: E402
from guidance import measure as guide_measure   # noqa: E402  引导达成度（验收列）
from talk_gap import extras, measure   # noqa: E402  话术量尺与这张表同一个出处

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# 12-13 那版 = 12-12 同一批读数经 `devtools/rerun_clean.py` 洗过（剔说明文字 + 更正过期期望列）；
# 1212 那份原始批次表留着做前后对比，别覆盖
SRC = os.environ.get("RERUN_SRC") or os.path.join(ROOT, "logs", "devcase_rerun_1213.csv")
STAMP = os.environ.get("RERUN_STAMP", "（未传）")
OUT = os.environ.get("RERUN_OUT") or os.path.join(ROOT, "deliverables", "AI值守-DEV用例重跑-开新链路-1213.xlsx")
GREY_FILL = PatternFill("solid", fgColor="E7E6E6")

HEAD_FILL = PatternFill("solid", fgColor="1F3864")
HEAD_FONT = Font(color="FFFFFF", bold=True, size=11)
BAD_FILL = PatternFill("solid", fgColor="FCE4D6")
WIDTHS = {"用例": 15, "输入文本": 30, "输出标签": 26, "推荐标签": 22, "屏上候选": 20,
          "屏上原句": 40, "确认句": 34, "note": 40, "期望结果": 56, "期望判定": 10,
          "业务状态": 13, "是否一样": 10, "判定依据": 24,
          "话术档位": 9, "话术相似度": 11, "话术判据": 30,
          "宏视标的系统动作": 18, "该屏要求": 11, "要素达成": 12, "缺": 9,
          "引导达成": 10, "教的哪几类": 14, "具体写法": 24}

#: 被剔掉的行（`是否一样=剔除`）：宏视把「这一条要测什么」写进了 输入「…」 那一格，
#: 抓出来的不是客户会打的句子。判据在 `devtools/devcase_rerun.py` 的 `PSEUDO_RE`，
#: 这里只负责把它们排到表尾、不进任何统计。
from devcase_rerun import EXCLUDED, FIX_PREFIX  # noqa: E402

BAD_HEADLINE = ("结论不变：没有一条是「装了方向相反的规则」，全是「该说破的没说破」"
                "或「把客户的话解释多了」")
#: 每条不一致的定性，唯一的出处（汇总页和 1213 待定清单都读这份，别在两处各写一版）。
#: `BAD_TAGS` 是清单页那一列要的四字标签，只放定性、不放理由。
BAD_TAGS = {
    "TC-CORP-N-077": "我方缺陷", "TC-CORP-N-018": "口径待定", "TC-CORP-N-050": "口径待定",
    "TC-CORP-N-083": "我方缺陷", "TC-CORP-S-002": "已按结果态生效", "TC-CORP-S-063": "已按结果态生效",
    "TC-CORP-S-085": "已按结果态生效", "TC-CORP-N-026": "待复算",
}
BAD_NOTES = {
    "TC-CORP-N-077": "我方缺陷：跨设备联动那句没命中（判据认「去重/重复报」这类词，这句说的是"
                     "「那边看到…这台也报」）。这族该进判点表，是 S5 那三行之外要补的第四行",
    "TC-CORP-N-018": "口径待定：我方设的勿扰「人员出现」≈宏视自己给的替代方案之一（少时段限定），"
                     "但没说「家里人认不出」也没问要不要就走 —— 要么先说破再给按钮，"
                     "要么承认「笼统勿扰」这条按 12-10 设计直接设",
    "TC-CORP-N-050": "口径待定：撞上 12-08 定的「所有事件扇出」。扇出＝替客户选了全部；"
                     "宏视要的是把选择交回去（列清单选一个）。泛词到底走扇出还是走点选，要一句决定",
    "TC-CORP-N-083": "我方能自己接住，不用等宏视：句首「按住说」和没闭合的引号就是文字形状里的信号，"
                     "认这个形状就能引导打字，不需要宏视新加来源字段",
    #: 这三行 12-12 那批读数是「判不了、只给替代」；12-13 真模型实测（每句两轮 + 三遍同态底噪）
    #: 已按语义推导的结果态落上，无 unsupported、无「替代再选」。表体计数仍按 12-12 那批不动。
    "TC-CORP-S-002": "已按结果态生效：12-12 那批屏上是「倒塌要对比前后两张画面判不了」+ 只把「货物倒塌」"
                     "放在出路按钮；12-13 实测这句直接落「货物倒塌」进规则（按语义推结果态那条口径）。"
                     "本表计数未动，这一行要到下一批重跑才会从名单里收掉",
    "TC-CORP-S-063": "已按结果态生效：12-13 实测这句直接落「消防栓被遮挡」进规则，不再走"
                     "「一张画面判不了」那句；同上，本行计数按 12-12 那批留着",
    "TC-CORP-S-085": "已按结果态生效：12-13 实测这句直接落「卷帘门开启」进规则（同批参照：柜门开了→"
                     "柜门开着、门被打开→门开着）；本行读数还是 12-12 那批的「判不了 + 只给替代」",
    "TC-CORP-N-026": "待复算：屏上没落任何规则、只列了事件候选，按 12-12 改过的判档尺子（读“有没有落"
                     "规则”而不是屏上字面）这一行大概率翻成「一样」；表里没存那格勿扰标记，"
                     "确证要单句复跑，不重跑整表",
}
#: 「离开 / 消失」这一族的形状尺子（12-12 那页手工挑的 6 句，这条尺子回扫 224 句命中同一批）
FAMILY_RE = r"离开|消失|拿走|不见|走了|没人|空了|不在了"


#: 清洗那一步（`devtools/rerun_clean.py`）落的前后读数，出表只引用它，不在这里再数一遍原表
CLEAN_STAT = os.environ.get("RERUN_STAT") or (os.path.splitext(SRC)[0] + "_stat.json")


def said_of(rows_all, case):
    """用例号 → 屏上那句客户原话（汇总页摆名单时用，别再手抄一遍文字，抄一次飘一次）。"""
    for r in rows_all:
        if r["用例"] == case:
            return r.get("输入文本") or ""
    return ""


def main():
    raw = list(csv.DictReader(io.open(SRC, encoding="utf-8-sig")))
    if not raw:
        print("没读到行：", SRC)
        return 1
    # 说明文字那几行不进任何统计（含两把量尺的分母），只排到表尾备查
    all_rows = list(raw)
    raw, tail = [r for r in raw if r["是否一样"] != EXCLUDED], [r for r in raw if r["是否一样"] == EXCLUDED]
    rows, agg = measure(raw)          # 话术档位：参考列（量的是像不像）
    rows, gagg = guide_measure(rows)  # 引导达成度：验收列（量的是有没有把客户往下一步教）
    ex = extras(raw)
    cols = list(rows[0].keys())
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "重跑对照"
    ws.append(cols)
    for idx, name in enumerate(cols, 1):
        cell = ws.cell(row=1, column=idx)
        cell.fill, cell.font = HEAD_FILL, HEAD_FONT
        cell.alignment = Alignment(vertical="center", horizontal="center")
        ws.column_dimensions[get_column_letter(idx)].width = WIDTHS.get(name, 18)
    for r in rows:
        ws.append([r[c] for c in cols])
        line = ws.max_row
        for idx in range(1, len(cols) + 1):
            ws.cell(row=line, column=idx).alignment = Alignment(vertical="top", wrap_text=True)
        if r["是否一样"] == "不一样":
            for idx in range(1, len(cols) + 1):
                ws.cell(row=line, column=idx).fill = BAD_FILL
        if r.get("话术档位") == "C":
            ws.cell(row=line, column=cols.index("话术档位") + 1).fill = BAD_FILL
        if r.get("引导达成") != "齐":
            ws.cell(row=line, column=cols.index("引导达成") + 1).fill = BAD_FILL
    for t in tail:            # 剔掉的行排在表尾：灰色、不打分，理由已经在 `判定依据` 里
        ws.append([t.get(c, "") for c in cols])
        line = ws.max_row
        for idx in range(1, len(cols) + 1):
            cell = ws.cell(row=line, column=idx)
            cell.fill = GREY_FILL
            cell.alignment = Alignment(vertical="top", wrap_text=True)
    ws.freeze_panes = "C2"
    ws.auto_filter.ref = "A1:%s%d" % (get_column_letter(len(cols)), ws.max_row)

    total = len(rows)
    same = sum(1 for r in rows if r["是否一样"] == "一样")
    real_bad = [r for r in rows if r["是否一样"] == "不一样"]
    fixed_rows = [r for r in rows if FIX_PREFIX in (r.get("期望结果") or "")]
    # 清洗记录（前后读数）从 rerun_clean 落的 json 现读；缺了就明说，不写死一个数在这
    clean_stat = json.load(io.open(CLEAN_STAT, encoding="utf-8")) if os.path.exists(CLEAN_STAT) else {}
    before, after = clean_stat.get("修正前", {}), clean_stat.get("修正后", {})
    named_only = clean_stat.get("只剔点名2行", {})
    pseudo_in_diff = [c for c in before.get("diff", []) if c in set(clean_stat.get("剔除", []))]
    fixed_in_diff = [c for c in before.get("diff", []) if c in set(clean_stat.get("期望更正", []))]
    if not clean_stat:
        print("注意：没读到清洗记录 %s，「清洗前后」那一行只能给本表数" % CLEAN_STAT)
    elif sorted(after.get("diff", [])) != sorted(r["用例"] for r in real_bad):
        raise SystemExit("清洗记录与本表不一致名单对不上：%s vs %s"
                         % (sorted(after.get("diff", [])), sorted(r["用例"] for r in real_bad)))
    sm = wb.create_sheet("汇总")
    sm.column_dimensions["A"].width = 34
    sm.column_dimensions["B"].width = 16
    sm.column_dimensions["C"].width = 60
    sm.append(["这一版是什么", "", ""])
    sm.append(["代码口径", STAMP, "整表 %d 行读数同一枚代码、一次跑批（不是两批拼的）；"
                "含刀一（做不到那句改成两句半 + 去排期话）、刀二（降预期那句中性化）、N-075（隔周不再当星期几）"
                % len(all_rows)])
    sm.append(["开关", "ALARM_INTENT_V2=1", "方向判定走判点表（S3 那一刀）；话术层与逐格确认仍默认关"])
    sm.append(["跑的环境", "本机隔离实例 :8013 / :8016", "不打共享库：那边同一句会被另一台旧代码领走（12-11 实测）"])
    sm.append(["用例来源", "《AI值守-测试用例.xlsx · DEV测试记录》",
               "抓「期望判定：能 / 不能 / 有条件能」那 %d 行；其中 %d 行是宏视写在 输入「…」 格里的"
               "测试维度说明，12-13 起按形状剔掉（判据 `devtools/devcase_rerun.py · PSEUDO_RE`）"
               % (len(all_rows), len(tail))])
    sm.append(["这一版相对 12-12 改了什么", "只洗表，没重跑",
               "读数还是 12-12 那一枚代码那一批，未再调用模型。两件事：%d 行说明文字剔出统计；"
               "%d 行（人离开画面 / 车辆离开）期望列按 12-08「人员离开 / 车辆离开是八个标准事件」的现行口径"
               "从「不能」更正为「能」并重算判档（`devtools/rerun_clean.py`，宏视原文保留在 `期望结果` 里）"
               % (len(tail), len(fixed_rows))])
    sm.append([])
    sm.append(["结果", "句数", "说明"])
    sm.append(["抓到 / 有效 / 剔除", "%d / %d / %d" % (len(all_rows), total, len(tail)),
               "剔除那 %d 行排在对照页表尾（灰色），是：「%s」——不进下面任何一个数"
               % (len(tail), "」、「".join(said_of(all_rows, r["用例"]) for r in tail))])
    sm.append(["业务档位一致", same, "%.1f%%（分母 = 有效 %d 句）—— 这只说明「该拒的拒了、该设的设了」，"
               "不代表屏上那句话的说法对" % (100.0 * same / total, total)])
    sm.append(["业务档位不一致", len(real_bad), "名单见下面「按期望档位」那一节"])
    sm.append([])
    sm.append(["话术达标（比的是宏视人工定稿的「话术要点」）", "句数", "判法在 devtools/talk_gap.py，阈值 A≥0.45"])
    sm.append(["A 近似复现", agg["各档"].get("A", 0),
               "措辞接近，或结论短语同族 —— 只有 %.1f%%" % agg["A档比例"]])
    sm.append(["B 方向对、说法不同", agg["各档"].get("B", 0),
               "我们拒了、也给了出路，但不是他们那句（多数是没接上「建议设置为…可以吗？」那个句式）"])
    sm.append(["C 差得远", agg["各档"].get("C", 0), "连方向都没接上，见对照页标橙那几行"])
    for k, note in (("甲方要征询", "宏视那格写了「可以吗？」/「如果您回复可以…」的句子数"),
                    ("我方有征询", "我们屏上三格文字里出现「可以吗/要不要」的句子数"),
                    ("两边都有", "确实是我们在问的"),
                    ("甲方要问而我们没问", "最大的一个结构差：他们要征询、我们直接复述配置"),
                    ("排期上屏", "屏上写「得等我们加上…判点」——对最终用户报我们的排期，是我这两轮加进去的"),
                    ("整屏超200字", "三格文字加起来过长的"),
                    ("那句挂到不含人的句子", "「这类是按人的姿态和位置看出来的」挂到牛/狗/钱箱上的句数")):
        sm.append([k, ex.get(k, ""), note])
    sm.append([])
    sm.append(["按期望档位", "一致 / 总数", "这一档里剩下的分歧（用例名现算，不手抄）"])
    for verd in ("能", "不能", "有条件能"):
        sub = [r for r in rows if r["期望判定"] == verd]
        hit = sum(1 for r in sub if r["是否一样"] == "一样")
        bad = [r for r in sub if r["是否一样"] != "一样"]
        sm.append([verd, "%d / %d" % (hit, len(sub)),
                   ("无" if not bad else "%d 条：%s" % (
                       len(bad), "、".join("「%s」" % said_of(all_rows, r["用例"]) for r in bad)))])
    bad_by_v = {v: [r for r in real_bad if r["期望判定"] == v] for v in ("能", "不能", "有条件能")}
    sm.append(["这一档剩下的分歧是什么", "",
              "「能」档 %d 条被拒、「不能」档 %d 条我方照设、「有条件能」档 %d 条；"
              "逐条定性与待标注见下面那张表（名单现算）"
              % (len(bad_by_v["能"]), len(bad_by_v["不能"]), len(bad_by_v["有条件能"]))])
    sm.append(["清洗前后", "%d → %d 条不一致" % (len(before.get("diff", [])) or len(real_bad), len(real_bad)),
               "修正前 %s 行 / 一致 %s（%s%%）→ 修正后 %d 行 / 一致 %d（%.1f%%）。"
               "消掉的 %d 条不一致里：%d 条是把宏视写在 输入「…」 格里的说明文字当成了客户句子（剔出统计），"
               "%d 条是期望列写在我方 12-08 改口径之前（更正后重算为一致）。"
               "两种分母（只剔被点名那 2 行 / 尺子命中全剔）读数一样：%s%%、不一致 %s 条"
               % (before.get("行", "—"), before.get("一致", "—"), before.get("率", "—"),
                  total, same, round(100.0 * same / total, 1),
                  len(pseudo_in_diff) + len(fixed_in_diff), len(pseudo_in_diff), len(fixed_in_diff),
                  named_only.get("率", "—"), len(named_only.get("diff", [])))])
    sm.append([])
    sm.append(["引导达成度（这才是验收列）", "句数",
               "口径：宏视那格自己标的「系统动作」决定这一屏该有哪几条要素，不搞一刀切"])
    sm.append(["四条要素", "A B C D",
               "A 说清为什么判不了（画面层的因果，不是内部记号、也不是我们的排期）｜"
               "B 给出去的写法是具体的（带对象或地点，如「门口出现人员」，光「人员出现」不算）｜"
               "C 教了一个设准的动作（框区域 / 拆成几条 / 按疑似要人工看一眼 / 收窄时段）｜"
               "D 一步能收尾"])
    sm.append(["D 怎么验的", "现跑，不是推断",
               "界面上点选那颗出路、把写法回传给我们，就真进设置流程：回传「快递出现」之后 "
               "focus_events 落上并接着问时段。答话式的「可以」我们目前接不住（会被反问"
               "「还没听出您要盯什么」），所以句子里只指那颗按钮；宏视原句里"
               "「您回复可以我就进行设置」这一小截不照抄——照抄就是问了接不住"])
    sm.append(["该屏要素全齐", gagg["达成"].get("齐", 0),
               "%.0f%%；其余分别缺 1~3 条" % (100.0 * gagg["达成"].get("齐", 0) / len(rows))])
    sm.append(["最常缺的要素", str(gagg["最常缺"]),
               "B=写法不具体，A=没说清为什么判不了，C=没教设准的动作，D=一步收尾"])
    for act in sorted({action_of(r) for r in rows}):
        sub = [r for r in rows if action_of(r) == act]
        fulln = sum(1 for r in sub if grade_row(r)["引导达成"] == "齐")
        sm.append([act, "%d / %d 齐" % (fulln, len(sub)),
                   "这一类屏该有：" + "+".join(REQUIRED_FOR[act])])

    sm.append([])
    sm.append(["前后对照（12-11 那版 → 本版）", "修复前 → 修复后",
               "同一把量尺 `devtools/talk_gap.py`；12-11 那版按 224 句算，"
               "本版按有效 %d 句算（说明文字那 %d 行剔在统计外）" % (total, len(tail))])
    for k, was, now in (
            ("话术 A 档（近似复现）", "62 句（27.7%）", "%d 句（%.1f%%）"
             % (agg["各档"].get("A", 0), agg["A档比例"])),
            ("话术 C 档（差得远）", "21 句", "%d 句" % agg["各档"].get("C", 0)),
            ("屏上出现「可以吗？」这类征询", "58 句", "%d 句（甲方 %d 句都这么收口）"
             % (ex.get("我方有征询", 0), ex.get("甲方要征询", 0))),
            ("把我们的排期端上屏（「得等我们加上判点」）", "14 句", "%d 句" % ex.get("排期上屏", 0)),
            ("「按人的姿态看出来」挂到牛/狗/钱箱", "17 句", "%d 句" % ex.get("那句挂到不含人的句子", 0)),
            ("整屏文字超 200 字", "4 句", "%d 句（新冒出来的副作用：两句半 + 族提醒叠在一起变长了，待办第一条）"
             % ex.get("整屏超200字", 0)),
            ("业务档位一致", "210 / 224 句", "%d / %d 句（%.1f%%）" % (same, total, 100.0 * same / total))):
        sm.append([k, "%s → %s" % (was, now), ""])
    sm.append([])
    # 定性挂在自己那一行上，名单从表里现拿：上一版手抄过一条已修的行，数就对不上了
    sm.append(["剩下 %d 条不一致，逐条定性" % len(real_bad), "", BAD_HEADLINE])
    NOTES = BAD_NOTES
    for r in real_bad:
        sm.append(["%s「%s」" % (r["用例"], said_of(all_rows, r["用例"])), r["期望判定"],
                   NOTES.get(r["用例"], "（待人工标注差在哪一维）")])
    stale = [c for c in ("TC-CORP-N-075", "TC-CORP-N-046")
             if c not in {r["用例"] for r in real_bad}]
    if stale:
        sm.append(["本批已修、已不在名单里", "、".join(stale),
                   "N-075「隔周一次」曾被子串读成「每周一」（同处连着错三条），已让路 + 补频次尺子；"
                   "N-046 那句「不采集声音」的话术族已补。两条在本批读数里都判「一样」"])
    for row in range(1, sm.max_row + 1):
        a = sm.cell(row=row, column=1)
        if a.value in ("这一版是什么", "结果", "按期望档位", "剩下 %d 条不一致，逐条定性" % len(real_bad)):
            a.font = Font(bold=True)

    wb.save(OUT)
    print("已写出：", OUT)
    # 回读校验（不靠"保存没报错"当证明）
    back = openpyxl.load_workbook(OUT, read_only=True)
    ws2 = back["重跑对照"]
    n = sum(1 for _ in ws2.iter_rows(values_only=True)) - 1
    print("回读：重跑对照 %d 行（应为 有效 %d + 剔除 %d = %d）· 页签 %s"
          % (n, total, len(tail), total + len(tail), back.sheetnames))
    print("汇总：有效 %d ｜ 一致 %d（%.1f%%）｜ 不一致 %d ｜ 剔除 %d"
          % (total, same, 100.0 * same / total, len(real_bad), len(tail)))
    if n != total + len(tail):
        raise SystemExit("回读行数对不上，别把这份发出去")
    back.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
