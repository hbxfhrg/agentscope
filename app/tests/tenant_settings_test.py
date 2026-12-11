# -*- coding: utf-8 -*-
"""租户级参数覆盖：四级回落、不带覆盖时逐字节不变、两家互不影响。

跑法（和仓库里其它测试一样，unittest 直跑，从 ``app/`` 目录起）::

    cd app && ../.venv/Scripts/python.exe -m unittest tests.tenant_settings_test

库落在临时 SQLite 上，不碰开发库。这一组用例的意义是「加了一层作用域，
但没配过覆盖的那家和今天取到同一个值」—— 这条一旦破，宏视那边会表现为
「没动过任何设置，模型档却变了」，而界面上看不出来。
"""
import asyncio
import os
import sys
import tempfile
import unittest
from unittest.async_case import IsolatedAsyncioTestCase

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from common import settings, task_db  # noqa: E402

#: 这几格会被本机 .env 钉住（他那份把 DASHSCOPE_MODEL 钉成 qwen3.8-flash），
#: 断言前一律摘掉，否则测线红的是环境不是代码。
ENV_KEYS = ("CALLBACK_TIMEOUT", "TIER_HIGH_MODEL", "TIER_MID_MODEL", "TIER_LOW_MODEL",
            "DASHSCOPE_API_KEY", "DASHSCOPE_MODEL", "ALARM_CROWD_MIN")

TENANT_A = "tn_aaaa"
TENANT_B = "tn_bbbb"


def _url(tmpdir: str, name: str) -> str:
    return "sqlite+aiosqlite:///" + os.path.join(tmpdir, name).replace("\\", "/")


class ScopeBase(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="tenant_settings_")
        for key in ENV_KEYS:
            self.addCleanup(os.environ.pop, key, None)
            os.environ.pop(key, None)
        await task_db.init_db(_url(self.tmp, "db.sqlite"))
        settings._vals.clear()
        settings._tvals.clear()
        await settings.load(force=True)
        self.addCleanup(settings._vals.clear)
        self.addCleanup(settings._tvals.clear)
        self.addCleanup(settings.invalidate)

    async def asyncTearDown(self) -> None:
        await task_db.dispose_db()


class ChainTest(ScopeBase):
    async def test_tenant_beats_global_db_then_env_then_default(self) -> None:
        """四级：这家 > 全局表 > 环境变量 > SPEC 默认。"""
        await settings.set_many({"CALLBACK_TIMEOUT": "20"})
        await settings.set_many_tenant(TENANT_A, {"CALLBACK_TIMEOUT": "45"})

        self.assertEqual(settings.scoped_value("CALLBACK_TIMEOUT", TENANT_A), ("45", "tenant"))
        self.assertEqual(settings.scoped_value("CALLBACK_TIMEOUT", TENANT_B), ("20", "db"))
        self.assertEqual(settings.scoped_value("CALLBACK_TIMEOUT", ""), ("20", "db"))

        # env 与默认只在上面两层都空时才轮得到
        await settings.reset_tenant(TENANT_A, ["CALLBACK_TIMEOUT"])
        await settings.reset(["CALLBACK_TIMEOUT"])
        os.environ["CALLBACK_TIMEOUT"] = "33"
        self.assertEqual(settings.scoped_value("CALLBACK_TIMEOUT", TENANT_A), ("33", "env"))
        del os.environ["CALLBACK_TIMEOUT"]
        self.assertEqual(settings.scoped_value("CALLBACK_TIMEOUT", TENANT_A)[1], "default")

    async def test_no_override_is_byte_identical_to_platform(self) -> None:
        """没配过覆盖的这家，「能设的那几格」要与平台清单逐字相同。

        这一条不看「功能对不对」，看的是「加这一层有没有把老行为碰歪」：
        任何一格出现 ``overridden=True`` 或来源多出 ``tenant``，都是这里先红。
        页面只摆这一家能设的那几格，所以按 key 对齐比，不比的键归下面那条名单用例管。
        """
        await settings.set_many({"TIER_HIGH_MODEL": "qwen-platform", "ALARM_CROWD_MIN": "5"})
        platform = {e["key"]: e for e in settings.list_all()}
        scoped = settings.list_scoped(TENANT_A)

        self.assertEqual([e["key"] for e in scoped],
                         [k for k in settings.SPEC if k in settings.tenant_keys()])
        for e in scoped:
            p = platform[e["key"]]
            self.assertEqual(e["value"], p["value"], e["key"])
            self.assertEqual(e["source"], p["source"], e["key"])
            self.assertEqual(e["platform_value"], p["value"], e["key"])
            self.assertFalse(e["overridden"], f"{e['key']} 没登记过覆盖却报了 overridden")

    async def test_tenant_list_is_the_first_batch_only(self) -> None:
        """名单本身钉住：进程级那几格不许混进来，名单里的键必须真存在且平台侧可写。

        名单和 SPEC 是两处写的，改名或删格时 SPEC 少一格不会报错 —— 那样页面上
        「这一家能设的」会静默少一格。这条用例就是让它在测线红，而不是等客户问。
        """
        allowed = settings.tenant_keys()
        for key in settings.TENANT_KEYS:
            self.assertIn(key, settings.SPEC, f"{key} 不在 SPEC 里：名单留了条死键")
            self.assertIn(key, settings.WRITABLE, f"{key} 平台侧都不可写，更不该按家设")
        for machine_key in ("FLOW_WORKER_CONCURRENCY", "FLOW_LEASE_SECS", "FLOW_POLL_INTERVAL",
                            "API_KEY", "FLOW_TASK_RETENTION_DAYS", "CALLBACK_POLL_INTERVAL",
                            "ALARM_QUEUE_WARN"):
            self.assertNotIn(machine_key, allowed, f"{machine_key} 是这台机器怎么跑的")
        # 26 格：原来 24 格，12-02 加了「哪几类是按推断识别的」这一格（ALARM_CAVEAT_EVENTS）
        # —— 它和 ALARM_EVENTS / ALARM_UNSUPPORTED 同组，是一家认哪些场景的事。
        # 12-07 再加「数量候选阈值」（ALARM_COUNT_OPTIONS）：一家习惯按几个算聚集，
        # 是这一家自己的事，不该被平台默认值绑住。
        # 12-08 再加两格（ALARM_PLATE_LIST / ALARM_PLATE_MATCH）：车牌名单与比对口径是
        # "这一家要认哪几辆车"的事，平台默认值绑不住它；名单没定之前默认留空 = 不判归属。
        # 12-08 再加「配置链路开不开思考」（ALARM_LLM_THINKING）：和 ALARM_VL_THINKING 同一族，
        # 一家换了自己的模型档，慢不慢这件事也该它自己说了算。名单里那格 PLATE_MATCH 后来
        # 随松口径一起撤了，所以这里是 28 而不是 29。
        # 12-10 再加「五格逐条确认」开关（ALARM_SLOT_FLOW）：默认关，宏视 App 认了
        # `clarify.slot`/`slot_total` 之后由这一家自己开 —— 所以它是"这一家的事"。
        # 12-11 再加两格，都是同一种东西（默认关、可热改、按家开的试验闸）：
        #   ALARM_SAY_LLM（这一屏那句要不要让小模型重写一遍 + 让它选风险族）；
        #   ALARM_INTENT_V2（方向判点表接管配置链路那一刀）。
        # 放按家开而不是平台总闸，是为了能在这一家的隔离实例上先开、别家不受影响 ——
        # S 序列切行为期间这就是我们的灰度口子。
        # 第二批（ASR / 标签提取）再加之前先让宏视用这一批
        self.assertEqual(len(allowed), 31)

    async def test_blank_value_undoes_the_override(self) -> None:
        """留空 = 撤掉这一格（删行），不是「存了个空值」。"""
        await settings.set_many({"CALLBACK_TIMEOUT": "20"})
        await settings.set_many_tenant(TENANT_A, {"CALLBACK_TIMEOUT": "45"})
        self.assertEqual(settings.get_int("CALLBACK_TIMEOUT", TENANT_A), 45)

        await settings.set_many_tenant(TENANT_A, {"CALLBACK_TIMEOUT": ""})
        self.assertEqual(settings.get_int("CALLBACK_TIMEOUT", TENANT_A), 20)
        self.assertEqual(settings.current_tenant_overrides(TENANT_A), {})

        async with task_db.session() as s:
            from sqlalchemy import text
            left = (await s.execute(text(
                "SELECT COUNT(*) FROM flow_tenant_settings WHERE tenant_id=:t"),
                {"t": TENANT_A})).scalar_one()
        self.assertEqual(left, 0)

    async def test_two_tenants_do_not_touch_each_other(self) -> None:
        await settings.set_many_tenant(TENANT_A, {"TIER_HIGH_MODEL": "qwen-a"})
        await settings.set_many_tenant(TENANT_B, {"TIER_LOW_MODEL": "qwen-b"})

        self.assertEqual(settings.get_str("TIER_HIGH_MODEL", tenant_id=TENANT_A), "qwen-a")
        self.assertEqual(settings.get_str("TIER_HIGH_MODEL", tenant_id=TENANT_B),
                         settings.SPEC["TIER_HIGH_MODEL"]["default"])
        self.assertEqual(settings.get_str("TIER_LOW_MODEL", tenant_id=TENANT_B), "qwen-b")

    async def test_cache_survives_a_reload(self) -> None:
        """写完不重新 load 也要立刻生效（同一进程），load 之后另一进程要能跟上。"""
        await settings.set_many_tenant(TENANT_A, {"TIER_MID_MODEL": "qwen-mid-x"})
        self.assertEqual(settings.get_str("TIER_MID_MODEL", TENANT_A), "qwen-mid-x")

        settings._tvals.clear()          # 模拟另一个进程：只有库里那份
        await settings.load(force=True)
        self.assertEqual(settings.get_str("TIER_MID_MODEL", TENANT_A), "qwen-mid-x")

    async def test_positional_tenant_is_not_a_default(self) -> None:
        """六个 getter 的第二位一律是租户。写反了不会报错，只会把这家 id 当成默认值端出去。"""
        await settings.set_many_tenant(TENANT_A, {"TIER_HIGH_MODEL": "qwen-pos"})
        self.assertEqual(settings.get_str("TIER_HIGH_MODEL", TENANT_A), "qwen-pos")
        self.assertEqual(settings.get_str("TIER_HIGH_MODEL", "t-没配过"),
                         settings.SPEC["TIER_HIGH_MODEL"]["default"])


class ScopeBindingTest(ScopeBase):
    async def test_contextvar_reaches_reads_without_params(self) -> None:
        """读侧不带 tenant_id 也要吃作用域 —— 传下去的那十几处签名不存在。"""
        await settings.set_many_tenant(TENANT_A, {"TIER_HIGH_MODEL": "qwen-scoped"})

        token = settings.open_tenant_scope(TENANT_A)
        try:
            self.assertEqual(settings.get_str("TIER_HIGH_MODEL"), "qwen-scoped")
            self.assertEqual(settings.tenant_scope(), TENANT_A)

            async def child():
                return settings.get_str("TIER_HIGH_MODEL")
            # worker 的并行子步是 create_task 起来的：上下文要复制得到
            self.assertEqual(await asyncio.create_task(child()), "qwen-scoped")
        finally:
            settings.reset_tenant_scope(token)
        self.assertEqual(settings.get_str("TIER_HIGH_MODEL"),
                         settings.SPEC["TIER_HIGH_MODEL"]["default"])
        self.assertIsNone(settings.tenant_scope())

    async def test_no_scope_means_platform_only(self) -> None:
        await settings.set_many_tenant(TENANT_A, {"TIER_HIGH_MODEL": "qwen-a"})
        self.assertEqual(settings.get_str("TIER_HIGH_MODEL"),
                         settings.SPEC["TIER_HIGH_MODEL"]["default"])

    async def test_secret_source_names_the_layer(self) -> None:
        """报错句要能分清「你们家那格」与「平台默认」，别让人在自己部署里找环境变量。"""
        await settings.set_many({"DASHSCOPE_API_KEY": "sk-platform"})
        self.assertEqual(settings.secret_source("DASHSCOPE_API_KEY"), "db")

        await settings.set_many_tenant(TENANT_A, {"DASHSCOPE_API_KEY": "sk-tenant"})
        token = settings.open_tenant_scope(TENANT_A)
        try:
            self.assertEqual(settings.get_secret("DASHSCOPE_API_KEY"), "sk-tenant")
            self.assertEqual(settings.secret_source("DASHSCOPE_API_KEY"), "tenant")
        finally:
            settings.reset_tenant_scope(token)


    async def test_missing_key_msg_names_the_layer(self) -> None:
        """那句报错要分两样：客户照「set/export 环境变量」在自己的部署里永远找不到那一格。"""
        from common import llm_client

        plain = llm_client.missing_key_msg()
        self.assertIn("设置中心", plain)
        self.assertNotIn("租户 ", plain)

        token = settings.open_tenant_scope(TENANT_A)
        try:
            scoped = llm_client.missing_key_msg()
        finally:
            settings.reset_tenant_scope(token)
        self.assertIn(TENANT_A, scoped)
        self.assertIn("租户参数", scoped)

    async def test_auth_pin_binds_the_scope_for_reads(self) -> None:
        """鉴权那一步同时钉两处：state 上的归属 + 设置中心的作用域。

        少钉后一处，区域识别这种**在请求里**直接打模型的口就会拿平台钥匙花本家的钱。
        """
        from types import SimpleNamespace

        from api import _auth

        await settings.set_many_tenant(TENANT_A, {"TIER_HIGH_MODEL": "qwen-pinned"})
        req = SimpleNamespace(state=SimpleNamespace())
        _auth._pin_tenant(req, {"tenant_id": TENANT_A, "name": "宏视"}, "key")

        self.assertEqual(req.state.tenant_source, "key")
        self.assertEqual(settings.get_str("TIER_HIGH_MODEL"), "qwen-pinned")


class ValidationTest(ScopeBase):
    async def test_same_rulers_as_platform(self) -> None:
        """SPEC 那一套判据在租户侧一样吃得住：形态、范围、只读键。"""
        with self.assertRaises(settings.SpecError):
            await settings.set_many_tenant(TENANT_A, {"TIER_HIGH_MODEL": "最高档那个"})
        with self.assertRaises(settings.SpecError):
            await settings.set_many_tenant(TENANT_A, {"CALLBACK_TIMEOUT": "999999"})
        with self.assertRaises(settings.SpecError):
            await settings.set_many_tenant(TENANT_A, {"FLOW_DB_URL": "sqlite:///别家.db"})
        self.assertEqual(settings.current_tenant_overrides(TENANT_A), {})

    async def test_machine_level_key_is_refused(self) -> None:
        """页面不显示拦不住直接打接口的调用：进程级那几格按家写进去没人读，只会误导。"""
        with self.assertRaises(settings.SpecError) as ctx:
            await settings.set_many_tenant(TENANT_A, {"FLOW_WORKER_CONCURRENCY": "1"})
        self.assertIn("不按租户设", str(ctx.exception))
        self.assertEqual(settings.current_tenant_overrides(TENANT_A), {})

    async def test_missing_tenant_id_is_refused(self) -> None:
        with self.assertRaises(settings.SpecError):
            await settings.set_many_tenant("  ", {"TIER_HIGH_MODEL": "qwen-x"})

    async def test_unknown_key_is_refused(self) -> None:
        with self.assertRaises(settings.SpecError):
            await settings.set_many_tenant(TENANT_A, {"NOT_A_SETTING": "1"})


class OldDatabaseTest(ScopeBase):
    async def test_missing_table_does_not_break_platform_layer(self) -> None:
        """老库上这张表还不存在：「有覆盖」整体不成立，但平台那一层必须照常更新。"""
        await settings.set_many_tenant(TENANT_A, {"TIER_HIGH_MODEL": "qwen-a"})
        async with task_db._engine.begin() as conn:
            await conn.exec_driver_sql("DROP TABLE flow_tenant_settings")

        await settings.set_many({"TIER_MID_MODEL": "qwen-platform-mid"})
        settings._tvals.clear()
        await settings.load(force=True)          # 不能抛

        self.assertEqual(settings._tvals, {})
        self.assertEqual(settings.get_str("TIER_MID_MODEL"), "qwen-platform-mid")
        self.assertEqual(settings.get_str("TIER_HIGH_MODEL", TENANT_A),
                         settings.SPEC["TIER_HIGH_MODEL"]["default"])


class TenantScopedReadTest(ScopeBase):
    """带上下文之后，「取钥匙、取档位」那一刻吃的是这一家的格。

    鉴权那一步和 worker 的 ``_run_task`` 各绑一次同一个作用域（两处都没有 tenant_id
    参数可往下传），这里绑一次等于验那两处的效果；真起服务投一张图属于走查，不占测线。
    """

    async def test_api_key_follows_the_tenant(self) -> None:
        from common import llm_client

        await settings.set_many({"DASHSCOPE_API_KEY": "sk-platform"})
        await settings.set_many_tenant(TENANT_A, {"DASHSCOPE_API_KEY": "sk-tenant-a"})

        token = settings.open_tenant_scope(TENANT_A)
        try:
            self.assertEqual(llm_client.get_api_key(), "sk-tenant-a")
        finally:
            settings.reset_tenant_scope(token)
        self.assertEqual(llm_client.get_api_key(), "sk-platform")

    async def test_model_tier_follows_the_tenant(self) -> None:
        await settings.set_many_tenant(TENANT_A, {"TIER_LOW_MODEL": "qwen-cheap"})
        token = settings.open_tenant_scope(TENANT_A)
        try:
            self.assertEqual(settings.get_str("TIER_LOW_MODEL"), "qwen-cheap")
        finally:
            settings.reset_tenant_scope(token)
        self.assertEqual(settings.get_str("TIER_LOW_MODEL"),
                         settings.SPEC["TIER_LOW_MODEL"]["default"])


if __name__ == "__main__":
    unittest.main()
