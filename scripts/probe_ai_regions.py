# -*- coding: utf-8 -*-
"""真跑一次「一张抓图 → 候选区域」，把 token 和钱量出来（不是打桩，会真扣费）。

用法::

    set -a; . ./.env; set +a
    .venv/Scripts/python.exe scripts/probe_ai_regions.py > logs/probe_regions.out 2>&1

为什么要单独一个脚本：``POST /api/ai/regions`` 现在回的那格 ``usage`` 就是这个流程的账，
用它量一次就够；这里只剩一件接口做不到的事 —— 同一张图把思考开关钳成「默认」和「关」
各跑一遍做对照。所以只替最下面那一层（``alarm_core.vl_completion``）的 ``enable_thinking``，
记账仍走 ``suggest_regions`` 传下来的那个桶，不在脚本里另立第二个桶。提示词、清洗闸、
档位解析、备用档一律照真跑。

图片默认用宏视提供的真实抓图，因为「一张图多少钱」主要由画面分辨率决定，
拿 1x1 的测试图量出来的数不能拿去报价。
"""
import asyncio
import base64
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

from common import alarm_core as core  # noqa: E402
from common import llm_client  # noqa: E402

DEFAULT_IMAGE = ROOT / "deliverables" / "AI值守-H5设置界面模拟" / "assets" / "双目-门店广场.jpeg"
MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
        ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp"}


def _force_thinking(thinking: bool | None):
    """把 ``vl_completion`` 换成只钳思考开关的同一条调用，桶照原路往下传。"""
    origin = llm_client.vl_completion

    async def wrapped(system, user, image_url, model=None, usage_out=None, **kw):
        started = time.perf_counter()
        kw.pop("enable_thinking", None)
        try:
            return await origin(system, user, image_url, model=model,
                                enable_thinking=thinking, usage_out=usage_out)
        finally:
            # 秒数留在自己那份桶里：那是本脚本的观测量，不是模型网关回的账
            (usage_out if usage_out is not None else {})["secs"] = round(
                time.perf_counter() - started, 1)
    return wrapped


async def one_shot(image: Path, thinking: bool | None) -> dict:
    data = image.read_bytes()
    src = f"data:{MIME.get(image.suffix.lower(), 'image/jpeg')};base64,"
    src += base64.b64encode(data).decode()
    usage: dict = {}
    core.vl_completion = _force_thinking(thinking)
    started = time.perf_counter()
    try:
        r = await core.suggest_regions(src, usage_out=usage)
        err = ""
    except Exception as e:  # 量成本也要量失败形态：钱花了没结果是另一种答案
        r, err = {"regions": []}, f"{type(e).__name__}: {e}"
    usage["secs_total"] = round(time.perf_counter() - started, 1)
    return {"thinking": thinking, "regions": r["regions"], "model": r.get("model", ""),
            "error": err, "usage": usage}


def report(res: dict, image: Path, kb: int) -> None:
    u = res["usage"]
    print(f"\n=== 思考开关：{'默认（不下发这个键）' if res['thinking'] is None else ('开' if res['thinking'] else '关')} ===")
    print(f"档位：{res['model'] or '（没出结果）'}｜图片 {kb} KB｜用时 {u.get('secs_total')} 秒")
    if res["error"]:
        print(f"失败：{res['error']}")
    # 桶里的键名来自 llm_client.add_usage（prompt/completion/total/cached/reasoning/calls），
    # 不是响应体里的 prompt_tokens —— 上一版照抄响应字段名，账读成 None 白烧一次调用。
    print(f"调用次数：{u.get('calls')}｜输入 {u.get('prompt')}｜输出 {u.get('completion')}"
          f"｜合计 {u.get('total')}｜缓存命中 {u.get('cached', 0)}｜思考 {u.get('reasoning', 0)}")
    for x in res["regions"]:
        b = x["bbox"]
        print(f"  · {x['name']}：[{b[0]}, {b[1]}, {b[2]}, {b[3]}]"
              f" → 画面 {b[0] * 100:.0f}% , {b[1] * 100:.0f}% 起，"
              f"{(b[2] - b[0]) * 100:.0f}% × {(b[3] - b[1]) * 100:.0f}%")


async def main() -> None:
    image = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_IMAGE
    if not image.exists():
        raise SystemExit(f"没有这张图：{image}")
    key = llm_client.get_api_key()
    print(f"图片：{image}\nDASHSCOPE_API_KEY：{'已从环境读到' if key else '没配（这一趟跑不了）'}"
          f"｜视觉档：{llm_client.default_vl_model()}")
    if not key:
        raise SystemExit(2)
    kb = image.stat().st_size // 1024
    for thinking in (None, False):
        report(await one_shot(image, thinking), image, kb)


if __name__ == "__main__":
    asyncio.run(main())
