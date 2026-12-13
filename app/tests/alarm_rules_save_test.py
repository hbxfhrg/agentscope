# -*- coding: utf-8 -*-
"""H5「保存设置」真正落库那一条链路的测线：写口、读口、拒收的那几形。

跑法::

    python app/tests/alarm_rules_save_test.py

用 sqlite 临时文件库，不启 worker，也不碰开发 MySQL。

这一条出口是**新写的**（``POST/GET /api/ai/rules`` + 表 ``flow_alarm_rules``），
旧的测线一条都盖不到它：识别与对话那几套走的是任务行，从来不碰这张表。
所以这里按真链路打：建两个租户各拿一把钥匙，界面那份配置原样发进接口，再从库里读回来比。
"""
import os
import shutil
import sys
import tempfile
import unittest
from unittest.async_case import IsolatedAsyncioTestCase

import httpx

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from api import _rate as rate          # noqa: E402
from common import alarm_core as core   # noqa: E402
from common import alarm_rules, tenants, task_db  # noqa: E402


#: 客户在界面上逐项点齐的那一份（与 H5 ``draft(true)`` 同一形状）：
#: 一条绑到「店门口」的关注、一条勿扰、两段时段、工作日生效、圈了两块几何区域。
FULL_RULE = {
    "scene": "商铺",
    "focus_events": [{"label": "人员进入", "regions": ["店门口"]}, "车辆出现"],
    "mute_events": ["树叶晃动"],
    "mute_abstract": False,
    "time_ranges": [{"start": "09:00", "end": "11:00"}, {"start": "22:00", "end": "02:00"}],
    "days": ["工作日"],
    "region": "门口那一片",
    "regions": [
        {"name": "店门口", "bbox": [0.0, 0.55, 0.5, 1.0]},
        {"name": "车道", "bbox": [0.5, 0.55, 1.0, 1.0]},
    ],
}

#: 落库那份里不该出现的内部记账（对客契约没有，库里也不该有）
INTERNAL_KEYS = ("time_said", "label_ok", "image_size", "frame_layout", "confirmed",
                 "conflict_dropped", "offered", "replaced", "panel_derived", "slot_ok")


def _build_app():
    from fastapi import FastAPI

    from api import routers
    from api._errors import install as install_error_shape

    app = FastAPI()
    for r in routers:
        app.include_router(r)
    # 形状不合的那一条要回 400 + FIELD_MISSING，不是框架默认的 422：这道换算装在 main.py 上，
    # 测线里不装就等于测了一个对外不存在的形状（判据见 api/_errors.py）。
    install_error_shape(app)
    return app


class RuleSaveApiTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="alarm_rules_test_")
        db_path = os.path.join(self.tmpdir, "rules.db").replace("\\", "/")
        self._saved_env = {k: os.environ.get(k) for k in ("FLOW_DB_URL", "API_KEY", "FLOW_RUNTIME")}
        os.environ["FLOW_DB_URL"] = f"sqlite+aiosqlite:///{db_path}"
        os.environ.pop("API_KEY", None)      # 钥匙一律用下面真登记的租户密钥
        os.environ["FLOW_RUNTIME"] = "off"
        rate.reset()
        await task_db.init_db()
        self.app = _build_app()
        self.clients = {}
        for tag, name in (("a", "甲店"), ("b", "乙店")):
            info, plaintext = await tenants.create(name)
            self.clients[tag] = self._client_for(plaintext)
            setattr(self, tag, info)

    async def asyncTearDown(self) -> None:
        for client in self.clients.values():
            await client.aclose()
        for key, saved in self._saved_env.items():
            if saved is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = saved
        await task_db.dispose_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _client_for(self, key: str) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),
                                 base_url="http://svc", headers={"X-API-Key": key}, timeout=30)

    async def post(self, tag: str, body: dict):
        return await self.clients[tag].post("/api/ai/rules", json=body)

    async def read(self, tag: str, query: str = ""):
        return await self.clients[tag].get("/api/ai/rules" + ( "?" + query if query else ""))

    # ------------------------------------------------------------- 真写一条
    async def test_a_saved_config_comes_back_from_the_db(self) -> None:
        """> 点保存之后库里有一行，按会话号读回来的是同一份配置。

        断言的是「库里读回的那一份」而不是「刚 POST 的那一份」：接口自己回显自己收到的东西
        是假绿 —— 客户刷新页面之后要看的就是这一行。
        """
        resp = await self.post("a", {"config": FULL_RULE, "session_id": "sess-roundtrip"})
        self.assertEqual(resp.status_code, 200, resp.text)
        row = resp.json()["data"]
        self.assertTrue(row.get("rule_id"), row)
        self.assertTrue(row.get("saved_at"), row)
        self.assertEqual(row.get("session_id"), "sess-roundtrip")
        self.assertEqual(row.get("source"), "h5")

        again = await self.read("a", "session_id=sess-roundtrip")
        self.assertEqual(again.status_code, 200, again.text)
        got = again.json()["data"]
        self.assertEqual(got["count"], 1, got)
        back = got["rules"][0]
        self.assertEqual(back["rule_id"], row["rule_id"])
        self.assertEqual(back["config"], row["config"])
        # 关注两条、勿扰一条、时段两段都在，绑到块上那条也还带着块名
        cfg = back["config"]
        self.assertEqual(len(cfg["focus_events"]), 2, cfg)
        self.assertIn("树叶晃动", core.rule_labels(cfg["mute_events"]), cfg)
        self.assertEqual(len(cfg["time_ranges"]), 2, cfg)
        self.assertEqual(len(cfg["regions"]), 2, cfg)

    async def test_the_row_stores_the_contract_shape_not_the_screen_draft(self) -> None:
        """库里那一行 = 对客契约字段，不是界面那份原样贴回去。

        写库前过一遍 ``merge_draft`` + ``outward_config``：生效日「工作日」要展开成具体那几天
        （存符号 = 读侧还得再翻一次，两处各翻迟早漂），内部记账那些格一格都不许进来
        （库里一套、对客一套正是他反复要摘掉的那种漂）。
        """
        row = (await self.post("a", {"config": FULL_RULE, "session_id": "sess-shape"})).json()["data"]
        cfg = row["config"]
        self.assertEqual(set(cfg["days"]),
                         {"周一", "周二", "周三", "周四", "周五"}, cfg.get("days"))
        for key in INTERNAL_KEYS:
            self.assertNotIn(key, cfg, key)
        self.assertTrue(row.get("confirm_text"), row)

    async def test_an_unchanged_region_list_is_not_stored_as_empty(self) -> None:
        """> 没有勾选区域时，库里那份不该多出一个空的 ``regions``。

        「没有就不给」是这两个接口一贯的口径：空数组留在包里，读的人会当成「有这一格、值是空」
        = 一块都不算。
        """
        plain = dict(FULL_RULE, regions=None, region=None,
                    focus_events=["人员进入"], days=[])
        cfg = (await self.post("a", {"config": plain, "session_id": "sess-noRegion"})).json()["data"]["config"]
        self.assertNotIn("regions", cfg, cfg)
        self.assertNotIn("days", cfg, cfg)

    # ------------------------------------------------------------- 该拒的那几形
    async def test_an_empty_config_is_refused_and_nothing_is_written(self) -> None:
        """一份永远不会响的规则不入库：400 + ``FIELD_MISSING``，而且库里真的没有这一行。

        界面那颗按钮在没有关注也没有勿扰时本来就不给点，这一条测的是接口上同一判据 ——
        直接敲接口的人拦不住禁用态。
        """
        resp = await self.post("a", {"config": {"scene": "商铺"}, "session_id": "sess-blank"})
        self.assertEqual(resp.status_code, 400, resp.text)
        body = resp.json()
        self.assertFalse(body["ok"])
        self.assertEqual(body["code"], "FIELD_MISSING")
        self.assertEqual((await self.read("a", "session_id=sess-blank")).json()["data"]["count"], 0)

    async def test_mute_only_or_abstract_only_is_still_a_rule(self) -> None:
        """只有勿扰、或只打开「环境干扰不提醒」也算有内容 —— 判据是三格任一，不是只看关注。"""
        for tag, sid, cfg in (
                ("a", "sess-mute", dict(FULL_RULE, focus_events=[], mute_events=["陌生人进入"])),
                ("b", "sess-abstract", dict(FULL_RULE, focus_events=[], mute_events=[],
                                            mute_abstract=True))):
            resp = await self.post(tag, {"config": cfg, "session_id": sid})
            self.assertEqual(resp.status_code, 200, f"{tag}: {resp.text}")

    async def test_the_screen_shape_gates_are_the_same_rulers_as_the_dialog(self) -> None:
        """形状闸门复用接口一那个类：八块上限、时段三段、块名必须真存在，都在登记前 400。

        这三形都是「屏上合法、库里变成一条不响的」那种，宁可当场拒。
        """
        nine = [{"name": f"块{i}", "bbox": [0.0, 0.0, 0.1, 0.1]} for i in range(9)]
        cases = (
            ("区域超过八块", dict(FULL_RULE, regions=nine)),
            ("时段超过三段", dict(FULL_RULE, time_ranges=[
                {"start": "01:00", "end": "02:00"}, {"start": "03:00", "end": "04:00"},
                {"start": "05:00", "end": "06:00"}, {"start": "07:00", "end": "08:00"}])),
            ("规则绑了一块不存在的区域", dict(FULL_RULE, focus_events=[
                {"label": "人员进入", "regions": ["没圈过的块"]}])),
        )
        for why, cfg in cases:
            resp = await self.post("a", {"config": cfg, "session_id": "sess-shapeGates"})
            self.assertEqual(resp.status_code, 400, f"{why} 该拒：{resp.status_code} {resp.text}")
        self.assertEqual((await self.read("a", "session_id=sess-shapeGates")).json()["data"]["count"], 0)

    async def test_reading_without_a_key_to_look_up_says_so(self) -> None:
        """> 读口两格都没带时报「要带其中一格」，而不是把整台机器所有家存的规则都倒出来。"""
        resp = await self.read("a")
        self.assertEqual(resp.status_code, 200, resp.text)      # 信封里的失败，不是 HTTP 500
        body = resp.json()
        self.assertFalse(body["ok"])
        self.assertIn("session_id", str(body["error"]))

    async def test_an_unknown_rule_id_is_not_reported_as_empty(self) -> None:
        """查一个没存过的规则号：说「没有这一条」，而不是回一份空列表让页面以为「存过但读不出」。"""
        resp = await self.post("a", {"config": FULL_RULE, "session_id": "sess-one"})
        body = (await self.read("a", "rule_id=" + "f" * 32)).json()
        self.assertFalse(body["ok"])
        self.assertEqual(body["code"], "NOT_FOUND")
        # 存过的那一条按规则号能单独取回
        mine = (await self.read("a", "rule_id=" + resp.json()["data"]["rule_id"])).json()["data"]
        self.assertEqual(mine["count"], 1, mine)

    async def test_each_tenant_reads_only_its_own_rows(self) -> None:
        """归属由钥匙说了算：乙店拿甲店的会话号去查，一条也读不到。

        ``session_id`` 是页面上生成的短串，会撞；不把归属绑在查询上是「换一家看得见别人规则」。
        """
        await self.post("a", {"config": FULL_RULE, "session_id": "sess-shared"})
        other = (await self.read("b", "session_id=sess-shared")).json()["data"]
        self.assertEqual(other["count"], 0, other)
        own = (await self.read("a", "session_id=sess-shared")).json()["data"]
        self.assertEqual(own["count"], 1, own)
        self.assertEqual(own["rules"][0]["tenant_id"], self.a["tenant_id"], own)

    async def test_two_saves_are_two_rows_with_the_newest_first(self) -> None:
        """改过再存 = 新的一行，读侧第一条就是现在生效的那份（不做原地覆盖）。"""
        first = (await self.post("a", {"config": FULL_RULE, "session_id": "sess-twice"})).json()["data"]
        second = (await self.post("a", {"config": dict(FULL_RULE, focus_events=["宠物出现"]),
                                        "session_id": "sess-twice"})).json()["data"]
        self.assertNotEqual(first["rule_id"], second["rule_id"])
        rules = (await self.read("a", "session_id=sess-twice")).json()["data"]["rules"]
        self.assertEqual(len(rules), 2, rules)
        self.assertEqual(rules[0]["rule_id"], second["rule_id"], [r["rule_id"] for r in rules])


class BlankJudgeTest(unittest.TestCase):
    """三格全空那把尺子单独钉：它是接口上唯一挡住「存一条不响的规则」的那一刀。"""

    def test_all_three_empty_is_blank(self) -> None:
        self.assertTrue(alarm_rules.is_blank({}))
        self.assertTrue(alarm_rules.is_blank({"focus_events": [], "mute_events": []}))
        self.assertTrue(alarm_rules.is_blank(None))

    def test_any_one_of_the_three_makes_it_a_rule(self) -> None:
        for cfg in ({"focus_events": ["人员进入"]}, {"mute_events": ["树叶晃动"]},
                    {"mute_abstract": True},
                    {"focus_events": [{"label": "人员进入"}]}):
            self.assertFalse(alarm_rules.is_blank(cfg), cfg)


if __name__ == "__main__":
    unittest.main()
