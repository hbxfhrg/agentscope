# -*- coding: utf-8 -*-
"""模型主导的拆解：让 Agent 自己查清单、逐格提交、被拦下就当场改对。

分工是两层，这一层只换「怎么拿到改动」，不换「改动能不能生效」：

* ``prompt_parser`` —— 清单投影（``targets``）、三道闸（``_check_row`` / ``_check_param``）、
  草稿字段协议（edits / blocked / params / notes 那几堆）、生效与退回（``apply`` / ``revert``）。
  这里全部复用，一行没重写；草稿表、确认界面、生效接口都不知道改动是模型逐格提交上来的。
* 本模块 —— 把「一次把 221 个格子的 JSON 全背出来」换成「模型按需用工具查、按格提交，
  校验不过的原因立刻回灌给它」。

为什么要换成 agent（实测：标签提取、5,466 字那份业务提示词）：

1. **一次调用是个黑盒**：35,165 入 / 3,596 出（其中思考 3,582）、186 秒，界面上除了转圈
   什么都给不出来。改成多轮之后每一格都是一次可命名的动作（读了哪格、提了哪格、为什么
   被拦下），进度就是这些动作本身，不用另编一套假的「处理中」。
2. **拦下的那几条以前只能丢掉**：整份 JSON 里某一条没过 ``validate()``，以前进 ``blocked``
   等人重贴一次；现在拦下原因就是模型的下一步输入，它改一版再来，同一笔钱里多拿到几条
   能用的改动。
3. **清单不再整份塞进上下文**：7.2 万字的格子清单以前每次全量进 prompt（3.5 万入 token
   里绝大部分是清单）。``list_slots`` 只给一行索引（ref／所属步骤／格子名／现值字数／
   开头 46 字），``read_slot`` 按需取全值 —— 模型只读它真要改的那几格。

三道闸一条没松：出处仍与 ``raw`` 逐字比对、ref 仍只能来自 ``parts_of()`` 投影、正文仍过
流程自己的 ``validate()``；档位（模型、思考开关）依旧拒改；生效仍要人点，``apply()`` 的
二次校验照旧。agent 只让「拆」这一步会自我修正，没让任何一道闸变得可以被说服。
"""
from __future__ import annotations

import inspect
import json
import time
from typing import Any, Callable

from common import prompt_parser as pp

MAX_EDITS = pp.MAX_EDITS
MAX_RAW_CHARS = pp.MAX_RAW_CHARS

DEFAULT_MAX_ITERS = 20   # 一轮 = 一次模型答复（一轮可以并行发好几个工具），不是「一格一轮」
LIST_LIMIT = 60          # 一次索引最多回这么多行，剩下的靠 keyword/node 收窄
HEAD_CHARS = 46          # 索引里现值的开头多少字：够认出是哪一格，不够抄成 content
MAX_NOTES = 40
UNSOURCED_STRIKES = 2    # 出处连拒两次后按「无出处」收下（界面默认不勾），别让它死循环
ARGS_EXCERPT = 90        # 进度行里引用正文的长度
# token 账的键名与 llm_client.add_usage 完全一致（prompt/completion/total/cached/reasoning/
# model/calls）：草稿表、界面、成本对照读的都是同一套账，不该因为换了拆法就多一套字段。

# 工具返回里被拦下的固定开头。实测 ERROR 状态的 ToolChunk 到了 OpenAI 兼容口只剩 tool 角色
# 的正文（wire 上没有「这是错误」的标记），模型只能靠这句话本身判断「这次没成、下次怎么改」，
# 所以每条拒绝都必须自解释：先说没记上，再说原因，最后说下一步动作。
_ERR = "被拦下："


class PromptAgentError(RuntimeError):
    """agent 跑不起来（模型档缺 key）——和「跑完了但没拆出改动」是两回事。"""


def _head(text: str, n: int = HEAD_CHARS) -> str:
    """现值开头若干字（空白压成一格）：够认出是哪一格，不够抄成 content。"""
    t = " ".join((text or "").split())
    return t[:n] + ("…" if len(t) > n else "")


# ---------------------------------------------------------------------------
# 会话：工具的唯一真相所在
# ---------------------------------------------------------------------------
class _Session:
    """一次解析的全部中间状态；工具是它上面的方法，草稿最后由它拼。

    刻意不做成「模型回一坨 JSON、最后一次性校验」：那样校验只能等到头，拦下的那条就丢了。
    这里每次 ``propose_*`` 当场过 ``_check_row`` / ``_check_param``，通过才进 ``accepted``。
    """

    def __init__(self, flow_type: str, raw: str, *, mod,
                 on_event: Callable | None = None):
        self.flow_type = flow_type
        self.raw = raw
        self.mod = mod
        self.raw_norm = pp._norm(raw)
        self.targets = pp.targets(mod)
        self.reserved = pp._reserved(mod)
        self.on_event = on_event
        self.t0 = time.monotonic()

        self.accepted: dict[str, dict[str, Any]] = {}          # ref -> 通过的 edit（重提覆盖）
        self.accepted_params: dict[str, dict[str, Any]] = {}   # name -> 通过的 param
        self.rejected: dict[str, dict[str, Any]] = {}          # key -> 最后一次被拦下的整行
        self.strikes: dict[str, int] = {}                      # key -> 出处被拒次数
        self.notes: list[dict[str, Any]] = []
        self.log: list[dict[str, Any]] = []
        self.tool_calls = 0
        self.reads_without_submit = 0
        self.finish_refused = False
        self.finished = False
        self.finish_summary = ""

    # -- 进度 ---------------------------------------------------------------
    @property
    def secs(self) -> float:
        return time.monotonic() - self.t0

    def _nudge(self) -> str:
        """读了三格还没交过任何东西时追加的一句提醒。

        实测（12 轮那次）模型的默认行为是「把清单翻完再说」，而翻清单的轮数是要花钱的；
        这一句把它的默认行为掰回「边查边交」。
        """
        if self.accepted or self.accepted_params or self.notes:
            return ""
        if self.reads_without_submit < 3:
            return ""
        return ("你已经读了 %d 格却一条都没提交。轮数有限：现在就从最匹配的那一格开始 "
                "propose_edit（同一轮可以并行提交多格），其余要求走 note_need。"
                % self.reads_without_submit)

    async def emit(self, kind: str, text: str, **fields: Any) -> None:
        """吐一行进度。回调写库抖一下只丢这一行，不能把已经花出去的钱带崩。"""
        line = {"kind": kind, "text": text, "secs": round(self.secs, 1), **fields}
        self.log.append(line)
        if self.on_event is None:
            return
        try:
            res = self.on_event(line)
            if inspect.isawaitable(res):
                await res
        except Exception as exc:  # pragma: no cover - 取决于 DB
            print(f"[prompt_agent] 进度回调失败（不影响解析）: {exc}", flush=True)

    def writable(self) -> list[dict[str, Any]]:
        """可写正文格子（按 ``nodes()`` 先后），档位不在里面。"""
        return [v for v in self.targets.values() if not v["runtime"]]

    # -- 查清单 -------------------------------------------------------------
    async def list_slots(self, node: str = "", keyword: str = "",
                         limit: int = LIST_LIMIT) -> str:
        """列出这条流程可以改的正文格子（只给索引，全值要用 read_slot 取）。

        Args:
            node (str):
                只看某个步骤的格子，填步骤 id（形如 "dim:1672"）；留空 = 全部步骤。
            keyword (str):
                按关键词筛，比对 ref、步骤名、格子名和现值正文；留空 = 不筛。
            limit (int):
                最多回多少行，默认 40。
        """
        self.tool_calls += 1
        rows = self.writable()
        runtime_skipped = len(self.targets) - len(rows)
        kw = pp._norm(keyword)
        if node:
            rows = [v for v in rows if v["node"] == node.strip()]
        if kw:
            rows = [v for v in rows
                    if kw in pp._norm(f"{v['ref']} {v['node_label']} "
                                      f"{v['part_label']} {v['current']}")]
        shown = rows[:max(1, int(limit))]
        out = [{
            "ref": v["ref"], "step": v["node_label"], "slot": v["part_label"],
            "goes_to": v["scope"] or "field", "max_chars": v["max_chars"],
            "chars": len(v["current"]), "head": _head(v["current"]),
        } for v in shown]
        await self.emit("list", f"查格子索引：命中 {len(rows)} 个，回前 {len(out)} 行",
                        matched=len(rows))
        self.reads_without_submit += 1
        payload: dict[str, Any] = {
            "total_writable": len(self.writable()),
            "matched": len(rows),
            "shown": len(out),
            "more": max(0, len(rows) - len(out)),
            "model_slots_excluded": runtime_skipped,
            "note": "档位（哪个模型、开不开思考）不在清单里，改它一律被拒；"
                    "取全值和写法规矩用 read_slot；收窄用 keyword= 或 node=",
            "slots": out,
        }
        nudge = self._nudge()
        if nudge:
            payload["nudge"] = nudge
        return json.dumps(payload, ensure_ascii=False)

    async def read_slot(self, ref: str) -> str:
        """取一个格子的现值与写法规矩（改哪格就先读哪格）。

        Args:
            ref (str):
                格子引用，从 list_slots 的结果里整段抄过来，形如 "dim:1672::values"。
        """
        self.tool_calls += 1
        hit = self.targets.get(ref)
        if hit is None:
            await self.emit("reject", f"读格子失败：{ref} 不在清单里", ref=ref)
            return (_ERR + "这个格子名不在清单里。格子名只能从 list_slots 的结果里抄，"
                           "不能自己拼；先用 keyword= 按业务词查一次。")
        if hit["runtime"]:
            await self.emit("reject", f"读格子失败：{ref} 是模型档位", ref=ref)
            return (_ERR + "这一格是模型档位（哪个模型、开不开思考），解析不改档位 —— 换档由人"
                           "在总览层那一行自己点。这条要求请用 note_need 记下给人看。")
        await self.emit("read", f"读格子：{hit['node_label']} · {hit['part_label']}"
                               f"（现值 {len(hit['current'])} 字）", ref=ref)
        self.reads_without_submit += 1
        payload = {
            "ref": ref, "step": hit["node_label"], "slot": hit["part_label"],
            "goes_to": hit["scope"] or "field", "whole_template": hit["whole"],
            "max_chars": hit["max_chars"], "chars": len(hit["current"]),
            "source": hit["source"], "hint": hit["hint"],
            "must_keep": hit["must_keep"], "optional": hit["optional"],
            "applies_to": hit["applies_label"], "current": hit["current"],
        }
        nudge = self._nudge()
        if nudge:
            payload["nudge"] = nudge
        return json.dumps(payload, ensure_ascii=False)

    # -- 提交改动 -----------------------------------------------------------
    async def propose_edit(self, ref: str, content: str, quote: str,
                           why: str = "") -> str:
        """提交某一格的完整新正文；服务端当场按这条流程自己的规矩校验。

        Args:
            ref (str):
                格子引用，从 list_slots 抄，形如 "dim:1672::values"。
            content (str):
                这一格的完整新正文（整段替换，不是补丁、不是 diff）。
            quote (str):
                业务原文里逐字出现过的一句话（不超过 400 字），这条改动的出处。
            why (str):
                一句话说清为什么这么改。
        """
        self.tool_calls += 1
        r = pp._check_row(self.mod, self.targets,
                          {"ref": ref, "content": content, "quote": quote, "why": why},
                          self.raw_norm)
        key = f"edit:{r.get('ref') or ref}"
        label = r.get("label") or ref
        if r.get("_blocked"):
            self.rejected[key] = r
            await self.emit("reject", f"提交被拦下：{label} —— {r.get('error')}",
                            ref=ref, error=r.get("error") or "")
            return (_ERR + f"「{label}」这次没记上，原因：{r.get('error')}。按这个原因把 "
                           "content 改一版再调用一次 propose_edit；确实落不进格子的要求改用 "
                           "note_need，不要原样重交。")
        if r.get("unsourced"):
            n = self.strikes[key] = self.strikes.get(key, 0) + 1
            if n <= UNSOURCED_STRIKES:
                self.rejected[key] = r
                await self.emit("reject", f"出处对不上：{label}（第 {n} 次）",
                                ref=ref, quote=(quote or "")[:ARGS_EXCERPT])
                return (_ERR + f"出处引文在业务那份原文里逐字找不到，「{label}」这次没记上"
                               f"（第 {n}/{UNSOURCED_STRIKES} 次）。把 quote 换成原文里真实"
                               "出现过的一句话再来一次；引不出出处就说明这条是你自己加的，"
                               "请用 note_need 记下或直接别提。")
            # 两次都引不出来：收下并标「无出处」，界面上默认不勾 —— 信息留给人判断，
            # 但不给它第三第四次机会，否则这一格会一直占着轮数反复试。
        if len(self.accepted) >= MAX_EDITS and r["ref"] not in self.accepted:
            self.rejected[key] = {**r, "_blocked": True,
                                  "error": f"一次最多改 {MAX_EDITS} 个格子，这条排在外面"}
            await self.emit("reject", f"提交被拦下：{label} —— 超出 {MAX_EDITS} 格上限",
                            ref=ref)
            return (_ERR + f"这次已经记了 {MAX_EDITS} 格，「{label}」没地方落。"
                           "请只保留业务明确要求的那些，其余用 note_need 记下。")
        again = r["ref"] in self.accepted
        self.accepted[r["ref"]] = r
        self.rejected.pop(key, None)
        self.strikes.pop(key, None)
        marks = ""
        if again:
            marks += "〔改口：覆盖上一次提交〕"
        if r.get("unsourced"):
            marks += "〔无出处，界面上默认不勾〕"
        if r.get("needs_materialize"):
            marks += "〔丢了公共块，生效的人要再明确一次字面化〕"
        await self.emit("accept", f"记下改动：{label} {r['chars']} 字{marks}",
                        ref=r["ref"], chars=r["chars"], accepted=len(self.accepted))
        head = f"已记下「{label}」：{r['chars']} 字（改前 {len(r['before'])} 字）。"
        if r.get("needs_materialize"):
            return head + "注意：这一格丢了 must_keep 里的某个占位符，程序按「写成自己的文字」" \
                          "处理，生效时还要人单独勾一次字面化。"
        if r.get("unsourced"):
            return head + "注意：这条按「原文里找不到出处」收下，界面上默认不勾 —— 只有业务" \
                          "确实说过这句话才留着。"
        if again:
            return head + "这一格你重写过，已用这一次的版本。"
        return head

    async def propose_param(self, name: str, value: str, quote: str,
                            label: str = "", note: str = "") -> str:
        """提交一个具名变量（正文里 ``{名字}`` 那种）的新值或新变量。

        Args:
            name (str):
                变量名，必须和正文里写的完全一致。
            value (str):
                变量的新值。
            quote (str):
                业务原文里逐字出现过的一句话，这条取值的出处。
            label (str):
                给人看的中文名。
            note (str):
                一句话说清这个值用在哪、为什么是这个值。
        """
        self.tool_calls += 1
        r = pp._check_param(self.flow_type,
                            {"name": name, "value": value, "quote": quote,
                             "label": label, "note": note},
                            self.raw_norm, self.reserved)
        key = f"param:{r.get('name') or name}"
        shown = f"变量「{name}」"
        if r.get("_blocked"):
            self.rejected[key] = r
            await self.emit("reject", f"提交被拦下：{shown} —— {r.get('error')}",
                            name=name, error=r.get("error") or "")
            return (_ERR + f"{shown} 这次没记上，原因：{r.get('error')}。改对名称或取值再试"
                           "一次；正文里没用到这个变量就不要新建。")
        if r.get("unsourced"):
            n = self.strikes[key] = self.strikes.get(key, 0) + 1
            if n <= UNSOURCED_STRIKES:
                self.rejected[key] = r
                await self.emit("reject", f"出处对不上：{shown}（第 {n} 次）", name=name)
                return (_ERR + f"{shown} 的出处引文在业务原文里逐字找不到"
                               f"（第 {n}/{UNSOURCED_STRIKES} 次）。换成原文里真实出现过的一句"
                               "话再提交，或者别提这条。")
        if len(self.accepted_params) >= MAX_EDITS and name not in self.accepted_params:
            self.rejected[key] = {**r, "_blocked": True,
                                  "error": f"一次最多改 {MAX_EDITS} 条改动"}
            return _ERR + f"这次的改动条数已经用满，{shown} 没地方落。"
        again = name in self.accepted_params
        self.accepted_params[name] = r
        self.rejected.pop(key, None)
        self.strikes.pop(key, None)
        await self.emit("accept", f"记下变量：{name} = {_head(r['value'], 40)}"
                                 + ("（改口）" if again else ""),
                        name=name, accepted=len(self.accepted_params))
        verb = "新建" if r.get("creates") else "改值"
        out = f"已{verb} {shown}：{r['value']}。"
        if r.get("before"):
            out += f"改前是「{r['before']}」。"
        if r.get("unsourced"):
            out += "（这条原文里没有出处，界面默认不勾）"
        return out

    async def note_need(self, quote: str, need: str) -> str:
        """记下一条「落不进可配格子、要改流程代码」的要求（不写任何配置）。

        Args:
            quote (str):
                业务原文里对应的那句话。
            need (str):
                这件事需要改流程的哪一步、改成什么样。
        """
        self.tool_calls += 1
        if len(self.notes) >= MAX_NOTES:
            return _ERR + f"说明已记满 {MAX_NOTES} 条，这条没地方落，请合并同类要求。"
        row = {"quote": str(quote or "")[:pp.MAX_QUOTE_CHARS],
               "need": str(need or "")[:600]}
        self.notes.append(row)
        await self.emit("note", f"落不进格子：{_head(row['need'], ARGS_EXCERPT)}",
                        notes=len(self.notes))
        return f"已记下第 {len(self.notes)} 条说明（本工具不改流程代码，它只进草稿给人看）。"

    async def finish(self, summary: str = "") -> str:
        """收尾：声明这份草稿拆完了，可以交给人确认。

        Args:
            summary (str):
                一两句说明改了什么、还有什么没落到格子上。
        """
        self.tool_calls += 1
        if not (self.accepted or self.accepted_params or self.notes):
            if not self.finish_refused:
                # 空草稿收尾：拦一次。轮数用尽那次实测就是这么收的尾 —— 一句「拆完了」
                # 但业务那份要求一条都没处理，界面上读起来和「业务没提要求」一模一样。
                self.finish_refused = True
                await self.emit("reject", "收尾被拦下：这一版一条改动、一条说明都没有")
                return (_ERR + "这份草稿现在空空如也：0 格改动、0 个变量、0 条说明。业务那份"
                               "原文里的要求不可能一条都落不进格子。请先按步骤目录定位并提交"
                               "至少一格（list_slots 用 keyword= 业务用词），或者把落不进格子"
                               "的要求逐条 note_need，再调用 finish。")
        self.finished = True
        self.finish_summary = str(summary or "")[:600]
        await self.emit("finish",
                        f"拆解结束：{self.finish_summary or '（无补充说明）'}"
                        f"，共 {len(self.accepted)} 格 / {len(self.accepted_params)} 个变量"
                        f" / {len(self.notes)} 条说明",
                        accepted=len(self.accepted),
                        accepted_params=len(self.accepted_params),
                        notes=len(self.notes))
        return "已收尾。这份草稿只等人确认，还没有生效。"

    # -- 草稿 ---------------------------------------------------------------
    def build_doc(self) -> dict[str, Any]:
        """已通过的提案 → 草稿：界面、草稿表与 ``apply`` 认的那几堆（edits / blocked / params / notes）。

        ``blocked`` 收的是「试过但最后一次没通过」的那些行：拦下原因模型自己在下一步就读到了，
        留给人看是因为「这条业务要求试过、落不进格子」这件事本身，就是人要判断的信息。
        """
        return {"edits": list(self.accepted.values()),
                "blocked": list(self.rejected.values()),
                "params": list(self.accepted_params.values()),
                "notes": list(self.notes),
                "unsourced": sum(1 for e in self.accepted.values() if e.get("unsourced"))
                + sum(1 for p in self.accepted_params.values() if p.get("unsourced")),
                "needs_materialize": sum(1 for e in self.accepted.values()
                                         if e.get("needs_materialize"))}


# ---------------------------------------------------------------------------
# 装配：模型 + 工具 + 那一轮循环
# ---------------------------------------------------------------------------
def _contents(t: dict[str, dict[str, Any]]) -> str:
    """步骤目录（每步一行：id、名字、几个格子、用在哪儿）。

    放进系统提示而不是给一个 ``list_steps`` 工具：实测模型没有目录时会拿 keyword 反复试错
    —— 一次解析连发 6 次 ``list_slots``、十二轮全花在找路上，一格都没提交。目录是固定
    前缀、进缓存，写在这里几乎不要钱。
    """
    rows: dict[str, dict[str, Any]] = {}
    for v in t.values():
        if v["runtime"]:
            continue
        cur = rows.setdefault(v["node"], {"label": v["node_label"], "n": 0,
                                          "applies": v["applies_label"]})
        cur["n"] += 1
    return "\n".join(
        f"- {node}「{c['label']}」：{c['n']} 个格子"
        + (f"（用在：{c['applies']}）" if c["applies"] else "")
        for node, c in rows.items())


def _system_text(t: dict[str, dict[str, Any]], flow_name: str) -> str:
    """给 agent 的规矩：不含清单本体（清单在工具里按需取），只讲怎么干活、什么不能干。"""
    writable = sum(1 for v in t.values() if not v["runtime"])
    return f"""你是流程提示词配置的拆解执行者。这条流程「{flow_name}」有 {writable} 个可写\
正文格子，分布在下面这些步骤里；格子的 ref、现值、写法规矩都不在你脑子里 —— 一切从工具里查。

【步骤目录】（ref 一律是「步骤id::格子名」，具体格子用 list_slots 取）
{_contents(t)}

干活顺序，按这个来，不要反过来：
1. 把业务那份原文拆成一条条**要求**（心里拆即可，不用输出清单）；
2. 对每一条要求：``list_slots(keyword=业务用词)`` 定位 → 只 ``read_slot`` 最像的那一两格 → \
**同一轮里就把它 ``propose_edit`` 提交**。定位不到就写进 ``note_need``，不要接着换词找；
3. 具名变量（正文里 ``{{名字}}`` 那种）的新值走 ``propose_param``，不要塞进 ``content``；
4. 全部要求处理完调用 ``finish`` 收尾。收尾前不用长篇解释你打算干什么。

轮数是有预算的，一次模型答复只推进一次，所以：
- **同一轮里并行提交多格**：读完三格就在这一轮发三次 ``propose_edit``，不要一格等一轮。
- 不要普查。两百多个格子全读一遍既不可能也没用 —— 业务没要求改的格子本来就不该动。
- 读了却没交 = 这一轮白花。每次 ``read_slot`` 之后，要么提交这一格，要么说清为什么不改它。

硬规矩（程序逐条校验，不接受说服）：
- ``content`` 是这一格的**完整新正文**，整段替换；不是「在原文上加一句」，也不是 diff。
- ``quote`` 必须能在业务那份原文里逐字找到（不超过 400 字）。引不出处的会被退回，连拒两次\
后按「无出处」收下并在界面上默认不勾 —— 那不是过关。
- ``must_keep`` 里的花括号是程序往里填内容的槽位，``content`` 里必须原样保留。
- ``hint`` 是这一格的写法规矩（值域一行一个、必须含某个取值这种），程序用它校验，规矩没\
满足的那一条存不进去；被拦下就按原因改一版再交，不要原样重交。
- 模型档位、思考开关、分组、并行度、判定逻辑都不在格子里：提了也是被拒，该走 ``note_need``。
- 业务没要求改的格子一条都别提。宁可少改 —— 你没被要求改的格子被改了，没人看得出是你干的。"""


def _task_text(raw: str) -> str:
    return (f"业务给的提示词如下（{len(raw)} 字），把它翻译成对格子的改动：\n\n"
            f"<<<\n{raw}\n>>>")


def _allow(why: str):
    from agentscope.permission import PermissionBehavior, PermissionDecision

    # 每个工具都要显式 ALLOW：没给 permission 的 FunctionTool 默认 ASK，实测会**静默停在
    # 等人确认**，连 ReplyEndEvent 都不发 —— 挂在 SSE 上的那条流就永远等不到收尾帧。
    return PermissionDecision(behavior=PermissionBehavior.ALLOW, message=why)


def _make_toolkit(sess: _Session):
    from agentscope.tool import FunctionTool, Toolkit

    return Toolkit(tools=[
        FunctionTool(sess.list_slots, permission=_allow("编排台内的只读查询"),
                     is_read_only=True),
        FunctionTool(sess.read_slot, permission=_allow("编排台内的只读查询"),
                     is_read_only=True),
        FunctionTool(sess.propose_edit, permission=_allow("只写进这份草稿，不生效")),
        FunctionTool(sess.propose_param, permission=_allow("只写进这份草稿，不生效")),
        FunctionTool(sess.note_need, permission=_allow("只写进这份草稿，不生效")),
        FunctionTool(sess.finish, permission=_allow("只收尾，不写库")),
    ])


def _build_model(name: str, secs: float, bucket: dict[str, Any]) -> Any:
    """按设置中心那一档拼一个流式的 OpenAI 兼容模型，并把 token 账接回我们的桶。

    超时吃 ``PROMPT_PARSE_TIMEOUT_SECS`` 而不是库默认：多轮循环里每一轮是一次独立调用，
    兜 600 秒等于「一次解析能吊半小时」。库自己的 ``max_retries`` 压到 1 —— 重试由这个
    agent 的循环负责（它看得见拦下原因，会改内容），传输层原样重发只会把同一份上下文再付一遍。
    """
    from agentscope.credential import OpenAICredential
    from agentscope.model import OpenAIChatModel

    from common import llm_client

    api_key = llm_client.get_api_key()
    if not api_key:
        raise PromptAgentError("DASHSCOPE_API_KEY 未设置（启动服务前请 set/export 该环境变量）")
    base = llm_client.DASHSCOPE_BASE_URL.removesuffix("/chat/completions")
    extra = {"enable_thinking": False} if llm_client.accepts_thinking_switch(name) else None
    # 关思考是这一层的判断：同一个 prompt 实测关 12 秒 / 开 92~137 秒，而「查清单 → 逐格
    # 提交 → 按原因改」要的是照规矩办事，不是长考；多轮把这一差乘了十几遍。想换回来改
    # PROMPT_PARSE_MODEL 那一档即可（设置中心，热生效）。
    model = OpenAIChatModel(
        credential=OpenAICredential(api_key=api_key, base_url=base),
        model=name,
        stream=True,
        max_retries=1,
        client_kwargs={"timeout": secs},
        extra_body=extra,
    )
    return model, _attach_usage_spy(model, bucket)


def _attach_usage_spy(model: Any, bucket: dict[str, Any]) -> bool:
    """把这个**实例**的 openai client 包一层，将每次响应的 usage 记进我们的桶。

    为什么要包：库的 ``ChatUsage`` 只有 input/output/cached 三个数（``src/agentscope/model/
    _model_usage.py:10``），``completion_tokens_details.reasoning_tokens`` 在它那里没有落点，
    「这一笔思考花了多少」就丢了 —— 而这一层将来要和人写的那版比成本，账必须和
    ``llm_client.chat_completion`` 同字段。装不上（库改了结构）就回 False，改用事件里的
    三个数兜底；不为记账把整次解析带崩。
    """
    from common import llm_client

    try:
        orig = model.client.chat.completions.create
    except Exception:
        return False

    def record(raw_usage: Any, model_name: Any) -> None:
        if not raw_usage:
            return
        data = raw_usage if isinstance(raw_usage, dict) else _dump(raw_usage)
        if data:
            llm_client.add_usage(bucket, {"usage": data, "model": model_name})

    async def create(*args: Any, **kwargs: Any):
        res = await orig(*args, **kwargs)
        if not kwargs.get("stream"):
            record(getattr(res, "usage", None), getattr(res, "model", None))
            return res

        async def wrap(stream):
            async for chunk in stream:
                record(getattr(chunk, "usage", None), getattr(chunk, "model", None))
                yield chunk

        class _Wrapped:
            def __init__(self, inner):
                self._inner = inner

            async def __aenter__(self):
                return wrap(await self._inner.__aenter__())

            async def __aexit__(self, *exc):
                return await self._inner.__aexit__(*exc)

            def __aiter__(self):
                return wrap(self._inner)

        return _Wrapped(res)

    model.client.chat.completions.create = create
    return True


def _dump(obj: Any) -> dict[str, Any]:
    try:
        return obj.model_dump()
    except Exception:
        return {}


async def _run_agent(sess: _Session, *, model_name: str, system: str, task: str,
                     max_iters: int, secs: float,
                     bucket: dict[str, Any]) -> dict[str, Any]:
    """跑那一轮 react 循环，把事件翻成进度行；返回跑了几轮、为什么收的尾。

    单独一个函数是为了让单测整段换掉它（假模型自己调工具）——三道闸与草稿装配都在
    ``_Session`` 里，和库无关。
    """
    from agentscope.agent import Agent
    from agentscope.agent import ReActConfig
    from agentscope.message import UserMsg

    model, spy = _build_model(model_name, secs, bucket)
    agent = Agent(name="prompt_editor", system_prompt=system, model=model,
                  toolkit=_make_toolkit(sess), react_config=ReActConfig(max_iters=max_iters))
    await sess.emit(
        "start", f"开始拆解：可写正文 {len(sess.writable())} 格"
                 f"（另有 {len(sess.targets) - len(sess.writable())} 个档位不动），"
                 f"模型 {model_name}，最多 {max_iters} 轮",
        slots=len(sess.writable()), max_iters=max_iters, model=model_name)
    meta: dict[str, Any] = {"model_calls": 0, "iters": 0, "finished_reason": "",
                            "final_text": "", "usage_via_spy": spy}
    tally = {"input": 0, "output": 0, "cached": 0}
    stream = agent.reply_stream(UserMsg(name="user", content=task),
                                yield_final_msg=True)
    try:
        async for evt in stream:
            name = type(evt).__name__
            if name == "ModelCallEndEvent":
                meta["model_calls"] += 1
                tally["input"] += int(getattr(evt, "input_tokens", 0) or 0)
                tally["output"] += int(getattr(evt, "output_tokens", 0) or 0)
                tally["cached"] += int(getattr(evt, "cache_input_tokens", 0) or 0)
                await sess.emit("model",
                                f"第 {meta['model_calls']} 轮模型答完：入 "
                                f"{getattr(evt, 'input_tokens', 0)} / 出 "
                                f"{getattr(evt, 'output_tokens', 0)}"
                                f"（缓存命中 {getattr(evt, 'cache_input_tokens', 0) or 0}）",
                                call=meta["model_calls"],
                                # 每一行都带上「走到这一行时一共花了多少」：进度是逐行写的，
                                # 读的人只有拿到累计数才知道这一轮比上一轮又烧了多少。
                                used_in=tally["input"], used_out=tally["output"],
                                used_cached=tally["cached"])
            elif name == "ToolCallStartEvent":
                await sess.emit("tool", f"模型要用工具：{getattr(evt, 'tool_call_name', '')}",
                                tool=getattr(evt, "tool_call_name", ""))
            elif name in ("ReplyEndEvent", "ExceedMaxItersEvent"):
                meta["finished_reason"] = str(getattr(evt, "finished_reason", "") or name)
            elif hasattr(evt, "get_text_content"):
                meta["final_text"] = (evt.get_text_content() or "")[:600]
            if sess.finished:
                # finish 收到就不再往下走：让模型再发一遍「我干完了」的正文要把整份上下文
                # 重发一次，那一次的钱没有任何产出。
                meta["finished_reason"] = meta["finished_reason"] or "completed_by_finish_tool"
                break
    finally:
        try:
            await stream.aclose()
        except Exception:  # pragma: no cover - 收尾失败不影响已拿到的草稿
            pass
    if not bucket.get("calls"):
        # spy 没装上（库改了结构）也要有账：用事件里那三个数兜一份，reasoning 拿不到就缺。
        bucket.update({"prompt": tally["input"], "completion": tally["output"],
                       "total": tally["input"] + tally["output"],
                       "cached": tally["cached"], "calls": meta["model_calls"],
                       "model": model_name})
    meta["iters"] = int(getattr(getattr(agent, "state", None), "cur_iter", 0) or 0)
    return meta


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
async def parse(flow_type: str, raw: str, *, mod, flow_name: str = "",
                model: str | None = None, max_iters: int = DEFAULT_MAX_ITERS,
                on_event: Callable | None = None) -> dict[str, Any]:
    """让模型自己把这份提示词拆成草稿。只产草稿，一个字都不写进生效表。

    回的是 ``build_doc`` 那套字段（多 ``iters`` / ``log`` / ``agent`` 几项），所以草稿表、
    确认界面、``apply`` / ``revert`` 都不需要知道改动是怎么拿到的。
    """
    raw = (raw or "").strip()
    err = pp.precheck(raw, mod)
    if err:
        return {"ok": False, "error": err, "called": False}
    sess = _Session(flow_type, raw, mod=mod, on_event=on_event)
    # 哪一档模型、等多久：设置项怎么读、为什么兜 300 秒，只在 prompt_parser 那两处说一次。
    picked = model or await pp._parse_model()
    secs = await pp._parse_timeout()
    system = _system_text(sess.targets, flow_name or flow_type)
    bucket: dict[str, Any] = {}
    try:
        meta = await _run_agent(sess, model_name=picked, system=system,
                                task=_task_text(raw), max_iters=max_iters,
                                secs=secs, bucket=bucket)
    except PromptAgentError as exc:
        await sess.emit("error", f"拆解没开始：{exc}")
        return {"ok": False, "error": str(exc), "called": False, "model": picked}
    except Exception as exc:
        detail = str(exc).strip() or type(exc).__name__
        await sess.emit("error", f"拆解中断：{detail}（已等 {sess.secs:.0f} 秒）")
        # 中断前已经过闸的那些格是真花了钱的，但不能当一份完整草稿交出去 —— 半途而废的
        # 草稿会让人以为业务那份要求都看过了。所以只随错误带上 partial，供界面说明走到哪。
        return {"ok": False, "error": f"拆解中断：{detail}（已等 {sess.secs:.0f} 秒）",
                "called": True, "model": picked, "usage": bucket,
                "attempts": int(bucket.get("calls") or 0),
                "tool_calls": sess.tool_calls,
                "partial": sess.build_doc(), "log": sess.log}

    doc = sess.build_doc()
    doc.update(ok=True, model=bucket.get("model") or picked, usage=bucket,
               attempts=meta.get("model_calls"), raw_chars=len(raw),
               system_chars=len(system), agent="react",
               finished_reason=meta.get("finished_reason"),
               iters=meta.get("iters"), tool_calls=sess.tool_calls,
               finish_summary=sess.finish_summary, log=sess.log)
    if "exceed" in str(meta.get("finished_reason") or "").lower():
        await sess.emit("warn", f"轮数用尽（{max_iters} 轮）才收的尾，只记下 "
                              f"{len(doc['edits'])} 格 —— 业务那份里没被处理的要求，"
                              "可能不止「落不进格子」那些")
        doc["log"] = sess.log
    doc["rendered"] = pp.render_doc(doc, flow_name or flow_type)
    return doc
