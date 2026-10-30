"""MySQL（阿里云 RDS）连接配置 —— 凭证全部来自环境变量，源码不存放任何密钥。

推荐做法：在项目根目录 .env 中配置（.env 已被 .gitignore 忽略，不会提交）：
    DB_HOST=<RDS 连接地址>
    DB_PORT=3306
    DB_NAME=<库名>
    DB_USER=<账号>
    DB_PASSWORD=<口令>
    DB_ENABLED=true        # 设为 false 可关闭 MySQL、回退本地 Redis

这里的示例值一律用占位符，不要把真实地址、账号、口令写进源码或注释 ——
本文件在 git 跟踪范围内，仓库是公开的，写进来就等于把凭证公开。真实值只放 .env。

也可在启动进程时直接 export / set 这些环境变量。
本模块会用 python-dotenv 从项目根 .env 载入（若存在）。
URL 中的密码会被 urllib.parse.quote_plus 正确编码（含 %、&、# 等特殊字符）。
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

# 仅占位默认值，绝不包含真实密码等密钥
DB_ENABLED = os.getenv("DB_ENABLED", "true").lower() in ("1", "true", "yes", "y")
DB_HOST = os.getenv("DB_HOST", "")
DB_PORT = os.getenv("DB_PORT", "3306")
DB_NAME = os.getenv("DB_NAME", "")
DB_USER = os.getenv("DB_USER", "")
DB_PASSWORD = os.getenv("DB_PASSWORD", "")

# 环境变量是否齐备；main.py 仅在此为 True 时才启用 MySQL，否则回退 Redis
DB_CONFIGURED = all([DB_HOST, DB_PORT, DB_NAME, DB_USER, DB_PASSWORD])


def database_url() -> str:
    """构造 SQLAlchemy 异步 MySQL URL（mysql+aiomysql://...）。"""
    if not DB_CONFIGURED:
        raise RuntimeError("MySQL 环境变量未配置（DB_HOST/DB_NAME/DB_USER/DB_PASSWORD）")
    pw = quote_plus(DB_PASSWORD)
    return (
        f"mysql+aiomysql://{DB_USER}:{pw}@{DB_HOST}:{DB_PORT}/{DB_NAME}"
        f"?charset=utf8mb4"
    )


def sync_url() -> str:
    """同步驱动 URL（供一次性脚本/迁移使用，mysql+pymysql://...）。"""
    if not DB_CONFIGURED:
        raise RuntimeError("MySQL 环境变量未配置")
    pw = quote_plus(DB_PASSWORD)
    return (
        f"mysql+pymysql://{DB_USER}:{pw}@{DB_HOST}:{DB_PORT}/{DB_NAME}"
        f"?charset=utf8mb4"
    )
