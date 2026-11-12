"""AI 值守「模拟实际操作」的辅助接口 —— 只读，不调模型、不花钱。

页面（/web #/sim）用它拿两样东西：可推的替身剧本清单、以及按当前时间段算出的
「时段内 / 时段外」时间戳。真正的报警仍然走现成的 POST /api/ai/tasks，本模块不
新增执行入口 —— 加一个入口就多一份「谁在跑流程」的事实。

/common/alarm_sim.py 里写清了替身为什么不算第二条判定链。
"""
from fastapi import APIRouter

from common import alarm_core as core
from common import alarm_sim as sim
from common.result import fail_envelope, ok_envelope

router = APIRouter()


@router.get("/api/ai/sim/scripts")
async def sim_scripts(scene: str | None = None) -> dict:
    """剧本清单 + 可选场景。给了不支持的 scene 就退回默认场景，不报错。"""
    return ok_envelope({
        "scenes": core.SUPPORTED_SCENES,
        "scene": scene if scene in core.SUPPORTED_SCENES else core.SUPPORTED_SCENES[0],
        "events": core.SUPPORTED_EVENTS,
        "abstract_mute_keywords": core.ABSTRACT_MUTE_KEYWORDS,
        "scripts": sim.scripts(scene),
    }, valuetype="json")


@router.get("/api/ai/sim/times")
async def sim_times(start: str | None = None, end: str | None = None) -> dict:
    """按时间段给出「时段内」「时段外」两个可点的时间戳（判定用的还是 core 那把尺子）。

    两个都不给 = 用户还没配时间段，按全天摊开算；只给一个是不完整的输入，说清哪儿缺。
    """
    try:
        return ok_envelope(sim.times_for({"start": start, "end": end}), valuetype="json")
    except ValueError as e:
        return fail_envelope(str(e))
