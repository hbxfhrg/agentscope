# -*- coding: utf-8 -*-
"""对照实验：同一张图，"只写地点词" vs "圈了检测区域"，两种判法差在哪。

要回答的是宏视那格「教客户设准」里最实在的一条：**圈一块区域比不圈，准在哪**。

- **甲法（只写地点词，不圈块）**：规则写成「门口出现快递」「室内出现快递」「屋顶出现快递」。
  地点由模型按画面语义理解 —— 边界没人定过（屋檐下算不算门口？门内地垫外算不算室内？）。
- **乙法（圈块并绑规则）**：规则写成 `{label, regions:[块名]}`，模型只给"事件对应哪个目标"，
  **在不在块内由代码按归一坐标算**（11-30 定的分工：几何归代码）。

- **丙法（统一之后的默认）**：写法只放对象「快递出现」、也没绑块 → 整张画面都算。
  加进来是为了看清"漂不漂"之外另一件事：**没绑块时，件在哪儿都算命中**，
  这正是我们要引导客户圈块的理由。

判定都读 `suggest_alarm`（每次只放一条规则，所以这一格就是那条规则的结论）。
每法各打 3 遍，看**结论有几种**——漂不漂比单次的对错更能说明该教客户怎么设。

跑法（项目根；样张 `logs/parcel_*` 是网络照片、不是宏视相机帧，结论只到"能力"这一层）：
    NO_PROXY= PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe -u devtools/region_vs_word.py > logs/_region_vs.out 2>&1
"""
import asyncio
import base64
import collections
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))
for _s in (sys.stdout, sys.stderr):
    _s.reconfigure(encoding="utf-8", errors="replace")

import common.db_config  # noqa: F401,E402
from common import alarm_core as core  # noqa: E402

FRAMES = ["logs/parcel_pile.jpg", "logs/parcel_door.jpeg",
          "app/uploads/8f3b9dc881f84726b3d78f17b7b692c1.jpg"]
REPS = 3
WORDS = ("门口出现快递", "室内出现快递", "屋顶出现快递")


def url_of(path):
    return "data:image/jpeg;base64," + base64.b64encode(open(path, "rb").read()).decode()


async def verdict(url, cfg, regions=None):
    p = await core.perceive(url, rules=cfg, regions=regions or None, usage_out={})
    m = core.match(p, cfg, "2026-12-12T10:00:00+08:00", tz=None, lang="cn")
    return bool(m.get("suggest_alarm")), [str(x) for x in (p.get("detected_events") or [])]


def parcel_box(targets):
    for t in targets or []:
        if str(t.get("base") or "") == "包裹":
            b = t.get("bbox") or []
            if len(b) == 4:
                return b
    return None


async def main():
    if not os.getenv("DASHSCOPE_API_KEY"):
        print("没有钥匙，停。")
        return 1
    print("对照：甲法=只写地点词（语义判）｜乙法=圈块绑规则（代码算几何）｜每法 %d 遍\n" % REPS)
    for path in FRAMES:
        full = os.path.join(ROOT, path)
        if not os.path.exists(full):
            print("缺样张：", path)
            continue
        url = url_of(full)
        base_cfg = {"focus_events": ["快递出现"], "mute_events": []}
        _v, _d = await verdict(url, base_cfg)
        p0 = await core.perceive(url, rules=base_cfg, usage_out={})
        box = parcel_box(p0.get("targets"))
        print("=" * 88)
        print("样张：", path)
        print("  第一次检出的目标：", "、".join(str(t.get("label")) for t in (p0.get("targets") or [])[:4]) or "（无）")
        if box:
            on = [max(0.0, box[0] - 0.10), max(0.0, box[1] - 0.10),
                  min(1.0, box[2] + 0.10), min(1.0, box[3] + 0.10)]
        else:
            on = [0.2, 0.5, 0.6, 0.9]
        off = [0.0, 0.0, 0.18, 0.18]
        named = [{"name": "有件那块", "bbox": on}, {"name": "左上角不相干块", "bbox": off}]
        print("  块坐标：有件那块=%s｜不相干块=%s" % (["%.2f" % v for v in on], ["%.2f" % v for v in off]))
        for word in WORDS:
            got = [(await verdict(url, {"focus_events": [word], "mute_events": []}))[0]
                    for _ in range(REPS)]
            kinds = len(set(got))
            print("  甲法 「%-8s」 命中 %s → %s" % (word, got,
                  "漂（%d 种结论）" % kinds if kinds > 1 else "稳"))
        # 丙法 = 统一之后的默认写法：只放对象、不圈块（整张画面都算）
        got = [(await verdict(url, {"focus_events": ["快递出现"], "mute_events": []}))[0]
               for _ in range(REPS)]
        print("  丙法 「快递出现  」(不绑块) 命中 %s → %s" % (got,
              "漂（%d 种结论）" % len(set(got)) if len(set(got)) > 1 else "稳"))
        for tag, bind in (("绑有件那块", "有件那块"), ("绑不相干块", "左上角不相干块")):
            cfg = {"focus_events": [{"label": "快递出现", "regions": [bind]}],
                   "mute_events": [], "regions": named}
            got = [(await verdict(url, cfg, named))[0] for _ in range(REPS)]
            kinds = len(set(got))
            print("  乙法 %-12s 命中 %s → %s" % (tag, got,
                  "漂（%d 种结论）" % kinds if kinds > 1 else "稳"))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
