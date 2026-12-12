# -*- coding: utf-8 -*-
"""「门口出现快递」这种带地点的标签，识别侧到底给不给得出命中 —— 拿真图现打。

问题拆两半：**「快递」这一层能不能认出物体**（八类里有包裹，应该能）；
**「门口」这一层靠什么判**（没圈几何块时，只能靠模型按画面语义理解"门口"这个说法）。
所以同一张图打三种规则：`门口出现快递`、`包裹出现`、以及带圈块时的 `门口出现快递`。

不走 HTTP、不写任务库：直接调 `core.perceive`。跑法（项目根）：
    NO_PROXY= PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe -u devtools/place_label_probe.py > logs/_plabel.out 2>&1
"""
import asyncio
import base64
import glob
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))
for _s in (sys.stdout, sys.stderr):
    _s.reconfigure(encoding="utf-8", errors="replace")

import common.db_config  # noqa: F401,E402
from common import alarm_core as core  # noqa: E402

RULES = ["门口出现快递", "包裹出现", "人员出现"]


def data_url(path):
    with open(path, "rb") as f:
        return "data:image/jpeg;base64," + base64.b64encode(f.read()).decode()


async def main():
    if not os.getenv("DASHSCOPE_API_KEY"):
        print("没有 DASHSCOPE_API_KEY，停。")
        return 1
    cands = sorted(glob.glob(os.path.join(ROOT, "app", "uploads", "*.jpg"))) \
        + sorted(glob.glob(os.path.join(ROOT, "app", "uploads", "*.jpeg")))
    cands += glob.glob(os.path.join(ROOT, "logs", "hongshi_summary_media", "*.jpeg"))
    if not cands:
        print("本地没有样张。")
        return 1
    for path in cands[:3]:
        url = data_url(path)
        print("=" * 90)
        print("样张：%s（%d KB）" % (os.path.basename(path), os.path.getsize(path) // 1024))
        for rep in range(2):
            out = await core.perceive(url, rules={"focus_events": RULES, "mute_events": []},
                                      usage_out={})
            det = [str(x) for x in (out.get("detected_events") or [])]
            hits = out.get("rule_hits") or []
            print("  第 %d 遍 detected_events：%s" % (rep + 1, "、".join(det)))
            for h in hits:
                print("     命中：%s | hit=%s | basis=%s | 区域=%s" % (
                    h.get("rule"), h.get("hit"), str(h.get("basis") or "")[:40],
                    h.get("region") if "region" in h else "-"))
            if rep == 0:
                print("     画面描述：%s" % str(out.get("summary") or out.get("scene") or "")[:90])
                tg = out.get("targets") or []
                print("     目标：%s" % json.dumps(
                    [{"l": t.get("label"), "base": t.get("base"),
                      "bbox": [round(v, 2) for v in (t.get("bbox") or [])]} for t in tg][:4],
                    ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
