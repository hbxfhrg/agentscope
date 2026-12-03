"""AI 值守 —— 候选区域识别（文档 §5.2.4：AI 给候选区域 → 用户确认/调整 → 保存）。

入参是 ``POST /api/upload`` 回来的 ``file_id``，不是图片地址：模拟页选的本地图只存在
本机 ``uploads/`` 里，把 ``http://127.0.0.1:8000/api/upload/<id>`` 发给视觉网关只会得到
「图片无法获取」，所以这里按 id 取回字节转 base64 内联送进模型。

一次调用换一个结果：这张图给出哪些区域、框在哪儿。用户确认后写不写进配置、区域名
怎么改，都在前端，本接口不落库、不产生任务行 —— 加一条任务就等于宣称「这一步也在
流程引擎里跑」，而它只是一次同步的看图回答。

回参里那格 ``usage`` 是这一趟真花掉的 token 账（含 Schema 回灌的几遍、含换档那一遍）。
它是记账与排障用的，不是契约字段：别处（识别流程）这类账落在步骤正文里，这一条没有
步骤行也没有任务行，响应体是它唯一的出口。失败信封同样带一份 —— 三次都没出合规结果
的时候，钱恰恰是三遍真花掉的。
"""
import time

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from typing import Optional

from ._auth import require_identified
from . import _rate as rate
from common import alarm_core as core
from common import error_codes as ec
from common import uploads
from common.result import billed
from common.settings import get_bool, get_str

router = APIRouter()


class RegionsRequest(BaseModel):
    file_id: str = Field(description="POST /api/upload 返回的 file_id")
    lang: Optional[str] = Field(
        default=None, max_length=8,
        description="候选区域的**名字**用哪种语言给，与接口二那一格同一张码表（24 码 + 别名）。"
                    "不带 = 中文（现状逐字节不变）。只影响 name 这一格：bbox、条数、像素框、"
                    "清洗规则都不受影响。"
                    "**注意这一格的名字是按块筛规则的键**：客户勾了哪一块、规则里就写那个名字，"
                    "所以同一张图换语言重认会得到另一批名字，旧规则里绑着的旧名不会跟着变 —— "
                    "要换语言的界面请让客户重新勾一次，别只把旧名字翻译一遍")


@router.post("/api/ai/regions", dependencies=[Depends(require_identified)])
async def ai_regions(request: Request, req: RegionsRequest) -> dict:
    """一张上传的抓图 → 候选区域清单（``name`` + 0~1 归一化 ``bbox`` + 像素 ``pixel_bbox``）。

    坐标口径与识别接口的目标框**同一把尺子**：归一值 0~1（``common.alarm_core.bbox_to_unit``）
    留着做判定与比对，像素框由我方按**自己量到的图片真实尺寸**现算（图是上传到我方盘上的，
    尺寸本来就是我们手里的事实）。11-30 之前这一口只给归一值、把换算推给前端，而识别接口
    已经给 ``pixel_bbox`` 了 —— 两个口一套给、一套不给，前端就得记住哪边乘哪边不乘。
    量不出尺寸（文件坏、非图）时这一格和 ``image_width/height`` 都不凭空给。
    """
    start = time.time()
    blocked = rate.guard(request, "config", {"lang": req.lang})
    if blocked is not None:
        return blocked
    usage: dict = {}          # 上面两个出口在打模型之前，那两次的回参里就没有 usage
    try:
        src = await uploads.image_data_url(req.file_id)
    except ec.AlarmError as e:
        return ec.fail_envelope(e.as_text())
    if src is None:
        # 码表外不造码：这一条就是「图拿不到」，IMAGE_UNAVAILABLE 那行管得着。
        return ec.fail_envelope(f"{ec.IMAGE_UNAVAILABLE}: uploads/ 里没有这个 file_id 的图片件"
                                "（选完图后要先把图传进服务）")
    try:
        # 这一格必须显式说：qwen3.x/qwen4.x 这一代**默认开思考**，不传这个键就等于开。
        # 实测同一张 640×720 样张（4 张各一遍）：不传 21~61 秒、每张多想 1030~4003 个 token；
        # 明确关 4.2~6.2 秒。识别流程那一次早就显式关了，这一口漏了，所以只有它慢。
        r = await core.suggest_regions(
            src, fallback=get_str("ALARM_VL_FALLBACK_MODEL").strip() or None,
            enable_thinking=get_bool("ALARM_VL_THINKING"), usage_out=usage,
            lang=req.lang or "")
    except ec.AlarmError as e:
        return ec.fail_envelope(e.as_text(), "json", billed(usage))
    regions = r["regions"]
    size = uploads.measure_data_url(src)
    if size:
        W, H = int(size[0]), int(size[1])
        for one in regions:
            box = one.get("bbox") if isinstance(one, dict) else None
            if isinstance(box, list) and len(box) == 4:
                one["pixel_bbox"] = [round(box[0] * W), round(box[1] * H),
                                     round(box[2] * W), round(box[3] * H)]
    out = {"regions": regions, "usage": usage,
           "elapsed_ms": int((time.time() - start) * 1000)}
    if size:
        out["image_width"], out["image_height"] = int(size[0]), int(size[1])
    return ec.ok_envelope(core.scrub_outward(out), valuetype="json")
