# -*- coding: utf-8 -*-
"""PIA 知识底座的「结构示例」种子 —— 只验链路，不含任何业务口径。

为什么要有这一份，又为什么每一行都标 ``demo=1``
----------------------------------------------
11.10–11.14 规则冻结会之前，56–58 问的原文、判定口径、材料映射表、场景 6/8/15 择一
哪个放开、历史案例，都还在客户那边。没有这些真材料，三个能力的代码就只能对着空气写，
而对着空气写的代码没法证明它通。所以这里放一份**形状对、内容空**的种子：

- 问的**编号、主题分组、组内顺序、字段形状**是真的（方案里写了「每 6–8 问一组」）；
- 问的**原文、判定口径、材料映射、出处**一律留空或写成「槽位说明」，不替业务编；
- 每一行 ``demo=1``，``source_ref`` 都指向「待冻结会提供」这份材料名 ——
  :func:`common.pia_knowledge.readiness` 会据此报「现在生效的全是示例」。

场景编号 1 / 9（固定适用）和 6 / 8 / 15（择一）来自方案本身，属于已给的输入；那三个
择一场景在这里一律 ``enabled=0``，因为「首期只放开被确认的那一个」这个确认还没发生。

真材料到了怎么办
----------------
不碰这个文件。后台「知识底座」那屏导入客户的 Excel（问题项表 + 规则表 + 案例表），
推生效，``demo`` 列不填即为 0，:func:`common.pia_knowledge.readiness` 的示例警告自动
消失。这份种子的价值到那一刻就结束了，留在库里只为了随时能再验一次链路。
"""
from __future__ import annotations

from typing import Any

from common import pia_knowledge as pk

# 出处统一写这一句：导入界面和页面上都要能看出「这不是客户材料」。
TODO_REF = "结构示例 · 待 11.10–11.14 规则冻结会提供"

#: 方案里定死的五个场景编号；label 留空位，编号本身是客户材料给的事实。
SCENARIOS: list[dict[str, Any]] = [
    {
        "code": "1", "label": "场景 1（名称待冻结会填入）", "kind": pk.KIND_FIXED,
        "enabled": 1, "demo": 1, "source_ref": TODO_REF,
        "summary": "固定适用：只要走到 PIA 评估就一定命中这一条",
        # 决策树形状示例：全部命中才算命中场景。这里不放任何真实判据 ——
        # 条件用 op=llm，意思是「这一支程序判不了，必须问大模型」，
        # 正好用来验「规则判不了 → 语义兜底接手 → 置信度受限」那条链。
        "tree": {"all": [
            {"f": "meta.activity_type", "op": "nonempty",
             "why": "示例条件：活动类型得填出来"},
            {"f": "meta.scenario", "op": "llm",
             "q": "示例语义子问：本次活动是否属于场景 1 的描述范围（判据待冻结会）",
             "why": "示例：程序判不了，交给大模型"},
        ]},
    },
    {
        "code": "9", "label": "场景 9（名称待冻结会填入）", "kind": pk.KIND_FIXED,
        "enabled": 1, "demo": 1, "source_ref": TODO_REF,
        "summary": "固定适用：与场景 1 并列的另一条一定适用情形",
        "tree": {"all": [
            {"f": "meta.activity_type", "op": "nonempty", "why": "示例条件"},
        ]},
    },
] + [
    {
        "code": code, "label": f"场景 {code}（名称待冻结会填入）",
        "kind": pk.KIND_CHOICE, "enabled": 0, "demo": 1, "source_ref": TODO_REF,
        "summary": "择一适用：首期是否放开由冻结会确认，这里默认不纳入",
        "tree": {"all": [
            {"f": "meta.scenario", "op": "eq", "v": code, "why": "示例条件：走的是本场景"},
        ]},
    } for code in ("6", "8", "15")
]

#: 问题项：两组、每组 4 问，凑出方案里「每 6–8 问一组」的那一组规模。
#: 编号用 D1-1 这种带前缀的形态，业务真编号（1–58）导入时替换即可。
QUESTIONS: list[dict[str, Any]] = [
    {
        "qno": qno, "group_key": group, "group_label": label, "seq": seq,
        "text": f"【结构示例】{group} 第 {seq} 问的问题原文（待《PIA 表单模板》冻结会版）",
        "criteria": "",              # 判定口径：满足/不满足/不适用各是什么情形 —— 空着
        "materials": [],             # 材料映射：这一问要看哪几类材料 —— 空着
        "position": f"{group}-{seq}",
        "scenarios": [],             # 绑定哪个场景未定，留空 = 通用
        "required": 1, "demo": 1, "source_ref": TODO_REF,
    }
    for group, label, qnos in (
        ("G1", "主题组一（名称待定）", ("D1-1", "D1-2", "D1-3", "D1-4")),
        ("G2", "主题组二（名称待定）", ("D2-1", "D2-2", "D2-3", "D2-4")),
    )
    for seq, qno in enumerate(qnos, start=1)
]

RULES: list[dict[str, Any]] = [
    {
        # hard：规则引擎判。这一条只演示「比较式怎么写」，比的字段是事实卡片的形状。
        "rid": "DR-01", "label": "【结构示例】硬冲突形状演示：勾了是但没有对应材料",
        "kind": pk.RULE_HARD, "grade": pk.GRADE_REDLINE, "action": pk.ACTION_CONFLICT,
        "scenarios": [], "question_ids": ["D1-1"],
        "check": {"all": [
            {"f": "q.D1-1.satisfy", "op": "eq", "v": "是", "why": "示例：这一问答了是"},
            {"f": "attachments", "op": "nonempty", "why": "示例：却没带任何附件"},
        ]},
        "text": "示例规则：这一条不表达任何合规要求，只用来验证「确定性比较式命中 → "
                "标硬冲突 → 进风险视图」这一段链路。",
        "demo": 1, "source_ref": TODO_REF,
    },
    {
        # hard + 跨字段比较：证明 v_from（拿两个字段比）这条路真的走得通。
        "rid": "DR-02", "label": "【结构示例】跨字段比较形状演示：填的人数与名单条数",
        "kind": pk.RULE_HARD, "grade": pk.GRADE_ADVICE, "action": pk.ACTION_WARN,
        "scenarios": [], "question_ids": ["D1-2"],
        "check": {"all": [
            {"f": "doc.roster_count", "op": "gt", "v": 0, "why": "示例：名单抽得出条数"},
            {"f": "doc.declared_count", "op": "eq", "v_from": "doc.roster_count",
             "why": "示例：表单填的人数应等于名单条数"},
        ]},
        "text": "示例规则：跨字段比较（v_from）的写法样例，不含业务阈值。",
        "demo": 1, "source_ref": TODO_REF,
    },
    {
        # soft：交给大模型判的一档，只带正文，不带 check。
        "rid": "DR-03", "label": "【结构示例】语义审查形状演示：理由是否支撑结论",
        "kind": pk.RULE_SOFT, "grade": pk.GRADE_ADVICE, "action": pk.ACTION_WARN,
        "scenarios": [], "question_ids": ["D2-1"],
        "check": None,
        "text": "示例规则：第二级语义审查的槽位。真规则到位后这里写的是「理由阐述需要"
                "覆盖哪些点才算支撑住结论」，模型按它判并引用条款出处。",
        "demo": 1, "source_ref": TODO_REF,
    },
]

CASES: list[dict[str, Any]] = [
    {
        "case_id": "DC-001", "scenario": "1", "activity_type": "示例活动类型",
        "title": "【结构示例】历史案例的形状：要素 + 结论 + 理由",
        "facts": {"处理人数": "", "是否境外": "", "敏感信息": ""},
        "text": "示例案例正文（待客户同步过来的真实案例文本替换）：预审核的相似案例"
                "引用就是从这里取，取的是案例号而不是编造的条款。",
        "verdict": "after_fix", "reason": "示例理由：结论改判的依据写在评审记录里",
        "gold": 0, "demo": 1, "source_ref": TODO_REF,
    },
    {
        "case_id": "DC-002", "scenario": "9", "activity_type": "示例活动类型",
        "title": "【结构示例】另一条：用于验「场景筛不到时放宽一次」的取数路径",
        "facts": {}, "text": "示例案例正文。",
        "verdict": "rejected", "reason": "示例理由。",
        "gold": 0, "demo": 1, "source_ref": TODO_REF,
    },
]


async def seed(*, activate: bool = False, updated_by: str = "结构示例种子") -> dict[str, Any]:
    """把上面这几组写进库里，已存在的编号**跳过**（不覆盖业务导入的成果）。

    ``activate`` 默认关：种子落的是草稿，要不要让示例生效由人在维护屏点。端到端验证
    时要跑通三个能力，探针会显式传 ``activate=True`` —— 那种情况下读出来的口径全是
    示例，``readiness()`` 的 ``demo_only`` 会标成 True，报告里必须带上这一句。
    """
    plan = (("scenario", SCENARIOS), ("question", QUESTIONS),
            ("rule", RULES), ("case", CASES))
    out: dict[str, Any] = {"created": {}, "skipped": {}, "activated": 0}
    for kind, rows in plan:
        spec = pk.spec_of(kind)
        pk_field = spec["pk"]
        existing = set(await pk.all_keys(kind))
        created: list[str] = []
        skipped: list[str] = []
        for r in rows:
            key = str(r[pk_field])
            if key in existing:
                skipped.append(key)
                continue
            row = await pk.put(kind, r, updated_by=updated_by, refresh=False)
            created.append(key)
            if activate and spec["versioned"]:
                await pk.promote(kind, key, int(row["version"]),
                                 updated_by=updated_by, refresh=False)
                out["activated"] += 1
        out["created"][kind] = created
        out["skipped"][kind] = skipped
    await pk.load(force=True)
    out["demo_only"] = (await pk.readiness())["demo_only"]
    out["fingerprint"] = await pk.fingerprint()
    return out
