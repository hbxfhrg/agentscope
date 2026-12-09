# -*- coding: utf-8 -*-
"""租户层单测：幂等加列、发钥匙认钥匙、按家数账。

跑法（和仓库里其它测试一样，unittest 直跑，从 ``app/`` 目录起）::

    cd app && ../.venv/Scripts/python.exe -m unittest tests.tenant_test

库全部落在临时 SQLite 上，不碰开发库：``_ensure_schema`` 那组用例的意义就是
「旧表能不能被补出新列」，这种 DDL 不该往共享库上试。
"""
import contextlib
import io
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import timedelta
from typing import Any
from unittest.async_case import IsolatedAsyncioTestCase

from sqlalchemy import select, update

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from common import task_db, task_repo, tenants  # noqa: E402
from common.task_db import (  # noqa: E402
    FAILED,
    RUNNING,
    SUCCEEDED,
    FlowTaskRow,
    FlowTaskStepRow,
    utcnow,
)


def _url(tmpdir: str, name: str) -> str:
    return "sqlite+aiosqlite:///" + os.path.join(tmpdir, name).replace("\\", "/")


class EnsureSchemaTest(IsolatedAsyncioTestCase):
    """``create_all`` 只建不改，旧表上的新列必须靠幂等迁移补出来。"""

    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="tenant_schema_")
        self.db = os.path.join(self.tmp, "old.db")
        # 手工造一张「代码改了、库还没改」的旧 flow_tasks，并留一行历史任务
        c = sqlite3.connect(self.db)
        c.execute("CREATE TABLE flow_tasks (task_id VARCHAR(32) NOT NULL PRIMARY KEY,"
                  " flow_type VARCHAR(64) NOT NULL)")
        c.execute("INSERT INTO flow_tasks (task_id, flow_type) VALUES ('old-1','tag_extract')")
        c.commit()
        c.close()

    def _snapshot(self):
        c = sqlite3.connect(self.db)
        cols = {r[1] for r in c.execute("PRAGMA table_info(flow_tasks)")}
        idx = {r[1] for r in c.execute("PRAGMA index_list(flow_tasks)")}
        tables = {r[0] for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        c.close()
        return cols, idx, tables

    async def test_adds_missing_column_and_index_only_once(self):
        cols, _, _ = self._snapshot()
        self.assertNotIn("tenant_id", cols)

        await task_db.init_db(_url(self.tmp, "old.db"))
        try:
            cols, idx, tables = self._snapshot()
            self.assertIn("tenant_id", cols)          # 缺的列补上了
            self.assertIn("ix_tenant_created", idx)    # 缺的索引补上了
            self.assertIn("flow_tenants", tables)      # 新表由 create_all 建

            # 历史行没被清掉，新列读出来是空
            async with task_db.session() as s:
                row = (await s.execute(
                    select(FlowTaskRow).where(FlowTaskRow.task_id == "old-1")
                )).scalar_one()
                self.assertIsNone(row.tenant_id)

            # 第二次不能再发 DDL：每次重启都补一堆列就是事故
            async with task_db._engine.begin() as conn:
                added = await conn.run_sync(task_db._ensure_schema)
                self.assertEqual(added, [])
        finally:
            await task_db.dispose_db()

    async def test_missing_index_warns_but_missing_column_blocks(self):
        """补不上时分两档：缺索引只打一行警告，缺列才让服务起不来。

        为什么不合并成一句「结构没对齐」：开发库那个账号没有 ``ALTER`` 权限，
        一条 ``tenant_id`` 的 DDL 没落，就能让运维中心、门户、提交任务一起 500 ——
        那是缺列。索引不一样，它只决定快慢，为它停机是拿「慢」换「不能用了」。
        两条都由同一个循环执行，所以最容易在改「按种类分流」时被一起放走或一起拦下。
        """
        await task_db.init_db(_url(self.tmp, "old.db"))
        real = task_db._pending_ddl
        # 已存在的索引名再建一次 → SQLite 当场报「already exists」，那就是「补不上」的形态
        dup = ("CREATE INDEX ix_tenant_created ON flow_tasks (tenant_id)",
               "flow_tasks.ix_tenant_created", "index")
        # 非空列加在有行的表上 → SQLite 报「Cannot add a NOT NULL column」
        col = ("ALTER TABLE flow_tasks ADD COLUMN never_filled VARCHAR(8) NOT NULL",
               "flow_tasks.never_filled", "column")
        try:
            task_db._pending_ddl = lambda conn: [dup]
            async with task_db._engine.begin() as conn:
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    added = await conn.run_sync(task_db._ensure_schema)
            self.assertEqual(added, [])               # 没补成东西，也没报错
            self.assertIn("索引没补上", buf.getvalue())
            self.assertIn("查得慢", buf.getvalue())

            task_db._pending_ddl = lambda conn: [col]
            async with task_db._engine.begin() as conn:
                with self.assertRaises(task_db.SchemaBlocked) as cm:
                    await conn.run_sync(task_db._ensure_schema)
            self.assertIn("ADD COLUMN never_filled", str(cm.exception))
        finally:
            task_db._pending_ddl = real
            await task_db.dispose_db()


class KeyShapeTest(unittest.TestCase):
    def test_key_shape_and_hash(self):
        k = tenants.new_key()
        self.assertTrue(k.startswith(tenants.KEY_PREFIX))
        self.assertEqual(len(k), 3 + tenants.KEY_HEX_CHARS)
        self.assertEqual(k[3:], k[3:].lower())
        self.assertNotEqual(k, tenants.new_key())
        self.assertEqual(tenants.hash_key("a"), tenants.hash_key("a"))
        self.assertEqual(len(tenants.hash_key("a")), 64)
        # 前缀够后台认人，又短到不会把整把钥匙抄进列表页
        self.assertEqual(tenants.key_hint(k), k[:11])


class TenantIdentityTest(IsolatedAsyncioTestCase):
    """发钥匙 / 认钥匙 / 停用 / 轮换 / 写侧校验。"""

    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="tenant_id_")
        await task_db.init_db(_url(self.tmp, "t.db"))
        tenants.invalidate()
        tenants._touch_at.clear()

    async def asyncTearDown(self) -> None:
        await task_db.dispose_db()
        tenants.invalidate()

    async def test_issue_then_resolve(self):
        rec, plaintext = await tenants.create("宏视", contact="张三", note="园区摄像头")
        self.assertTrue(rec["tenant_id"])
        self.assertEqual(rec["status"], tenants.STATUS_ENABLED)
        self.assertEqual(rec["key_hint"], plaintext[:11])
        # 公开视图里没有哈希，也没有整把明文钥匙
        self.assertNotIn("key_hash", rec)
        self.assertNotIn(plaintext, str(rec))

        hit = await tenants.resolve(plaintext)
        self.assertEqual(hit["tenant_id"], rec["tenant_id"])
        self.assertEqual(hit["name"], "宏视")
        self.assertIsNone(await tenants.resolve(plaintext + "x"))
        self.assertIsNone(await tenants.resolve(""))
        # 认过一次之后 last_used_at 有值（节流窗内第二次不再写，所以只看第一次）
        self.assertIsNotNone((await tenants.get(rec["tenant_id"]))["last_used_at"])

    async def test_disabled_key_stops_resolving(self):
        rec, plaintext = await tenants.create("南网")
        await tenants.set_status(rec["tenant_id"], tenants.STATUS_DISABLED)
        self.assertIsNone(await tenants.resolve(plaintext))
        fresh = await tenants.get(rec["tenant_id"])
        self.assertEqual(fresh["status"], tenants.STATUS_DISABLED)
        self.assertIsNotNone(fresh["disabled_at"])
        # 行还在：老任务的归属要查得到名字
        await tenants.set_status(rec["tenant_id"], tenants.STATUS_ENABLED)
        self.assertIsNotNone(await tenants.resolve(plaintext))
        self.assertIsNone((await tenants.get(rec["tenant_id"]))["disabled_at"])

    async def test_rotate_kills_the_old_key(self):
        rec, old = await tenants.create("腾讯侧")
        fresh, new = await tenants.rotate_key(rec["tenant_id"])
        self.assertNotEqual(old, new)
        self.assertEqual(fresh["key_hint"], new[:11])
        self.assertIsNone(await tenants.resolve(old))
        self.assertIsNotNone(await tenants.resolve(new))

    async def test_update_info_keeps_untouched_fields(self):
        rec, _ = await tenants.create("甲", contact="李四", note="一期")
        out = await tenants.update_info(rec["tenant_id"], name="乙")
        self.assertEqual(out["name"], "乙")
        self.assertEqual(out["contact"], "李四")     # 没传 = 不动
        self.assertEqual(out["note"], "一期")
        cleared = await tenants.update_info(rec["tenant_id"], note="")
        self.assertEqual(cleared["note"], "")        # 传空串 = 清空

    async def test_write_validation(self):
        with self.assertRaises(tenants.TenantError):
            await tenants.create("   ")
        with self.assertRaises(tenants.TenantError):
            await tenants.create("名" * (tenants.MAX_NAME_CHARS + 1))

        rec, _ = await tenants.create("同一")
        other, _ = await tenants.create("另一家")
        with self.assertRaises(tenants.TenantError):      # 重名：运维中心分不出两家
            await tenants.create("同一")
        with self.assertRaises(tenants.TenantError):
            await tenants.update_info(other["tenant_id"], name="同一")
        # 名字改回自己那份不算撞名
        self.assertEqual((await tenants.update_info(
            rec["tenant_id"], name="同一"))["name"], "同一")
        with self.assertRaises(tenants.TenantError):
            await tenants.set_status("tn_没这家", "enabled")
        with self.assertRaises(tenants.TenantError):
            await tenants.rotate_key("tn_没这家")
        with self.assertRaises(tenants.TenantError):      # 状态只能是两个值之一
            await tenants.set_status(other["tenant_id"], "paused")


class TenantMultiKeyTest(IsolatedAsyncioTestCase):
    """一家多把钥匙：并存、单停一把、轮换全停、老列搬家。"""

    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="tenant_keys_")
        await task_db.init_db(_url(self.tmp, "k.db"))
        tenants.invalidate()
        tenants._touch_at.clear()

    async def asyncTearDown(self) -> None:
        await task_db.dispose_db()
        tenants.invalidate()

    async def test_two_keys_coexist_and_revoke_one(self) -> None:
        rec, oa_key = await tenants.create("宏视")
        view, report_key = await tenants.add_key(rec["tenant_id"], label="报表任务")
        self.assertEqual(view["key_hint"], report_key[:11])
        # 两把都认，且都指到同一家
        self.assertEqual((await tenants.resolve(oa_key))["tenant_id"], rec["tenant_id"])
        self.assertEqual((await tenants.resolve(report_key))["tenant_id"], rec["tenant_id"])
        # 门户显示的是「手里这把」的前缀，不是租户行上那列
        self.assertEqual((await tenants.resolve(oa_key))["key_hint"], oa_key[:11])
        self.assertEqual((await tenants.resolve(report_key))["key_hint"], report_key[:11])

        n = await tenants.revoke_key(view["key_id"])
        self.assertEqual(n, 1)
        self.assertIsNone(await tenants.resolve(report_key), "停掉的那把必须立刻认不出")
        self.assertIsNotNone(await tenants.resolve(oa_key), "别把不受影响")
        listed = await tenants.list_keys(rec["tenant_id"])
        self.assertEqual([k["status"] for k in listed], [tenants.KEY_ENABLED, tenants.KEY_REVOKED])
        # 行不删：停用那把还留在清单里，老任务的归属才查得到
        self.assertEqual(len(listed), 2)

    async def test_rotate_kills_every_previous_key(self) -> None:
        rec, first = await tenants.create("南网")
        _, second = await tenants.add_key(rec["tenant_id"], label="外包联调")
        _view, third = await tenants.rotate_key(rec["tenant_id"])
        for old in (first, second):
            self.assertIsNone(await tenants.resolve(old), "轮换后旧钥匙还能调 = 轮换没起作用")
        self.assertIsNotNone(await tenants.resolve(third))

    async def test_legacy_column_key_migrates_and_still_resolves(self) -> None:
        """升级前发的那把钥匙：搬进新表后必须仍然认得出，否则现网调用方全线 401。"""
        from sqlalchemy import delete

        rec, plaintext = await tenants.create("老租户")
        async with task_db.session() as s:
            # 假装这行是升级前建的：钥匙只在 flow_tenants.key_hash 上，新表里没行
            await s.execute(delete(tenants.FlowTenantKeyRow).where(
                tenants.FlowTenantKeyRow.tenant_id == rec["tenant_id"]))
            await s.commit()
        self.assertIsNone(await tenants.resolve(plaintext), "新表没行时不该认（先确认测试前提）")
        moved = await tenants.migrate_legacy_keys()
        self.assertEqual(moved, 1)
        self.assertIsNotNone(await tenants.resolve(plaintext), "搬家后老钥匙要立刻能用")
        # 幂等：再跑一次不重复插行，也不撞唯一索引
        self.assertEqual(await tenants.migrate_legacy_keys(), 0)
        self.assertEqual(len(await tenants.list_keys(rec["tenant_id"])), 1)

    async def test_list_all_keys_groups_by_tenant(self) -> None:
        a, _ = await tenants.create("甲家")
        b, _ = await tenants.create("乙家")
        await tenants.add_key(a["tenant_id"], label="第二把")
        grouped = await tenants.list_all_keys()
        self.assertEqual(sorted(grouped), sorted([a["tenant_id"], b["tenant_id"]]))
        self.assertEqual(len(grouped[a["tenant_id"]]), 2)
        self.assertEqual(len(grouped[b["tenant_id"]]), 1)

class TenantUsageTest(IsolatedAsyncioTestCase):
    """按家数账：条数 / 成功率 / 耗时 / 模型 token / 步骤字节。"""

    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="tenant_usage_")
        await task_db.init_db(_url(self.tmp, "u.db"))
        tenants.invalidate()
        rec_a, _ = await tenants.create("甲")
        rec_b, _ = await tenants.create("乙")
        self.a, self.b = rec_a["tenant_id"], rec_b["tenant_id"]

    async def asyncTearDown(self) -> None:
        await task_db.dispose_db()
        tenants.invalidate()

    async def _task(self, tenant_id: str | None, *, flow: str = "tag_extract",
                    status: str = SUCCEEDED, secs: float | None = 12.5,
                    step_bytes: int = 0, usage: tuple[int, int, int, int] | None = None,
                    ) -> str:
        """落一条任务，并把状态/耗时/步骤字节/模型账按用例需要摆好。"""
        row, _ = await task_repo.submit(flow, tenant_id=tenant_id)
        now = utcnow()
        values: dict[str, Any] = {"status": status}
        if secs is not None:
            # started_at 只记首次抢到租约的时间，终态才有 finished_at
            values["started_at"] = now
            values["finished_at"] = now + timedelta(seconds=secs)
        if usage:
            # 走 worker 收尾时那四列是被 SQL 侧「列 = 列 + 增量」加出来的；这里直接摆值，
            # 测的是汇总口（SUM），加不加得对由 alarm_usage_account_test 那组盯。
            values.update(usage_prompt_tokens=usage[0], usage_completion_tokens=usage[1],
                          usage_cached_tokens=usage[2], usage_calls=usage[3])
        async with task_db.session() as s:
            await s.execute(
                update(FlowTaskRow)
                .where(FlowTaskRow.task_id == row.task_id).values(**values)
            )
            if step_bytes:
                s.add(FlowTaskStepRow(task_id=row.task_id, step_name="extract",
                                      data=b"x" * step_bytes, raw_bytes=step_bytes,
                                      stored_bytes=step_bytes // 2))
            await s.commit()
        return row.task_id

    async def test_grouped_by_tenant_with_unassigned_bucket(self):
        await self._task(self.a, status=SUCCEEDED, step_bytes=1000)
        await self._task(self.a, status=FAILED, step_bytes=2000)
        await self._task(self.b, status=RUNNING, secs=None)
        await self._task(None)   # 后台自己跑的，tenant_id 为空

        out = await tenants.usage_by_tenant()
        cell = out[self.a]
        self.assertEqual(cell["tasks"], 2)
        self.assertEqual(cell["succeeded"], 1)
        self.assertEqual(cell["failed"], 1)
        self.assertEqual(cell["success_rate"], 0.5)
        # 耗时按秒核，不按毫秒：库里存的是微秒差、汇总口最后才 round()，几条 12.5 秒相加
        # 会带上 ±1ms 的舍入位（同一份数据全量里读到 50001、单跑读到 50000 就是这一位）。
        # 这两格要钉的是「几条相加、后台那桶只算一次」那个形状，不是毫秒精度。
        self.assertAlmostEqual(cell["duration_ms"] / 1000, 25, delta=1, msg=str(cell))
        self.assertEqual(cell["step_rows"], 2)
        self.assertEqual(cell["step_raw_bytes"], 3000)
        self.assertEqual(cell["step_stored_bytes"], 1500)
        self.assertEqual(cell["flows"], {"tag_extract": 2})

        self.assertEqual(out[self.b]["tasks"], 1)
        self.assertEqual(out[self.b]["succeeded"], 0)
        self.assertEqual(out[self.b]["success_rate"], None)   # 没终态 ≠ 0%
        self.assertEqual(out[self.b]["duration_ms"], 0)       # 还在跑 → 没有耗时

        self.assertEqual(out[""]["tasks"], 1)                 # 后台/未登记那一桶
        self.assertEqual(sum(c["tasks"] for c in out.values()), 4)

    async def test_token_book_sums_per_tenant_and_total(self):
        """四格 token 按家 SUM、跨家相加不重不漏。

        汇总口存在的全部意义是这一句能回答「这一家这个月烧了多少 token」。四格在收尾
        那边是「列 = 列 + 增量」加出来的（``task_repo._usage_updates``），这里只验加总：
        记账本身对不对由 ``alarm_usage_account_test`` 那组盯。
        """
        await self._task(self.a, usage=(1000, 100, 900, 2))
        await self._task(self.a, usage=(500, 50, 0, 1))
        await self._task(self.b, usage=(700, 70, 700, 1))
        await self._task(None)      # 记账列落地之前的历史行：四格都是 0

        cell_a = await tenants.usage_for(self.a)
        self.assertEqual(
            (cell_a["tokens_prompt"], cell_a["tokens_completion"],
             cell_a["tokens_cached"], cell_a["llm_calls"]),
            (1500, 150, 900, 3), cell_a)
        self.assertEqual((await tenants.usage_for(self.b))["tokens_prompt"], 700)

        total = await tenants.usage_for(None)
        self.assertEqual(
            (total["tokens_prompt"], total["tokens_completion"],
             total["tokens_cached"], total["llm_calls"]),
            (2200, 220, 1600, 4), total)
        # 没这一家也得给得出四格：出 None 会让门户那一格读成第三种意思
        nowhere = await tenants.usage_for("tn_没这家")
        self.assertEqual(nowhere["llm_calls"], 0)
        self.assertEqual(nowhere["tokens_prompt"], 0)

    async def test_single_tenant_and_total(self):
        await self._task(self.a, flow="asr_transcribe")
        await self._task(self.a, flow="tag_extract")
        await self._task(self.b)
        await self._task(None)

        only = await tenants.usage_for(self.a)
        self.assertEqual(only["tasks"], 2)
        self.assertEqual(only["flows"], {"asr_transcribe": 1, "tag_extract": 1})

        total = await tenants.usage_for(None)
        self.assertEqual(total["tasks"], 4)      # 各家相加，后台那桶只算一次
        self.assertEqual(total["flows"], {"asr_transcribe": 1, "tag_extract": 3})
        self.assertAlmostEqual(total["duration_ms"] / 1000, 50, delta=1,   # 四条各 12.5 秒
                               msg="按秒核，理由见上面那处（舍入位不是这一条要测的东西）")

        nowhere = await tenants.usage_for("tn_没这家")
        self.assertEqual(nowhere["tasks"], 0)
        self.assertIsNone(nowhere["success_rate"])

    async def test_date_range_filters(self):
        task_id = await self._task(self.a)
        async with task_db.session() as s:
            created_at = (await s.get(FlowTaskRow, task_id)).created_at
        hit = await tenants.usage_by_tenant(
            created_from=created_at - timedelta(minutes=5),
            created_to=created_at + timedelta(minutes=5))
        self.assertEqual(hit[self.a]["tasks"], 1)
        # 止是右开：把止正好设在 created_at 那一刻，这条就该被排除
        miss = await tenants.usage_by_tenant(
            created_from=created_at - timedelta(minutes=5), created_to=created_at)
        self.assertEqual(miss, {})
        past = await tenants.usage_by_tenant(created_to=created_at - timedelta(days=1))
        self.assertEqual(past, {})


if __name__ == "__main__":
    unittest.main()
