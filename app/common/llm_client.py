"""Shared DashScope (Tongyi Qianwen) chat helpers for the whole app layer.

- chat_completion: 单次调用
- chat_with_retry: 带重试 / 格式校验 / 结果检查（流程编排用）
- model_json: 单次调用 + 解析成 JSON 对象，没拿到只报原因不抛错（不是标签形状的流程用）

为什么在 ``common`` 而不是 ``api``：路由（api/*）、流程（flows/*）、业务核心
（common/alarm_core）都要用它。放在 ``api`` 包里会让 ``api/__init__`` 的自动发现
和 ``flows/__init__`` 的自动发现互相 import 成环（flows → steps → common.alarm_core
→ api 包 → api/__init__ → api.flow → flows，半初始化）。这里只是基础设施，不属于路由。
"""
import asyncio
import contextvars
import gzip
import json
import os
import re
import time
from typing import Any, Callable, Optional

import httpx

from common import error_codes as ec
from common import models, settings

# 端点与模型名均来自环境变量，缺省为 DashScope 兼容模式 / qwen-max。
# 想换模型或切到自建/第三方 OpenAI 兼容网关，只改环境变量即可，无需改代码。
DASHSCOPE_BASE_URL = os.getenv(
    "DASHSCOPE_BASE_URL",
    "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
)

# 代码兜底那一层的两个名字。单列成常量是因为「谁正在用这个模型名」要把这一层也算进去
# （common/models.references_all）：删掉 qwen-max 的登记行，不带模型名的调用照样发它。
# 视觉这一档兜 qwen3.8-flash，选它的条件只有三条「在架 + 能吃图 + 最便宜」：上一代视觉
# 模型实测已经被网关回 404（下架），钉在那里等于三处配置全留空的环境跑不通报警链路。
# 它不代表「低档」—— 客户传 model_tier 时走的是设置中心那张三档对照表。
FALLBACK_MODEL = "qwen-max"
FALLBACK_VL_MODEL = "qwen3.8-flash"

# 传输层重试的退避基数（第 n 次重试等 n×基数，封顶 5 秒）。单列成常量是为了让单测能
# 把它设成 0，不然测一条「超时后原样重发」的用例要真等六秒。
_RETRY_BACKOFF = 2.0


def get_api_key() -> str | None:
    """模型侧那把钥匙：**设置中心（DB）> .env > 没配**。

    走设置中心是为了换钥匙不用再重启进程，和腾讯那两把凭证同一口径。取不到回
    ``None`` 而不是空串：调用方判的是 ``if not api_key``，两种写法今天等价，但
    ``None`` 说的是「没配」，空串容易被当成「配了一个空值」。
    """
    return settings.get_secret("DASHSCOPE_API_KEY") or None


def missing_key_msg() -> str:
    """没配上钥匙时怎么说：把「哪一层没配」写进句子。

    原来那一句只喊「启动服务前请 set/export 该环境变量」，可这一格从 11-16 起就能在设置
    中心里改，交付出去的部署更是按租户各存一把 —— 客户照那句话去翻自己的环境变量，永远
    找不到该改的地方。现在带租户上下文就说这一家那一格 + 平台那一格，不带就只说平台。
    """
    tid = settings.tenant_scope()
    if tid:
        return (f"模型钥匙没配上：租户 {tid} 自己的那一格是空的，平台级也没配。"
                "要么在这一家的「租户参数」里填一把，要么由平台在设置中心 / 环境变量里配 "
                "DASHSCOPE_API_KEY。")
    return ("模型钥匙没配上：设置中心里的 DASHSCOPE_API_KEY 是空的，启动环境变量也没配。"
            "在本机交付时通常在「设置中心」那一页填。")


def default_model() -> str:
    """不带模型名的文本调用用哪一档：**设置中心 > ``DASHSCOPE_MODEL`` > qwen-max**。

    走设置中心是为了换档不用再重启进程：这一档管着文本质检、工牌质检、打标与摘要
    这些**没有各自模型开关**的调用，以前只能改 ``.env`` 再重启，一次改动要等到下一
    次启动才认。``settings`` 自己就按 DB > env > 代码默认 排，所以这里只补最后那一层。

    每次调用都现读：进程缓存最迟 5 秒刷一次，页面上改完不必等重启。
    """
    return settings.get_str("DASHSCOPE_MODEL") or FALLBACK_MODEL


def default_vl_model() -> str:
    """视觉理解模型名：设置中心 > ``.env`` 的 DASHSCOPE_VL_MODEL > 代码兜底。

    这是**没带档位时**的那条底。报警链路带 model_tier 时先查设置中心的三档对照表
    （``common/node_runtime.tier_model``），这一档只在请求没点名时才吃到。
    """
    return settings.get_str("DASHSCOPE_VL_MODEL") or FALLBACK_VL_MODEL


# 认 ``enable_thinking`` 的模型族：qwen 后面跟 3~9 的数字代。为什么放宽到 4，见下面那个函数。
_THINKING_FAMILY = re.compile(r"^qwen[3-9]")


def accepts_thinking_switch(model: str) -> bool:
    """这个模型认不认 ``enable_thinking``：**清单声明 > 模型族判**。

    qwen 的数字代（qwen3.x / qwen4.x…）**默认开思考**，想让它是关的必须显式发
    ``enable_thinking=false``；上一代（qwen-max、qwen-plus、qwen-turbo）不认这个参数，
    实测硬塞给它会把单次调用拖到 210 秒、输出 8,192 个 token 还不合法 JSON。所以这个
    开关只能按模型族下发，不能全局设。

    族判只覆盖 qwen 这一家：登记一个别家的模型时，族判会把它判成「不认」，于是
    业务在页面上开了思考、程序静默不发这个参数。清单那一行把能力写成事实就不必猜；
    没登记（或登记成 auto）的名字仍走族判，与清单上线之前逐字节相同。

    族判在 11-16 从「只认 ``qwen3`` 开头」放宽成「``qwen`` 后面跟 3~9」，因为三档对照表
    把高档指到了 ``qwen4-max``：一个没登记过任何模型的新库（交付环境第一天就是这样）点
    high，「关思考」会**静默发不出去**，而它默认是开的（实测同一句先想 17 个 token）——
    回执上看不出区别，账上看得出来（同任务实测贵 3.5 倍、慢 7~11 倍）。数字排到 qwen10
    以后族判不再匹配，那时以清单登记为准，别改这条正则。
    """
    declared = models.thinking_of(model)
    if declared is not None:
        return declared
    return bool(_THINKING_FAMILY.match((model or "").lower()))


# 开思考时的超时下限。实测同一个 1.7 万字分组 prompt，qwen3.8-flash 关思考 12 秒、
# 开思考 92~137 秒：设置中心默认 120 秒根本兜不住，一开思考就整批超时重试，等于把
# 这次修掉的坑重新挖回来。所以只要这次真要思考，代码先把下限抬到 240 秒。
THINKING_TIMEOUT_FLOOR = 240.0


def _request_timeout(override: float | None = None,
                     thinking: bool | None = None) -> float:
    """这次调用等多久：显式传参 > 设置中心 > 120 秒；开了思考再兜一个下限。

    取值走设置中心的进程缓存（5 秒 TTL 内不查库），拿不到值也不炸——超时必须是个
    能读到的数，读不到就退回代码默认，不能让一次配置读取把请求带上挂。
    """
    secs = float(override) if override else 120.0
    if not override:
        try:
            from common import settings

            secs = float(settings.get_int("LLM_TIMEOUT_SECS"))
        except Exception:
            secs = 120.0
    if thinking:
        secs = max(secs, THINKING_TIMEOUT_FLOOR)
    return secs


def _delta(data: dict) -> dict:
    """这一次响应的增量账（只算数字；``model`` 以最后一次为准，见 :func:`merge_usage`）。

    单独一格是因为同一份账要同时写两处：调用方自备的那只桶（进步骤正文的 ``quality``）
    和任务级总账（进 ``flow_tasks`` 那几列）。判据写两遍迟早漂，所以这里只产一份。
    """
    out: dict[str, Any] = {}
    usage = data.get("usage") or {}
    for src, dst in (("prompt_tokens", "prompt"), ("completion_tokens", "completion"),
                     ("total_tokens", "total")):
        if isinstance(usage.get(src), (int, float)):
            out[dst] = int(usage[src])
    details = usage.get("prompt_tokens_details") or {}
    if isinstance(details.get("cached_tokens"), (int, float)):
        out["cached"] = int(details["cached_tokens"])
    out_details = usage.get("completion_tokens_details") or {}
    if isinstance(out_details.get("reasoning_tokens"), (int, float)):
        out["reasoning"] = int(out_details["reasoning_tokens"])
    if data.get("model"):
        # 服务端回的名字为准：别名（qwen-max 这种）展开成哪一代，账上要说实话
        out["model"] = data["model"]
    out["calls"] = 1
    return out


#: 任务级总账本：这一次执行（含并行子步、后台步骤）里所有真打上来的调用。
#: 由 worker 在跑流程前绑好（:func:`open_task_usage`），收尾时写进任务行。
_task_usage: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "llm_task_usage", default=None)


def open_task_usage() -> dict:
    """给当前执行开一本任务级总账，返回那只桶给调用方收尾时读。

    为什么用 ContextVar 而不是把这只桶一路传下去：调用点在几十处（流程步骤、提示词
    解析、区域识别的直连接口），传参要么改一遍签名，要么每处记得传 —— 漏一处就是漏记。
    ``asyncio.create_task`` 复制的是**同一个 dict 的引用**，所以并行子步和后台步骤写的
    是同一本；就地累加、绝不重新绑定，「一本账」全靠这一点。

    没绑过的地方（直连接口、单测、接口示例）读到 ``None``，:func:`add_usage` 那一头
    就跳过 —— 少记一处好过错记到别的任务头上。
    """
    bucket: dict[str, Any] = {}
    _task_usage.set(bucket)
    return bucket


def task_usage() -> dict | None:
    """当前这本任务总账；没绑过给 ``None``。"""
    return _task_usage.get()


def add_usage(bucket: dict | None, data: dict) -> None:
    """把一次响应的 token 账记进 bucket（就地累加），顺带记进任务级总账。

    为什么要有这个：整条链路的成本估算之前全靠「字数 × 系数」倒推，缓存到底命中没有
    只能信文档。OpenAI 兼容模式把真实数字放在 ``usage.prompt_tokens_details`` 里，
    取出来记进 ``quality`` 才知道「对话前置」那一刀是不是白改的。

    累加而不是覆盖：一次 ``chat_with_retry`` 可能真打了 2~3 遍，重试那几遍的钱
    也得算在这次调用头上，不然「重试很便宜」这个错觉会一直留在报表里。

    这是**全工程唯一的计费点**（两个调用点都在 ``resp.raise_for_status()`` 之后，
    所以打不通的那些遍记 0），任务级汇总只从这里读，别再第二处 ``+=``。
    """
    ambient = _task_usage.get()
    if bucket is None and ambient is None:
        return
    delta = _delta(data)
    if bucket is not None:
        merge_usage(bucket, delta)
    if ambient is not None:
        merge_usage(ambient, delta)


def merge_usage(dst: dict | None, src: dict | None) -> dict:
    """把另一个桶累加进来，返回 dst（一次节点里打了好几遍时的合账）。

    数字全相加，``model`` 以最后一次为准：一次调用真换了模型（定向重试那轮配了别的
    档）本来就该以实际出结果的那个为准，模型名混在一条记录里反而没法读。
    """
    out = dst if dst is not None else {}
    for k, v in (src or {}).items():
        if k == "model":
            if v:
                out["model"] = v
        elif isinstance(v, (int, float)):
            out[k] = out.get(k, 0) + int(v)
    return out


async def chat_completion(
    system: str,
    user: str,
    model: str | None = None,
    temperature: float = 0.3,
    timeout: float | None = None,
    enable_thinking: bool | None = None,
    usage_out: dict | None = None,
) -> str:
    """Call a DashScope chat model and return the assistant text.

    ``timeout`` 留空走设置中心的 ``LLM_TIMEOUT_SECS``（默认 120 秒）。以前这里是写死的
    60 秒，长 prompt / 思考模式的正常返回会被掐断成「调用失败」，然后按重试次数把整条
    prompt 重发几遍——钱花了，拿到的还是残缺结果。

    ``enable_thinking`` 只有在上层明确传 True/False、且这个模型认这个参数时才下发；
    不传 = 不碰这个键，保持老模型的行为。

    ``usage_out`` 传一个 dict 就往里累加这次的 token 账（见 :func:`add_usage`）。
    用出参而不是改返回类型：调用方一大半只吃正文，把返回换成元组会把它们全炸了。
    """
    api_key = get_api_key()
    if not api_key:
        raise RuntimeError(missing_key_msg())
    model = model or default_model()
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "temperature": temperature,
    }
    sent_thinking = (enable_thinking is not None and accepts_thinking_switch(model)
                     and bool(enable_thinking))
    if enable_thinking is not None and accepts_thinking_switch(model):
        payload["enable_thinking"] = bool(enable_thinking)
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept-Encoding": "identity",
    }
    _t0 = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=_request_timeout(timeout, sent_thinking)) as client:
            resp = await client.post(DASHSCOPE_BASE_URL, json=payload, headers=headers)
            resp.raise_for_status()
            data = _json_body(resp)
    finally:
        # 最底层这一道慢读数：上面那层（chat_with_retry）只管得到走它的路径，
        # 而配置链路是直接调这个函数的 —— 12-11 查「发一句等半分钟」时日志一条没落，
        # 就是因为记错了地方。输入字数一起报，好分清是话长还是网关掉
        _took = time.perf_counter() - _t0
        if _took > 12:
            print("[LLM] 慢调用 %.1fs model=%s 思考=%s 输入约%d字" % (
                _took, model, payload.get("enable_thinking", "未下发"),
                len(system) + len(user)))
    add_usage(usage_out, data)
    return data["choices"][0]["message"]["content"]


def _json_body(resp: httpx.Response) -> dict:
    """读响应体，兜住上游一种偶发形态：体是 gzip，头里却没写 Content-Encoding。

    11-20 本机实测：撞到这个形态时 ``resp.json()`` 直接报 UnicodeDecodeError，
    配置链路就把它当成「这句需求不支持」回了业务结论 —— 传输层少一个头，不该
    变成对用户的答案。请求侧同时带 ``Accept-Encoding: identity``，少撞几次。
    """
    try:
        return resp.json()
    except UnicodeDecodeError:
        raw = resp.content
        if raw[:2] == bytes([31, 139]):   # gzip 的两个魔数
            raw = gzip.decompress(raw)
        return json.loads(raw.decode("utf-8"))


def _safe_json(text: str) -> Any:
    """解析模型返回的 JSON，兼容 ```json 代码块包裹。"""
    text = text.strip()
    if text.startswith("```"):
        parts = text.split("```", 2)
        if len(parts) >= 2:
            text = parts[1]
            if text.lstrip().startswith("json"):
                text = text.lstrip()[4:]
    return json.loads(text.strip())


def _describe_call_failure(exc: Exception, waited: float) -> str:
    """把一次没成功的调用说成人话。

    httpx 那几个超时异常的 ``str()`` 是空的（``ReadTimeout('')``），以前拼出来的就是
    「调用失败: 」后面什么都没有，界面上只能写成「模型没答上」这种猜的话。异常类名 +
    实际等了多久，才分得清「等太久被掐」和「压根没连上」——前者要抬超时，后者要查网络。
    """
    detail = str(exc).strip() or type(exc).__name__
    return f"调用失败: {detail}（等了 {waited:.0f} 秒）"


#: 换一档再打有意义的网关状态：模型名不存在(404)、请求超时(408)、限流(429)、网关自己坏了
#: (5xx)。400/401/403 不在内 —— 入参写错、钥匙不对、没权限，换模型治不了。
_FALLBACK_STATUS = frozenset({404, 408, 429, 500, 502, 503, 504})


def worth_fallback(exc: Exception) -> bool:
    """这次调用失败，换备用档有没有意义。

    与 :func:`common.error_codes.classify_exc` 的分工：那边判「这是七类里的哪一类」给
    宏视兜底用，这边判「换一档能不能治」。图片下载不到会被那边归成 IMAGE_UNAVAILABLE，
    但网关回的是 4xx 且不在上面那张表里，所以这里天然不换档 —— 换模型认不出同一张图。
    """
    if isinstance(exc, httpx.TimeoutException):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in _FALLBACK_STATUS
    if isinstance(exc, httpx.RequestError):
        return True
    return False


#: 主档打不通之后先绕开它多久（``LLM_COOLDOWN_SECS``，0 = 不冷却、每条都照今天先试主档）。
COOLDOWN_DEFAULT_SECS = 60
#: 模型名 → 冷却到什么时候（单调时钟）。进程内状态，见 :func:`with_fallback` 的注释。
_cooling_until: dict[str, float] = {}


def cooldown_secs() -> int:
    """冷却窗口取设置中心那一格；读不到（老库还没这一列）就按默认，不能因此不绕主档。"""
    try:
        from common import settings

        return int(settings.get_int("LLM_COOLDOWN_SECS"))
    except Exception:
        return COOLDOWN_DEFAULT_SECS


def cooling(model: str | None) -> bool:
    """这一档现在该不该绕开。到期顺手把键清掉，不让这张表只涨不落。"""
    if not model:
        return False
    win = cooldown_secs()
    if win <= 0:
        return False
    until = _cooling_until.get(model)
    if until is None:
        return False
    if time.monotonic() >= until:
        _cooling_until.pop(model, None)
        return False
    return True


def _mark_cooling(model: str | None) -> None:
    win = cooldown_secs()
    if model and win > 0:
        _cooling_until[model] = time.monotonic() + win


def reset_cooldowns() -> None:
    """清空冷却（测线与后台「换档状态」页用）。"""
    _cooling_until.clear()


async def with_fallback(call, *, model: str | None,
                        backup: str | None) -> tuple[Any, str | None]:
    """主档打不通就换备用档再打一次，返回 ``(结果, 实际出结果的档位)``。

    ``call`` 是接收 ``model`` 关键字的协程函数（调用点用 lambda 把其余参数固定住）。
    **不重试原档**：纪要技术接口段定的是「模型调用异常或限额时自动切换备用模型，不触发
    重试」，重打同一档只是把同一个故障再撞一遍。内容不合规也不在这里管 —— 那是调用方
    自己的回灌逻辑，跟换档是两件事。

    备用档留空、与主档同名、或失败不属于换档能治的（:func:`worth_fallback`），原样把
    异常抛出去，让上层按七类码归类。

    **主档那一次的原文不能被换档吞掉**（宏视 11-30 那条：出错报文要原样返回，他们拿
    ``request_id`` 去网关侧查这次调用）：备用档也打不通时，出去的是**主档那次的异常**，
    句尾补一句「备用档也没打通（哪个模型）」。以前这里把备用档的异常直接抛出去，主档那次
    的 HTTP 状态与 ``request_id`` 就此消失 —— 调用方看到的是另一个模型的错，查无可查。

    11-28 加了一层**冷却**：主档刚被打通过一次「换档能治」的失败，接下来一段时间直接走
    备用档，不再每一条都先去撞一次已知不通的门（识别链路一条报警 6~9 秒，撞一次主档要
    多等好几秒，而客户那份测试维度里写的正是「恢复后按策略切回、避免频繁切换」）。冷却
    是按模型名记的进程内分钟级调度信息，不写库：重启丢掉它无所谓，写进库反而让一次瞬时
    故障变成整集群的持久状态。到期后自动回到「先试主档」，主档还是不通就再冷却一轮。
    """
    if backup and backup != model and cooling(model):
        return await call(model=backup), backup
    primary_exc: Exception | None = None
    try:
        return await call(model=model), model
    except Exception as exc:
        if not backup or backup == model or not worth_fallback(exc):
            raise
        # ``except`` 块一结束 Python 就把 ``exc`` 这个局部名删掉（拿它会 UnboundLocalError），
        # 所以主档那个异常对象要在块内先存一份 —— 换档之后要抛的正是它，不是备用档那次的错。
        primary_exc = exc
        _mark_cooling(model)
    try:
        return await call(model=backup), backup
    except Exception as backup_exc:
        # 备用档也失败：出去的是**主档那次的异常**（它的状态码与 request_id 才是调用方要
        # 查的那个）。备用档那一句挂在异常上带下去，由 classify_exc 拼在号之前 —— 两个
        # 异常都不丢，主档的原文也不动。
        assert primary_exc is not None
        try:
            primary_exc._fallback_note = f"（备用档 {backup} 同样没打通：{type(backup_exc).__name__}）"
        except Exception:  # noqa: BLE001 - 挂不上也要把主档的错抛出去
            pass
        raise primary_exc from backup_exc


async def model_json(
    system: str, user: str, *, runtime: dict | None = None,
    temperature: float = 0.3, require: tuple[str, ...] = (),
) -> dict:
    """一次「送 prompt → 拿回一个 JSON 对象」，没拿到就如实说原因，不抛异常。

    这是标签骨架（``common.tag_pipeline``）四段里的后两段 —— 执行大模型、处理返回 JSON
    —— 单独拿出来给**不是标签形状**的流程用：文本质检、工牌质检抽的是一个临时对象
    （participants / topics / summary），没有维度清单也不做总结，套不进那套骨架，但
    「取档位 → 调 → 解析 → 形状不够就当没拿到 → 降级」这一段和骨架里那份是同一件事。
    此前这三处各抄一份（text_qc 两步、badge_qc 一步），已经漂过一次：一份记得查
    ``sensitive`` 在不在，另一份连 JSON 不合法都当成成功。

    ``runtime`` 是 ``node_runtime.llm_args`` 的结果，原样 splat 进 ``chat_completion`` ——
    档位怎么算出来不归这里管。``require`` 列必须出现的 key，缺了就 ``ok=False``，
    调用方决定降级还是让引擎按 ``max_attempts`` 重跑。

    没配 ``DASHSCOPE_API_KEY`` 走的是同一条 ``ok=False`` 分支（``chat_completion`` 自己
    报），所以调用方不必再各写一次环境变量探测：那两句在两条流程里是逐字符重复的。
    返回 ``{"ok": bool, "data": 解析结果或 None, "error": str, "usage": dict}``。
    """
    usage: dict = {}
    started = time.monotonic()
    raw: str | None = None
    try:
        raw = await chat_completion(system, user, temperature=temperature,
                                    usage_out=usage, **(runtime or {}))
    except Exception as exc:
        return {"ok": False, "data": None, "usage": usage,
                "error": _describe_call_failure(exc, time.monotonic() - started)}
    try:
        data = _safe_json(raw)
    except Exception as exc:
        return {"ok": False, "data": None, "usage": usage,
                "error": f"回来的不是合法 JSON（{type(exc).__name__}）"}
    if not isinstance(data, dict):
        return {"ok": False, "data": None, "usage": usage,
                "error": f"回来的是 {type(data).__name__}，不是 JSON 对象"}
    missing = [k for k in require if k not in data]
    if missing:
        return {"ok": False, "data": data, "usage": usage,
                "error": f"回来的 JSON 里少了 {'、'.join(missing)}"}
    return {"ok": True, "data": data, "usage": usage, "error": ""}


async def chat_with_retry(
    system: str,
    user: str,
    *,
    model: str | None = None,
    temperature: float = 0.3,
    max_retries: int = 3,
    parse: Optional[Callable[[str], Any]] = None,
    validate: Optional[Callable[[Any], bool]] = None,
    retry_prompt: str = "请严格按照要求重新输出。",
    timeout: float | None = None,
    enable_thinking: bool | None = None,
    usage_out: dict | None = None,
) -> dict:
    """带重试 / 格式校验 / 结果检查的 LLM 调用。

    适用于「大模型只是流程中的一步」的场景：
    - 模型 API 报错（超时、限流、5xx）               -> 退避后用**原样的 prompt** 重试
    - parse(raw) 抛异常（格式不对，如不是合法 JSON）  -> 重试，并把错误回灌给模型
    - validate(parsed) 返回 False（结果不符合标准）   -> 重试

    两类重试刻意分开：传输层的失败跟模型答得好不好无关，把「调用失败: ReadTimeout」
    拼进 user 只会让 prompt 一轮比一轮长——多花的输入 token 全砸在错误文本上，还把
    公共前缀改掉（隐式缓存再也命中不了）。只有模型真答坏了才回灌错误。

    返回 {"ok": True, "result": ..., "attempts": n, "usage": {...}}
    或   {"ok": False, "error": ..., "attempts": max_retries, "usage": {...}}

    ``usage`` 是这几遍真花掉的 token（见 :func:`add_usage`）：重试的那几遍也在里面，
    所以「一次任务多少钱」拿它算比拿字数乘系数准。调用方不关心可以不看这个键。
    """
    last_error = None
    bucket = usage_out if usage_out is not None else {}
    for attempt in range(1, max_retries + 1):
        try:
            started = time.perf_counter()
            raw = await chat_completion(
                system, user, model=model, temperature=temperature,
                timeout=timeout, enable_thinking=enable_thinking,
                usage_out=bucket,
            )
            took = time.perf_counter() - started
            if took > 12:
                print("[LLM] 第%d次慢 %.1fs model=%s（这遍是成功的）" % (
                    attempt, took, model or "默认"))
        except Exception as exc:
            took = time.perf_counter() - started
            # 一行慢/失败分解：客户报「发一句等半分钟」时，靠这行分清是**第一遍掉住重试**
            # 还是模型真答得久（12-11 查 36 秒那一处加的，留着当常备读数）
            print("[LLM] 第%d次失败 %.1fs model=%s：%s" % (
                attempt, took, model or "默认", str(exc)[:90]))
            last_error = _describe_call_failure(exc, took)
            # 额度用尽：原样再打两遍还是这句，钱照烧、并发照占（判据只有一处，
            # 见 :func:`common.error_codes.is_out_of_quota`）。这一遍之外不再试。
            if ec.is_out_of_quota(str(exc)):
                break
            if attempt < max_retries:
                # 原样重发，不动 user；给瞬时故障留个间隔
                await asyncio.sleep(min(_RETRY_BACKOFF * attempt, 5.0))
            continue
        # 1) 格式解析（如要求 JSON）
        if parse is not None:
            try:
                parsed = parse(raw)
            except Exception as exc:
                last_error = f"格式解析失败: {exc}"
                user += (
                    f"\n\n{retry_prompt}（格式错误：{last_error}；"
                    f"上次原始输出：{raw}）"
                )
                continue
        else:
            parsed = raw
        # 2) 业务校验（结果是否符合标准）
        if validate is not None and not validate(parsed):
            last_error = "结果不符合标准"
            user += "\n\n[上次结果不符合要求，请重新生成]"
            continue
        return {"ok": True, "result": parsed, "attempts": attempt, "usage": bucket}
    return {"ok": False, "error": last_error, "attempts": max_retries, "usage": bucket}


async def vl_completion(
    system: str,
    user: str,
    image_url: str,
    model: str | None = None,
    temperature: float = 0.1,
    usage_out: dict | None = None,
    enable_thinking: bool | None = None,
) -> str:
    """调用 DashScope 视觉理解模型（图片 URL + 文本 → 文本）。

    与 chat_completion 同一兼容模式端点，区别只是消息里多带一张图；模型名一律来自档位
    解析（宏视带 model_tier 先查三档对照表，没带才吃「视觉理解模型」那一格）。

    ``usage_out`` 与其它调用点同义：报警抓图一次一张、PIA 扫描件一个附件三张，
    不记账就没人知道这些路各花在哪里。

    ``enable_thinking`` 与 :func:`chat_completion` 同规则：只有 ``accepts_thinking_switch``
    认的模型族才下发。上一代视觉模型塞进去会把调用拖长还回不合法的 JSON，
    现在这三档反过来默认开思考 —— 所以判据只能按模型名，不能全局发或不全局发。
    """
    api_key = get_api_key()
    if not api_key:
        raise RuntimeError(missing_key_msg())
    model = model or default_vl_model()
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": image_url}},
                    {"type": "text", "text": user},
                ],
            },
        ],
        "temperature": temperature,
    }
    if enable_thinking is not None and accepts_thinking_switch(model):
        payload["enable_thinking"] = bool(enable_thinking)
    sent_thinking = bool(payload.get("enable_thinking"))
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept-Encoding": "identity",
    }
    async with httpx.AsyncClient(timeout=_request_timeout(thinking=sent_thinking)) as client:
        resp = await client.post(DASHSCOPE_BASE_URL, json=payload, headers=headers)
        resp.raise_for_status()
        data = _json_body(resp)
    add_usage(usage_out, data)
    return data["choices"][0]["message"]["content"]
