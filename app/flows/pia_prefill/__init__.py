# -*- coding: utf-8 -*-
"""表单预填写（pia_prefill）：材料 + 表单 → 每一问的结论、理由、出处、置信度。

三个能力里的第二颗，也是唯一一颗**必须看到材料原文**的：能力① 只看表单就能答「要不要走
评估」，这一颗要答的是「那五十八问各自填什么」。所以它的输入面比①多一条附件，输出面多
一整份逐问清单。

五步一条主链
-----------
``read_material`` 收单 + 把附件整成带位置的片段表 → ``extract_elements`` 一次调用抽完活动
要素 → ``plan_questions`` 从问题项表现算扇出形状 → ``answer_questions`` 分段并行逐问判定 →
``assemble_form`` 汇总。

规则/模型的分界在这里和①不一样：①里规则能判的绝不问模型，而这一颗**没有规则可问**——
「这一问材料里写没写、写的是哪个值」是纯检索任务。所以模型的活只有两件：抄取值、判结论；
第三件事「这句引用是不是真的在材料里」由程序逐字核（:func:`common.pia.pipeline.resolve_cite`），
核不过的那一条一律不进表单。方案里「预填可核对」靠的就是这一道，而不是 prompt 里那句
「请不要编造」。

输入的两条来路
-------------
``form`` 传整个表单实例（对象或 JSON 字符串都收），或者把 ``form_id`` / ``scenario`` /
``activity_type`` / ``answers`` / ``elements`` / ``attachments`` 平铺在提交体里；平台上传口
那个 ``file_id`` 也直接认。``attachments`` 收的是**引用**：上传件的 ``file_id``、内网下载
地址、``uploads/`` 下的本地路径、带 ``payload``/``base64`` 的对象，或者只有文件名（挡板期
的常态，记一条「没读到内容」继续走）。怎么变成字节见 :mod:`common.pia.material`。
"""
from .steps import build_flow

FLOW_META = {
    "name": "PIA 表单预填写",
    "description": "OA 表单 + 附件材料 → 活动要素抽取 → 逐问并行判定 → 出处逐字核验 → 预填清单（每问带结论/理由/出处/置信度）",
    "input": "json",
    "internal": True,  # 同 pia_necessity：本项目不接，只撤看板入口
    # 这里刻意不声明 "api"：理由同 ``pia_necessity`` —— 对外专属入口（/api/pia/*）建好之前，
    # 写了只会让编排台「接口示例」那一屏标成「入口写了但调不通」。
    #
    # 为什么是这十格：
    # ``form_id`` / ``scenario`` 回写时要定位到哪一个表单实例；``elements`` 是活动要素那几格
    # （只有出处逐字对上的值在里面）；``questions`` 是一问一行的预填清单，「能直接落的」和
    # 「要人写的」都看它的 ``status``，所以不再单独发 ``prefill`` / ``manual`` 两份投影 ——
    # 同一件事存两处迟早对不上；``summary`` 是那六个数（灰度期就盯 ``cite_ok_rate``）；
    # ``basis`` 是逐条依据那人话；``escalate`` / ``escalate_reason`` 说这一单要不要人看、
    # 为哪几件事；``knowledge`` 是吃了哪一版口径的留痕；``notice`` 是知识底座本身的警告。
    #
    # 不进回调的那些：附件每条的落点、送出/截断的段数、各组成败、token 账、两处假名化的
    # 记账、事实卡片里那些没人引用的键。它们照样落进步骤表，编排台「步骤全文」逐格可读。
    "output": {
        "node": "assemble_form",
        "fields": ["form_id", "scenario", "elements", "questions", "summary", "basis",
                   "escalate", "escalate_reason", "knowledge", "notice"],
    },
}

__all__ = ["build_flow", "FLOW_META"]
