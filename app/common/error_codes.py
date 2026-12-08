# -*- coding: utf-8 -*-
"""异常分类与错误码 —— 一条返回码表，成功和失败都在表里，三条出口同源。

§5.4.4.5 那七类逐条对应（序号就是文档里的列举顺序，「阿里需明确异常返回格式及错误码，
宏视根据异常状态进行后续业务兜底处理」是这一层存在的唯一理由）：

  1 模型调用失败             MODEL_CALL_FAILED   请求根本没发出去 / 连接被拒（非超时）
  2 模型响应超时             MODEL_TIMEOUT       连上了但等满超时也没回
  3 图片无法获取             IMAGE_UNAVAILABLE   网关下载不到那张报警抓图
  4 AI结果无法解析           AI_PARSE_FAILED     模型回的内容连 JSON 都不是
  5 必要字段缺失             FIELD_MISSING       约定的必要字段没有，或字段没写对（含超长）
  6 模型返回结果不符合标准   RESULT_INVALID      是 JSON、字段齐，但值不合约定
  7 第三方模型服务异常       PROVIDER_ERROR      网关自己返回异常状态（限流、模型名不存在、鉴权）

七类之外另有五行 + 一行成功，是历史任务里真出过、但 §5.4.4.5 没覆盖的返回（175 行实测
有 4 条失败摘不出码，其中 2 条是业务结论、2 条是取消）：

  8 需求超出当前能力边界   NOT_SUPPORTED  模型答完判不支持（徘徊这类连续行为）
  9 需求信息不足           NEED_MORE_INFO 追问一轮还是没落上任何事件
  10 任务已取消            CANCELED       有人取消，或租约过期被回收兜底落终态
  11 记录不存在            NOT_FOUND      按 event_id 查得太早，或那个键没推过
  12 频率超出本服务限额    RATE_LIMITED   这一家这一分钟用完额度，被我们自己挡在门外
  13 成功                  SUCCESS        ``ok=true``，全部返回都带这一格

为什么码和文案要分两半
--------------------
兜底要按**码**分支，不能靠读中文句子 —— 句子会为了让人看懂而改，改了就不敢再拿它做条件。
所以对外信封里 ``code`` 这一格恒在（成功是 ``SUCCESS``，见 :func:`ok_envelope`），
``error`` 只留可读原因。

为什么要个 ``split``
-------------------任务表里只有一个 ``error`` 字符串列，没有 code 列，所以**流程内部**沿用「``CODE: 原因``」
这个前缀写法（步骤失败、并行组汇聚、回调都靠这一个字符串传递）。到对外那一层再由
:func:`split` 把码摘出来放进制表字段。``split`` 只认下面这张表里的码，业务文案里恰好
出现大写字不会误判。
"""
from typing import Mapping

import httpx
import re
from urllib.parse import urlparse

from common import sanitize

MODEL_CALL_FAILED = "MODEL_CALL_FAILED"
MODEL_TIMEOUT = "MODEL_TIMEOUT"
IMAGE_UNAVAILABLE = "IMAGE_UNAVAILABLE"
AI_PARSE_FAILED = "AI_PARSE_FAILED"
FIELD_MISSING = "FIELD_MISSING"
RESULT_INVALID = "RESULT_INVALID"
PROVIDER_ERROR = "PROVIDER_ERROR"

#: 成功也有一格码。宏视要的是「每次返回都按 ``code`` 分支」，而不是成功时先判 ``ok``
#: 再去猜失败时有没有 ``code`` —— 少一种「这格这会儿到底在不在」的分支。
SUCCESS = "SUCCESS"

#: §5.4.4.5 之外、实测真出过的四类。它们不是「这次调用坏了」，所以不进兜底建议里的
#: 「重推」那栏；但它们是真实的返回，留着 ``null`` 就等于让接收方拿空值当分支条件。
#: 编号接着七类往后排，交付文档那张码表就是这一份顺序（``SUCCESS`` 排在最前面）。
#:
#:   8 需求超出能力边界    NOT_SUPPORTED  模型答完判不支持（徘徊、火焰这类连续行为）
#:   9 需求没听清          NEED_MORE_INFO 追问一轮之后仍然没落上任何事件
#:  10 这条任务被取消      CANCELED       看板/接口点了取消，或租约过期由回收兜底落终态
#:  11 查不到对应记录      NOT_FOUND      按 event_id 查得太早，或那个键根本没推过
NOT_SUPPORTED = "NOT_SUPPORTED"
NEED_MORE_INFO = "NEED_MORE_INFO"
CANCELED = "CANCELED"
NOT_FOUND = "NOT_FOUND"

#: 12-03 补的第 12 行：**本服务**自己把这条挡在门外（这家这一分钟已用完额度）。
#: 为什么不复用 ``PROVIDER_ERROR``：那一行说的是「第三方模型服务异常」，宏视按它做的兜底
#: 是「看网关状态、恢复后重推」，甚至可能顺带告警我们网关出问题了 —— 而这一条从头到尾
#: 没碰过模型、没烧钱，需要的动作只是「慢一点再推」。两条混在一格，排障方向就错了。
#: 挡在哪几条口、阈值怎么算，见 :mod:`api._rate`。
RATE_LIMITED = "RATE_LIMITED"

#: 码 → 文档里的异常名称。**顺序**即交付文档那张码表的顺序：先七类（宏视文档 §5.4.4.5
#: 的列举顺序），再上面那五行，最后成功。文档按这份生成，不要再抄一份清单出去。
CODES: Mapping[str, str] = {
    MODEL_CALL_FAILED: "模型调用失败",
    MODEL_TIMEOUT: "模型响应超时",
    IMAGE_UNAVAILABLE: "图片无法获取",
    AI_PARSE_FAILED: "AI结果无法解析",
    FIELD_MISSING: "必要字段缺失",
    RESULT_INVALID: "模型返回结果不符合标准",
    PROVIDER_ERROR: "第三方模型服务异常",
    NOT_SUPPORTED: "需求超出当前能力边界",
    NEED_MORE_INFO: "需求信息不足",
    CANCELED: "任务已取消",
    NOT_FOUND: "记录不存在",
    RATE_LIMITED: "调用频率超出本服务限额",
}

#: 宏视侧兜底建议：这条码该重推、降级还是直接放过。写死在这里是为了让「按码分支」这件事
#: 只有一处需要改；接口不返回这一列，避免把内部建议变成对外契约。
FALLBACK_HINT: Mapping[str, str] = {
    MODEL_CALL_FAILED: "可重推（同 event_id 幂等，不会多烧一次调用）",
    MODEL_TIMEOUT: "可重推，或按场景化保底降级",
    IMAGE_UNAVAILABLE: "先补图（换可下载的预签名 URL）再重推",
    AI_PARSE_FAILED: "已回灌重试过，仍失败按场景化保底降级",
    FIELD_MISSING: "不重推；改入参再推一次",
    RESULT_INVALID: "不重推；按场景化保底降级，并留样本给阿里侧调提示词",
    PROVIDER_ERROR: "看网关状态/配额，恢复后重推；原文里是欠费/额度用尽那种，重推也治不了，"
                    "先充值或提额（我方对这一类不会自动重投）",
    NOT_SUPPORTED: "不重推；给的那句提示（``reply`` 或 ``error``）含替代建议，直接显示给用户",
    NEED_MORE_INFO: "不重推；把 ``reply`` 那句问回用户，等他补一句",
    CANCELED: "不重推；这条是有人主动取消或超时回收，重推等于替用户改主意",
    NOT_FOUND: "不重推；这条来自查询口，说的是「这个 event_id 我们没跑过」，稍后再查一次即可，"
               "重推识别只是白烧一次调用费",
    RATE_LIMITED: "退避后再推（``data.retry_after`` 是还要等几秒）；这一条是本服务挡的，"
                  "没跑模型也没计费，与网关状态无关",
}

#: §5.4.4.5 原文那七类，按文档列举顺序。单列一份是因为交付文档要「七类」和「我方补的
#: 四类」分开写：宏视的兜底表是按七类评审的，新加的行要他们点头才能算数。
SYSTEM_CLASSES: tuple[str, ...] = (
    MODEL_CALL_FAILED, MODEL_TIMEOUT, IMAGE_UNAVAILABLE, AI_PARSE_FAILED,
    FIELD_MISSING, RESULT_INVALID, PROVIDER_ERROR,
)

#: 重投一次**可能**变好的那几类：抖动、超时、网关配额、下载不到图、模型这次答得不对。
#: 表里没有的（``FIELD_MISSING`` / ``RESULT_INVALID``，以及 ``NOT_SUPPORTED`` / ``NEED_MORE_INFO``
#: / ``CANCELED`` / ``NOT_FOUND`` 那四类业务结论）按「确定性失败」处理 —— 同一份输入再撞一遍
#: 还是同一句话，而每撞一遍模型都是真收费的。
#:
#: 为什么不写成「哪些码不重推」而要写成白名单：判据一旦是黑名单，新加的码默认就落进
#: 「值得重投」，而新码多半是些没琢磨过的业务结论，默认值应当反过来 —— 不确定就当
#: 别重投，最坏是少试一次，不是白烧三遍。判据只在这一格，:func:`is_transient` 与
#: 引擎的 ``retryable`` 都从这里读，别再第二处写 ``if code == ...``。
RETRY_MAY_HELP: frozenset[str] = frozenset({
    MODEL_CALL_FAILED, MODEL_TIMEOUT, IMAGE_UNAVAILABLE, AI_PARSE_FAILED, PROVIDER_ERROR,
    RATE_LIMITED,
})

#: 业务结论：执行跑完了、模型也答对了，只是这件事我方做不到 / 还没听清。
#: 判据只在这一格（与 :data:`RETRY_MAY_HELP` 同一处说话，别在第二个地方再列一遍）。
#:
#: **为什么写成显式列举而不是「非瞬时即业务」**：``FIELD_MISSING`` 是调用方入参错了、
#: ``RESULT_INVALID`` 是我方结果不合约定、``AI_PARSE_FAILED`` 是模型答得不像话 ——
#: 那三类都是"这次没跑成"，对外要说 failed。只有"做不到 / 没听清"这两类是跑成了但有结论。
#: 新加的码默认落回 failed，谁确认过它属于业务结论再进这一格，反过来默认会让更多行被
#: 记成成功而没人复核。
BUSINESS_CODES: frozenset[str] = frozenset({NOT_SUPPORTED, NEED_MORE_INFO})


def is_business_conclusion(text: str | None) -> bool:
    """这句失败原因是不是业务结论（从 ``CODE: 原因`` 里取码判，取不出码就算失败）。

    库里那一列存的是引擎包装过的整句（``步骤[understand]重试 1 次仍失败: NOT_SUPPORTED: …``），
    :func:`split` 本来就能从中间取到码，这里不另写一套解析。
    """
    code, _detail = split(text)
    return code in BUSINESS_CODES


#: 网关回「这个账号没钱了 / 额度用尽」的原文特征（百炼 ``Arrearage``、
#: ``Throttling.AllocationQuota``、OpenAI 兼容模式的 ``insufficient_quota`` 都在这儿）。
#: 为什么单独判：这一类**换模型治不了、重投也治不了** —— 没额度的账号打一百遍还是同一句，
#: 而每一遍都真占并发、真记账。上一版它和「网关自己 503」共用 ``PROVIDER_ERROR`` 的
#: 「可重推」判定，于是欠费期间一条报警要连打三遍才落终态（``llm_client`` 那 3 遍 +
#: 引擎的步骤重试 + 队列重投），客户等到的是同一句失败，账单按倍数走。
#: 只认这些字面特征，不认 429 这个数：429 里「刚才那一瞬间被限流」占大多数，那种重投有意义。
_QUOTA_RE = re.compile(
    r"arrearage|insufficient[_\s-]*(?:quota|balance)|allocationquota"
    r"|quota[_\s-]*(?:exceeded|exhausted|not\s*enough)|exceeded[_\s-]*quota"
    r"|free[_\s-]*allocated[_\s-]*quota|欠费|额度(?:不足|用尽|耗尽|已用完)",
    re.IGNORECASE,
)


def is_out_of_quota(text: str | None) -> bool:
    """这次失败是不是「账号没钱/没额度」这类 —— 只有原文说话，码本身说不出来。

    收的是任务表 ``error`` 那一列的原样（带 ``PROVIDER_ERROR: `` 前缀也行，正则只看内容）。
    """
    return bool(_QUOTA_RE.search(text or ""))


def is_transient(text: str | None) -> bool:
    """这条失败原因重投一遍有没有可能变好。带引擎前缀的原样也认（见 :func:`split`）。

    没码的按确定性算：业务结论（需求超出能力边界、基线不属于本租户那类）本来就是
    「这句输入就是这么个答案」，重投改不了；``RETRY_MAY_HELP`` 里那五类才会。

    ``PROVIDER_ERROR`` 再按原文过一道 :func:`is_out_of_quota`：网关 503 值得重投，
    「这个账号没额度了」不值得 —— 同一个码，两种答案，只有原文分得开。
    """
    code, detail = split(text)
    if code == PROVIDER_ERROR and is_out_of_quota(detail):
        return False
    return code in RETRY_MAY_HELP


class AlarmError(RuntimeError):
    """带码的业务异常。字符串形态就是「``CODE: 原因``」，喂给步骤失败与任务表那个字符串列。"""

    def __init__(self, code: str, detail: str) -> None:
        if code not in CODES:
            raise ValueError(f"未在 §5.4.4.5 码表里的错误码: {code}")
        # 外来原文拼进句子的那一刻就遮。这一句接下来去四个地方：stdout（worker 那几行
        # 日志）、任务表的 error 列、宏视的查询响应与回调体，还有 common/alarm_core.py
        # 的回灌重试 —— 它把 detail 拼回 user 消息再问模型一遍，那条路根本不落库，遮在
        # 落库那一层挡不住它（今天拼进去的只有类型名和 JSON 出错的位置，没有原文，
        # 但判据要按「这条句子会去哪儿」定，不能按「这会儿还漏不漏」定）。
        detail = sanitize.text(detail)
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail

    @property
    def name(self) -> str:
        """文档里那一类异常的中文名。"""
        return CODES[self.code]

    def as_text(self) -> str:
        return str(self)

    @classmethod
    def from_exc(cls, e: Exception) -> "AlarmError":
        """模型调用异常 → 七类里的一类。"""
        return classify_exc(e)


def _proxy_hint() -> str:
    """连接类失败时补一句「这个进程正走代理」——只报主机端口，凭证一位都不出。

    为什么要有这一句：11-26 现场那句 ``All connection attempts failed`` 排查了两轮才找到根因，
    而它不是网关的问题 —— 由 IDE 的 agent shell 起服务时，那份 ``HTTP_PROXY`` 指向本机一个
    带会话密钥的代理，**代理活得比服务短**，会话一关每一次模型调用都死在连接阶段。
    报错本身只说「连不上」，看不出来是「连不上网关」还是「连不上那个代理」；这一句把后者点名，
    一句就能定性质（``scripts/restart.ps1`` 默认已把这类会话代理摘掉，``-KeepProxy`` 才保留）。
    """
    import os
    for key in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "all_proxy"):
        raw = (os.environ.get(key) or "").strip()
        if not raw:
            continue
        try:
            u = urlparse(raw)
            host = u.hostname or ""
            port = f":{u.port}" if u.port else ""
            # 地址一位都不打印：127.0.0.1 这种会被 :func:`common.sanitize.text` 换成
            # ``[[IP地址#1]]`` 那种内部占位符（P1 日志脱敏那把尺子扫的就是 IP），
            # 而对客文案里出现占位符正是这两天在防的那类事。说清「本机/外部」就够定位了。
            where = "本机" if host in ("127.0.0.1", "localhost", "::1") else "外部"
            at = f"{where}{port}"
        except Exception:
            at = "一个不可解析的地址"
        return (f"（这个进程正走 {key} 指向的{at}代理；若那是编辑器会话临时起的代理，"
                f"服务活得比它久就会这样断 —— 重启脚本默认已摘掉这类代理）")
    return ""


#: 网关原文里那一格请求号（百炼 compatible-mode 把它放在 JSON **最末尾**）。
_REQUEST_ID_RE = re.compile(r'"request_id"\s*:\s*"([^"]+)"')
#: 我方从原文里摘出来后拼在句尾的那一句（任务行只有 error 一列，靠它把号带到三个出口）。
_REQUEST_ID_SUFFIX_RE = re.compile(r"（request_id=([0-9A-Za-z\-]+)）\Z")


def request_id_of(text: str | None) -> tuple[str | None, str | None]:
    """一句失败原因 → ``(给 error 那格的文本, 单独一格的 request_id)``。

    宏视 11-30 那条：出错报文要能拿到 ``request_id`` 去网关侧查这次调用。那个号埋在原文
    JSON 的**尾巴上**，距结尾只有 51 个字符 —— 我方句子截到 500 字，一旦切到它就没处查了。
    所以出口统一把它摘成独立一格：**原文照发（仍截 500 字），号另走一格**。

    两种来源都认，且不留下第二份：号本来就在截断后的原文里时句子一个字不动（只取值），
    只有被切掉的那种才是 :func:`_ensure_request_id` 补在句尾的那一小句（摘完从 ``error``
    里删掉）。

    这一格按「没有就不给」出：连接失败、超时这类根本没有网关号，硬塞一个 null 会让对方
    写 ``if request_id is None`` 去分支一个本来就不存在的查询。
    """
    if not text:
        return text, None
    m = _REQUEST_ID_SUFFIX_RE.search(text)
    if m:
        return text[:m.start()], m.group(1)
    m = _REQUEST_ID_RE.search(text)
    if m:
        return text, m.group(1)
    return text, None


def _ensure_request_id(msg: str, body: str) -> str:
    """截断正好切掉 ``request_id`` 时，在句尾补一句，出口再把它拆成独立那格。

    号已经在截断后的原文里就**不补**：补了就成了「原文里一份、句尾又一份」，对方读 ``error``
    和读 ``request_id`` 会拿到两处同一个值，改哪一处都不算数。
    """
    m = _REQUEST_ID_RE.search(body or "")
    if m and m.group(1) not in msg:
        return f"{msg}（request_id={m.group(1)}）"
    return msg


def append_context(text: str | None, note: str) -> str:
    """把一句补充说明插在 ``（request_id=…）`` **之前**，号始终留在尾巴上。

    换备用档那条要用它：主档那次的原文必须原样出去，句尾再补一句「备用档也没打通」。
    直接拼在后面的话，号就被挤到中间，:func:`request_id_of` 按尾巴判的那一条会认不出来。
    """
    s = text or ""
    m = _REQUEST_ID_SUFFIX_RE.search(s)
    if m:
        return f"{s[:m.start()]}{note}{s[m.start():]}"
    return f"{s}{note}"


def classify_exc(e: Exception) -> AlarmError:
    """把一次模型/网关调用的异常归到码表里，返回 :class:`AlarmError`。

    判定顺序有意义：``httpx.TimeoutException`` 是 ``RequestError`` 的子类，先判超时；
    再看网关返回的状态体（只有响应体可能含「download/image」这类词，``str(e)`` 里带着
    请求 URL，拿它判会把每个请求都误判成图片问题）。
    """
    if isinstance(e, httpx.TimeoutException):
        return AlarmError(MODEL_TIMEOUT, f"模型响应超时（{e}）")
    if isinstance(e, httpx.HTTPStatusError):
        body = ""
        try:
            body = e.response.text
        except Exception:
            pass
        low = body.lower()
        cut = body[:500]
        head = (f"抓图无法被模型下载（HTTP {e.response.status_code}）"
                if ("download" in low or "image" in low or "url" in low)
                else f"模型网关返回 HTTP {e.response.status_code}")
        msg = _ensure_request_id(f"{head}: {cut or e}", body)
        # 换过备用档还没打通时，那一档的说明由 :func:`common.llm_client.with_fallback` 挂在
        # 异常上带过来（它不直接改 ``str(e)``：那样会把 request_id 从尾巴上挤走，而任务表
        # 那一列存的就是这句话的字符串形态，拼在号后面等于出口再也摘不出号）。
        note = getattr(e, "_fallback_note", None)
        if note:
            msg = append_context(msg, note)
        code = IMAGE_UNAVAILABLE if head.startswith("抓图") else PROVIDER_ERROR
        return AlarmError(code, msg)
    if isinstance(e, httpx.RequestError):
        return AlarmError(MODEL_CALL_FAILED,
                          f"请求未送达模型网关（{type(e).__name__}）: {e}{_proxy_hint()}")
    return AlarmError(MODEL_CALL_FAILED, f"{type(e).__name__}: {e}")


def strip_engine_prefix(msg: str | None) -> str:
    """剥掉引擎那句「``步骤[x]重试 n 次仍失败: 原因``」的前缀，只留原因。

    循环剥是因为并行组会把两层前缀套在一起（``步骤[a]…: 步骤[b]…: 原因``）。接口侧
    给人看的那份文案本来就在剥这个前缀，这里剥的是**任务表里存的原样** —— 回调和
    异步查询只有这一个字符串可读，不剥就取不到码，宏视那边等于没错误码。
    """
    s = str(msg or "")
    while "仍失败: " in s:
        s = s.split("仍失败: ", 1)[1]
    return s


def split(text: str | None) -> tuple[str | None, str]:
    """「``CODE: 原因``」→ ``(CODE, 原因)``；认不出码就 ``(None, 原文)``，不改写句子。

    带引擎前缀的原样也认：先 :func:`strip_engine_prefix` 再拆，所以 ``task.error``
    那一列直接喂进来就行。业务性失败（不支持、没听清、取消）现在各有一行码，落不进
    这张表的才回 ``(None, 原文)`` —— 那是一条需要补码的信号，不是合法出口。
    """
    s = strip_engine_prefix(text)
    head, sep, tail = s.partition(": ")
    if sep and head in CODES:
        return head, tail
    return None, s


def split_for_outward(text: str | None) -> tuple[str | None, str | None]:
    """对外那两格的取值口径：没错误就是 ``(None, None)``，不是 ``(None, "")``。

    :func:`split` 回的是字符串（内部要用它拼句子），空原因落到它是 ``""``；直接把
    ``""`` 发给调用方就多出一条「这个键到底算不算有错」的分支判断。三个对外出口
    （识别直调、按 event_id 查询、出站回调）都从这一处取值，写法才不会各留一份。
    """
    code, detail = split(text)
    return code, (detail or None)


def ok_envelope(data=None, valuetype: str = "object") -> dict:
    """对客成功信封：形状和 :func:`fail_envelope` 同一套键，``code`` 恒是 ``SUCCESS``。

    为什么成功也要一格码：宏视要的分支条件是「每次返回都读 ``code```」，而不是成功时
    判 ``ok``、失败时再判 ``code``——两套判据意味着客户端要先猜「这一份是哪种形状」。
    键序 ``ok/valuetype/data/error/code`` 与失败那份一致，``error`` 成功时是 ``null``。

    只用在文档里写给宏视的那几个出口（意图、识别、查询、队列、区域候选）。内部步骤结果
    继续用 :meth:`common.result.Result.to_dict`：那一份多一格 ``code`` 会把
    :func:`flows.engine._is_envelope` 的键集判据拉长，而步骤正文本身就是一个 dict，
    认漏一条就是拿 ``None`` 当结果往下跑（见 engine 里 ``_STEPRESULT_EXTRA``）。
    """
    from common.result import ok_envelope as _ok

    env = _ok(data, valuetype)
    env["code"] = SUCCESS
    return env


def fail_envelope(text: str | None, valuetype: str = "object", data=None) -> dict:
    """异常/失败文本 → 对外失败信封：码摘进 ``code``，``error`` 只留可读原因。

    放这一层是因为三个对外出口（识别、意图、推荐）都要做同一个「拆码」动作，而拆的方式
    以后会变（比如任务表真加一列 code）。出口只调用，不各写一遍 ``partition``。

    ``code`` 这一格**恒在**：成功是 ``SUCCESS``（见 :func:`ok_envelope`），失败按上面
    那张表给值。调用方于是只需要判值，不需要先问「这个键在不在」——
    :meth:`common.result.Result.to_dict` 里那个「没码就不出键」是为了不让步骤结果
    多出键、把 :meth:`flows.engine._unwrap` 的识别搞坏，那一条内部约定不该渗到对外面。

    ``data`` 透传给 :meth:`common.result.Result.fail`：失败也可以带一小份记账（这一趟
    真花掉的 token），只在确实打了模型又没出合规结果的那几条路上用。
    """
    from common.result import fail_envelope as _fail

    code, detail = split_for_outward(text)
    detail, rid = request_id_of(detail)
    env = _fail(detail, valuetype, code=code, data=data)
    env.setdefault("code", None)
    if rid:
        env["request_id"] = rid
    return env
