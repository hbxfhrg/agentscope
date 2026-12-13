# -*- coding: utf-8 -*-
"""探针：拆后「灯灭了就报」这两段各答了什么（只读，不写库）。"""
import asyncio
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))
for _s in (sys.stdout, sys.stderr):
    _s.reconfigure(encoding="utf-8", errors="replace")

from common import db_config  # noqa: E402,F401  （导入即把 .env 读进进程）
from common import alarm_core as ac  # noqa: E402
from common import alarm_prompts as ap  # noqa: E402

MSG = sys.argv[1] if len(sys.argv) > 1 else "灯灭了就报"


async def main():
    sem = await ac.extract_semantic(MSG)
    print("段1:", json.dumps(sem, ensure_ascii=False)[:400])
    print("注入行:", ac._fact_line(sem) or "（空）")
    out = await ac.extract_intent(MSG)
    print("段2 keys:", sorted(out.keys())[:12])
    print("段2 focus:", json.dumps(out.get("focus_events"), ensure_ascii=False)[:200],
          "supported:", out.get("supported"))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
