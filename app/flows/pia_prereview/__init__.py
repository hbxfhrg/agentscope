# -*- coding: utf-8 -*-
"""合规预审核（pia_prereview）：已填表单 + 材料 + 整改后的二次回传 → 预审报告。

三个能力里的第三颗，也是唯一一颗**审的是别人填好的答案**的：能力① 判「要不要走评估」，
能力② 产出一份还没填的答案，这一颗问的是「表单上已经填的那一条，材料撑不撑得住」。

两级审查，一条都不许少
---------------------
第一级 ``hard_check`` 是规则引擎比字段（人数对不对得上名单条数、勾了「是」有没有对应材料），
一次模型都不打，要求是「零漏报」——所以报告里每条规则都有一行落点，包括没命中的那些。
第二级 ``semantic_review`` 每 8 问一次调用，判的是三态（成立 / 不成立 / 判不了），
外加逐字核验的出处、引用条文编号和历史案例编号。

**风险等级不在模型那一格。** 对外只有 ``risk_advice``（低/中/高，由
:func:`common.pia_review.overall_advice` 按固定阶梯算）和一句「预审建议，最终以人工审批
结论为准」；``risk_level`` 这一格根本不存在，定级权留给合规人员（方案原话是人工可一键
「采纳 / 不采纳 / 改判」，采纳数据回流标注集）。

整改后的二次回传
---------------
``base_task_id`` 传上一条**预审**任务的 task_id，配合 ``form_id`` 一致、知识指纹一致、材料
内容指纹一致、该问的答复没变这四个条件，只重跑受影响的那几问，其余沿用旧结论并标
``reused``。用不了的条件不静默降级：基线是别的能力的、没跑成、跨租户、表单实例对不上，
四种都在 ``load_baseline`` / ``read_material`` 当场报出来 —— 调用方以为复用了而实际全量
重跑，是笔看不见的钱；而跨表单复用旧结论是一条会写进评审记录的错。

输入的两条来路
-------------
``form`` 传整个表单实例（对象或 JSON 字符串都收），或把 ``form_id`` / ``scenario`` /
``activity_type`` / ``answers`` / ``elements`` / ``attachments`` 平铺在提交体里。
``answers`` 是这一条的主角（人已填的那两列），一空就当场红。附件传引用（``file_id`` /
下载地址 / 本地路径 / 带 payload 的对象 / 只有文件名）；二次回传常常不再带材料，
此时回看基线那一份，报告里 ``material_from`` 会写明审的是哪一份。
"""
from .steps import build_flow

FLOW_META = {
    "name": "PIA 合规预审核",
    "description": "已填表单 + 材料 → 第一级确定性检查（零漏报）+ 第二级语义审查（三态判定 + 出处逐字核验）→ 风险建议与表单位置索引；带 base_task_id 时只重审受影响的那几问",
    "input": "json",
    "internal": True,  # 同 pia_necessity：本项目不接，只撤看板入口
    # 这里刻意不声明 "api"：理由同 ``pia_necessity`` —— 对外专属入口（/api/pia/*）建好之前，
    # 写了只会让编排台「接口示例」那一屏标成「入口写了但调不通」。
    #
    # 为什么是这十五格：
    # ``form_id`` / ``scenario`` 回写时要定位到哪一个表单实例；``risk_advice`` 是这一单的
    # 风险建议档，永远和 ``disclaimer`` 成对出现（报告会被转发、被贴进评审记录，那句话跟着
    # payload 走才不会在转发路上丢掉）；``hard_rules`` 是第一条腿的全部落点（命中/不命中/
    # 判不了都在，缺一条就是漏报）；``soft_rules`` 只给编号、名字、分级和出处，正文不回 ——
    # 报告带着 rid，人要正文去知识底座那一行看，把正文抄进 58 张卡的回执等于同一句话在
    # 一份 payload 里出现 N+1 遍；``cards`` 是一问一行的预审清单，「哪些要人看」由 ``status``
    # 筛，不再另发 risk / manual 两份清单；``risk_view`` 按表单位置收指针和计数，正文一律从
    # ``cards`` / ``hard_rules`` 里取；``summary`` 是那几个数（灰度期盯 ``cite_ok_rate`` 和
    # ``hard_unknown``）；``basis`` 把两级压成人话逐条；``escalate`` / ``escalate_reason``
    # 说这一单要不要人看、为哪几件事；``knowledge`` 是吃了哪一版口径的留痕；``notice`` 是
    # 知识底座本身的警告；``incremental`` 说这次是全量还是增量、沿用了哪条任务的哪几问。
    #
    # 不进回调的那些：附件每条的落点、送出/截断的段数、各组成败、被剔除的假编号、token 账、
    # 假名化的记账、事实卡片里那些没人引用的键。它们照样落进步骤表，编排台「步骤全文」逐格可读。
    "output": {
        "node": "assemble_report",
        "fields": ["form_id", "scenario", "risk_advice", "disclaimer", "hard_rules",
                   "soft_rules", "cards", "risk_view", "summary", "basis", "escalate",
                   "escalate_reason", "knowledge", "notice", "incremental"],
    },
}

__all__ = ["build_flow", "FLOW_META"]
