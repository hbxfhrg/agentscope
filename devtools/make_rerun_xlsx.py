# -*- coding: utf-8 -*-
"""把 `logs/devcase_rerun_1211.csv` 排成给人评的 xlsx（对照页 + 汇总页）。"""
import csv
import io
import os
import sys

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "logs", "devcase_rerun_1211.csv")
OUT = os.path.join(ROOT, "deliverables", "AI值守-DEV用例重跑-开新链路-1211.xlsx")

HEAD_FILL = PatternFill("solid", fgColor="1F3864")
HEAD_FONT = Font(color="FFFFFF", bold=True, size=11)
BAD_FILL = PatternFill("solid", fgColor="FCE4D6")
WIDTHS = {"用例": 15, "输入文本": 30, "输出标签": 26, "推荐标签": 24, "屏上候选": 22,
          "note": 46, "期望结果": 52, "期望判定": 10, "业务状态": 14, "是否一样": 10, "判定依据": 26}

# 两条是「把表格里的说明文字当成句子」抓出来的假行（输入文本根本不是客户会打的那句）
PSEUDO = {"TC-CORP-S-053", "TC-CORP-S-081"}


def main():
    rows = list(csv.DictReader(io.open(SRC, encoding="utf-8-sig")))
    if not rows:
        print("没读到行：", SRC)
        return 1
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "重跑对照"
    cols = list(rows[0].keys())
    ws.append(cols)
    for idx, name in enumerate(cols, 1):
        cell = ws.cell(row=1, column=idx)
        cell.fill, cell.font = HEAD_FILL, HEAD_FONT
        cell.alignment = Alignment(vertical="center", horizontal="center")
        ws.column_dimensions[get_column_letter(idx)].width = WIDTHS.get(name, 18)
    for r in rows:
        note = r["note"]
        ws.append([r[c] for c in cols])
        line = ws.max_row
        for idx in range(1, len(cols) + 1):
            ws.cell(row=line, column=idx).alignment = Alignment(vertical="top", wrap_text=True)
        if r["是否一样"] == "不一样":
            for idx in range(1, len(cols) + 1):
                ws.cell(row=line, column=idx).fill = BAD_FILL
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
    sm.append(["代码口径", "7cc14f62b4ab", "本机 / 磁盘 / 进程三处同一枚（发布脚本 5/6 逐样回读）"])
    sm.append(["开关", "ALARM_INTENT_V2=1", "方向判定走判点表（S3 那一刀）；话术层与逐格确认仍默认关"])
    sm.append(["跑的环境", "本机隔离实例 :8013", "不打共享库：那边同一句会被另一台旧代码领走（12-11 实测）"])
    sm.append(["用例来源", "《AI值守-测试用例.xlsx · DEV测试记录》", "取「期望判定：能 / 不能 / 有条件能」那 224 行"])
    sm.append([])
    sm.append(["结果", "句数", "说明"])
    sm.append(["合计", total, "并发 2、wait_secs=120，全部跑完，无「未跑完」"])
    sm.append(["与期望一致", same, "%.1f%%" % (100.0 * same / total)])
    sm.append(["与期望不一致", total - same, "其中 2 条是抓到的说明文字（假行），真不一致 %d 条" % len(real_bad)])
    sm.append([])
    sm.append(["按期望档位", "一致 / 总数", "这一档里剩下的分歧是什么"])
    for verd, why in (("能", "6 条被拒：其中 2 条是抓到的说明文字（假行）；真句子 4 条 = 货物倒塌、婴儿捂到、"
                             "消防栓被挡住、卷帘门开启 —— 都是「要两帧 / 被遮挡」那一族，我方判做不到、宏视标「能」"),
                      ("不能", "8 条我方照设：其中 2 条（人离开画面、车辆离开）的期望列写在我方 12-08 改口径"
                             "之前（那两条已定成标准事件，能设）；其余 6 条要逐条定性，见对照页判定依据列"),
                      ("有条件能", "3 条存下但没留痕：钱箱开启、牛走出围栏、狗跑出院子")):
        hit = sum(1 for r in rows if r["期望判定"] == verd and r["是否一样"] == "一样")
        tot = sum(1 for r in rows if r["期望判定"] == verd)
        sm.append([verd, "%d / %d" % (hit, tot), why])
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
