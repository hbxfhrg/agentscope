# -*- coding: utf-8 -*-
"""S4 验收那两条要在台上量的：五句句式互不相同 + 闸门不许越界。

为什么不写在测线里：测线钉的是**闸**（替身，见 `app/tests/alarm_say_test.py`），
"写得顺不顺、句式重不重"只有真模型答出来才知道——同一份示例表，钉死替身就量不到。

三条判据（S1 §9 那行）：
1. 五句（不同情形）重写出来的句子**句式互不相同**（首 8 字不撞、两两相似度低于阈值）；
2. 这一屏没有可点候选时，句子里不许出现「下面几条」「另一种叫法」这类指空处的话；
3. 落不下的那句由代码底稿给（现网那句是「它不是你要的那件事」，S1 本稿写的是
   「这不是同一件事」—— 文案 12-11 定稿在前，按"文档跟着代码改"以现网那句为准）。

跑法（项目根；要打真模型， .env 里得有钥匙）：
    PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe -u devtools/say_probe.py > logs/_say_probe.out 2>&1
"""
import asyncio
import difflib
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))
for _s in (sys.stdout, sys.stderr):
    _s.reconfigure(encoding="utf-8", errors="replace")

import common.db_config  # noqa: F401,E402  导入即加载 .env
from common import alarm_say as say  # noqa: E402

#: 五屏情形：值是我方起的 / 值是客户自己说的 / 只有默认值要问时间 / 末屏复述 / 候选只有一条
CASES = [
    ("confirm_filled", {"said": "孩子一个人在客厅提醒我", "value": "儿童在客厅",
                        "spoken": False, "options": ["儿童出现", "小孩在客厅"], "buttons": ["确定"]}),
    ("confirm_filled", {"said": "有人靠近收银台就提醒", "value": "人员靠近收银台",
                        "spoken": True, "options": ["店员出现", "顾客出现"], "buttons": ["确定"]}),
    ("ask_time", {"said": "打烊后有快递被拿走提醒我", "value": "打烊后有快递被拿走",
                  "spoken": False, "options": [], "buttons": ["确定", "全天都算"]}),
    ("confirm_filled", {"said": "鱼缸水面有漂浮物提醒我", "value": "鱼缸水面漂浮物出现",
                        "spoken": False, "options": ["水面出现杂物"], "buttons": ["确定"]}),
    ("final_edit_row", {"said": "门口有陌生人就提醒", "value": "陌生人出现在门口",
                        "spoken": False, "options": ["人员出现", "陌生人出现", "可疑人员出现"],
                        "buttons": ["保存设置", "改哪儿"]}),
]
_POINT_WORDS = ("下面", "点一条", "这几条", "旁边那条", "另一种叫法", "换个叫法")


async def main():
    if not os.getenv("DASHSCOPE_API_KEY"):
        print("[话术实测] .env 里没有 DASHSCOPE_API_KEY，停。")
        return 1
    say.wanted = lambda tenant_id=None: True      # 这一层默认关，探针里显式打开
    print("[话术实测] 模型 %s · 关思考 · 每类示例 %d 类" % (
        os.getenv("DASHSCOPE_MODEL", "").strip() or "qwen3.8-flash", len(say.EXAMPLES)))
    got = []
    for kind, facts in CASES:
        t0 = time.time()
        text, risk, watch = await say.polish(kind, facts, "〔底稿〕", "cn", None)
        fell_back = (text == "〔底稿〕")
        got.append((kind, facts, text, fell_back))
        print("\n  [%s] %s  (%.1fs%s)" % (
            kind, facts["said"][:18], time.time() - t0, "· 闸门没过，回退底稿" if fell_back else ""))
        print("   ", text)
        if risk:
            print("    挂的族：", "、".join(risk))
        if watch:
            print("    类别：", watch)

    rewrote = [g for g in got if not g[3]]
    print("\n[判据 1] 句式互不相同（只比真重写出来的那几条，回退的不算）")
    bad = []
    for i in range(len(rewrote)):
        for j in range(i + 1, len(rewrote)):
            a, b = rewrote[i][2], rewrote[j][2]
            ratio = difflib.SequenceMatcher(None, a, b).ratio()
            head_same = a[:8] == b[:8]
            mark = "撞" if (ratio > 0.72 or head_same) else "ok"
            print("  %s 句%d/句%d 相似度 %.2f%s" % (mark, i + 1, j + 1, ratio,
                                                  "（开头一样）" if head_same else ""))
            if mark == "撞":
                bad.append((i + 1, j + 1, round(ratio, 2)))
    print("  → 重写 %d 条，撞句式 %d 对" % (len(rewrote), len(bad)))

    print("\n[判据 2] 没候选时不许指空处")
    for idx, (kind, facts, text, fell) in enumerate(got, 1):
        if not facts.get("options") and not fell:
            hit = [w for w in _POINT_WORDS if w in text]
            print("  句%d（无候选）：%s → %s" % (idx, "越界：" + "、".join(hit) if hit else "没提候选", text[:34]))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
