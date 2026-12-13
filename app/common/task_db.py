# -*- coding: utf-8 -*-
"""任务真相库（DB 当真相）：flow_tasks / flow_task_steps / flow_task_events 三张表。

设计约定
--------
1. **不复用框架私有 Base**。``agentscope.app.storage._sql`` 的 ``_Base`` 是模块私有的
   （其源码注释明说 users never see it），继承它会在框架升级时撞车。业务表用自己的
   ``DeclarativeBase``，只共用同一个数据库 URL。

2. **需要被 WHERE/索引命中的字段单列存放，步骤结果按步骤一行存**
   （``flow_task_steps``，主键 ``(task_id, step_name)``）。以前所有步骤输出挤在
   ``flow_tasks.payload`` 一列 JSON 里，每完成一步都要把「含此前全部步骤」的整份
   JSON 覆盖写回去：单步正文 150KB、9 步就是 ``150KB × (1+2+…+9) ≈ 6.75MB`` 的写
   放大，还要和心跳续约抢同一行的行锁。拆成一行一步之后写量是线性的，正文另存
   gzip 后的 BLOB，读取侧按需解压。断点下标、租约、状态这些调度要用的字段仍在
   ``flow_tasks`` 上，由持有租约的 worker 单点更新。

3. **时间全部由 Python 侧算好再绑定进 SQL**（UTC naive datetime），不用 ``NOW()`` 等
   方言函数，保证 MySQL / SQLite 行为一致。

4. **一套映射类跑两种库**：MySQL（生产/RDS）与 SQLite（本机自测）由 ``DB_BACKEND``
   一个开关切，长文本列、自增主键、upsert 三处按方言分支（``with_variant`` /
   ``dialect_name()``）。URL 的唯一口径在 :mod:`common.db_config`，框架会话存储与
   业务表从同一处取，所以「没配 MySQL 的开发机」落在本地 SQLite 上，
   「DB 当真相」照样成立，不存在第二套内存实现要维护。

状态机
------
    pending -> running -> succeeded
                   \\---> failed            （重试次数用尽）
                   \\---> awaiting          （FlowSuspend 挂起，不占 worker）
                   \\---> running           （resume 后重新入队续跑）
    awaiting -> pending                    （人工决策注入后重新排队）
    pending  -> canceled                   （还没开跑，直接取消）
    running  -> canceling -> canceled      （已开跑，worker 在步骤边界协作退出）
"""
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    DateTime,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.mysql import LONGBLOB, LONGTEXT
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# 长文本在两种库上的落差：SQLite 的 TEXT 没有实际上限，MySQL 的 TEXT 是 64KB**字节**
# —— 中文 utf8mb4 三字节日语约两万个字就顶到了，而一份业务提示词动辄三五万字。
# 统一在 MySQL 侧换 LONGTEXT，省掉「本地测得好好的、开发库默默截断」这一类账。
_LONGTEXT = Text().with_variant(LONGTEXT, "mysql")

# ---------------------------------------------------------------------------
# 状态常量（字符串存库便于人肉排查；集中定义避免各处拼写漂移）
# ---------------------------------------------------------------------------
PENDING = "pending"
RUNNING = "running"
AWAITING = "awaiting"
SUCCEEDED = "succeeded"
FAILED = "failed"
CANCELED = "canceled"
# canceling 是「已请求取消、但 worker 还在跑最后一步」的过渡态：取消是协作式的，
# 不强杀协程（否则半成品结果会丢），由 worker 在步骤边界自查后体面退出。
CANCELING = "canceling"

TERMINAL = frozenset({SUCCEEDED, FAILED, CANCELED})
ACTIVE = frozenset({PENDING, RUNNING, AWAITING, CANCELING})  # 非终态：仍可被推进

CALLBACK_PENDING = "pending"
#: 某台投递器正拿着这一条（带租约，见 ``task_repo.claim_callback_batch``）。
CALLBACK_SENDING = "sending"
CALLBACK_SUCCEEDED = "succeeded"
CALLBACK_FAILED = "failed"
CALLBACK_SKIPPED = "skipped"  # 任务没带 callback_url

def utcnow() -> datetime:
    """UTC naive datetime —— 全工程唯一取时间的入口，保证库里时区一致。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


# 起止筛选只到「日」这一档：运营在页面上选的是日历上的两天，库里那一列是 UTC naive
# 刻度，中间必须换算一次。换算只留下面这一个入口，接口和用例都点它，不留第二份口径。
_WHEN_DAY = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_WHEN_STAMP = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2}))?(Z|[+-]\d{2}:?\d{2})?$")


def service_offset_minutes() -> int:
    """这台机器相对 UTC 的分钟偏移（+480 = UTC+8）。回给页面，时区不一致时看得见。"""
    return int(datetime.now().astimezone().utcoffset().total_seconds() // 60)


def _offset_minutes(raw: str | None) -> int:
    if not raw:
        return service_offset_minutes()
    if raw == "Z":
        return 0
    sign = 1 if raw[0] == "+" else -1
    body = raw[1:].replace(":", "")
    return sign * (int(body[:2]) * 60 + int(body[2:]))


def when_to_utc(text: str, *, end: bool = False) -> datetime:
    """把「起/止日期」读成能直接和 ``created_at`` 比的 UTC naive datetime。

    - ``YYYY-MM-DD``：起 = 当天 00:00，止 = **次日** 00:00。右开，所以「11-04 ~ 11-04」
      正好是那一天。把止读成当天 00:00 是这种筛选最阴的一次错：当天跑的全部漏掉，页面上
      看着像「那天没任务」。
    - ``YYYY-MM-DDTHH:MM[:SS]``（``T`` 或空格分隔）：按那一刻，``end`` 不再加一天。
    - 末尾可带偏移（``Z`` / ``+08:00``）：带了就按它换算，调用方跨时区部署时自己说清。
      没带就按**服务本地时区**理解 —— 这台机器和运营在同一个时区，页面直接发日期就够，
      接口再把展开后的 UTC 区间和这个偏移一起回显。

    读不出来抛 ``ValueError``，由接口层换成给业务看的那句话。
    """
    s = str(text or "").strip()
    day = _WHEN_DAY.match(s)
    stamp = None if day else _WHEN_STAMP.match(s)
    if not day and not stamp:
        raise ValueError(f"时间格式看不懂：{text!r}（要用 YYYY-MM-DD 或 YYYY-MM-DDTHH:MM）")
    m = day or stamp
    groups = m.groups()
    parts = [int(x) for x in groups[:3]] + ([int(groups[3]), int(groups[4]),
                                             int(groups[5] or 0)] if stamp else [0, 0, 0])
    try:
        naive = datetime(*parts)
    except ValueError as exc:
        raise ValueError(f"日期不存在：{text!r}") from exc
    if day and end:
        naive += timedelta(days=1)
    return naive - timedelta(minutes=_offset_minutes(groups[6] if stamp else None))


class Base(DeclarativeBase):
    """业务表自己的声明式基类（与框架存储层完全隔离）。"""


class FlowTaskRow(Base):
    """一条长耗时流程任务：入参、运行态、结果、租约、回调状态全在这一行。

    每列只挂一个中文名称作为 ``comment``（``SHOW FULL COLUMNS`` / RDS 控制台里能看懂
    这列是干什么的就行），语义细节写在本文件注释里，不往 DDL 里塞长篇说明。
    """

    __tablename__ = "flow_tasks"

    task_id: Mapped[str] = mapped_column(String(32), primary_key=True, comment="任务ID")
    flow_type: Mapped[str] = mapped_column(String(64), nullable=False, comment="流程类型")

    # 业务侧可读标识（如 "badge_qc:demo-001"、告警 event_id）。默认**非唯一**：
    # 看板用同一个 flow_id 反复「运行一次」是合法诉求。同键的非终态任务会被复用
    # （幂等第二层）。
    biz_key: Mapped[str | None] = mapped_column(String(128), comment="业务键")
    # 真正需要 DB 级去重时才填（如 /api/ai/recognize 用 event_id 填），
    # 唯一索引 + MySQL/SQLite 都允许多个 NULL，故普通任务留 NULL 不受约束。
    dedupe_key: Mapped[str | None] = mapped_column(String(128), comment="幂等键")

    # /api/ai/intent 用它查上一轮挂起的任务：多轮对话状态从库里来，不放进程内存。
    session_id: Mapped[str | None] = mapped_column(String(64), comment="会话ID")
    # 提交人/租户标识，仅用于查询与配额归属，调度本身不关心。
    user_id: Mapped[str | None] = mapped_column(String(64), comment="用户ID")
    # 哪一家调用方提交的：由服务端按请求携带的密钥解析出来写死，调用方在 body 里填的不算
    # （否则谁都能把自己的账单挂到别人头上）。看板自己跑的流程为 NULL。
    tenant_id: Mapped[str | None] = mapped_column(String(32), comment="租户ID")

    # 状态机见模块 docstring；默认 pending。
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=PENDING, comment="任务状态",
    )
    # 数字越小越先被 worker 抢走（0-999）。
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=100, comment="优先级")

    # input 是流程 ctx 的初始值，重跑时原样重建；步骤结果见 flow_task_steps 表，
    # 主表不再存整份运行态 JSON。trace 是引擎轨迹的整份覆盖写快照（每步只留元信息，
    # 不留正文），给看板画 DAG 用。
    input: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, comment="入参")
    trace: Mapped[list[Any]] = mapped_column(JSON, default=list, comment="进度快照")
    result: Mapped[dict[str, Any] | None] = mapped_column(JSON, comment="结果")
    error: Mapped[str | None] = mapped_column(Text, comment="错误信息")

    # token 总账：这一次任务真打上来的模型调用量，由 worker 在收尾那几条 UPDATE 里
    # **累加**进来（不是覆盖）。为什么要落成列而不是让人去读步骤正文：明细在
    # flow_task_steps 的 gzip 块里（quality.tokens），SQL 一句 SUM 都动不了它 ——
    # 记了账却看不见总数，「这一家这个月烧了多少」就只能靠人翻任务详情。
    # 只存能相加的四格；换算成钱还差一张价目表，今天没有，就不在这里编一个数。
    usage_prompt_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, comment="输入token")
    usage_completion_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, comment="输出token")
    usage_cached_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, comment="缓存命中token")
    usage_calls: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, comment="模型调用次数")

    suspend_step: Mapped[str | None] = mapped_column(String(64), comment="挂起步骤")
    suspend_index: Mapped[int | None] = mapped_column(Integer, comment="断点下标")
    # 人工决策（确认/驳回等）：worker 一次性取走并清空，注入 ctx["__decision__"]，
    # 防止重跑被误判为已确认。
    decision: Mapped[str | None] = mapped_column(Text, comment="人工决策")

    # attempt 每次抢到租约 +1；业务性失败（步骤自己返回 fail）不消耗 max_attempts。
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=0, comment="已执行次数")
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=3, comment="最大执行次数")
    # 失败退避 30/120/600/1800/7200s；worker 抢活时过滤这一列。
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime, comment="下次重试时间")

    # 租约与心跳：进程被杀后 lease 到期由 sweeper 回收重跑；非执行态为 NULL。
    # processing_node（主机名:随机后缀）是所有写库收尾的校验对象，防僵尸 worker 踩数据。
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime, comment="租约到期时间")
    processing_node: Mapped[str | None] = mapped_column(String(64), comment="执行节点")
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime, comment="心跳时间")

    # 出站回调（outbox 语义：投递状态与任务状态解耦，回调失败不回滚任务）。
    # 留空则 callback_status=skipped；退避 60/300/900/3600/21600s；
    # 投递协程按 callback_status=pending AND callback_next_at<=now 扫描；
    # 第三方说「没收到」时从 callback_last_error 查证据。
    callback_url: Mapped[str | None] = mapped_column(String(512), comment="回调地址")
    callback_status: Mapped[str | None] = mapped_column(String(16), comment="回调状态")
    callback_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, comment="回调重试次数")
    callback_next_at: Mapped[datetime | None] = mapped_column(DateTime, comment="下次回调时间")
    callback_code: Mapped[int | None] = mapped_column(Integer, comment="回调响应码")
    callback_last_error: Mapped[str | None] = mapped_column(Text, comment="回调失败原因")

    # 时间全部由 Python 侧算好再绑定进 SQL（UTC naive），不用 NOW() 等方言函数。
    # started_at 只记首次抢到租约的时间（续跑不覆盖）；awaiting 不算终态。
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, comment="创建时间")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, comment="更新时间")
    started_at: Mapped[datetime | None] = mapped_column(DateTime, comment="开始时间")
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, comment="结束时间")

    __table_args__ = (
        UniqueConstraint("dedupe_key", name="uq_flow_tasks_dedupe_key"),
        Index("ix_flow_type_biz_key", "flow_type", "biz_key"),
        Index("ix_session_id_created", "session_id", "created_at"),
        # 按调用方查：租户门户的列表和汇总都是「这一家 + 这段时间」，没这条索引就是全表扫
        Index("ix_tenant_created", "tenant_id", "created_at"),
        # worker 抢活：WHERE status='pending' AND next_retry_at<=now
        Index("ix_status_next_retry", "status", "next_retry_at"),
        # sweeper 收尸：WHERE status='running' AND lease_expires_at<now
        Index("ix_status_lease", "status", "lease_expires_at"),
        # 回调投递扫描
        Index("ix_callback_status_next", "callback_status", "callback_next_at"),
        {"comment": "流程任务表"},
    )


class FlowTaskStepRow(Base):
    """一个步骤的输出，一行一步（主键 ``task_id + step_name``）。

    原来这些内容挤在 ``flow_tasks.payload`` 一列里，每完成一步都要把此前所有步骤
    的结果整份重写一遍；拆成一行一步之后，第 k 步只写自己那一条。正文走
    ``data``（超过 ``FLOW_STEP_GZIP_MIN`` 字节就 gzip），``preview`` 在写入时就算好
    截断预览，读列表/看板时只取 ``preview``，永远不把大 BLOB 拉进内存；全文由
    ``/api/ai/tasks/{id}/steps/{name}`` 按需取。

    引擎的断点标记（``__suspend_index__`` / ``__suspend_step__``）和后台步骤的错误键
    也复用这张表，键名以 ``__`` 开头，读取侧按前缀区分。
    """

    __tablename__ = "flow_task_steps"

    task_id: Mapped[str] = mapped_column(String(32), primary_key=True, comment="任务ID")
    step_name: Mapped[str] = mapped_column(String(64), primary_key=True, comment="步骤名")
    valuetype: Mapped[str | None] = mapped_column(String(16), comment="结果类型")
    encoding: Mapped[str] = mapped_column(
        String(8), nullable=False, default="json", comment="编码方式",
    )
    # MySQL 侧 BLOB 只有 64KB，装不下转写全文；SQLite 的 BLOB 本身无上限。
    data: Mapped[bytes] = mapped_column(
        LargeBinary().with_variant(LONGBLOB, "mysql"), comment="步骤正文",
    )
    raw_bytes: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, comment="原始字节数",
    )
    stored_bytes: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, comment="入库字节数",
    )
    preview: Mapped[str | None] = mapped_column(
        Text, comment="预览截断",
    )
    truncated: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, comment="预览是否截断",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, comment="写入时间",
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, comment="更新时间",
    )

    __table_args__ = (
        # 清理按写入时间扫（保留策略用），主键已覆盖「按任务取步骤」
        Index("ix_flow_task_steps_created", "created_at"),
        {"comment": "步骤结果表"},
    )


class FlowTaskEventRow(Base):
    """进度事件（append-only）。自增主键天然单调，直接当 SSE 游标用。

    为什么单独一张表而不是塞进 flow_tasks.trace JSON：trace 是「整份覆盖写」，
    并发下会互相踩；事件表只追加，断线重放只要 ``id > after`` 一条查询。
    """

    __tablename__ = "flow_task_events"

    # SQLite 只有 `INTEGER PRIMARY KEY` 才是自增 rowid，BIGINT 会退化成 NOT NULL 且
    # 不自增（插入即 NOT NULL 报错）；MySQL 侧要 BIGINT 才够长期累积。用 variant 兼顾。
    # 这个自增 id 全局单调，直接当 SSE 游标用：Last-Event-ID / after 就是它。
    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"),
        primary_key=True,
        autoincrement=True,
        comment="事件ID",
    )
    task_id: Mapped[str] = mapped_column(String(32), nullable=False, comment="任务ID")
    # 并行组用组名；挂起事件也带步骤名，前端据此高亮「等待确认」的节点。
    step: Mapped[str | None] = mapped_column(String(64), comment="步骤名")
    # start / done / retry / awaiting；awaiting 整条时间线只出现一次，带 reason+options。
    status: Mapped[str] = mapped_column(String(16), nullable=False, comment="事件类型")
    # 目前只有 awaiting 事件用，形如 {reason: 原因, options: [候选答案]}。
    data: Mapped[dict[str, Any] | None] = mapped_column(JSON, comment="附加数据")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, comment="事件时间")

    __table_args__ = (
        Index("ix_task_id_id", "task_id", "id"),
        {"comment": "流程进度事件表"},
    )


class FlowSettingRow(Base):
    """设置中心的落库表：一行一个配置项，只存「覆盖值」。

    优先级是 **本表 > 环境变量 > 代码默认值**，所以这里只登记被页面改过的项；
    删掉一行就等于让该项回落到 env / 默认值（设置页上的「恢复默认」）。
    值统一存字符串，类型和取值范围由 ``common/settings.py`` 的 SPEC 负责校验，
    表本身不做类型约束 —— 加一项配置只改 SPEC，不动 DDL。
    密钥类（API_KEY / CALLBACK_SIGN_SECRET）也存明文在这张表里，因为只有运行时需要
    它原文；读侧接口一律掩码回显，且这张表不应开放给只读角色。后台口令例外，
    存的是 PBKDF2 哈希（ADMIN_PASSCODE），不可逆推。
    """

    __tablename__ = "flow_settings"

    cfg_key: Mapped[str] = mapped_column(String(64), primary_key=True, comment="配置键")
    cfg_value: Mapped[str] = mapped_column(Text, nullable=False, comment="配置值")
    updated_by: Mapped[str | None] = mapped_column(String(64), comment="修改人")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, comment="修改时间",
    )

    __table_args__ = ({"comment": "流程配置覆盖表"},)


class FlowTenantSettingRow(Base):
    """某一家的参数覆盖：一行 = 这家在某个配置键上盖掉的值。

    为什么要有这张表：``flow_settings`` 只有一份，「三档模型名、回调密钥与退避、事件清单、
    区域上限」这些今天只有一格 —— 两家想用不同的档就得改同一格，谁改谁生效。这一张把
    「谁家的」带在主键上，读侧按 **这家 > 全局表 > 环境变量 > SPEC 默认** 回落；
    没在这张表里登记过的家，取到的值与今天逐字节相同。

    值仍然统一存字符串，类型与范围照旧由 ``common/settings.py`` 的 SPEC 校验 ——
    加一项配置还是只改 SPEC，不动 DDL。密钥类存明文（运行时吃原文），读侧接口一律掩码回显。
    """

    __tablename__ = "flow_tenant_settings"

    tenant_id: Mapped[str] = mapped_column(String(32), primary_key=True, comment="租户ID")
    cfg_key: Mapped[str] = mapped_column(String(64), primary_key=True, comment="配置键")
    cfg_value: Mapped[str] = mapped_column(Text, nullable=False, comment="覆盖值")
    updated_by: Mapped[str | None] = mapped_column(String(64), comment="修改人")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, comment="修改时间",
    )

    __table_args__ = (
        Index("ix_tenant_settings_tenant", "tenant_id"),
        {"comment": "租户级配置覆盖表"},
    )


class FlowAdminSessionRow(Base):
    """后台登录会话：一行 = 一个浏览器/一台机器。

    为什么要有这张表：口令只存在 ``flow_settings`` 的哈希里，登录态原先是本机
    localStorage 上的一串无状态 HMAC —— 换台电脑就得重登，谁也说不清「现在谁登着」，
    要踢掉某个人只能改口令把所有人一起踢。落库之后这三件事都变成一行数据。

    主键是会话号的 SHA-256，不是会话号本身：库里被读走也拿不到能用的凭证。
    ``ref`` 是给人看的短编号（撤销接口按它认，16 位以内不会撞），跟凭证无关。
    """

    __tablename__ = "flow_admin_sessions"

    token_hash: Mapped[str] = mapped_column(
        String(64), primary_key=True, comment="会话号的 SHA-256",
    )
    ref: Mapped[str] = mapped_column(String(16), nullable=False, unique=True, comment="短编号")
    ua: Mapped[str | None] = mapped_column(String(200), comment="浏览器串")
    ip: Mapped[str | None] = mapped_column(String(64), comment="来源地址")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, comment="登录时间",
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, comment="最近使用时间",
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, comment="过期时间")
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime, comment="撤销时间（空=还在登录状态）",
    )
    # 11-19 加：一次登录属于哪个角色。以前只有超管一种，会话不需要表态；现在租户管理员
    # 也能登进来，权限判定必须有一个**服务端**的出处 —— 只在前端藏菜单等于没藏。
    # ``role``：``admin`` = 全局口令登进来的超管；``tenant`` = 某家租户的管理口令。
    # ``tenant_id``：只有 role=tenant 时有值，所有列表接口按它强制过滤。
    role: Mapped[str] = mapped_column(
        String(16), nullable=False, default="admin", comment="会话角色 admin|tenant",
    )
    tenant_id: Mapped[str | None] = mapped_column(String(32), comment="所属租户（仅 tenant 角色）")
    # 11-21 加：一次登录对应到**哪个人**。只有 role/tenant_id 时，一家开第二个登录名之后
    # 「谁登着」和「踢掉他」都指不出对象，改某个人的密码也没法只撤销他自己的会话。
    # 可空是给这两列之前已经存在的会话行留的（它们照旧按角色判定，只是说不出名字）。
    username: Mapped[str | None] = mapped_column(String(64), comment="登录名（这次登录用的名字）")
    account_id: Mapped[str | None] = mapped_column(String(32), comment="登录账号ID（按人撤销会话用）")

    __table_args__ = (
        Index("ix_admin_sessions_expires", "expires_at"),
        Index("ix_admin_sessions_tenant", "tenant_id"),
        Index("ix_admin_sessions_account", "account_id"),
        {"comment": "后台登录会话表"},
    )


class FlowTenantKeyRow(Base):
    """一家租户的一把 API Key：一行一把，可以多把并存。

    为什么要拆开：原先 ``flow_tenants.key_hash`` 一格一把，于是「给 OA 一把、给报表
    任务一把、给外包联调一把」做不到 —— 要么共用一把（泄露时无法单独停，轮换时两边
    一起断），要么再开一家租户（那家就多算一份，账单和归属都失真）。

    只存 SHA-256 哈希与前缀，原文只在发放那一次返回；``status`` 停用不删行，
    老任务上的归属才查得到名字。
    """

    __tablename__ = "flow_tenant_keys"

    key_id: Mapped[str] = mapped_column(String(32), primary_key=True, comment="钥匙ID")
    tenant_id: Mapped[str] = mapped_column(String(32), nullable=False, comment="归属租户")
    label: Mapped[str | None] = mapped_column(String(64), comment="用途说明（给谁用的）")
    key_hash: Mapped[str] = mapped_column(
        String(64), nullable=False, unique=True, comment="密钥哈希，认钥匙就靠它",
    )
    key_hint: Mapped[str | None] = mapped_column(String(16), comment="前缀，只用于认人")
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="enabled", comment="enabled|revoked",
    )
    created_by: Mapped[str | None] = mapped_column(String(64), comment="发放人")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, comment="发放时间",
    )
    last_used_at: Mapped[datetime | None] = mapped_column(
        DateTime, comment="最近一次用这把钥匙的时间",
    )
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime, comment="停用时间（空=还在用）",
    )

    __table_args__ = (
        Index("ix_tenant_keys_tenant", "tenant_id", "status"),
        {"comment": "租户API Key表（一家多把）"},
    )


class FlowLoginAccountRow(Base):
    """登录账号：一行一个**人**，一家租户可以有多行，超级管理员也在同一张表里。

    为什么超管和租户账号同表：登录页现在是「登录名 + 密码」两格，判定要先知道这个名字
    属于哪种身份。分开两张表的话，同一个登录名要在两处各查一次才知道归谁，而
    ``flow_settings.ADMIN_PASSCODE`` 那一格还会继续当第二份口令真相 —— 改了账号里的密码，
    设置里那串哈希不会跟着变，两处迟早对不上（「换台电脑就登不进来」就是这么来的）。

    为什么不复用 ``flow_tenant_keys``：那把 ``qk-`` 钥匙是**机器调用**的凭证，只存哈希、
    只在发放时回显一次，不能像密码那样「输错再试」，轮换它还会把正在跑的对接一起打断。
    人和机器各有各的凭证这件事，从上一版继承下来没动。

    ``role``：``admin`` = 超级管理员（``tenant_id`` 为空，能进编排台与设置中心）；
    ``tenant`` = 某家的登录账号（``tenant_id`` 必填，只读自己那家 + 门户）。
    登录名全局唯一、不区分大小写（:func:`common.admin_accounts.clean_username` 落小写）。
    """

    __tablename__ = "flow_login_accounts"

    account_id: Mapped[str] = mapped_column(
        String(32), primary_key=True, comment="账号ID（ac_ + 十六进制）",
    )
    username: Mapped[str] = mapped_column(
        String(64), nullable=False, comment="登录名（全局唯一，登录页第一格填的就是它）",
    )
    role: Mapped[str] = mapped_column(
        String(16), nullable=False, default="tenant", comment="admin=超管 tenant=租户账号",
    )
    tenant_id: Mapped[str | None] = mapped_column(String(32), comment="归属租户（仅 tenant 角色）")
    display_name: Mapped[str | None] = mapped_column(
        String(64), comment="这个账号给谁用（如「运维-张三」「报表只读」）",
    )
    passcode_hash: Mapped[str] = mapped_column(
        String(160), nullable=False, comment="PBKDF2 加盐哈希，不可回读",
    )
    enabled: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, comment="1=可登录 0=停用（数据保留）",
    )
    created_by: Mapped[str | None] = mapped_column(String(64), comment="创建人")
    updated_by: Mapped[str | None] = mapped_column(String(64), comment="最近改动人")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, comment="创建时间",
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, comment="最近改密/改名时间",
    )

    __table_args__ = (
        UniqueConstraint("username", name="uq_flow_login_accounts_username"),
        Index("ix_login_accounts_tenant", "tenant_id", "enabled"),
        Index("ix_login_accounts_role", "role", "enabled"),
        {"comment": "登录账号表（一家多个，超管也在里面）"},
    )


class FlowPromptOverrideRow(Base):
    """提示词分段覆盖：主键 ``(flow_type, node, part)``，一行一段。

    「分段」是指一条 prompt 拆成角色设定 / 红线 / 输出契约 / 提问模板 / 维度定义
    这些可独立改写的块，而不是整条 prompt 一份副本 —— 六个分组共用同一条红线时，
    表里只有 ``("tag_extract", "extract.*", "red_lines")`` 一行，改一次全组生效，
    模型侧的公共前缀也还在。``node`` 允许伪节点名（``extract.*``、``summary.*``）
    表示段级覆盖，``dim:1672`` 表示某个维度的值域这类结构化段。

    ``content`` 存原文，**空串是一次真实覆盖**（这段就是要留空），回落默认值走
    DELETE；这一点和 ``flow_settings`` 不同，那边空串等于删除。校验在
    ``common/prompt_overrides.py`` + 各流程的 ``prompt_parts.py`` 里做，表本身
    不约束内容。
    """

    __tablename__ = "flow_prompt_overrides"

    flow_type: Mapped[str] = mapped_column(String(64), primary_key=True, comment="流程类型")
    node: Mapped[str] = mapped_column(String(64), primary_key=True, comment="节点名")
    part: Mapped[str] = mapped_column(String(32), primary_key=True, comment="段落名")
    content: Mapped[str] = mapped_column(Text, nullable=False, comment="覆盖内容")
    updated_by: Mapped[str | None] = mapped_column(String(64), comment="修改人")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, comment="修改时间",
    )

    __table_args__ = ({"comment": "提示词分段覆盖表"},)


class FlowPromptOverrideHistRow(Base):
    """覆盖表每被写或被删一次，追加一行流水（旧值 + 新值都在）。

    为什么覆盖表自己不够：它按 ``(flow_type, node, part)`` 存「现在这一版」，同一段改第二次
    就把第一次冲掉 —— 业务把预算值域改坏了，界面上既看不到上一版长什么样，也说不出是谁
    哪天改的，只能凭记忆重打。``flow_prompt_docs.rollback`` 那一列只在「贴整份提示词让模型
    拆」那条路上记账，手改一格不留痕，所以补一张只追加的流水表。

    旧值/新值都存，不靠「下一行的旧值 = 上一行的新值」串链：链一断（清理、迁移、漏写）
    整条历史就错位，而这一屏要的只是「把这一格退回那一版」，一行自足最省事。
    ``old_content`` 为 NULL 表示改之前没有覆盖（这一格此前吃代码默认值），``new_content``
    为 NULL 表示这次是删除（回落到段级或默认）。
    """

    __tablename__ = "flow_prompt_override_hist"

    # 和 flow_task_events 同款：SQLite 只有 INTEGER PRIMARY KEY 才自增，BIGINT 会退化成
    # NOT NULL 且不自增（插入即报错），MySQL 侧要 BIGINT 才够长期累积。
    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"),
        primary_key=True, autoincrement=True,
    )
    flow_type: Mapped[str] = mapped_column(String(64), nullable=False, comment="流程类型")
    node: Mapped[str] = mapped_column(String(64), nullable=False, comment="节点名")
    part: Mapped[str] = mapped_column(String(32), nullable=False, comment="段落名")
    action: Mapped[str] = mapped_column(String(8), nullable=False, comment="set/delete")
    old_content: Mapped[str | None] = mapped_column(_LONGTEXT, comment="改之前")
    new_content: Mapped[str | None] = mapped_column(_LONGTEXT, comment="改之后")
    updated_by: Mapped[str | None] = mapped_column(String(64), comment="操作人")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, comment="改动时间",
    )

    __table_args__ = (
        Index("ix_override_hist_target", "flow_type", "node", "part", "created_at"),
        {"comment": "提示词覆盖改动流水表"},
    )


class FlowParamRow(Base):
    """流程预设参数：主键 ``(flow_type, name)``，一行一个具名参数。

    三类 ``kind`` 共用这张表：``prompt`` 是提示词正文里 ``{品牌名}`` 那种变量的
    预设值；``input`` 是任务入参的默认值（提交时不传就用它，传了以传的为准）；
    ``alias`` 是运行参数的只读别名 —— 那一类 ``value`` 恒为空，真正生效的值在
    ``binds_to`` 指向的那一层（设置中心键或节点档位链）里，读的时候现取，绝不
    抄一份进 ``value``，否则同一件事就有两处真相。

    校验都不在表上做：名字合不合法、撞没撞程序自己要用占位符、还有没有提示词段
    在引用它，全在 ``common/flow_params.py`` 与各流程的 ``prompt_parts.py`` 里判。
    """

    __tablename__ = "flow_params"

    flow_type: Mapped[str] = mapped_column(String(64), primary_key=True, comment="流程类型")
    name: Mapped[str] = mapped_column(String(64), primary_key=True, comment="参数名")
    kind: Mapped[str] = mapped_column(String(16), nullable=False, comment="prompt/input/alias")
    value: Mapped[str] = mapped_column(Text, nullable=False, default="", comment="预设值")
    label: Mapped[str | None] = mapped_column(String(64), comment="中文名")
    note: Mapped[str | None] = mapped_column(String(255), comment="说明")
    binds_to: Mapped[str | None] = mapped_column(String(128), comment="别名指向")
    updated_by: Mapped[str | None] = mapped_column(String(64), comment="修改人")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, comment="修改时间",
    )

    __table_args__ = ({"comment": "流程预设参数表"},)


class FlowPromptDocRow(Base):
    """一次「贴一份提示词 → 大模型拆解」留一行，主键 ``(flow_type, doc_id)``。

    为什么不直接写成覆盖、而要停一跳：一份原文能落到 221 个格子里的任意几个，一次
    误解析等于同时改整条流程的判定口径。所以这一行是「还没生效的一次提议」——
    ``state=pending`` 时库里只有这份草稿，``flow_prompt_overrides`` 一个字没动；
    人在界面上逐条勾过、点了生效，才转成 ``applied`` 并把改动落进覆盖表。

    ``raw`` 是业务给的那份原文，``rendered`` 是把勾中的改动机械回填出来的整份文档
    （不是模型另写的一篇，也不是第二次调用 —— 界面上给人看的就是这一份，和运行时的
    生效文本同一来源）。``rollback`` 存生效那一刻各格子的旧值（旧值不存在 = 该删），
    「退回这一版」按它原样还原，不靠 git，也不靠人记得改过什么。
    """

    __tablename__ = "flow_prompt_docs"

    flow_type: Mapped[str] = mapped_column(String(64), primary_key=True, comment="流程类型")
    doc_id: Mapped[str] = mapped_column(String(32), primary_key=True, comment="文档号")
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="pending",
                                       comment="pending/applied/reverted/discarded")
    # MySQL 的 TEXT 只有 64KB（≈2 万汉字），一份原文加回填出来的整份文档随便就超；
    # 和步骤正文同一套处理，长文本在 MySQL 侧一律换 LONGTEXT。
    raw: Mapped[str] = mapped_column(_LONGTEXT, nullable=False, comment="业务原文")
    rendered: Mapped[str] = mapped_column(_LONGTEXT, nullable=False, default="",
                                          comment="解析出的整份文档")
    edits: Mapped[list[Any] | None] = mapped_column(JSON, comment="要落的格子")
    blocked: Mapped[list[Any] | None] = mapped_column(JSON, comment="校验没过的行")
    params: Mapped[list[Any] | None] = mapped_column(JSON, comment="预设变量改动")
    notes: Mapped[list[Any] | None] = mapped_column(JSON, comment="需要改代码的说明")
    usage: Mapped[dict[str, Any] | None] = mapped_column(JSON, comment="token 账")
    rollback: Mapped[list[Any] | None] = mapped_column(JSON, comment="退回这一版的旧值")
    model: Mapped[str | None] = mapped_column(String(64), comment="解析用的模型")
    error: Mapped[str | None] = mapped_column(Text, comment="调用失败原因")
    edit_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, comment="改动行数")
    blocked_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                               comment="被拦行数")
    updated_by: Mapped[str | None] = mapped_column(String(64), comment="操作人")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, comment="解析时间",
    )
    applied_at: Mapped[datetime | None] = mapped_column(DateTime, comment="生效时间")

    __table_args__ = (
        Index("ix_prompt_docs_state", "flow_type", "state", "created_at"),
        {"comment": "提示词解析草稿表"},
    )


class FlowTenantRow(Base):
    """一家调用方（租户）：一行一个可发出去的密钥。

    ``key_hash`` 存的是密钥明文的 SHA-256（十六进制小写），**库里不存原文**，所以
    这一列不能按可逆字段处理：``key_hint`` 只是给后台认人用的前几位的摘要，
    明文只在发放或轮换那一次回显。身份识别走「按 hash 查这一行」，不引入第二套
    token 机制 —— 密钥本身就是凭证。

    ``tenant_id`` 是 ``flow_tasks.tenant_id`` 的归属值，由服务端按请求携带的密钥解析
    后写死，调用方在 body 里填什么都不算。停用只改 ``status`` 与 ``disabled_at``，
    行不删：删了以后这条任务上的归属就查不到名字了，历史账单变成一堆匿名 ID。
    """

    __tablename__ = "flow_tenants"

    tenant_id: Mapped[str] = mapped_column(String(32), primary_key=True, comment="租户ID")
    name: Mapped[str] = mapped_column(String(64), nullable=False, comment="租户名")
    # 11-19 起：一家可以有多把钥匙，**认钥匙只读 flow_tenant_keys**。这两列还留着，是因为
    # 当时删列要人工 ALTER、而那时连的开发库账号发不出 ALTER（现在换成了能 DDL 的账号，
    # 这件事不再是障碍）。收口还是那两句，等有窗口时跑（顺序：先删索引再删列）：
    #   ALTER TABLE flow_tenants DROP INDEX uq_flow_tenants_key_hash;
    #   ALTER TABLE flow_tenants DROP COLUMN key_hash, DROP COLUMN key_hint;
    # 然后把 tenants.py 里 _mirror_primary_key 那一步删掉。跑之前先确认没有旧进程还在读
    # 这两列 —— 库结构删掉而代码还认，那就是一次停机，不是清理。
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False, comment="主密钥哈希（遗留镜像）")
    key_hint: Mapped[str | None] = mapped_column(String(16), comment="密钥前缀")
    # enabled / disabled：只有 enabled 的密钥能用。
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="enabled",
                                        comment="启用状态")
    contact: Mapped[str | None] = mapped_column(String(128), comment="对接人")
    note: Mapped[str | None] = mapped_column(String(255), comment="备注")
    # 11-22 加：**这一家能用哪些控制台功能**，逗号分隔的功能位（如 ``sim``）。
    # 为什么是一列而不是每格一个 bool 列：位会变多（下一个大概率是「上传替身图」「看运行台」），
    # 一列一位意味着每加一格都要动表结构、动映射类、动启动时的补列；逗号列表加一格只动
    # ``common/tenant_features.py`` 那份注册表。为什么不用 JSON：这一列唯一的读法是
    # 「这一格在不在里面」，一次 split 就够，塞 JSON 会让「这一家开了哪些」在库里一眼看不穿，
    # 上一版给老表写的「别在这张表上塞 JSON」那条理由在这儿一样成立。
    # 收权在服务端（``api/_auth.require_feature``），前端菜单只是照这份位画。
    capabilities: Mapped[str] = mapped_column(
        String(255), nullable=False, default="", comment="已开放的功能位，逗号分隔",
    )
    created_by: Mapped[str | None] = mapped_column(String(64), comment="发放人")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, comment="创建时间")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, comment="更新时间",
    )
    disabled_at: Mapped[datetime | None] = mapped_column(DateTime, comment="停用时间")
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, comment="最近调用时间")

    __table_args__ = (
        # 鉴权每次请求都要按 hash 命中这一行，唯一约束同时承担索引和「一把钥匙不撞两家」
        UniqueConstraint("key_hash", name="uq_flow_tenants_key_hash"),
        {"comment": "租户表"},
    )


class FlowModelRow(Base):
    """大模型清单：一行一个登记过的模型名，主键就是名字本身。

    为什么要有这张表：模型名今天散在 28 个自由文本框里（编排台 23 个 + 设置中心 5 个），
    没有一份清单 —— 打错一个字符要等跑一次任务才由网关回「模型不存在」，而「认不认
    ``enable_thinking``」靠 ``name.startswith("qwen3")`` 猜，加一个非 qwen 的模型就会
    出现「页面上开了思考、程序静默不发这个参数」。清单把这两件事变成登记出来的事实。

    **清单是候选，不是闸门**：档位里存的仍是名字字符串，删一行不改变已经在跑的行为，
    所以删之前接口先报「N 处正在用这个名字」。也因此这里和租户表不一样，可以真删：
    历史任务的 ``quality`` 里记的是模型名字面量，不靠这张表反查名字。

    ``thinking`` 三态刻意保留 ``auto``：没登记能力就退回模型族判，与清单上线之前逐字节
    相同。压成 bool 会让「这一行还没表态」和「明确不认」看起来一模一样。
    """

    __tablename__ = "flow_models"

    name: Mapped[str] = mapped_column(String(64), primary_key=True, comment="模型名")
    label: Mapped[str | None] = mapped_column(String(64), comment="中文名")
    # text / vision：都走 chat/completions 这条端点，分开只为了下拉里别把视觉档选进文本步
    purpose: Mapped[str] = mapped_column(String(16), nullable=False, default="text",
                                         comment="用途")
    # auto / on / off：auto = 退回代码里的模型族判断
    thinking: Mapped[str] = mapped_column(String(8), nullable=False, default="auto",
                                          comment="思考开关")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="enabled",
                                        comment="启用状态")
    note: Mapped[str | None] = mapped_column(String(255), comment="备注")
    created_by: Mapped[str | None] = mapped_column(String(64), comment="登记人")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, comment="创建时间")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, comment="更新时间",
    )
    disabled_at: Mapped[datetime | None] = mapped_column(DateTime, comment="停用时间")

    __table_args__ = ({"comment": "大模型清单表"},)


class FlowTestCorpusRow(Base):
    """宏视测试页收进来的一句语料：谁说的、哪把钥匙说的、接口当时回了什么。

    为什么要单独一张表而不是回头查 ``flow_tasks``：任务行是**一轮流程**的账（挂起、
    续跑、回调都在里面），一句"人多的时候提醒我"可能占两三行；导给业务看的是
    「测试人说了什么 → 屏上回了什么 → 落成了哪条规则」这一列对齐的表，
    而且测试人姓名与钥匙用途这两格只在这件事上有意义，不该塞进任务表。

    ``key_hint`` / ``key_label`` 是发钥匙时填的那两格（前缀 + 用途），**只存这两个**：
    密钥本身不落库，导出的时候按这两格分人分组就够。
    """

    __tablename__ = "flow_test_corpus"

    row_id: Mapped[str] = mapped_column(String(32), primary_key=True, comment="记录ID")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, comment="提问时间")
    tenant_id: Mapped[str | None] = mapped_column(String(32), comment="归属租户")
    key_hint: Mapped[str | None] = mapped_column(String(16), comment="钥匙前缀")
    key_label: Mapped[str | None] = mapped_column(String(64), comment="钥匙用途")
    tester: Mapped[str | None] = mapped_column(String(64), comment="测试人")
    session_id: Mapped[str | None] = mapped_column(String(32), comment="会话ID")
    task_id: Mapped[str | None] = mapped_column(String(32), comment="任务ID")
    said: Mapped[str] = mapped_column(Text, comment="测试人那句原话")
    status: Mapped[str | None] = mapped_column(String(16), comment="回包状态")
    code: Mapped[str | None] = mapped_column(String(32), comment="业务码")
    reply: Mapped[str | None] = mapped_column(Text, comment="屏上那句话")
    config_json: Mapped[str | None] = mapped_column(Text, comment="落成的配置")
    lang: Mapped[str | None] = mapped_column(String(8), comment="屏面语言")
    elapsed_ms: Mapped[int | None] = mapped_column(Integer, comment="耗时毫秒")

    __table_args__ = (
        Index("ix_test_corpus_tenant_time", "tenant_id", "created_at"),
        Index("ix_test_corpus_session", "session_id"),
        {"comment": "宏视测试语料表"},
    )


class FlowAlarmRuleRow(Base):
    """AI 值守已保存的规则：一行 = 客户点下一次「保存设置」存进去的那份配置。

    为什么要有这张表：配置今天只有**过程**没有**结果**。自然语言那一路把客户确认下来的
    那份配置写在 ``flow_task_steps`` 的 ``confirm_save`` 步骤正文里 —— 它是「这条流程跑到
    哪一步」的账，不是「这家客户有哪几条规则」的账：按会话查要先把任务行找出来再挑步骤，
    后台清任务（保留窗口按时间清）就把客户配好的规则一起清掉了，而 H5 那一路（客户在界面上
    逐项点齐再保存）连任务行都没有，原先只弹一层「模拟保存」。这一张表把「已保存」这一件事
    单独落一行，两个入口共用同一次写入。

    ``config_json`` 存的是 :func:`common.alarm_core.outward_config` 出来的那一份 —— 也就是
    对客契约字段（scene / focus_events / mute_events / mute_abstract / time_ranges / days /
    region / regions），与接口一回包里的 ``config`` 同一把尺子、同一个出处，不留第二种形状。
    我方内部的记账（``time_said``、``label_ok``、确认状态那些）不落库：库里一套、对客一套，
    早晚漂。

    一条规则改了再存 = 新的一行，不做原地更新：这一张表要回答的是「客户什么时候存过什么」，
    读侧按 ``created_at`` 取最新一条就是现在生效的那份，省掉「当前行 vs 历史行」两种查法。
    """

    __tablename__ = "flow_alarm_rules"

    rule_id: Mapped[str] = mapped_column(String(32), primary_key=True, comment="规则号")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, comment="保存时间")
    tenant_id: Mapped[str | None] = mapped_column(String(32), comment="归属租户")
    session_id: Mapped[str | None] = mapped_column(String(32), comment="会话ID")
    task_id: Mapped[str | None] = mapped_column(String(32), comment="任务ID")
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="h5",
                                        comment="保存入口")
    scene: Mapped[str | None] = mapped_column(String(16), comment="场景")
    lang: Mapped[str | None] = mapped_column(String(8), comment="屏面语言")
    config_json: Mapped[str] = mapped_column(Text, comment="落库的配置")
    confirm_text: Mapped[str | None] = mapped_column(Text, comment="复述句")

    __table_args__ = (
        Index("ix_alarm_rules_session_time", "session_id", "created_at"),
        Index("ix_alarm_rules_tenant_time", "tenant_id", "created_at"),
        {"comment": "AI 值守已保存规则表"},
    )


# ---------------------------------------------------------------------------
# 合规数字员工（PIA 预审）知识底座
# ---------------------------------------------------------------------------
#
# 这四张表存的是「业务口径」，不是代码。客户 11.10–11.14 规则冻结会之前，仓库里
# 只有一份标明 ``demo`` 的结构示例，用来验证链路通不通；真材料到了从后台导入即生效，
# 不需要改任何 .py。所以：
#
# - 每个判断点都要能说出「这条依据来自哪份文件的哪一段」，于是几乎每张表都带
#   ``source_ref``；
# - 口径会改，改完不能悄悄生效，于是每张表都有 ``status``（draft / active / retired）
#   和 ``version``：**主键是「编号 + 版本」，一个编号在库里是一串行而不是一个行**。
#   草稿随便改（写新版本行），推生效时同编号的旧 active 自动退成 retired，退回就是把
#   上一行再推上去。为什么不另开 hist 表：hist 是「当前行的历史副本」，读生效口径要
#   join 或者取最新，等于同一个事实两种查法；这里按版本摊开行，``status='active'``
#   一条 where 就是全部真相。``pia_questions.qno`` 这类编号因此不再是唯一行，
#   「一个编号只有一行生效」由 ``common/pia/knowledge.promote`` 保证。
# - ``flow_tasks`` 那一行只多记一个「这次吃的是哪一版知识底座」的指纹（见
#   ``common/pia/knowledge.fingerprint``），回溯时能对上。


class PiaScenarioRow(Base):
    """PIA 场景：首期是 1/9 固定 + 6/8/15 择一，择一那三个里只有被确认的那个放开。

    ``tree`` 是审批必要性判断的决策树：一串可枚举条件，规则引擎按结构化字段直接比
    （零误判、零成本、可解释），只有语义模糊的子问题才交给大模型。形状见
    ``common/pia/knowledge.evaluate_tree`` 的文档 —— 这一列的形状是程序和业务之间
    唯一的契约，页面上编辑它时也是照这个形状读写，不留第二种写法。
    """

    __tablename__ = "pia_scenarios"

    code: Mapped[str] = mapped_column(String(16), primary_key=True, comment="场景编号")
    label: Mapped[str] = mapped_column(String(64), nullable=False, comment="场景名")
    # fixed：1/9 这种一定适用；choice：6/8/15 这种择一，首期只放开被确认的那个
    kind: Mapped[str] = mapped_column(String(16), nullable=False, default="choice",
                                      comment="适用方式")
    enabled: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                         comment="是否纳入首期")
    tree: Mapped[list | None] = mapped_column(JSON, comment="决策树条件")
    summary: Mapped[str | None] = mapped_column(String(255), comment="一句话说明")
    source_ref: Mapped[str | None] = mapped_column(String(255), comment="原文出处")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="draft",
                                        comment="状态")
    version: Mapped[int] = mapped_column(Integer, primary_key=True, default=1,
                                         comment="版本号（与场景编号共同构成主键）")
    demo: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                      comment="结构示例")
    note: Mapped[str | None] = mapped_column(String(255), comment="备注")
    updated_by: Mapped[str | None] = mapped_column(String(64), comment="最近修改人")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, comment="创建时间")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, comment="更新时间",
    )

    __table_args__ = ({"comment": "PIA 场景表"},)


class PiaQuestionRow(Base):
    """一个 PIA 问题项：56–58 问里的一问，预填写与预审都要逐条吃它。

    刻意把「问题原文」和「判定口径」分成两列：前者是给模型照抄的题面，后者是业务
    写在评审记录里的「满足/不满足/不适用各是什么情形」。混成一列的话，模型会把判据
    当题面复述，理由阐述里全是题干回声。

    ``group_key`` 决定这一问和谁一起进同一次调用 —— 方案里「每 6–8 问一组、组间并行」
    的那一组。分组是数据不是代码，所以问题项增减、重新分组都不动流程实现。
    """

    __tablename__ = "pia_questions"

    qno: Mapped[str] = mapped_column(String(16), primary_key=True, comment="问题编号")
    group_key: Mapped[str] = mapped_column(String(32), nullable=False, comment="主题组")
    group_label: Mapped[str | None] = mapped_column(String(64), comment="主题组名")
    seq: Mapped[int] = mapped_column(Integer, nullable=False, default=0, comment="组内顺序")
    text: Mapped[str] = mapped_column(Text, nullable=False, comment="问题原文")
    criteria: Mapped[str | None] = mapped_column(Text, comment="判定口径")
    # 这一问要看哪几类材料：["方案","名单","合同"] 这种业务叫法，映射表由客户签字
    materials: Mapped[list | None] = mapped_column(JSON, comment="材料映射")
    # 表单位置（预审报告按它高亮），如 "第3部分-2.1"
    position: Mapped[str | None] = mapped_column(String(64), comment="表单位置")
    scenarios: Mapped[list | None] = mapped_column(JSON, comment="适用场景")
    required: Mapped[int] = mapped_column(Integer, nullable=False, default=1,
                                          comment="必答")
    source_ref: Mapped[str | None] = mapped_column(String(255), comment="原文出处")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="draft",
                                        comment="状态")
    version: Mapped[int] = mapped_column(Integer, primary_key=True, default=1,
                                         comment="版本号（与问题编号共同构成主键）")
    demo: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                      comment="结构示例")
    note: Mapped[str | None] = mapped_column(String(255), comment="备注")
    updated_by: Mapped[str | None] = mapped_column(String(64), comment="最近修改人")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, comment="创建时间")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, comment="更新时间",
    )

    __table_args__ = (
        Index("ix_pia_questions_group", "group_key", "status"),
        {"comment": "PIA 问题项表"},
    )


class PiaRuleRow(Base):
    """一条审查规则：确定性检查或语义审查的依据，红线与建议分两档。

    ``kind=hard`` 的规则必须带 ``check``（一个结构化比较式），由规则引擎自己判 ——
    「表单填的人数与附件名单条数是否一致」「勾了否却附了境外酒店合同」这类硬冲突
    走这一路，零漏报、不花钱、结论可复算。``kind=soft`` 的只带正文，交给大模型判
    「理由是否成立、材料是否支撑」。两档分开是因为方案里那条「风险等级最终由人判」：
    硬冲突是程序抓的，等级是建议。

    ``check`` 的形状与决策树条件同一套（见 ``pia_knowledge.evaluate_tree``），
    写两份比较语法迟早会判得不一样。
    """

    __tablename__ = "pia_rules"

    rid: Mapped[str] = mapped_column(String(32), primary_key=True, comment="规则号")
    label: Mapped[str] = mapped_column(String(128), nullable=False, comment="规则名")
    scenarios: Mapped[list | None] = mapped_column(JSON, comment="适用场景")
    question_ids: Mapped[list | None] = mapped_column(JSON, comment="关联问题项")
    # hard：规则引擎判；soft：大模型判
    kind: Mapped[str] = mapped_column(String(16), nullable=False, default="soft",
                                      comment="检查级别")
    # 红线 redline / 建议 advice —— 决定页面上标红还是提示，不决定审批权
    grade: Mapped[str] = mapped_column(String(16), nullable=False, default="advice",
                                       comment="分级")
    check: Mapped[list | None] = mapped_column(JSON, comment="确定性比较式")
    text: Mapped[str | None] = mapped_column(Text, comment="规则正文")
    # escalate 转人工 / conflict 标硬冲突 / warn 提示 / downgrade 降级
    action: Mapped[str] = mapped_column(String(16), nullable=False, default="warn",
                                        comment="命中动作")
    source_ref: Mapped[str | None] = mapped_column(String(255), comment="原文出处")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="draft",
                                        comment="状态")
    version: Mapped[int] = mapped_column(Integer, primary_key=True, default=1,
                                         comment="版本号（与规则号共同构成主键）")
    demo: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                      comment="结构示例")
    note: Mapped[str | None] = mapped_column(String(255), comment="备注")
    updated_by: Mapped[str | None] = mapped_column(String(64), comment="最近修改人")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, comment="创建时间")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, comment="更新时间",
    )

    __table_args__ = (
        Index("ix_pia_rules_kind", "kind", "status"),
        {"comment": "PIA 审查规则表"},
    )


class PiaCaseRow(Base):
    """历史审批案例：客户经 MaxCompute→Hollow 链路同步过来的案例文本与结论。

    这一张表是「案例库」的结构化那一半。向量检索（Qdrant）是可选的第二路：客户环境
    里往哪儿部署还没定，而且方案自己写了退路 —— 「收益不足则退回结构化案例表精确
    匹配」。所以这里只存能被精确匹配的字段（活动类型、要素、结论、金标），embedding
    不落在 MySQL 里：一列几千维的浮点数组既进不了索引也读不回可用速度，那是向量库的
    活。``indexed`` 只记「这条案例向量化过没有、在哪一版 embedding 上」，用于重跑判断。

    ``gold=0`` 的案例不进 few-shot，只当参考 —— 会议纪要定的口径是有金标才用。
    """

    __tablename__ = "pia_cases"

    case_id: Mapped[str] = mapped_column(String(32), primary_key=True, comment="案例号")
    scenario: Mapped[str | None] = mapped_column(String(16), comment="场景编号")
    activity_type: Mapped[str | None] = mapped_column(String(64), comment="活动类型")
    title: Mapped[str | None] = mapped_column(String(128), comment="标题")
    facts: Mapped[dict | None] = mapped_column(JSON, comment="关键要素")
    text: Mapped[str | None] = mapped_column(_LONGTEXT, comment="案例文本")
    # approved 通过 / rejected 驳回 / after_fix 整改后通过
    verdict: Mapped[str | None] = mapped_column(String(16), comment="历史结论")
    reason: Mapped[str | None] = mapped_column(Text, comment="结论理由")
    gold: Mapped[int] = mapped_column(Integer, nullable=False, default=0, comment="金标准")
    indexed: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                         comment="已向量化")
    embed_model: Mapped[str | None] = mapped_column(String(64), comment="向量化模型")
    source_ref: Mapped[str | None] = mapped_column(String(255), comment="原文出处")
    demo: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                      comment="结构示例")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active",
                                        comment="状态")
    note: Mapped[str | None] = mapped_column(String(255), comment="备注")
    updated_by: Mapped[str | None] = mapped_column(String(64), comment="最近修改人")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, comment="创建时间")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, comment="更新时间",
    )

    __table_args__ = (
        Index("ix_pia_cases_scenario", "scenario", "gold"),
        {"comment": "PIA 历史案例表"},
    )


class PiaFeedbackRow(Base):
    """人工对 AI 预审结论的表态：采纳 / 不采纳 / 改判。

    这张表存在的理由是会议纪要里那句「准确率、误报率双口径评估」—— 那两个数只能从
    「AI 说了什么 × 人最后判了什么」这对差值算出来，而这对差值只在审批发生的那一刻
    存在于人脑里。不落这一行，评估就永远只能靠回忆，规则与提示词的每周归因也没有
    输入。``item`` 是问题编号或规则号，所以误报 TOP 项是按它 group by 出来的。
    """

    __tablename__ = "pia_feedback"

    fb_id: Mapped[str] = mapped_column(String(32), primary_key=True, comment="反馈号")
    task_id: Mapped[str | None] = mapped_column(String(32), comment="来源任务")
    form_id: Mapped[str | None] = mapped_column(String(64), comment="表单实例")
    item: Mapped[str] = mapped_column(String(32), nullable=False, comment="问题项或规则号")
    # accept 采纳 / reject 不采纳 / override 改判
    action: Mapped[str] = mapped_column(String(16), nullable=False, comment="表态")
    ai_answer: Mapped[str | None] = mapped_column(String(32), comment="AI 结论")
    human_answer: Mapped[str | None] = mapped_column(String(32), comment="人工结论")
    reason: Mapped[str | None] = mapped_column(Text, comment="理由")
    # 归因结论：rule 改规则 / prompt 改提示词 / model 升档位 —— 每周归因的出口
    root_cause: Mapped[str | None] = mapped_column(String(16), comment="归因")
    created_by: Mapped[str | None] = mapped_column(String(64), comment="反馈人")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, comment="反馈时间")

    __table_args__ = (
        Index("ix_pia_feedback_item", "item", "action"),
        {"comment": "PIA 采纳回流标注表"},
    )


# ---------------------------------------------------------------------------
# 引擎 / 会话工厂（模块级单例，由 runtime 在启动时初始化）
# ---------------------------------------------------------------------------
_engine = None
_session_factory: async_sessionmaker[AsyncSession] | None = None
_resolved_url: str = ""


def resolve_url() -> str:
    """任务库 URL —— 口径只有一份，在 :mod:`common.db_config`（``DB_BACKEND`` / ``DB_URL``）。

    这里不再自己排一遍优先级：业务表和框架会话存储必须连同一处库，两份逻辑迟早漂。
    """
    from common.db_config import resolve_url as _resolve

    return _resolve()


def _patch_aiomysql_bytes_escape() -> bool:
    """把 aiomysql 与 PyMySQL 之间断掉的 bytes 转义补回去。

    为什么必须补：步骤正文 ``flow_task_steps.data`` 存的是 JSON/gzip **字节**，
    每一次步骤写入都带一个 bytes 绑定参数。PyMySQL 1.2 把历史别名
    ``escape_bytes_prefixed`` 换成了字符串常量 ``"DO NOT IMPORT THIS!!!"``，
    而 aiomysql 0.3.2 的 ``Connection.escape`` 仍然在模块顶层 import 它并在遇到
    bytes 时直接调用 —— 于是抛 ``TypeError: 'str' object is not callable``。
    表现完全不像是驱动问题：流程第一步 ``receive`` 只发出一个 start 事件就没了下文，
    任务反复重跑、看板只剩「pending」。

    两边都已是最新发行版（aiomysql 0.3.2 / PyMySQL 1.2.3），升级解决不了。补回去的实现
    是自己拼 ``_binary X'<hex>'``，不借用 ``pymysql.converters.escape_bytes``：1.1.x 的
    那一版把 bytes 当 ascii 文本转义，正好的 gzip 字节会被转坏成一段乱码，1.2.x 的才产出
    hex 前缀形式。只在名字确实坏了的时候才动手，所以新旧 PyMySQL 上都是无害的。
    """
    try:
        import aiomysql.connection as amc
    except ImportError:  # 本机没装驱动（纯 SQLite 跑法）
        return False
    if callable(getattr(amc, "escape_bytes_prefixed", None)):
        return False

    def _escape_bytes_prefixed(obj: bytes) -> str:
        return "_binary X'%s'" % bytes(obj).hex()

    amc.escape_bytes_prefixed = _escape_bytes_prefixed
    print("[task_db] 已补上 aiomysql 的 bytes 转义（PyMySQL 1.2.x 把别名换成了字符串）",
          flush=True)
    return True


def _sql_literal(value: Any) -> str:
    """把标量默认值 / DDL 注释拼成两边方言都吃的 SQL 字面量。"""
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float)):
        return str(value)
    return "'" + str(value).replace("'", "''") + "'"


def _ddl_reason(exc: Exception) -> str:
    """把驱动那句长长的报错收成一行能读的话（权限不足要说成「缺哪个权限」）。

    ``pymysql.err.OperationalError`` 的 ``args[0]`` 是 ``(1142, "ALTER command denied to
    user 'dl'@… for table 'flow_tasks'")``：错误号 1142/1143 就是权限被拒，直接抄的话
    运维还得自己查号。
    """
    raw = " ".join(str(a) for a in getattr(exc, "args", ()) if a) or str(exc)
    raw = " ".join(raw.split())[:240]
    if "denied to user" in raw or "command denied" in raw:
        need = raw.split(" command denied")[0] if "command denied" in raw else raw.split("denied")[0]
        return f"账号权限不够（需要 {need.strip().split()[-1] if need.strip().split() else '对应'} 权限）：{raw}"
    return raw


class SchemaBlocked(RuntimeError):
    """旧表要补的**列**补不上（多半是账号没有 DDL 权限），当场说清要人工跑哪几句。

    为什么不吞掉继续跑：库里少了 ``tenant_id`` 这一列，映射类里带着它的每一条
    SELECT/INSERT 都会报错；而 ``init_db`` 抛异常时 ``session()`` 只会说「任务库未初始化」，
    于是运维中心、设置页、租户门户、提交任务一起 500，日志里只有一行 OperationalError ——
    看着像服务坏了，其实是一条 DDL 没落。把「缺什么、谁去跑、跑完重启」写进异常，
    下一次不用从 21 个 500 反推回来。

    缺**索引**不走这里：索引只决定查询快慢，读写照常，为它把整个服务停掉是拿
    「慢」换「不能用了」。索引补不上在启动日志里单独打一行（见 :func:`_ensure_schema`）。
    """

    def __init__(self, items: list[tuple[str, str]]) -> None:
        lines = "\n".join(f"  {sql};      —— {why}" for sql, why in items)
        super().__init__(
            f"任务库缺 {len(items)} 个列且补不上，服务不能读写任务。"
            f"这几句要由有 DDL 权限的账号（RDS 控制台/DMS）执行，跑完重启"
            f"（清单随时可再取：python scripts/schema_ddl.py）：\n{lines}"
        )


def _pending_ddl(sync_conn) -> list[tuple[str, str, str]]:
    """只读地列出「映射类里有、库里还没有」的加法式 DDL：``[(语句, 补的是什么, 种类)]``。

    为什么单独一步：启动时由 :func:`_ensure_schema` 逐条执行；账号没有 DDL 权限时，
    同一份清单要能不改代码直接打印给人工执行（``scripts/schema_ddl.py``）。写了
    两份就会漂，漂的那一份正是「服务说缺 A，人工跑了 B」。

    种类是 ``column`` / ``index``：前者缺了读写必错，后者只影响快慢，
    因此一个停机、一个只报警（见 :func:`_ensure_schema`）。

    只做加法是刻意的：不 MODIFY 已有列（改类型/改长度在 MySQL 上是整表重建，还会
    静默截断），不 DROP（库里多出来的列说明代码比库旧，或有人手工加过，都不该动）。
    所以映射类里删掉一个字段不会让库上真的少一列，要清理得单独走人工迁移。

    表本身不在这里出现：新表由 ``create_all`` 负责，这里只处理旧表缺列/缺索引。
    """
    from sqlalchemy import inspect as sqlalchemy_inspect

    insp = sqlalchemy_inspect(sync_conn)
    dialect = sync_conn.dialect
    statements: list[tuple[str, str, str]] = []
    for table in Base.metadata.sorted_tables:
        if not insp.has_table(table.name):
            continue
        existing = {c["name"].lower() for c in insp.get_columns(table.name)}
        for col in table.columns:
            if col.name.lower() in existing:
                continue
            piece = f"{col.name} {col.type.compile(dialect=dialect)}"
            label = f"{table.name}.{col.name}"
            if col.nullable:
                piece += " NULL"
            elif col.default is not None and col.default.is_scalar:
                # 非空列要有值可填，否则非空表上这条 ALTER 直接报错
                piece += f" NOT NULL DEFAULT {_sql_literal(col.default.arg)}"
            else:
                # 非空但默认值是 Python 侧的可调用对象（JSON 列写 ``default=dict``）：
                # 没有能在 DDL 里写死的常量，非空表加不出 NOT NULL 列（SQLite 直接拒，
                # MySQL 的 JSON 列也不接受 DEFAULT）。退化成可空列，值仍由 ORM 写入时
                # 填；只有「代码加了非空列、库里这张表已经有行」才会走到这里。
                piece += " NULL"
                label += "(退成可空)"
            if col.comment and dialect.name == "mysql":
                # 注释只在 CREATE TABLE 时自动带上，ALTER 补的列要显式写才看得见
                piece += f" COMMENT {_sql_literal(col.comment)}"
            statements.append(
                (f"ALTER TABLE {table.name} ADD COLUMN {piece}", label, "column"))
        indexed = {i["name"].lower() for i in insp.get_indexes(table.name)}
        for index in table.indexes:
            if index.name.lower() in indexed:
                continue
            cols = ", ".join(c.name for c in index.columns)
            statements.append(
                (f"CREATE INDEX {index.name} ON {table.name} ({cols})",
                 f"{table.name}.{index.name}", "index"))
    return statements


def _ensure_schema(sync_conn) -> list[str]:
    """给**已存在**的旧表补上代码里有、库里还没有的列和索引。

    为什么必须有这一步：``create_all`` 的语义是 ``CREATE TABLE IF NOT EXISTS``，
    表一旦建好，之后再往映射类里加字段它一个 ``ALTER`` 都不会发。开发库上已经躺着
    历史任务，靠「删表重建」把列补出来等于把别人的账单清空。

    返回补过的对象清单（``表名.列名`` / ``表名.索引名``），启动日志里看得见，
    免得「页面读不出这一列」查半天才发现是 DDL 没落。

    补不上时按「服务还起不起来」分两档，不合并成一句「结构没对齐」：缺列抛
    :class:`SchemaBlocked`（带着这一列的每条读写都会报错，服务确实用不了）；缺索引
    只在启动日志打一行警告 —— 索引决定的是快慢，为它停掉整个服务是拿「慢」换
    「不能用了」。两种情况的完整清单都由 :func:`_pending_ddl` 出
    （``scripts/schema_ddl.py`` 就是把它原样打印出来，随时可取，不用翻启动日志）。
    """
    added: list[str] = []
    blocked_cols: list[tuple[str, str]] = []
    for sql, label, kind in _pending_ddl(sync_conn):
        try:
            sync_conn.exec_driver_sql(sql)
        except Exception as exc:
            if kind == "column":
                blocked_cols.append((sql, _ddl_reason(exc)))
            else:
                print(f"[task_db] 索引没补上，服务照跑、只是按这张表查得慢："
                      f"{sql};      —— {_ddl_reason(exc)}", flush=True)
            continue
        added.append(label)
    if blocked_cols:
        raise SchemaBlocked(blocked_cols)
    return added


def _pin_mysql_charset() -> None:
    """建表前把 utf8mb4 钉在每张表上，不赌 RDS 的服务器默认字符集。

    实测 2026-11-18：宏视那台 RDS 的 ``character_set_server`` 是 utf8mb3，代码建出来的 16
    张表就跟着成了 utf8mb3 —— 总结文本或回调体里只要出现一个 4 字节字符（emoji 也算），
    写库当场 ``Incorrect string value``。开发库看着没事只是因为它的**库默认**恰好是
    utf8mb4，同一份代码在两台库上建出了两套字符集。交付 DDL 每张表都显式写了
    ``CHARSET=utf8mb4``，这一格补的是「由代码建表」那条路；``setdefault`` 所以将来谁在某个
    模型上单独指定了字符集，仍然以那一处为准。
    """
    for table in Base.metadata.tables.values():
        opts = table.dialect_options["mysql"]
        opts.setdefault("charset", "utf8mb4")
        opts.setdefault("collate", "utf8mb4_general_ci")
        opts.setdefault("engine", "InnoDB")


async def init_db(url: str | None = None, *, create_tables: bool = True):
    """建引擎、（可选）建表并补齐旧表缺的列/索引。幂等：重复调用只在 URL 变化时重建。

    建表用的是 ``CREATE TABLE IF NOT EXISTS`` 语义：列/表注释（``comment=``）只在
    **首次建表**时进 DDL。已经建好的旧表要补注释，得对空表 drop+create，或对每列
    ``ALTER TABLE ... MODIFY COLUMN``；改了 ``comment=`` 却发现库里没变化就是这个原因。
    旧表上**新增的列**走 ``_ensure_schema``（只在 MySQL 侧顺带补注释）。
    """
    global _engine, _session_factory, _resolved_url
    url = url or resolve_url()
    if _session_factory is not None and _resolved_url == url:
        return _engine
    if _engine is not None:
        await _engine.dispose()
    kwargs: dict[str, Any] = {"echo": False, "future": True}
    if url.startswith("mysql"):
        # RDS 会掐空闲连接；不 pre_ping 的话 worker 空闲一阵后第一个任务必报错
        kwargs.update(pool_pre_ping=True, pool_recycle=3600, pool_size=5, max_overflow=10)
        _patch_aiomysql_bytes_escape()
    _engine = create_async_engine(url, **kwargs)
    _resolved_url = url
    if create_tables:
        _pin_mysql_charset()
        async with _engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            added = await conn.run_sync(_ensure_schema)
        if added:
            print(f"[task_db] 旧表补了 {len(added)} 项: {', '.join(added)}", flush=True)
    _session_factory = async_sessionmaker(_engine, expire_on_commit=False)
    print(f"[task_db] 任务库就绪: {_masked_url(url)}", flush=True)
    return _engine


def _masked_url(url: str) -> str:
    """日志里抹掉密码，别把 RDS 凭证打进 stdout（口径在 ``db_config.masked_url``）。"""
    from common.db_config import masked_url as _mask

    return _mask(url)


def session() -> AsyncSession:
    """取一个业务会话。未初始化即调用属于编程错误，直接抛出不静默降级。"""
    if _session_factory is None:
        raise RuntimeError(
            "任务库未初始化（先 await task_db.init_db()）—— "
            "服务跑起来时这一句在启动钩子里做过，去看启动日志里 [runtime] 开头那行："
            "它写的就是没初始化成的原因（多半是一条 DDL 没权限跑）"
        )
    return _session_factory()


def db_url() -> str:
    return _resolved_url


def dialect_name() -> str:
    """当前引擎方言名（``mysql`` / ``sqlite`` / …）；未初始化返回空串。

    给需要按方言分支的写入用（例如步骤表的 upsert：MySQL 走
    ``ON DUPLICATE KEY UPDATE``，SQLite 走 ``ON CONFLICT DO UPDATE``）。
    """
    return _engine.dialect.name if _engine is not None else ""


async def dispose_db() -> None:
    global _engine, _session_factory, _resolved_url
    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _session_factory = None
    _resolved_url = ""
