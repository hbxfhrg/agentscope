# -*- coding: utf-8 -*-
"""标签提取：原来那一整条 prompt vs 拆成流程 —— 同一个模型、同一份对话的实测对照。

    python scripts/ab_tag_extract.py                    # 两组都跑（会真打 DashScope）
    python scripts/ab_tag_extract.py --only new          # 只跑新流程
    python scripts/ab_tag_extract.py --corpus 某份.txt    # 换一份「prompt+对话」样本

为什么要这一层：契约层那 46 项测的是「程序会不会修」，这里测的是「模型到底会犯多少错」。
两边合起来才说得清拆流程换到了什么。默认样本就是业务方给的那份原文：前半段是原来那条
prompt，「以下为分析文本」之后是一段真实门店转写（约 1.9 万字）。

判据两组共用一把尺子，且都按 `dimensions.py` 里那份维度表来判，不另立标准：

- **漏维度** —— 21 项核对表里没出现的 id
- **非法枚举** —— 闭集维度的取值不在它自己的值域里
- **多值合并** —— 一个对象塞了多个取值（逗号/顿号连写）
- **条数越界** —— 单值维度给了多个对象，或多选维度超过上限
- **字段缺失** —— 对象少了 id/dimension/is_match/value/remarks/original_utterances 任一项
- **证据不原话** —— original_utterances 在对话原文里找不到对应子串（模型自己复述或编的）
- **总结标签** —— 7 个标签是否齐、每个是否恰好一个对象

两点口径要知道：
1. 生产的 `common.llm_client.chat_completion` 把 httpx 超时写死 60 秒。旧口径一次吞 3 万字、
   吐近万字，60 秒经常不够 —— 这里给它放宽到 180 秒，是给它「跑完的机会」，不是优待。
2. 新流程的违规数是**修复之后再判一遍**的结果；程序动过笔的地方全记在 `quality` 里，
   表尾会把这本账一起打出来。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_APP = _ROOT / "app"
if str(_APP) not in sys.path:
    sys.path.insert(0, str(_APP))

import httpx  # noqa: E402

from common.llm_client import DASHSCOPE_BASE_URL, _safe_json  # noqa: E402
from flows.engine import MockStore  # noqa: E402
from flows.tag_extract.dimensions import (  # noqa: E402
    SUMMARY_TAGS, checklist_ids, dim, has_dim, is_closed,
)
from flows.tag_extract.steps import build_flow  # noqa: E402

CUT = "以下为分析文本"
REQUIRED_FIELDS = ("id", "dimension", "is_match", "value", "remarks",
                   "original_utterances")
_SEP = re.compile(r"[，,、;；]")
_DEFAULT_CORPUS = next(iter(sorted((Path.home() / ".qoder-cn" / "tmp" / "D--agentscope"
                                    / "attachments").glob("*/eb487a5d-*.txt"))), None)


# ---------------------------------------------------------------------------
# 样本
# ---------------------------------------------------------------------------

def split_corpus(text: str) -> tuple[str, str]:
    """「prompt + 以下为分析文本 + 对话」→ (指令段, 对话段)。"""
    i = text.index(CUT)
    return text[:i].rstrip(), text[i + len(CUT):].strip()


# ---------------------------------------------------------------------------
# 一把尺子
# ---------------------------------------------------------------------------

def _norm(s: str) -> str:
    return re.sub(r"\s+", "", s or "")


_SPEAKER = re.compile(r"^(客户|员工|顾问|销售|坐席|销售顾问|客户方)[:：]")
# 断句既按句号也按逗号：模型常把同一轮里被逗号隔开的两截话接成一句。两截都在原文里
# 就说明它没编，只是拼接；只有查无此处的片段才算编造。
_SENT = re.compile(r"[。！？!?，,、]")


def _legal_value(d: dict, text: str) -> bool:
    """闭集维度的取值是否合法。

    ``rule="color"`` 的维度是个特例：值域里只列了「黑/白/灰/未提及」，但文档自己
    规定其余颜色必须写成「其他(颜色名)」。以前照着 values 硬比，把「其他(金色)」
    判成非法取值 —— 那是尺子的错，不是模型的错。
    """
    if text in (d.get("values") or []):
        return True
    if d.get("rule") == "color" and re.fullmatch(r"其他\([^()]{1,12}\)", text):
        return True
    return False


def _quote_check(quote: str, whole: str) -> tuple[bool, bool]:
    """一段证据引文 → (是不是原话, 是不是拼接)。

    先看整段能不能在原文里逐字找到；找不到就按句号拆，每小段都在原文里 = 模型把
    两句真话接在一起说了（算「拼接」，不算编造）；只要有一小段查无此处 = 编造。
    """
    p = _norm(_SPEAKER.sub("", quote.strip()))
    if len(p) < 6 or p in whole:
        return True, False
    pieces = [x for x in (_norm(s) for s in _SENT.split(p)) if len(x) >= 6]
    if not pieces:
        return False, False
    if all(x in whole for x in pieces):
        return True, True
    return False, False


def _judge(items: list, summaries: dict, dialogue: str) -> dict:
    """模型/流程交出来的东西 → 各项违规清单（同一把尺子量两组）。"""
    seen: dict[str, list] = {}
    unknown: list[str] = []
    merged: list[str] = []
    illegal: list[str] = []
    no_fields: list[str] = []
    fake_quote: list[str] = []
    stitched_quote: list[str] = []
    whole = _norm(dialogue)
    for raw in items or []:
        if not isinstance(raw, dict):
            no_fields.append(f"不是对象：{str(raw)[:40]}")
            continue
        did = str(raw.get("id") or "").strip()
        if not has_dim(did):
            unknown.append(did or repr(raw)[:40])
            continue
        d = dim(did)
        seen.setdefault(did, []).append(raw)
        no_fields += [f"{did} 缺 {f}" for f in REQUIRED_FIELDS if f not in raw]
        val = raw.get("value")
        text = val if isinstance(val, str) else json.dumps(val, ensure_ascii=False)
        has_sep = bool(_SEP.search(text))
        if is_closed(d):
            if _legal_value(d, text):
                pass
            elif has_sep:
                merged.append(f"{did}({d['name']})={text[:28]!r}")   # 合并值优先算这一类
            else:
                illegal.append(f"{did}({d['name']})={text[:28]!r}")
        elif has_sep:
            # 开放式维度（车型、顾虑点）本来就可以写长句子，只有「像列清单」才算合并值
            parts = [p.strip() for p in _SEP.split(text) if p.strip()]
            if len(parts) > 1 and len(text) <= 48 and all(len(p) <= 12 for p in parts):
                merged.append(f"{did}({d['name']})={text[:28]!r}")
        quote = raw.get("original_utterances") or ""
        if isinstance(quote, str) and quote.strip():
            for part in re.split(r"[;；]", quote):
                real, stitched = _quote_check(part, whole)
                if not real:
                    fake_quote.append(f"{did}={_norm(part)[:28]!r}")
                    break
                if stitched:
                    stitched_quote.append(f"{did}={_norm(part)[:28]!r}")
                    break
    def _cap(did: str) -> int:
        d = dim(did)
        return 1 if d["mode"] == "single" else (d.get("max") or 3)

    over = [f"{did}({dim(did)['name']}) 给了 {len(got)} 个，上限 {_cap(did)}"
            for did, got in seen.items() if len(got) > _cap(did)]
    names = {t["name"] for t in SUMMARY_TAGS}
    bad_shape = [k for k, v in (summaries or {}).items()
                 if not (isinstance(v, list) and len(v) == 1 and isinstance(v[0], dict))]
    return {
        "objects": len(items or []),
        "dims_present": len(seen),
        "missing_ids": [i for i in checklist_ids() if i not in seen],
        "unknown_ids": unknown,
        "illegal": illegal,
        "merged": merged,
        "over_cap": over,
        "no_fields": no_fields,
        "fake_quote": fake_quote,
        "stitched_quote": stitched_quote,
        "summary_missing": sorted(names - set(summaries or {})),
        "summary_bad_shape": bad_shape,
    }


def violations(v: dict) -> int:
    """各项违规条目总数（漏维度按维度数计）。

    ``stitched_quote`` 不计进来：那是「两句真话接成一句」，不是编造证据。
    """
    return sum(len(v[k]) for k in ("missing_ids", "unknown_ids", "illegal", "merged",
                                   "over_cap", "no_fields", "fake_quote",
                                   "summary_missing", "summary_bad_shape"))


# ---------------------------------------------------------------------------
# A：原来那一整条 prompt，一次调用
# ---------------------------------------------------------------------------

async def call_model(system: str, user: str, model: str, timeout: float) -> tuple[str, float]:
    """直连一次，把超时按参数放开（整条老 prompt 一次调用本来就慢）。

    生产链路那边以前写死 60 秒，现在改读设置中心的 ``LLM_TIMEOUT_SECS``；这里仍然
    自己发请求，是因为 A 组要的是「一次调用、不带任何程序兜底」的裸模型行为。
    """
    if not os.getenv("DASHSCOPE_API_KEY"):
        raise SystemExit("环境里没有 DASHSCOPE_API_KEY，实测跑不了（只说有没有，不打印内容）")
    t0 = time.time()
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(
            DASHSCOPE_BASE_URL,
            json={"model": model, "temperature": 0.1,
                  "messages": [{"role": "system", "content": system},
                               {"role": "user", "content": user}]},
            headers={"Authorization": f"Bearer {os.getenv('DASHSCOPE_API_KEY')}",
                     "Content-Type": "application/json"},
        )
        resp.raise_for_status()
        data = resp.json()
    return data["choices"][0]["message"]["content"], time.time() - t0


async def run_old(instr: str, dialogue: str, model: str, out_dir: Path) -> dict:
    print("\n=== A 组 · 原来那一整条 prompt（一次调用）===")
    user = f"{CUT}\n{dialogue}"
    rec = {"kind": "old", "model": model, "calls": 1,
           "in_chars": len(instr) + len(user), "out_chars": 0,
           "prompt_chars": len(instr), "dialogue_chars": len(dialogue),
           "max_prompt": len(instr) + len(user), "secs": 0.0, "judge": None}
    try:
        raw, spent = await call_model(instr, user, model, timeout=180)
    except Exception as exc:            # 超时/风控本身就是旧口径的一种结局
        rec["parse_error"] = f"{type(exc).__name__}: {exc}"
        rec["secs"] = round(time.time() - 0, 1)
        print(f"  调用失败：{rec['parse_error'][:160]}")
        return rec
    rec["secs"] = round(spent, 1)
    rec["out_chars"] = len(raw)
    (out_dir / "old_raw.txt").write_text(raw, encoding="utf-8")
    try:
        parsed = _safe_json(raw)
        rec["parse_error"] = None
    except Exception as exc:
        parsed = None
        rec["parse_error"] = f"JSON 解析失败：{type(exc).__name__}: {exc}"
    if isinstance(parsed, dict):
        items = parsed.get("detailed_extraction")
        summaries = parsed.get("summary_tags")
        if not isinstance(items, list):
            rec["parse_error"] = "顶层没有 detailed_extraction 数组"
            items = []
        rec["judge"] = _judge(items, summaries if isinstance(summaries, dict) else {},
                              dialogue)
    else:
        rec["parse_error"] = rec["parse_error"] or "返回的不是 JSON 对象"
    v = rec["judge"]
    print(f"  输入 {rec['in_chars']:,} 字 → 输出 {rec['out_chars']:,} 字，一次调用 {rec['secs']}s")
    if v:
        print(f"  对象 {v['objects']} 个 / 维度 {v['dims_present']}/21 / 违规 {violations(v)} 条")
    if rec["parse_error"]:
        print(f"  {rec['parse_error'][:200]}")
    return rec


# ---------------------------------------------------------------------------
# B：拆成流程（6 组并行提取 → 核对表补齐 → 7 个总结并行）
# ---------------------------------------------------------------------------

async def run_new(dialogue: str, model: str, out_dir: Path) -> dict:
    print("\n=== B 组 · 拆成流程（同模型、同对话）===")
    if model:
        os.environ["TAG_LLM_MODEL"] = model     # 只影响本进程，不落 .env、不落库
    flow = build_flow()
    t0 = time.time()
    out = await flow.run({"text": dialogue}, MockStore(), f"ab-{int(time.time())}")
    spent = time.time() - t0
    res = out["assemble_result"]
    (out_dir / "new_result.json").write_text(
        json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
    v = _judge(res["detailed_extraction"], res["summary_tags"], dialogue)
    meta, q = res["meta"], res["quality"]
    biggest = max([g.get("prompt_chars") or 0 for g in q["groups"].values()]
                  + [q["summaries"]["prompt_chars"] // max(1, len(SUMMARY_TAGS))])
    print(f"  送进模型合计 {meta['prompt_chars_total']:,} 字，单组最大 {biggest:,} 字，"
          f"{meta['model_calls']} 次调用，墙钟 {spent:.1f}s")
    print(f"  对象 {v['objects']} 个 / 维度 {v['dims_present']}/21 / 违规 {violations(v)} 条；"
          f"补齐 {len(q['fallbacks'])} 项、就地修 {len(q['repairs'])} 笔")
    return {"kind": "new", "model": meta.get("model") or model, "judge": v,
            "calls": meta["model_calls"], "in_chars": meta["prompt_chars_total"],
            "out_chars": len(json.dumps(res, ensure_ascii=False)),
            "max_prompt": biggest, "secs": round(spent, 1),
            "dialogue_chars": len(dialogue), "quality": q, "meta": meta,
            "parse_error": None}


# ---------------------------------------------------------------------------
# 对照表
# ---------------------------------------------------------------------------

def _fmt(v, cap: int = 3) -> str:
    if v is None:
        return "（没跑）"
    if not v:
        return "0"
    head = "; ".join(str(x) for x in list(v)[:cap])
    return f"{len(v)}：" + head + (" …" if len(v) > cap else "")


def _ran(rec: dict) -> bool:
    """这一组到底跑没跑：没跑的别拿 0 冒充结果。"""
    return bool(rec and (rec.get("calls") or rec.get("judge")))


def report(old: dict, new: dict) -> None:
    print("\n" + "=" * 74)
    print("对照 · 同一模型、同一份对话")
    print("=" * 74)
    oj = old.get("judge")
    nj = (new or {}).get("judge")
    rows = [
        ("模型调用次数", _n(old.get("calls")), _n((new or {}).get("calls"))),
        ("送进模型的字数", _n(old.get("in_chars")), _n((new or {}).get("in_chars"))),
        ("单次最大 prompt", _n(old.get("max_prompt")), _n((new or {}).get("max_prompt"))),
        ("交出来的字数", _n(old.get("out_chars")), _n((new or {}).get("out_chars"))),
        ("墙钟耗时", f"{old.get('secs', 0)}s", f"{(new or {}).get('secs', 0)}s"),
        ("能不能解析成 JSON",
         "（没跑）" if not _ran(old) else
         ("否 — " + str(old.get("parse_error"))[:46] if old.get("parse_error") else "是"),
         "（没跑）" if not _ran(new) else "是"),
        ("覆盖维度（/21）", _n(oj and oj["dims_present"]), _n(nj and nj["dims_present"])),
        ("漏维度", _fmt(oj and oj["missing_ids"]), _fmt(nj and nj["missing_ids"])),
        ("非法枚举取值", _fmt(oj and oj["illegal"]), _fmt(nj and nj["illegal"])),
        ("多值合并写法", _fmt(oj and oj["merged"]), _fmt(nj and nj["merged"])),
        ("条数越界", _fmt(oj and oj["over_cap"]), _fmt(nj and nj["over_cap"])),
        ("字段缺失", _fmt(oj and oj["no_fields"]), _fmt(nj and nj["no_fields"])),
        ("证据不是原话", _fmt(oj and oj["fake_quote"]), _fmt(nj and nj["fake_quote"])),
        ("引文是真话但拼接", _fmt(oj and oj["stitched_quote"]),
         _fmt(nj and nj["stitched_quote"])),
        ("总结标签缺", _fmt(oj and oj["summary_missing"]), _fmt(nj and nj["summary_missing"])),
        ("违规总条数", violations(oj) if oj else "解析失败，无从判起",
         violations(nj) if nj else "—"),
    ]
    w = max(len(r[0]) for r in rows)
    for name, a, b in rows:
        print(f"{name:<{w}}  旧 {a}")
        print(f"{'':<{w}}  新 {b}")
    if new:
        q = new["quality"]
        print("\n新流程这本账是它自己记的（不是判卷判出来的）：")
        print("  repair_actions = " + json.dumps(q["repair_actions"], ensure_ascii=False))
        print(f"  补齐 {len(q['fallbacks'])} 项 · 修复 {len(q['repairs'])} 笔 · "
              f"总结跳过 {len(q['summaries']['skipped_for_no_fact'])} 个 · "
              f"对话裁剪 {json.dumps(q['dialogue'], ensure_ascii=False)}")
        print("  每组调用/字数 " + json.dumps(
            {k: (g["attempts"], g["prompt_chars"]) for k, g in q["groups"].items()},
            ensure_ascii=False))


def _n(x) -> str:
    return "—" if x is None else (f"{x:,}" if isinstance(x, int) else str(x))


async def main() -> int:
    ap = argparse.ArgumentParser(description="标签提取：大 prompt vs 流程 实测对照")
    ap.add_argument("--corpus", default=str(_DEFAULT_CORPUS or ""),
                    help="样本文件（prompt 与「以下为分析文本」+ 对话连写的 txt）")
    ap.add_argument("--only", choices=["old", "new", "both"], default="both")
    ap.add_argument("--model", default="", help="留空 = 用 .env 里的 DASHSCOPE_MODEL")
    ap.add_argument("--out", default=str(_ROOT / "tmp" / "ab_tag_extract"),
                    help="两组原始返回落盘目录，方便复核")
    a = ap.parse_args()
    sample = Path(a.corpus) if a.corpus else None
    if not sample or not sample.exists():
        print("没找到样本文件，用 --corpus 指一份（prompt 与对话连写的 txt）")
        return 2
    instr, dialogue = split_corpus(sample.read_text(encoding="utf-8-sig"))
    model = a.model or os.getenv("DASHSCOPE_MODEL", "qwen-max")
    out_dir = Path(a.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"样本：指令段 {len(instr):,} 字 + 对话段 {len(dialogue):,} 字 · 模型 {model} · "
          f"key 在环境里 = {bool(os.getenv('DASHSCOPE_API_KEY'))}")
    old = await run_old(instr, dialogue, model, out_dir) if a.only in ("old", "both") else {}
    new = await run_new(dialogue, a.model, out_dir) if a.only in ("new", "both") else {}
    if old or new:
        report(old, new)
    print(f"\n两组原始返回：{out_dir}")
    return 0


if __name__ == "__main__":
    from dotenv import load_dotenv      # 只把 .env 读进本进程，不改文件
    load_dotenv(_ROOT / ".env", override=False)
    raise SystemExit(asyncio.run(main()))
