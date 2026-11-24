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
状态码回 400。``code`` 一律 ``FIELD_MISSING`` —— 入参**超长**（如 ``message`` 超过
200 字）也走这一格：同一句「这次请求没写对，改对了重推就好」，为它单开一行码等于让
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


def _kind(value: object) -> str:
    return _KIND_TEXT.get(type(value), type(value).__name__)


def _field(err: dict) -> str:
    """``loc`` 去掉框架放的前缀（body/query/path/header），拼成调用方看得懂的名字。"""
    parts = [str(x) for x in (err.get("loc") or ()) if x not in ("body", "query", "path", "header")]
    return ".".join(parts) or "请求"


def _describe(err: dict) -> str:
    name = _field(err)
    t = err.get("type")
    ctx = err.get("ctx") or {}
    raw = err.get("input")
    if t == _MISSING or str(err.get("msg", "")).lower().startswith("field required"):
        return f"缺少必要字段 {name}"
    if t == _TOO_LONG:
        # 框架那句是英文的 "String should have at most 200 characters"，直接抄进对客
        # 句子会让中文报文里冒出一句英文；上限和本次字数都报出来，改的人不用再数一遍。
        limit = ctx.get("max_length")
        used = f"（本次 {len(raw)} 字）" if isinstance(raw, str) else ""
        return f"字段 {name} 超过 {limit} 字上限{used}"
    if t == _TOO_SHORT:
        # 同上，框架那句是英文的 "String should have at least 1 character"。这一类现在只有
        # 「必填格给了空串」用到（message、image_url 都只设 min_length=1），所以说人话：
        # 空串不是「短」，是根本没填 —— 报成「至少 1 个字符」对方会以为自己填了但不够长。
        low = ctx.get("min_length") or 1
        if low <= 1 and not (isinstance(raw, str) and raw.strip()):
            return f"字段 {name} 不能为空"
        return f"字段 {name} 太短（至少 {low} 字）"
    if t == "too_short" and ctx.get("field_type") == "List":
        # bbox 只给了 3 个数这一类：框架那句是 "List should have at least 4 items …"。
        # 把「要几个、本次几个」都写出来，改的人不用回头数。
        return f"字段 {name} 个数不够（要 {ctx.get('min_length')} 个，本次 {ctx.get('actual_length')} 个）"
    if t == "too_long" and ctx.get("field_type") == "List":
        return f"字段 {name} 个数超了（上限 {ctx.get('max_length')} 个，本次 {len(raw or [])} 个）"
    if t in ("greater_than", "greater_than_equal", "less_than", "less_than_equal"):
        bound = ctx.get("ge", ctx.get("gt", ctx.get("le", ctx.get("lt"))))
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
        if choices:
            return f"字段 {name} 只能填 {' / '.join(choices)}（本次 {raw!r}）"
        return f"字段 {name} 的写法不合约定（本次 {raw!r}）"
    if t in _PARSE_TEXT:
        return f"字段 {name} 要的是{_PARSE_TEXT[t]}，本次给的值读不成{_PARSE_TEXT[t]}（{raw!r}）"
    if t in _TYPE_TEXT:
        return f"字段 {name} 类型不对：这一格要的是{_TYPE_TEXT[t]}，本次给的是{_kind(raw)}"
    # 走到这里的是**我方自定义校验**（PydanticCustomError）：它的 msg 本来就是写给客户看的中文，
    # 里面带着那条规则本身（时段要 HH:MM、框要 x1<x2 且 y1<y2、区域提示不超 200 字…）。
    # 这句兜底不能把 msg 换成「本次给的是什么类型」—— 那等于把规则删了，只留下类型。
    # 判据用「有没有中文」而不是列类型名：新加一条自定义校验不需要回来改这里。
    msg = str(err.get("msg") or "")
    if any("\u4e00" <= ch <= "\u9fff" for ch in msg):
        return f"字段 {name} 不合约定（{msg}）"
    return f"字段 {name} 不合约定（本次给的是{_kind(raw)}）"


def envelope(exc: RequestValidationError) -> dict:
    """校验异常 → 失败信封。多条一次说全，不挑一条报。"""
    items = [_describe(e) for e in (exc.errors() or [])]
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
