# -*- coding: utf-8 -*-
"""上传件的磁盘窗（``common/retention.py`` 的 uploads 那一格）。

这一格管的是**盘上的文件**，跟库里那四样不同源：写 ``app/uploads/`` 的只有
``api/upload.py`` 那一个人工上传口，而全库此前**没有任何一处删它** —— 传一次就永久占盘。
时间窗之外还有一道体积封顶，因为一批批量测试一小时内就能把盘塞满，那种情形下
"等下一轮时间窗"没有意义。

判据五条：过期才删、封顶从最旧删起、两窗命中同一张只算一次、``plan`` 不落删、
两格都关着时一张都不动。
"""
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.async_case import IsolatedAsyncioTestCase

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from common import retention, settings, task_db, uploads  # noqa: E402


class UploadsWindowTest(IsolatedAsyncioTestCase):
    """``_sweep_uploads`` 的两道窗，以及它跟 plan/apply/stats 的接线。"""

    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="uploads_retention_")
        self.db_dir = tempfile.mkdtemp(prefix="uploads_retention_db_")
        os.environ["FLOW_DB_URL"] = (
            f"sqlite+aiosqlite:///{os.path.join(self.db_dir, 'up.db')}".replace("\\", "/"))
        await task_db.init_db()
        await settings.load(force=True)
        # 真实 uploads/ 一律不许碰：测的是逻辑，不是把这台机器传过的图删了
        self._saved_dir = uploads.UPLOAD_DIR
        uploads.UPLOAD_DIR = Path(self.tmpdir)
        # 库里那四样先关着，这一屏只看上传件
        await settings.set_many({
            "FLOW_EVENT_RETENTION_SECS": "0",
            "FLOW_STEP_RETENTION_DAYS": "0",
            "FLOW_TASK_RETENTION_DAYS": "0",
            "FLOW_AWAIT_EXPIRE_DAYS": "0",
        })

    async def asyncTearDown(self) -> None:
        uploads.UPLOAD_DIR = self._saved_dir
        os.environ.pop("FLOW_DB_URL", None)
        # sqlite 会留 -wal/-shm，rmtree 比逐文件删 + rmdir 靠谱（后者在 Windows 上报「目录非空」）
        shutil.rmtree(self.tmpdir, ignore_errors=True)
        shutil.rmtree(self.db_dir, ignore_errors=True)
        await task_db.dispose_db()
        settings.invalidate()

    def put(self, name: str, size: int, *, age_days: float = 0.0) -> Path:
        p = Path(self.tmpdir) / name
        p.write_bytes(b"x" * size)
        when = time.time() - age_days * 86400
        os.utime(p, (when, when))
        return p

    async def set_windows(self, *, days: int, max_mb: int) -> None:
        await settings.set_many({
            "FLOW_UPLOAD_RETENTION_DAYS": str(days),
            "FLOW_UPLOAD_MAX_MB": str(max_mb),
        })

    async def test_only_expired_files_go(self) -> None:
        """时间窗只砍过线的：三天前那张在 14 天窗里必须活着。"""
        self.put("old.jpg", 1000, age_days=30)
        keep = self.put("new.jpg", 1000, age_days=3)
        await self.set_windows(days=14, max_mb=0)

        plan = await retention.plan()
        self.assertEqual((plan["uploads_files"], plan["uploads_bytes"]), (1, 1000))
        done = await retention.apply()
        self.assertEqual((done["uploads_files"], done["uploads_bytes"]), (1, 1000))
        self.assertFalse((Path(self.tmpdir) / "old.jpg").exists())
        self.assertTrue(keep.exists(), "没过期那张不许动")

    async def test_cap_off_and_line_not_crossed_leave_files(self) -> None:
        """封顶这一半的两条：填 0 = 不按体积封顶；没超过线也不动。"""
        for name, day in (("a.jpg", 1), ("b.jpg", 2), ("c.jpg", 3)):
            self.put(name, 400, age_days=day)
        await self.set_windows(days=0, max_mb=1)   # 三张共 1200 字节，远在 1MB 之下
        self.assertEqual((await retention.plan())["uploads_files"], 0, "没超封顶就不该删")
        await self.set_windows(days=0, max_mb=0)
        self.assertEqual((await retention.apply()).get("uploads_files", 0), 0, "0 = 不封顶")
        self.assertEqual(len(list(Path(self.tmpdir).iterdir())), 3)

    async def test_cap_deletes_oldest_until_under_line(self) -> None:
        """封顶线压下来时删的顺序必须是「最旧先走」，删够就停。

        封顶那一格在设置里单位是 MB（最小 1MB，装不下几千字节的差异），所以这里直接喂
        ``_sweep_uploads`` 的字节数 —— 接线那两条在 ``test_cap_off_and_line_not_crossed``
        与 ``test_only_expired_files_go`` 里已经走通。
        """
        for name, age in (("newest.jpg", 1), ("middle.jpg", 2), ("oldest.jpg", 3)):
            self.put(name, 400, age_days=age)     # age 越大越旧
        out = retention._sweep_uploads(secs=0, max_bytes=800, dry_run=False)
        self.assertEqual((out["files"], out["bytes"]), (1, 400), "删一张就回到线以下")
        self.assertFalse((Path(self.tmpdir) / "oldest.jpg").exists(), "走的必须是最旧那张")
        self.assertTrue((Path(self.tmpdir) / "middle.jpg").exists())
        self.assertTrue((Path(self.tmpdir) / "newest.jpg").exists())

    async def test_both_windows_hitting_one_file_count_once(self) -> None:
        """时间窗和体积封顶同时命中那张，字节不能算两遍。"""
        self.put("same.jpg", 5000, age_days=90)
        self.put("fresh.jpg", 1000, age_days=0)
        await self.set_windows(days=14, max_mb=0)
        out = retention._sweep_uploads(secs=14 * 86400, max_bytes=100, dry_run=True)
        self.assertEqual(out["files"], 2, "过期那张 + 封顶要腾的那张")

        both = retention._sweep_uploads(secs=14 * 86400, max_bytes=1000, dry_run=True)
        self.assertEqual(both["bytes"], 5000, "同一张命中两窗，字节只算一次")
        self.assertEqual(both["files"], 1)

    async def test_plan_does_not_delete(self) -> None:
        """后台「存储」页先 dry-run 看影响面，看完文件必须还在。"""
        p = self.put("only_plan.jpg", 2000, age_days=60)
        await self.set_windows(days=7, max_mb=0)
        self.assertEqual((await retention.plan())["uploads_files"], 1)
        self.assertTrue(p.exists(), "plan 落了删就是拿预览页当清理按钮")

    async def test_windows_closed_leaves_everything(self) -> None:
        """两格都填 0 = 这一样不归我管，一张都不许动。"""
        for i in range(3):
            self.put(f"keep{i}.jpg", 1000, age_days=400)
        await self.set_windows(days=0, max_mb=0)
        self.assertEqual((await retention.apply()).get("uploads_files", 0), 0)
        self.assertEqual(len(list(Path(self.tmpdir).iterdir())), 3)

    async def test_stats_reports_the_dir(self) -> None:
        """现状读数（几张、多少字节）要能在同一屏跟清理结果对着读。"""
        self.put("s1.jpg", 1234, age_days=1)
        self.put("s2.jpg", 5678, age_days=1)
        st = await retention.stats()
        self.assertEqual(st["uploads_files"], 2)
        self.assertEqual(st["uploads_bytes"], 1234 + 5678)

    async def test_missing_dir_is_not_an_error(self) -> None:
        """没传过图 = 目录压根不存在，清理要当"没东西可删"而不是抛异常。"""
        uploads.UPLOAD_DIR = Path(self.tmpdir) / "nope"
        await self.set_windows(days=1, max_mb=1)
        self.assertEqual((await retention.plan())["uploads_files"], 0)
        self.assertEqual((await retention.apply())["uploads_files"], 0)

    async def test_two_new_keys_are_hot_and_grouped(self) -> None:
        """设置中心那一屏：这两格要在「保留」组里、填了立即生效（不然封顶要等重启）。"""
        for key in ("FLOW_UPLOAD_RETENTION_DAYS", "FLOW_UPLOAD_MAX_MB"):
            spec = settings.SPEC[key]
            self.assertEqual(spec["group"], "保留", key)
            self.assertTrue(spec.get("hot"), f"{key} 不热生效就等于改了不认")
        self.assertIn("uploads_secs", retention.windows())
        self.assertIn("uploads_max_bytes", retention.windows())


if __name__ == "__main__":
    unittest.main(verbosity=2)
