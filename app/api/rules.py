"""AI 值守 —— 已保存规则的写口与读口（H5 设置界面那颗「保存设置」真正落库）。

为什么单开一对接口，而不是让页面去调 :file:`/api/ai/intent`
----------------------------------------------------------
配置对话那一路的「已保存」是**流程跑完的那一步**：``confirm_save`` 的步骤正文落在
``flow_task_steps`` 上，它回答的是「这条流程跑到哪了」。而 H5 底下那颗按钮是另一条入口
—— 客户不打字，在界面上逐项点齐（关注/勿扰/时段/生效日/检测区域）再保存。要走对话那个口
就得先造一条挂起的任务、再发一句「确认」让引擎续跑，那是为了写一行数据而跑一遍流程编排，
而且这一趟没有新信息可抽。所以这里只做一件事：把界面确认过的那份配置**照形状校验一遍、写进
``flow_alarm_rules``、按会话读回来**。

没有并行模型：入参吃的是接口一 ``current`` 那一格的同一个类（:class:`api.intent.CurrentConfig`
= 接口二 ``config`` + ``scene``/``image_size``），形状闸门（坏框、超长标签、超过 8 块、
时段最多 3 段、生效日值域）与对客契约**同一把尺子**，写库前先过
:func:`common.alarm_core.merge_draft` 再取 :func:`common.alarm_core.outward_config` ——
库里那一行与接口回的 ``config`` 是同一份东西。
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field, model_validator
from pydantic_core import PydanticCustomError

from ._auth import require_feature, tenant_id_of
from . import _rate as rate
from .intent import CurrentConfig
from common import alarm_rules as store
from common import error_codes as ec

router = APIRouter()


class RuleSaveRequest(BaseModel):
    #: 界面上这份已确认的配置。用接口一那个类而不是在这儿重声明一遍字段：
    #: 两处各写一套的话，早晚会有一边收得下、另一边 400。
    config: CurrentConfig = Field(
        description="要保存的那份配置，形状与 ``/api/ai/intent`` 的 ``current`` / 接口二的 "
                    "``config`` 完全一致：scene / focus_events / mute_events / mute_abstract / "
                    "time_ranges / days / region / regions（+ image_size）。"
                    "形状闸门同一把尺子，不合格的那一份**不会进库**。")
    session_id: Optional[str] = Field(
        default=None, max_length=32,
        description="这一条挂在哪个会话上（界面重载后按它查回已存的规则）。"
                    "不传也能存，只是读不回来")
    lang: Optional[str] = Field(
        default=None, max_length=8,
        description="这一屏用的是哪种语言（只记进库、不参与判定；复述句存的是中文底稿，"
                    "外语屏读的那一版由调用方按 config 现算）")
    source: str = Field(
        default="h5", max_length=16,
        description="这一条从哪个入口存的，只用来分来源统计（``h5`` = 设置界面那颗按钮）")

    @model_validator(mode="after")
    def _something_to_save(self):
        """三格全空 = 存一条永远不会响的规则，当场 400。

        界面那颗按钮在没有关注也没有勿扰时本来就不给点，这一刀是接口上的同一判据
        （:func:`common.alarm_rules.is_blank`）：直接敲接口的人拦不住按钮的禁用态。
        """
        if store.is_blank(self.config.model_dump()):
            raise PydanticCustomError(
                "rule_blank",
                "这份配置里一个要盯的、一个要屏蔽的都没有，也没有打开「环境干扰不提醒」："
                "存下去就是一条永远不会响的规则。至少给一个事件选「关注」或「勿扰」，"
                "或打开环境干扰不提醒，再保存",
                {})
        return self


@router.post("/api/ai/rules", dependencies=[Depends(require_feature("sim"))])
async def save_rule(request: Request, req: RuleSaveRequest) -> dict:
    """写一条已保存的规则，回库里那一行（含 ``rule_id`` 与 ``saved_at``）。"""
    blocked = rate.guard(request, "config", {"lang": req.lang})
    if blocked is not None:
        return blocked
    who = tenant_id_of(request)          # 归属只从鉴权结果来，不看请求体
    row = await store.save(
        req.config.model_dump(),
        session_id=req.session_id or "", tenant_id=who,
        source=req.source or "h5", lang=req.lang or "")
    return ec.ok_envelope(row, valuetype="json")


@router.get("/api/ai/rules", dependencies=[Depends(require_feature("sim"))])
async def read_rules(
    request: Request,
    session_id: str = Query("", max_length=32,
                            description="按会话查：界面重载后拿它把自己存过的那几条读回来"),
    rule_id: str = Query("", max_length=32, description="按规则号查那一条"),
    limit: int = Query(10, ge=1, le=store.LIST_MAX, description="最多回几条（时间倒序）"),
) -> dict:
    """读回已保存的规则：按 ``session_id`` 或 ``rule_id``，都没有就报「要带其中一格」。

    只查这一家名下的行 —— ``tenant_id`` 取鉴权结果，带着别人的会话号也读不到别人的规则。
    """
    sid, rid = session_id.strip(), rule_id.strip()
    if not sid and not rid:
        return ec.fail_envelope(
            f"{ec.FIELD_MISSING}: 要查已保存的规则，请带 session_id 或 rule_id 其中一格",
            valuetype="json")
    who = tenant_id_of(request)
    if rid:
        one = await store.by_rule(rid, who)
        if not one:
            return ec.fail_envelope(
                f"{ec.NOT_FOUND}: 库里没有规则号 {rid}（查不到就是没存过，或不属于这一家）",
                valuetype="json")
        rules = [one]
    else:
        rules = await store.by_session(sid, who, limit)
    return ec.ok_envelope({"rules": rules, "count": len(rules)}, valuetype="json")
