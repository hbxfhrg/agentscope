# -*- coding: utf-8 -*-
"""性能验收用的压测脚本：四个场景，一次跑完，全程不调大模型。

对着一个**已经在跑**的服务打，不改代码、不重启服务：

    python scripts/loadtest.py                          # 四个场景（默认量级：读 300 / 提交 200 / 订阅 12）
    python scripts/loadtest.py --scenario read          # 只跑一个
    python scripts/loadtest.py --total 500 --concurrency 50
    python scripts/loadtest.py --scenario sse --watchers 30 --hold 60 --sse-backlog 3000
    python scripts/loadtest.py --base-url http://10.0.0.5:8000 --json report.json
    python scripts/loadtest.py --purge                  # 收尾直连任务库删掉自己写的行

四个场景各自回答文档 §7.5「性能验收」里的一句话：

- **read** —— 响应时间。挑三个真会被人反复点的读接口：运行时自描述（每次带一次
  全表状态聚合）、流程清单（纯内存，给个「框架本身多快」的底）、编排台的段清单
  （读库 + 现算默认值，是后台最重的那类读）。
- **submit** —— 并发。``POST /api/ai/tasks`` 登记 ``alarm_recognize``，走「模拟实际
  操作」那条内部通道（``perception_stand_in``）跳过视觉模型：判定链一步不少
  （receive → 感知清洗 → 时间窗 → 规则匹配），钱一分不花。
- **drain** —— 稳定性。上面那批任务从提交到全部落终态要多久：端到端耗时分布（只抽样
  ``--drain-watch`` 条，其余不轮询）+ 由 worker 节点计数现算的队列消化速率。这一项量的
  是 worker 池，不是 HTTP，``FLOW_WORKER_CONCURRENCY`` 设成 3 时它会明显低于 submit 的
  吞吐 —— 这是设计如此，不是瓶颈被藏起来了。
- **sse** —— 并发订阅。先把一批免费任务压进队列，再开 M 条长连接挂在队尾那些「还
  没轮到」的任务上（``/api/ai/tasks/{id}/stream``），一条任务落终态、那条流自己 end，
  就把这个窗口挪到下一个还在排队的任务 —— 生产上「运维中心同时开着 M 个窗口」占着
  连接池和每 0.4 秒一轮轮询的，正是这一段（挂起 awaiting 的任务服务端会主动收尾这条
  流，不占连接）。量首帧延迟、帧间隔、峰值同时开着几条、连接时长覆盖度、掉线原因。
  读数前先核 ``coverage_pct``：队列在 ``--hold`` 结束前就排空时（``exhausted``），这一轮
  量到的是队列消化速度而不是连接上限，加大 ``--sse-backlog`` 再跑。

跑之前要知道的三件事：

1. **量级按你的部署位置读**。开发机到公网 RDS 一个来回 25 ms，这一档数字搬到同 VPC
   内网会整体好 5~10 倍；把开发库上的数字当成客户环境的验收数字是错的。
2. **它会往任务表里写行**（``biz_key`` 前缀 ``lt-<时间戳>``），跑完打印一段可直接粘贴
   的清理 SQL。带 ``--purge`` 时脚本自己按同一前缀删，删完再数一遍确认为 0。
3. **别在演示中途跑**。submit/drain 会占满 worker 池，sse 会吃掉连接池，那几分钟
   看板是会卡的。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import sys
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "app"))

import httpx  # noqa: E402

TERMINAL = {"succeeded", "failed", "canceled"}


# ---------------------------------------------------------------------------
# 入参与鉴权
# ---------------------------------------------------------------------------
def _api_key(explicit: str | None) -> str:
    """入口密钥：命令行 > 进程环境 > 项目根 .env。只用来带请求头，绝不打印。"""
    if explicit:
        return explicit.strip()
    k = (os.getenv("API_KEY") or "").strip()
    if k:
        return k
    env_file = _ROOT / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("API_KEY="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def _client(base: str, key: str, *, pool: int) -> httpx.AsyncClient:
    headers = {"X-API-Key": key} if key else {}
    # trust_env=False：这台机器的 NO_PROXY 里挂着 `[::1]`，httpx 0.28 会把它当 URL
    # 解析成 port=":1]" 并当场抛 InvalidURL。压测打的是本机/内网地址，本来也不该走
    # 系统代理，所以直接关掉读环境，而不是要求每个调用方先去改 NO_PROXY。
    return httpx.AsyncClient(
        base_url=base, headers=headers, trust_env=False,
        timeout=httpx.Timeout(connect=10.0, read=120.0, write=30.0, pool=30.0),
        limits=httpx.Limits(max_connections=pool, max_keepalive_connections=pool),
    )


# ---------------------------------------------------------------------------
# 统计
# ---------------------------------------------------------------------------
def _pct(xs: list[float], p: float) -> float:
    if not xs:
        return 0.0
    s = sorted(xs)
    idx = min(len(s) - 1, max(0, int(round(p / 100.0 * (len(s) - 1)))))
    return s[idx]


def _summary(latencies: list[float], errors: list[str]) -> dict:
    """一段延迟样本 → 一行报表。毫秒；错误按原因去重计数，不看条数看不出问题在哪。"""
    out = {
        "n": len(latencies) + len(errors),
        "ok": len(latencies),
        "failed": len(errors),
        "error_kinds": {},
    }
    for e in errors:
        out["error_kinds"][e] = out["error_kinds"].get(e, 0) + 1
    if latencies:
        out.update({
            "mean_ms": round(statistics.fmean(latencies), 1),
            "p50_ms": round(_pct(latencies, 50), 1),
            "p95_ms": round(_pct(latencies, 95), 1),
            "p99_ms": round(_pct(latencies, 99), 1),
            "max_ms": round(max(latencies), 1),
        })
    return out


def _why(resp: httpx.Response, exc: Exception | None) -> str:
    """一次失败的说法。状态码 + 信封里的 error/code 都收进来，只写码看不出为什么红。"""
    if exc is not None:
        return f"{type(exc).__name__}"
    try:
        body = resp.json()
        detail = f"{body.get('error') or ''} {body.get('code') or ''}".strip()
    except Exception:
        detail = (resp.text or "")[:80]
    return f"HTTP {resp.status_code}{' ' + detail if detail else ''}"


# ---------------------------------------------------------------------------
# 场景一：读接口响应时间
# ---------------------------------------------------------------------------
READ_ENDPOINTS = [
    ("/api/ai/runtime", "运行时自描述（含一次全表状态聚合）"),
    ("/api/flow/list", "流程清单（纯内存注册表）"),
    ("/api/flow/config/nodes?type=alarm_recognize", "编排台段清单（读库 + 现算默认值）"),
]


async def scenario_read(c: httpx.AsyncClient, args, state: dict) -> dict:
    rows = {}
    sem = asyncio.Semaphore(args.concurrency)
    for path, note in READ_ENDPOINTS:
        lat, errs = [], []

        async def one(path: str = path) -> None:
            async with sem:
                t0 = time.perf_counter()
                try:
                    r = await c.get(path)
                    if r.status_code == 200 and r.json().get("ok"):
                        lat.append((time.perf_counter() - t0) * 1000)
                    else:
                        errs.append(_why(r, None))
                except Exception as e:  # 连接被拒/超时都算失败样本，不中断整轮
                    errs.append(_why(None, e))

        wall0 = time.perf_counter()
        await asyncio.gather(*[one() for _ in range(args.total)])
        wall = time.perf_counter() - wall0
        rows[path] = {"note": note, "rps": round(len(lat) / max(1e-6, wall), 1),
                      **_summary(lat, errs)}
    return {"per_endpoint": rows}


# ---------------------------------------------------------------------------
# 场景二/三：提交吞吐 + 队列消化
# ---------------------------------------------------------------------------
def _stand_in_payload(tag: str, i: int, ns: str = "") -> dict:
    """一条「报警事件」的入参。感知替身由 ``common.alarm_sim`` 现给，和模拟页同一份剧本。

    不在脚本里抄一份感知 JSON：清单以后收紧（新标签、框越界）时，抄的那份会变成
    一个「压测能过、真图不能过」的假绿灯。

    ``ns`` 是 biz_key 的命名段：submit 那批和 sse 那批要各占一段，不然同一轮里
    「非终态复用同一 biz_key」会让第二批直接拿到第一批的任务号。
    """
    from common import alarm_sim as sim

    return {
        "type": "alarm_recognize",
        "biz_key": f"{tag}{ns}:{i}",
        "wait_secs": 0,
        "input": {
            "text": json.dumps({
                "image_url": f"https://example.invalid/{tag}-{i}.jpg",
                "captured_at": None,
                "event_id": f"{tag}-{i}",
                "device_id": f"dev-{i % 20}",
                "config": {"focus_events": ["人员进入"], "mute_events": []},
            }, ensure_ascii=False),
            "perception_stand_in": sim.perception_for("event:车辆出现"),
        },
    }


async def _submit_burst(c: httpx.AsyncClient, args, n: int, ns: str,
                        concurrency: int | None = None
                        ) -> tuple[list[str], list[float], list[str], float, float]:
    """并发提交 ``n`` 条免费任务，回 (任务号, 单条延迟, 失败说法, 起始墙钟, 耗时)。

    提交这一动作在两个场景里是同一段代码（submit 量吞吐、sse 先压出队列积压），
    写两遍迟早会漂成「sse 那批的入参和 submit 那批不一样」。
    """
    sem = asyncio.Semaphore(concurrency or args.concurrency)
    lat, errs, ids = [], [], []

    async def one(i: int) -> None:
        async with sem:
            t0 = time.perf_counter()
            try:
                r = await c.post("/api/ai/tasks", json=_stand_in_payload(args.tag, i, ns))
                if r.status_code == 200 and r.json().get("ok"):
                    lat.append((time.perf_counter() - t0) * 1000)
                    ids.append(r.json()["data"]["task_id"])
                else:
                    errs.append(_why(r, None))
            except Exception as e:
                errs.append(_why(None, e))

    wall0 = time.perf_counter()
    await asyncio.gather(*[one(i) for i in range(n)])
    return ids, lat, errs, wall0, time.perf_counter() - wall0


async def scenario_submit(c: httpx.AsyncClient, args, state: dict) -> dict:
    ids, lat, errs, wall0, wall = await _submit_burst(c, args, args.total, "")
    state["submitted"] = {"task_ids": ids, "started": wall0, "wall": wall}
    return {"throughput_rps": round(len(ids) / max(1e-6, wall), 1),
            "wall_secs": round(wall, 2), **_summary(lat, errs)}


async def _node_counts(c: httpx.AsyncClient) -> tuple[int, int] | None:
    """本节点的 (已完成, 已失败) 计数；取不到回 None。"""
    try:
        r = await c.get("/api/ai/runtime")
        rt = ((r.json().get("data") or {}).get("runtime")) or {}
        return int(rt.get("completed", 0)), int(rt.get("failed", 0))
    except Exception:
        return None


async def scenario_drain(c: httpx.AsyncClient, args, state: dict) -> dict:
    """队列消化：抽样的端到端耗时 + 由 worker 计数现算的消化速率。

    两件分开量，因为一件会污染另一件：

    - **耗时分布**只盯 ``--drain-watch`` 条（默认 12，均匀铺在整批里、一定含最后一条）。
      前一版给每条任务都开一个 0.25 秒的轮询，200 条就是 800 q/s 的详情查询 —— 把开发库
      的往返和连接池吃干净，量出来的「消化速度」其实是脚本自己造成的排队。
    - **什么时候算排空**看 ``/api/ai/runtime`` 的节点计数：一轮一次请求，比 ``本批任务数``
      的增量到位就记下耗时。这一格是这一场景真正的吞吐来源，抽样轮询只负责形状。
      计数是本节点的全部工作（不只这一批），所以同一时间别在别人那边跑流程；
      ``other_work`` 报出多出来的那部分，为 0 时这一轮的 drain_rps 就是干净的。
    """
    ids = state.get("submitted", {}).get("task_ids") or []
    if not ids:
        return {"skipped": "这一轮没提交成功任何任务，没有可等的队列"}
    started = state["submitted"]["started"]
    deadline = time.perf_counter() + args.drain_timeout
    watch_n = max(1, min(args.drain_watch, len(ids)))
    # 均匀取样并保证最后一条在里：队尾那条落终态的时刻才代表整批排空
    sample = [ids[round(i * (len(ids) - 1) / (watch_n - 1))] for i in range(watch_n)] \
        if watch_n > 1 else [ids[-1]]
    base = await _node_counts(c)
    per: dict[str, tuple[float, str]] = {}
    drained: dict[str, float] = {}

    async def poll(task_id: str) -> None:
        while time.perf_counter() < deadline and task_id not in per:
            try:
                r = await c.get(f"/api/ai/tasks/{task_id}")
                st = (r.json().get("data") or {}).get("status") if r.status_code == 200 else None
                if st in TERMINAL:
                    per[task_id] = (time.perf_counter(), st)
                    return
            except Exception:
                pass
            await asyncio.sleep(args.poll_interval)

    async def watch_node() -> None:
        if base is None:
            return
        while time.perf_counter() < deadline and not drained:
            now = await _node_counts(c)
            if now is not None:
                done = (now[0] - base[0]) + (now[1] - base[1])
                if done >= len(ids):
                    drained["at"] = time.perf_counter()
                    drained["delta"] = done
                    return
            await asyncio.sleep(args.poll_interval)

    await asyncio.gather(*[poll(t) for t in sample], watch_node())
    lat = [t - started for t, _ in per.values()]
    done = [t for t, s in per.values() if s in TERMINAL]
    drain_wall = (drained.get("at", time.perf_counter()) - started) if drained else None
    return {
        "tasks": len(ids),
        "sample_n": len(sample),
        "settled": len(done),
        "timed_out": len(sample) - len(done),
        "status_kinds": {s: sum(1 for _, x in per.values() if x == s)
                         for s in {s for _, s in per.values()}},
        "e2e_p50_ms": round(_pct(lat, 50) * 1000, 1),
        "e2e_p95_ms": round(_pct(lat, 95) * 1000, 1),
        "e2e_max_ms": round((max(lat) if lat else 0) * 1000, 1),
        "drain_secs": round(drain_wall, 1) if drain_wall else None,
        "drain_rps": (round(len(ids) / max(1e-6, drain_wall), 2)
                      if drain_wall else None),
        "other_work": (drained.get("delta", 0) - len(ids)) if drained else None,
    }


# ---------------------------------------------------------------------------
# 场景四：SSE 并发订阅
# ---------------------------------------------------------------------------
async def scenario_sse(c: httpx.AsyncClient, args, state: dict) -> dict:
    """M 条真·长连接挂在「还在排队的任务」上，量首帧、帧间隔、连接时长与掉线。

    形状要对齐生产，而不是「随便开着 M 条连接」：任务挂起（awaiting）时服务端会主动
    收尾这条流、前端收到 end 也不重连（``api.tasks.stream_task_events``），所以真正
    长期占着连接池和「每 0.4 秒一轮轮询」的，是任务处于 pending/running 的那段。于是
    这一场景先把一批免费任务压进队列，再把 M 条连接挂在队尾那些「还得等一会儿才轮到」
    的任务上；某条任务落了终态、那条流自己 end 了，就把这个窗口挪到下一个还在排队的
    任务（等价于运维点开另一张任务卡）。

    因此重连次数由队列长度天然封顶，不会变成把服务打爆的热重连循环 —— 前一版直接对
    同一条已 end 的流无限重开，10 秒里开出 1140 条连接，量到的是脚本自己制造的故障。
    队列在 hold 结束前排空时（``exhausted``）这一轮的订阅时长不够，读数是「队列消化速度」
    而不是「连接上限」，把 ``--sse-backlog`` 加大再跑。
    """
    backlog = args.sse_backlog or max(args.total, args.watchers * 10)
    ids, _, errs, _, sub_wall = await _submit_burst(
        c, args, backlog, ":sse", concurrency=min(backlog, 50))
    if not ids:
        return {"skipped": f"没排起队列，没有可订阅的任务（提交失败 {len(errs)} 条）"}

    # 每个窗口拿一段交错的任务，且从最靠队尾的开始：越晚提交的那批在 hold 期内还压在队列里，
    # 这条流才有真东西可等；早提交的那批已经跑完了，挂上去只会拿到「一帧 + end」。
    plan = [list(reversed(ids[i::args.watchers])) for i in range(args.watchers)]
    first, gaps = [], []
    frames = connections = dropped = pings = 0
    open_now = peak_open = 0
    open_secs = 0.0
    drop_kinds: dict[str, int] = {}

    def _drop(why: str) -> None:
        nonlocal dropped
        dropped += 1
        drop_kinds[why] = drop_kinds.get(why, 0) + 1

    async def watch(i: int) -> None:
        nonlocal frames, connections, pings, open_now, peak_open, open_secs
        for task_id in plan[i]:
            t0 = time.perf_counter()
            if t0 >= t_end:
                return
            open_now += 1
            peak_open = max(peak_open, open_now)
            prev = None
            try:
                async with c.stream("GET", f"/api/ai/tasks/{task_id}/stream") as r:
                    if r.status_code != 200:
                        # 流式响应不先把正文读出来就取不到 json；这条分支只在服务真回
                        # 错误信封时走，读一小段不影响计时
                        await r.aread()
                        _drop(_why(r, None))
                    else:
                        connections += 1
                        async for line in r.aiter_lines():
                            if not line:
                                continue
                            now = time.perf_counter()
                            if line.startswith(":"):
                                # 服务端 15 秒没事件会发一行注释保活。它不是数据帧，但它是
                                # 「这条连接还活着」的唯一证据：只数 data: 会把「队列压着、
                                # 任务还没轮到」误读成掉线。
                                pings += 1
                            elif line.startswith("data:"):
                                frames += 1
                                if prev is None:
                                    first.append(now - t0)
                                else:
                                    gaps.append(now - prev)
                                prev = now
                            if now >= t_end:
                                return
            except Exception as e:
                _drop(_why(None, e))
            finally:
                open_secs += time.perf_counter() - t0
                open_now -= 1
            await asyncio.sleep(args.reconnect_secs)

    t_end = time.perf_counter() + args.hold
    stalled = False
    # 单条流在 hold 到点前被服务端压住（队列排空前不推帧、保活注释又要 15 秒才发一行），
    # 那一条 read 就会拖过 wait_for 的余量。上一版没接这个 TimeoutError：整份报表直接崩掉，
    # read/submit/drain 三档已经量出来的数字跟着一起没了。现在收下来标在 stalled 里。
    try:
        await asyncio.wait_for(
            asyncio.gather(*[watch(i) for i in range(args.watchers)],
                           return_exceptions=True),
            timeout=args.hold + 45)
    except asyncio.TimeoutError:
        stalled = True
    # 收完把还排在队里的那批撤掉：留在库里会一直被 sweeper 当孤儿看着
    canceled = await _cancel_prefix(c, "alarm_recognize", f"{args.tag}:sse")
    want = args.watchers * args.hold
    return {
        "watchers": args.watchers,
        "hold_secs": args.hold,
        "backlog": len(ids),
        # 排在订阅之前的那一段提交：这一场景的总耗时里有多少不是「开着连接」，看这一格
        "submit_secs": round(sub_wall, 1),
        "streams_opened": connections,
        "dropped": dropped,
        "drop_kinds": drop_kinds,
        "stalled": stalled,
        "frames": frames,
        "keepalive_pings": pings,
        "connected_secs": round(open_secs, 1),
        # 这一格是这一轮到底「同时开着几条」的证据：拿它除以 --watchers 就是有没有开满
        "peak_open": peak_open,
        "coverage_pct": round(min(100.0, 100 * open_secs / want), 1) if want else 0.0,
        "exhausted": open_secs < want * 0.9,
        "first_frame_p50_ms": round(_pct(first, 50) * 1000, 1),
        "first_frame_max_ms": round((max(first) if first else 0) * 1000, 1),
        "gap_p95_ms": round(_pct(gaps, 95) * 1000, 1),
        "gap_max_ms": round((max(gaps) if gaps else 0) * 1000, 1),
        "submit_failed": len(errs),
        "canceled": canceled,
    }


async def _cancel_prefix(c: httpx.AsyncClient, flow_type: str, tag: str) -> int:
    """按 biz_key 前缀把这一轮起的**非终态**任务全部取消（SSE 场景只留这一种收尾手段）。

    逐个状态各查一遍而不是翻全表：本轮写的行会混着一大批已落终态的，它们既不该被取消，
    也不该占满 ``limit``。列表接口没有「前缀筛」，能筛的只有流程和状态。
    """
    n = 0
    for status in ("pending", "running", "awaiting"):
        try:
            r = await c.get("/api/ai/tasks", params={"type": flow_type, "status": status,
                                                     "limit": 500})
            items = ((r.json().get("data") or {}).get("items")) or []
        except Exception:
            continue
        for it in items:
            if not str(it.get("biz_key", "")).startswith(f"{tag}:sse"):
                continue
            try:
                await c.post(f"/api/ai/tasks/{it['task_id']}/cancel")
                n += 1
            except Exception:
                pass
    return n


SCENARIOS = {
    "read": scenario_read,
    "submit": scenario_submit,
    "drain": scenario_drain,
    "sse": scenario_sse,
}


# ---------------------------------------------------------------------------
# 收尾清理
# ---------------------------------------------------------------------------
CLEANUP_SQL = """-- 这一轮压测写进任务表的行（前缀 {tag}）。按顺序执行，MySQL / SQLite 都能直接跑。
DELETE FROM flow_task_steps WHERE task_id IN (SELECT task_id FROM flow_tasks WHERE biz_key LIKE '{tag}%');
DELETE FROM flow_task_events WHERE task_id IN (SELECT task_id FROM flow_tasks WHERE biz_key LIKE '{tag}%');
DELETE FROM flow_tasks WHERE biz_key LIKE '{tag}%';
-- 核对（三条都应为 0）：
SELECT COUNT(*) AS left_tasks FROM flow_tasks WHERE biz_key LIKE '{tag}%';"""


async def purge(tag: str) -> tuple[int, int]:
    """直连任务库按前缀删。删完再数一次，返回（删掉的行数, 剩余行数）。

    走脚本自己的库连接、而不是加一个「按前缀删任务」的后台接口：删除面一旦进了
    接口就成了对外契约，还得配权限，而这件事只有跑压测的人需要做。
    """
    from sqlalchemy import delete, func, select

    from common import task_db

    await task_db.init_db()
    like = f"{tag}%"
    async with task_db.session() as s:
        ids = list((await s.execute(
            select(task_db.FlowTaskRow.task_id)
            .where(task_db.FlowTaskRow.biz_key.like(like)))).scalars())
        removed = 0
        for model in (task_db.FlowTaskStepRow, task_db.FlowTaskEventRow,
                      task_db.FlowTaskRow):
            if not ids:
                break
            res = await s.execute(delete(model).where(model.task_id.in_(ids)))
            removed += res.rowcount or 0
        await s.commit()
        left = (await s.execute(
            select(func.count()).select_from(task_db.FlowTaskRow)
            .where(task_db.FlowTaskRow.biz_key.like(like)))).scalar() or 0
    await task_db.dispose_db()
    return removed, left


# ---------------------------------------------------------------------------
# 报表
# ---------------------------------------------------------------------------
def _print(tag: str, base: str, results: dict) -> None:
    print(f"\n{'=' * 74}\n压测目标 {base}    运行标记 {tag}\n{'=' * 74}")
    for name, res in results.items():
        print(f"\n[{name}]  耗时 {res.get('secs')}s")
        for k, v in res.items():
            if k == "secs":
                continue
            if k == "per_endpoint":
                for path, row in v.items():
                    body = "  ".join(f"{a}={b}" for a, b in row.items() if a != "note")
                    print(f"  {path}\n      {body}    — {row.get('note', '')}")
            elif isinstance(v, dict):
                print(f"  {k}: " + "  ".join(f"{a}={b}" for a, b in v.items()))
            else:
                print(f"  {k} = {v}")


async def main() -> int:
    ap = argparse.ArgumentParser(description="AI 服务后端性能压测（不调模型）")
    ap.add_argument("--base-url", default="http://127.0.0.1:8000")
    ap.add_argument("--api-key", default=None, help="入口 X-API-Key；默认读环境/.env")
    ap.add_argument("--scenario", default="all", choices=[*SCENARIOS, "all"])
    ap.add_argument("--total", type=int, default=300, help="read/submit 每档请求数")
    ap.add_argument("--concurrency", type=int, default=30)
    ap.add_argument("--watchers", type=int, default=12, help="SSE 并发订阅条数")
    ap.add_argument("--hold", type=float, default=20.0, help="SSE 这一轮总共开多久")
    ap.add_argument("--sse-backlog", type=int, default=0,
                    help="SSE 场景先压进队列的免费任务数；0=取 max(--total, watchers*10)")
    ap.add_argument("--reconnect-secs", type=float, default=1.0,
                    help="一条流 end 之后隔多久才开下一条（模拟人换窗口）")
    ap.add_argument("--poll-interval", type=float, default=0.25)
    ap.add_argument("--drain-watch", type=int, default=12,
                    help="drain 抽样轮询的任务条数（其余只由 worker 计数判断排空）")
    ap.add_argument("--drain-timeout", type=float, default=300.0)
    ap.add_argument("--json", dest="json_out", default=None, help="把结果写成一份 JSON 报表")
    ap.add_argument("--purge", action="store_true", help="跑完直连任务库删掉本轮写的行")
    args = ap.parse_args()

    args.tag = f"lt-{time.strftime('%Y%m%d-%H%M%S')}"
    key = _api_key(args.api_key)
    names = list(SCENARIOS) if args.scenario == "all" else [args.scenario]
    # drain 单独跑没有意义（它等的是 submit 那批），带上 --scenario drain 时自动补一次提交
    if args.scenario == "drain":
        names = ["submit", "drain"]

    state: dict = {}
    results: dict = {}
    async with _client(args.base_url, key, pool=max(args.concurrency, args.watchers) + 8) as c:
        try:
            alive = await c.get("/api/ai/runtime", timeout=10)
        except Exception as e:
            print(f"服务连不上 {args.base_url}：{type(e).__name__}\n"
                  f"先起服务（scripts/restart.ps1），或 --base-url 指到目标环境")
            return 2
        if alive.status_code != 200:
            print(f"服务在，但 /api/ai/runtime 回 {alive.status_code}"
                  f"{'（缺 X-API-Key？）' if key == '' or alive.status_code == 401 else ''}")
            return 2
        for name in names:
            t0 = time.perf_counter()
            results[name] = await SCENARIOS[name](c, args, state)
            results[name]["secs"] = round(time.perf_counter() - t0, 1)
            print(f"  · {name} 跑完（{results[name]['secs']}s）")

    _print(args.tag, args.base_url, results)
    print("\n" + CLEANUP_SQL.format(tag=args.tag))
    if args.purge:
        removed, left = await purge(args.tag)
        print(f"\n[--purge] 本轮写的行：删掉 {removed} 行，按前缀复查剩 {left} 行"
              + ("（干净）" if left == 0 else "  ← 没删净，用上面的 SQL 再核一次"))
    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps({"tag": args.tag, "base_url": args.base_url,
                        "at": time.strftime("%Y-%m-%d %H:%M:%S"), "results": results},
                       ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n报表已写入 {args.json_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
