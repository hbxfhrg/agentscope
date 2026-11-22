# -*- coding: utf-8 -*-
"""流程改造 + 后台应用的验证入口：四层，从快到慢，各自验不同的东西。

    python scripts/verify_flow.py                      # 只跑 contract（安全，不碰网络/DB）
    python scripts/verify_flow.py --layer e2e          # 对着已在 :8000 的服务跑活链路
    python scripts/verify_flow.py --layer admin        # 后台管理接口（设置中心 + 报表）
    python scripts/verify_flow.py --layer size         # 真实 MySQL 上量写放大与响应体积
    python scripts/verify_flow.py --layer all          # 四层依次跑

四层的分工：

- **contract**：内存 SQLite 跑 `app/tests` 二十套用例，验的是「接口给的形状对不对」——
  大正文收成引用、回调拿到全文、步骤条单条 upsert、详情 trace 不再重复带预览、
  节点相关方法的解析与按符号保存、设置中心的优先级与校验、标签提取那条流程的
  补齐与就地修复、新流程目录重扫就能挂上、提示词按段拆开后默认值与审查过的那版
  逐字相同且「值域改一处、prompt 与校验器一起变」、整份模板的默认正文由块清单推导且
  与逐段拼装逐字节相同、MySQL 建库前把驱动断掉的 bytes 转义补上、贴一份提示词让模型
  拆解那一层「草稿不写库 / 出处与白名单拦得住 / 生效前再验一次（人在界面上重打的那版
  才是最终落库、也是给人看的那一版文字）/ 退回按旧值还原」、租户层「旧表幂等补列补索引 /
  一把钥匙只认一家、停用与轮换当场认不出 / 门户每个查询都钉死自己那家、越权回 404」。
  用例之外还有一项不在 python 里：
  ``web/ssr_smoke.mjs`` 用 react-dom/server 把 ``web/src`` 每个组件空跑一遍，专抓
  「构建成功、契约全绿、浏览器一开是白屏」那一类（用了个没声明的名字，vite 一声不响）；
  空跑只走到 render 函数体的初始状态，「点一下才出现」那一屏里的名字它读不到 ——
  cardBtn@App.jsx 那次就是这么躲过去、把整页打空的，所以那脚本另有第二遍：静态扫每个
  被引用的标识符能不能在作用域里找到声明，不看渲染、条件分支一并覆盖；
  环境里没有 node 就按 WARN 说「这一屏没验过」，不冒充通过。node 之下另有两份离线断言：
  ``web/tabs_smoke.mjs`` 钉大页签的判据与深链读写，``web/contrast_smoke.mjs`` 钉配色
  （深色主题色值清零 + 同一块 style 里字与底的 WCAG 配对，抓「浅字落浅底」那类看不见）。
  不碰网络、不碰开发库，改坏了会立刻红。
- **e2e**：真实服务 + 真实 worker + 真实回调验签，覆盖「提交即返回 → 挂起 → 续跑 →
  成功 → 回调」这条链路，看板那套 URL 没被我改坏，以及新流程挂不挂得上编排台
  （清单里有标签提取、它的 6+7 个并行节点在、重扫幂等且只增不删），再加提示词配置
  那套接口对开发库新表的读写往返（写完立刻删，生效文本全程不变），以及整份模板那一框：
  默认模板原样存一遍后正文逐字节不变、槽位没勾确认存不进去、展开成文字当场回账。
  模型拆解那一条默认只验「不花钱的形状」（拒绝没有落点的流程、草稿接口回信封、改解本
  传错形状当场拒）；
  真打一次模型要花钱（一次约两三分钱），带 ``QC_PARSE_PROBE=1`` 才跑解析→生效→退回
  那一趟往返（顺带验「改解本改到草稿外的一格」会报「没地方落」而不影响其他条落库），
  跑完开发库仍回到跑前状态。
  两层开跑前都先比一次代码指纹（``common/code_stamp.py``）：入口在 Windows 上不开
  reload，服务里可能是旧进程，那种情况按 WARN 说「跑 scripts/restart.ps1」，不冒充验过。
- **admin**：真实服务的 ``/api/admin/*``，覆盖「两道门（API Key + 后台口令换来的会话）、
  配置改了立刻生效、报表只读」。会话是 ``flow_admin_sessions`` 里的一行，浏览器拿 HttpOnly
  cookie、探针拿响应里那一次性的 ``token`` 走 ``X-Admin-Token``。
  **写过的项在收尾全部 reset**，临时引导的口令也删掉，探针自己那一台的会话也撤销；
  跑完开发库回到跑前状态；清理只调 plan / dry_run，绝不真删。
  这一层里另有一段租户：在真 MySQL 上把「发钥匙 → 拿这把钥匙提交一条 ``passenger_flow``
  （一步模型都不调、挂起在人工确认，是唯一免费落 ``tenant_id`` 的入口）→ 门户只看得到自己
  → 越权 404 → 停用后钥匙认不出」走一遍。它会**留下**一行「探针自测（verify_flow）」的租户
  （收尾停用、不删行：删了它那几条任务的归属就查不到名字）和每轮一条的探针任务，
  这是这一层唯一不清场的写入，看到的名字是设计好的。
- **size**：同一份 9 步 × ~150 KB 的数据，分别按「改造前的写路径」和「现在的写路径」
  落到开发库上，逐条 SQL 记账比体积。**会真连开发 MySQL**，测完自清理。

size 层的坑要知道：它会在自己进程里起 worker 抢租约，而 `amp_big` 这个流程只注册在
探针里 —— 如果 :8000 上还挂着服务，那边的 worker 也可能抢到，它不认识这个流程，
会把任务写坏（表现是详情里 result 为空）。所以脚本先探测端口，有人在跑就拒绝执行，
确要并行用 `--force`。
"""
import argparse
import asyncio
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_APP = _ROOT / "app"
_BASE = "http://127.0.0.1:8000"


def _venv_python():
    """项目自己的解释器（.venv）。

    PATH 上那个 python 装的包和 .venv 不是一套：两边 pymysql 版本不同，字节绑定参数
    的转义实现也不同，于是驱动兼容层那一项会红给你看 —— 红的是环境，不是产品。
    所以脚本自己换回 .venv 重跑，不指望敲命令的人记得虚拟环境。
    """
    for rel in (".venv/Scripts/python.exe", ".venv/bin/python"):
        p = _ROOT / rel
        if p.exists():
            return p.resolve()
    return None


# size 层的体积红线：改造后应当远低于这些阈值（详见各层输出里的实测值）
_LIMITS = {"detail_bytes": 200_000, "main_row_bytes": 100_000, "trace_data_copies": 0}


# ---------------------------------------------------------------------------
# 通用：判定与汇总
# ---------------------------------------------------------------------------
class Report:
    """收集判定结果：不中途退出，跑完再汇总，一次看全所有失败项。"""

    def __init__(self, layer: str):
        self.layer = layer
        self.fail = []
        self.warns = []
        self.n = 0

    def check(self, label: str, cond, extra=""):
        self.n += 1
        if cond:
            print(f"  PASS  {label}")
            return True
        print(f"  FAIL  {label}  -> {extra}")
        self.fail.append(label)
        return False

    def note(self, label: str, value):
        """记录一个观测值（不是判定），方便和上次跑的结果对比。"""
        print(f"  观测  {label}: {value}")

    def skip(self, label: str, why: str):
        print(f"  SKIP  {label}  ({why})")

    def warn(self, label: str, why: str):
        """前置条件不满足导致的「验不了」：要说，但不算被测代码坏了。

        和 FAIL 的区别在这里很有必要 —— 探针缺口令、缺 API Key 这类情况会让整层
        看起来像红了，实际是这一项根本没跑到。
        """
        self.n += 1
        print(f"  WARN  {label}  ({why})")
        self.warns.append(label)

    def done(self) -> bool:
        tag = "全部通过 ✔" if not self.fail else f"{len(self.fail)} 项失败 ✘"
        print(f"\n[{self.layer}] {tag}  判定 {self.n} 项")
        for f in self.fail:
            print(f"    · {f}")
        for w in self.warns:
            print(f"    ~ {w}（未验，非失败）")
        return not self.fail


# ---------------------------------------------------------------------------
# 第 1 层：契约（内存 SQLite）
# ---------------------------------------------------------------------------
def layer_contract(rep: Report) -> bool:
    print("\n=== 第 1 层 · 契约（app/tests，内存 SQLite，不碰网络）===")
    rep.note("解释器", sys.executable)
    ok = True
    for mod, expect in (("tests.flow_runtime_test", 24), ("tests.flow_api_test", 17),
                        ("tests.engine_cache_test", 15),
                        ("tests.engine_retry_test", 10),
                        ("tests.admin_api_test", 35), ("tests.flow_symbols_test", 18),
                        ("tests.tag_extract_test", 60), ("tests.flow_discovery_test", 10),
                        ("tests.prompt_config_test", 81), ("tests.runtime_nodes_test", 39),
                        ("tests.flow_params_test", 28), ("tests.llm_client_test", 31),
                        ("tests.prompt_template_test", 16),
                        ("tests.prompt_agent_test", 18),
                        ("tests.prompt_parse_test", 26),
                        ("tests.prompt_parse_flow_test", 15),
                        ("tests.flow_api_doc_test", 6),
                        ("tests.outward_test", 10),
                        ("tests.asr_test", 47),
                        ("tests.alarm_api_test", 99),
                        ("tests.alarm_usage_account_test", 21),
                        ("tests.upload_test", 14),
                        ("tests.tenant_test", 12),
                        ("tests.tenant_api_test", 15),
                        ("tests.models_test", 29),
                        ("tests.model_api_test", 13)):
        t0 = time.time()
        r = subprocess.run(
            [sys.executable, "-m", "unittest", mod],
            cwd=str(_APP), capture_output=True, text=True, timeout=600,
        )
        out = (r.stderr or "") + (r.stdout or "")
        tail = out.strip().splitlines()[-3:]
        passed = r.returncode == 0
        # 「跑了几条」从整段输出里找，不看末尾三行：aiosqlite 那条 ResourceWarning 是在
        # 解释器退出时才打的，落在 OK 之后 —— 只看末尾就等于「用例数量忽然未知」，
        # 一红看着像测试坏了，实际是探针被噪音晃了眼。
        ran = next((m.group(1) for m in
                    [re.search(r"Ran (\d+) tests", out)] if m), "")
        ok = ok and passed
        rep.check(
            f"{mod} 全绿",
            passed and ran and int(ran) >= expect,
            " / ".join(tail)[:300] if not passed else "",
        )
        rep.note(f"{mod} 用时", f"{ran} 项 / {time.time() - t0:.1f}s")
    # 前端那一屏：`vite build` 不会为「用了个没声明的名字」报错（escClose 那次包构建成功、
    # 契约全绿，浏览器点开是整页白屏）。所以这里用 react-dom/server 把每个组件空跑一遍，
    # 只跑 render 函数体，不打网络、不碰开发库。没有 node 就当没验，明说，不算通过。
    node = shutil.which("node")
    if not node:
        rep.warn("前端组件空跑：环境里没有 node，这一屏没验过（不是通过）")
    else:
        t0 = time.time()
        r = subprocess.run(
            [node, "ssr_smoke.mjs"], cwd=str(_ROOT / "web"),
            capture_output=True, text=True, timeout=600,
        )
        out = (r.stdout or "") + (r.stderr or "")
        tail = [ln for ln in out.splitlines() if ln.strip()]
        rep.check(
            "web/src 组件渲染得起来 + 引用的名字都有声明（含点开才出现的那一屏）",
            r.returncode == 0,
            " / ".join(tail[-4:])[:400] if r.returncode else "",
        )
        rep.note("组件空跑用时", f"{time.time() - t0:.1f}s")
        # 大页签那四条判据（给不给入口、页签上写什么、状态停在不可配的流程上落在哪儿），
        # 加上接口示例那一屏「调试」的判据（什么时候该跟任务、内容塞进哪个字段）。
        # 抽成纯函数是为了在这里逐条钉住：组件空跑只会走默认那条分支，覆盖不到这些。
        t1 = time.time()
        r2 = subprocess.run(
            [node, "tabs_smoke.mjs"], cwd=str(_ROOT / "web"),
            capture_output=True, text=True, timeout=120,
        )
        out2 = (r2.stdout or "") + (r2.stderr or "")
        tail2 = [ln for ln in out2.splitlines() if ln.startswith("FAIL")]
        rep.check(
            "编排台大页签判据断言（web/tabs_smoke.mjs）",
            r2.returncode == 0,
            " / ".join(tail2[:3])[:400] if r2.returncode
            else out2.strip().splitlines()[-1][:120],
        )
        rep.note("页签判据断言用时", f"{time.time() - t1:.1f}s")
        # 配色：换浅色那条批量 hex→hex 只改单边，看不见「底和字是一对」，浅字落浅底
        # 构建、空跑、页签三层都不响。这里把深色色值清零和 WCAG 配对钉成机械断言。
        t2 = time.time()
        r3 = subprocess.run(
            [node, "contrast_smoke.mjs"], cwd=str(_ROOT / "web"),
            capture_output=True, text=True, timeout=120,
        )
        out3 = (r3.stdout or "") + (r3.stderr or "")
        tail3 = [ln for ln in out3.splitlines() if ln.startswith("FAIL")]
        rep.check(
            "编排台配色断言（web/contrast_smoke.mjs）",
            r3.returncode == 0,
            " / ".join(tail3[:3])[:400] if r3.returncode
            else out3.strip().splitlines()[-1][:120],
        )
        rep.note("配色断言用时", f"{time.time() - t2:.1f}s")
    return ok


# ---------------------------------------------------------------------------
# 第 2 层：活服务端到端
# ---------------------------------------------------------------------------
def _api_key() -> str:
    """服务用哪个 key，冒烟就得用哪个 key。

    key 的来源和服务端一致：进程 env 优先，其次项目根 ``.env``（前端源码里已经不再
    写死密钥了 —— 那是这次要修的已知问题）。值只打印长度，不打印内容。
    """
    k = (os.getenv("API_KEY") or "").strip()
    if k:
        return k
    env_file = _ROOT / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if line.startswith("API_KEY="):
                v = line.split("=", 1)[1].strip().strip("'\"")
                if v:
                    print(f"  [api_key] 取自 .env（长度 {len(v)}，值不打印）")
                    return v
    print("  [api_key] 未取到：若服务是鉴权直通，401 那一项会被跳过；"
          "若 key 只写在 flow_settings 表里，请 export API_KEY 后再跑")
    return ""


def _sse_until_end(c, url, timeout=30.0):
    import httpx

    frames, t0 = [], time.time()
    with c.stream("GET", url) as resp:
        if resp.status_code != 200:
            return frames, False
        buf = ""
        for chunk in resp.iter_text():
            buf += chunk
            while "\n\n" in buf:
                raw, buf = buf.split("\n\n", 1)
                data = [ln for ln in raw.split("\n") if ln.startswith("data: ")]
                if not data:
                    continue
                frames.append(json.loads(data[0][6:]))
                if frames[-1].get("kind") == "end":
                    return frames, True
            if time.time() - t0 > timeout:
                return frames, True
    return frames, True


def layer_e2e(rep: Report) -> bool:
    import hashlib
    import hmac
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    import httpx

    print("\n=== 第 2 层 · 活服务端到端（真 MySQL + 真 worker + 回调验签）===")
    if not _port_open("127.0.0.1", 8000):
        rep.check("后端在 :8000 可达", False, "先启动服务：cd app && python main.py")
        return False

    key = _api_key()
    # 脚本这边只认进程 env：服务没配 CALLBACK_SIGN_SECRET 时按设计不签名（见 settings 里
    # 那项的说明），此时拿默认值去比对必然对不上 —— 别把「没签名」误报成「签名错了」。
    secret = (os.getenv("CALLBACK_SIGN_SECRET") or "").strip()
    hooks = []

    class Hook(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            hooks.append({
                "body": body.decode("utf-8"),
                "ts": self.headers.get("X-Task-Timestamp"),
                "sig": self.headers.get("X-Task-Signature"),
            })
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

        def log_message(self, *a):  # 静音
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 9099), Hook)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    c = httpx.Client(base_url=_BASE, headers={"X-API-Key": key}, timeout=60)
    board_id = f"verify-board-{int(time.time())}"  # 每次新 flow_id，别命中上次的挂起任务
    task_id = bid = None
    try:
        # 0. 先确认「这一层验的是仓库这一版」，否则后面整份模板那几条会把「没重启」
        #    说成「代码坏了」。
        _code_stamp(rep, c)
        # 1.2 前端入口这一条管两类白屏：HTML 被缓存住（旧 index.html 去要已删的哈希），
        #     和哈希文件本身没落盘（构建产物没拷全）。两条都在活服务上验，不猜。
        page = c.get("/web/", timeout=10)
        cc = page.headers.get("cache-control", "")
        rep.check("GET /web/ 200 且 HTML 回 no-cache（重建 bundle 后不再白屏）",
                  page.status_code == 200 and "no-cache" in cc,
                  f"status={page.status_code} cache-control={cc!r}")
        refs = re.findall(r'(?:src|href)="(/web/assets/[^"]+)"', page.text)
        missing = [u for u in refs if c.get(u, timeout=10).status_code != 200]
        rep.check("index.html 引用的哈希资源全部可达", bool(refs) and not missing,
                  f"{len(refs)} 个引用，缺 {missing}" if missing else f"{len(refs)} 个引用全在")
        # 1. 鉴权
        anon = httpx.get(f"{_BASE}/api/ai/runtime", timeout=10)
        if anon.status_code == 401:
            rep.check("未带 API Key 返回 401", True)
        else:
            rep.skip("未带 API Key 返回 401",
                     f"服务是鉴权直通（进程环境没 API_KEY），实回 {anon.status_code}")

        # 2. 提交即返回
        t0 = time.time()
        r = c.post("/api/ai/tasks", json={
            "type": "passenger_flow", "biz_key": f"verify:passenger-{int(time.time())}",
            "callback_url": "http://127.0.0.1:9099/hook",
        })
        submit_ms = (time.time() - t0) * 1000
        rep.check("POST /api/ai/tasks 200", r.status_code == 200, r.text[:200])
        body = r.json()
        rep.check("信封 ok=true", body.get("ok") is True, body)
        task_id = body["data"]["task_id"]
        rep.check("立即返回（<1s，不等执行）", submit_ms < 1000, f"{submit_ms:.0f}ms")
        rep.check("回执带非终态状态",
                  body["data"]["status"] in ("pending", "running"),
                  body["data"]["status"])

        # 3. dedupe_key 幂等：同一键两次提交必须落到同一条任务
        dup = f"verify-dedupe-{int(time.time())}"
        d2 = c.post("/api/ai/tasks", json={
            "type": "passenger_flow", "dedupe_key": dup}).json()["data"]
        d3 = c.post("/api/ai/tasks", json={
            "type": "passenger_flow", "dedupe_key": dup}).json()["data"]
        rep.check("dedupe_key 复用同一任务", d2["task_id"] == d3["task_id"],
                  (d2["task_id"], d3["task_id"]))
        rep.check("第二次标记 reused=true", d3.get("reused") is True, d3)
        c.post(f"/api/ai/tasks/{d2['task_id']}/cancel")

        # 4. SSE 纯订阅
        frames, _ = _sse_until_end(c, f"/api/ai/tasks/{task_id}/stream")
        kinds = [f["kind"] for f in frames]
        rep.check("进度帧存在", "progress" in kinds, kinds)
        rep.check("挂起帧存在", "suspended" in kinds, kinds)
        rep.check("流以 end 收尾", kinds and kinds[-1] == "end", kinds)
        susp = next((f for f in frames if f["kind"] == "suspended"), {})
        rep.check("挂起帧带原因", bool(susp.get("reason")), susp)
        rep.check("帧带事件游标 id",
                  all("id" in f for f in frames if f["kind"] == "progress"))

        # 5. 详情看到挂起步骤
        detail = c.get(f"/api/ai/tasks/{task_id}").json()["data"]
        rep.check("详情状态 awaiting", detail["status"] == "awaiting", detail["status"])
        rep.check("详情给出挂起步骤", detail["suspend_step"] == "confirm",
                  detail["suspend_step"])

        # 6. 续跑到成功
        rep.check("resume 接受",
                  c.post(f"/api/ai/tasks/{task_id}/resume",
                         json={"decision": "approve"}).json().get("ok") is True)
        st = _wait_status(c, task_id, "succeeded", 30)
        rep.check("续跑后到 succeeded", st == "succeeded", st)

        # 7. 回调投递 + 验签
        deadline = time.time() + 30
        while time.time() < deadline and not hooks:
            time.sleep(0.5)
        rep.check("回调已收到", bool(hooks), hooks)
        if hooks:
            h = hooks[-1]
            # 「服务到底签没签」问服务自己，不靠脚本侧的密钥猜：设置列表里密钥项虽然只给
            # 掩码，但 has_value 说明了它配没配 —— 少了这一步，脚本没传密钥时会把
            # 「服务签了名」误判成「服务不该签名」。
            signed_by_design = bool(_setting_item(c, "CALLBACK_SIGN_SECRET").get("has_value"))
            if signed_by_design and secret:
                expect = hmac.new(secret.encode(), f"{h['ts']}.{h['body']}".encode(),
                                  hashlib.sha256).hexdigest()
                rep.check("回调签名可验（HMAC-SHA256）",
                          bool(h["sig"]) and hmac.compare_digest(expect, h["sig"]),
                          "服务进程的 CALLBACK_SIGN_SECRET 与脚本不一致")
            elif signed_by_design:
                rep.skip("回调签名可验（HMAC-SHA256）",
                         "服务配了签名密钥（回调带签名头），但脚本没 export "
                         "CALLBACK_SIGN_SECRET，比不了")
                rep.check("签名头齐全（时间戳 + 签名）", bool(h["sig"]) and bool(h["ts"]), h)
            else:
                rep.check("服务没配签名密钥时不签名（按设计）",
                          not h["sig"] and not h["ts"],
                          {"sig": bool(h["sig"]), "ts": bool(h["ts"])})
            payload = json.loads(h["body"])
            rep.check("回调体带终态结果",
                      payload.get("status") == "succeeded"
                      and payload["result"]["steps"]["notify"]["notified"] is True,
                      str(payload)[:200])
        rep.check("任务上记录回调成功",
                  _wait_cb(c, task_id, 15) == "succeeded")

        # 8. 这次改造的关键读侧形状：详情不重复给预览，看板仍要给
        detail = c.get(f"/api/ai/tasks/{task_id}").json()["data"]
        rep.check("详情 trace[] 不再带 data（#14 去重）",
                  all("data" not in t for t in detail["trace"]),
                  [t.get("step") for t in detail["trace"] if "data" in t])
        rep.check("详情 trace[] 仍报字节数",
                  all(t.get("data_bytes") is not None for t in detail["trace"]))
        board = c.get(f"/api/flow/trace?type=passenger_flow&flow_id={board_id}")
        rep.check("看板 trace 接口 200", board.status_code == 200)

        frames2, _ = _sse_until_end(
            c, f"/api/flow/stream?type=passenger_flow&flow_id={board_id}")
        kinds2 = [f["kind"] for f in frames2]
        rep.check("看板流以 suspended/end 收尾",
                  bool(kinds2) and kinds2[0] == "open" and "suspended" in kinds2
                  and kinds2[-1] == "end", kinds2)
        bid = next((f.get("task_id") for f in frames2 if f.get("task_id")), None)
        tr = c.get(f"/api/flow/trace?type=passenger_flow&flow_id={board_id}"
                   ).json()["data"]
        rep.check("看板 trace 从任务表读到了步骤",
                  any(s["step"] == "receive" for s in tr["trace"]))
        rep.check("看板 trace 里 data 有值（前端没被改坏）",
                  any(s.get("data") is not None for s in tr["trace"]), tr["trace"][:2])

        # 8b. 编排台的「节点相关方法」清单：只读，验清单内容与磁盘上的行号区间一致
        sy = c.get("/api/flow/symbols?type=alarm_recognize&step=perceive_image").json()
        items = (sy.get("data") or {}).get("items") or []
        rep.check("symbols 列出该节点的相关方法", bool(items), sy)
        by_name = {it["name"]: it for it in items}
        rep.check("symbols 里能看到跨文件的业务依赖",
                  "perceive" in by_name and by_name["perceive"]["file"] == "common/alarm_core.py",
                  sorted(by_name)[:8])
        ranges_ok, bad = True, None
        for it in items:
            p = _APP / it["file"]
            if not p.is_file():
                ranges_ok, bad = False, it["file"]
                break
            disk = p.read_text(encoding="utf-8-sig").split("\n")
            if disk[it["lineno"] - 1: it["end"]] != it["code"].split("\n"):
                ranges_ok, bad = False, it["key"]
                break
        rep.check("symbols 的行号区间能整段取回磁盘源码（保存就靠这个区间）",
                  ranges_ok, bad)
        rep.check("symbols 标出共用范围",
                  len(by_name.get("perceive", {}).get("shared_with", [])) >= 2,
                  by_name.get("perceive", {}).get("shared_with"))
        grp = c.get("/api/flow/symbols?type=alarm_recognize&step=AI%20%E5%B9%B6%E8%A1%8C%E5%88%86%E6%9E%90").json()
        rep.check("并行组节点给的是明确错误，不是空清单",
                  not grp.get("ok") and bool(grp.get("error")), grp)

        # 9. 流程清单与重扫：tag_extract 上线那天卡的就是「Windows 不开 reload +
        #    注册表只在 import 时建一次」—— 服务不重启，新流程永远不出现在编排台。
        #    现在发现动作随时能重跑一次，这几项把那条路钉住。
        before = c.get("/api/flow/list").json()["data"]
        rep.check("编排台清单里有标签提取这条流程",
                  any(f["key"] == "tag_extract" for f in before),
                  [f["key"] for f in before])
        # 扇出的个数不写进探针：探针自己也容不下「第二份事实」。这里的期望全部取自
        # 接口回的自检报告，业务往 DIMENSIONS 里加一维，这几项跟着变红/变绿，不用回
        # 来改断言 —— 后面 10d 还会把「形状等于数据」单独钉一次。
        cfg_nodes = c.get("/api/flow/config/nodes?type=tag_extract").json()["data"]
        sc0 = cfg_nodes.get("self_check") or {}
        nodes = cfg_nodes["nodes"]
        dag = c.get("/api/flow/dag?type=tag_extract").json()["data"]
        subs = [n for n in dag["nodes"] if n["kind"] == "parallel_sub"]
        ex = {n["label"] for n in subs if n["label"].startswith("extract_")}
        sm = {n["label"] for n in subs if n["label"].startswith("summary_")}
        rep.check("标签提取：每组一个提取节点、每标签一个总结节点（个数由数据现算）",
                  len(ex) == sc0.get("groups") and len(sm) == sc0.get("summary_tags"),
                  f"extract={len(ex)}/{sc0.get('groups')} "
                  f"summary={len(sm)}/{sc0.get('summary_tags')}")
        c.post("/api/flow/rescan")  # 第一次不管扫出什么，看的是第二次静不静得住
        rs = c.post("/api/flow/rescan").json()
        rep.check("重扫幂等：第二遍不该有新增、也不该有失败",
                  rs.get("ok") and rs["data"]["added"] == [] and rs["data"]["failed"] == {},
                  {"added": rs["data"].get("added"), "failed": rs["data"].get("failed")})
        rep.check("重扫只增不删：已有流程一个都不能从清单里消失",
                  {f["key"] for f in before} <= {f["key"] for f in rs["data"]["flows"]},
                  sorted({f["key"] for f in before} - {f["key"] for f in rs["data"]["flows"]}))

        # 10. 提示词分段配置：这次把 3.1 万字的整份 prompt 拆成可配段，接口对的是
        #     开发库里那张新表。只读项验「拼出来的还是审查过的那版」，写类项只把
        #     代码默认值原样写回去再删掉 —— 生效文本全程没变，别的任务不受影响，
        #     但 upsert / 重载 / 删除这条真路走了一遍，表没建起来会当场红。
        flows_cfg = c.get("/api/flow/config/flows").json()
        cfg_rows = {f["key"]: f for f in (flows_cfg.get("data") or {}).get("flows", [])}
        rep.check("config/flows 里 tag_extract 标为可配",
                  cfg_rows.get("tag_extract", {}).get("configurable") is True, cfg_rows)
        rep.check("config/flows 里没配 prompt_parts 的流程如实说未开放",
                  cfg_rows.get("passenger_flow", {}).get("configurable") is False,
                  cfg_rows.get("passenger_flow"))
        cfg_nodes = c.get("/api/flow/config/nodes?type=tag_extract").json()["data"]
        nodes = cfg_nodes["nodes"]
        sc0 = cfg_nodes.get("self_check") or sc0
        rep.check("节点清单形状由那份数据现算：段级 2 + 每组 1 + 每标签 1 + 每维 1",
                  len(nodes) == (sc0.get("groups", 0) + sc0.get("summary_tags", 0)
                                 + sc0.get("dimensions", 0) + 2),
                  {"节点数": len(nodes), "清单": sc0})
        rep.check("节点清单不内联默认正文（整份能省 40 万字）",
                  all("default" not in p for n in nodes for p in n["parts"]),
                  nodes[0]["parts"][0].keys())
        # 开发库是共享的：业务方随时能在页面上改某一段。跑前先看有几处覆盖，把它们
        # 当基线 —— 拿「必须等于代码默认值」去判，会把人家正常的配置报成探针红了。
        base_overrides = cfg_nodes["overrides"]
        flow_level = base_overrides.get("extract.*") or {}
        rep.note("跑前已有覆盖", {k: sorted(v) for k, v in base_overrides.items()})
        one = c.get("/api/flow/config/prompt?type=tag_extract"
                    "&node=extract_base&part=red_lines").json()["data"]
        from flows.tag_extract import prompt_parts as live_pp  # noqa: E402  与服务同一份代码
        expect_sha = hashlib.sha1(live_pp.RED_LINES.encode("utf-8")).hexdigest()[:12]
        # 默认正文的指纹永远该等于代码里的常量：这一项就是「拆段没改坏 prompt」的证据
        rep.check("接口回的默认正文 == 代码里的常量（拆段没改坏 prompt）",
                  one["sha1"] == expect_sha,
                  {"接口": one["sha1"], "代码": expect_sha})
        untouched = ("red_lines" not in (base_overrides.get("extract_base") or {})
                     and "red_lines" not in flow_level)
        if untouched:
            rep.check("没配置时生效文本回落代码默认值",
                      one["effective_sha1"] == expect_sha and one["source"] == "default"
                      and not one["overridden"],
                      {k: one.get(k) for k in ("effective_sha1", "source", "overridden")})
        else:
            rep.skip("没配置时生效文本回落代码默认值",
                     "这段在开发库里已有业务覆盖（基线非空），生效值不该等于默认值")
        pv = c.get("/api/flow/config/prompt/preview?type=tag_extract"
                   "&node=extract_base").json()["data"]
        rep.check("预览给出真实拼装正文与字数构成",
                  "【销售对话】" in pv["user"] and pv["dialogue_chars"] > 0
                  and pv["dim_defs_chars"] > 0 and len(pv["system"]) > 100,
                  {k: pv.get(k) for k in ("system_chars", "user_chars", "dialogue_chars")})
        rep.check("预览指纹稳定（同配置两次拼装同一个 sha）",
                  pv["sha1"] == c.get("/api/flow/config/prompt/preview?type=tag_extract"
                                      "&node=extract_base").json()["data"]["sha1"],
                  pv["sha1"])
        bad = c.put("/api/flow/config/prompt", json={
            "type": "tag_extract", "node": "extract.*", "part": "red_lines",
            "content": "长" * 3001})
        rep.check("超长那段被接口拒掉（不落库）",
                  bad.json().get("ok") is False and "超过上限" in bad.json().get("error", ""),
                  bad.json())
        rt_node, rt_part = "extract_base", "unmarked_speakers"
        base = c.get(f"/api/flow/config/prompt?type=tag_extract&node={rt_node}"
                     f"&part={rt_part}").json()["data"]
        wrote = c.put("/api/flow/config/prompt", json={
            "type": "tag_extract", "node": rt_node, "part": rt_part,
            "content": base["default"], "updated_by": "verify_flow"}).json()
        rep.check("写回默认值成功、生效文本不变",
                  wrote.get("ok") is True
                  and wrote["data"]["effective_sha1"] == base["sha1"]
                  and wrote["data"]["source"] == "node", wrote)
        after = c.get(f"/api/flow/config/prompt?type=tag_extract&node={rt_node}"
                      f"&part={rt_part}").json()["data"]
        rep.check("写完能被下一次读看见（缓存立刻重载）",
                  after["overridden"] is True and after["effective"] == base["default"], after)
        back = c.delete(f"/api/flow/config/prompt?type=tag_extract"
                        f"&node={rt_node}&part={rt_part}").json()
        done = c.get(f"/api/flow/config/prompt?type=tag_extract&node={rt_node}"
                     f"&part={rt_part}").json()["data"]
        expect_source = "flow" if "unmarked_speakers" in flow_level else "default"
        rep.check("DELETE 回落（基线里那层覆盖或代码默认值），自己那行不留",
                  back.get("ok") is True and back["data"]["deleted"] >= 1
                  and done["source"] == expect_source
                  and (expect_source != "default" or not done["overridden"]),
                  {"deleted": (back.get("data") or {}).get("deleted"),
                   "source": done.get("source"), "期望": expect_source})
        # 10a1. 整份模板 + 机器填空槽位：一条消息从「切成 5 个小框」换成「一框 = 那条
        #       消息的全文，{槽位} 由程序填」。默认模板不是手写的第二份事实，是从块清单
        #       推导出来的，所以最硬的一条证据是「把默认模板原样存一遍，拼出来的正文逐
        #       字节不变」—— 这条光在内存 SQLite 里验过不算数，活服务里跑的才是真部署上
        #       去的那份代码；服务没重启时这一整组按 WARN 说「部署没跟上」，不冒充验过。
        from common import prompt_template as live_pt  # noqa: E402  与服务同一份代码
        wt_node, wt_part = "extract.*", "system_template"
        wt_req = c.get(f"/api/flow/config/prompt?type=tag_extract&node={wt_node}"
                       f"&part={wt_part}").json()
        wt = wt_req.get("data") or {}
        pv_w0 = (c.get("/api/flow/config/prompt/preview?type=tag_extract"
                       "&node=extract_base").json().get("data") or {})
        if not wt:
            # 接口连这一段都不认识，红的是「部署没跟上」而不是「代码坏了」：本仓库的服务
            # 在 Windows 上不开 reload，改了 .py 不重启就还是旧进程。不这样分开说的话，
            # 下面几条判定会一起 KeyError 成一次探针异常，排查方向整个带偏。
            rep.warn("整份模板那一组判定",
                     f"活服务里没有 {wt_part} 这一段（{wt_req.get('error')}）—— "
                     ":8000 上跑的还是改造前的进程；重启 app/main.py 后重跑 --layer e2e")
        else:
            rep.check("整份模板段在接口上标成整份，默认模板由块清单推导（每个槽位都在）",
                      wt.get("whole") is True and wt.get("kind") == "template"
                      and set(wt.get("placeholders") or []) <= set(wt.get("slots") or [])
                      and all(("{%s}" % s) in (wt.get("default") or "")
                              for s in wt.get("placeholders") or []),
                      {k: wt.get(k) for k in ("whole", "kind", "slots", "detached", "source")})
            # 维度编号不许从正文里消失：这一条写不进去、不落库，跟基线无关，随时能验。
            us = (c.get(f"/api/flow/config/prompt?type=tag_extract"
                        f"&node=extract_base&part=user_scaffold").json().get("data") or {})
            noid = c.put("/api/flow/config/prompt", json={
                "type": "tag_extract", "node": "extract_base", "part": "user_scaffold",
                "content": us["default"].replace("{dim_defs}", "（定义我自己写）"),
                "materialize": True, "updated_by": "verify_flow"}).json()
            rep.check("把 {dim_defs} 抄成固定文字时，维度编号少一个就当场拒"
                      "（少的那维不会报错，只会一直是空）",
                      noid.get("ok") is False and "编号" in noid.get("error", ""),
                      noid.get("error"))
            # 开发库里可能已经有业务存过整份模板：那时「生效值 = 推导默认值」不成立，
            # 而把默认模板写回去会当场改掉别人正在跑的那一版的正文，探针不碰。
            wt_busy = any("system_template" in (v or {}) for v in base_overrides.values())
            if wt_busy:
                rep.skip("默认模板原样存一遍后逐字节不变",
                         "开发库里已有整份模板覆盖（基线非空），写回默认值会改到别人的生效正文")
            else:
                rep.check("没存过模板时这条走逐段拼装（生效值就是代码里那几块的顺序）",
                          wt.get("source") == "default" and not wt.get("overridden"),
                          {k: wt.get(k) for k in ("source", "overridden", "effective_sha1")})
                c.put("/api/flow/config/prompt", json={
                    "type": "tag_extract", "node": wt_node, "part": wt_part,
                    "content": wt["default"], "updated_by": "verify_flow"})
                try:
                    pv_w1 = (c.get("/api/flow/config/prompt/preview?type=tag_extract"
                                   "&node=extract_base").json().get("data") or {})
                    rep.check("默认模板原样存一遍后走模板那条路，拼出来的 system 逐字节不变",
                              pv_w1.get("system") == pv_w0.get("system")
                              and pv_w1.get("sha1") == pv_w0.get("sha1"),
                              {"前后指纹": (pv_w0.get("sha1"), pv_w1.get("sha1")),
                               "字数": (len(pv_w0.get("system") or ""),
                                        len(pv_w1.get("system") or ""))})
                    # 字面化：删掉 {output_shape} = 这一框自己承担输出契约，公共段以后改了
                    # 也不管它。所以不勾确认不给存，勾了就必须当场把账回出来。
                    shape = ((c.get("/api/flow/config/prompt?type=tag_extract"
                                    f"&node={wt_node}&part=output_shape").json()
                              .get("data") or {}).get("effective")) or ""
                    bare = wt["default"].replace("{output_shape}", "")
                    refused = c.put("/api/flow/config/prompt", json={
                        "type": "tag_extract", "node": wt_node, "part": wt_part,
                        "content": bare, "updated_by": "verify_flow"}).json()
                    rep.check("模板里少一个程序槽位先被拒：不勾「不再跟随公共段」存不进去",
                              refused.get("ok") is False
                              and "必须保留" in refused.get("error", ""),
                              refused.get("error"))
                    mat = c.put("/api/flow/config/prompt", json={
                        "type": "tag_extract", "node": wt_node, "part": wt_part,
                        "content": wt["default"].replace(
                            "{output_shape}", live_pt.escape(shape)),
                        "materialize": True, "updated_by": "verify_flow"}).json()
                    rep.check("勾了确认才写得进去，且当场回字面化账",
                              mat.get("ok") is True
                              and "output_shape" in ((mat.get("data") or {}).get("detached") or []),
                              {"detached": (mat.get("data") or {}).get("detached"),
                               "error": mat.get("error")})
                    pv_w2 = (c.get("/api/flow/config/prompt/preview?type=tag_extract"
                                   "&node=extract_base").json().get("data") or {})
                    rep.check("「展开成文字」不改这一版正文，只改以后谁管这一块；"
                              "账同时出现在预览里",
                              pv_w2.get("system") == pv_w0.get("system")
                              and any(d.get("part") == wt_part
                                      and "output_shape" in (d.get("slots") or [])
                                      for d in pv_w2.get("detached") or []),
                              {"指纹": pv_w2.get("sha1"), "detached": pv_w2.get("detached")})
                finally:
                    gone = c.delete(f"/api/flow/config/prompt?type=tag_extract"
                                    f"&node={wt_node}&part={wt_part}").json()
                    pv_w3 = (c.get("/api/flow/config/prompt/preview?type=tag_extract"
                                   "&node=extract_base").json().get("data") or {})
                    rep.check("收尾：探针那行整份模板删干净，正文与指纹回到起始那一版",
                              gone.get("ok") is True and pv_w3.get("system") == pv_w0.get("system")
                              and pv_w3.get("sha1") == pv_w0.get("sha1")
                              and not pv_w3.get("detached"),
                              {"deleted": (gone.get("data") or {}).get("deleted"),
                               "指纹": pv_w3.get("sha1"), "detached": pv_w3.get("detached")})
        # 10a2. 流程预设参数（flow_params）。同样只改数据：正文里的 {变量} 填什么、
        #       提交时不带某个字段用什么默认值。共享库只借用一行，验完删干净。
        prm = c.get("/api/flow/config/params?type=tag_extract").json()["data"]
        rep.check("参数接口回三类参数与该说的状况（引用数/别名候选/入参字段都由后端现算）",
                  {"params", "vars", "dangling", "unreferenced", "alias_targets",
                   "input_fields", "kinds", "reserved"} <= set(prm)
                  and [k["key"] for k in prm["kinds"]] == ["prompt", "input", "alias"],
                  {k: len(prm.get(k) or []) for k in
                   ("params", "alias_targets", "input_fields", "reserved")})
        rep.note("跑前已有参数", [p["name"] for p in prm["params"]])
        rep.note("跑前正文引用了但没定义的变量", [w["name"] for w in prm["dangling"]])
        made = c.put("/api/flow/config/params", json={
            "type": "tag_extract", "name": "探针变量", "kind": "prompt",
            "value": "只给探针用", "updated_by": "verify_flow"}).json()
        vars_now = c.get("/api/flow/config/params?type=tag_extract").json()["data"]["vars"]
        rep.check("预设参数落库后下一次读就看得见（本进程缓存立刻生效）",
                  made.get("ok") is True and made["data"]["refs"] == 0
                  and "探针变量" in vars_now,
                  {"refs": (made.get("data") or {}).get("refs"), "vars": vars_now})
        blocked = c.put("/api/flow/config/params", json={
            "type": "tag_extract", "name": "dialogue", "kind": "prompt", "value": "x"}).json()
        rep.check("程序自己要用的占位符被写侧挡下（dialogue 不能被业务占用）",
                  blocked.get("ok") is False and "占位符" in blocked.get("error", ""), blocked)
        aliased = c.put("/api/flow/config/params", json={
            "type": "tag_extract", "name": "探针别名", "kind": "alias",
            "binds_to": "runtime:extract.*.model"}).json()
        rep.check("别名行存的不是值：value 恒空、真值由指向那一层现取",
                  aliased.get("ok") is True and aliased["data"]["value"] == ""
                  and bool(aliased["data"]["resolved"]["value"]),
                  {k: (aliased.get("data") or {}).get(k) for k in ("value", "resolved")})
        gone = c.delete("/api/flow/config/params?type=tag_extract&name=探针变量").json()
        gone2 = c.delete("/api/flow/config/params?type=tag_extract&name=探针别名").json()
        left = c.get("/api/flow/config/params?type=tag_extract").json()["data"]["vars"]
        rep.check("探针那两行删干净（共享开发库不留东西）",
                  gone.get("ok") is True and gone2.get("ok") is True
                  and not {"探针变量", "探针别名"} & set(left), {"vars": left})
        # 10b. 两条省 token 的默认值（总结不带原文 / 对话前置成公共前缀）和每节点
        #      的模型、思考开关，都只改数据不改代码 —— 但它们是「新任务才会按这一版
        #      拼」的那一类，光看单测不够，得当着活服务确认接口拼出来的正文真是那样。
        #      开发库可能被业务改过这两段，那就不能拿代码默认值去判，跳过并说明。
        ov = base_overrides.get("summary.*") or {}
        if "user_scaffold" not in ov:
            spv = c.get("/api/flow/config/prompt/preview?type=tag_extract"
                        "&node=summary.*").json()["data"]
            rep.check("总结默认正文不带对话原文（每个标签各省一份完整对话）",
                      "【销售对话】" not in spv["user"]
                      and "【已提取维度取值】" in spv["user"],
                      {k: spv.get(k) for k in ("user_chars", "dialogue_chars")})
        else:
            rep.skip("总结默认正文不带对话原文", "summary.* 的 user 段在开发库已有覆盖")
        if "user_scaffold" not in flow_level:
            rep.check("提取正文把对话放在最前面（所有分组共用一个可命中缓存的前缀）",
                      pv["user"].startswith("【销售对话】"), pv["user"][:40])
        else:
            rep.skip("提取正文把对话放在最前面", "extract.* 的 user 段在开发库已有覆盖")
        rep.check("节点清单里模型/思考是「运行参数」，不是提示词段",
                  all(p["scope"] == "runtime"
                      for n in nodes if n["node"] == "extract_base"
                      for p in n["parts"] if p["key"] in ("model", "thinking")),
                  [p for n in nodes if n["node"] == "extract_base"
                   for p in n["parts"] if p["key"] in ("model", "thinking")])
        bogus = c.put("/api/flow/config/prompt", json={
            "type": "tag_extract", "node": "extract_base", "part": "model",
            "content": "随便写的 中文名"})
        rep.check("不像模型名的值在写入前就被拒（不打模型才发现就晚了）",
                  bogus.json().get("ok") is False
                  and "模型名" in bogus.json().get("error", ""), bogus.json())
        model_before = pv["sha1"]
        if "model" not in (base_overrides.get("extract_base") or {}):
            # 这一档没被业务配过才敢写：写完只删自己那行，段级那层（extract.*）留着，
            # 开发库回到跑前状态 —— 下面第 12 项会把「只多不少也不丢」钉住。
            got_model = c.get("/api/flow/config/prompt?type=tag_extract"
                              "&node=extract_base&part=model").json()["data"]
            rep.check("没配过模型时空白名单就是「跟随设置中心」",
                      got_model["effective"] == "" and not got_model["overridden"],
                      {k: got_model.get(k) for k in ("effective", "source", "overridden")})
            wrote_model = c.put("/api/flow/config/prompt", json={
                "type": "tag_extract", "node": "extract_base", "part": "model",
                "content": "qwen3.8-flash", "updated_by": "verify_flow"}).json()
            pv_after = c.get("/api/flow/config/prompt/preview?type=tag_extract"
                             "&node=extract_base").json()["data"]
            rep.check("模型名覆盖写成功，且不参与 prompt 指纹（改档不动正文）",
                      wrote_model.get("ok") is True
                      and wrote_model["data"]["effective"] == "qwen3.8-flash"
                      and pv_after["sha1"] == model_before,
                      wrote_model)
            # 预览必须自己把档位报出来：正文指纹里刻意没有它，业务存完模型却只看到
            # 「正文全部用代码默认值」，就会当成没保存（这一条就是这么来的）
            rep.check("预览里报出下一次调用真会用的档位与它是哪一层给的",
                      pv_after.get("runtime", {}).get("model") == "qwen3.8-flash"
                      and pv_after["runtime"]["model_from"] == "node",
                      pv_after.get("runtime"))
            rep.check("保存后下一次读就看见新档（生效不用等服务重启）",
                      c.get("/api/flow/config/prompt?type=tag_extract"
                            "&node=extract_base&part=model").json()["data"]["effective"]
                      == "qwen3.8-flash", wrote_model)
            c.delete("/api/flow/config/prompt?type=tag_extract"
                     "&node=extract_base&part=model")
        else:
            rep.skip("模型名覆盖写入/回落", "extract_base/model 在开发库已有业务覆盖")

        # 10c. 档位解析从标签提取私有升成公共能力以后，文本质检 / 工牌质检 / AI 值守
        #      也有节点清单了 —— 只有 model / thinking 两段，正文仍留在 .py 里。这一段
        #      当活服务确认三件事：形状对（不会让人改一段程序不读的正文）、按节点换档
        #      真能吃进去、删掉那一行就落回 .env 的默认大模型。最后那条就是业务口径
        #      「不指定就走 .env」，所以判死而不是判活。
        cfg_all = c.get("/api/flow/config/flows").json()["data"]["flows"]
        open_now = sorted(f["key"] for f in cfg_all if f.get("configurable"))
        rep.check("能配档位的流程是 8 条（标签提取 + 四条只有运行参数的 + 三条 PIA）",
                  open_now == ["alarm_config", "alarm_recognize", "badge_qc",
                               "pia_necessity", "pia_prefill", "pia_prereview",
                               "tag_extract", "text_qc"],
                  open_now)
        want_nodes = {"text_qc": {"llm.*", "extract", "sensitive_check"},
                      "badge_qc": {"llm.*", "extract"},
                      "alarm_config": {"llm.*", "understand", "clarify_time"},
                      "alarm_recognize": {"vl.*", "perceive_image"},
                      "pia_necessity": {"llm.*", "judge_semantics"},
                      "pia_prefill": {"llm.*", "read_material", "extract_elements",
                                      "answer_questions"},
                      "pia_prereview": {"llm.*", "read_material", "semantic_review"}}
        # 「代价那句」按流程分开判：PIA 三条真跑过、要把话说出来，其余四条没测过就必须
        # 留空 —— 页面上编一句「换档省一半钱」比不写更糟。一刀切要求空会把前者判红。
        measured = {"pia_necessity", "pia_prefill", "pia_prereview"}
        for t_, want in want_nodes.items():
            nd = c.get(f"/api/flow/config/nodes?type={t_}").json()
            data = nd.get("data") or {}
            got = {n["node"] for n in data.get("nodes", [])}
            rep.check(f"{t_}：节点清单可配且只有运行参数两段",
                      nd.get("ok") is True and got == want
                      and all(p["scope"] == "runtime"
                              for n in data.get("nodes", []) for p in n["parts"]),
                      {"节点": sorted(got), "覆盖": data.get("overrides")})
            chain = data.get("runtime_chain") or []
            note = data.get("runtime_note") or ""
            rep.check(f"{t_}：回落链里没有别人的设置项，代价那句该说的说、没测的别编",
                      "TAG_LLM_MODEL" not in " ".join(chain)
                      and len(chain) == 5
                      and (bool(note) if t_ in measured else note == ""),
                      {"链": chain, "代价": note[:24]})
        # 识别流程那一条链必须是视觉档：文本的「默认大模型」是 qwen3.8-flash 这类名字，
        # 发给视觉接口只会回「模型不存在」。链说错一层，页面上就会把人往那一层引。
        rec_chain = (c.get("/api/flow/config/nodes?type=alarm_recognize").json()
                     .get("data") or {}).get("runtime_chain") or []
        rep.check("alarm_recognize：回落链走视觉档，不落文本的默认大模型",
                  rec_chain == ["本节点", "公共段", "设置中心 DASHSCOPE_VL_MODEL",
                               ".env DASHSCOPE_VL_MODEL", "代码兜底 qwen-vl-max"],
                  rec_chain)
        probe_type, probe_node = "text_qc", "extract"
        pv0 = c.get(f"/api/flow/config/prompt/preview?type={probe_type}"
                   f"&node={probe_node}").json()["data"]
        rep.check("没配过的步骤：预览报出的档位就是 .env 里那个默认大模型",
                  pv0.get("runtime", {}).get("model_from") == "env"
                  and pv0.get("runtime", {}).get("thinking") is None
                  and not pv0.get("system") and "没有可改的分段" in (pv0.get("note") or ""),
                  {"runtime": pv0.get("runtime"), "note": (pv0.get("note") or "")[:30]})
        cur = c.get(f"/api/flow/config/prompt?type={probe_type}"
                    f"&node={probe_node}&part=model").json()["data"]
        if not cur["overridden"]:
            alt = "qwen3.7-plus" if pv0["runtime"]["model"] != "qwen3.7-plus" else "qwen3.8-flash"
            wrote = c.put("/api/flow/config/prompt", json={
                "type": probe_type, "node": probe_node, "part": "model",
                "content": alt, "updated_by": "verify_flow"}).json()
            pv1 = c.get(f"/api/flow/config/prompt/preview?type={probe_type}"
                        f"&node={probe_node}").json()["data"]
            rep.check("按节点换档：写一步只改这一步，来源报「本节点」",
                      wrote.get("ok") is True and pv1["runtime"]["model"] == alt
                      and pv1["runtime"]["model_from"] == "node",
                      {"写入": wrote.get("ok"), "档位": pv1.get("runtime")})
            other = c.get(f"/api/flow/config/prompt/preview?type={probe_type}"
                          "&node=sensitive_check").json()["data"]
            rep.check("同流程另一步没写过覆盖，继续吃默认档（换档不牵连）",
                      other["runtime"]["model"] == pv0["runtime"]["model"]
                      and other["runtime"]["model_from"] == "env",
                      other.get("runtime"))
            c.delete(f"/api/flow/config/prompt?type={probe_type}"
                     f"&node={probe_node}&part=model")
            pv2 = c.get(f"/api/flow/config/prompt/preview?type={probe_type}"
                        f"&node={probe_node}").json()["data"]
            rep.check("DELETE 那一行就回落默认档（开发库不留探针配置）",
                      pv2["runtime"] == pv0["runtime"],
                      {"跑前": pv0.get("runtime"), "删后": pv2.get("runtime")})
        else:
            rep.skip("按节点换档写入/回落",
                     f"{probe_type}/{probe_node}/model 在开发库已有业务覆盖")

        # 10d. 并行扇出「不是一个一个手写的结点」这件事，在活服务上怎么看？
        #      看清单的形状等于那份数据：每个分组一个提取节点、每个标签一个总结节点、
        #      每个维度一个维度节点，一个不多一个不少；再加上流程自己报的自检
        #      （self_check）没有 error。业务加一维之后跑这一层，如果哪一层还写着
        #      21/6/7，这里的等式和并集就会红。
        tg = c.get("/api/flow/config/nodes?type=tag_extract").json()["data"]
        sc = tg.get("self_check") or {}
        rep.check("标签提取：维度清单自检报告随清单一起回，且没有结构性错误",
                  sc.get("ok") is True and sc.get("errors") == [],
                  {"errors": sc.get("errors"), "warnings": sc.get("warnings")})
        by_kind: dict[str, list[str]] = {}
        for n in tg.get("nodes", []):
            by_kind.setdefault(n["kind"], []).append(n["node"])
        rep.check("标签提取：清单形状 = 段级 2 + 每组 1 + 每标签 1 + 每维 1",
                  len(by_kind.get("extract", [])) == sc.get("groups", 0) + 1
                  and len(by_kind.get("summary", [])) == sc.get("summary_tags", 0) + 1
                  and len(by_kind.get("dim", [])) == sc.get("dimensions", 0)
                  and len(tg.get("nodes", [])) == sum(sc.get(k, 0) for k in
                                                      ("groups", "summary_tags",
                                                       "dimensions")) + 2,
                  {k: len(v) for k, v in by_kind.items()})
        group_dims = {n["node"]: set(n.get("dims") or [])
                      for n in tg.get("nodes", []) if n["kind"] == "extract"}
        dim_nodes = {d.split(":", 1)[1] for d in by_kind.get("dim", [])}
        rep.check("标签提取：每一维都归进了某个并行分组（没有静默补「未提及」的那一维）",
                  set().union(*group_dims.values()) == dim_nodes,
                  {"漏在组外": sorted(dim_nodes - set().union(*group_dims.values()))})
        tag_dims = {n["node"]: set(n.get("dims") or [])
                    for n in tg.get("nodes", []) if n["kind"] == "summary"}
        rep.check("标签提取：总结标签引用的维度都在清单里，步骤名后缀不重名",
                  all(d <= dim_nodes for d in tag_dims.values())
                  and len(by_kind.get("summary", [])) == len(set(by_kind.get("summary", []))),
                  {"引用越界": sorted({d for v in tag_dims.values() for d in v} - dim_nodes)})
        first_two = tg.get("nodes", [])[:2]
        rep.check("标签提取：公共段那句「一次管几个」是现算的，不是抄下来的六个/七个",
                  first_two[0].get("applies_label") == f"{sc['groups']} 个提取分组"
                  and first_two[1].get("applies_label") == f"{sc['summary_tags']} 个总结标签",
                  [n.get("applies_label") for n in first_two])

        # 10e. 「贴一份提示词 → 智能体拆成格子 → 人点确认才生效」在活服务上的账。
        #      不花钱的那几条先验：没有正文格子的流程当场拒绝（任务都不登记）、草稿
        #      接口回信封、最近生效那一版读得到。真跑一次拆解既花钱又花时间（实测
        #      5,466 字原文：18 轮模型、66 秒、294k 入 / 3.5k 出，一次 ≈0.05 元），
        #      所以默认 SKIP，要实测就带 QC_PARSE_PROBE=1 跑这一层。
        before_tasks = (c.get("/api/ai/tasks?type=prompt_parse")
                        .json()["data"]["total"])
        refused = c.post("/api/flow/config/prompt/parse",
                         json={"type": "text_qc", "raw": "预算这一维判严一点"}).json()
        rep.check("只有档位、没有正文格子的流程被当场拒绝（不登记任务、不打模型）",
                  refused.get("ok") is False
                  and "没有可写的正文格子" in refused.get("error", ""), refused)
        rep.check("这条被拒的提交没在任务表里留下行（白占 worker 坑也是一种花钱）",
                  before_tasks == (c.get("/api/ai/tasks?type=prompt_parse")
                                   .json()["data"]["total"]),
                  {"拒前": before_tasks,
                   "拒后": c.get("/api/ai/tasks?type=prompt_parse").json()["data"]["total"]})
        stray = c.post("/api/flow/config/prompt/apply",
                       json={"type": "tag_extract", "doc_id": "probe-no-such-doc",
                             "overrides": {"dim:1672::values": 123}}).json()
        rep.check("改解本传的形状不对（值不是字符串）当场拒，不静默当成正文",
                  stray.get("ok") is False and "overrides" in stray.get("error", ""), stray)
        env_ok = (c.get("/api/flow/config/prompt/docs?type=tag_extract").json(),
                  c.get("/api/flow/config/prompt/doc/latest?type=tag_extract"
                        "&state=applied").json())
        rep.check("草稿清单与「最后一次输出给你的模板」在活服务上回信封",
                  env_ok[0].get("ok") is True and isinstance(env_ok[0]["data"]["docs"], list)
                  and env_ok[1].get("ok") is True
                  and {"type", "state", "doc"} <= set(env_ok[1]["data"]),
                  {"清单条数": len(env_ok[0]["data"]["docs"]),
                   "最近生效": bool(env_ok[1]["data"]["doc"])})
        if os.environ.get("QC_PARSE_PROBE"):
            probe_raw = ("预算这一维判严一点：只认客户自己说出口的数，销售猜的不算。\n"
                         "取值就留这三档：10万内、10-15万、未提及。\n"
                         "多开一个提取分组，按车系并行。")
            t_submit = time.time()
            sub = c.post("/api/flow/config/prompt/parse",
                         json={"type": "tag_extract", "raw": probe_raw,
                               "updated_by": "verify_flow"}).json()
            tid = (sub.get("data") or {}).get("task_id") or ""
            rep.check("提交这一跳立刻回 task_id（请求不陪模型跑一分钟）",
                      sub.get("ok") is True and bool(tid)
                      and sub["data"].get("stream", "").endswith("/stream"),
                      {"ok": sub.get("ok"), "error": sub.get("error"),
                       "回参": sorted((sub.get("data") or {}).keys()),
                       "等了": round(time.time() - t_submit, 2)})
            det = _wait_terminal(c, tid, 420) if tid else {}
            rep.check("拆解任务在活服务上跑到终态",
                      det.get("status") == "succeeded",
                      {"task_id": tid, "status": det.get("status"),
                       "error": det.get("error"),
                       "等了": round(time.time() - t_submit, 1)})
            evs = ((c.get(f"/api/ai/tasks/{tid}/events").json()["data"].get("events")
                    or []) if tid else [])
            # 事件表里除了进度行还有步骤边界行（status=start/done，data 是 null），
            # 所以先一次筛成「只有带 data 的进度行」，后面三处都从这一份里读。
            lines = [e["data"] for e in evs
                     if e.get("status") == "line" and isinstance(e.get("data"), dict)]
            marks = [d.get("mark") for d in lines]
            rep.check("进度一行一行进了事件表，最后一行说清这次换到了什么",
                      len(marks) >= 2 and marks[-1] == "saved",
                      {"行数": len(marks), "首行": marks[:1], "末行": marks[-1:],
                       "样例": [str(d.get("line") or "")[:60] for d in lines[-3:]]})
            bills = [d for d in lines if d.get("mark") == "model"]
            seq_in = [b.get("used_in") for b in bills]
            seq_out = [b.get("used_out") for b in bills]
            rep.check("花钱那几行自己带着累计账：入/出是到这一行为止一共多少，且只增不减",
                      bool(bills)
                      and all(isinstance(v, int) and v > 0 for v in seq_in)
                      and all(isinstance(v, int) for v in seq_out)
                      and seq_in == sorted(seq_in) and seq_out == sorted(seq_out),
                      {"model 行数": len(bills), "累计入": seq_in, "累计出": seq_out})
            step = (c.get(f"/api/ai/tasks/{tid}/steps/decompose").json()
                    ["data"]["data"]) if tid else {}
            doc_id = (step or {}).get("doc_id") or ""
            d = ((c.get(f"/api/flow/config/prompt/doc?type=tag_extract"
                        f"&doc_id={doc_id}").json() or {}).get("data") or {}
                 if doc_id else {})
            rep.check("真实一次拆解：草稿落成一行、原文里没说的事进了 notes、正文没落库",
                      bool(d) and d.get("state") == "pending" and (d.get("notes") or []),
                      {"doc_id": doc_id, "state": d.get("state"),
                       "edits": len(d.get("edits") or []),
                       "blocked": len(d.get("blocked") or []),
                       "notes": len(d.get("notes") or [])})
            rep.note("拆解实测", {"模型": d.get("model"), "轮数": (step or {}).get("iters"),
                                  "工具调用": (step or {}).get("tool_calls"),
                                  "token": (step or {}).get("usage"),
                                  # 两处账各自独立：行内累计来自事件流，token 来自这一步的产物
                                  "进度行末账": {"入": seq_in[-1] if seq_in else None,
                                                 "出": seq_out[-1] if seq_out else None},
                                  "清单字数": (step or {}).get("system_chars"),
                                  "原文字数": (step or {}).get("raw_chars"),
                                  "拆出": len(d.get("edits") or []),
                                  "拦下": len(d.get("blocked") or []),
                                  "等了": round(time.time() - t_submit, 1)})
            before_ov = c.get("/api/flow/config/nodes?type=tag_extract"
                              ).json()["data"]["overrides"]
            rep.check("拆解这一步一个字都没写进生效表",
                      before_ov == base_overrides,
                      {"多出": sorted(set(str(x) for x in (before_ov or {}))
                                      - set(str(x) for x in (base_overrides or {})))})
            refs = [e["ref"] for e in (d.get("edits") or []) if not e.get("needs_materialize")]
            if refs:
                ap = c.post("/api/flow/config/prompt/apply",
                            json={"type": "tag_extract", "doc_id": doc_id,
                                  "include": refs,
                                  "overrides": {"dim:999999::values": "探针改的：这一条草稿里没有"},
                                  "updated_by": "verify_flow"}).json()
                ad = ap.get("data") or {}
                rep.check("点生效才落库，且报得出哪几步拼出来的正文变了（本地拼装，不花钱）",
                          ap.get("ok") is True and len(ad.get("applied") or []) == len(refs)
                          and any(f["changed"] for f in ad.get("fingerprints") or []),
                          {"落库": len(ad.get("applied") or []), "期望": len(refs),
                           "指纹变": [f["node"] for f in ad.get("fingerprints") or []
                                     if f["changed"]]})
                rep.check("改解本改到草稿外的一格：报「没地方落」，其他条照常落库",
                          any("没地方落" in (f.get("error") or "")
                              and f.get("ref") == "dim:999999::values"
                              for f in ad.get("failed") or []),
                          {"failed": ad.get("failed"),
                           "落库": len(ad.get("applied") or [])})
                bk = c.post("/api/flow/config/prompt/revert",
                            json={"type": "tag_extract", "doc_id": doc_id,
                                  "updated_by": "verify_flow"}).json()
                rep.check("退回这一版以后开发库回到跑前状态（共享库不留探针配置）",
                          bk.get("ok") is True
                          and c.get("/api/flow/config/nodes?type=tag_extract"
                                    ).json()["data"]["overrides"] == base_overrides,
                          {"ok": bk.get("ok"), "error": bk.get("error"),
                           "restored": len((bk.get("data") or {}).get("restored") or [])})
            else:
                rep.skip("生效/退回往返", "模型这次没拆出可生效的正文行（notes 里的那类不落库）")
            if doc_id:
                c.delete(f"/api/flow/config/prompt/doc?type=tag_extract&doc_id={doc_id}")
        else:
            rep.skip("真实一次拆解与生效/退回往返（花钱：一次约五分钱、一分多钟）",
                     "带 QC_PARSE_PROBE=1 跑这一层才打模型")

        left = c.get("/api/flow/config/nodes?type=tag_extract").json()["data"]["overrides"]
        rep.check("跑完开发库回到跑前状态（只多不少也不丢）", left == base_overrides,
                  {"跑前": sorted((k, sorted(v)) for k, v in base_overrides.items()),
                   "跑后": sorted((k, sorted(v)) for k, v in left.items())})

        # 10f. 对外结果只给业务声明要的字段。用库里最近一条跑成的标签提取任务来比，
        #      不新起任务（一次模型调用约两三分钱、一分多钟）。这一条只验活服务的读侧；
        #      回调体和这个端点走的是同一个函数（common.outward.public_result），所以
        #      两端不会各说各话 —— 发出去的那份里真没有诊断，就靠这一个判定钉住。
        done_id = ((c.get("/api/ai/tasks", params={"type": "tag_extract",
                                                   "status": "succeeded", "limit": 1})
                    .json()["data"]["items"]) or [{}])[0].get("task_id")
        if not done_id:
            rep.skip("对外结果只含声明的字段",
                     "开发库里没有跑成的 tag_extract 任务；先提交一条再重跑这一层")
        else:
            sent = c.get(f"/api/ai/tasks/{done_id}/result").json()["data"]
            full_r = c.get(f"/api/ai/tasks/{done_id}/steps/assemble_result").json()
            # 任务行留 30 天、步骤正文只留 7 天（FLOW_STEP_RETENTION_DAYS）。库里最近一条
            # 跑成的任务可能正文已经过期，这时拿不到全文不是回归，跳过并说清是谁过期了。
            if not full_r.get("ok"):
                rep.skip("对外结果只含声明的字段",
                         f"最近一条跑成的 tag_extract（{done_id[:8]}）步骤正文已过保留窗口"
                         "（默认 7 天），全文取不回来；先提交一条新的再重跑这一层")
            else:
                full = full_r["data"]["data"]
                rep.check("对外结果只有声明的两块（quality/meta 不跟着发出去）",
                          set(sent["result"]) == {"detailed_extraction", "summary_tags"},
                          sorted(sent["result"]))
                rep.check("排障用的诊断仍在步骤全文里（这一刀没砍到看板）",
                          {"quality", "meta"} <= set(full), sorted(full))
                body_bytes = sum(s["bytes"] for s in
                                 c.get(f"/api/ai/tasks/{done_id}/steps").json()["data"]["steps"])
                rep.note("同一条任务的三份体积",
                         f"对外 {len(json.dumps(sent['result'], ensure_ascii=False))} 字 / "
                         f"收尾这步全文 {len(json.dumps(full, ensure_ascii=False))} 字 / "
                         f"全部步骤正文合计 {body_bytes:,} 字节")

        # 11. 运行时自描述
        rt = c.get("/api/ai/runtime").json()["data"]
        rep.note("runtime", {k: rt["runtime"][k] for k in
                             ("db", "store", "concurrency", "callbacks_delivered")})
        rep.check("runtime 报告 store=db", rt["runtime"]["store"] == "db", rt)
        rep.check("回调计数增加", rt["runtime"]["callbacks_delivered"] >= 1, rt)
        rep.check("任务计数非空", bool(rt["task_counts"]), rt)
        rep.note("task_id", task_id)
        # 12. 撤销竞态：取消落在「已抢到租约、首步还没落库」那个窗口里时，任务必须
        #     自己走到终态。曾经这里是永久 canceling —— 步骤落库的租约校验只认
        #     running，worker 抛 LeaseLost 后弃坑不写终态。用感知替身跑，零模型开销。
        cat = c.get("/api/ai/sim/scripts", timeout=20).json().get("data") or {}
        stand_in = next((s["perception"] for s in cat.get("scripts", [])
                         if s.get("key") == "event:人员进入"), None)
        if stand_in is None:
            rep.warn("撤销竞态：模拟剧本里没有「人员进入」，这一条没验过（不是通过）")
        else:
            raced, tids = 0, []
            for i in range(3):
                payload = {"image_url": "", "captured_at": None,
                           "event_id": f"verify-cancel-{int(time.time() * 1000)}-{i}",
                           "config": {"scene": "家庭", "focus_events": ["人员进入"],
                                      "mute_events": [], "mute_abstract": False,
                                      "time_range": None, "region": None}}
                sub = c.post("/api/ai/tasks", json={
                    "type": "alarm_recognize",
                    "input": {"text": json.dumps(payload, ensure_ascii=False),
                              "perception_stand_in": stand_in},
                    "biz_key": payload["event_id"], "wait_secs": 0, "max_attempts": 1,
                }).json()
                if not sub.get("ok"):
                    rep.check("撤销竞态：提交被接受", False, sub)
                    break
                tid = sub["data"]["task_id"]
                tids.append(tid)
                # 不 sleep：紧跟提交取消，才撞得进那个窗口
                cr = c.post(f"/api/ai/tasks/{tid}/cancel").json()
                if (cr.get("data") or {}).get("status") == "canceling":
                    raced += 1
            else:
                rep.check("撤销竞态：提交后立刻取消，接口接受", True)
                stuck = []
                for tid in tids:
                    det = _wait_terminal(c, tid, 60)
                    if det.get("status") not in ("succeeded", "failed", "canceled"):
                        stuck.append((tid, det.get("status")))
                rep.check("撤销竞态：60s 内全部落终态，没有一条停在 canceling",
                          not stuck, f"卡住 {stuck}" if stuck else "")
                rep.note("撤销竞态观测", f"{len(tids)} 条里 {raced} 条回执是 canceling"
                                        f"（这些才真正走了竞态路径）")
    finally:
        # 收尾：把还挂在 awaiting 的两条取消掉，别在开发库里留孤儿
        for t in (bid, task_id):
            if t:
                try:
                    c.post(f"/api/ai/tasks/{t}/cancel")
                except Exception:
                    pass
        srv.shutdown()
    return not rep.fail


def _wait_status(c, task_id, want, secs) -> str:
    deadline = time.time() + secs
    st = ""
    while time.time() < deadline:
        st = c.get(f"/api/ai/tasks/{task_id}").json()["data"]["status"]
        if st == want:
            return st
        time.sleep(0.3)
    return st


def _wait_terminal(c, task_id, secs) -> dict:
    """等到任务进终态，回那一份详情；超时回最后一份（调用方自己看 status）。

    终态用「是不是这三个之一」判，不写死要哪一个：拆解这类任务的失败形态也是终点，
    探针要报的是「走到哪儿了」，不是替业务许愿。
    """
    deadline = time.time() + secs
    det: dict = {}
    while time.time() < deadline:
        det = c.get(f"/api/ai/tasks/{task_id}").json()["data"]
        if det.get("status") in ("succeeded", "failed", "canceled"):
            return det
        time.sleep(0.5)
    return det


def _wait_cb(c, task_id, secs) -> str:
    deadline = time.time() + secs
    cb = ""
    while time.time() < deadline:
        cb = c.get(f"/api/ai/tasks/{task_id}").json()["data"]["callback_status"]
        if cb == "succeeded":
            return cb
        time.sleep(0.3)
    return cb


# ---------------------------------------------------------------------------
# 第 3 层：后台管理接口（真实服务 + 真实 MySQL，写完复位）
# ---------------------------------------------------------------------------
def layer_admin(rep: Report) -> bool:
    """对活服务跑一遍 ``/api/admin/*``：门、设置读写、只读报表。

    非破坏性约定：

    - 写过的配置项在收尾全部 ``reset``，回落 env / 代码默认；
    - 库里原本没有口令时，临时引导一个（否则拿不到 token，写类接口没法验），
      收尾删掉这行，``/api/admin/session`` 回到 ``passcode_set=false``；
    - 清理只调 ``/api/admin/cleanup/plan`` 和 ``dry_run=true``，绝不真删；
    - 库里已经有别人的口令、又没传 QC_ADMIN_PASSCODE 时，需要 token 的写类判定记
      SKIP/WARN 而不是 FAIL（红只代表「代码坏了」），那条路径由第 1 层
      ``tests.admin_api_test`` 在隔离库里跑全；
    - 全程不打印任何密钥原值，只打印长度和掩码形状。
    """
    import secrets as _sec

    import httpx

    print("\n=== 第 3 层 · 后台管理接口（真 MySQL，写过的项跑完复位）===")
    if not _port_open("127.0.0.1", 8000):
        rep.check("后端在 :8000 可达", False, "先启动服务：cd app && python main.py")
        return False

    key = _api_key()
    c = httpx.Client(base_url=_BASE, headers={"X-API-Key": key}, timeout=30)
    anon = httpx.Client(base_url=_BASE, timeout=30)
    # 登录/引导走这一把一次性的客户端：服务端下发的会话是一枚 cookie，落在这个探针
    # 自己的 jar 里就变成「已经登录的浏览器」，后面「无 token 的写接口 401」那两条
    # 断言测的不再是它们要测的事。cookie 这条路自己有一项判定（见下面 sessions）。
    probe = httpx.Client(base_url=_BASE, headers={"X-API-Key": key}, timeout=30)
    wrote: list[str] = []          # 需要收尾 reset 的键
    token = ""
    bootstrapped = False           # 口令是探针临时设的，收尾要删
    base_passcode = False
    base_overrides = 0
    try:
        # 0. 同上：这一层验的是不是仓库这一版，先说清
        _code_stamp(rep, c)
        # 1. 第一道门：API Key
        if key:
            rep.check("未带 API Key 的后台读接口 401",
                      anon.get("/api/admin/settings").status_code == 401,
                      "服务是鉴权直通（进程环境没 API_KEY）")
        else:
            rep.skip("未带 API Key 的后台读接口 401", "服务鉴权直通，没处验")

        s = c.get("/api/admin/session")
        rep.check("GET /api/admin/session 200", s.status_code == 200, s.text[:150])
        base_passcode = bool((s.json().get("data") or {}).get("passcode_set"))
        rep.note("起始状态", {"passcode_set": base_passcode})
        base_overrides = int(((c.get("/api/admin/health").json().get("data")
                               or {}).get("override_rows")) or 0)

        # 2. 第二道门：拿到管理 token
        # 登录名 + 密码两格都必填（11-21 起）。名字来自 QC_ADMIN_USERNAME / ADMIN_USERNAME，
        # 都没设就是引导那一次用的默认值 admin；库里改成别的名字时，跑探针要显式带上。
        admin_user = next((v.strip() for v in
                           (os.getenv("QC_ADMIN_USERNAME"), os.getenv("ADMIN_USERNAME"))
                           if (v or "").strip()), "admin")
        if base_passcode:
            rep.check("错密码登录被拒 401",
                      probe.post("/api/admin/login",
                                 json={"username": admin_user,
                                       "passcode": "definitely-wrong"}).status_code == 401)
            # 不存在的登录名也要被拒，而且回同一句话：这一格是「枚举口」的判据。
            ghost = probe.post("/api/admin/login",
                               json={"username": "qc-no-such-user-1121",
                                     "passcode": "definitely-wrong"})
            rep.check("查无此名与密码错回同一句话（不能拿来枚举登录名）",
                      ghost.status_code == 401
                      and ghost.json().get("detail") == "登录名或密码不正确",
                      f"{ghost.status_code} {str(ghost.json())[:120]}")
            # 密码只可能来自进程环境：库里存的是 PBKDF2 哈希，读不出原文。两个变量名
            # 都当候选试（QC_ADMIN_PASSCODE 是探针专用，ADMIN_PASSCODE 是本机习惯名），
            # 原值一律不进日志 —— 判定只看状态码和 ok 字段。
            given = next((v.strip() for v in
                          (os.getenv("QC_ADMIN_PASSCODE"), os.getenv("ADMIN_PASSCODE"))
                          if (v or "").strip()), "")
            if given:
                lr = probe.post("/api/admin/login",
                                json={"username": admin_user, "passcode": given})
                body = lr.json() if "json" in (lr.headers.get("content-type") or "") else {}
                token = (body.get("data") or {}).get("token") or ""
                if lr.status_code == 200 and body.get("ok") is True and token:
                    rep.check("正确密码换到 token", True)
                    rep.note("登录身份", {"username": admin_user,
                                          "role": (body.get("data") or {}).get("role")})
                    # cookie 这条路是浏览器真正走的那条：只带它、不带 X-API-Key，
                    # 读接口也该放行。名字来自 app/common/admin_sessions.COOKIE_NAME，
                    # 这一层是黑盒探针，不 import 被测代码，所以在这里按字面写死。
                    ck = anon.get("/api/admin/sessions",
                                  cookies={"qc_admin": lr.cookies.get("qc_admin", "")})
                    rep.check("只带会话 cookie 的后台读接口 200（不要 API Key）",
                              ck.status_code == 200, ck.text[:150])
                else:
                    # 接口行为是对的（密码不对就该 401），对不上的是探针拿到的值。
                    # 记 WARN 而不是 FAIL：红的是「这段没验到」，不是「代码坏了」，
                    # 写类路径在隔离库里由第 1 层 tests.admin_api_test 全跑过。
                    rep.warn("登录 token 及依赖它的写类判定",
                             f"传入的密码被拒（{lr.status_code}）；"
                             f"确认 QC_ADMIN_PASSCODE 是那串的当前值、QC_ADMIN_USERNAME 是 {admin_user}")
                    token = ""
            else:
                # 没有 token 时写类接口只会拿到 401，那不是被测代码坏了，是没法验。
                # 依赖 token 的判定各自 SKIP（见下面 cleanup / replay_callback），
                # 同一条写类路径在第 1 层 tests.admin_api_test 里对着隔离库全跑过。
                rep.skip("登录 token（要 QC_ADMIN_PASSCODE）",
                         "库里已设密码；要覆盖这段就 export QC_ADMIN_PASSCODE=<密码> 再跑")
        else:
            bp = probe.post("/api/admin/passcode",
                            json={"username": admin_user,
                                  "new": "verify-" + _sec.token_hex(8)})
            d = bp.json().get("data") or {}
            rep.check("无账号时首次引导可用（此时只靠 API Key 保护）",
                      bp.status_code == 200 and d.get("bootstrap") is True and d.get("token"),
                      f"{bp.status_code} {bp.text[:120]}")
            token = d.get("token") or ""
            bootstrapped = bool(token)
            # 设过之后再改，既不带原密码也不带 token，必须被拒 —— 否则拿到 key 的人能提自己
            rep.check("改密码要原密码或登录态",
                      c.post("/api/admin/passcode",
                             json={"username": admin_user,
                                   "new": "another-pass"}).json().get("ok") is False)
            rep.check("短密码被拒（<6 位）",
                      c.post("/api/admin/passcode",
                             json={"new": "abc"}).json().get("ok") is not True)

        auth = {"X-Admin-Token": token} if token else {}
        if token:
            rep.check("无 token 的写接口 401",
                      c.put("/api/admin/settings",
                            json={"values": {"CALLBACK_MAX_ATTEMPTS": 3}}).status_code == 401)
            rep.check("伪造 token 的写接口 401",
                      c.put("/api/admin/settings",
                            # 会话认的是 flow_admin_sessions 里那一行，不是串上写的数：
                            # 编一条形似而库里没有的，照样要拒（旧写法是 admin.<未来时间戳>.<乱码>，
                            # 那验的是已经被拿掉的无状态 HMAC 串）。
                            headers={"X-Admin-Token": "as_" + _sec.token_hex(32)},
                            json={"values": {"CALLBACK_MAX_ATTEMPTS": 3}}).status_code == 401)

        # 3. 校验：非法值要变成业务错误，而不是 500
        cases = (
            ("越界", {"FLOW_WORKER_CONCURRENCY": 999}, "应在"),
            ("非数字", {"FLOW_WORKER_CONCURRENCY": "abc"}, "要填数字"),
            ("未知键", {"NO_SUCH_KEY_X": "1"}, "未知配置项"),
            ("口令走专用接口", {"ADMIN_PASSCODE": "x"}, "专用接口"),
            # FLOW_DB_URL / FLOW_STORE_BACKEND 根本不在 SPEC 里：连接串不属于「页面可改」
            # 的配置项，走的是未知键这条路，同样写不进去。
            ("DB 连接串不落库", {"FLOW_DB_URL": "mysql://x"}, "未知配置项"),
            ("ints 写成非整数", {"FLOW_RETRY_BACKOFF": "30,abc"}, "整数"),
        )
        if token:
            for label, vals, want in cases:
                r = c.put("/api/admin/settings", headers=auth, json={"values": vals})
                b = r.json()
                rep.check(f"设置校验拒绝「{label}」",
                          r.status_code == 200 and b.get("ok") is False
                          and want in (b.get("error") or ""),
                          f"{r.status_code} {b.get('error')}")
            # 整批原子：一项坏 → 好的那项也不许落库
            r = c.put("/api/admin/settings", headers=auth, json={"values": {
                "CALLBACK_MAX_ATTEMPTS": 3, "FLOW_WORKER_CONCURRENCY": 999}})
            rep.check("一批里有一项非法则整批不写",
                      r.json().get("ok") is False
                      and _setting_item(c, "CALLBACK_MAX_ATTEMPTS").get("source") != "db",
                      _setting_item(c, "CALLBACK_MAX_ATTEMPTS"))

        # 4. 热生效闭环：写 → 列表看到 db → health 看到 db → reset → 回落
        hot = "FLOW_RESULT_INLINE_MAX"
        if token:
            r = c.put("/api/admin/settings", headers=auth, json={"values": {hot: 3000}})
            rep.check("写入一项热配置", r.json().get("ok") is True, r.json().get("error"))
            wrote.append(hot)
            it = _setting_item(c, hot)
            rep.check("列表里来源变 db、值 3000",
                      (it.get("source"), it.get("value")) == ("db", 3000), it)
            h = _get_json(c, "/api/admin/health").get("data") or {}
            rep.check("health 的 settings_source 也报 db（force 重读缓存）",
                      (h.get("settings_source") or {}).get(hot) == "db",
                      (h.get("settings_source") or {}).get(hot))
            rep.check("override_rows 跟着 +1",
                      h.get("override_rows", 0) >= base_overrides + 1, h.get("override_rows"))
            rr = c.post("/api/admin/settings/reset", headers=auth, json={"keys": [hot]})
            rep.check("恢复默认：删掉覆盖行",
                      rr.json().get("ok") is True
                      and (rr.json().get("data") or {}).get("reset", 0) >= 1, rr.text[:150])
            if hot in wrote:
                wrote.remove(hot)
            rep.check("回落后来源不再是 db",
                      _setting_item(c, hot).get("source") != "db", _setting_item(c, hot))

            # 冷配置：允许写，但必须明确标出「待重启」
            cold = "FLOW_WORKER_CONCURRENCY"
            r = c.put("/api/admin/settings", headers=auth, json={"values": {cold: 4}})
            wrote.append(cold)
            rep.check("冷配置写入并列出 needs_restart",
                      cold in ((r.json().get("data") or {}).get("needs_restart") or []),
                      r.text[:150])
            rep.check("待重启清单里含该项",
                      cold in (_get_json(c, "/api/admin/settings")
                               .get("data") or {}).get("pending_restart", []))
            c.post("/api/admin/settings/reset", headers=auth, json={"keys": [cold]})
            wrote.remove(cold)

        # 5. 密钥只回掩码
        items = (_get_json(c, "/api/admin/settings").get("data") or {}).get("items") or []
        by_key = {i["key"]: i for i in items}
        rep.check("配置项数量 = SPEC 条数", len(items) >= 24, len(items))
        for k in ("API_KEY", "CALLBACK_SIGN_SECRET"):
            it = by_key.get(k, {})
            rep.check(f"{k} 只回掩码（长度 {len(str(it.get('value') or ''))}）",
                      it.get("masked") is True
                      and (str(it.get("value") or "") == "" or "*" in str(it.get("value"))),
                      {"masked": it.get("masked"), "len": len(str(it.get("value") or ""))})
        pc = by_key.get("ADMIN_PASSCODE", {})
        rep.check("口令项不可直接编辑、不可回读",
                  pc.get("editable") is False and pc.get("masked") is True, pc)

        # 默认大模型：这一档以前只读 .env（改一次重启一次），现在进了设置中心。
        # 只验读得到、可编辑、标着热生效；写类路径在第 1 层 tests.llm_client_test 里
        # 对着隔离环境跑全（DB > env > qwen-max 三层、形态校验）。
        dm = by_key.get("DASHSCOPE_MODEL", {})
        rep.check("默认大模型在设置中心可编辑且标着热生效",
                  dm.get("editable") is True and dm.get("hot") is True
                  and dm.get("group") == "模型调用",
                  {k: dm.get(k) for k in ("value", "source", "hot", "editable", "group")})
        rep.check("默认大模型的来源只会是 设置中心 或 .env（代码兜底那层留空）",
                  dm.get("source") in ("env", "db"),
                  {"source": dm.get("source"), "value": dm.get("value")})

        # 6. 只读报表
        ov = c.get("/api/admin/overview")
        d = ov.json().get("data") or {}
        rep.check("overview 200 且带任务分布",
                  ov.status_code == 200 and "task_counts" in d, ov.text[:150])
        rep.check("overview 带存储占用与保留窗口",
                  "storage" in d and "windows" in (d.get("retention") or {}), list(d))
        rep.check("cleanup/plan 只算不删",
                  c.get("/api/admin/cleanup/plan").status_code == 200)
        # 带 token 才验得到：没有 token 时这两个接口只会回 401，那是缺前置条件，
        # 不是被测代码坏了 —— 记 SKIP，别让整层看着像红。
        if token:
            dry = c.post("/api/admin/cleanup", headers=auth, json={"dry_run": True})
            rep.check("cleanup dry_run=true 不落刀",
                      dry.status_code == 200
                      and (dry.json().get("data") or {}).get("dry_run") is True,
                      dry.text[:150])
        else:
            rep.skip("cleanup dry_run=true 不落刀", "要登录 token")
        ts = _get_json(c, "/api/admin/tasks?limit=2").get("data") or {}
        rep.check("任务列表分页可用",
                  ts.get("limit") == 2 and len(ts.get("items") or []) <= 2, ts.get("limit"))
        rep.check("limit 封顶 200",
                  (_get_json(c, "/api/admin/tasks?limit=9999").get("data") or {}).get("limit") == 200)
        if token:
            rep.check("不存在的任务重投回调 404",
                      c.post("/api/admin/tasks/__nope__/replay_callback",
                             headers=auth).status_code == 404)
        else:
            rep.skip("不存在的任务重投回调 404", "要登录 token")
        db = (_get_json(c, "/api/admin/health").get("data") or {}).get("db") or ""
        rep.check("health 里的 DB 串已掩码",
                  "***@" in db or "@" not in db, db[:48])
        if (ts.get("items") or []):
            tid0 = ts["items"][0]["task_id"]
            det = c.get(f"/api/ai/tasks/{tid0}")
            rep.check("后台点开任务详情 200", det.status_code == 200, det.status_code)

        # 7. 租户：真库上「归属列能用」+「一家只看得到自己」
        _tenant_live(rep, c, auth, token)
        # 8. 模型清单：新表在真库上建起来了 + 登记/改/停用/真删这一条链
        _models_live(rep, c, auth, token)
    finally:
        keys = list(dict.fromkeys(wrote))
        if bootstrapped:
            keys.append("ADMIN_PASSCODE")
        if keys and token:
            try:
                c.post("/api/admin/settings/reset",
                       headers={"X-Admin-Token": token}, json={"keys": keys})
            except Exception as e:
                print(f"  [复位] reset 失败，手工检查 flow_settings：{type(e).__name__}: {e}")
        if token:
            # 探针这一台的会话收尾撤掉：口令那行被 reset 删了以后，旧会话不该还能开门，
            # 否则「库里已经没有口令、这台浏览器还登着」就是这次改动留下的那件不该留的事。
            try:
                lo = probe.post("/api/admin/logout", headers=auth)
                rep.check("收尾：探针这台设备的会话已撤销",
                          _json_body(lo).get("data", {}).get("revoked") == 1, lo.text[:150])
                rep.check("撤销之后同一 token 401",
                          c.put("/api/admin/settings", headers=auth,
                              json={"values": {"CALLBACK_MAX_ATTEMPTS": 3}}).status_code == 401)
            except Exception as e:
                print(f"  [复位] 会话撤销失败：{type(e).__name__}: {e}")
        probe.close()
        after = _get_json(c, "/api/admin/health").get("data") or {}
        rep.check("收尾：覆盖行数回到起始值",
                  int(after.get("override_rows") or 0) == base_overrides,
                  after.get("override_rows"))
        # 11-21 之后超管密码的真相在 flow_login_accounts 那一行上，探针能引导它、
        # 不能从 HTTP 侧删掉它（最后一个启用的超管删不掉，那是防锁死的线）。
        # 所以这一格按「本次跑是否引导过」判，而不是要求回到起始值：全新库第一次
        # 跑必然留下一个账号，说一句比假装能收回来说得清。
        expect_set = True if bootstrapped else base_passcode
        rep.check("收尾：超管账号状态和本次跑的形状一致",
                  bool(after.get("passcode_set")) == expect_set, after.get("passcode_set"))
        if bootstrapped:
            rep.note("本次跑留下的账号",
                     f"在这台全新库上引导出了一个超级管理员「{admin_user}」（随机密码，只在这一次回显过）；"
                     "正式上线前用 scripts/reset_passcode.py --set 换成正式密码")
        c.close()
        anon.close()
    return not rep.fail


def _get_json(c, url) -> dict:
    import contextlib

    import httpx

    try:
        return c.get(url).json()
    except (httpx.HTTPError, ValueError):
        return {}


def _json_body(r) -> dict:
    """写接口的回包。非 JSON（500 的 HTML 错误页、网关插一页）时给空字典，让判据红在
    「形状不对」上，而不是探针自己抛一个 JSONDecodeError 把整层打断。"""
    try:
        return r.json() if "json" in (r.headers.get("content-type") or "") else {}
    except ValueError:
        return {}


#: 探针自己在开发库上占的那一家。名字是它唯一的身份：每轮跑完把它停用，下一轮按名字
#: 找回来、重新启用并轮换钥匙 —— 明文只在发放那一次回显，第二轮拿不到上一轮那把。
PROBE_TENANT_NAME = "探针自测（verify_flow）"


def _tenant_live(rep: Report, c, auth: dict, token: str) -> None:
    """租户那一段：归属列在**真 MySQL** 上能用吗，一家是不是只看得到自己。

    第 1 层 ``tests.tenant_api_test`` 那十五项在隔离 SQLite 上跑，验的是形状；这一处
    只补 SQLite 给不了的两件事：

    1. ``flow_tasks.tenant_id`` 这条 ``ALTER`` 真的落了。列不在时 ORM 的每条 SELECT
       都会报错，运维中心、门户、提交任务一起 500，日志里只有一行 OperationalError，
       看着像服务坏了 —— 所以这里把「列读得到」和「写得进去」分开钉。
    2. 真库上的按家聚合（``GROUP BY tenant_id``）跑不跑得动。

    3. 门户改成「登录名 + 密码」（11-21）之后，这一面的身份换算接没接上：只带 cookie
       能不能读回这一家的账、停掉某一个人时这家的机器钥匙是不是照旧能用。

    落库那条用 ``passenger_flow``：它一步大模型都不调、挂起在人工确认，是唯一能免费
    往 ``flow_tasks`` 插一行的入口。全程不打印密钥明文，只打印长度和 ``key_hint``。
    """
    import secrets as _sec

    import httpx

    d = _get_json(c, "/api/admin/tenants").get("data") or {}
    rep.check("GET /api/admin/tenants 回 items / unassigned / key_shape",
              {"items", "unassigned", "key_shape"} <= set(d), list(d))
    one = (_get_json(c, "/api/admin/tasks?limit=1").get("data") or {}).get("items") or []
    rep.check("flow_tasks.tenant_id 在真库上读得到（缺这列时这条查询直接 500）",
              bool(one) and {"tenant_id", "tenant_name"} <= set(one[0]),
              list(one[0])[:14] if one else "任务表是空的")
    un = (_get_json(c, "/api/admin/tasks?tenant=unassigned&limit=1").get("data") or {})
    if not token:
        rep.skip("发钥匙 → 认钥匙 → 落归属 → 隔离 → 停用",
                 "要登录 token；同一条链在第 1 层 tests.tenant_api_test 对着隔离库全跑过")
        return

    probe = next((it for it in (d.get("items") or [])
                  if it.get("name") == PROBE_TENANT_NAME), None)
    if probe:
        if probe.get("status") != "enabled":
            c.patch(f"/api/admin/tenants/{probe['tenant_id']}", headers=auth,
                    json={"status": "enabled"})
        r = c.post(f"/api/admin/tenants/{probe['tenant_id']}/rotate_key", headers=auth)
        action = "轮换"
    else:
        r = c.post("/api/admin/tenants", headers=auth,
                   json={"name": PROBE_TENANT_NAME,
                         "note": "探针每轮跑都会轮换这把钥匙，跑完停用"})
        action = "发放"
    body = r.json() if "json" in (r.headers.get("content-type") or "") else {}
    data = body.get("data") or {}
    key = str(data.get("api_key") or "")
    if not rep.check(f"{action}钥匙 200、标着 once、明文形状是 qk-+32 位十六进制",
                     body.get("ok") is True and data.get("once") is True
                     and re.fullmatch(r"qk-[0-9a-f]{32}", key) is not None,
                     f"{r.status_code} {str(body)[:160]}"):
        return
    tid = str(data.get("tenant_id") or "")
    rep.note("探针租户", f"{tid}（key_hint={data.get('key_hint')}，明文长 {len(key)}，不打印）")
    lst_after = c.get("/api/admin/tenants").text
    rep.check("后台列表只回 key_hint，全响应里查不到那把明文", key not in lst_after,
              f"明文出现在列表回参里（长度 {len(lst_after)}）")

    tc = httpx.Client(base_url=_BASE, headers={"X-API-Key": key}, timeout=30)
    task_id = ""
    try:
        # 1. 这把钥匙在门户层是有效凭证，且认得出是哪家
        me = tc.get("/api/tenant/me")
        md = (me.json().get("data") or {}) if me.status_code == 200 else {}
        rep.check("租户密钥进 /api/tenant/me 200 且 tenant_id 对得上",
                  me.status_code == 200 and md.get("tenant_id") == tid,
                  f"{me.status_code} {str(md)[:140]}")
        rep.check("key_hint 就是明文前 11 个字符（够认领、不够调用）",
                  md.get("key_hint") == key[:11],
                  {"hint": md.get("key_hint"), "head": key[:11]})
        rep.check("门户回参里不回明文钥匙（库里只有 SHA-256，读不回来）",
                  key not in me.text, len(me.text))
        # 2. 两道方向相反的挡：租户钥匙不许进后台控制台，后台钥匙没有「哪家」
        rep.check("租户密钥调后台控制台 403",
                  tc.get("/api/admin/settings").status_code == 403)
        rep.check("全局 API_KEY 进门户层 403", c.get("/api/tenant/me").status_code == 403)
        # 3. 真库写归属：这一行落不进 tenant_id，后面每一屏都是空的
        sub = tc.post("/api/ai/tasks", json={
            "type": "passenger_flow", "biz_key": f"verify-tenant-{int(time.time())}"})
        task_id = str(((sub.json().get("data") or {}).get("task_id")) or "")
        if rep.check("租户密钥提交一条任务 200",
                     sub.status_code == 200 and task_id, f"{sub.status_code} {sub.text[:160]}"):
            # 抢不到 worker（服务把 FLOW_RUNTIME 关了）时任务会一直 pending；这里只等
            # 「这一行带着 tenant_id 落库」，那在提交当场就写完，不等执行。
            got = _get_json(c, f"/api/admin/tasks?tenant={tid}&limit=20").get("data") or {}
            mine = {str(it.get("task_id")) for it in (got.get("items") or [])}
            rep.check("按这家筛任务列表筛得到刚提交的那条（tenant_id 真落库了）",
                      task_id in mine,
                      {"total": got.get("total"), "head": list(mine)[:2]})
            # 4. 门户只看得到自己：别人家（这里是「后台/未登记」那档）的任务回 404
            other = str((((un.get("items") or [{}])[0]).get("task_id")) or "")
            if other:
                r404 = tc.get(f"/api/tenant/tasks/{other}")
                rep.check("越权读别人那条任务 404（不是 403，不替别人确认 ID 存在）",
                          r404.status_code == 404, r404.status_code)
            else:
                rep.skip("越权读别人那条任务 404", "「后台/未登记」那档现在没有任务行")
            own = _get_json(tc, "/api/tenant/tasks?limit=10").get("data") or {}
            rep.check("门户任务列表里只有自己的任务",
                      task_id in {str(it.get("task_id")) for it in (own.get("items") or [])},
                      {"total": own.get("total")})
            usage = _get_json(tc, "/api/tenant/usage").get("data") or {}
            rep.check("门户按家数账在真库上聚得出来",
                      int(((usage.get("usage") or {}).get("tasks")) or 0) >= 1, usage)

        # 5. 门户改成「登录名 + 密码」（11-21）之后，这一面的身份来自会话而不是钥匙。
        #    这一段验的是接线：会话能不能被换算成「这一家」（换算不了客户登进来就是 403），
        #    以及钥匙与账号两套凭证是不是互不牵连。
        uname = f"verify.ops.{int(time.time()) % 100000}"
        upass = "portal-" + _sec.token_hex(6)
        cr = c.post("/api/admin/accounts", headers=auth, json={
            "username": uname, "password": upass, "role": "tenant", "tenant_id": tid,
            "display_name": "探针：门户登录用"})
        cb = cr.json() if "json" in (cr.headers.get("content-type") or "") else {}
        acct_id = str(((cb.get("data") or {}).get("account_id")) or "")
        if not rep.check("给这家开一个门户登录名 200",
                         cb.get("ok") is True and acct_id, f"{cr.status_code} {str(cb)[:160]}"):
            return
        # 一台「浏览器」：只靠 cookie，不带任何 X-API-Key
        pc = httpx.Client(base_url=_BASE, timeout=30)
        try:
            lr = pc.post("/api/admin/login", json={"username": uname, "passcode": upass})
            lb = _json_body(lr)
            rep.check("门户用登录名 + 密码登进来（角色是 tenant、带着这一家）",
                      lb.get("ok") is True and (lb.get("data") or {}).get("role") == "tenant"
                      and (lb.get("data") or {}).get("tenant_id") == tid,
                      f"{lr.status_code} {str(lb)[:160]}")
            pme = _json_body(pc.get("/api/tenant/me"))
            rep.check("只带 cookie 读门户 me 200 且是这一家（会话→tenant 那步推导接上了）",
                      pme.get("ok") is True
                      and (pme.get("data") or {}).get("tenant_id") == tid,
                      f"{str(pme)[:160]}")
            rep.check("门户回参里带着是哪个登录名登的（页头顶上那句话的出处）",
                      (pme.get("data") or {}).get("login_name") == uname,
                      (pme.get("data") or {}).get("login_name"))
            ptasks = _json_body(pc.get("/api/tenant/tasks", params={"limit": 20}))
            rep.check("门户任务列表按会话钉这一家（只看到自己的）",
                      ptasks.get("ok") is True
                      and (not task_id or task_id in {str(it.get("task_id"))
                                                      for it in ((ptasks.get("data") or {})
                                                                  .get("items") or [])}),
                      str(ptasks)[:160])
            rep.check("门户那个会话调后台控制台 403（登录不等于拿到控制台）",
                      pc.get("/api/admin/settings").status_code == 403)
            rep.check("账号密码登进来不泄露钥匙明文，也不反过来给钥匙权限",
                      key not in pc.get("/api/tenant/me").text)
            # 停掉这一个登录名：他自己登不进来，这一家的机器钥匙照旧能用
            sr = c.patch(f"/api/admin/accounts/{acct_id}", headers=auth,
                         json={"enabled": False})
            rep.check("停用这一个登录名 200", _json_body(sr).get("ok") is True,
                      sr.text[:140])
            rep.check("停用后这个登录名登不进来",
                      httpx.post(f"{_BASE}/api/admin/login",
                                 json={"username": uname, "passcode": upass}).status_code == 401)
            rep.check("停用一个人不影响这一家的机器钥匙",
                      tc.get("/api/tenant/me").status_code == 200,
                      tc.get("/api/tenant/me").status_code)
        finally:
            # 探针账号自己收掉：按时间戳起名，不收就会每家一轮留一个停用账号在清单上。
            # 先删账号再看会话 —— 删账号那一步本身就该把那个人的登录撤销。
            xr = c.delete(f"/api/admin/accounts/{acct_id}", headers=auth)
            after = pc.get("/api/tenant/me").status_code
            rep.check("收尾：探针登录名已删除，他手里那次登录同时作废",
                      _json_body(xr).get("ok") is True and after == 401,
                      f"删除：{_json_body(xr).get('error') or 'ok'}；门户读回 {after}")
            pc.close()
    finally:
        # 收尾停用（不删行：删了这条任务的归属就查不到名字）。顺带验停用后钥匙立刻认不出。
        dr = c.patch(f"/api/admin/tenants/{tid}", headers=auth, json={"status": "disabled"})
        rep.check("收尾：探针租户停用", dr.json().get("ok") is True, dr.text[:140])
        # 同进程写库会 invalidate，立刻生效；跨进程最迟一个缓存 TTL，所以给几次重试
        dead = False
        for _ in range(6):
            dead = tc.get("/api/tenant/me").status_code == 401
            if dead:
                break
            time.sleep(1.5)
        rep.check("收尾：停用后这把钥匙认不出 401", dead,
                  "钥匙还能用（缓存没过期？）" if not dead else "")
        if task_id:
            rep.note("探针任务", f"{task_id}（挂起在人工确认，passenger_flow 一步模型都不调）")
        tc.close()



#: 探针在模型清单上占的那一行。跑完真删（和租户不同：清单不是账本，历史任务存的是
#: 模型名那个字符串，删登记行不会让老任务查不到自己用的是哪个模型）。
PROBE_MODEL_NAME = "verify-probe-model"


def _models_live(rep: Report, c, auth: dict, token: str) -> None:
    """模型清单那一段：``flow_models`` 这张新表在**真 MySQL** 上落没落、CRUD 走不走得通。

    第 1 层 ``tests.models_test`` / ``tests.model_api_test`` 在隔离 SQLite 上验形状，以及
    「改完能力声明本进程当场生效」；这一处只补 SQLite 给不了的三件事：

    1. 表是 ``create_all`` 建的，重启才落。表不在时整屏 500，日志里只有一行
       OperationalError，看着像服务坏了 —— 所以「这一屏读得到」本身就是建表成功的判据。
    2. ``references_all()`` 扫的是真库里的节点覆盖行和真设置行，不是测试摆的假数据。
    3. 设置接口那份 ``is_model`` 标注在真清单上仍然只标文本/视觉那四项。

    全程只动探针自己那一行，收尾真删；不碰任何档位，也不往清单里写种子。
    """
    from common import llm_client

    d = _get_json(c, "/api/admin/models").get("data") or {}
    if not rep.check("GET /api/admin/models 200（flow_models 在真库上建起来了）",
                     {"items", "total", "registered", "unregistered"} <= set(d),
                     str(d)[:160] or "回包是空的：服务还没重启到这一版？"):
        return
    items = d.get("items") or []
    rep.check("登记数 + 在用未登记数 = 行数",
              int(d["registered"]) + int(d["unregistered"]) == len(items) == int(d["total"]),
              {k: d[k] for k in ("total", "registered", "unregistered")})
    rep.note("模型清单起始状态", f"登记 {d['registered']} · 在用未登记 {d['unregistered']}")
    # 代码兜底那一层不来自任何表：扫不到它就说明 references_all 的第四层断了
    fb = next((r for r in items if r.get("name") == llm_client.FALLBACK_MODEL), None)
    rep.check("代码兜底那一档被扫成引用（没登记也看得见）",
              fb is not None and bool(fb.get("refs")),
              f"{llm_client.FALLBACK_MODEL} 不在清单里" if fb is None else str(fb.get("refs"))[:160])

    rows = (_get_json(c, "/api/flow/config/models").get("data") or {}).get("items") or []
    want = {"name", "label", "purpose", "thinking", "status", "registered",
            "purpose_label", "thinking_label"}
    rep.check("GET /api/flow/config/models 只给下拉要的八个字段（不带 refs）",
              bool(rows) and all(set(r) == want for r in rows),
              sorted(set(rows[0]) ^ want) if rows else "回包是空的")

    by = {it["key"]: it for it in
          ((_get_json(c, "/api/admin/settings").get("data") or {}).get("items") or [])}
    llm_keys = ("DASHSCOPE_MODEL", "DASHSCOPE_VL_MODEL", "PROMPT_PARSE_MODEL", "TAG_LLM_MODEL")
    rep.check("四个文本/视觉模型项标着 is_model，ASR 那两档不标（它打另一个端点）",
              all(by.get(k, {}).get("is_model") is True for k in llm_keys)
              and by.get("ASR_MODEL", {}).get("is_model") is False
              and by.get("ASR_PARAFORMER_MODEL", {}).get("is_model") is False,
              {k: by.get(k, {}).get("is_model") for k in (*llm_keys, "ASR_MODEL")})

    if not token:
        rep.skip("登记 → 改能力声明 → 停用 → 真删",
                 "要登录 token；同一条链在第 1 层 tests.model_api_test 对着隔离库全跑过")
        return

    base_registered = int(d["registered"])
    name = PROBE_MODEL_NAME
    created = False
    # 上一轮要是崩在半路，这一行可能还在：先清掉再开始，判据才不受上一轮影响
    c.delete(f"/api/admin/models/{name}", headers=auth, params={"force": "true"})
    try:
        r = c.post("/api/admin/models", headers=auth,
                   json={"name": name, "label": "探针自测", "purpose": "text",
                         "thinking": "auto", "note": "verify_flow 每轮跑完真删"})
        body = _json_body(r)
        row = body.get("data") or {}
        created = body.get("ok") is True
        if not rep.check("登记一行 200、registered=true、没人引用它",
                         created and row.get("registered") is True and not row.get("refs"),
                         f"{r.status_code} {str(body)[:160]}"):
            return
        r = c.patch(f"/api/admin/models/{name}", headers=auth,
                    json={"thinking": "off", "label": "探针自测（改过）"})
        row = _json_body(r).get("data") or {}
        rep.check("改中文名与思考能力声明 200，回包就是新值",
                  row.get("thinking") == "off" and row.get("label") == "探针自测（改过）"
                  and row.get("thinking_label") == "不认这个参数", str(row)[:180])
        r = c.patch(f"/api/admin/models/{name}", headers=auth, json={"status": "disabled"})
        row = _json_body(r).get("data") or {}
        rep.check("停用 200，能力声明照旧给（停用只挪出推荐位，不是闸门）",
                  row.get("status") == "disabled" and row.get("thinking") == "off",
                  str(row)[:180])
        r = c.patch(f"/api/admin/models/{name}", headers=auth, json={})
        rep.check("空 PATCH 被拒并说清要改哪一格",
                  _json_body(r).get("ok") is False and bool(_json_body(r).get("error")),
                  r.text[:140])
    finally:
        if created:
            r = c.delete(f"/api/admin/models/{name}", headers=auth)
            rep.check("收尾：没人引用的行不带 force 就删得掉",
                      _json_body(r).get("ok") is True, r.text[:140])
        after = _get_json(c, "/api/admin/models").get("data") or {}
        rep.check("收尾：登记数回到起始值",
                  int(after.get("registered") if after.get("registered") is not None else -1)
                  == base_registered, after.get("registered"))


def _code_stamp(rep: Report, c) -> None:
    """活服务加载的是不是仓库这一版 —— 在跑任何真判定之前先把这件事说清。

    入口在 Windows 上不开 reload（开了会退化成分发不了子进程的 event loop），所以改了
    ``.py`` 不重启，服务里就还是旧那一版。以前这件事只有等某个接口 404 才暴露，而那条红
    看着像代码坏了。现在两边各算一次内容指纹直接比，旧的话当场说「跑 scripts/restart.ps1」，
    并点名旧在哪一块。
    """
    try:
        from common import code_stamp
    except Exception as e:  # 探针自己的环境缺模块：说清就好，别冒充被测代码坏了
        rep.skip("服务代码指纹与仓库一致", f"本地导入 code_stamp 失败：{type(e).__name__}")
        return
    health = _get_json(c, "/api/admin/health").get("data") or {}
    served = health.get("code") or {}
    local = code_stamp.compute()
    rep.note("仓库代码指纹", f"{local['stamp']} / {local['files']} 个文件")
    if not served.get("stamp"):
        # 老进程的回包里根本没有 code 这一项：那是「不知道」，不是「一致」。
        rep.warn("服务代码指纹与仓库一致",
                 f"活服务的 health 没回代码指纹（仓库这一版是 {local['stamp']}）—— "
                 "进程比这行代码还旧，跑 scripts/restart.ps1 后重跑本层")
        return
    rep.note("服务代码指纹", f"{served['stamp']} / 起于 {served.get('loaded_at')}")
    if served["stamp"] == local["stamp"]:
        rep.check("服务里跑的就是仓库这一版", True)
        return
    stale = [k for k, v in (local.get("parts") or {}).items()
             if (served.get("parts") or {}).get(k) != v]
    rep.warn("服务里跑的就是仓库这一版",
             f"仓库 {local['stamp']} ≠ 服务 {served['stamp']}（该进程起于 "
             f"{served.get('loaded_at')}），旧在 {'、'.join(stale) or '未定位'} —— "
             "跑 scripts/restart.ps1 后重跑本层；本轮这些判定验的是旧那一版")


def _setting_item(c, key: str) -> dict:
    """从列表接口挑一项，省掉各处重复解析。"""
    for it in (_get_json(c, "/api/admin/settings").get("data") or {}).get("items") or []:
        if it.get("key") == key:
            return it
    return {}


# ---------------------------------------------------------------------------
# 第 4 层：写放大与响应体积（真实 MySQL）
# ---------------------------------------------------------------------------
SUBJECTS = ["客厅里", "卧室里", "厨房里", "门口", "阳台上", "走廊尽头", "院子里"]
ACTIONS = ["有人站在沙发旁边", "有人在走动", "一个小孩坐在地上", "有人弯腰捡东西",
           "有人背对着镜头", "两只狗在跑", "桌上的杯子倒了", "灯还亮着"]
MODALS = ["看起来是白天", "画面有些模糊", "角度被窗帘挡住一半", "看不清脸",
          "声音很嘈杂", "像是刚睡醒", "持续时间很短"]
STEPS_N = 150_000


def _big_text(seed: int, target: int = STEPS_N) -> str:
    """随机拼接中文短句：避免「同一句话重复几千遍」把 gzip 便宜占尽。"""
    import random

    rnd = random.Random(seed)
    out, n = [], 0
    while n < target:
        s = f"{rnd.choice(SUBJECTS)}{rnd.choice(ACTIONS)}，{rnd.choice(MODALS)}。"
        out.append(s)
        n += len(s.encode("utf-8"))
    return "".join(out)


class _SqlAccounting:
    """SQL 层记账：每条语句的类型 / 目标表 / 绑定参数字节 / 耗时。"""

    def __init__(self):
        self.section = "warmup"
        self.rows = []

    @staticmethod
    def _pbytes(p):
        if isinstance(p, str):
            return len(p.encode("utf-8"))
        if isinstance(p, (bytes, bytearray)):
            return len(p)
        if isinstance(p, dict):
            return sum(_SqlAccounting._pbytes(v) for v in p.values())
        if isinstance(p, (list, tuple)):
            return sum(_SqlAccounting._pbytes(v) for v in p)
        return 0

    @staticmethod
    def _table(stmt: str) -> str:
        m = re.search(
            r"(?:INSERT\s+INTO|REPLACE\s+INTO|UPDATE|DELETE\s+FROM|FROM)\s+`?([a-z_][a-z0-9_]*)`?",
            stmt, re.I)
        return m.group(1) if m else "?"

    @staticmethod
    def _kind(stmt: str) -> str:
        s = stmt.strip().upper()
        for k in ("INSERT", "REPLACE", "UPDATE", "DELETE", "SELECT", "CREATE", "DROP"):
            if s.startswith(k):
                return k
        return "OTHER"

    def before(self, conn, cursor, statement, parameters, context, executemany):
        conn.info["_t0"] = time.perf_counter()

    def after(self, conn, cursor, statement, parameters, context, executemany):
        self.rows.append({
            "section": self.section, "kind": self._kind(statement),
            "table": self._table(statement),
            "sql": " ".join(statement.split())[:150],
            "bytes": self._pbytes(parameters),
            "ms": (time.perf_counter() - conn.info.get("_t0", time.perf_counter())) * 1000,
        })

    WRITE = ("INSERT", "REPLACE", "UPDATE", "DELETE")

    def sent(self, label: str) -> int:
        return sum(r["bytes"] for r in self.rows
                   if r["section"] == label and r["kind"] in self.WRITE)

    def n_write(self, label: str) -> int:
        return sum(1 for r in self.rows
                   if r["section"] == label and r["kind"] in self.WRITE)

    def report(self, label: str):
        rows = [r for r in self.rows if r["section"] == label]
        by_table = {}
        for r in rows:
            if r["kind"] in ("INSERT", "REPLACE", "UPDATE"):
                a = by_table.setdefault((r["kind"], r["table"]), [0, 0, 0.0])
                a[0] += 1
                a[1] += r["bytes"]
                a[2] += r["ms"]
        print(f"\n  ### {label}")
        print(f"    写语句 {self.n_write(label)} 条 / 发到 DB 的写数据 {self.sent(label)/1e6:.2f} MB")
        for (k, t), (n, b, ms) in sorted(by_table.items(), key=lambda x: -x[1][1]):
            print(f"    {k:<7} {t:<22} {n:>4} 次  {b/1e6:>7.2f} MB"
                  f"  均 {b/max(n,1)/1e3:>8.1f} KB  耗时 {ms:>7.0f} ms")


def _make_flow(Flow, StepResult, step):
    """9 步、每步约 150 KB 正文，模拟转写 / 大模型输出这类。"""
    bodies = [_big_text(1000 + i) for i in range(9)]
    f = Flow("压测大正文")
    prev = None
    for i in range(9):
        def build(idx: int):
            async def s(ctx: dict):
                return StepResult.success({"text": bodies[idx], "seq": idx},
                                          valuetype="json")
            s.__name__ = f"amp_step_{idx}"       # step() 在装饰时读 __name__
            return step(desc=f"第{idx + 1}步转写",
                        requires=[prev] if prev else [])(s)

        f = f.add(build(i))
        prev = f"amp_step_{i}"
    return f, bodies


def _port_open(host: str, port: int) -> bool:
    with socket.socket() as sk:
        sk.settimeout(0.4)
        return sk.connect_ex((host, port)) == 0


async def _layer_size(rep: Report, force: bool, explicit: bool) -> bool:
    from sqlalchemy import event

    from common import runtime, task_db, task_repo
    from flows import FLOW_REGISTRY, Flow, StepResult, step

    print("\n=== 第 4 层 · 写放大与响应体积（真实 MySQL，测完自清理）===")
    await task_db.init_db()
    url = task_db.db_url()
    rep.note("DB", task_db._masked_url(url))
    if not url.startswith("mysql"):
        rep.skip("size 层", f"当前是 {url.split(':')[0]}，legacy 复刻用了 "
                            f"NOW()/LONGTEXT，必须在真实 MySQL 上量")
        await task_db.dispose_db()
        return True
    if _port_open("127.0.0.1", 8000) and not force:
        await task_db.dispose_db()
        why = (":8000 上还有服务在跑，它的 worker 会抢走 amp_big 租约并因「流程未注册」"
               "把任务写坏 —— 先停服务，或确要并行加 --force")
        if explicit:
            # 单独要跑 size：把它当失败，逼人去处理
            rep.check("开发库可独占", False, why)
        else:
            # --layer all：只是跳过，别把整体判红
            rep.skip("size 层需要独占开发库", why)
        return True

    acct = _SqlAccounting()
    eng = task_db._engine
    event.listen(eng.sync_engine, "before_cursor_execute", acct.before)
    event.listen(eng.sync_engine, "after_cursor_execute", acct.after)

    FLOW_REGISTRY["amp_big"] = {"key": "amp_big", "name": "压测", "description": "",
                                "input": "text", "api": "",
                                "build": lambda: _make_flow(Flow, StepResult, step)[0]}
    tid = None
    try:
        await _purge_amp()
        acct.section = "new"
        tid = await _run_new(task_repo, task_db, runtime, acct, rep)
        if tid is None:
            return False
        stored = await _measure_storage(tid)
        reads = await _measure_reads(tid, rep)
        old = await _legacy_sizes(StepResult, acct)
        _summarize(rep, acct, old, stored, reads, tid)
    finally:
        if tid:
            await _cleanup(tid)
        await task_db.dispose_db()
    return not rep.fail


async def _purge_amp():
    """上一次中断留下的压测数据先清掉，免得污染统计。"""
    from sqlalchemy import text

    from common import task_db

    async with task_db.session() as s:
        ids = [r[0] for r in (await s.execute(text(
            "SELECT task_id FROM flow_tasks WHERE flow_type='amp_big'"))).all()]
        for t in ids:
            await s.execute(text("DELETE FROM flow_task_steps WHERE task_id=:t"), {"t": t})
            await s.execute(text("DELETE FROM flow_task_events WHERE task_id=:t"), {"t": t})
        await s.execute(text("DELETE FROM flow_tasks WHERE flow_type='amp_big'"))
        await s.commit()
    if ids:
        print(f"  [purge] 清掉上次遗留的 {len(ids)} 个压测任务")


async def _run_new(task_repo, task_db, runtime, acct, rep) -> str | None:
    """改造后的真实链路：worker + DbStore + 引擎。"""
    rt = await runtime.start_runtime()
    try:
        row, _ = await task_repo.submit("amp_big", input={"text": "x"},
                                       dedupe_key=f"amp-new-{int(time.time())}")
        tid = row.task_id
        t0, got = time.perf_counter(), None
        while time.perf_counter() - t0 < 240:
            got = await task_repo.get(tid)
            if got and got.status in task_db.TERMINAL:
                break
            await asyncio.sleep(0.3)
        wall = time.perf_counter() - t0
        acct.report("new")
        rep.check("压测任务跑到 succeeded（没被外部 worker 抢走租约）",
                  got is not None and got.status == task_db.SUCCEEDED,
                  f"status={getattr(got, 'status', None)}；:8000 的服务若在跑会抢租约")
        rep.note("墙钟", f"{wall:.1f}s")
        return tid if got and got.status == task_db.SUCCEEDED else None
    finally:
        await runtime.stop_runtime(drain_secs=5)


async def _measure_storage(tid) -> dict:
    from sqlalchemy import text

    from common import task_db

    async with task_db.session() as s:
        main = (await s.execute(text(
            "SELECT IFNULL(LENGTH(trace),0) tr, IFNULL(LENGTH(result),0) rs "
            "FROM flow_tasks WHERE task_id=:t"), {"t": tid})).mappings().first()
        st = (await s.execute(text(
            "SELECT COUNT(*) cnt, SUM(raw_bytes) n_raw, SUM(stored_bytes) n_stored, "
            "SUM(LENGTH(data)) n_blob, SUM(LENGTH(preview)) n_prev "
            "FROM flow_task_steps WHERE task_id=:t"),
            {"t": tid})).mappings().first()
    out = {k: int(v or 0) for k, v in dict(main or {}).items()}
    out.update({k: int(v or 0) for k, v in dict(st or {}).items()})
    print("\n  改造后落库（真实 MySQL 统计）")
    print(f"    flow_tasks: trace 列 {out['tr']} B, result 列 {out['rs']} B")
    print(f"    flow_task_steps: {out['cnt']} 行  原始 {out['n_raw']/1e6:.2f} MB → "
          f"入库 {out['n_stored']/1e6:.2f} MB (BLOB {out['n_blob']/1e6:.2f} MB) + "
          f"预览 {out['n_prev']/1024:.1f} KB  压缩比 {out['n_raw']/max(out['n_stored'],1):.1f}x")
    print("    （压缩比是合成语料的值，偏乐观；真实转写正文一般 3~4x）")
    return out


async def _measure_reads(tid, rep) -> dict:
    """读侧：详情 / 步骤列表 / 全文端点的响应体积 + SSE 单帧体积（进程内 ASGI）。"""
    import httpx

    os.environ["API_KEY"] = "size-layer-key"
    from fastapi import FastAPI

    from api import routers

    app = FastAPI()
    for r in routers:
        app.include_router(r)
    out = {}
    tr = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=tr, base_url="http://svc",
                                 headers={"X-API-Key": "size-layer-key"},
                                 timeout=60) as c:
        for path in (f"/api/ai/tasks/{tid}", f"/api/ai/tasks/{tid}/steps",
                     f"/api/ai/tasks/{tid}/steps/amp_step_0"):
            resp = await c.get(path)
            out[path] = len(resp.content)
            print(f"    GET {path:<46} {resp.status_code}  {len(resp.content)/1024:8.1f} KB")
        d = (await c.get(f"/api/ai/tasks/{tid}")).json()["data"]
        if not d["result"]:
            rep.check("详情 result 非空", False, "正文被外部 worker 抢跑写坏了，重测")
            return out
        rep.check("详情 result 非空（预览给得到）", True)
        copies = sum(1 for t in d["trace"] if t.get("data") is not None)
        print(f"    单步预览 "
              f"{len(json.dumps(list(d['result'].values())[0], ensure_ascii=False).encode())/1024:.1f} KB；"
              f"result 里出现 {len(d['result'])} 份、trace[].data 里又出现 {copies} 份")
        rep.check("trace[].data 重复份数 = 0（#14）", copies == _LIMITS["trace_data_copies"],
                  copies)
        frames, mx = 0, 0
        async with c.stream("GET", f"/api/ai/tasks/{tid}/stream") as resp:
            buf = ""
            async for chunk in resp.aiter_text():
                buf += chunk
                while "\n\n" in buf:
                    raw, buf = buf.split("\n\n", 1)
                    for ln in raw.split("\n"):
                        if ln.startswith("data: "):
                            frames += 1
                            mx = max(mx, len(ln.encode("utf-8")))
        print(f"    SSE 重放 {frames} 帧，最大单帧 {mx/1024:.1f} KB")
        out["sse_max_frame"] = mx
    return out


async def _legacy_sizes(StepResult, acct) -> dict:
    """改造前的写路径复刻：整份 payload 覆盖写 + 带 data 的 trace 覆盖写。"""
    from sqlalchemy import text

    from common import task_db

    acct.section = "legacy"
    async with task_db.session() as s:
        await s.execute(text(
            "CREATE TABLE IF NOT EXISTS tmp_amp_legacy ("
            "  task_id VARCHAR(32) PRIMARY KEY,"
            "  payload LONGTEXT, trace LONGTEXT, updated_at DATETIME)"))
        await s.commit()
    tid = "legacy-amp-0001"
    async with task_db.session() as s:
        await s.execute(text("INSERT INTO tmp_amp_legacy VALUES (:t,'{}','[]',NOW())"),
                        {"t": tid})
        await s.commit()
    payload, trace = {}, []
    t0 = time.perf_counter()
    for i, body in enumerate([_big_text(1000 + i) for i in range(9)]):
        sr = StepResult.success({"text": body, "seq": i}, valuetype="json").to_dict()
        payload[f"amp_step_{i}"] = sr
        trace.append({"step": f"amp_step_{i}", "status": "done", "valuetype": "json",
                      "duration_ms": 12, "data": sr["data"]})   # 旧 trace 项带 data
        async with task_db.session() as s:      # 旧 DbStore.put：整份 payload 覆盖写
            await s.execute(text("UPDATE tmp_amp_legacy SET payload=:p, updated_at=NOW() "
                                 "WHERE task_id=:t"),
                            {"p": json.dumps(payload, ensure_ascii=False), "t": tid})
            await s.commit()
        async with task_db.session() as s:      # 旧进度刷盘：整份 trace 覆盖写
            await s.execute(text("UPDATE tmp_amp_legacy SET trace=:x, updated_at=NOW() "
                                 "WHERE task_id=:t"),
                            {"x": json.dumps(trace, ensure_ascii=False), "t": tid})
            await s.commit()
    print(f"\n  改造前复刻：9 步覆盖写耗时 {time.perf_counter() - t0:.1f}s")
    acct.report("legacy")
    async with task_db.session() as s:
        row = (await s.execute(text(
            "SELECT LENGTH(payload) p, LENGTH(trace) x FROM tmp_amp_legacy "
            "WHERE task_id=:t"), {"t": tid})).mappings().first()
        await s.execute(text("DROP TABLE tmp_amp_legacy"))
        await s.commit()
    out = {k: int(row[k] or 0) for k in ("p", "x")}
    out["detail"] = len(json.dumps(payload, ensure_ascii=False).encode())
    print(f"    最后一行 flow_tasks 形态：payload {out['p']/1e6:.2f} MB + "
          f"trace {out['x']/1e6:.2f} MB = {(out['p']+out['x'])/1e6:.2f} MB")
    print(f"    改造前详情响应（整份 payload 快照）≈ {out['detail']/1e6:.2f} MB")
    return out


def _summarize(rep: Report, acct, old, stored, reads, tid):
    sent_new, sent_old = acct.sent("new"), acct.sent("legacy")
    n_new, n_old = acct.n_write("new"), acct.n_write("legacy")
    detail = reads.get(f"/api/ai/tasks/{tid}", 0)
    main_row = stored.get("tr", 0) + stored.get("rs", 0)
    print("\n  =========== 汇总（单任务，9 步 × ~150KB）===========")
    print(f"    发到 DB 的写数据：改造前 {sent_old/1e6:.2f} MB → 改造后 "
          f"{sent_new/1e6:.2f} MB ({sent_old/max(sent_new,1):.1f}x)")
    print(f"    写语句条数：改造前 {n_old} → 改造后 {n_new}（整份 JSON 覆盖写 {n_old} → 0）")
    print(f"    主表 trace+result 行：改造前 {(old['p']+old['x'])/1e6:.2f} MB → "
          f"改造后 {main_row/1024:.1f} KB")
    print(f"    详情响应：改造前 {old['detail']/1e6:.2f} MB → 改造后 {detail/1024:.1f} KB")
    print(f"    SSE 最大帧：改造后 {reads.get('sse_max_frame', 0)/1024:.1f} KB")
    rep.check("写数据降到改造前的 1/20 以下", sent_new * 20 < sent_old,
              f"{sent_old/max(sent_new,1):.1f}x")
    rep.check(f"详情响应 < {_LIMITS['detail_bytes']/1000:.0f} KB",
              detail < _LIMITS["detail_bytes"], f"{detail/1024:.1f} KB")
    rep.check(f"主表行 < {_LIMITS['main_row_bytes']/1000:.0f} KB",
              main_row < _LIMITS["main_row_bytes"], f"{main_row/1024:.1f} KB")
    rep.check("步骤表行数 = 步骤数", stored.get("cnt") == 9, stored.get("cnt"))


async def _cleanup(tid):
    from sqlalchemy import text

    from common import task_db

    async with task_db.session() as s:
        for sql in ("DELETE FROM flow_task_steps WHERE task_id=:t",
                    "DELETE FROM flow_task_events WHERE task_id=:t",
                    "DELETE FROM flow_tasks WHERE task_id=:t"):
            await s.execute(text(sql), {"t": tid})
        await s.execute(text("DELETE FROM flow_tasks WHERE flow_type='amp_big'"))
        await s.commit()
    left = []
    async with task_db.session() as s:
        for t in ("flow_tasks", "flow_task_events", "flow_task_steps", "tmp_amp_legacy"):
            try:
                left.append((t, (await s.execute(text(f"SELECT COUNT(*) FROM {t}"))).scalar()))
            except Exception:
                left.append((t, "无此表"))
    print(f"\n  清理后剩余行数: {left}")


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
def _clean_no_proxy() -> None:
    """摘掉 NO_PROXY 里带方括号的项 —— httpx 0.28.1 解析不了它们。

    它构造 client 时把清单里每一项都当 URL 解析，``[::1]`` 被切成 host=空、port=``:1]``，
    当场抛 InvalidURL，探针连第一个请求都发不出去。裸写 ``::1`` 是好的，所以只摘方括号那
    几项，localhost / 网段原样留着。restart.ps1 给服务进程做的是同一件事；探针自己也是一个
    httpx 入口，从 agent 的 shell 起时沾到的是同一份脏环境（IDE 注进它自己环境的，用户级
    和机器级都没有），所以这里也得做一次，不能指望调用方先手工 export 一遍。
    """
    for var in ("NO_PROXY", "no_proxy"):
        raw = os.environ.get(var) or ""
        if not raw:
            continue
        parts = raw.split(",")
        kept = [p for p in parts if p.strip() and not re.search(r"[\[\]]", p)]
        if len(kept) < len(parts):
            os.environ[var] = ",".join(kept)
            print(f"[env] {var} 里的方括号项（httpx 解析不了）已摘掉：{raw} -> {os.environ[var]}")


def main() -> int:
    _clean_no_proxy()
    venv = _venv_python()
    if venv and Path(sys.executable).resolve() != venv and not os.environ.get("VERIFY_FLOW_VENV"):
        os.environ["VERIFY_FLOW_VENV"] = "1"
        print(f"[env] 改用项目解释器重跑：{venv}")
        return subprocess.run(
            [str(venv), str(Path(__file__).resolve()), *sys.argv[1:]], env=os.environ
        ).returncode

    p = argparse.ArgumentParser(description="流程改造 + 后台应用四层验证")
    p.add_argument("--layer", default="contract",
                   choices=["contract", "e2e", "admin", "size", "all"])
    p.add_argument("--force", action="store_true",
                   help="size 层允许与运行中的服务并存（租约可能被抢，结果不可信时用）")
    a = p.parse_args()

    if str(_APP) not in sys.path:
        sys.path.insert(0, str(_APP))
    os.environ.setdefault("FLOW_WORKER_CONCURRENCY", "1")
    os.environ.setdefault("FLOW_PROGRESS_FLUSH", "0.05")

    layers = (["contract", "e2e", "admin", "size"] if a.layer == "all" else [a.layer])
    results = {}
    for layer in layers:
        rep = Report(layer)
        ran = True
        try:
            if layer == "contract":
                ran = layer_contract(rep)
            elif layer == "e2e":
                ran = layer_e2e(rep)
            elif layer == "admin":
                ran = layer_admin(rep)
            else:
                ran = asyncio.run(_layer_size(rep, a.force, a.layer == "size"))
        except Exception as e:  # 探针本身挂了要说清楚，别让人以为是被测代码有问题
            print(f"\n[{layer}] 探针异常: {type(e).__name__}: {e}")
            import traceback

            traceback.print_exc()
            ran = False
        results[layer] = ran and rep.done()
    print("\n" + "=" * 56)
    for k, v in results.items():
        print(f"  {k:<10} {'绿 ✔' if v else '红 ✘'}")
    return 0 if all(results.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
