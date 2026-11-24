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


def _field(err: dict) -> str:
    """``loc`` 去掉框架放的前缀（body/query/path/header），拼成调用方看得懂的名字。"""
    parts = [str(x) for x in (err.get("loc") or ()) if x not in ("body", "query", "path", "header")]
    return ".".join(parts) or "请求"


def _describe(err: dict) -> str:
    name = _field(err)
    if err.get("type") == _MISSING or str(err.get("msg", "")).lower().startswith("field required"):
        return f"缺少必要字段 {name}"
    if err.get("type") == _TOO_LONG:
        # 框架那句是英文的 "String should have at most 200 characters"，直接抄进对客
        # 句子会让中文报文里冒出一句英文；上限和本次字数都报出来，改的人不用再数一遍。
        limit = (err.get("ctx") or {}).get("max_length")
        raw = err.get("input")
        used = f"（本次 {len(raw)} 字）" if isinstance(raw, str) else ""
        return f"字段 {name} 超过 {limit} 字上限{used}"
    if err.get("type") == _TOO_SHORT:
        # 同上，框架那句是英文的 "String should have at least 1 character"。这一类现在只有
        # 「必填格给了空串」用到（message、image_url 都只设 min_length=1），所以说人话：
        # 空串不是「短」，是根本没填 —— 报成「至少 1 个字符」对方会以为自己填了但不够长。
        low = (err.get("ctx") or {}).get("min_length") or 1
        raw = err.get("input")
        if low <= 1 and not (isinstance(raw, str) and raw.strip()):
            return f"字段 {name} 不能为空"
        return f"字段 {name} 太短（至少 {low} 字）"
    return f"字段 {name} 不合约定（{err.get('msg')}）"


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
