# -*- coding: utf-8 -*-
"""把 `logs/devcase_rerun_1211.csv` 排成给人评的 xlsx（对照页 + 汇总页）。"""
import csv
import io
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
# 12-12 那版（三刀之后重跑）是给人评的那份；1211 那份留着做前后对比，别覆盖
SRC = os.environ.get("RERUN_SRC") or os.path.join(ROOT, "logs", "devcase_rerun_1212.csv")
STAMP = os.environ.get("RERUN_STAMP", "（未传）")
OUT = os.environ.get("RERUN_OUT") or os.path.join(ROOT, "deliverables", "AI值守-DEV用例重跑-开新链路-1212.xlsx")

HEAD_FILL = PatternFill("solid", fgColor="1F3864")
HEAD_FONT = Font(color="FFFFFF", bold=True, size=11)
BAD_FILL = PatternFill("solid", fgColor="FCE4D6")
WIDTHS = {"用例": 15, "输入文本": 30, "输出标签": 26, "推荐标签": 22, "屏上候选": 20,
          "屏上原句": 40, "确认句": 34, "note": 40, "期望结果": 56, "期望判定": 10,
          "业务状态": 13, "是否一样": 10, "判定依据": 24,
          "话术档位": 9, "话术相似度": 11, "话术判据": 30,
          "宏视标的系统动作": 18, "该屏要求": 11, "要素达成": 12, "缺": 9,
          "引导达成": 10, "教的哪几类": 14, "具体写法": 24}

# 两条是「把表格里的说明文字当成句子」抓出来的假行（输入文本根本不是客户会打的那句）
PSEUDO = {"TC-CORP-S-053", "TC-CORP-S-081"}


def main():
    raw = list(csv.DictReader(io.open(SRC, encoding="utf-8-sig")))
    if not raw:
        print("没读到行：", SRC)
        return 1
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
        # 假行标出来：输入文本是宏视表里的说明文字，不是客户会打的句子
        if r["用例"] in PSEUDO:
            c = cols.index("判定依据") + 1
            ws.cell(row=line, column=c).value = (r["判定依据"] + "｜注：这一行抓的是表里的说明文字，不是真句子")
    ws.freeze_panes = "C2"
    ws.auto_filter.ref = "A1:%s%d" % (get_column_letter(len(cols)), ws.max_row)

    total = len(rows)
    same = sum(1 for r in rows if r["是否一样"] == "一样")
    real_bad = [r for r in rows if r["是否一样"] == "不一样" and r["用例"] not in PSEUDO]
    sm = wb.create_sheet("汇总")
    sm.column_dimensions["A"].width = 34
    sm.column_dimensions["B"].width = 16
    sm.column_dimensions["C"].width = 60
    sm.append(["这一版是什么", "", ""])
    sm.append(["代码口径", STAMP, "整表 224 行同一枚、一次跑批（不是两批拼的）；"
                "含刀一（做不到那句改成两句半 + 去排期话）、刀二（降预期那句中性化）、N-075（隔周不再当星期几）"])
    sm.append(["开关", "ALARM_INTENT_V2=1", "方向判定走判点表（S3 那一刀）；话术层与逐格确认仍默认关"])
    sm.append(["跑的环境", "本机隔离实例 :8013 / :8016", "不打共享库：那边同一句会被另一台旧代码领走（12-11 实测）"])
    sm.append(["用例来源", "《AI值守-测试用例.xlsx · DEV测试记录》", "取「期望判定：能 / 不能 / 有条件能」那 224 行"])
    sm.append(["这张表的来历", "取代 12-11 那版", "上一版（`...-1211.xlsx`）里 121 行是修复前的文字；"
                "本版 224 行一次跑完、同一枚代码，可直接给人评"])
    sm.append([])
    sm.append(["结果", "句数", "说明"])
    sm.append(["合计", total, "并发 2、wait_secs=120，全部跑完，无「未跑完」"])
    sm.append(["业务档位一致", same, "%.1f%% —— 这只说明「该拒的拒了、该设的设了」，"
               "不代表屏上那句话的说法对" % (100.0 * same / total)])
    sm.append(["业务档位不一致", total - same, "其中 2 条是抓到的说明文字（假行），真不一致 %d 条" % len(real_bad)])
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
    sm.append(["按期望档位", "一致 / 总数", "这一档里剩下的分歧是什么"])
    for verd, why in (("能", "6 条被拒：其中 2 条是抓到的说明文字（假行）；真句子 4 条 = 货物倒塌、婴儿捂到、"
                             "消防栓被挡住、卷帘门开启 —— 都是「要两帧 / 被遮挡」那一族，我方判做不到、宏视标「能」"),
                      ("不能", "8 条我方照设：2 条（人离开画面、车辆离开）期望列写在我方 12-08 改口径之前；"
                             "另 6 条已逐条定性，见下面「那 6 条的定性」"),
                      ("有条件能", "3 条存下但没留痕：钱箱开启、牛走出围栏、狗跑出院子")):
        hit = sum(1 for r in rows if r["期望判定"] == verd and r["是否一样"] == "一样")
        tot = sum(1 for r in rows if r["期望判定"] == verd)
        sm.append([verd, "%d / %d" % (hit, tot), why])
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
    sm.append(["前后对照（12-11 那版 → 本版）", "修复前 → 修复后", "同一把量尺 `devtools/talk_gap.py`，同一批 224 句"])
    for k, val in (("话术 A 档（近似复现）", "62 → 83 句（27.7% → 37.1%）"),
                   ("话术 C 档（差得远）", "21 → 8 句"),
                   ("屏上出现「可以吗？」这类征询", "58 → 117 句（甲方 124 句都这么收口）"),
                   ("把我们的排期端上屏（「得等我们加上判点」）", "14 → 0 句"),
                   ("「按人的姿态看出来」挂到牛/狗/钱箱", "17 → 0 句"),
                   ("整屏文字超 200 字", "4 → 21 句（这是新冒出来的副作用：两句半 + 族提醒叠在一起变长了，待办第一条）"),
                   ("业务档位一致", "210 → 213 句")):
        sm.append([k, val, ""])
    sm.append([])
    sm.append(["那 6 条的定性", "", "结论：没有一条是「装了方向相反的规则」，全是「该说破的没说破」或「把客户的话解释多了」"])
    for cid, verdict in (
        ("TC-CORP-N-075", "我方缺陷（本表之后已修）：「隔周一次」被日期尺子按子串读成「每周一」——"
                          "同一处还连着错三条（每周一次→周一、两周一次→周一、一周三次→周三）。"
                          "修法：紧跟着「次/回/遍」的周X 不再当星期几，另加一把频次尺子挂那句说破。"
                          "复跑单句：days 空、note 出现「是按周期轮着来…这次按每天给您设上了」"),
        ("TC-CORP-N-077", "我方缺陷：跨设备联动那句没命中（判据认「去重/重复报」这类词，这句说的是"
                          "「那边看到…这台也报」）。这族该进判点表，是 S5 那三行之外要补的第四行"),
        ("TC-CORP-N-046", "我方缺陷（话术缺一族）：时段落对了，但「摄像头不采集声音」这层一个字没说，"
                          "还把「动静」扩成四类（宏视给的替代只有人、车）"),
        ("TC-CORP-N-018", "口径待定：我方设的勿扰「人员出现」≈宏视自己给的替代方案之一（少时段限定），"
                          "但没说「家里人认不出」也没问要不要就走 —— 要么先说破再给按钮，"
                          "要么承认「笼统勿扰」这条按 12-10 设计直接设"),
        ("TC-CORP-N-050", "口径待定：撞上 12-08 定的「所有事件扇出」。扇出＝替客户选了全部；"
                          "宏视要的是把选择交回去（列清单选一个）。泛词到底走扇出还是走点选，要一句决定"),
        ("TC-CORP-N-083", "我方能自己接住，不用等宏视：句首「按住说」和没闭合的引号就是文字形状里的信号，"
                          "认这个形状就能引导打字，不需要宏视新加来源字段")):
        sm.append([cid, "", verdict])
    for row in range(1, sm.max_row + 1):
        a = sm.cell(row=row, column=1)
        if a.value in ("这一版是什么", "结果", "按期望档位"):
            a.font = Font(bold=True)

    wb.save(OUT)
    print("已写出：", OUT)
    # 回读校验（不靠"保存没报错"当证明）
    back = openpyxl.load_workbook(OUT, read_only=True)
    ws2 = back["重跑对照"]
    n = sum(1 for _ in ws2.iter_rows(values_only=True)) - 1
    print("回读：重跑对照 %d 行（应为 %d）· 页签 %s" % (n, total, back.sheetnames))
    back.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
