# -*- coding: utf-8 -*-
"""「易漏/易错」那句提示该由词表判还是由模型判：拿宏视自己标了 ⚠️ 的用例对拍。

真值 = DEV 测试记录「预期结果」列里宏视写的那句 ⚠️（同一份表里那句就是话术出处）。
两把尺子各跑一遍：① 现在的词根表 `core.misread_keys`；② 让模型从同一份 14 族清单里选族
（只选编号 + 给依据，**不许自己写风险话术**，出字仍由 UI_TEXTS 按语言取）。

不走 HTTP、不写任务库；档位钉死（默认 qwen3.8-flash、关思考），和 intent harness 同一把尺子。
跑法（项目根）：
    .venv/Scripts/python.exe devtools/risk_family_probe.py --limit 60 > logs/_risk_probe.out 2>&1
"""
import argparse
import asyncio
import io
import json
import os
import re
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))
for _s in (sys.stdout, sys.stderr):
    _s.reconfigure(encoding="utf-8", errors="replace")

from common import alarm_core as core  # noqa: E402
from common import db_config  # noqa: E402,F401  导入即读 .env
from common import llm_client  # noqa: E402

DUMP = os.path.join(ROOT, "logs", "_devrec_dump.txt")
OUT_TXT = os.path.join(ROOT, "logs", "risk_family_probe_1210.txt")
OUT_JSON = os.path.join(ROOT, "logs", "risk_family_probe_1210.json")

#: 宏视那句 ⚠️ → 族码。按** distinctive 片段**归，归不进的进「未归类」，不参与打分。
FRAGMENTS = [
    ("misread_pano", ("拉伸", "全景")),
    ("misread_fire_smoke", ("初起小火",)),
    ("misread_fume", ("油烟、蒸汽和烟雾", "蒸汽和烟雾")),
    ("misread_smoking", ("烟头小",)),
    ("misread_plate", ("车牌字符",)),
    ("misread_small_object", ("目标小、动作快",)),
    ("misread_lying", ("躺卧和倒地",)),
    ("misread_fall", ("倒地这个动作",)),
    ("misread_insect", ("飞虫",)),
    ("misread_infant", ("面部遮挡和睡姿",)),
    ("misread_climb", ("翻墙和站在墙边",)),
    ("misread_night", ("夜间光线差",)),
]


def gt_family(warn: str) -> str:
    for key, frags in FRAGMENTS:
        if any(f in warn for f in frags):
            return key
    if "数不准" in warn or "数错" in warn:
        return "misread_count_vehicle" if re.search(r"车|辆", warn) else "misread_count_people"
    return ""


def load_cases():
    rows = []
    for line in io.open(DUMP, encoding="utf-8", errors="replace"):
        cols = line.rstrip("\n").split("\t")
        if len(cols) < 11 or not str(cols[1]).startswith("TC-"):
            continue
        expect = cols[10]
        if "⚠" not in expect:
            continue
        m = re.search(r"输入[「【](.{2,60}?)[」】]", cols[8] or "")
        text = m.group(1) if m else str(cols[8] or "").strip()[:60]
        warn = ""
        for part in re.split(r"[；;]", expect):
            if "⚠" in part:
                warn = part
                break
        if not text:
            continue
        rows.append({"id": cols[1], "text": text, "warn": warn, "gt": gt_family(warn)})
    return rows


def family_block() -> str:
    lines = []
    for key in sorted(k for k in core.UI_TEXTS if str(k).startswith("misread_")):
        zh = str((core.UI_TEXTS[key] or {}).get("zh") or "")
        lines.append(f"{key}：{zh}")
    return "\n".join(lines)


SYSTEM = (
    "你在给一份监控配置挑「这句需求可能看漏或看错在哪一类」。\n"
    "只能从下面这些编号里选，选**真沾得上**的；一个都不沾就返回空数组。\n"
    "不要自己写风险话术，也不要解释，只回 JSON。\n\n可选编号：\n"
)


async def ask(case: dict, model: str, sem: asyncio.Semaphore) -> dict:
    user = (f"客户这句：「{case['text']}」\n"
            '只回 JSON：{"families":[{"key":"编号","basis":"这句里哪个说法或哪个画面事实"}]}')
    got: dict = {"keys": [], "basis": {}, "err": ""}
    usage: dict = {}
    t0 = time.time()
    async with sem:
        try:
            raw = await llm_client.chat_completion(
                SYSTEM + family_block(), user, model=model,
                enable_thinking=False, usage_out=usage)
            data = json.loads(re.sub(r"^```|```$", "", raw.strip()).strip() or "{}")
            for one in data.get("families") or []:
                key = str((one or {}).get("key") or "").strip()
                if key in core.UI_TEXTS:
                    got["keys"].append(key)
                    got["basis"][key] = str((one or {}).get("basis") or "")[:70]
        except Exception as e:  # noqa: BLE001
            got["err"] = "%s: %s" % (type(e).__name__, str(e)[:120])
    got["ms"] = round((time.time() - t0) * 1000)
    got["usage"] = {k: v for k, v in (usage or {}).items() if isinstance(v, (int, float))}
    return got


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="qwen3.8-flash")
    ap.add_argument("--limit", type=int, default=60)
    ap.add_argument("--concurrency", type=int, default=4)
    args = ap.parse_args()

    if not llm_client.get_api_key():
        print("[probe] 没有模型钥匙（.env 的 DASHSCOPE_API_KEY），停。")
        return 2
    cases = load_cases()[:args.limit]
    print(f"宏视标了 ⚠️ 的用例 = {len(cases)} 条（档位 {args.model}，关思考）")

    sem = asyncio.Semaphore(args.concurrency)
    results = await asyncio.gather(*(ask(c, args.model, sem) for c in cases))

    lines = []
    n_gt = hit_word = hit_model = over_model = unknown = 0
    detail = []
    for case, got in zip(cases, results):
        word = core.misread_keys([], case["text"])
        model = got["keys"]
        gt = case["gt"]
        if not gt:
            unknown += 1
            detail.append(("未归类", case, word, model, got))
            continue
        n_gt += 1
        if gt in word:
            hit_word += 1
        if gt in model:
            hit_model += 1
        extra = [k for k in model if k != gt]
        if extra:
            over_model += 1
        flag = "OK " if gt in model else ("漏 " if gt in word else "MISS")
        detail.append((flag, case, word, model, got))

    tok = sum(int((g.get("usage") or {}).get("prompt_tokens") or 0) for _, _, _, _, g in detail)
    ctok = sum(int((g.get("usage") or {}).get("completion_tokens") or 0) for _, _, _, _, g in detail)
    ms = [g.get("ms", 0) for *_, g in detail]

    lines.append(f"能归族的用例 = {n_gt}（另有 {unknown} 条宏视那句归不进这 14 族，不计分）")
    lines.append(f"  词根表照到   {hit_word}/{n_gt} = {hit_word / max(n_gt, 1) * 100:.1f}%")
    lines.append(f"  模型判族照到 {hit_model}/{n_gt} = {hit_model / max(n_gt, 1) * 100:.1f}%")
    lines.append(f"  模型多挂了别的族的句子 = {over_model} 条")
    lines.append(f"  账：输入 {tok} token / 输出 {ctok} token，单句 P50 "
                 f"{int(sorted(ms)[len(ms) // 2]) if ms else 0} 毫秒")
    lines.append("\n== 逐条（漏 = 词表照到而模型没照到；MISS = 两边都没照到）==")
    for flag, case, word, model, got in detail:
        lines.append(f"  [{flag}] {case['id']} 「{case['text'][:34]}」 真值={case['gt'] or '未归类'}")
        lines.append(f"         词表={word} 模型={model} 依据={list(got.get('basis', {}).values())[:1]}"
                     f"{(' 错:' + got['err']) if got.get('err') else ''}")
    text = "\n".join(lines)
    io.open(OUT_TXT, "w", encoding="utf-8").write(text + "\n")
    json.dump([{"id": c["id"], "text": c["text"], "gt": c["gt"],
                "word": core.misread_keys([], c["text"]), "model": g["keys"],
                "basis": g["basis"]} for c, g in zip(cases, results)],
              io.open(OUT_JSON, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
