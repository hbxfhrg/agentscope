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

4. **URL 解析优先级**：``FLOW_DB_URL`` > ``.env`` 的 MySQL > 本地 SQLite
   （``app/data/tasks.db``）。这样「DB 当真相」在没配 MySQL 的开发机上也成立，
   不存在第二套内存实现要维护。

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
from datetime import datetime, timezone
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
CALLBACK_SUCCEEDED = "succeeded"
CALLBACK_FAILED = "failed"
CALLBACK_SKIPPED = "skipped"  # 任务没带 callback_url

def utcnow() -> datetime:
    """UTC naive datetime —— 全工程唯一取时间的入口，保证库里时区一致。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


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


# ---------------------------------------------------------------------------
# 引擎 / 会话工厂（模块级单例，由 runtime 在启动时初始化）
# ---------------------------------------------------------------------------
_engine = None
_session_factory: async_sessionmaker[AsyncSession] | None = None
_resolved_url: str = ""


def resolve_url() -> str:
    """确定任务库 URL：显式覆盖 > MySQL(.env) > 本地 SQLite。"""
    override = (os.getenv("FLOW_DB_URL") or "").strip()
    if override:
        return override
    from common.db_config import DB_CONFIGURED, DB_ENABLED, database_url

    if DB_ENABLED and DB_CONFIGURED:
        try:
            return database_url()
        except Exception:
            pass  # URL 构造异常则继续降级到本地 SQLite
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # -> app/
    data_dir = os.path.join(root, "data")
    os.makedirs(data_dir, exist_ok=True)
    return "sqlite+aiosqlite:///" + os.path.join(data_dir, "tasks.db").replace(
        "\\", "/"
    )


def _patch_aiomysql_bytes_escape() -> bool:
    """把 aiomysql 与 PyMySQL 之间断掉的 bytes 转义补回去。

    为什么必须补：步骤正文 ``flow_task_steps.data`` 存的是 JSON/gzip **字节**，
    每一次步骤写入都带一个 bytes 绑定参数。PyMySQL 1.2 把历史别名
    ``escape_bytes_prefixed`` 换成了字符串常量 ``"DO NOT IMPORT THIS!!!"``，
    而 aiomysql 0.3.2 的 ``Connection.escape`` 仍然在模块顶层 import 它并在遇到
    bytes 时直接调用 —— 于是抛 ``TypeError: 'str' object is not callable``。
    表现完全不像是驱动问题：流程第一步 ``receive`` 只发出一个 start 事件就没了下文，
    任务反复重跑、看板只剩「pending」。

    两边都已是最新发行版（aiomysql 0.3.2 / PyMySQL 1.2.3），升级解决不了；
    换回的实现就是 PyMySQL 自己的 ``escape_bytes``（产出 ``_binary X'<hex>'``），
    与 aiomysql 当年想要的语义一致。只在名字确实坏了的时候才动手，
    所以新旧 PyMySQL 上都是无害的。
    """
    try:
        import aiomysql.connection as amc
        from pymysql.converters import escape_bytes
    except ImportError:  # 本机没装驱动（纯 SQLite 跑法）
        return False
    if callable(getattr(amc, "escape_bytes_prefixed", None)):
        return False
    amc.escape_bytes_prefixed = lambda obj: escape_bytes(obj)
    print("[task_db] 已补上 aiomysql 的 bytes 转义（PyMySQL 1.2.x 把别名换成了字符串）",
          flush=True)
    return True


async def init_db(url: str | None = None, *, create_tables: bool = True):
    """建引擎、（可选）建表。幂等：重复调用只在 URL 变化时重建。

    建表用的是 ``CREATE TABLE IF NOT EXISTS`` 语义：列/表注释（``comment=``）只在
    **首次建表**时进 DDL。已经建好的旧表要补注释，得对空表 drop+create，或对每列
    ``ALTER TABLE ... MODIFY COLUMN``；改了 ``comment=`` 却发现库里没变化就是这个原因。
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
        async with _engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    _session_factory = async_sessionmaker(_engine, expire_on_commit=False)
    print(f"[task_db] 任务库就绪: {_masked_url(url)}", flush=True)
    return _engine


def _masked_url(url: str) -> str:
    """日志里抹掉密码，别把 RDS 凭证打进 stdout。"""
    if "://" not in url or "@" not in url:
        return url
    scheme, rest = url.split("://", 1)
    creds, host = rest.rsplit("@", 1)
    user = creds.split(":", 1)[0]
    return f"{scheme}://{user}:***@{host}"


def session() -> AsyncSession:
    """取一个业务会话。未初始化即调用属于编程错误，直接抛出不静默降级。"""
    if _session_factory is None:
        raise RuntimeError("任务库未初始化（先 await task_db.init_db()）")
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
