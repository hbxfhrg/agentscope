# -*- coding: utf-8 -*-
"""PIA 业务域：知识底座、材料读解、预填/必要性/预审流水线。

放在 ``common/pia`` 而不是摊平在 ``common`` 顶层，是因为这七份文件只服务三条 PIA 流程
（``flows/pia_necessity`` / ``pia_prefill`` / ``pia_prereview``），彼此是一套、对外互不依赖；
接口层与报警那两条链路一份都不 import。包内模块的依赖方向：

    seed → knowledge → docs → material
                  ↘ pipeline → review

``seed`` 只被测线用来灌「结构示例」，不含业务口径（理由见它自己的模块文档）。
"""
