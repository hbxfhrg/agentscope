"""AI 值守「模拟实际操作」的辅助接口 —— 只读，不调模型、不花钱。

页面（/web #/sim）用它拿两样东西：可推的替身剧本清单、以及按当前时间段算出的
「时段内 / 时段外」时间戳。真正的报警仍然走现成的 POST /api/ai/tasks，本模块不
新增执行入口 —— 加一个入口就多一份「谁在跑流程」的事实。

/common/alarm_sim.py 里写清了替身为什么不算第二条判定链。
"""
import json

from fastapi import APIRouter, Depends

from ._auth import require_feature
from common import alarm_core as core
from common import alarm_sim as sim
from common import uploads
from common.result import fail_envelope, ok_envelope

router = APIRouter()


@router.get("/api/ai/sim/scripts", dependencies=[Depends(require_feature("sim"))])
async def sim_scripts(scene: str | None = None) -> dict:
    """剧本清单 + 可选场景。给了不支持的 scene 就退回默认场景，不报错。

    ``max_image_bytes`` 是「本地图片」那一路的尺寸闸，现读 :mod:`common.uploads`
    那一处权威：前端拿它写提示、也在上传前拦一道，自己不再抄一遍数字。抄过一次就
    出现过「前端说 8MB、后端放行 12MB」这种两边各自演的情形。
    """
    scenes = core.supported_scenes()
    return ok_envelope({
        "scenes": scenes,
        "scene": scene if scene in scenes else scenes[0],
        "events": core.supported_events(),
        "abstract_mute_keywords": core.ABSTRACT_MUTE_KEYWORDS,
        "max_image_bytes": uploads.MAX_IMAGE_BYTES,
        # 区域那两格也一样只有一处权威：块数上限与区域名最长字数。模拟页画框时要在
        # 「再加一块」之前先拒，写死一个 8 就会和入参校验漂移（入参那边读的是同一个常量）。
        "region_limit": core.REGION_LIMIT,
        "region_name_max_chars": core.REGION_NAME_MAX_CHARS,
        # 服务自己就能下载到的真实样张（含现读的尺寸）：界面推报警时不必等宏视的
        # 预签名地址，也不必先传一次本地图片。「参数设不齐」多半就是缺这一格。
        "sample_images": sim.sample_images(),
        "scripts": sim.scripts(scene),
    }, valuetype="json")


@router.get("/api/ai/sim/times", dependencies=[Depends(require_feature("sim"))])
async def sim_times(start: str | None = None, end: str | None = None,
                    ranges: str | None = None) -> dict:
    """按时间段给出「时段内」「时段外」两个可点的时间戳（判定用的还是 core 那把尺子）。

    两个都不给 = 用户还没配时间段，按全天摊开算；只给一个是不完整的输入，说清哪儿缺。
    配了几段时用 ``ranges``（JSON 数组，如 ``[{"start":"09:00","end":"11:00"},…]``），
    内/外按**任一段内**算；``start``/``end`` 留着是给单段的老写法，不用改调用方。
    """
    try:
        want = json.loads(ranges) if ranges else {"start": start, "end": end}
        return ok_envelope(sim.times_for(want), valuetype="json")
    except ValueError as e:
        return fail_envelope(str(e))
    except Exception as e:      # ranges 不是合法 JSON：说清哪儿不对，别回一句「内部错误」
        return fail_envelope(f"config.ranges 不是 JSON 数组：{type(e).__name__}: {str(e)[:80]}")
