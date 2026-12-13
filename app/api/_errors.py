# -*- coding: utf-8 -*-
"""入参没写对时的对外形状：五键信封 + ``FIELD_MISSING`` + HTTP 400。

框架默认给的是 422 和一段 ``detail`` 数组（``loc`` / ``msg`` / ``type`` / ``input``，
还带 ``ctx``），那是给写代码的人排错用的，不是给调用方分支用的：

- 同一套接口里，业务失败走的是 ``{ok, valuetype, data, error, code}``，缺字段却走另一套
  形状，客户端要为这一条单独写一个解析分支；
- 缺字段是**这次请求没写对**，改对了重推就好，属于文档 §5.4.4.5 里「必要字段缺失」那类，
  不该长得像框架自己抛的错（422 在 HTTP 语义上是「实体语法错」，各家网关对 4xx 的兜底
  策略还不一样，422 常被当特殊案例处理）。

所以这一层只做一件事：把框架那份数组翻译成人能照着改的一句话，塞进同一个失败信封，
状态码回 400。``code`` 一律 ``FIELD_MISSING`` —— 入参**超长**（如 ``message`` 超了字数
上限）也走这一格：同一句「这次请求没写对，改对了重推就好」，为它单开一行码等于让
兜底表多一个和「缺字段」完全一样的分支；``RESULT_INVALID`` 说的是**模型**回的东西
不合约定，拿它标注入参错会让排障方向跑偏。

顺带改 OpenAPI：``app.openapi()`` 生成的每一路由框架写死 422，行为改了文档得跟着改，
不然宏视照 openapi.json 生成的客户端会写一个永远不会命中的 422 分支。
"""
from typing import Callable

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from common import error_codes as ec

_MISSING = "missing"
_TOO_LONG = "string_too_long"
_TOO_SHORT = "string_too_short"

#: pydantic 那几句英文 → 对客那一句中文。逐类列出来而不是只兜一句，是因为漏一条就会在整份
#: 中文报文里冒出一句英文。**枚举要从真请求那条路取**（``RequestValidationError.errors()``），
#: 不能只在模型层 ``Model(**bad)`` 试：同一种错两层名字不一样，见下面那条注释。
#: 其中 ``region_limit`` 这类自定义校验本来就写中文，走不到这张表。
_TYPE_TEXT = {
    "string_type": "文本",
    "list_type": "数组（一组值，用方括号括起来）",
    "dict_type": "对象（花括号那种键值结构），不是文本或数组",
    # 同一个「对象传成了别的」在两层是两个名字：直接 ``Model(**bad)`` 报 ``model_type``，
    # 走 FastAPI 的 body 校验报 ``model_attributes_type``。11-24 那条测线先只按模型层枚举，
    # 结果客户真打的那一条路漏在表外 —— 两个都收，别指望只有一个。
    "model_type": "对象（花括号那种键值结构），不是文本或数组",
    "model_attributes_type": "对象（花括号那种键值结构），不是文本或数组",
    "int_type": "整数",
    "float_type": "数字",
    "bool_type": "true / false",
}

#: 「给了个数字读不出来的字符串」这一类单独列：句子要带**本次那个值**，
#: 而不是「类型不对 + 本次给的是文本」两段拼起来 —— 11-24 第一版就是那么拼的，
#: 实测出来的报文读起来是「这一格要的是数字，本次给的值读不成数字，本次给的是文本」，
#: 同一件事说了两遍，还漏了对方真正要看的那个值。
_PARSE_TEXT = {"float_parsing": "数字", "int_parsing": "整数"}

_KIND_TEXT = {str: "文本", int: "数字", float: "数字", bool: "true/false",
              list: "数组", dict: "对象", type(None): "空"}

_KIND_EN = {str: "text", int: "a number", float: "a number", bool: "true/false",
            list: "an array", dict: "an object", type(None): "null"}

#: 入参没写对这一层以前只有中文：`lang=en` 时业务屏（复述句、追问句、note）都是英文，
#: 唯独 HTTP 400 那句仍是中文 —— 英文客户读到的是「英文屏 + 中文报错」。
#: 为什么做成常量表而不是把中文那句交给模型翻一次：**错误路径不该花钱**，
#: 而模型翻的句子会漂，同一类错在两次请求里长得不一样，对方没法照着写分支。
#: 表里没有的 type 仍回中文那句（新加一条自定义校验不需要回来补这张表，
#: 但稿子里要写清「没补的那几条在英文屏仍是中文」）。
_EN = {
    "prefix": "Invalid input: ",
    "sep": "; ",
    "missing": "Missing required field {name}",
    "too_long": "Field {name} is longer than the {limit}-character limit (this one: {used})",
    "empty": "Field {name} must not be empty",
    "too_short": "Field {name} is too short (at least {low} characters)",
    "list_too_short": "Field {name} has too few items ({need} expected, this one: {actual})",
    "list_too_long": "Field {name} has too many items (at most {limit}, this one: {actual})",
    "range_ge": "must not be less than",
    "range_le": "must not be greater than",
    "range": "Field {name} is out of range ({word} {bound}, this one: {raw})",
    "pattern": "Field {name} must be one of: {choices} (this one: {raw})",
    "format": "Field {name} is not in the agreed format (this one: {raw})",
    "parse": "Field {name} must be {want}; the value sent could not be read as one (this one: {raw})",
    "type": "Field {name} has the wrong type: expected {want}, this one is {got}",
    "custom": "Field {name} is not in the agreed format ({msg})",
}

#: 自定义校验（PydanticCustomError）那 12 条的英文写法，按 type 取，槽位来自同一条 ctx。
_CUSTOM_EN = {
    "clock_format": "time must be 24-hour HH:MM (e.g. 22:00, 08:00), two digits for hour "
                    "and minute; this one: {value}. For a window past midnight write "
                    "start > end, e.g. 22:00~08:00",
    "bbox_shape": "regions[].bbox must be [x1, y1, x2, y2] with x1 < x2 and y1 < y2, each "
                  "value between 0 and 1 (normalised to the whole frame, origin at the top "
                  "left); this one: {value}",
    "rule_region_blank": "regions must not contain an empty area name (use a name from "
                         "config.regions, or leave the whole field out)",
    "event_shape": "{field} contains labels that cannot be compared: {bad}. An event label "
                   "is a short phrase - at most {lim} characters for CJK, {words} words for "
                   "other scripts (e.g. \"person entering\"); it is not limited to a fixed list",
    "rule_limit": "config.{field} accepts at most {lim} rules per request (this one: {n} "
                  "after de-duplication). We neither drop the extra ones nor apply only the "
                  "first {lim} - send the rest in another request, or merge them on your side",
    "rule_list": "config.{field} must be an array; this one is {got}",
    "rule_shape": "config.{field}[{i}] must be either a string or an object with a label "
                  "(e.g. {\"label\": \"person appearing\", \"regions\": [area name]}); "
                  "this item is {got}",
    "rule_region_unknown": "\"{name}\" in config.{field}[{i}].regions is not one of the "
                           "areas in config.regions; use a name that was actually drawn, or "
                           "drop regions (then the rule covers the whole frame)",
    "watch_shape": "each watch_objects item is a short phrase - at most {c} characters for "
                   "CJK and {w} words for other scripts, not a whole sentence (use "
                   "focus_events for events)",
    "watch_limit": "watch_objects accepts at most {lim} items per request (this one: {n} "
                   "after de-duplication)",
    "region_too_long": "config.region is a hint appended to the prompt, at most {lim} "
                       "characters (this one: {n}); to describe geometry use regions",
    "region_limit": "regions accepts at most {lim} areas (this one: {n}). It is the same "
                    "limit the candidate-area endpoint uses; areas beyond it are not read",
}

#: pydantic 的类型名 → 英文说法（与 _TYPE_TEXT 同一批，漏一条就会在英文报文里冒出一句中文）
_TYPE_EN = {
    "string_type": "text", "list_type": "an array",
    "dict_type": "an object (key/value), not text or an array",
    "model_type": "an object (key/value), not text or an array",
    "model_attributes_type": "an object (key/value), not text or an array",
    "int_type": "an integer", "float_type": "a number", "bool_type": "true / false",
}
_PARSE_EN = {"float_parsing": "a number", "int_parsing": "an integer"}


def _kind(value: object, en: bool = False) -> str:
    return (_KIND_EN if en else _KIND_TEXT).get(type(value), type(value).__name__)


def _field(err: dict, en: bool = False) -> str:
    """``loc`` 去掉框架放的前缀（body/query/path/header），拼成调用方看得懂的名字。"""
    parts = [str(x) for x in (err.get("loc") or ()) if x not in ("body", "query", "path", "header")]
    return ".".join(parts) or ("request" if en else "请求")


def _en(key: str, **kw) -> str:
    """英文那一份只在 ``lang`` 判成英文时才取；取不到槽位值就把那一格留空，不报半句错。"""
    try:
        return _EN[key].format(**kw)
    except KeyError:
        return _EN[key]


def _describe(err: dict, en: bool = False) -> str:
    name = _field(err, en)
    t = err.get("type")
    ctx = err.get("ctx") or {}
    raw = err.get("input")
    if t == _MISSING or str(err.get("msg", "")).lower().startswith("field required"):
        return _en("missing", name=name) if en else f"缺少必要字段 {name}"
    if t == _TOO_LONG:
        # 框架那句是英文的 "String should have at most <N> characters"，直接抄进对客
        # 句子会让中文报文里冒出一句英文；上限和本次字数都报出来，改的人不用再数一遍。
        limit = ctx.get("max_length")
        if en:
            return _en("too_long", name=name, limit=limit,
                       used=f"{len(raw)} characters" if isinstance(raw, str) else "n/a")
        used = f"（本次 {len(raw)} 字）" if isinstance(raw, str) else ""
        return f"字段 {name} 超过 {limit} 字上限{used}"
    if t == _TOO_SHORT:
        # 同上，框架那句是英文的 "String should have at least 1 character"。这一类现在只有
        # 「必填格给了空串」用到（message、image_url、tags 的 text 都只设 min_length=1），所以说人话：
        # 空串不是「短」，是根本没填 —— 报成「至少 1 个字符」对方会以为自己填了但不够长。
        low = ctx.get("min_length") or 1
        blank = not (isinstance(raw, str) and raw.strip())
        if en:
            return _en("empty", name=name) if (low <= 1 and blank) \
                else _en("too_short", name=name, low=low)
        if low <= 1 and blank:
            return f"字段 {name} 不能为空"
        return f"字段 {name} 太短（至少 {low} 字）"
    if t == "too_short" and ctx.get("field_type") == "List":
        # bbox 只给了 3 个数这一类：框架那句是 "List should have at least 4 items …"。
        # 把「要几个、本次几个」都写出来，改的人不用回头数。
        if en:
            return _en("list_too_short", name=name, need=ctx.get("min_length"),
                       actual=ctx.get("actual_length"))
        return f"字段 {name} 个数不够（要 {ctx.get('min_length')} 个，本次 {ctx.get('actual_length')} 个）"
    if t == "too_long" and ctx.get("field_type") == "List":
        if en:
            return _en("list_too_long", name=name, limit=ctx.get("max_length"),
                       actual=len(raw or []))
        return f"字段 {name} 个数超了（上限 {ctx.get('max_length')} 个，本次 {len(raw or [])} 个）"
    if t in ("greater_than", "greater_than_equal", "less_than", "less_than_equal"):
        bound = ctx.get("ge", ctx.get("gt", ctx.get("le", ctx.get("lt"))))
        if en:
            return _en("range", name=name,
                       word=_en("range_ge" if t.startswith("greater") else "range_le"),
                       bound=bound, raw=raw)
        word = "不能小于" if t.startswith("greater") else "不能大于"
        return f"字段 {name} 超出范围（{word} {bound}，本次 {raw}）"
    if t == "string_pattern_mismatch":
        # 候选值从 pattern 里抽（^(?:high|mid|low)$ 这种），抽不出来就只说「取值不合约定」，
        # 不把正则原样吐给客户 —— 那等于让对方读我们的元字符。
        # 剥的顺序不能图省事用 strip("()")：那句对 `^(?:high|mid|low)$` 两头都剥不动
        # （首字符是 ^、尾字符是 $），剩下的 `(high` 与 `low)` 过不了 isalnum，
        # 11-24 第一版就是这么把「high / mid / low」报成了「只能填 mid」。
        inner = str(ctx.get("pattern") or "")
        for mark in ("^", "$", "(?:", "(", ")"):
            inner = inner.replace(mark, "")
        choices = [c.strip() for c in inner.split("|")
                   if c.strip() and c.isascii() and c.isalnum()]
        if en:
            return (_en("pattern", name=name, choices=" / ".join(choices), raw=repr(raw))
                    if choices else _en("format", name=name, raw=repr(raw)))
        if choices:
            return f"字段 {name} 只能填 {' / '.join(choices)}（本次 {raw!r}）"
        return f"字段 {name} 的写法不合约定（本次 {raw!r}）"
    if t in _PARSE_TEXT:
        if en:
            return _en("parse", name=name, want=_PARSE_EN[t], raw=repr(raw))
        return f"字段 {name} 要的是{_PARSE_TEXT[t]}，本次给的值读不成{_PARSE_TEXT[t]}（{raw!r}）"
    if t in _TYPE_TEXT:
        if en:
            return _en("type", name=name, want=_TYPE_EN[t], got=_kind(raw, en=True))
        return f"字段 {name} 类型不对：这一格要的是{_TYPE_TEXT[t]}，本次给的是{_kind(raw)}"
    # 走到这里的是**我方自定义校验**（PydanticCustomError）：它的 msg 本来就是写给客户看的中文，
    # 里面带着那条规则本身（时段要 HH:MM、框要 x1<x2 且 y1<y2、区域提示不超 200 字…）。
    # 这句兜底不能把 msg 换成「本次给的是什么类型」—— 那等于把规则删了，只留下类型。
    # 判据用「有没有中文」而不是列类型名：新加一条自定义校验不需要回来改这里。
    # lang=en 时先按 type 取那份英文写法（_CUSTOM_EN）；表里没有的就仍回中文那句 ——
    # 半句英文夹中文比整句中文更难读，但编一句没人写过的英文是拔高。
    msg = str(err.get("msg") or "")
    if en:
        twin = _CUSTOM_EN.get(str(t))
        if twin:
            try:
                msg = twin.format(**ctx)
            except KeyError:
                pass       # 槽位对不上就照原文发出去，不报半句拼坏的英文
        return _en("custom", name=name, msg=msg)
    if any("\u4e00" <= ch <= "\u9fff" for ch in msg):
        return f"字段 {name} 不合约定（{msg}）"
    return f"字段 {name} 不合约定（本次给的是{_kind(raw)}）"


def _wants_english(body: object) -> bool:
    """这一条 400 该不该用英文说：与业务屏同一把尺子 —— 先看 ``lang`` 那一格，
    没带就看这句话本身写的是什么文字（宏视不传 lang 是常态）。

    报文本身没解析成功、``body`` 是空的或不是对象时回中文 —— 那种情况下连对方想说什么
    都读不出来，不该猜语言。
    """
    if not isinstance(body, dict):
        return False
    from common import alarm_core as core

    raw = str(body.get("lang") or "").strip()
    if raw:
        return core.base_lang(core.lang_of(raw)) == "en"
    msg = body.get("message")
    return isinstance(msg, str) and core.base_lang(core.lang_of_text(msg)) == "en"


def envelope(exc: RequestValidationError) -> dict:
    """校验异常 → 失败信封。多条一次说全，不挑一条报。

    语言按这一条请求自己说（``_wants_english``）：不带 ``lang`` 时逐字节是今天那份中文，
    ``code`` 与状态码任何情况下都不动。
    """
    en = _wants_english(getattr(exc, "body", None))
    items = [_describe(e, en) for e in (exc.errors() or [])]
    if en:
        # 码前缀照旧要带：``fail_envelope`` 是从「CODE: 文案」里拆 code 的，
        # 少了这一截英文报文的 ``code`` 就成了 null —— 语言只换给人看的那一半。
        return ec.fail_envelope(
            f"{ec.FIELD_MISSING}: " + _EN["prefix"] + _EN["sep"].join(dict.fromkeys(items)),
            valuetype="json")
    return ec.fail_envelope(
        f"{ec.FIELD_MISSING}: 入参不符合约定：" + "；".join(dict.fromkeys(items)),
        valuetype="json",
    )


def _rewrite(spec: dict) -> None:
    """把每一路的 422 声明换成 400，并摘掉因此没人引用的框架错误模型。"""
    example = envelope_sample()
    for path in (spec.get("paths") or {}).values():
        for op in path.values():
            if not isinstance(op, dict):
                continue
            resp = op.get("responses")
            if not isinstance(resp, dict) or "422" not in resp:
                continue
            resp.pop("422")
            resp["400"] = {
                "description": "入参不符合约定（缺字段、类型不对或超长）：五键信封，"
                               "code=FIELD_MISSING，HTTP 400",
                "content": {"application/json": {"example": example}},
            }
    models = spec.get("components", {}).get("schemas", {})
    rest = str(spec)
    for name in ("HTTPValidationError", "ValidationError"):
        if name in models and f"#/components/schemas/{name}" not in rest:
            models.pop(name)


def envelope_sample() -> dict:
    """OpenAPI 里那条示例报文：形状取自真实翻译，字段值是占位演示。"""
    fake = RequestValidationError([{"type": "missing", "loc": ("body", "image_url"),
                                    "msg": "Field required", "input": {}}])
    return envelope(fake)


def install(app: FastAPI) -> None:
    """挂处理器 + 换 OpenAPI 声明。测试里自己 ``FastAPI()`` 时也要调一次，才和服务一致。"""
    async def _handler(request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(status_code=400, content=envelope(exc))

    app.add_exception_handler(RequestValidationError, _handler)

    base: Callable[[], dict] = app.openapi

    def openapi() -> dict:
        spec = base()
        _rewrite(spec)
        return spec

    app.openapi = openapi  # type: ignore[assignment]
