# -*- coding: utf-8 -*-
"""数据库后端切换的口径测试：一个 ``DB_BACKEND`` 在 MySQL / SQLite 之间切，两层存储同源。

跑法::

    python app/tests/db_switch_test.py

为什么这份测线要钉住「优先级表」而不是只测 SQLite 能跑：切换这件事的失败模式不是
「起不来」，是**静默连到别处去了** —— 以为在 RDS 上做验证、其实落在本地单文件里，
或者反过来把测试数据写进开发库。上一版 ``DB_ENABLED=false`` 让框架会话存储掉到
localhost 的 Redis、业务表却落在 SQLite，一处库变成了两处，就是这么发现的。
所以这里把每一条环境组合期望落到的 URL 全列出来逐条对，且显式 ``DB_BACKEND=mysql``
缺键必须当场报错（不静默降级成 SQLite）。

所有用例只读环境变量、只往临时目录写文件；一条 SQL 也不打 MySQL —— 用例里出现的
``DB_HOST=h`` 这类值是编的，构造 URL 不连线。
"""
import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from common import db_config  # noqa: E402

# 会影响解析结果的环境键，用例进出自救，不留给同进程的后一个套件
_ENV_KEYS = ("DB_BACKEND", "DB_URL", "FLOW_DB_URL", "DB_ENABLED", "DB_HOST",
             "DB_PORT", "DB_NAME", "DB_USER", "DB_PASSWORD", "SQLITE_PATH")

# 一份「齐」的 MySQL 配置：值全是假的，只用来把 URL 拼出来
FULL = {"DB_BACKEND": "auto", "DB_HOST": "h", "DB_PORT": "3306",
        "DB_NAME": "n", "DB_USER": "u", "DB_PASSWORD": "p"}
# 缺口令 —— auto 下就该落 SQLite
PARTIAL = {**FULL, "DB_PASSWORD": ""}


class _Env(unittest.TestCase):
    """把环境切成指定组合再跑，跑完还原。"""

    def setUp(self) -> None:
        self._saved = {k: os.environ.get(k) for k in _ENV_KEYS}
        self._clear()

    def tearDown(self) -> None:
        self._clear()
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    @staticmethod
    def _clear() -> None:
        for key in _ENV_KEYS:
            os.environ.pop(key, None)

    def apply(self, **kw: str) -> None:
        """先把所有相关键清空再设 —— 逐条用例之间不许互相留底。"""
        self._clear()
        for key, value in kw.items():
            if value:
                os.environ[key] = value


class ResolveTests(_Env):
    def test_priority_table(self) -> None:
        """十二条组合各自的落点 —— 这张表就是 ``DB_BACKEND`` 的说明书。"""
        sqlite_default = db_config.sqlite_url()
        cases = [
            ("auto + 四项齐", FULL, "mysql+aiomysql://u:p@h:3306/n?charset=utf8mb4"),
            ("auto + 缺口令", PARTIAL, sqlite_default),
            ("auto + DB_ENABLED=false（旧写法）",
             {**FULL, "DB_ENABLED": "false"}, sqlite_default),
            ("显式 mysql + 齐", {**FULL, "DB_BACKEND": "mysql"},
             "mysql+aiomysql://u:p@h:3306/n?charset=utf8mb4"),
            ("显式 sqlite（MySQL 也齐）", {**FULL, "DB_BACKEND": "sqlite"},
             sqlite_default),
            ("显式 redis：业务表仍落 SQLite", {**FULL, "DB_BACKEND": "redis"},
             sqlite_default),
            ("DB_URL 盖掉一切", {**FULL, "DB_URL": "sqlite+aiosqlite:///z.db"},
             "sqlite+aiosqlite:///z.db"),
            ("旧键 FLOW_DB_URL 仍然认",
             {**FULL, "FLOW_DB_URL": "postgres+asyncpg://a/b"},
             "postgres+asyncpg://a/b"),
            ("DB_URL 与 FLOW_DB_URL 同时给：新键赢",
             {**FULL, "DB_URL": "mysql+aiomysql://x/y",
              "FLOW_DB_URL": "sqlite+aiosqlite:///ignored.db"}, "mysql+aiomysql://x/y"),
            ("口令里带 URL 保留字符要转义",
             {**FULL, "DB_PASSWORD": "a%b#c&d"},
             "mysql+aiomysql://u:a%25b%23c%26d@h:3306/n?charset=utf8mb4"),
        ]
        for what, env, want in cases:
            with self.subTest(what):
                self.apply(**env)
                self.assertEqual(db_config.resolve_url(), want)

    def test_explicit_mysql_missing_keys_raises_naming_them(self) -> None:
        """显式选了 mysql 就不许偷偷落 SQLite —— 报错要点出缺的是哪几项。"""
        self.apply(DB_BACKEND="mysql", DB_HOST="h")
        with self.assertRaises(RuntimeError) as ctx:
            db_config.resolve_url()
        message = str(ctx.exception)
        for key in ("DB_NAME", "DB_USER", "DB_PASSWORD"):
            self.assertIn(key, message)
        self.assertIn("DB_BACKEND=sqlite", message, "要顺手告诉他改哪儿")

    def test_unknown_backend_raises(self) -> None:
        self.apply(DB_BACKEND="mongo")
        with self.assertRaises(RuntimeError) as ctx:
            db_config.resolve_url()
        self.assertIn("auto、mysql、sqlite、redis", str(ctx.exception))

    def test_sqlite_path_default_and_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.apply(DB_BACKEND="sqlite", SQLITE_PATH=os.path.join(tmp, "sub", "x.db"))
            url = db_config.resolve_url()
            self.assertTrue(url.startswith("sqlite+aiosqlite:///"), url)
            self.assertTrue(Path(url.split("///", 1)[1]).is_absolute(), url)
            self.assertTrue(os.path.isdir(os.path.join(tmp, "sub")), "父目录要顺手建出来")

            self.apply(DB_BACKEND="sqlite", SQLITE_PATH="")
            self.assertTrue(db_config.resolve_url().endswith("app/data/tasks.db"),
                            "留空要落回旧默认位置，别悄悄换库")

    def test_backend_name_reads_scheme_not_the_switch(self) -> None:
        """``DB_BACKEND=auto`` 但被 ``DB_URL`` 指到 postgres —— 显示 postgres，不是 auto。"""
        self.apply(**FULL)
        self.assertEqual(db_config.backend_name(), "mysql")
        self.apply(DB_URL="postgres+asyncpg://a/b")
        self.assertEqual(db_config.backend_name(), "postgres")
        self.apply(**{**FULL, "DB_BACKEND": "redis"})
        self.assertEqual(db_config.backend_name(), "redis")

    def test_sync_url_swaps_driver_only(self) -> None:
        self.apply(**FULL)
        self.assertEqual(db_config.sync_url(),
                         "mysql+pymysql://u:p@h:3306/n?charset=utf8mb4")
        self.apply(DB_URL="sqlite+aiosqlite:///x.db")
        self.assertEqual(db_config.sync_url(), "sqlite+pysqlite:///x.db")
        self.apply(DB_URL="mysql+asyncmy://u/pw@h/db")
        self.assertEqual(db_config.sync_url(), "mysql+pymysql://u/pw@h/db")
        self.apply(DB_URL="mystery+wholedb://u:pw@h/db")
        self.assertEqual(db_config.sync_url(), "mystery+wholedb://u:pw@h/db",
                         "认不出的驱动名原样留着，让 SQLAlchemy 自己报，别在这儿猜")
        self.assertEqual(db_config.masked_url(), "mystery+wholedb://u:***@h/db",
                         "口令不许进日志")
        self.apply(DB_URL="mystery+wholedb://secretonly@h/db")
        self.assertEqual(db_config.masked_url(), "mystery+wholedb://***@h/db",
                         "没写冒号的凭证段整段遮，不许漏半截口令")

    def test_task_db_uses_the_same_resolver(self) -> None:
        """业务表那侧不许留第二份优先级。"""
        from common import task_db

        self.apply(**FULL)
        self.assertEqual(task_db.resolve_url(), db_config.resolve_url())
        self.apply(DB_BACKEND="sqlite")
        self.assertEqual(task_db.resolve_url(), db_config.resolve_url())

    def test_redis_storage_only_when_explicitly_asked(self) -> None:
        self.apply(**FULL)
        self.assertFalse(db_config.use_redis_storage())
        self.apply(DB_BACKEND="sqlite")
        self.assertFalse(db_config.use_redis_storage(),
                         "SQLite 自测不该把会话存储甩给一个没起的 Redis")
        self.apply(DB_BACKEND="redis")
        self.assertTrue(db_config.use_redis_storage())
        self.apply(DB_BACKEND="redis", DB_URL="sqlite+aiosqlite:///z.db")
        self.assertFalse(db_config.use_redis_storage(), "给了整条连接串就以它为准")


class SqliteWorksTests(unittest.TestCase):
    """SQLite 不只是「URL 拼得出来」：建表、补列、读写这一条链要真跑通。"""

    def test_init_db_creates_tables_and_roundtrips_a_task(self) -> None:
        from common import task_db

        with tempfile.TemporaryDirectory() as tmp:
            db_file = os.path.join(tmp, "switch.db").replace("\\", "/")
            engine = asyncio.run(task_db.init_db(f"sqlite+aiosqlite:///{db_file}"))
            self.assertEqual(task_db.dialect_name(), "sqlite")
            self.assertTrue(os.path.isfile(db_file))

            async def _roundtrip() -> None:
                from sqlalchemy import inspect as sqlalchemy_inspect

                async with task_db.session() as s:
                    s.add(task_db.FlowTaskRow(task_id="a" * 32, flow_type="smoke",
                                              input={"k": "中文"}, result=None))
                    await s.commit()
                async with task_db.session() as s:
                    row = await s.get(task_db.FlowTaskRow, "a" * 32)
                    self.assertEqual(row.input, {"k": "中文"})
                    self.assertEqual(row.status, task_db.PENDING)
                async with engine.connect() as conn:
                    names = set(await conn.run_sync(
                        lambda c: sqlalchemy_inspect(c).get_table_names()))
                for table in ("flow_tasks", "flow_task_steps", "flow_admin_sessions"):
                    self.assertIn(table, names, f"{table} 没建出来")

            try:
                asyncio.run(_roundtrip())
            finally:
                # Windows 上引擎不释放，临时目录就删不掉（和上一个用例同一个坑）
                asyncio.run(task_db.dispose_db())

    def test_long_body_survives_sqlite(self) -> None:
        """步骤正文是 gzip 后的字节列 —— SQLite 侧不许截。"""
        from common import task_db

        async def _go() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                url = "sqlite+aiosqlite:///" + os.path.join(
                    tmp, "blob.db").replace("\\", "/")
                await task_db.init_db(url)
                try:
                    payload = os.urandom(300_000)
                    async with task_db.session() as s:
                        s.add(task_db.FlowTaskRow(task_id="b" * 32, flow_type="smoke"))
                        s.add(task_db.FlowTaskStepRow(
                            task_id="b" * 32, step_name="receive", encoding="bytes",
                            data=payload, raw_bytes=len(payload),
                            stored_bytes=len(payload)))
                        await s.commit()
                    async with task_db.session() as s:
                        row = await s.get(task_db.FlowTaskStepRow, ("b" * 32, "receive"))
                        self.assertEqual(bytes(row.data), payload,
                                         f"字节变了：{len(bytes(row.data))} vs {len(payload)}")
                finally:
                    await task_db.dispose_db()

        asyncio.run(_go())


class MainWiringTests(unittest.TestCase):
    """入口那一层不许和解析器各连一处 —— 这两行日志以前就是两个库。"""

    def test_every_table_pins_charset_collate_engine(self) -> None:
        """建表语句逐表钉死 utf8mb4 / utf8mb4_general_ci / InnoDB，不赌建库默认。

        实测 2026-11-18：宏视那台 RDS 的 ``character_set_server`` 是 utf8mb3，代码建出来的
        16 张表就跟着成了 utf8mb3 —— 总结文本或回调体里出现一个 4 字节字符（emoji 也算）
        就当场 ``Incorrect string value``。开发库看着没事只因它的**库默认**恰好是 utf8mb4。
        排序规则也钉死：不写 COLLATE 时 MySQL 8 会跟库默认走，两台机器就会建出
        ``utf8mb4_general_ci`` 和 ``utf8mb4_0900_ai_ci`` 两套，跨库比对当场「排序规则混用」。
        """
        from sqlalchemy.dialects.mysql import dialect as mysql_dialect
        from sqlalchemy.schema import CreateTable

        from common import task_db

        task_db._pin_mysql_charset()
        d = mysql_dialect()
        bad = {}
        for table in task_db.Base.metadata.sorted_tables:
            sql = " ".join(str(CreateTable(table).compile(dialect=d)).split())
            missing = [want for want in ("CHARSET=utf8mb4", "COLLATE utf8mb4_general_ci",
                                         "ENGINE=InnoDB") if want not in sql]
            if missing:
                bad[table.name] = missing
        self.assertEqual(bad, {}, f"这些表的 MySQL 建表语句没钉齐三件：{bad}")

        opts = [table.dialect_options["mysql"] for table in task_db.Base.metadata.tables.values()]
        self.assertTrue(all(o.get("charset") == "utf8mb4" for o in opts))
        self.assertTrue(all(o.get("collate") == "utf8mb4_general_ci" for o in opts))

    def test_storage_object_follows_the_switch(self) -> None:
        # API_KEY 也要原样还：这一格不在 _ENV_KEYS 里，不还的话同进程后面每一套
        # 都变成「已配钥匙」，那些靠「没配钥匙 = 开发模式放行」的匿名用例会整屏 401。
        saved = {k: os.environ.get(k) for k in _ENV_KEYS + ("API_KEY",)}
        saved_pythonpath = list(sys.path)
        with tempfile.TemporaryDirectory() as tmp:
            for key in _ENV_KEYS:
                os.environ.pop(key, None)
            os.environ["DB_BACKEND"] = "sqlite"
            os.environ["SQLITE_PATH"] = os.path.join(tmp, "svc.db")
            os.environ["API_KEY"] = "***"
            expected = db_config.resolve_url()   # 必须在环境变量还在的时候取
            sys.path.insert(0, _APP_ROOT)
            try:
                import main
            finally:
                sys.path[:] = saved_pythonpath
                for key, value in saved.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value
            sys.modules.pop("main", None)
            from agentscope.app.storage import AsyncSQLAlchemyStorage

            self.assertIsInstance(main.storage, AsyncSQLAlchemyStorage,
                                  "SQLite 自测还在用 RedisStorage 就是没切干净")
            self.assertEqual(main.storage._url, expected,
                             "会话存储与业务表必须同一处库")


if __name__ == "__main__":
    unittest.main(verbosity=2)
