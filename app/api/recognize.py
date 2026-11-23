"""AI 值守 - 设备报警识别接口（报警处理链路入口，文档 5.4）。

架构：接口调流程 —— 收到告警先**登记任务**（flow_tasks），由 worker 池跑
alarm_recognize，接口按需要「等结果」或「立即回执 + 回调」。
看板（/api/flow/stream?type=alarm_recognize）订阅的是同一份任务状态。

为什么默认不再同步等到底：一张报警图的视觉模型 + 规则匹配动辄十几秒，
宏视侧 HTTP 超时会重推，重推又起一次模型调用。现在用 event_id 做幂等键，
重复推送只会命中同一条任务。

错误码（文档 5.4.4.5 的七类异常，码表见 :mod:`common.error_codes`）：失败信封多带一格
``code``，``error`` 只留可读原因 —— 宏视按码分支，不能靠读中文句子。

用量（11-18 加，宏视要按条对账）：结果那三个出口各带一格 ``usage``，是这一次任务真烧掉的
token 四格（取自 ``flow_tasks.usage_*``，含重投、切片、回灌的每一遍）；``result.model`` 给
实际跑的那一档型号。同步失败那条也带账，受理回执与「等待超时转异步」那两份不带 —— 前者钱
已花，后者还没花。
"""
import json
import time
from typing import Optional

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field, field_validator
from pydantic_core import PydanticCustomError

from common import alarm_core as core
from common import alarm_tiles as tiles
from common import error_codes as ec
from common import node_runtime as nr
from common import outward, runtime, settings, task_db, task_repo
from common.flow_runner import FlowFailed, FlowTimeout, run_flow
from common.result import billed

from ._auth import require_feature, tenant_id_of, tenant_of

router = APIRouter()

_RECOGNIZE_FLOW = "alarm_recognize"


class TimeRange(BaseModel):
    """标准时间结构（start > end 表示跨天，如 22:00~08:00）。

    宏视若把我们返回里那格 ``cross_day`` 原样回传，这里按多余键忽略：它是 start/end 的
    派生值，判定只认钟点，写错也不会把窗读反，所以不校验、不采信、也不回写。
    """
    start: str = "00:00"
    end: str = "23:59"


class FrameLayout(BaseModel):
    """双目/多目拼接图的画面布局：整图按等分切成 rows×cols 片。"""
    rows: int = Field(default=1, ge=1, description="竖向几等分（上下叠加的双目=2）")
    cols: int = Field(default=1, ge=1, description="横向几等分（左右并排的双目=2）")


class Region(BaseModel):
    """一块值守区域的几何范围。"""
    name: Optional[str] = Field(default=None, max_length=32,
                                description="区域名，回在 targets[].in_region_names 里；不传按顺序叫 区域1、区域2")
    bbox: list[float] = Field(
        min_length=4, max_length=4,
        description="范围 [x1, y1, x2, y2]。**按报警图片整张（多路画面拼接后的那一张）算，"
                    "0~1 归一化**，左上角为原点——和我方返回 targets[].bbox 用的是同一把尺子，"
                    "你们把框和区域画在同一张图上可以直接核对。也收 0~1000 的相对坐标。")


class AlarmConfig(BaseModel):
    """用户自定义告警配置（意图理解确认保存后的结构化规则）。"""
    focus_events: list[str] = Field(default_factory=list, description="重点关注事件")
    mute_events: list[str] = Field(default_factory=list, description="勿扰事件")
    # 环境/画面质量类干扰（镜头起雾、光线反光、风吹晃动）：不列具体事件，整类勿扰。
    # 文档 5.2.4.2 第二类的原意是「画面里没有有价值的目标就别告警」，落在 has_valuable_target
    # 那一格，不是「有目标也压掉」—— 真有人在镜头里，勾了这一项也照样提醒。
    mute_abstract: bool = Field(
        default=False,
        description="环境类干扰勿扰（起雾/反光等）：画面无有效目标时不告警，不压掉真实目标")
    time_range: Optional[TimeRange] = None
    region: Optional[str] = None
    regions: Optional[list[Region]] = Field(
        default=None, max_length=8,
        description="值守区域的几何范围。**这一格只用来告诉我方每个目标落在哪块区域里，"
                    "不做任何过滤**：区域外的目标照样进 detected_events、照样可能命中关注事件，"
                    "是否推送由你们判断（11-23 双方确认的口径）。不传 = 结果里不多这一格，"
                    "老调用方形状零变化。")


class RecognizeRequest(BaseModel):
    """宏视报警服务器 -> AI 识别服务的入参。"""
    image_url: str = Field(
        description="报警抓图地址。由**我方**下载后转 base64 内联送模型，所以内网端点"
        "（如 oss-cn-xxx-internal）也可用，前提是部署所在与 bucket 同地域；单张上限 8 MB。"
        "取不到就是 IMAGE_UNAVAILABLE（预签名过期、防盗链、跨地域内网不可达都算这一类），"
        "不会报成模型调用失败。")
    event_id: Optional[str] = None
    device_id: Optional[str] = None
    captured_at: Optional[str] = Field(default=None,
                                       description="拍摄时间（含时区），由宏视随告警事件携带")
    image_width: Optional[int] = Field(
        default=None, description="抓图像素宽，由宏视携带；单画面路径 AI 侧不下载图片、原样回显")
    image_height: Optional[int] = Field(
        default=None, description="抓图像素高，由宏视携带；单画面路径 AI 侧不下载图片、原样回显")
    model_tier: Optional[str] = Field(
        default=None, pattern=r"^(?:" + "|".join(nr.TIER_CHOICES) + r")$",
        description="这一次识别用哪一档，由宏视按自己的业务定："
                    "high/mid/low 换成设置中心三档对照表里的模型名。"
                    "不传 = 用「视觉理解模型」那一格钉死的档。"
                    "三档谁跑实时链路我们不做判断，也不会按档位改任何判定口径。")
    lang: Optional[str] = Field(
        default=None, max_length=8,
        description="这一次识别里给人看的文字（summary、rationale）用哪种语言："
                    "按甲方系统的 24 个语言码（cn、cht、en、ja、ko、de、fr、ita、es、pt、ru、"
                    "ar、th、vi、fa、tr、hu、ro、id、cs、sk、uk、pl、kd），另接受 zh/zh-cn→cn、"
                    "zh-tw/zh-hant→cht、it→ita、da→kd、in→id、pt-br→pt、es-mx→es。"
                    "不传或 cn/zh = 中文；不认的值按「这次没带」处理，不因为一个文案参数把整条"
                    "识别判成入参错误。事件标签、场景名、坐标、code 不受这一格影响，永远是"
                    "中文规范值/数字；带这一格时结果里多一个 display。")
    config: AlarmConfig = Field(default_factory=AlarmConfig)
    frame_layout: Optional[FrameLayout] = Field(
        default=None,
        description="双目/多目拼接图的画面布局，如 {\"rows\": 2, \"cols\": 1} = 上下叠加的两个画面。"
                    "给了就按等分切成 rows×cols 片（合计最多 4 片）、每片各认一次，"
                    "targets 里的 bbox 仍是**整图**归一化坐标，乘 image_width/image_height 就是像素框；"
                    "不传 = 单画面，整图认一次。切片的代价是一片一次视觉调用，四目就是四次；"
                    "且这一条要求我方出口能直接下载 image_url（单画面那一趟是模型网关去下载）。")
    callback_url: Optional[str] = Field(
        default=None, description="给了就走异步：立即 202 回执，终态时回调此地址")
    wait_secs: float = Field(default=90, ge=0, le=300,
                             description="同步模式的最长等待；callback_url 存在时忽略")

    @field_validator("model_tier", mode="before")
    @classmethod
    def _blank_tier_as_absent(cls, v):
        """空串/纯空格 = 没传档位，不是「传了一个不合约定的值」。

        大小写和首尾空白顺手抹平：这一格是客户手填的词，"HIGH" 和 "high" 是同一个意思，
        为这种写法回一条 400 只会让对接会多一轮无意义的往返。真拼错的词（ultra）仍然拒。
        """
        if v is None or not str(v).strip():
            return None
        return str(v).strip().lower()

    @field_validator("frame_layout")
    @classmethod
    def _within_tile_limit(cls, v: Optional[FrameLayout]):
        """片数上限在登记之前挡：``3×3`` 这种写法放进队列，回执是「已受理」，
        实际是一条要烧 9 次视觉调用的任务 —— 那笔钱是在宏视以为没这件事的时候花掉的。
        上限只有一个来源（``alarm_tiles.TILE_LIMIT``），看板直投那条路在流程第一步拒同一件事。
        """
        if v is not None and v.rows * v.cols > tiles.TILE_LIMIT:
            raise PydanticCustomError(
                "tile_limit",
                "画面切成 {r}×{c} = {n} 片，合计上限 {lim} 片（一条报警要打 {n} 次视觉调用）",
                {"r": v.rows, "c": v.cols, "n": v.rows * v.cols, "lim": tiles.TILE_LIMIT})
        return v


def _strip_engine_prefix(msg: str) -> str:
    return msg.split("仍失败: ", 1)[1] if "仍失败: " in msg else msg


def _payload(req: RecognizeRequest) -> dict:
    return {"image_url": req.image_url, "captured_at": req.captured_at,
            "event_id": req.event_id, "device_id": req.device_id,
            "image_width": req.image_width, "image_height": req.image_height,
            "model_tier": req.model_tier, "lang": core.normalize_lang(req.lang),
            "frame_layout": (req.frame_layout.model_dump() if req.frame_layout else None),
            "config": req.config.model_dump()}


def _data_from(result: dict) -> dict:
    """直调回执的业务体：与回调、按 event_id 查询同一份声明（FLOW_META.output）。

    以前这里手抄 ``match_rules`` 再塞一个 ``trace``（步骤轨迹）—— 轨迹是排障用的，
    宏视按契约字段取值，多这一格既没人读又把内部步骤名泄出去。
    """
    data = outward.from_ctx(_RECOGNIZE_FLOW, result)
    data["task_id"] = result.get("_fid")
    # 用量跟着结果走：宏视按条对账，回执里没有这几格他们只能自己数推了多少条。
    # 和 task_id / elapsed_ms 同一层，不进 FLOW_META 的 fields —— 那一串是业务判定，
    # 这一格是计量读数（见 flows/alarm_recognize/__init__.py 的 usage_outward）。
    data["usage"] = result.get("_usage") or {}
    return data


async def _congestion() -> dict:
    """排队信号：纪要技术接口段「高峰达处理上限采取排队策略，并返回超频警告以便上游控流」。

    不是限流闸门 —— 任务照样登记、照样排队跑，这里只把拥塞如实告诉宏视。单独几格而不是
    塞进 ``code``：§5.4.4.5 那七类说的是「这次调用出事了」，排队说的是「服务正常、只是忙」，
    混进去会让宏视把拥塞当失败去走异常兜底。

    「达处理上限」要看**待跑 + 在跑**：worker 全占满、队列暂时为空时只看 pending 会报
    「不忙」，而那正是同步等待要整片超时的时刻。两个数分开给，宏视想自己算等待时长
    （在跑的那几条马上就让位）也算得出来。

    数的是整个服务的盘子，不按租户切：worker 池共用，只看自己那几条会低估。

    POST 的三种结局都带它（同步成功、异步回执、同步等超时）。只挂在超时那一条上等于
    「轻度拥塞永远收不到提示」：排队二十条但仍能在等待上限内跑完时，每一条都成功，
    降速信号却一次都不发 —— 而宏视是持续推报警的，它要在下一条之前就知道该不该慢下来。
    """
    counts = await task_repo.count_by_status()
    pending = counts.get(task_db.PENDING, 0)
    running = counts.get(task_db.RUNNING, 0)
    return {"queue_pending": pending, "queue_running": running,
            "throttle": pending + running >= settings.get_int("ALARM_QUEUE_WARN")}


@router.get("/api/ai/queue")
async def ai_queue(request: Request) -> dict:
    """队列信号单列一口：异步模式下推送方在两次推之间没有别的途径看到忙不忙。

    走回调的调用方拿不到 POST 回执里那三格（回执只在登记那一刻给一次），要么盲推、
    要么自己数时间 —— 而这一口的数就是 ``POST`` 回执里那同一份 ``_congestion()``，
    两个出口不可能对不上。多加的一格 ``worker_slots`` 是**能同时在跑几条**：
    积压多少是「已经排了多久」，槽位数才是「现在压下去要不要等」，两个数一起才决定得出发多少。

    不给 ``suggested_qps`` 这类换算出来的建议值：单条耗时随模型档位波动，用一个瞬时数
    推出来的每秒条数会把人锚死；槽位数和积压摆在眼前，宏视按自己的推送节奏算得更准。
    """
    cong = await _congestion()
    rt = runtime.get_runtime()
    slots = rt.pool.concurrency if rt is not None else settings.get_int("FLOW_WORKER_CONCURRENCY")
    return ec.ok_envelope({**cong, "worker_slots": slots}, valuetype="json")


async def _receipt(row) -> dict:
    """异步回执：只告诉调用方任务已登记（结果走回调或查询）。

    这一份和下面「等待超时转异步」那一份都没有 ``usage``：任务还没跑完，账还没发生。
    发四个 0 会被读成「跑了但没消耗」，那和「还没跑」是两件事 —— 用量看终态那两条出口。
    """
    return ec.ok_envelope({
        "task_id": row.task_id, "status": row.status, "async": True,
        "event_id": row.biz_key,
        "accepted_at": row.created_at.isoformat(timespec="seconds")
        if row.created_at else None,
        "result_url": f"/api/ai/recognize/{row.biz_key}",
        **await _congestion(),
    }, valuetype="json")


@router.post("/api/ai/recognize", dependencies=[Depends(require_feature("sim"))])
async def ai_recognize(request: Request, req: RecognizeRequest) -> dict:
    """报警图片识别：登记任务 → worker 执行；可同步等结果，也可回调通知。"""
    await runtime.ensure_runtime()
    start = time.time()
    # 归属按请求携带的密钥记，body 里没有这个字段，也不许有
    who = tenant_id_of(request)
    payload = _payload(req)
    key = req.event_id or f"recognize:{req.device_id or 'anon'}:{int(start * 1000)}"
    dedupe = f"recognize:{req.event_id}" if req.event_id else None
    ctx = {"text": json.dumps(payload, ensure_ascii=False)}

    # 显式异步：给了回调地址（或 wait_secs=0）就只登记，不在本请求里等
    if req.callback_url or req.wait_secs <= 0:
        # session_id 这一列留给「一轮对话」（配置链路靠它查上一轮挂起的任务），告警不填：
        # 以前这里塞的是设备号，一个列名两个意思，对账时按 session_id 捞会同时捞出对话轮次
        # 和设备。设备号在 input 里、也在结果的 device_id 那一格，两处都查得到。
        row, _ = await task_repo.submit(
            _RECOGNIZE_FLOW, input=ctx, biz_key=key, dedupe_key=dedupe,
            callback_url=req.callback_url, tenant_id=who,
        )
        return await _receipt(row)

    try:
        result = await run_flow(
            _RECOGNIZE_FLOW, ctx, key, wait_secs=req.wait_secs, dedupe_key=dedupe,
            tenant_id=who,
        )
    except FlowTimeout as e:
        # 等待超时 ≠ 失败：任务还在跑，转成异步回执，结果走查询/回调
        row = await task_repo.get(e.task_id)
        if row is None:
            return ec.fail_envelope(f"{ec.NOT_FOUND}: 任务丢失: {e.task_id}")
        return ec.ok_envelope({
            "task_id": row.task_id, "status": row.status, "async": True,
            "message": f"识别未在 {req.wait_secs:.0f}s 内完成，"
                       f"可轮询 /api/ai/tasks/{row.task_id}",
            **await _congestion(),
        }, valuetype="json")
    except FlowFailed as e:
        # 失败也带账：回灌三遍没答上是 AI_PARSE_FAILED，那三遍的钱真花出去了。
        # 只回一句原因的话，这一条在宏视那边是「失败了、但不知道有没有消耗」。
        return ec.fail_envelope(_strip_engine_prefix(str(e)), "json", billed(e.usage))
    except RuntimeError as e:
        return ec.fail_envelope(_strip_engine_prefix(str(e)))

    data = _data_from(result)
    data["elapsed_ms"] = int((time.time() - start) * 1000)
    return ec.ok_envelope({**data, **await _congestion()}, valuetype="json")


@router.get("/api/ai/recognize/{event_id}",
         dependencies=[Depends(require_feature("sim"))])
async def recognize_result(request: Request, event_id: str) -> dict:
    """按 event_id 取识别结果（异步模式下用这个，或自己订阅回调）。"""
    row = await task_repo.get_by_biz_key(_RECOGNIZE_FLOW, event_id)
    # 带租户密钥时查不到别家的任务：回的还是同一句「未找到」，不替别人确认这个 ID 存在
    rec = tenant_of(request)
    if row is not None and rec is not None and row.tenant_id != rec["tenant_id"]:
        row = None
    if row is None:
        return ec.fail_envelope(f"{ec.NOT_FOUND}: 未找到 event_id 对应的任务: {event_id}")
    # 只取声明的那几格（引用会按步回表换全文）；诊断与中间步骤留在任务表里
    data = await outward.public_result(row)
    # 任务行只有 error 一个字符串列（里面是「CODE: 原因」）。这一格接下来上两层：
    # 先按信封形状给「码 + 原因」两格，再把码从 ``data`` 搬到顶层 —— 一条返回里
    # 「这次算哪类」只能有一处给值，``data.code`` 和顶层 ``code`` 并存时，客户端
    # 得先猜信谁。原来 ``data.code`` / ``data.error`` 两格就是并存的那一版。
    code, detail = ec.split_for_outward(row.error)
    payload = {
        "task_id": row.task_id, "status": row.status,
        "result": data,
        "elapsed_ms": (row.result or {}).get("elapsed_ms"),
        "callback_status": row.callback_status,
        # 与直调回执同一格、同一个来源（任务行那四列）。失败那条这里也有账：
        # 钱落在收尾那条 UPDATE 上，跟任务成功与否无关。
        "usage": outward.usage_of(row),
    }
    env = ec.ok_envelope(payload, valuetype="json")
    if code:
        env["code"] = code
        env["error"] = detail
    return env
