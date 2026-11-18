"""AI 值守 —— 场景化事件推荐（文档 3.3.1 / 5.3）。

用户选择设备使用场景 → 推荐该场景的关注/勿扰事件 → 用户确认或调整后保存。
标签体系与业务规则由宏视定义（场景标签表）；本接口为查表实现 v0，
宏视正式标签表到位后替换 common/alarm_core.RECOMMEND_TABLE 数据源即可。
"""
from fastapi import APIRouter

from common.alarm_core import RECOMMEND_TABLE, supported_scenes
from common import error_codes as ec
from common.alarm_core import RECOMMEND_TABLE, supported_scenes

router = APIRouter()


@router.get("/api/ai/recommend")
async def recommend(scene: str | None = None) -> dict:
    """带 scene 返回该场景的推荐配置；不带则返回全部可选场景清单。

    两句「没有模板/不支持这个场景」归 ``NOT_SUPPORTED``：这是「能力边界」不是「这次调用坏了」，
    宏视按码走的是「显示这句提示」，不是「看网关状态重推」。
    """
    if not scene:
        return ec.ok_envelope([{"scene": k, **v} for k, v in RECOMMEND_TABLE.items()],
                              valuetype="json")
    item = RECOMMEND_TABLE.get(scene)
    if not item:
        # 场景在值域里但没模板，和场景压根不支持是两件事，别用同一句话糊过去。
        if scene in supported_scenes():
            return ec.fail_envelope(f"{ec.NOT_SUPPORTED}: 场景「{scene}」暂无推荐模板，"
                                    f"可直接用自然语言描述需求；已有模板的场景："
                                    f"{'、'.join(RECOMMEND_TABLE)}")
        return ec.fail_envelope(f"{ec.NOT_SUPPORTED}: 暂不支持场景「{scene}」，"
                                f"可选：{'、'.join(supported_scenes())}")
    return ec.ok_envelope({"scene": scene, **item}, valuetype="json")
