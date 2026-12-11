"""设置中心：把散在各模块的环境变量收成一份可查、可改、可校验的配置。

优先级：**DB（flow_settings 表）> 环境变量（.env）> 代码默认值**。
页面改一次就落库，进程重启不丢；env 仍然是有效的兜底和部署手段 ——
容器里注入的 env 不会被「忘了改数据库」拖住，但一旦被页面改过就以页面为准。

热生效怎么理解：读侧全部走 `get_*`（进程内缓存），写侧落库后本进程立即失效缓存，
其他进程在各自的刷新周期内跟上（worker 每个轮询周期、接口每次请求）。所以
「热生效」= 秒级~一个轮询周期内生效，不是「改完这一行的下一行代码就变」。
标了 ``restart`` 的项改了只影响下次启动，页面上会同时显示「当前生效值」和
「待重启生效值」，避免误以为改了并发就真的改了并发。

密钥类（``secret``）只写不读：接口返回掩码，不回原文，也不写日志。
"""
from __future__ import annotations

import contextvars
import hashlib
import hmac
import os
import re
import secrets as _secrets
import time
from typing import Any

# ---------------------------------------------------------------------------
# 规格表：一个 key 就是一个配置项，名字沿用原环境变量名，省得多一套映射
# ---------------------------------------------------------------------------
# kind: int / float / bool / text / ints（逗号分隔的退避表）/ secret
# hot:  True=读侧每次取值都走这里；False=只在启动时读一次，改了要重启

#: 模型名的形态规则，所有「值是模型名」的配置项共用这一条（有几个从 SPEC 现读，
#: 见 ``common/models.py`` 的 ``model_setting_keys``）。带锚点是为了让
#: ``common/models.py`` 直接 ``re.compile`` 它当清单那一侧的校验（那边用 match），
#: 两处收得下的名字必须是同一批 —— 以前这串字符在 SPEC 里抄了四份，另两项压根没校验。
MODEL_NAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,63}$"
MODEL_NAME_HINT = "只能是字母、数字和 . _ : / -，比如 qwen3.8-flash"

SPEC: dict[str, dict[str, Any]] = {
    # --- 存储：正文怎么写、怎么截断 ---------------------------------------
    "FLOW_STEP_GZIP_MIN": {
        "label": "步骤正文压缩阈值", "group": "存储", "kind": "int", "default": 2048,
        "min": 0, "max": 1_048_576, "unit": "字节", "hot": True,
        "desc": "步骤正文超过这个字节数才 gzip。转写这类正文压缩比高，但几百字节的小"
                "结果压了反而变大，所以留个下限。",
    },
    "FLOW_STEP_PREVIEW_CHARS": {
        "label": "步骤预览长度", "group": "存储", "kind": "int", "default": 4096,
        "min": 0, "max": 100_000, "unit": "字符", "hot": True,
        "desc": "写步骤行时顺手截一份预览放 preview 列，列表和详情读它，不再解压正文。"
                "调大等于把「响应体积」换回「点进去看全文的次数」。",
    },
    "FLOW_RESULT_INLINE_MAX": {
        "label": "结果内联上限", "group": "存储", "kind": "int", "default": 8192,
        "min": 0, "max": 1_048_576, "unit": "字节", "hot": True,
        "desc": "主表 result.steps 里单步结果超过这个大小就只存引用（__ref + 字节数），"
                "全文留在步骤表，回调和引擎读的时候按需展开。设 0 = 关掉引用化，全部内联。",
    },
    # --- 执行：worker 池与租约 -------------------------------------------
    "FLOW_WORKER_CONCURRENCY": {
        "label": "单节点 worker 数", "group": "执行", "kind": "int", "default": 3,
        "min": 1, "max": 64, "unit": "个", "hot": False,
        "desc": "并发上限即池大小，等于给下游模型限流。实测单条 SQL 往返约 25ms、"
                "任务表吞吐上限 ~180 q/s，这里不是瓶颈，模型 QPS 才是。",
    },
    "FLOW_LEASE_SECS": {
        "label": "租约时长", "group": "执行", "kind": "int", "default": 120,
        "min": 10, "max": 3600, "unit": "秒", "hot": False,
        "desc": "worker 认领任务后每隔一半时间续租。节点被 kill 掉，最多这么久后"
                "sweeper 才会把任务判成孤儿重排。要大于「单步最长耗时 + 心跳间隔」。",
    },
    "FLOW_POLL_INTERVAL": {
        "label": "worker 轮询间隔", "group": "执行", "kind": "float", "default": 0.5,
        "min": 0.05, "max": 10, "unit": "秒", "hot": False,
        "desc": "越小任务起步越快，但每个空闲 worker 每轮都要打一次库，乘上节点数是"
                "实打实的 QPS。",
    },
    "FLOW_PROGRESS_FLUSH": {
        "label": "进度刷盘间隔", "group": "执行", "kind": "float", "default": 0.25,
        "min": 0.05, "max": 10, "unit": "秒", "hot": False,
        "desc": "trace 快照多久覆盖写一次主表。步骤事件是即时追加的，这里只影响"
                "「当前跑到哪一步」的刷新频率。",
    },
    "FLOW_SWEEP_INTERVAL": {
        "label": "sweeper 扫描间隔", "group": "执行", "kind": "int", "default": 30,
        "min": 5, "max": 3600, "unit": "秒", "hot": False,
        "desc": "回收过期租约 + 按保留窗口清事件表的周期。",
    },
    "FLOW_SHUTDOWN_DRAIN_SECS": {
        "label": "停机等待在跑任务", "group": "执行", "kind": "float", "default": 10,
        "min": 0, "max": 600, "unit": "秒", "hot": False,
        "desc": "超时后让出租约，由其他节点接着跑，任务不会丢。",
    },
    "FLOW_RUNTIME": {
        "label": "启用任务运行时", "group": "执行", "kind": "bool", "default": True,
        "hot": False,
        "desc": "关掉就退回「接口里直接执行流程」的老语义（不建 worker/sweeper）。"
                "灰度和排障用，正常运行应该是 on。",
    },
    "FLOW_RETRY_BACKOFF": {
        "label": "任务重试退避表", "group": "执行", "kind": "ints",
        "default": "30,120,600,1800,7200", "hot": True,
        "desc": "第 N 次失败后隔这么多秒再排队，逗号分隔，超出长度用最后一档。",
    },
    # --- 回调：outbox 投递 -----------------------------------------------
    "CALLBACK_TIMEOUT": {
        "label": "回调请求超时", "group": "回调", "kind": "int", "default": 10,
        "min": 1, "max": 120, "unit": "秒", "hot": True,
        "desc": "第三方接口挂在这里的时长上限，超时按失败退避重投。每次投递现读，"
                "所以按家设一格就行，不必重启投递器。",
    },
    "CALLBACK_POLL_INTERVAL": {
        "label": "回调投递轮询间隔", "group": "回调", "kind": "float", "default": 2.0,
        "min": 0.2, "max": 60, "unit": "秒", "hot": False,
        "desc": "投递器多久扫一次到期的 outbox 行。",
    },
    "CALLBACK_BATCH": {
        "label": "回调单轮批量", "group": "回调", "kind": "int", "default": 20,
        "min": 1, "max": 500, "unit": "条", "hot": False,
        "desc": "每轮最多 claim 多少条待投回调。",
    },
    "CALLBACK_MAX_ATTEMPTS": {
        "label": "回调最大尝试次数", "group": "回调", "kind": "int", "default": 5,
        "min": 1, "max": 20, "unit": "次", "hot": True,
        "desc": "超过就把 callback_status 置成 failed 并停投，任务详情里可从后台手动重投。",
    },
    "CALLBACK_RETRY_BACKOFF": {
        "label": "回调退避表", "group": "回调", "kind": "ints",
        "default": "60,300,900,3600,21600", "hot": True,
        "desc": "回调失败的退避秒数表。第三方恢复通常比任务本身慢，所以这里比任务退避长。",
    },
    "OUTBOUND_ALLOW_HOSTS": {
        "label": "出站地址白名单", "group": "回调", "kind": "text", "default": "",
        "hot": True,
        "desc": "逗号分隔的主机名或网段（``cb.example.com``、``172.16.0.0/12``）。列在这儿的"
                "主机跳过出站闸的内网/元数据判定 —— 用在对方接收端与我方同一个 VPC，或本机自测"
                "把回调收在 127.0.0.1 这两种情况。留空 = 内网、回环、链路本地与云元数据一律不连，"
                "生产就该是这个样子。抓图下载与回调投递共用这一格，判据见 ``common/outbound.py``。",
    },
    "CALLBACK_URL_DEFAULT": {
        "label": "默认回调地址", "group": "回调", "kind": "text", "default": "",
        "hot": True, "pattern": r"^https?://\S{4,255}$",
        "pattern_hint": "要写成 http(s):// 开头的完整地址，比如 https://api.example.com/alarm/cb",
        "desc": "调用方这次**没带** callback_url 时投到这儿；带了照旧用它自己那个。留空 = "
                "今天的做法：不传就不投，结果只能调用方自己来查。它只顶「不带地址、且 "
                "wait_secs=0（这次就不同步等）」那批调用 —— 同步已经拿到结果的那次再投一遍，"
                "等于同一份正文发两遍（一条 0.19 MB），所以不这么干。地址要公网可达，"
                "签名吃同组的「回调验签密钥」。",
    },
    # --- 保留：多久删一次（第二刀的保留窗口） -----------------------------
    "FLOW_EVENT_RETENTION_SECS": {
        "label": "事件保留时长", "group": "保留", "kind": "int", "default": 7 * 86400,
        "min": 0, "max": 365 * 86400, "unit": "秒", "hot": True,
        "desc": "flow_task_events 里超过这时长的行会被 sweeper 分批删掉。这是 append-only "
                "表，不删就是无上限增长。设 0 = 不清理。",
    },
    "FLOW_EVENT_PURGE_EVERY": {
        "label": "事件清理频率", "group": "保留", "kind": "int", "default": 20,
        "min": 1, "max": 1000, "unit": "轮", "hot": True,
        "desc": "sweeper 每 N 轮做一次清理，避免每轮都全表扫。",
    },
    "FLOW_TASK_RETENTION_DAYS": {
        "label": "终态任务保留天数", "group": "保留", "kind": "int", "default": 30,
        "min": 0, "max": 3650, "unit": "天", "hot": True,
        "desc": "超过这么久且已终态的任务，连同步骤行一起删。0 = 不删。后台「清理」页"
                "可以先 dry-run 看影响多少行、释放多少字节。",
    },
    "FLOW_AWAIT_EXPIRE_DAYS": {
        "label": "挂起会话等待天数", "group": "保留", "kind": "int", "default": 3,
        "min": 0, "max": 365, "unit": "天", "hot": True,
        "desc": "配置对话停在「等用户回答」那一格的挂起任务，超过这么久没等到回答就"
                "直接关成 canceled（0 = 永远等）。以前这一格不参与任何清理，判据是"
                "「不占 worker，可以等几天」—— 等几天是说不清几天的：那条挂起行会一直"
                "占着会话，客户三天后再说同一句话，续跑的是当初那份草稿。关掉之后他再说"
                "一句就是新会话，行为反而符合直觉。",
    },
    "FLOW_STEP_RETENTION_DAYS": {
        "label": "步骤正文保留天数", "group": "保留", "kind": "int", "default": 7,
        "min": 0, "max": 3650, "unit": "天", "hot": True,
        "desc": "只删步骤表里的正文（BLOB），保留任务行和预览。老任务还能在列表里看到，"
                "但全文取不回来了 —— 取不到时接口标 unavailable，不报错。0 = 不删。",
    },
    "FLOW_UPLOAD_RETENTION_DAYS": {
        "label": "上传件保留天数", "group": "保留", "kind": "int", "default": 14,
        "min": 0, "max": 3650, "unit": "天", "hot": True,
        "desc": "``app/uploads/`` 里那些人工上传的抓图（H5 的「上传图片」与后台上传件）超过"
                "这么久就删文件。这张表以前**只进不出**：写它的只有 ``api/upload.py``，全库"
                "没有一处删它，所以传一次就永久占着盘。生产链路推的是 ``image_url``、我方"
                "下载后转 base64 给模型，不落这一格（11-20 那次改造），所以涨速取决于人点多少次，"
                "不取决于设备多少台。删掉之后老 file_id 取不回，H5 那一屏会直说「这张取不回来"
                "…上传目录被清过」，不是静默失败。0 = 不删。",
    },
    "FLOW_UPLOAD_MAX_MB": {
        "label": "上传件体积封顶", "group": "保留", "kind": "int", "default": 1024,
        "min": 0, "max": 1024 * 64, "unit": "MB", "hot": True,
        "desc": "上传目录总共超过这个数，就从最旧的开始删到封顶以下（0 = 不按体积封顶）。"
                "只留时间窗是不够的：一批批量测试在一小时内就能塞进几十 GB，而时间窗最快也要"
                "下一轮才动手 —— 这一格管的是「今天就把盘保住」。判据与清理都在 ``retention.apply``，"
                "后台「存储」页能先 dry-run 看会删几张、腾出多少。",
    },
    # --- 鉴权：只写不读 ---------------------------------------------------
    "API_KEY": {
        "label": "接口 API Key", "group": "鉴权", "kind": "secret", "hot": True,
        "desc": "所有 /api/* 的入口密钥。没配置时后端是开发直通模式（全部放行）。改了"
                "立即影响校验，前端要同步换 key 否则全部 401。",
    },
    "CALLBACK_SIGN_SECRET": {
        "label": "回调签名密钥", "group": "鉴权", "kind": "secret", "hot": True,
        "desc": "回调体用 HMAC-SHA256 签名的密钥，第三方拿同一个密钥验签。没配置就不签名。",
    },
    "SESSION_TTL_SECS": {
        "label": "后台会话有效期", "group": "鉴权", "kind": "int", "default": 8 * 3600,
        "min": 60, "max": 30 * 86400, "unit": "秒", "hot": True,
        "desc": "一次登录在 flow_admin_sessions 里活多久。到期要重新输口令；"
                "设置页「登录中的设备」能提前踢掉任意一台。",
    },
    # --- 运维自检：那行「区域约束其实没核到」的账（判据见 common/selfcheck.py）---
    "SELFCHECK_REGION_WINDOW": {
        "label": "区域自检窗口", "group": "运维自检", "kind": "int", "default": 200,
        "min": 10, "max": 5000, "unit": "条", "hot": True,
        "desc": "配置自检那一行看最近多少条识别结果。看的是 match_rules 那一步的正文，"
                "所以这个比例和宏视在回调/查询里看到的 rule_regions 是同一件事。",
    },
    "SELFCHECK_REGION_WARN_PCT": {
        "label": "区域判不了报警线", "group": "运维自检", "kind": "int", "default": 20,
        "min": 1, "max": 100, "unit": "%", "hot": True,
        "desc": "窗口里 ``unknown``（这条命中没能对应到某个目标，因而区域约束这一帧没核上）"
                "占比超过这个百分比就在自检页标出来。单条 unknown 不压命中是既定口径"
                "（宁可多推一条让人看一眼），但攒成一片就等于这段时间约束没生效，"
                "而每一条报文都合法、都不报错 —— 这一行就是让它喊出来。少于 10 条不报，"
                "那个样本量算比例没意义。",
    },
    "SELFCHECK_CALLBACK_WINDOW": {
        "label": "回调自检窗口", "group": "运维自检", "kind": "int", "default": 500,
        "min": 10, "max": 20000, "unit": "条", "hot": True,
        "desc": "自检那一行看最近多少条**带回调地址**的任务（``callback_url`` 为空的算 skipped，"
                "不进这个窗）。看的是落定的那些：成功 + 重试次数用光后放弃的失败。",
    },
    "SELFCHECK_CALLBACK_WARN_PCT": {
        "label": "回调投不出去报警线", "group": "运维自检", "kind": "int", "default": 5,
        "min": 1, "max": 100, "unit": "%", "hot": True,
        "desc": "窗口里最终没投出去的占比超过这个百分比就在自检页标出来。单条失败是正常业务"
                "（对方 500、地址写错、12-04 那道出站闸把内网地址拦下），攒成一片就是"
                "「我们一直在推、对面一条没收到」，而每条报文照样合法、接口照样回 200 —— "
                "以前这些行只是静静写在 ``callback_last_error`` 里，没人会去翻。"
                "落定的少于 10 条不报，那个样本量算比例没意义。",
    },
    # --- 限流：除登录之外全平台唯一的一道（判据与桶名见 api/_rate.py）-------
    "RATE_LIMIT_CONFIG_PER_MIN": {
        "label": "配置类每分钟上限", "group": "限流", "kind": "int", "default": 600,
        "min": 0, "max": 1000000, "unit": "次/分", "hot": True,
        "desc": "一家每分钟最多调多少次「写规则 / 取候选区域 / 传图 / 查任务列表与事件」这几条口"
                "（``/api/ai/intent``、``/api/ai/regions``、``/api/upload``、``GET /api/ai/tasks``"
                "与 ``GET /api/ai/tasks/{id}/events``）。这些是人在后台点的，"
                "正常量级是每分钟几十次，默认 600 已经宽到只会拦住失控循环。超了回一条"
                "``RATE_LIMITED``（HTTP 仍是 200，与其它业务失败同一形状），这次请求不跑模型、"
                "不计费。填 0 = 这一桶不限。计数在进程内存里，多实例各记一份。",
    },
    "RATE_LIMIT_RECOGNIZE_PER_MIN": {
        "label": "识别每分钟上限", "group": "限流", "kind": "int", "default": 12000,
        "min": 0, "max": 10000000, "unit": "次/分", "hot": True,
        "desc": "一家每分钟最多推多少条报警进来（``/api/ai/recognize``）。默认 12000 是按"
                "客户口径的峰值 QPS 150（=9000/分）往上留了四分之一放的——这一格挡的是"
                "「写错的循环把 worker 池和账单一起顶穿」，不是拿来做配额管理的，所以别把它"
                "调到峰值以下。超了回 ``RATE_LIMITED`` 并带上还要等几秒，这次不入队、不计费；"
                "没超但队列已经堵了，照旧是 ``data`` 里那格排队信号（只告知、不拦）。"
                "填 0 = 不限。",
    },
    # --- 模型调用：所有流程共用的 HTTP 层参数 -------------------------------
    "DASHSCOPE_MODEL": {
        "label": "默认大模型", "group": "模型调用", "kind": "text", "default": "",
        "hot": True, "pattern": MODEL_NAME_PATTERN,
        "pattern_hint": MODEL_NAME_HINT,
        "desc": "没写死模型名的文本调用都吃这一档：文本质检的抽取与合规、工牌质检的"
                "抽取、打标接口两步、摘要接口一步。留空 = 用启动环境的 "
                "DASHSCOPE_MODEL；在这儿设了值就以这儿为准，最迟 5 秒生效、不用重启"
                "（以前只能改环境变量再重启，一次换档要等到下一次启动才认）。"
                "标签提取不吃这儿，它有自己的「标签提取模型」；视觉调用另吃 "
                "DASHSCOPE_VL_MODEL，不在这儿。",
    },
    "DASHSCOPE_VL_MODEL": {
        "label": "视觉理解模型", "group": "模型调用", "kind": "text", "default": "",
        "hot": True, "pattern": MODEL_NAME_PATTERN,
        "pattern_hint": "只能是字母、数字和 . _ : / -，比如 qwen3.8-flash",
        "desc": "图片 + 文本那条调用吃哪一档，和上面「默认大模型」分开：那一档吃对话文本，"
                "这一档要能看图，填错了网关只回「模型不存在」。"
                "报警链路把它当**钉死档**：宏视在请求里带了 model_tier 时先查下面那张"
                "三档对照表，没带才落到这儿。留空 = 用启动环境的 DASHSCOPE_VL_MODEL，"
                "再留空才落到代码兜底 qwen3.8-flash。以前这一项只读环境变量，换一次要重启整个服务。",
    },
    # 三档对照表：宏视在报警请求里写 model_tier=high/mid/low，程序按这三格换模型名。
    # 谁跑实时链路是客户的选择，不是这里能定的事 —— 三行都只是「这个词对应哪个名字」，
    # 没有任何一处代码读高档/中档/低档来做判断或降级，改成一档同名也照跑。
    # 默认值写成非空是刻意的：客户点了高档、这一格却被清空，掉回代码默认的那个名字
    # 比往下落到「视觉理解模型」好 —— 后者等于把客户点名的档静默换掉了。
    "TIER_HIGH_MODEL": {
        "label": "高档模型名（model_tier=high）", "group": "模型调用", "kind": "text",
        "default": "qwen4-max", "hot": True, "pattern": MODEL_NAME_PATTERN,
        "pattern_hint": MODEL_NAME_HINT,
        "desc": "宏视在识别请求里带 model_tier=high 时，视觉感知这一步打给哪个模型。"
                "换成别的名字不用重启（最迟 5 秒生效）；"
                "清空这一格 = 回到这里写的默认名，不会往下掉档 —— 客户点了高档却跑成钉死档，"
                "是最难查的那种静默降级。"
                "实测（11-28，同一张双目抓图、同一份生产提示词、都关思考、各 30 次）："
                "中位 7.4 秒 / P95 8.6 秒。",
    },
    "TIER_MID_MODEL": {
        "label": "中档模型名（model_tier=mid）", "group": "模型调用", "kind": "text",
        "default": "qwen3.7-plus", "hot": True, "pattern": MODEL_NAME_PATTERN,
        "pattern_hint": MODEL_NAME_HINT,
        "desc": "同上，对应 model_tier=mid。实测（同一批 90 次）：中位 11.9 秒 / P95 13.2 秒"
                "—— 三档里最慢的是这一档，不是高档。",
    },
    "TIER_LOW_MODEL": {
        "label": "低档模型名（model_tier=low）", "group": "模型调用", "kind": "text",
        "default": "qwen3.8-flash", "hot": True, "pattern": MODEL_NAME_PATTERN,
        "pattern_hint": MODEL_NAME_HINT,
        "desc": "同上，对应 model_tier=low。实测（同一批 90 次）：中位 8.1 秒 / P95 9.8 秒。"
                "三档都实测能吃图、坐标都回 0~1 归一值，所以「低档」只是便宜和快，"
                "不是能力降级到另一套输出格式。",
    },
    "DASHSCOPE_API_KEY": {
        "label": "模型侧 API Key", "group": "模型调用", "kind": "secret", "hot": True,
        "desc": "打给模型网关的那把钥匙（阿里 DashScope），文本、视觉、ASR 三条路共用。"
                "只写不读：接口回掩码、不进日志，库里存明文是因为运行时要拿它原文发请求。"
                "留空 = 用启动环境的 DASHSCOPE_API_KEY。在这儿设了值最迟 5 秒生效、不用重启。"
                "注意它和后台入口那把 API_KEY 不是一回事：那把是别人调我们接口用的，"
                "这把是我们调模型用的。",
    },
    "PROMPT_PARSE_MODEL": {
        "label": "提示词解析模型", "group": "模型调用", "kind": "text", "default": "",
        "hot": True, "pattern": MODEL_NAME_PATTERN, "pattern_hint": MODEL_NAME_HINT,
        "desc": "编排台「贴一份提示词 → 让模型拆成可配格子」这一步吃哪一档。留空 = 用上面"
                "的「默认大模型」。这一档刻意和流程自己的档位分开：换「标签提取模型」是为"
                "了跑得起，换这一档是为了拆得准，凑在同一档上，改一个设置项会同时动两处"
                "行为。解析只在人点「解析」时打一次，喂进去的是这条流程的全部可写格子加"
                "现值（标签提取实测 7.2 万字 ≈3.5 万 token），只回它要改的那几十行，"
                "实测一次 ≈0.03 元。",
    },
    "PROMPT_PARSE_TIMEOUT_SECS": {
        "label": "提示词解析超时", "group": "模型调用", "kind": "int", "default": 300,
        "min": 30, "max": 900, "unit": "秒", "hot": True,
        "desc": "「贴一份提示词 → 拆成格子」这一步单独等多久，不吃上面的「模型调用超时」。"
                "实测：贴 527 字时 57 秒就回，贴 5,466 字要 186 秒 —— 因为这一笔喂进去 3.8 万"
                "token、模型还要先思考 3,500 多个 token 才吐 JSON，120 秒那条线会把第一遍掐掉、"
                "重打一遍才成（掐掉那遍的钱照花）。这一档留 300 秒是让第一遍就能答完，不用"
                "靠重试。真等到这个数还失败，界面会写「等了 N 秒」，那时再往上调。",
    },
    "LLM_TIMEOUT_SECS": {
        "label": "模型调用超时", "group": "模型调用", "kind": "int", "default": 120,
        "min": 5, "max": 900, "unit": "秒", "hot": True,
        "desc": "单次请求等多久判失败。以前写死 60 秒：稍长一点的返回（思考模式、长对话）"
                "全部超时，重试又把整条 prompt 重发一遍，钱照烧、结果照样缺。这里是所有"
                "流程共用的读超时，标签提取这类长 prompt 的调用建议留到 120 秒以上；"
                "改了它等于改了失败判定，不是改性能。",
    },
    # --- 标签提取：一次调用只管一组维度，字数预算按「组」算 -----------------
    "TAG_LLM_MODEL": {
        "label": "标签提取模型", "group": "标签提取", "kind": "text", "default": "",
        "hot": True, "pattern": MODEL_NAME_PATTERN, "pattern_hint": MODEL_NAME_HINT,
        "desc": "留空 = 跟着上面那一档「默认大模型」（再往上是编排台的段级/节点级覆盖，"
                "节点 > 公共段 > 这儿 > 默认大模型）。这里可以单独给标签提取换一个更便宜"
                "或更听话的模型，不影响其他流程。实测同一条 1.9 万字对话：qwen-max 约 "
                "0.43 元/条、168,962 token，qwen3.8-flash 约 0.04 元/条、84,752 token "
                "且 21/21 维零兜底 —— 这条流程跑在后台、客户看不到，没必要用最贵那档。",
    },
    "TAG_LLM_ATTEMPTS": {
        "label": "每组模型尝试次数", "group": "标签提取", "kind": "int", "default": 2,
        "min": 1, "max": 5, "unit": "次", "hot": True,
        "desc": "一组维度内部的重试上限（JSON 不合法、粗校验不过都算一次）。用完还"
                "不合格就走定向追问一轮，再不行就按「未提及」补齐并记进 quality，"
                "不会让整条流程失败。",
    },
    "TAG_LLM_THINKING": {
        "label": "标签提取思考模式", "group": "标签提取", "kind": "bool", "default": False,
        "hot": True,
        "desc": "只对 qwen3.x 这一代模型下发 enable_thinking，上一代（qwen-max / qwen-plus）"
                "不认这个参数，代码里会自动跳过。默认关：这条流程跑在后台、客户看不到思考"
                "过程，实测同一个分组 prompt 开一次思考多写 6,600~8,800 个思维链 token、"
                "单次耗时从 12 秒涨到 92~137 秒，交出来的维度数和程序修复次数却没变，"
                "等于只买到等待和账单。真打开时代码把这次调用的超时兜到 240 秒下限，"
                "不然「模型调用超时」的 120 秒默认值会把思考全掐成超时重试。",
    },
    "TAG_TARGETED_RETRY": {
        "label": "缺项定向追问", "group": "标签提取", "kind": "bool", "default": True,
        "hot": True,
        "desc": "第一轮没答上的维度，只追问那几项并把不合格原因回灌给模型。关掉就"
                "少一轮调用、直接补「未提及」，省 token 但缺项会变多。",
    },
    "TAG_INPUT_MAX_CHARS": {
        "label": "对话输入上限", "group": "标签提取", "kind": "int", "default": 60000,
        "min": 500, "max": 1_000_000, "unit": "字符", "hot": True,
        "desc": "超过就整步失败、提示分段提交。实测一段 19 分钟的门店对话约 1.9 万字，"
                "这里留的是三倍余量。",
    },
    "TAG_PROMPT_CHAR_BUDGET": {
        "label": "单组 prompt 字数预算", "group": "标签提取", "kind": "int",
        "default": 24000, "min": 2000, "max": 200_000, "unit": "字符", "hot": True,
        "desc": "对话渲染进 prompt 的字数上限。超了按「先截单句、再删员工自说自话」"
                "的顺序裁，裁剪统计写进 quality，方便核对是不是裁掉了证据。",
    },
    # --- ASR：语音转写那条流程（asr_transcribe）的厂商派发与两条时间线 --------
    "ASR_PROVIDER": {
        "label": "默认 ASR 厂商", "group": "ASR", "kind": "text", "default": "",
        "hot": True, "pattern": r"stand_in|qwen3_asr|paraformer|tencent",
        "pattern_hint": "只能填注册表里的 key：stand_in（替身，不花钱）/ qwen3_asr"
                        "（阿里内联）/ paraformer（阿里任务式，带说话人）/ tencent（扩展位）",
        "desc": "语音转写流程没指定 provider 时吃哪一家，留空 = qwen3_asr。这一档只定"
                "默认，页面和提交参数都能单独指定；填了注册表里没有的 key 不会悄悄回落，"
                "那一步直接失败并把可选清单回给你。",
    },
    "ASR_MODEL": {
        "label": "内联转写模型", "group": "ASR", "kind": "text", "default": "",
        "hot": True, "pattern": MODEL_NAME_PATTERN,
        "pattern_hint": "只能是字母、数字和 . _ : / -，比如 qwen3-asr-flash",
        "desc": "qwen3_asr 那一路的模型名，留空 = qwen3-asr-flash。和「默认大模型」是两"
                "回事：那一档吃文本对话，这一档吃音频，换错了厂商只会回「模型不存在」。",
    },
    "ASR_PARAFORMER_MODEL": {
        "label": "任务式转写模型", "group": "ASR", "kind": "text", "default": "",
        "hot": True, "pattern": MODEL_NAME_PATTERN,
        "pattern_hint": "只能是字母、数字和 . _ : / -，比如 paraformer-v2",
        "desc": "paraformer 那一路的模型名，留空 = paraformer-v2。只有这一路回每句的"
                "speaker_id，所以「角色分离」做得成不做得成，实际是这一档决定的。",
    },
    "ASR_TIMEOUT_SECS": {
        "label": "ASR 请求超时", "group": "ASR", "kind": "int", "default": 120,
        "min": 5, "max": 900, "unit": "秒", "hot": True,
        "desc": "单次 HTTP 请求（建任务、轮询一次、取转写 JSON）各自等多久，不吃"
                "「模型调用超时」—— 那一条是文本 chat 的读超时，转写的长尾在厂商排队，"
                "两者一起调会互相牵制。",
    },
    "ASR_POLL_MAX_SECS": {
        "label": "任务式转写总等待", "group": "ASR", "kind": "int", "default": 300,
        "min": 30, "max": 3600, "unit": "秒", "hot": True,
        "desc": "paraformer 建任务后一共轮询多久判超时。单次请求超时管不了它：任务可以"
                "一直 RUNNING，每次都秒回、就是不结束。录音越长厂商排得越久，所以留成"
                "配置项而不是写死。",
    },
    "ASR_INLINE_MAX_MB": {
        "label": "内联录音上限", "group": "ASR", "kind": "int", "default": 10,
        "min": 1, "max": 100, "unit": "MB", "hot": True,
        "desc": "本地上传件转 base64 塞进请求体前的大小闸门（上传接口自己另有一条 50MB）。"
                "内联这条路把整段录音读进内存再膨胀约 4/3 倍，同时在跑几个就可能先把"
                "我们这侧吃穿，所以在读之前就拒，而不是读完了再说。",
    },
    "TENCENT_SECRET_ID": {
        "label": "腾讯云 SecretId", "group": "ASR", "kind": "secret", "default": "",
        "hot": True,
        "desc": "腾讯 ASR 扩展位的凭证之一。在这儿设了值，厂商清单里那一行的「缺凭证」"
                "就当场消失（那一列是读的现值，不是写死的）；但选它仍会失败 —— 签名"
                "transport 还没实现，失败文案会直接说这一点，不会偷偷改用别家糊弄过去。",
    },
    "TENCENT_SECRET_KEY": {
        "label": "腾讯云 SecretKey", "group": "ASR", "kind": "secret", "default": "",
        "hot": True,
        "desc": "和上面那把配对使用，缺一把都不算配齐。",
    },
    # --- AI 值守：报警链路自己的四件事（时区口径、拥塞信号、思考开关、备用档） -----
    "ALARM_MAX_FRAME_PIXELS": {
        "label": "多目切片允许的最大像素", "group": "AI值守", "kind": "int",
        "default": 50_000_000, "min": 1_000_000, "max": 200_000_000, "unit": "像素",
        "hot": True,
        "desc": "双目/三目这类拼接图要先由我方下载并解码成像素才能切，占的是内存而不是"
                "文件大小：一张 0.3 MB 的 PNG 可以是 1 亿像素、解码要吃 286 MB，而 8 MB 的"
                "字节闸门对此毫无办法（那道闸门量的是编码字节）。这一格是内存护栏：超过就"
                "当场报 IMAGE_UNAVAILABLE，不等解码。上限取 5000 万像素（解码约 150 MB），"
                "是百炼视觉侧最大值 1678 万像素的三倍——留足余量，又远不到能把机器吃满的量级。"
                "改这儿立刻生效，不用重启。"
                "【11-23 起休眠】识别流程改成「整张图按一张算一次」，双目三目都不切，"
                "所以这一格今天不在任何活路径上；哪天切片回来，它才重新变成护栏。",
    },
    "ALARM_PLATE_LIST": {
        "label": "车牌名单（比对用）", "group": "AI值守", "kind": "text",
        "default": "", "hot": True,
        "desc": "「陌生车牌进院才提醒」这类规则要比对的名单，逗号分隔的牌面原文"
                "（如「桂DJG627,粤BDX777」）；空格与中间的点我方自己抹掉，大小写不敏感。"
                "**默认留空 = 不判归属**：识别只回传读到的车牌原文，不因此多推或少推一条 —— "
                "名单来源与比对口径还没和宏视定死，先接了就是拿一个没定过的口径去推报警。",
    },
    "ALARM_CROWD_MIN": {
        "label": "几个人算聚集", "group": "AI值守", "kind": "int",
        "default": 3, "min": 2, "max": 20, "unit": "人", "hot": True,
        "desc": "宏视 11-23 定的判据是「形态 + 人数」两个条件一起：光是三四个人分散在"
                "画面各处不算聚集，凑在一起才算。这条是人数那一半的默认值，直接填进感知"
                "提示词的判据里（不写进契约字段，也不加新的返回格），所以改这儿立刻影响"
                "模型怎么判「人员聚集」这个标签。用户想按别的人数设，让他在需求里直接说"
                "数字（「超过 5 个人算聚集」），那句话优先。",
    },
    "ALARM_COUNT_OPTIONS": {
        "label": "数量候选阈值（人工覆盖）", "group": "AI值守", "kind": "text",
        "default": "", "hot": True,
        "desc": "客户说「几个人」「3-5 个人」这种没给准数的数量时，追问那一屏摆的候选阈值"
                "（逗号分隔的正整数，最多 3 个）。**默认留空 = 按客户这句原话里出现的数字推**"
                "（「3 到 5 个人」摆 3 和 5，「五六个人」摆 5 和 6；原话里没数字就不摆按钮，"
                "只留「直接回一句」）。这一格填了就是人工覆盖，不再兜固定的 3/5/10。"
                "点下去回传的是整句「至少 N 个」，与客户自己打一句「超过 8 个」走的是同一条路 "
                "—— 两条路必须能说出同一句话，否则点选能用、打字就废。填 0 = 不给候选按钮。",
    },
    "ALARM_SUSPECT_CONFIDENCE": {
        "label": "低于这个置信度就按「疑似」说", "group": "AI值守", "kind": "float",
        "default": 0.5, "min": 0.1, "max": 0.95, "hot": True,
        "desc": "宏视要的口径：夜里红外黑白、画面远、目标小、被遮挡这些情况下「认得出但"
                "不敢保证」，不能把结果写成确定结论，也不能因为不确证就什么都不回。命中"
                "事件对应目标的最高置信度低于这一格时，business_reason 末尾追加「（疑似：…"
                "＋目标置信度读数）」，字段类型和键集一个都不动 —— 加新格要动对客那 17 格，"
                "这条不需要。",
    },
    "ALARM_TIMEZONE": {
        "label": "值守时段按哪个时区判", "group": "AI值守", "kind": "text", "default": "",
        "hot": True,
        "pattern": r"^$|^[A-Za-z][A-Za-z0-9_+-]*(/[A-Za-z0-9_+-]+){0,2}$",
        "pattern_hint": "IANA 时区名，比如 Asia/Shanghai、Europe/Moscow、UTC；留空 = 认时间戳自带的偏移",
        "desc": "用户配的「22:00~08:00」是设备当地时间，宏视传来的 captured_at 却可能统一"
                "带 UTC 的 Z。留空时按时间戳自带的偏移取小时 —— 时间戳本来就是设备当地"
                "时间时这样是对的；宏视统一给 UTC 就必须在这儿填设备所在时区，否则整个"
                "时段窗偏 8 小时，跨天窗口会判反。填了就把时间戳换算到这个时区再比。",
    },
    "ALARM_QUEUE_WARN": {
        "label": "排队告警阈值", "group": "AI值守", "kind": "int", "default": 20,
        "min": 1, "max": 100000, "unit": "条", "hot": True,
        "desc": "待执行 + 正在执行的任务数达到这个值，识别接口的回执里就带上「建议降速」的"
                "标记，让宏视那边控流。纪要技术接口段要求「高峰达处理上限采取排队策略，并返回"
                "超频警告」。两个数一起算：worker 全占满、队列暂时为空时只看待跑会报「不忙」，"
                "而那正是同步等待要整片超时的时刻。按单节点 worker 数 × 一条报警约 10 秒估："
                "3 个 worker 时 20 条约等于 67 秒的活儿。这不是限流闸门 —— 任务照样登记、"
                "照样排队跑，只是把拥塞如实告诉上游。",
    },
    "ALARM_TURNS_MAX": {
        "label": "一轮对话最多追问几轮", "group": "AI值守", "kind": "int", "default": 8,
        "min": 0, "max": 50, "unit": "轮", "hot": True,
        "desc": "同一个 session_id 里累计说到第几轮就**不再追问**，改回一句收尾话术并把这轮"
                "结束掉（0 = 不限，保持今天「想问几轮问几轮」的行为）。设计上一轮只问一件事，"
                "正常配置两三句就到确认屏；这一格管的是那种一直说不清、又没人按确认的会话——"
                "没有上限时它可以无限挂下去，客户读到的是同一句追问被问第四遍。宏视 11-28 那份"
                "测试维度里明确问了「可以支持沟通几轮、谈不拢怎么结束」。",
    },
    "ALARM_FALLBACK_MODEL": {
        "label": "值守文本备用档", "group": "AI值守", "kind": "text", "default": "",
        "hot": True, "pattern": MODEL_NAME_PATTERN, "pattern_hint": MODEL_NAME_HINT,
        "desc": "意图理解/时间抽取那一路的主档打不通（超时、连接失败、限流 429、模型名"
                "不存在 404、网关 5xx）时换这一档再打一次，不重试原档。留空 = 不换，"
                "失败直接按七类异常码出去。纪要技术接口段：「模型调用异常或限额时自动切换"
                "备用模型，不触发重试」。图片下载不到、鉴权失败不换档 —— 换模型治不了这两种。",
    },
    "ALARM_SLOT_FLOW": {
        "label": "五格逐条确认", "group": "AI值守", "kind": "bool", "default": False,
        "hot": True,
        "desc": "开着时，配置对话按 事件→时间→生效日→区域→勿扰 逐格回显确认："
                "客户这句提过、或我方替客户填了非默认值的那一格才占一屏（12-10 基线：96 句里"
                "客户提到 事件 73%、时间 26%、区域 18%、生效日 9%、勿扰 9%，今天平均 1.92 屏/句）。"
                "默认关 = 照今天这套一次抽完、五格同屏勾选。宏视 App 侧要认 `clarify.slot`/"
                "`slot_total` 之后再由这一家打开。",
    },
    "ALARM_INTENT_V2": {
        "label": "意图判定新链路", "group": "AI值守", "kind": "bool", "default": False,
        "hot": True,
        "desc": "开着时，意图理解那一步多答一格 ``intent``（主体 / 基础类 / 方向 / 位置 / 出处），"
                "程序按判点表（alarm_core.CAPABILITY）核对，**方向那一族的否决权从词表挪到这张表**："
                "客户说的是「被拿走 / 被移动 / 停了」这类我们没有判点的方向时，不再装一条方向相反的"
                "规则，改成说清差在哪一层 + 给能设的那一头（12-11 双跑 102 句：10 句因此不再装，"
                "新增拒绝 0、新增追问 0）。已按「换个能判的写法 + 说破」处理的那两族"
                "（开合状态、学习姿态）不受影响。默认关 = 一个字都不变。",
    },
    "ALARM_SAY_LLM": {
        "label": "界面话术按示例重写", "group": "AI值守", "kind": "bool", "default": False,
        "hot": True,
        "desc": "开着时，逐格确认那几屏要说的那一句由一次独立的小模型调用按「话术示例表」"
                "（app/common/alarm_say.py）重写，并让它判这一屏该挂哪几族风险话、每条写法靠画面里"
                "哪个基础物体认出来（认不出的那条从候选里摘掉，不摆给客户点）。三道闸：不许出现承诺词"
                "或说这一屏点完就生效、不许引用屏上没有的可点项、「」里引起来的名字必须是这一屏真有的"
                "—— 任何一条不过就回退现成那句。另按这一屏要存的那条写法轮换**起手角度**，"
                "免得客户连着设几条看到的都是同一句开头。这张示例表**不在抽取提示词里**，"
                "改它不动 `intent.system` 那个基线号。默认关 = 一个字都不变，也不打这次调用。",
    },
    "ALARM_LLM_THINKING": {
        "label": "值守配置调用开思考", "group": "AI值守", "kind": "bool", "default": False,
        "hot": True,
        "desc": "配置链路那两步（意图理解、时间条件澄清）要不要让模型先思考再作答。"
                "默认关，而且必须由程序明确说关：配置链路用的 qwen3.8-flash **默认是开思考的**，"
                "12-08 台上实测同一句「周六周日全天，出现陌生人就叫人，别管猫狗和车辆」，"
                "不显式关时它先想 5,134 个 token、花 60.9 秒；明确关后 3.2 秒，答题的正文只 "
                "261~263 个 token、前后几乎不变。十句难句（多规则/否定/跨天/数量/外语）逐一比过，"
                "关思考没有丢场景、事件、时段、生效日任何一格，事件写法反而更贴清单原词。"
                "打开它买到的是等待和账单，不是新的格子。这一格要真发到网关，模型名还得在我方"
                "清单里标成「认这个参数」（qwen-max 那代收到它反而拖到 210 秒）；编排台上"
                "「意图理解」「时间条件澄清」两个节点也能各自盖掉这一格。",
    },
    "LLM_COOLDOWN_SECS": {
        "label": "主档打不通后绕开多久", "group": "模型调用", "kind": "int", "default": 60,
        "min": 0, "max": 3600, "unit": "秒", "hot": True,
        "desc": "某个模型刚被记过一次「换档能治」的失败（超时、连不上、429、404、网关 5xx），"
                "接下来这段时间里同类调用**直接走备用档**，不再每条都先撞一次主档；到期后自动"
                "回到「先试主档」，主档还是不通就再冷却一轮。0 = 不冷却，每条都先试主档（这是"
                "11-28 之前的行为）。为什么要有：识别链路一条报警本来就 6~9 秒，主档在故障里"
                "时每条都白撞一次连接超时，客户体感是「切了备用还这么慢」。这张表是进程内的分钟"
                "级调度信息，重启即清 —— 写进库会让一次瞬时故障变成整集群的持久状态。",
    },
    "ALARM_VL_THINKING": {
        "label": "值守视觉调用开思考", "group": "AI值守", "kind": "bool", "default": False,
        "hot": True,
        "desc": "报警识别那两次视觉调用（抓图判定 + 候选区域）要不要让模型先思考再作答。"
                "默认关，而且必须由程序明确说关：这三档（qwen4-max / qwen3.7-plus / "
                "qwen3.8-flash）**默认是开思考的**，实测同一句任务不显式关时它先想 "
                "17~28 个 token 才答题。开与关的差：同一张样张，关 4.2~6.2 秒，开 21~61 秒"
                "—— 多花的时间和钱换来的是措辞，不是新的坐标或新的事件。"
                "这一格要真发到网关，模型名还得在我方清单里标成「认这个参数」"
                "（qwen4-max 不以 qwen3 开头，没标时这个键会被静默丢掉）；要换档找对接人。",
    },
    "ALARM_VL_FALLBACK_MODEL": {
        "label": "值守视觉备用档", "group": "AI值守", "kind": "text", "default": "",
        "hot": True, "pattern": MODEL_NAME_PATTERN, "pattern_hint": MODEL_NAME_HINT,
        "desc": "报警抓图那一路的备用档，判据与上面那条完全一样，只是分开配：主档和文本"
                "主档不是同一个模型，限流和可用性也不同步。它不参与选档 —— 宏视传哪档就用"
                "哪档，这一档只在**那次调用打不通**时才顶上，留空就是没有备用、失败直接按"
                "七类异常码出去。实际出结果的是哪一档记在感知那一步的正文里（排障用，"
                "不在对外契约那几格中），不会拿主档的名字冒领。",
    },
    # --- AI 值守：能力边界清单（宏视定义，改这里不用改代码） -------------------
    "ALARM_SCENES": {
        "label": "值守支持的场景", "group": "AI值守", "kind": "text", "default": "",
        "hot": True,
        "desc": "顿号或逗号分隔。意图理解的场景值域、图片感知的场景枚举、模拟页的场景下拉"
                "都读这一份，留空 = 用代码默认清单。场景只是分类标签，扩它不需要模型有新本事；"
                "但推荐模板（/api/ai/recommend）只覆盖其中一部分，没模板的场景会如实说「暂无推荐」。",
    },
    "ALARM_EVENTS": {
        "label": "事件写法示例（常见标签）", "group": "AI值守", "kind": "text", "default": "",
        "hot": True,
        "desc": "顿号或逗号分隔，留空 = 用代码默认清单。11-23 起这份**不是值域**：识别出什么就回"
                "什么，关注/勿扰不拿它削减，命中由模型按语义判。它只管三处 —— 提示词里的写法示范、"
                "追问时给用户的快捷候选、场景推荐表的默认配。加一个标签等于宣称「画面里认得出来」，"
                "所以扩之前先确认视觉那一档真能稳定输出它，否则界面上只是多一条没人选的候选。",
    },
    "ALARM_LABEL_I18N": {
        "label": "标签显示名（按语言）", "group": "AI值守", "kind": "text", "default": "",
        "hot": True,
        "desc": "一行一门语言，写法 ``en: 人员进入=Person entering; 道路=Road``；留空 = 用代码里"
                "那份英文默认。**只改给人看的显示名，不改规范值** —— 事件/场景这些中文词同时是"
                "规则判据、点选回传的键和库里的历史配置值，换一次就要迁一遍宏视侧存储和我们的"
                "历史结果，而「看得懂」只需要这一格。没在这里给过的语言，界面回退中文原词。",
    },
    "ALARM_UNSUPPORTED": {
        "label": "值守明确不支持的需求", "group": "AI值守", "kind": "text", "default": "",
        "hot": True,
        "desc": "顿号或逗号分隔，留空 = 用代码默认清单。逐条渲染进意图理解提示词的「不支持」段，"
                "模型据此判 supported=false 并给修改建议。把边界写成数据而不是提示词里的散文，"
                "宏视确认能做了就删掉对应一条，不用改代码、不用重新对齐两份文案。",
    },
    "ALARM_CAVEAT_EVENTS": {
        "label": "按推断识别的事件（先降预期那几类）", "group": "AI值守", "kind": "text",
        "default": "", "hot": True,
        "desc": "顿号或逗号分隔，留空 = 用代码默认那 36 个关键词（倒地、跌倒、跑出、钱箱、拿着、吸烟、聚集、多人、无人、孩子、独自…，按语料里 35 行「有条件能」的判定依据归族）。命中的事件在**确认屏与"
                "识别归因里各挂一句**「这一类是按姿态和位置推断的，单帧会误判，建议当线索用」"
                "——与「疑似」不同：那句说这一帧没看清（看把握度），这句说这一类本来就靠推断"
                "（不看把握度）。**条目请写关键词，不要写完整事件名**：默认那份写「牲畜倒地」时，"
                "客户说「有牛倒地」落成「牛倒地」，两个词互不包含、那句就不出了；写成「倒地」"
                "把牛、羊、人一并盖住。「进入 / 经过 / 离开」不在这份里——归因本来就有那句单帧说明，"
                "再挂一遍只会稀释。加一类场景改这一格即可，不用发版。",
    },
}

# 允许写进 DB 的 key（其余只读展示，改了也没人读）。
# FLOW_DB_URL / FLOW_STORE_BACKEND 现在压根不在 SPEC 里 —— 连接串属于启动环境，
# 页面既看不到也不接受；这里再减一次是防御，防止以后有人把它们加成只读展示项后
# 顺手能从设置接口落库。
WRITABLE = set(SPEC) - {"FLOW_STORE_BACKEND", "FLOW_DB_URL"}

#: 第一批「可以按家设」的格子（12-01）。判据只有一条：这一格改的是**这一家**的
#: 行为（花多少钱、认哪些事件、结果投到哪儿），还是这台机器怎么跑。
#: 所以执行/存储/保留/轮询那几组不进 —— 它们是全进程共用的，按家设会出现
#: 「A 家把并发调到 1，B 家跟着排队」；入口密钥（API_KEY）也不进，机器调用各家
#: 已经有 ``qk-`` 那一条路。ASR 与标签提取那两组留着第二批：它们是另一条产品线，
#: 今天没有租户在自己的页面上调它们。
#: 页面渲染、写入白名单、测试断言都从这里来，不再另列一份。
TENANT_KEYS: tuple[str, ...] = (
    # 模型：钥匙 + 档位 + 超时
    "DASHSCOPE_API_KEY", "DASHSCOPE_MODEL", "DASHSCOPE_VL_MODEL",
    "TIER_HIGH_MODEL", "TIER_MID_MODEL", "TIER_LOW_MODEL", "LLM_TIMEOUT_SECS",
    # 回调：投哪儿、怎么签、失败怎么退
    "CALLBACK_URL_DEFAULT", "CALLBACK_SIGN_SECRET", "CALLBACK_TIMEOUT",
    "CALLBACK_MAX_ATTEMPTS", "CALLBACK_RETRY_BACKOFF",
    # 值守链路的模型备档、思考开关与图片上限
    "ALARM_FALLBACK_MODEL", "ALARM_VL_FALLBACK_MODEL", "ALARM_VL_THINKING",
    "ALARM_LLM_THINKING",
    "ALARM_MAX_FRAME_PIXELS",
    # 判据：多密算聚集、多虚算可疑、对话多少轮、时段按哪个钟
    "ALARM_CROWD_MIN", "ALARM_COUNT_OPTIONS", "ALARM_PLATE_LIST", "ALARM_SUSPECT_CONFIDENCE", "ALARM_TURNS_MAX", "ALARM_TIMEZONE",
    # 五格逐条确认的开关（12-10 基线定的 B 口径）：off = 今天这套一次抽完；on = 逐格回显确认
    "ALARM_SLOT_FLOW",
    # 界面话术按示例重写（判据与回退闸见 common/alarm_say.py）
    "ALARM_SAY_LLM",
    # 意图判定新链路（S1 只算不用，S3 才切行为）
    "ALARM_INTENT_V2",
    # 清单：这一家认哪些场景/事件、哪些明确不做、哪几类是推断的、标签怎么说
    "ALARM_SCENES", "ALARM_EVENTS", "ALARM_UNSUPPORTED", "ALARM_CAVEAT_EVENTS",
    "ALARM_LABEL_I18N",
)


def tenant_keys() -> frozenset[str]:
    """这一家能设的那几格（与 WRITABLE 取交，防止名单里留着一条已经删掉的键）。"""
    return frozenset(TENANT_KEYS) & frozenset(WRITABLE)


class SpecError(ValueError):
    """配置项校验不通过。"""


# ---------------------------------------------------------------------------
# 进程内缓存
# ---------------------------------------------------------------------------
_vals: dict[str, str] = {}        # DB 里的覆盖值（已转字符串）
_tvals: dict[str, dict[str, str]] = {}   # 租户覆盖：{tenant_id: {cfg_key: 值}}
_loaded_at = 0.0
_TTL = 5.0                        # 其他进程最迟 5 秒内看到新值

#: 当前这一趟取值该按哪家算。由入口绑好（接口鉴权那一头、worker 认领任务那一头），
#: 读侧自己现读 —— 与 ``llm_client._task_usage`` 同一只桶的道理：吃配置的调用点在几十处
#: （感知、提示词、清单、回调投递），把 tenant_id 一路传下去要么改一遍签名，
#: 要么每处记得传，漏一处就是「这家明明配了却走了平台默认」。
_tenant_scope: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "settings_tenant_scope", default=None)


def open_tenant_scope(tenant_id: str | None) -> contextvars.Token:
    """把「现在算哪家」绑上，返回 token 给 ``reset_tenant_scope``。"""
    return _tenant_scope.set((tenant_id or "").strip() or None)


def reset_tenant_scope(token: contextvars.Token) -> None:
    try:
        _tenant_scope.reset(token)
    except ValueError:       # 跨任务 reset（asyncio.create_task 复制过上下文）不当错误
        pass


def tenant_scope() -> str | None:
    """当前绑上的那家；没绑给 ``None``（= 只看平台级）。"""
    return _tenant_scope.get()


def scoped_value(key: str, tenant_id: str | None = None) -> tuple[str | None, str]:
    """这一格现在对**哪家**生效 + 来源（tenant / db / env / default）。

    ``tenant_id`` 不传就吃当前作用域；传 ``""`` 是明确说「别看租户覆盖」，
    设置中心那一面列平台值时走这条。
    """
    scope = tenant_id if tenant_id is not None else tenant_scope()
    if scope:
        v = _tvals.get(scope, {}).get(key)
        if v is not None and v != "":
            return v, "tenant"
    return raw_value(key)


def _env(name: str) -> str | None:
    raw = os.getenv(name)
    if raw is None:
        return None
    raw = raw.strip()
    return raw or None


def _coerce(spec: dict, raw: str) -> Any:
    """把字符串按 kind 转成值；不合法抛 SpecError。"""
    kind = spec["kind"]
    if kind in ("text", "secret", "ints"):
        return raw
    if kind == "bool":
        return raw.strip().lower() in ("1", "true", "yes", "y", "on")
    try:
        num = float(raw)
    except ValueError:
        raise SpecError(
            f"{spec['label']} 要填数字（单位 {spec.get('unit') or '—'}），实为 {raw!r}") from None
    if kind == "int":
        num = int(num)
        lo, hi = spec.get("min"), spec.get("max")
        if lo is not None and num < lo or hi is not None and num > hi:
            raise SpecError(f"{spec['label']} 应在 {lo}~{hi} 之间，实为 {num}")
    return num


def validate(key: str, raw: str) -> str:
    """校验并规范化写入值，返回要落库的字符串。"""
    spec = SPEC.get(key)
    if spec is None:
        raise SpecError(f"未知配置项: {key}")
    if key not in WRITABLE:
        raise SpecError(f"{spec['label']} 只能在启动环境里配置，页面改了也没人读")
    raw = (raw or "").strip()
    if raw == "":
        return ""                      # 空串表示删除覆盖、回落到 env/默认
    # 形态校验放在删除语义之后：留空永远是合法的（那是「恢复默认」的写法，不是坏值）。
    # 这层不是装饰：默认大模型这一档吃的是六个不带模型名的文本调用，填进去一个中文词
    # 或带空格的名字，网关只会回「模型不存在」，报错点离改动点隔了三四个流程，排查起来
    # 像是模型的问题而不是配置的问题——写入时就拒掉。
    pat = spec.get("pattern")
    if pat and not re.fullmatch(pat, raw):
        raise SpecError(f"{spec['label']} 不像合法取值：{raw!r}。"
                        f"{spec.get('pattern_hint') or '填写格式不对'}；"
                        f"留空表示回落默认")
    if spec["kind"] == "ints":
        parts = [p.strip() for p in raw.split(",") if p.strip()]
        try:
            vals = [int(p) for p in parts]
        except ValueError:
            raise SpecError(f"{spec['label']} 要写成逗号分隔的整数") from None
        if not vals or any(v < 0 for v in vals):
            raise SpecError(f"{spec['label']} 每项都要是非负整数")
        return ",".join(str(v) for v in vals)
    if spec["kind"] == "bool":
        return "true" if raw.lower() in ("1", "true", "yes", "y", "on") else "false"
    _coerce(spec, raw)                 # 校验（越界会抛），落库统一存字符串
    return raw


# ---------------------------------------------------------------------------
# 读侧（同步取值，走缓存；缓存由 async load 填）
# ---------------------------------------------------------------------------
def raw_value(key: str) -> tuple[str | None, str]:
    """当前生效的原始字符串 + 来源（db / env / default）。"""
    v = _vals.get(key)
    if v is not None and v != "":
        return v, "db"
    v = _env(key)
    if v is not None:
        return v, "env"
    return None, "default"


def get_str(key: str, tenant_id: str | None = None, default: str = "") -> str:
    # tenant_id 在六 getter 里统一坐第二位：写反了会把一家之 id 当成默认值吃掉，当场查不出。
    spec = SPEC.get(key, {})
    raw, src = scoped_value(key, tenant_id)
    if raw is not None:
        return raw
    d = spec.get("default", default)
    return default if d is None else str(d)


def get_bool(key: str, tenant_id: str | None = None) -> bool:
    spec = SPEC[key]
    raw, _ = scoped_value(key, tenant_id)
    if raw is None:
        return bool(spec.get("default", False))
    return raw.strip().lower() in ("1", "true", "yes", "y", "on")


def get_int(key: str, tenant_id: str | None = None) -> int:
    spec = SPEC[key]
    raw, _ = scoped_value(key, tenant_id)
    if raw is None:
        return int(spec.get("default", 0))
    try:
        return int(float(raw))
    except ValueError:
        return int(spec.get("default", 0))


def get_float(key: str, tenant_id: str | None = None) -> float:
    spec = SPEC[key]
    raw, _ = scoped_value(key, tenant_id)
    if raw is None:
        return float(spec.get("default", 0))
    try:
        return float(raw)
    except ValueError:
        return float(spec.get("default", 0))


def get_ints(key: str, tenant_id: str | None = None) -> tuple[int, ...]:
    """退避表：逗号分隔。非法值回落默认，不抛 —— 热路径上不能因为它挂掉。"""
    raw, _ = scoped_value(key, tenant_id)
    raw = raw or str(SPEC[key].get("default", ""))
    try:
        vals = tuple(int(p) for p in raw.split(",") if p.strip() != "")
    except ValueError:
        return tuple(int(p) for p in str(SPEC[key]["default"]).split(","))
    return vals or tuple(int(p) for p in str(SPEC[key]["default"]).split(","))


def get_secret(key: str, tenant_id: str | None = None) -> str:
    """密钥类：这家 > DB > env，取不到返回空串（调用方按「未配置」处理）。"""
    raw, _ = scoped_value(key, tenant_id)
    return raw or ""


def secret_source(key: str) -> str:
    """这把钥匙是从哪一层取到的（tenant / db / env / default=没配）。

    报错句要用它：「你们家那一格设过但被打回」和「平台压根没配」是两条排查路，
    合成一句「未设置（请 set/export 环境变量）」会让人在客户自己的部署里找环境变量。
    """
    return scoped_value(key)[1]


# ---------------------------------------------------------------------------
# 与 DB 的往来
# ---------------------------------------------------------------------------
async def load(force: bool = False) -> dict[str, str]:
    """把 flow_settings（和这家的覆盖）读进进程缓存。TTL 内重复调用直接返回旧值。"""
    global _vals, _tvals, _loaded_at
    if not force and time.monotonic() - _loaded_at < _TTL:
        return _vals
    from sqlalchemy import text

    from common import task_db

    try:
        async with task_db.session() as s:
            rows = (await s.execute(
                text("SELECT cfg_key, cfg_value FROM flow_settings"))).all()
    except Exception:
        # 表还没建（老库、或单测用的内存库）：只认 env，不能让读侧炸
        return _vals
    _vals = {k: v for k, v in rows}
    # 租户那张分开兜：老库上它还不存在，这时「有覆盖」这件事整体不成立，
    # 但平台级那一层必须照常更新 —— 不能因为一张新表把设置中心拖回 5 秒前的旧值。
    try:
        async with task_db.session() as s:
            trows = (await s.execute(text(
                "SELECT tenant_id, cfg_key, cfg_value FROM flow_tenant_settings"))).all()
        scoped: dict[str, dict[str, str]] = {}
        for tid, key, value in trows:
            scoped.setdefault(tid, {})[key] = value
        _tvals = scoped
    except Exception:
        _tvals = {}
    _loaded_at = time.monotonic()
    return _vals


def invalidate() -> None:
    """写完调用：让本进程立刻看到新值。"""
    global _loaded_at
    _loaded_at = 0.0


async def set_many(vals: dict[str, str], updated_by: str = "admin") -> dict[str, str]:
    """批量落库。先全量校验，有任何一项不合法就整批不写。"""
    from sqlalchemy import text

    from common import task_db

    clean: dict[str, str] = {}
    for key, raw in (vals or {}).items():
        clean[key] = validate(key, "" if raw is None else str(raw))
    if not clean:
        return {}

    async with task_db.session() as s:
        for key, value in clean.items():
            if value == "":
                await s.execute(text("DELETE FROM flow_settings WHERE cfg_key=:k"),
                                {"k": key})
                continue
            await _upsert(s, key, value, updated_by)
        await s.commit()
    # 写的那一端立刻要看到新值：同步读侧（result_refs / task_repo）不会去 await，
    # 只 invalidate 等于「下一次 load 之后才生效」。所以先就地更新本进程缓存，
    # 再 invalidate 让其他进程在 TTL 到期时重读。
    for key, value in clean.items():
        if value == "":
            _vals.pop(key, None)
        else:
            _vals[key] = value
    invalidate()
    return clean


async def _upsert(s, key: str, value: str, updated_by: str) -> None:
    """一行设置的幂等写。方言分支照抄步骤表的做法（MySQL / SQLite 语法不同）。"""
    from sqlalchemy.dialects import mysql, sqlite

    from common import task_db

    dialect = task_db.dialect_name()
    if dialect == "mysql":
        stmt = mysql.insert(task_db.FlowSettingRow).values(
            cfg_key=key, cfg_value=value, updated_by=updated_by)
        stmt = stmt.on_duplicate_key_update(
            cfg_value=stmt.inserted.cfg_value, updated_by=stmt.inserted.updated_by)
    elif dialect == "sqlite":
        # SQLite 的「刚插入的那一行」叫 excluded（MySQL 那边叫 inserted），
        # SQLAlchemy 2.0 的两个方言对象暴露的别名属性不一样，不能混用。
        stmt = sqlite.insert(task_db.FlowSettingRow).values(
            cfg_key=key, cfg_value=value, updated_by=updated_by)
        stmt = stmt.on_conflict_do_update(
            index_elements=["cfg_key"],
            set_={"cfg_value": stmt.excluded.cfg_value,
                  "updated_by": stmt.excluded.updated_by})
    else:
        raise SpecError(f"不支持的数据库方言: {dialect}")
    await s.execute(stmt)


async def reset(keys: list[str]) -> int:
    """删掉 DB 覆盖，回落到 env / 默认值。"""
    from sqlalchemy import text

    from common import task_db

    n = 0
    async with task_db.session() as s:
        for key in keys:
            r = await s.execute(text("DELETE FROM flow_settings WHERE cfg_key=:k"),
                                {"k": key})
            n += r.rowcount or 0
        await s.commit()
    for key in keys:
        _vals.pop(key, None)
    invalidate()
    return n


def current_overrides() -> dict[str, str]:
    """缓存里的 DB 覆盖值（密钥项在 list_all 里会被掩掉）。"""
    return dict(_vals)


# ---------------------------------------------------------------------------
# 与 DB 的往来（租户级覆盖）
# ---------------------------------------------------------------------------
async def set_many_tenant(tenant_id: str, vals: dict[str, str],
                          updated_by: str = "admin") -> dict[str, str]:
    """一家的覆盖批量落库。校验吃的是**同一份 SPEC** —— 平台不许写的键这家也不许写，
    范围、形态、模型名那条正则全都一样，不设第二套判据。

    留空 = 撤掉这一格（等于删行），下一次取值回落到平台那一份；与设置中心
    「恢复默认」同一语义，页面上不摆两个按钮。
    """
    from sqlalchemy import text

    from common import task_db

    tid = (tenant_id or "").strip()
    if not tid:
        raise SpecError("缺租户号：一家的覆盖得落到某一家头上")
    # 名单之外的键在这儿就拒：光靠「页面不显示」拦不住直接打接口的调用，而写进去也没人读
    # —— 读侧吃的是作用域，作用域只在这一家提交/执行时绑上，进程级那几格绑了反而出怪事。
    allowed = tenant_keys()
    for key in vals or {}:
        if key not in allowed:
            spec = SPEC.get(key)
            raise SpecError(
                f"「{spec['label'] if spec else key}」不按租户设"
                + ("：它是这台机器怎么跑的，不是这一家的行为" if spec else "：配置里没有这一项"))
    clean = {key: validate(key, "" if raw is None else str(raw))
             for key, raw in (vals or {}).items()}
    if not clean:
        return {}

    async with task_db.session() as s:
        for key, value in clean.items():
            if value == "":
                await s.execute(text(
                    "DELETE FROM flow_tenant_settings WHERE tenant_id=:t AND cfg_key=:k"),
                    {"t": tid, "k": key})
                continue
            await _upsert_tenant(s, tid, key, value, updated_by)
        await s.commit()

    bucket = _tvals.setdefault(tid, {})
    for key, value in clean.items():
        if value == "":
            bucket.pop(key, None)
        else:
            bucket[key] = value
    if not bucket:
        _tvals.pop(tid, None)
    invalidate()
    return clean


async def reset_tenant(tenant_id: str, keys: list[str]) -> int:
    """撤掉这一家的这几格覆盖，让它们回落到平台值（不是撤掉平台值本身）。"""
    from sqlalchemy import text

    from common import task_db

    tid = (tenant_id or "").strip()
    if not tid or not keys:
        return 0
    n = 0
    async with task_db.session() as s:
        for key in keys:
            r = await s.execute(text(
                "DELETE FROM flow_tenant_settings WHERE tenant_id=:t AND cfg_key=:k"),
                {"t": tid, "k": key})
            n += r.rowcount or 0
        await s.commit()
    bucket = _tvals.get(tid)
    if bucket:
        for key in keys:
            bucket.pop(key, None)
        if not bucket:
            _tvals.pop(tid, None)
    invalidate()
    return n


async def _upsert_tenant(s, tenant_id: str, key: str, value: str,
                         updated_by: str) -> None:
    """一行租户覆盖的幂等写。方言分支照抄 ``_upsert``（两家共用一份写法）。"""
    from sqlalchemy.dialects import mysql, sqlite

    from common import task_db

    dialect = task_db.dialect_name()
    if dialect == "mysql":
        stmt = mysql.insert(task_db.FlowTenantSettingRow).values(
            tenant_id=tenant_id, cfg_key=key, cfg_value=value, updated_by=updated_by)
        stmt = stmt.on_duplicate_key_update(
            cfg_value=stmt.inserted.cfg_value, updated_by=stmt.inserted.updated_by)
    elif dialect == "sqlite":
        stmt = sqlite.insert(task_db.FlowTenantSettingRow).values(
            tenant_id=tenant_id, cfg_key=key, cfg_value=value, updated_by=updated_by)
        stmt = stmt.on_conflict_do_update(
            index_elements=["tenant_id", "cfg_key"],
            set_={"cfg_value": stmt.excluded.cfg_value,
                  "updated_by": stmt.excluded.updated_by})
    else:
        raise SpecError(f"不支持的数据库方言: {dialect}")
    await s.execute(stmt)


def current_tenant_overrides(tenant_id: str) -> dict[str, str]:
    """缓存里这一家的覆盖（密钥项在 list_scoped 里会被掩掉）。"""
    return dict(_tvals.get((tenant_id or "").strip(), {}))


# ---------------------------------------------------------------------------
# 给页面看的清单
# ---------------------------------------------------------------------------
def _mask(raw: str) -> str:
    if not raw:
        return ""
    if len(raw) <= 8:
        return "*" * len(raw)
    return f"{raw[:3]}{'*' * 6}{raw[-2:]}"


def _entry(key: str, spec: dict, raw: str | None, src: str) -> dict:
    """一格的展示形态：当前生效值 + 来源 + 默认值 + 是否热生效。密钥只给掩码。"""
    kind = spec["kind"]
    if kind == "secret":
        cur = _mask(raw or "")
        dft = _mask(str(spec.get("default", "") or ""))
        editable = True
    else:
        cur = raw if raw is not None else str(spec.get("default", ""))
        dft = str(spec.get("default", ""))
        editable = key in WRITABLE
    cur_typed = dft_typed = None
    if kind != "secret":
        try:
            cur_typed = _coerce(spec, cur) if cur != "" else None
            dft_typed = spec.get("default")
        except (SpecError, ValueError):
            cur_typed = cur
    return {
        "key": key,
        "label": spec["label"],
        "group": spec["group"],
        "kind": kind,
        "unit": spec.get("unit", ""),
        "value": cur_typed if cur_typed is not None else cur,
        "default": dft_typed if dft_typed is not None else dft,
        "source": src,
        "hot": bool(spec.get("hot")),
        "min": spec.get("min"),
        "max": spec.get("max"),
        "desc": spec.get("desc", ""),
        "editable": editable,
        "masked": kind == "secret",
        "has_value": bool(raw),
    }


def list_all() -> list[dict]:
    """平台级那一份清单（来源只会是 db / env / default，不看任何一家的覆盖）。"""
    return [_entry(key, spec, *raw_value(key)) for key, spec in SPEC.items()]


def list_scoped(tenant_id: str) -> list[dict]:
    """某一家的清单：**只列这一家能设的那几格**（``TENANT_KEYS``）。

    ``overridden`` 给页面打「这家自己配过」那个徽标用；``platform_value`` 是撤掉覆盖之后
    会落到的值 —— 客户问「这一格不填是多少」时要能当场答，不用他去猜平台那一份。
    """
    tid = (tenant_id or "").strip()
    allowed = tenant_keys()
    out = []
    for key, spec in SPEC.items():
        if key not in allowed:
            continue
        raw, src = scoped_value(key, tid)
        e = _entry(key, spec, raw, src)
        e["overridden"] = src == "tenant"
        prow, psrc = raw_value(key)
        pe = _entry(key, spec, prow, psrc)
        e["platform_value"] = pe["value"]
        e["platform_source"] = psrc
        out.append(e)
    return out


# ---------------------------------------------------------------------------
# 后台口令：库里只存哈希
# ---------------------------------------------------------------------------
_PBKDF2_ROUNDS = 120_000


def hash_passcode(plain: str) -> str:
    """PBKDF2-SHA256 + 随机盐。库里只存这一串，不可逆推。"""
    salt = _secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", plain.encode("utf-8"), salt, _PBKDF2_ROUNDS)
    return f"pbkdf2${_PBKDF2_ROUNDS}${salt.hex()}${dk.hex()}"


def verify_passcode(stored: str, plain: str) -> bool:
    try:
        scheme, rounds, salt_hex, hash_hex = (stored or "").split("$")
        if scheme != "pbkdf2":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", plain.encode("utf-8"),
                                 bytes.fromhex(salt_hex), int(rounds))
        return hmac.compare_digest(dk.hex(), hash_hex)
    except Exception:
        return False
