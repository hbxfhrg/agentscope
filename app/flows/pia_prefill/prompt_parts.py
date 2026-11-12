# -*- coding: utf-8 -*-
"""表单预填写的模型档位清单（只有运行参数，正文不开放分段）。

三处真打模型的地方，档位分开登记的理由各不相同：

``extract_elements``
    一次调用抽七个要素，送出去的是整份编号正文 —— 这条是**公共前缀**最值钱的一条：
    同一份材料在能力②③里会被读两次，正文不动、只有尾部不同，缓存命中率全看正文在前。
``answer_questions``
    一次任务里打 N 次（每 8 问一次），是全流程最贵的一格。抬档在这里抬一次 = 抬 N 次，
    所以默认档就该是便宜的那一档；真要抬，先想清楚是不是那 8 问需要。
``read_material``
    只在附件是图片时被 :mod:`common.pia_docs` 拿去认字（OCR/视觉），纯文本附件一次都不打。
    它单独登记是因为**能认字的档和能判合规的档往往不是同一族**：视觉模型普遍比同代文本
    模型弱一档，把三件事配成同一个名字，页面看着整齐，实际是把抽取也降到视觉档上了。

正文（那三段 system / user 提示词）留在 ``steps.py`` 里，要改走「节点相关方法」那页；
本模块只管「这一步打给哪个模型、开不开思考」。
"""
from common.node_runtime import RuntimeNodes

FLOW_TYPE = "pia_prefill"

_cfg = RuntimeNodes(
    FLOW_TYPE,
    [{"node": "read_material", "label": "材料认字（仅图片附件）",
      "desc": "附件是图片时用它认字；文档类附件走本地解析，一次都不打模型。"},
     {"node": "extract_elements", "label": "材料要素抽取",
      "desc": "一次调用抽完七个活动要素，每条带「编号 + 原句」。抽不到就整条不输出，"
              "程序按「材料里没写」处理，不许凭常识补。"},
     {"node": "answer_questions", "label": "逐项判定（每 8 问一次）",
      "desc": "按主题组分段并行，每组一次调用判完那几问。失败只废这一组，"
              "组内漏答的那几问进「需人工」清单。"}],
    flow_label="本流程模型调用的公共档",
    applies_label="认字 / 抽取 / 逐项判定三处",
    flow_desc="三处调用默认共用这一档，各自可以单独覆盖；逐项判定一次任务打 N 次，"
              "在这里抬档等于在 N 次上抬，先看完那几问是不是真的需要。",
    runtime_note="实测一份 6 千字材料 + 8 问的判定送出去约 1.2 万字，属于便宜的那一档；"
                 "灰度期按「出处成立率」决定要不要抬，而不是按模型报的置信度。",
)

FLOW_LABEL = "PIA 表单预填写"

nodes = _cfg.nodes
node_kind = _cfg.node_kind
spec_of = _cfg.spec_of
chain_of = _cfg.chain_of
parts_of = _cfg.parts_of
default_text = _cfg.default_text
validate = _cfg.validate
preview = _cfg.preview
node_model = _cfg.node_model
node_thinking = _cfg.node_thinking
resolved_runtime = _cfg.resolved_runtime
runtime_chain = _cfg.runtime_chain
runtime_note = _cfg.runtime_note

llm_args = _cfg.llm_args
