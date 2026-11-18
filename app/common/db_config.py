"""数据库连接配置 —— 一个开关在 MySQL / SQLite / Redis 之间切，凭证全部来自环境变量。

推荐做法：在项目根目录 .env 中配置（.env 已被 .gitignore 忽略，不会提交）：
    DB_BACKEND=auto        # auto | mysql | sqlite | redis
    DB_HOST=<RDS 连接地址>
    DB_PORT=3306
    DB_NAME=<库名>
    DB_USER=<账号>
    DB_PASSWORD=<口令>
    SQLITE_PATH=           # 留空 = app/data/tasks.db，切 SQLite 时用
    DB_ENABLED=true        # 只有一键关掉 MySQL 的旧写法，等价于 DB_BACKEND=sqlite

三个后端的口径（``resolve_url()`` 就是这一张表，别处不再各写一份）
-----------------------------------------------------------------
* ``DB_URL`` / ``FLOW_DB_URL`` 非空 —— 整条 SQLAlchemy 异步连接串，最高优先级，
  用于临时指向另一套库；设了就盖掉下面所有判断。
* ``DB_BACKEND=mysql`` —— 用上面五键拼 MySQL。缺键**当场报错**，不静默降级：
  「以为连的是 RDS、其实落在本地单文件」这种事故，靠日志都发现不了。
* ``DB_BACKEND=sqlite`` —— 本地单文件（``SQLITE_PATH``），一台机器自测用。
* ``DB_BACKEND=redis`` —— 只把**框架会话主存储**换回 Redis（老行为），业务表仍在
  SQLAlchemy 这边，按 auto 落 SQLite。
* ``DB_BACKEND=auto``（默认）—— 五键齐就走 MySQL，不齐走 SQLite。旧版这里不齐会掉到
  Redis，等于「没配 MySQL 就得先起一个 Redis 服务」，所以改了；``DB_ENABLED=false``
  保留为 auto 的简写开关，含义变成「不连 MySQL」，不再有 Redis 语义。

MySQL 与 SQLite 是同一套映射类、同一套建表补列逻辑（见 ``common/task_db.py``），
差别只在连接串和驱动；长文本列在 MySQL 侧是 LONGTEXT、SQLite 侧自动退化成 TEXT，
``ON DUPLICATE`` / ``ON CONFLICT`` 两类写入按方言分支。

也可在启动进程时直接 export / set 这些环境变量。
本模块会用 python-dotenv 从项目根 .env 载入（若存在）。
URL 中的密码会被 urllib.parse.quote_plus 正确编码（含 %、&、# 等特殊字符）。
真实值只放 .env，不要写进源码或注释 —— 本文件在 git 跟踪范围内。
"""
import os
from urllib.parse import quote_plus

# 项目根目录的 .env（相对本文件 app/common/db_config.py 上溯两级）
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_ENV_FILE = os.path.join(_ROOT, ".env")
try:
    from dotenv import load_dotenv

    # override=False：已有真实环境变量时不覆盖；方便容器/CI 注入优先
    load_dotenv(_ENV_FILE, override=False)
except Exception:
    pass

# 仅占位默认值，绝不包含真实密码等密钥。
# DB_BACKEND、五项连接键（HOST/PORT/NAME/USER/PASSWORD）、SQLITE_PATH、DB_URL、
# DB_ENABLED 全部在 resolve_url() 里现读 —— 不在模块顶部快照，否则同进程里换库、
# 测线里改 DB_BACKEND 都不生效（以前这两处各读一次，日志看着像两个库）。
BACKENDS = ("auto", "mysql", "sqlite", "redis")

# Redis 只服务框架会话存储（DB_BACKEND=redis 才会用到），默认仍指本机
REDIS_HOST = os.getenv("REDIS_HOST", "localhost")
REDIS_PORT = int(os.getenv("REDIS_PORT", "6379") or 6379)

# SQLite 文件默认落在 app/data/ 下，和 task_db 的旧默认同一个位置
DEFAULT_SQLITE_REL = os.path.join("data", "tasks.db")

# 异步驱动 → 同步驱动（一次性脚本/命令行工具用同一份解析结果，不再各拼一遍 URL）
_SYNC_DRIVER = {"aiomysql": "pymysql", "aiosqlite": "pysqlite",
                "asyncpg": "psycopg2", "asyncmy": "pymysql"}


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def _first_env(*names: str) -> str:
    for name in names:
        value = _env(name)
        if value:
            return value
    return ""


def backend_choice() -> str:
    """当前生效的 ``DB_BACKEND``（现读，默认 auto）；取到不认识的值的判断留给调用方报错。"""
    return (_env("DB_BACKEND") or "auto").lower()


def mysql_keys() -> dict[str, str]:
    """拼 MySQL 连接串所需的四项（现读）。"""
    return {key: _env(key) for key in
            ("DB_HOST", "DB_NAME", "DB_USER", "DB_PASSWORD")}


def mysql_configured() -> bool:
    """四项是否齐（auto 的判断依据；口令为空的库不算配好）。"""
    return all(mysql_keys().values())


def mysql_url() -> str:
    """按四项拼异步 MySQL URL（mysql+aiomysql://...），缺键时报出缺的是哪几个。"""
    keys = mysql_keys()
    missing = [key for key, value in keys.items() if not value]
    if missing:
        raise RuntimeError(
            "DB_BACKEND=mysql 但连接信息不全，缺 " + "、".join(missing)
            + "（读 .env 或环境变量）。想连本地库就改 DB_BACKEND=sqlite，"
            "这里不做静默降级。"
        )
    pw = quote_plus(keys["DB_PASSWORD"])
    port = _env("DB_PORT", "3306") or "3306"
    return (
        f"mysql+aiomysql://{keys['DB_USER']}:{pw}@{keys['DB_HOST']}:{port}"
        f"/{keys['DB_NAME']}?charset=utf8mb4"
    )


def sqlite_url() -> str:
    """本地单文件 SQLite 的异步 URL（sqlite+aiosqlite://...），路径可绝对可相对。"""
    raw = _env("SQLITE_PATH")
    if not raw:
        raw = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..",
                           DEFAULT_SQLITE_REL)
    path = raw if os.path.isabs(raw) else os.path.join(_ROOT, raw)
    path = os.path.normpath(path).replace("\\", "/")
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    return f"sqlite+aiosqlite:///{path}"


def resolve_url() -> str:
    """这一套要用的 SQLAlchemy 异步 URL —— 唯一口径，业务表和框架存储都从这里取。"""
    override = _first_env("DB_URL", "FLOW_DB_URL")
    if override:
        return override
    choice = backend_choice()
    if choice == "mysql":
        return mysql_url()
    if choice in ("sqlite", "redis"):
        # redis 只换框架主存储；业务表仍是 SQLAlchemy 这边，按 SQLite 落，别去拼 MySQL
        return sqlite_url()
    if choice != "auto":
        raise RuntimeError(
            f"DB_BACKEND={choice!r} 不认识，可取：{'、'.join(BACKENDS)}")
    if _env("DB_ENABLED", "true").lower() in ("1", "true", "yes", "y") and mysql_configured():
        return mysql_url()
    return sqlite_url()


def backend_name(url: str | None = None) -> str:
    """把 URL 归成后端名（``mysql`` / ``sqlite`` / ``postgres`` / …）。

    判断只看 scheme，不看 ``DB_BACKEND``：连接串是最终事实，环境变量可能写的是 auto，
    而实际被 ``DB_URL`` 盖成了别的库。日志、运维中心「当前数据库」那一格都该读这个。
    """
    target = url or _first_env("DB_URL", "FLOW_DB_URL")
    if not target:
        if backend_choice() == "redis":
            return "redis"
        target = resolve_url()
    if target.startswith("redis"):
        return "redis"
    scheme = target.split("://", 1)[0].lower()
    return scheme.split("+", 1)[0] or "unknown"


def sync_url() -> str:
    """同一个解析结果换成同步驱动 URL（一次性脚本、命令行工具用）。

    只换驱动名，路径/参数原样保留；认不出的驱动名不改，交给 SQLAlchemy 自己报错，
    免得这里悄悄拼出一条指向别处的连接串。
    """
    url = resolve_url()
    if "://" not in url:
        return url
    scheme, rest = url.split("://", 1)
    if "+" in scheme:
        dialect, driver = scheme.split("+", 1)
        scheme = f"{dialect}+{_SYNC_DRIVER.get(driver.lower(), driver)}"
    return f"{scheme}://{rest}"


def masked_url(url: str | None = None) -> str:
    """抹掉口令之后的 URL，给日志和运维中心显示用。

    没写 ``:`` 的凭证段（``scheme://secretonly@host``）整段遮掉：按「冒号前是账号」
    只切一半，会把口令留在日志里。
    """
    target = url or resolve_url()
    if "://" not in target or "@" not in target:
        return target
    scheme, rest = target.split("://", 1)
    creds, host = rest.rsplit("@", 1)
    user, sep, _password = creds.partition(":")
    shown = f"{user}{sep}***" if sep else "***"
    return f"{scheme}://{shown}@{host}"


def use_redis_storage() -> bool:
    """框架会话主存储是否显式要 Redis（业务表不受这个开关影响）。

    ``DB_URL`` 一旦给了整条连接串就以它为准，``DB_BACKEND=redis`` 不再起作用 ——
    和 ``resolve_url()`` 的优先级保持一致，免得两个层各连一处库。
    """
    if backend_choice() != "redis":
        return False
    return not _first_env("DB_URL", "FLOW_DB_URL")
