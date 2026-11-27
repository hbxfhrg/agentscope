# -*- coding: utf-8 -*-
"""PII 假名化：入模前把个人信息换成占位符，出模后换回来。

为什么必须在「送模型」这一步之前做，而不是在落库前做
----------------------------------------------------
方案里那句「数据不出客户指定环境」今天还做不到（大模型是公网调用），能做到的等价
物是：**送出去的那份文本里没有姓名、证号、手机号**。落库那一侧在客户机房里，遮不遮
都不影响合规；影响的是发给厂商的那几百次请求。所以遮的位置只有一处：拼 prompt 之前。

三条不可让的设计
----------------
**同一个值永远同一个占位符。** 一次评估里有几十问在看同一个人的同一条信息，换成不同
的假名，模型就没法回答「上述两处提到的是同一名员工吗」这类本来就要求它判一致性的问题。

**出处校验在假名空间里做。** 遮完之后材料正文和模型引用都是带 ``[[手机号#1]]`` 的同一种
文本，:func:`~common.pia.docs.locate` 直接比就行；回填（:func:`unmask`）排在校验之后、
给人看之前。顺序反过来就会出现「出处明明是真的，因为回填后多了两个汉字而被判成编造」。

**映射表只活在一次任务的对象里。** 它不落库、不打日志、不进 ``quality``、不参与指纹；
对外一律走 :func:`report`，那里只有类型和条数。``repr(Vault)`` 是刻意写成不回明文名的 ——
留痕里最容易出现「顺手 str(obj)」的地方就是这个对象。

刻意不遮的东西
--------------
**日期、出生年月、年龄段。** 它们是判断依据：「是否涉及未成年人」「处理时长超过 6 个月」
这两条全靠日期，遮掉就等于把能力①和③问瞎。风险也确实低 —— 单个日期不可识别到人。
**性别、民族、学历、岗位、城市级地址。** 同理，是判断输入不是隐私泄漏面；住址只遮到
门牌/房间那一级（``…路5号3栋2单元401``），到「上海市」为止不动。

这层遮不住什么（调用方必须接手的那一半）
------------------------------------------
本机没装中文人名标注器（``jieba``/``spacy``/``thulac`` 都不在依赖里，实测都缺），所以
**姓名靠「标签紧邻」认**：``联系人：张三`` 认得出，纯叙述里裸出现的 ``员工张三`` 认不出。
加一张百家姓正则看着像出路，实测会把「方便的话」「万一出险」这类判断依据遮成占位符 ——
错遮让模型答不上来，漏遮只是送出去多两个字，后者查得出来。所以：
**流程侧要把 OA 表单里的姓名类字段（申请人、联系人、被评估人）逐个传进 ``extras``**，
那里是确定已知的取值，``extras`` 的优先级也高于所有正则。剩下的那一面**没有工具能替你
发现**：:func:`scan` 用的就是遮罩这一套识别器，扫遮完的正文永远回零条，所以它只能预览
「这一段里有哪些类型、在第几个字」，不能当「没漏」的证据。要收那一面只能靠 ``extras``
（确定已知的字段逐个传进来）或给流程换掉叙述式写法；:meth:`Vault.report` 里只报类型
和条数，不报明文。
"""
from __future__ import annotations

import re
from typing import Any, Iterable

# 类型 key → 占位符里显示的中文类目名。占位符带类目名是刻意的：模型看得见「这是一
# 个手机号」才谈得上判断「这个字段该不该填、要不要提示脱敏」，只给它一个匿名编号会
# 让它开始猜。
TYPES: tuple[tuple[str, str], ...] = (
    ("姓名", "姓名"),
    ("身份证", "身份证"),
    ("银行卡", "银行卡"),
    ("手机号", "手机号"),
    ("座机", "座机"),
    ("邮箱", "邮箱"),
    ("住址", "住址"),
    ("车牌", "车牌"),
    ("设备标识", "设备标识"),
    ("IP地址", "IP地址"),
    ("护照号", "护照号"),
    ("证件号", "证件号"),
)
LABELS: dict[str, str] = dict(TYPES)

_TOKEN_RE = re.compile(r"\[\[([^\[\]#]{1,12})#(\d{1,6})\]\]")
# 模型偶尔会把半角方括号写成全角，或者把 ``#1`` 吞掉。这几种都还在「明显是个占位符」
# 的范围内，认下来比退回原文安全：退回原文会让人以为模型自己写了个真号码。
# 单层半角方括号**不在**这个语法里 —— ``[1]``、``【2024】`` 是模型引用编号和年份的常见
# 写法，认下来会把这些一起吃掉。
_LOOSE_RE = re.compile(
    r"(?:\[\[|〔|【)(?!\d)([^\[〔【\]〕】#]{1,12})#?(\d{1,6})?[\]〕】]{1,2}")

_HAN = r"一-龥"          # 只能用在方括号里：单独写进正则就是「一-龥龥龥」那个字面串

# 顺序即优先级：一个位置只归一个类型，先匹配的整段吃掉，后面的模式不再碰它。
# 身份证排在银行卡前面就是这个原因 —— 510100199001011234 既能被「62/4/5x 开头的 16~19
# 位卡号」捞走，也是合法的证号；判成卡号会让人在报告里看到一条不存在的银行卡。
# 银行卡卡身限死 16~19 位：15 位那一串是旧版身份证，归证件号而不是卡。
_PATTERNS: tuple[tuple[str, re.Pattern], ...] = (
    ("姓名", re.compile(
        rf"(?:联系人|负责人|经办人|申请人|被评估人|员工|用户|患者|客户|姓名)"
        rf"[：:、\s]+(?!公司|部门|部|科|处|室|组|中心|集团|厂|行|院|局|岗位)"
        rf"([{_HAN}]{{2,4}})(?![{_HAN}]{{0,2}}(?:公司|部门|部|科|处|中心|集团|岗位|团队))")),
    ("身份证", re.compile(
        r"(?<![0-9Xx])\d{6}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:[0-2]\d|3[01])"
        r"\d{3}[0-9Xx](?![0-9Xx])")),
    ("银行卡", re.compile(r"(?<!\d)(?=62|4\d{3}|5[1-5]\d{2})\d{16,19}(?!\d)")),
    ("手机号", re.compile(r"(?<![0-9])(?:\+?86[-\s]?|＋86[-\s]?)?1[3-9]\d(?:[-\s]?\d{4}){2}(?!\d)")),
    ("座机", re.compile(r"(?<!\d)0\d{2,3}[-\s]?\d{7,8}(?:[-\s]?\d{1,5})?(?!\d)")),
    ("邮箱", re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+")),
    ("住址", re.compile(
        rf"(?:[{_HAN}]{{1,8}}(?:省|自治区))?(?:[{_HAN}]{{1,8}}(?:市|自治州|盟|地区))?"
        rf"(?:[{_HAN}]{{1,8}}(?:区|县|旗|市))?"
        rf"[{_HAN}0-9A-Za-z\-]{{2,30}}?"
        rf"(?:小区|花园|大厦|广场|公寓|别墅)?[{_HAN}]{{0,6}}?"
        rf"(?:\d{{1,4}}号|\d{{1,3}}栋|\d{{1,3}}单元|室)"
        rf"(?:[\-—]?\d{{1,4}}(?:号|栋|单元|室|楼))?")),
    ("车牌", re.compile(
        rf"[{_HAN}][A-HJ-NP-Z][A-HJ-NP-Z0-9]{{4,5}}[A-HJ-NP-Z0-9挂学警港澳使领]")),
    ("设备标识", re.compile(r"(?<![0-9A-Fa-f:])(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}(?![0-9A-Fa-f:])")),
    ("IP地址", re.compile(r"(?<!\d)(?:\d{1,3}\.){3}\d{1,3}(?!\d)")),
    ("护照号", re.compile(r"(?<![A-Za-z0-9])(?:[EGDSP][A-HJ-NP-Z]?\d{7,8})(?![A-Za-z0-9])")),
    ("证件号", re.compile(r"(?<![A-Za-z0-9])(?:\d{15}|[A-Z]{1,2}\d{8})(?![A-Za-z0-9])")),
)


class Vault:
    """一次任务的映射表：值 ↔ 占位符。它代表「谁能还原」这件事，所以别到处传。"""

    def __init__(self) -> None:
        self._token_of: dict[tuple[str, str], str] = {}
        self._value_of: dict[str, str] = {}
        self._seq: dict[str, int] = {}
        self._hits: dict[str, int] = {}
        self._kinds: dict[str, str] = {}
        self.unresolved: list[str] = []
        self.restored = 0

    # -- 造号 / 认号 --------------------------------------------------------
    def token(self, kind: str, value: str) -> str:
        """给一个明文要它的占位符（同值同号）。"""
        value = (value or "").strip()
        if not value:
            return value
        key = (kind, value.lower())
        got = self._token_of.get(key)
        if got is None:
            self._seq[kind] = self._seq.get(kind, 0) + 1
            got = f"[[{LABELS.get(kind, kind)}#{self._seq[kind]}]]"
            self._token_of[key] = got
            self._value_of[got] = value
            self._kinds[got] = kind
        self._hits[got] = self._hits.get(got, 0) + 1
        return got

    def value_of(self, token: str) -> str | None:
        return self._value_of.get(token)

    @property
    def count(self) -> int:
        """不同取值的个数（不是出现次数）：报告里「本次遮了 7 项」说的是这个。"""
        return len(self._value_of)

    def report(self) -> dict[str, Any]:
        """只有类型和条数。任何一处把明文加进这个返回都是越界。"""
        by_type: dict[str, int] = {}
        for token, kind in self._kinds.items():
            by_type[kind] = by_type.get(kind, 0) + 1
        return {
            "masked": self.count,
            "occurrences": sum(self._hits.values()),
            "by_type": dict(sorted(by_type.items(), key=lambda kv: (-kv[1], kv[0]))),
            "restored": self.restored,
            "unresolved": list(self.unresolved),
            "note": "映射表只活在本次任务的对象里：不落库、不打日志、不进指纹。",
        }

    def __repr__(self) -> str:
        return f"<Vault masked={self.count} occurrences={sum(self._hits.values())}>"


def _spans(text: str, extras: Iterable[tuple[str, str]] = ()) -> list[tuple[int, int, str]]:
    """把一处文本切成不重叠的命中区间。

    ``extras`` 是调用方**确定知道**的值（表单里填的申请人姓名、名单表格的那一列），
    优先于所有正则：正则认不出「欧阳卓尔」这种名字，但表单字段知道它是姓名。
    """
    found: list[tuple[int, int, int, str]] = []      # (start, end, 优先级, kind)
    for order, (kind, value) in enumerate(extras):
        v = (value or "").strip()
        if len(v) < 1:
            continue
        at = text.find(v)
        while at >= 0:
            found.append((at, at + len(v), -1, kind or "姓名"))
            at = text.find(v, at + len(v))
    for prio, (kind, pat) in enumerate(_PATTERNS):
        for m in pat.finditer(text):
            # 有捕获组时只取那一组：「联系人：张三」要遮的是名字，不是那个标签
            s, e = m.span(1) if m.lastindex else m.span()
            if e - s >= 2:
                found.append((s, e, prio + 1, kind))
    found.sort(key=lambda x: (x[2], -(x[1] - x[0]), x[0]))
    out: list[tuple[int, int, str]] = []
    for s, e, _prio, kind in found:
        if any(not (e <= bs or s >= be) for bs, be, _ in out):
            continue          # 和已接受的区间重叠：优先级高的那个已经把它整段吃掉
        out.append((s, e, kind))
    out.sort()
    return out


def mask_text(text: str, vault: Vault, *,
              extras: Iterable[tuple[str, str]] = ()) -> str:
    """一段文本 → 假名化后的文本。没命中就原样回，不产生「[[..]]」以外的改动。"""
    body = str(text or "")
    if not body:
        return body
    spans = _spans(body, extras)
    if not spans:
        return body
    pieces: list[str] = []
    at = 0
    for s, e, kind in spans:
        pieces.append(body[at:s])
        pieces.append(vault.token(kind, body[s:e]))
        at = e
    pieces.append(body[at:])
    return "".join(pieces)


def scan(text: str, *, extras: Iterable[tuple[str, str]] = ()) -> list[dict[str, Any]]:
    """这一段里有哪些个人信息、在第几个字。给上传前的预览用，**不回明文**。"""
    body = str(text or "")
    return [{"kind": kind, "start": s, "len": e - s}
            for s, e, kind in _spans(body, extras)]


def mask_doc(doc: dict[str, Any], vault: Vault, *,
             extras: Iterable[tuple[str, str]] = ()) -> dict[str, Any]:
    """片段表整份假名化，返回新对象（原文那份留着给人看和写留痕）。

    连 ``loc`` 和文件名一起遮：合并之后的位置串长这样
    「张三-身份证正面.jpg · 图片 第1块」，正文遮干净了而位置里还挂着姓名，等于没遮。
    """
    out = dict(doc)
    out["name"] = mask_text(doc.get("name", ""), vault, extras=extras)
    out["segments"] = [{"loc": mask_text(s["loc"], vault, extras=extras),
                        "text": mask_text(s["text"], vault, extras=extras),
                        "type": s["type"]} for s in doc.get("segments", [])]
    out["masked"] = True
    out["pii"] = vault.report()
    return out


def mask_any(payload: Any, vault: Vault, *, extras: Iterable[tuple[str, str]] = ()) -> Any:
    """整坨结构化入参假名化（事实卡片那种 dict/list/str 混着的东西）。

    和 :func:`mask_doc` 是同一件事的两种形状：材料是有片段的文档，事实卡片是键值树。
    **键不动**（键名是我们规定的形状，不含明文），只动字符串叶子 —— 和
    :func:`unmask_answer` 严格对称，遮过再回填能回到逐字节同一个对象，这条在测试里钉着。
    """
    if isinstance(payload, str):
        return mask_text(payload, vault, extras=extras)
    if isinstance(payload, list):
        return [mask_any(v, vault, extras=extras) for v in payload]
    if isinstance(payload, tuple):
        return [mask_any(v, vault, extras=extras) for v in payload]
    if isinstance(payload, dict):
        return {k: mask_any(v, vault, extras=extras) for k, v in payload.items()}
    return payload


def unmask(text: str, vault: Vault) -> str:
    """占位符换回明文。认不出的占位符**原样留着**并记进 ``vault.unresolved``。

    失败形态选「留着」而不是「删掉」或「瞎填一个」：留着是最安全的（没泄漏、没编造），
    而且人在报告里一眼能看到这里没填上；删掉会让句子读起来像模型本来就那么写。
    """
    body = str(text or "")
    if not body:
        return body

    def repl(m: re.Match) -> str:
        token = m.group(0)
        exact = vault.value_of(token)
        if exact is not None:
            vault.restored += 1
            return exact
        loose = _LOOSE_RE.fullmatch(token) or _TOKEN_RE.fullmatch(token)
        if loose:
            label, seq = loose.group(1), loose.group(2) or "1"
            back = vault.value_of(f"[[{label}#{seq}]]")
            if back is not None:
                vault.restored += 1
                return back
        if token not in vault.unresolved:
            vault.unresolved.append(token)
        return token

    return _LOOSE_RE.sub(repl, body)


def unmask_answer(payload: Any, vault: Vault) -> Any:
    """回填一整坨模型结果（dict / list / str 混着都行），只动字符串叶子。

    键不动：模型输出的键名是我们规定的形状，不含明文；把键也过一遍只会因为模型改了
    大小写而出现「回填到一个没人读的键上」这种事。
    """
    if isinstance(payload, str):
        return unmask(payload, vault)
    if isinstance(payload, list):
        return [unmask_answer(v, vault) for v in payload]
    if isinstance(payload, dict):
        return {k: unmask_answer(v, vault) for k, v in payload.items()}
    return payload


def strip_tokens(text: str) -> str:
    """把占位符**去掉**（不是回填）：给对外只说「有没有值」的那一侧用。

    方案里「对外只回契约字段」和「不泄漏」在这件事上会撞：OA 侧只想知道某条填了没有，
    不需要看到号码，更不该看到一个 ``[[手机号#1]]`` 被当成真值存进表单。
    """
    return _LOOSE_RE.sub("", str(text or "")).strip()


def looks_masked(text: str) -> bool:
    """文本里还挂着占位符吗 —— 回写前的最后一道自查。"""
    return bool(_LOOSE_RE.search(str(text or "")))
