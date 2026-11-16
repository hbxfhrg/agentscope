"""统一返回结构 —— 全工程唯一的结果信封。

适用范围：
    - 流水线步骤返回（flow/steps.py 的每一步）
    - API 响应（api/ 下所有端点的对外返回）
    - 以后工具调用、后台任务结果等，也沿用此结构

字段固定四个：
    ok        执行结果（True/False）
    valuetype 结果类型（text / json / object / list ...，方便下游按类型处理）
    data      返回值（业务数据；失败时默认 None）
    error     出错信息（成功时为 None）

``data`` 在失败时默认还是空的，但 :meth:`Result.fail` 允许带一份：模型打了三遍都没出合规
结果，钱是三遍真花掉的，返回体却因为 ``ok=False`` 整个被丢掉，这笔支出就永远落不到账上。
带出去的只有记账这一类小东西（token 数），不是把半成品结果当成功往外发 —— 判成功的
仍然是 ``ok``，下游按 ``ok`` 分支的代码一行都没变。

第五个 ``code`` 是**可选**的，只在失败且能归进文档 §5.4.4.5 那七类异常时才出现（码表见
:mod:`common.error_codes`）。为什么可选而不是必填：这四格是全工程通用的形状，流程内部
的步骤结果、任务表的 ``error`` 字符串列都没有码这一列；而且 ``to_dict()`` 多一格就会让
``flows.engine._unwrap`` 认不出「这是一份步骤结果」，下游取 data 的地方全跟着变。所以
``code`` 为空时根本不出现在字典里，成功响应也一保持原样，只有对外失败信封带它。

用法：
    Result.success(data, valuetype="json")   # 成功
    Result.fail("出错信息")                  # 失败
    Result.fail("模型响应超时", code="MODEL_TIMEOUT")
    ok_envelope({...})                       # API 层直接返回信封 dict
"""
from dataclasses import dataclass
from typing import Any

RESULT_KEYS = {"ok", "valuetype", "data", "error"}


@dataclass
class Result:
    ok: bool = True                # 执行结果
    valuetype: str = "object"      # 结果类型
    data: Any = None               # 返回值
    error: str | None = None       # 出错信息
    code: str | None = None        # 机器可读错误码（见 common.error_codes，可为空）

    @classmethod
    def success(cls, data: Any = None, valuetype: str = "object") -> "Result":
        return cls(ok=True, valuetype=valuetype, data=data, error=None)

    @classmethod
    def fail(cls, error: str, valuetype: str = "object",
             code: str | None = None, data: Any = None) -> "Result":
        return cls(ok=False, valuetype=valuetype, data=data, error=error, code=code)

    def to_dict(self) -> dict:
        d = {
            "ok": self.ok,
            "valuetype": self.valuetype,
            "data": self.data,
            "error": self.error,
        }
        if self.code is not None:
            d["code"] = self.code
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Result":
        """从 dict 还原（比如从存储/网络读回）。"""
        return cls(
            ok=bool(d.get("ok", False)),
            valuetype=d.get("valuetype", "object"),
            data=d.get("data"),
            error=d.get("error"),
            code=d.get("code"),
        )


# ---- API 层便捷函数：直接返回信封 dict ----

def billed(usage: dict | None) -> dict:
    """失败信封里那格记账：``{"usage": …}``，给 :meth:`Result.fail` 的 ``data`` 用。

    单独一个函数是因为这一步在两条值守流程里出现六次，六处都手写 ``{"usage": usage}``
    的话，「失败也要带账」这条约定就散成了六个可能写歪的地方。空桶照原样出去（``{}``
    = 打出去了但网关没回 usage），不给 0：0 次是「确实没打模型」，那是另一件事。
    """
    return {"usage": usage or {}}


def ok_envelope(data: Any = None, valuetype: str = "object") -> dict:
    return Result.success(data, valuetype).to_dict()


def fail_envelope(error: str, valuetype: str = "object",
                  code: str | None = None, data: Any = None) -> dict:
    return Result.fail(error, valuetype, code, data).to_dict()
