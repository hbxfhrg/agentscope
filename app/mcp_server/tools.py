"""四个工具的定义：参数映射 + 一次自调用 + 一小段 JSON 文本回给 Agent。

这一层刻意不认识 PIA：``form`` 那一格是什么字段、判定要几步、结果里哪几格给客户看，
工具一概不管 —— 它只把受理接口回的东西收下来，取它需要的那几格。所以这里不许出现
``from common import ...`` 或 ``from flows import ...``（有测试当场盯着），否则
「线上改了口径、MCP 这一份还按旧的答」就成了第二份事实。

三条能力对外只有两种节奏，和方案里那份接口清单一一对应：

* 必要性判断要**当场拿结论**，所以提交时带 ``wait_secs``，跑完再接结果那一格；
* 预填写和预审核是几分钟的量级，提交只回 ``task_id``，调用方自己轮
  ``get_task_result``；
* 结果永远走 ``GET /api/ai/tasks/{id}/result`` —— 和 OA 回调体里那份 ``result``
  是同一个函数算出来的，两边不会漂。
"""
import json
from typing import Any

import httpx
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError

from .selfcall import SelfCallError, call_json

#: 对外发出的四个工具名（顺序即 ``tools/list`` 的顺序）。
TOOL_NAMES = ("judge_pia_necessity", "prefill_pia_form",
              "prereview_compliance", "get_task_result")

#: 必要性判断那一趟最多等多久。上限由受理接口把关（``wait_secs`` 不许超过 120），
#: 这里只给一个「一次调用尽量当场拿到结论」的默认值。
_JUDGE_WAIT_SECS = 90

#: 三条能力各自的流程 key（受理接口 ``type`` 那一格）。
_FLOW_JUDGE, _FLOW_PREFILL, _FLOW_PREREVIEW = ("pia_necessity", "pia_prefill",
                                               "pia_prereview")

_SUBMIT_HINT = "提交已受理：结果用同一个 task_id 调 get_task_result 取。"

# 这一句同时管两种「这趟没结果」：还在跑（再问一次）和已经炸了（别看结果，看 error）。
# 分成两条按 status 挑要在这里重写一遍任务状态机，那是受理接口那一层的事实。
_NO_RESULT_HINT = ("这一趟没拿到结果。status 还是排队 / 执行中就用同一个 task_id 调 "
                   "get_task_result 再取一次；已是 failed / cancelled 就按任务详情里"
                   "的 error 那一格处理，再问也不会有结果。")

_FORM_DOC = """OA 表单实例那份 JSON，原样交给流程，本工具不解释它的字段。

受理侧认的顶层键：``form_id``（表单实例 ID）、``scenario``、``activity_type``、
``answers``（人已填的结论 + 理由）、``elements``（活动要素）、``attachments``
（材料引用：``file_id`` / 下载地址 / 本地路径 / 带 payload 的对象）。键名写错不会在
这里报错 —— 流程第一步会写明哪一格没收到。"""

_JUDGE_DESC = _FORM_DOC + """

要不要做 PIA：当场给结论（是 / 否 / 判不了）、命中了哪几个场景、每条判据的依据，
以及这一单要不要人看。跑不完 ``wait_secs`` 就回 ``status`` + 一句怎么办，不硬等。"""

_PREFILL_DESC = _FORM_DOC + """

预填写评估表单：活动要素抽取 + 逐问判定 + 出处逐字核验，几分钟的量级。这一趟只回
``task_id``，那份一问一行的预填清单靠 ``get_task_result`` 取。"""

_PREREVIEW_DESC = _FORM_DOC + """

对已填的表单做合规预审，两条腿：确定性规则比字段（要求零漏报，命中/不命中/判不了
每条都有一行落点）+ 大模型逐问语义审查（三态判定，出处对不上原文的那条按不成立算）。
``base_task_id`` 传上一条**预审**任务的 task_id 即增量重审：只有改过的那几问重跑，
其余沿用上一份卡，回执里 ``incremental`` 那一格写明沿用了谁、重审了哪几问。"""

_RESULT_DESC = """取一条任务的结果：``status`` + 那份对外契约（回调体里的同一份）。

没跑完也照样回话 —— ``result`` 是空的、``status`` 还是排队 / 执行中，要不要再问一次由
调用方按 ``status`` 定。本工具不排队、不重试、不代替你等；任务不存在或不属于这把钥匙
回「任务不存在」。"""


def _api_key(ctx: Context) -> str:
    """调用方带进 MCP 的那把钥匙，原样转给受理接口。

    认不认、算哪家，全在 :mod:`api._auth`；这里连「钥匙缺失」都不判 —— 全局密钥没配
    时匿名调用本来就放行，替它下个结论就是越界。
    """
    request = getattr(getattr(ctx, "request_context", None), "request", None)
    if request is None:
        return ""
    return (request.headers.get("x-api-key")
            or request.query_params.get("api_key") or "")


def _text(payload: Any) -> str:
    """工具的统一出口：一段缩进好的 JSON 文本。

    不开 ``structuredContent``：那份和 ``content[0].text`` 是同一条消息写两遍，
    一次预审核回执里有几十张卡，翻倍的不是字节是钱。
    """
    return json.dumps(payload, ensure_ascii=False, indent=2, default=str)


async def _ask(method: str, path: str, **kwargs: Any) -> dict:
    """一次自调用，把「受理接口答错了」翻成 SDK 认的那种失败。

    ``ToolError`` 之外的一概异常，官方 SDK 会当成崩了：客户端只收到
    ``Error executing tool <名字>``，原文留在服务端日志里。那不是这里要的 ——
    401（钥匙不对）、404（任务不存在）、400（请求体不合格）对 Agent 是三件要
    分别处理的事，得让它读到那句话才能改。网络/超时也按「预料的失败」算：
    自调用打的是同进程的路由，真打不通是服务本身出问题了，同样要让调用方看见。
    """
    try:
        return await call_json(method, path, **kwargs)
    except (SelfCallError, httpx.HTTPError) as exc:
        raise ToolError(str(exc)) from exc


async def _start(flow_type: str, form: dict, dedupe_key: str, api_key: str,
                 *, wait_secs: float = 0) -> dict:
    """``POST /api/ai/tasks`` 那一趟：拼请求体、发出去、回信封里的 ``data``。"""
    input_: dict[str, Any] = dict(form or {})
    body: dict[str, Any] = {"type": flow_type, "input": input_,
                            "wait_secs": wait_secs}
    if dedupe_key:
        # 幂等键是受理接口自己的那一格（数据库级唯一索引）。Agent 侧的重试最容易把
        # 同一单跑两遍、双份钱，所以这里把它透出去；填不填、填什么由调用方定。
        body["dedupe_key"] = dedupe_key
    return await _ask("POST", "/api/ai/tasks", json_body=body,
                      api_key=api_key, timeout=wait_secs + 30)


async def _result(task_id: str, api_key: str, timeout: float) -> dict:
    return await _ask("GET", f"/api/ai/tasks/{task_id}/result",
                      api_key=api_key, timeout=timeout)


def _submitted(data: dict) -> dict:
    """受理接口那三十一格里只留取件要用的四格。

    其余（attempt、priority、回调状态码、各步预览……）是排障面的东西，照样在任务表和
    看板上，不该甩给 Agent。
    """
    return {k: data.get(k) for k in ("task_id", "flow_type", "status", "reused")}


def build_server():
    """装配并返回那个 ``MCPServer``（``build_mcp_app`` 用它起 HTTP 面）。"""
    from mcp.server.mcpserver import MCPServer

    server = MCPServer(
        name="pia-compliance",
        version="1",
        instructions=(
            "个人信息保护影响评估（PIA）的三条能力：判断这次要不要做评估、把评估表"
            "预填一遍、对已填的表单做合规预审。\n"
            "judge_pia_necessity 当场给结论；prefill_pia_form 和 prereview_compliance "
            "提交后只回一个 task_id，结果靠 get_task_result 取。\n"
            "三份结果都是「建议 + 逐条依据」，不是终局结论：定级和采纳由合规人员做，"
            "每条判定都带着材料里的出处，对不上原文的那条会被程序判为不成立。"),
    )

    @server.tool(name="judge_pia_necessity", title="判断这次要不要做 PIA",
                 structured_output=False, description=_JUDGE_DESC)
    async def judge_pia_necessity(form: dict, ctx: Context,
                                  wait_secs: int = _JUDGE_WAIT_SECS,
                                  dedupe_key: str = "") -> str:
        api_key = _api_key(ctx)
        brief = await _start(_FLOW_JUDGE, form, dedupe_key, api_key,
                             wait_secs=wait_secs)
        out = await _result(str(brief.get("task_id") or ""), api_key,
                            wait_secs + 30)
        if not out.get("result"):
            out["hint"] = _NO_RESULT_HINT
        return _text(out)

    @server.tool(name="prefill_pia_form", title="预填写 PIA 表单",
                 structured_output=False, description=_PREFILL_DESC)
    async def prefill_pia_form(form: dict, ctx: Context,
                               dedupe_key: str = "") -> str:
        brief = await _start(_FLOW_PREFILL, form, dedupe_key, _api_key(ctx))
        return _text({**_submitted(brief), "hint": _SUBMIT_HINT})

    @server.tool(name="prereview_compliance", title="合规预审（已填表单 + 材料）",
                 structured_output=False, description=_PREREVIEW_DESC)
    async def prereview_compliance(form: dict, ctx: Context,
                                   base_task_id: str = "",
                                   dedupe_key: str = "") -> str:
        input_ = dict(form or {})
        if base_task_id:
            input_["base_task_id"] = base_task_id
        brief = await _start(_FLOW_PREREVIEW, input_, dedupe_key, _api_key(ctx))
        return _text({**_submitted(brief), "hint": _SUBMIT_HINT})

    @server.tool(name="get_task_result", title="取一条任务的结果",
                 structured_output=False, description=_RESULT_DESC)
    async def get_task_result(task_id: str, ctx: Context) -> str:
        return _text(await _result(task_id, _api_key(ctx), 30))

    return server
