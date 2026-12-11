# -*- coding: utf-8 -*-
"""B（给出去的写法不具体）那 108 句：先定位退化发生在哪一层。

两头一起打：**模型那一次调用原始回的 `focus_events` / `nearest`**，与**落到屏上的那几条写法**。
- 若模型给了带对象/地点的、屏上却成了「人员出现」→ 退化在我方某一层（清洗 / 降级起草稿 / 出口）；
- 若模型自己就给笼统的 → 退化在提示词那一格，得往正文补要求（或按 12-10 那条让模型联想）。

不打 HTTP、不写任务库：直接调 `steps.understand`，ctx 手搭；档位钉死（同 harness）。
跑法（项目根）：
    NO_PROXY= PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe -u devtools/place_keep_probe.py > logs/_place.out 2>&1
"""
import asyncio
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))
for _s in (sys.stdout, sys.stderr):
    _s.reconfigure(encoding="utf-8", errors="replace")

import common.db_config  # noqa: F401,E402  导入即读 .env
from common import alarm_core as core  # noqa: E402
from flows.alarm_config import steps  # noqa: E402

# 都是 12-12 表里判成「缺 B」的句子，且原话里带着对象或地点
SAID = [
    "牛倒在地里",
    "员工正常进出不用管",
    "门口有快递被拿走提醒我",
    "车间里有人抽烟提醒我",
    "看到沪A开头的车就提醒",
]
PLACE = ("门口", "店内", "店里", "车间", "院子", "鱼塘", "收银", "货架", "仓库", "走廊",
         "楼道", "车位", "加油", "卧室", "客厅", "围栏", "畜栏", "鱼缸", "后门")


def specificity(labels):
    """每条写法是不是"带对象或地点"：地点词、或 2 字以上的对象词（剥掉"出现/进入"这些尾）"""
    out = []
    for lab in labels:
        body = re.sub(r"(出现|进入|离开|活动|靠近)$", "", str(lab))
        place = any(p in str(lab) for p in PLACE)
        out.append("%s[%s]" % (lab, ("地点" if place else "") + ("对象" if len(body) >= 3 else "泛")))
    return " ".join(out)


async def main():
    if not os.getenv("DASHSCOPE_API_KEY"):
        print(".env 里没有 DASHSCOPE_API_KEY，停。")
        return 1
    model = os.getenv("DASHSCOPE_MODEL", "").strip() or "qwen3.8-flash"
    core.intent_v2_on = lambda tenant_id=None: True
    real = core.chat_completion
    seen = []

    async def spy(system, user, **kw):
        kw["model"] = model
        kw["enable_thinking"] = False
        kw.pop("fallback", None)
        raw = await real(system, user, **kw)
        try:
            seen.append(json.loads(str(raw)))
        except Exception:      # noqa: BLE001
            seen.append({"（不是 JSON）": str(raw)[:80]})
        return raw

    core.chat_completion = spy
    print("模型 %s · 关思考 · ALARM_INTENT_V2=1\n" % model)
    for said in SAID:
        seen.clear()
        ctx = {"text": said, "lang": "", "turn": 1, "tenant_id": None}
        res = await steps.understand(ctx)
        data = getattr(res, "data", None) or {}
        ext = seen[0] if seen else {}
        print("=" * 92)
        print("原话：%s" % said)
        print("  模型给的 focus   ：", specificity(core.rule_labels(ext.get("focus_events"))))
        print("  模型给的 nearest ：", specificity([str(x) for x in (ext.get("nearest") or [])]))
        print("  模型给的 mute    ：", specificity(core.rule_labels(ext.get("mute_events"))))
        print("  模型给的 intent  ：", json.dumps((ext.get("intent") or {}), ensure_ascii=False)[:120])
        draft = data.get("draft") or {}
        print("  落草稿 focus     ：", specificity(core.rule_labels(draft.get("focus_events"))))
        print("  落草稿 mute      ：", specificity(core.rule_labels(draft.get("mute_events"))))
        print("  这一轮结论       ：ok=%s %s" % (getattr(res, "ok", None),
                                              str(getattr(res, "error", "") or "")[:70]))
        alts = data.get("alternatives") or {}
        print("  出口给的出路     ：", specificity([str((o or {}).get("label") if isinstance(o, dict) else o)
                                                for o in (alts.get("options") or [])]))
        print("  引导那一步用了哪条：", data.get("guided") or "（没走降级）")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
