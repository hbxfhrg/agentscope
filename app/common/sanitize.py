# -*- coding: utf-8 -*-
"""外来原文进我方日志与失败文案之前的清洗：凭证摘掉，个人信息假名化。

出处是项目计划 P1（W3·合规与隐私）那句「采集最小化、留存期限、告知与同意、**日志脱敏**、
数据可删除」。这一层只管「日志脱敏」那半条。P1 的交付物是「内部合规自测记录 + 整改清单」：
判据钉在 ``app/tests/alarm_sanitize_test.py``（27 例，把清洗拆掉会红 18 例），六个位置的
实测计数在 ``logs/probe_p1/out.txt``（一条带凭证带个人信息的报警，从 HTTP 跑到库里逐处数）。

要遮的是哪两样
--------------
* **凭证**：宏视推来的抓图地址是预签名 URL，查询串里那一段 ``Signature`` 就是能直接下载
  原图的钥匙；模型网关出错时回给我们的响应体里常常又把这个地址整段回显一遍。也就是说
  一句「抓图下载失败」的错误文案，能把「下载这张图」的钥匙一起交出去。
* **个人信息字面量**：会出现在这三处句子 —— 网关响应体（习惯回显请求内容片段）、
  宏视接收端对回调体的回显（那个 body 里就是我们的 ``summary``）、入参值原样回显那一句
  （``receive_alarm`` 的 ``model_tier``）。判据不另写一份，直接用 :mod:`common.pia.pii`
  那 12 类正则 —— 两处各写一遍的话，「入模前遮的口径」和「落库时遮的口径」迟早分家，
  而分家的结果通常是库里那份漏遮。画面叙述本身进的是正文和对外结论，不在这一层，见下面。

两个收口点，各自要挡的路不一样
------------------------------
1. :func:`text` 打在 :class:`common.error_codes.AlarmError` 的构造器上，以及
   :func:`common.callback.deliver` 拼投递错误那两句上 —— 判据是「外面的原文第一次进我方
   句子」。已经出事的是两处：``classify_exc`` 拼网关响应体的前 500 字、
   ``common.uploads.fetch_image_bytes`` 拼 httpx 异常 ``str``（那后面就是宏视给的预签名地址）。
   这一句接下来去四个地方：stdout、任务表的 ``error`` 列、按 event_id 查询的响应、出站
   回调体，挡在构造器就是四个方向同时收口。还有一条今天没踩上、形状却一样的路：
   ``common/alarm_core.py`` 的回灌重试把 ``last.detail`` 拼回 user 消息再问模型一遍 ——
   今天那一格里只有类型名和 JSON 出错的位置，没有原文，可将来谁在这儿拼一句响应体，
   凭证就原样进 prompt 了；挡在构造器是把这条一起封住，不是给已经出事的地方打补丁。
2. 再打在 ``task_repo.finish_failed`` 写 ``error`` 列之前 —— 失败文案不全从 ``AlarmError``
   来（步骤里的 ``StepResult.fail`` 是裸字符串，引擎那句「重试 n 次仍失败」也是现拼的），
   落库这道闸要按「进库的文本」判，不能按「谁抛的异常」判。

明确不做的四件事
----------------
* **不遮 ``summary`` / ``rationale``**：那是宏视要的结论本身（「一句话摘要」写在他们自己
  的需求里），遮了产品就少一块。要连它也遮，改的是对外契约，得先过宏视。
* **不遮 ``flow_tasks.input`` 里的 ``image_url``**：worker 重投那一遍还要拿它下载图，遮了
  任务就永远跑不起来。那一列的风险由保留窗（``retention``）和单条删除接口
  （``DELETE /api/admin/tasks/{task_id}``）覆盖，不靠改写它。
* **暂时也遮不了正文里那份地址回显**：探针实测同一个预签名地址落在三处 —— 入参列、
  ``receive_alarm`` 的步骤正文、``flow_tasks.result``（后者是因为这一步够小、被内联进结果列）。
  后两处要遮就得一起遮，而步骤正文不只是给人看的存档：引擎断点续跑时按
  ``flows/engine.py`` 的 ``_cached_row`` 把它当**步骤缓存**读回来直接喂给下一步
  （遮了它，重投那一遍拿到的就是 ``Signature=***`` 的地址，任务会永久失败在「图片无法获取」）。
  这一处改动的代价是「重投还能不能跑」，不是加一行 mask 的事，需要单独拍。
* **不回填、不建映射表**：这里遮完就是终态，没有 ``Vault`` 传出去，也不落任何还原表 ——
  日志与失败文案不存在「等会儿还要还原成原样」的读者。

和 ``task_db._masked_url`` 的分工：那一个只处理数据库连接串，把密码抹掉、用户名留着，
「任务库就绪」那行和后台健康屏都按那个格式对字；这里处理的是自由文本，除了凭证还要吃
个人信息，所以不能拿它复用 —— 复用会让健康屏上那句连接串变成 ``[[IP地址#1]]``。
"""
from __future__ import annotations

import re

from common.pia import pii as pii

#: 遮掉的凭证一律换成这三个星号：不报长度、不留首尾字符，否则等于给了校验和。
MASK = "***"

#: 一句自由文本里可能被夹带进来的地址。截到空白、引号、尖括号、逗号为止：网关的响应体
#: 常把 URL 塞在 JSON 或 HTML 里，那些边界字符不能当地址的一部分吃掉。
_URL_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*://[^\s'\"<>,;)\]}]+")

#: 查询串键名里出现这些语素，值就是凭证本体。**子串**判据而不是全等：多遮一个
#: ``design=xxx`` 只是少一个无关参数，漏遮一个 ``x-oss-signature`` 是一张原图。
#: ``Expires``/``Timeout`` 故意不在表里 —— 有效期是排障要看的数，不是钥匙。
_SECRET_QUERY_RE = re.compile(
    r"signature|credential|security[-_]?token|access[-_]?key|secret|api[-_]?key"
    r"|token|password|passwd|auth",
    re.I,
)

#: ``?Signature=xxx`` / ``"access_key_secret": "yyy"`` 这种键值写法（URL 查询串之外，
#: 网关响应体和异常 str 里也是这个形状）。键名要带引号可选，值取到引号/逗号/空白为止。
#: 值的字符类里刻意排掉 ``&`` 和 ``*``：前一个是查询串的分隔符，不排掉就会把
#: ``***&Signature=***`` 当成一个值整段吃掉；后一个是遮完留下的星号，不排掉整条句子就不
#: 再幂等 —— 两个收口点重复调用时，第二次会把第一次的成果又改一遍。
_KV_SECRET_RE = re.compile(
    r"(?i)([\"']?[\w.\-]*(?:signature|credential|security[-_]?token|access[-_]?key"
    r"|secret[-_]?key|api[-_]?key|token|password|passwd|authorization|bearer)"
    r"[\"']?\s*[:=]\s*)([\"']?)([^\"',;}&*\s]{4,})"
)

#: 裸凭证形态：阿里云 AccessKey ID、AWS AccessKey ID、OpenAI 风格 sk-、JWT。
#: 这四个是「出现在文本里就必须当成凭证」的形状，不需要键名上下文。
_BARE_SECRET_RE = re.compile(
    r"\b(?:LTAI[A-Za-z0-9]{12,22}|AKIA[0-9A-Z]{16}|sk-[A-Za-z0-9]{16,}"
    r"|eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{4,})"
)

#: 内联图片。它不是凭证但必须处理：一次切片识别的 data URL 是几百 KB 的 base64，
#: 拼进一句错误就是几百 KB 的日志行，而且里面装着那张监控图本身。
_DATA_URL_RE = re.compile(r"data:[A-Za-z0-9.+/-]+;base64,[A-Za-z0-9+/=]{32,}")

#: 查询串的一对参数：``?键=值`` 与 ``&键=值``。值必须一起吃进匹配 —— 只匹配「键=」的话，
#: 替换完后面的原值还留在句子里，看着遮了其实没遮（第一版就是在这儿翻的车）。
#: 分隔符那一格带 ``^`` 这条备选：第一个参数前面只有 ``?``，而 ``?`` 已经被
#: :meth:`str.partition` 摘掉了，不给这条路第一个参数就永远不参赛 —— 而
#: 阿里云的 ``?OSSAccessKeyId=...`` 恰好就是第一个。
_QUERY_PARAM_RE = re.compile(r"([?&]|^)([^=&#]+)=([^&#]*)")


def _url_credentials(url: str) -> str:
    """一个地址里的凭证：``scheme://user:***@host`` + 查询串里凭证参数的值换成 ``***``。

    键名和 ``Expires`` 这类数留在原地 —— 排障要回答的是「地址对不对、有效期过没过」，
    这两个问题不需要钥匙就能答。
    """
    head = url
    if "@" in url.split("://", 1)[-1].split("/", 1)[0]:
        scheme, rest = url.split("://", 1)
        creds, host = rest.rsplit("@", 1)
        head = f"{scheme}://{creds.split(':', 1)[0]}:{MASK}@{host}"
    if "?" not in head:
        return head

    def repl(m: re.Match) -> str:
        sep, key = m.group(1), m.group(2)
        return f"{sep}{key}={MASK}" if _SECRET_QUERY_RE.search(key) else m.group(0)

    base, _, query = head.partition("?")
    return f"{base}?{_QUERY_PARAM_RE.sub(repl, query)}"


def credentials(value: str) -> str:
    """只摘凭证，不动个人信息。自由文本里 URL 先处理，再处理键值写法和裸凭证。"""
    out = _DATA_URL_RE.sub(lambda m: f"data[内联图片 {len(m.group(0))} 字符已省略]", value)
    out = _URL_RE.sub(lambda m: _url_credentials(m.group(0)), out)
    out = _KV_SECRET_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{MASK}", out)
    return _BARE_SECRET_RE.sub(MASK, out)


def text(value: object) -> str:
    """一段要进日志、失败文案或回灌提示的文本 → 遮干净的形式。

    幂等：遮过的句子再进来一遍逐字节不变，所以两个收口点重复调用不会二次损伤。
    没命中的句子也逐字节不变 —— 这条在测试里按一批真实错误文案钉着，判据不能只写
    「该遮的遮了」，还得写「不该动的没动」。
    """
    body = str(value or "")
    if not body:
        return body
    return pii.mask_text(credentials(body), pii.Vault())
