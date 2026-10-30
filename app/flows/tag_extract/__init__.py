"""标签提取与总结流程（tag_extract）：一段销售对话 → 全部维度 + 全部总结标签。

原来是一份 3.1 万字 prompt 的单次调用，少维度、格式漂移都靠模型自觉；这里拆成
「切句编号 → 按组并行提取 → 核对表补齐 → 按标签并行总结 → 组装」，齐全性和格式由
程序保证，不合格的维度补「未提及」并在 quality 里记账。规则单一来源在
``dimensions.py``（维度、分组、标签定义）和 ``rules.py``（红线、校验、修复）——
分几组、出几个标签都由那份数据现场算，本文件里的描述也是。
"""
from .steps import build_flow
from .dimensions import counts

_n = counts()
FLOW_META = {
    "name": "标签提取与总结",
    "description": (
        f"对话 → 切句编号 → {_n['groups']} 组并行提取 → "
        f"{_n['dimensions']} 项核对表补齐 → {_n['summary_tags']} 个总结并行 → 组装"
    ),
    "input": "text",
    "api": "POST /api/ai/tags",
}

__all__ = ["build_flow", "FLOW_META"]
