# -*- coding: utf-8 -*-
"""大模型清单（common/models.py）单测：登记、能力声明、引用扫描、缓存。

跑法（和仓库里其它测试一样，从 ``app/`` 目录起）::

    cd app && ../.venv/Scripts/python.exe -m unittest tests.models_test

库全部落在临时 SQLite 上，不碰开发库：这一层最该钉住的两件事都是「写」——
往共享库里塞种子行、或者删掉一行正在被指着的登记，都不该由一次测试决定。

四块对着四种真会出的错写：

1. **能力声明不是装饰**：``enable_thinking`` 以前靠 ``startswith("qwen3")`` 猜，
   登记一个非 qwen 的模型就会出现「页面上开了思考、程序静默不发这个参数」。
   清单写成 on/off 之后必须真改调用，写 auto 或没登记必须退回今天的判断；
2. **清单是候选不是闸门**：停用/删行都不改已经在跑的档位，所以删之前要报得出
   「谁正在用」—— 四处（编排台覆盖、设置中心、.env、代码兜底）漏一处就是让人盲删；
3. **不自动写库**：第一次打开那一屏该看见「在用未登记」，而不是发现库里多了六行种子；
4. **名字规则只有一份**：``node_runtime`` 借的就是 ``models.NAME_RE``，抄第三份
   迟早出现「编排台收得下、清单收不下」同一个名字。
"""
import os
import sys
import tempfile
import time
import unittest
from unittest import mock
from unittest.async_case import IsolatedAsyncioTestCase

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from common import llm_client as ll  # noqa: E402
from common import models, node_runtime, settings, task_db  # noqa: E402
from common.task_db import FlowModelRow, FlowPromptOverrideRow  # noqa: E402


def _url(tmpdir: str, name: str) -> str:
    return "sqlite+aiosqlite:///" + os.path.join(tmpdir, name).replace("\\", "/")


class _DbCase(IsolatedAsyncioTestCase):
    """临时库 + 干净的清单缓存。缓存必须清：llm_client 那套测试也读它。"""

    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="models_")
        await task_db.init_db(_url(self.tmp, "m.db"))
        self._clear_cache()

    async def asyncTearDown(self) -> None:
        await task_db.dispose_db()
        self._clear_cache()

    @staticmethod
    def _clear_cache() -> None:
        models._cache.clear()
        models._loaded_at = 0.0


class NameRuleTest(unittest.TestCase):
    def test_accepts_the_shapes_the_gateway_uses(self):
        for name in ("qwen3.8-flash", "qwen-max", "qwen4-max", "QWEN3.6-TURBO",
                     "deepseek-v3", "vendor/model:1", " qwen-plus "):
            self.assertEqual(models.check_name(name), name.strip(), name)

    def test_rejects_empty_overlong_and_non_names(self):
        for bad in ("", "   ", None):
            with self.assertRaises(models.ModelError):
                models.check_name(bad)
        with self.assertRaises(models.ModelError):
            models.check_name("q" * (models.MAX_NAME_CHARS + 1))
        for bad in ("通义千问", "qwen max", "qwen-plus, qwen-max", "-qwen", "qwen\nplus"):
            with self.assertRaises(models.ModelError):
                models.check_name(bad)

    def test_the_rule_is_shared_not_copied(self):
        """编排台那一侧的校验和清单用的是同一个对象，不是同一条正则的两份写法。"""
        self.assertIs(node_runtime._MODEL_NAME_RE, models.NAME_RE)
        self.assertEqual(node_runtime.check_model_name("qwen3.8-flash"), "qwen3.8-flash")
        with self.assertRaises(ValueError):
            node_runtime.check_model_name("中文 模型")

    def test_the_settings_spec_pattern_says_the_same_thing(self):
        """设置中心那格走 SPEC 的 pattern（字符串写法），两边收得下的名字必须一致。"""
        for key in ("DASHSCOPE_MODEL", "DASHSCOPE_VL_MODEL", "TAG_LLM_MODEL"):
            for name in ("qwen3.8-flash", "qwen3.7-plus", "vendor/model:1"):
                self.assertEqual(settings.validate(key, name), name, f"{key} / {name}")
            for bad in ("通义千问", "qwen max"):
                with self.assertRaises(settings.SpecError):
                    settings.validate(key, bad)

    def test_every_model_name_key_uses_the_one_pattern(self):
        """所有「值是模型名」的键共用同一条规则对象，不是几份长得一样的字符串。"""
        for key in models.model_setting_keys():
            self.assertIs(settings.SPEC[key].get("pattern"),
                          settings.MODEL_NAME_PATTERN, key)

    def test_the_two_new_settings_are_hot_and_writable(self):
        """换视觉档、换模型钥匙都不该再重启一次服务。"""
        for key in ("DASHSCOPE_VL_MODEL", "DASHSCOPE_API_KEY"):
            self.assertTrue(settings.SPEC[key]["hot"], key)
            self.assertIn(key, settings.WRITABLE, key)
        self.assertEqual(settings.SPEC["DASHSCOPE_API_KEY"]["kind"], "secret")


class RegistryTest(_DbCase):
    async def test_create_then_read_back(self):
        row = await models.create("qwen3.8-flash", label="千问极速", purpose="text",
                                  thinking="off", note="便宜", created_by="admin")
        self.assertEqual(row["name"], "qwen3.8-flash")
        self.assertEqual(row["label"], "千问极速")
        self.assertEqual(row["thinking"], "off")
        self.assertEqual(row["status"], models.STATUS_ENABLED)
        self.assertIsNotNone(row["created_at"])
        self.assertIsNone(row["disabled_at"])
        self.assertEqual([r["name"] for r in await models.list_models()], ["qwen3.8-flash"])

    async def test_duplicate_name_is_refused_not_overwritten(self):
        await models.create("qwen-max", label="甲")
        with self.assertRaises(models.ModelError):
            await models.create("qwen-max", label="乙")
        self.assertEqual((await models.list_models())[0]["label"], "甲")

    async def test_update_keeps_untouched_fields_and_empty_string_clears(self):
        await models.create("qwen-max", label="甲", note="一期", thinking="on")
        out = await models.update("qwen-max", label="乙")
        self.assertEqual(out["label"], "乙")
        self.assertEqual(out["note"], "一期")        # 没传 = 不动
        self.assertEqual(out["thinking"], "on")
        self.assertEqual((await models.update("qwen-max", note=""))["note"], "")

    async def test_update_and_status_need_a_registered_row(self):
        for coro in (models.update("没这家", label="x"),
                     models.set_status("没这家", "enabled"),
                     models.remove("没这家")):
            with self.assertRaises(models.ModelError):
                await coro

    async def test_write_validation(self):
        with self.assertRaises(models.ModelError):
            await models.create("中文 模型")
        with self.assertRaises(models.ModelError):
            await models.create("ok-name", purpose="audio")     # 用途只有文本/视觉
        with self.assertRaises(models.ModelError):
            await models.create("ok-name", thinking="maybe")
        with self.assertRaises(models.ModelError):
            await models.create("ok-name", label="名" * (models.MAX_LABEL_CHARS + 1))
        with self.assertRaises(models.ModelError):
            await models.create("ok-name", note="注" * (models.MAX_NOTE_CHARS + 1))
        self.assertEqual(await models.list_models(), [])        # 拒了就不该留下半行
        await models.create("ok-name")
        with self.assertRaises(models.ModelError):
            await models.set_status("ok-name", "paused")

    async def test_disable_keeps_the_row_and_the_capability(self):
        await models.create("qwen3.8-flash", thinking="off")
        out = await models.set_status("qwen3.8-flash", models.STATUS_DISABLED)
        self.assertEqual(out["status"], "disabled")
        self.assertIsNotNone(out["disabled_at"])
        await models.load(force=True)
        # 停用只是挪出推荐位：能力声明照样给，判错能力才是真会改结果的那一件事
        self.assertIs(models.thinking_of("qwen3.8-flash"), False)
        back = await models.set_status("qwen3.8-flash", models.STATUS_ENABLED)
        self.assertIsNone(back["disabled_at"])

    async def test_remove_is_a_real_delete(self):
        """这一点和租户表刻意不同：老账单记的是模型名字面量，不靠这张表反查。"""
        await models.create("qwen-max")
        await models.remove("qwen-max")
        self.assertEqual(await models.list_models(), [])
        await models.load(force=True)
        self.assertIsNone(models.thinking_of("qwen-max"))
        with self.assertRaises(models.ModelError):
            await models.remove("qwen-max")


class ThinkingDeclarationTest(_DbCase):
    """清单真会改调用：这是它存在的主要理由，不是「下拉好看一点」。"""

    async def test_unregistered_names_keep_todays_prefix_judgement(self):
        await models.load(force=True)
        for name, want in (("qwen3.8-flash", True), ("qwen-max", False),
                           ("deepseek-v3", False), ("", False)):
            self.assertIsNone(models.thinking_of(name))
            self.assertIs(ll.accepts_thinking_switch(name), want, name)

    async def test_auto_means_the_registry_has_not_taken_a_position(self):
        await models.create("deepseek-v3", thinking="auto")
        await models.load(force=True)
        self.assertIsNone(models.thinking_of("deepseek-v3"))
        self.assertIs(ll.accepts_thinking_switch("deepseek-v3"), False)

    async def test_declared_on_reaches_a_model_the_prefix_would_have_skipped(self):
        await models.create("deepseek-v3", thinking="on")
        await models.load(force=True)
        self.assertIs(ll.accepts_thinking_switch("deepseek-v3"), True)

    async def test_declared_off_stops_the_switch_on_a_qwen3_name(self):
        await models.create("qwen3.8-flash", thinking="off")
        await models.load(force=True)
        self.assertIs(ll.accepts_thinking_switch("qwen3.8-flash"), False)

    async def test_the_payload_really_changes(self):
        """一路钉到发出去的 JSON：只改判断函数不改 payload 等于没修。"""
        await models.create("deepseek-v3", thinking="on")
        await models.load(force=True)
        sink = {}

        class _Resp:
            def raise_for_status(self):
                pass

            def json(self):
                return {"choices": [{"message": {"content": "{}"}}]}

        class _Client:
            def __init__(self, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def post(self, url, json=None, headers=None):
                sink.update(json)
                return _Resp()

        with mock.patch.object(ll.httpx, "AsyncClient", _Client), \
                mock.patch.object(ll, "get_api_key", return_value="k"):
            await ll.chat_completion("s", "u", model="deepseek-v3", enable_thinking=True)
        self.assertIs(sink["enable_thinking"], True)

        await models.update("deepseek-v3", thinking="off")
        await models.load(force=True)
        sink.clear()
        with mock.patch.object(ll.httpx, "AsyncClient", _Client), \
                mock.patch.object(ll, "get_api_key", return_value="k"):
            await ll.chat_completion("s", "u", model="deepseek-v3", enable_thinking=True)
        self.assertNotIn("enable_thinking", sink)

    async def test_label_of_is_empty_for_unknown_names(self):
        await models.create("qwen-max", label="千问上一代")
        await models.load(force=True)
        self.assertEqual(models.label_of("qwen-max"), "千问上一代")
        self.assertEqual(models.label_of("没这家"), "")
        self.assertEqual(models.label_of(None), "")


class CacheTest(_DbCase):
    async def test_ttl_holds_then_force_breaks_it(self):
        await models.load(force=True)
        self.assertEqual(models._cache, {})
        # 绕过写侧直接塞一行：写侧会重读缓存，那样测不出 TTL
        async with task_db.session() as s:
            s.add(FlowModelRow(name="qwen-max", purpose="text", thinking="on",
                               status="enabled"))
            await s.commit()
        models._loaded_at = time.monotonic()
        self.assertEqual(await models.load(), {})                 # TTL 内不查库
        self.assertIn("qwen-max", await models.load(force=True))  # force 查
        models._loaded_at = time.monotonic()
        self.assertEqual(models.thinking_of("qwen-max"), True)    # 同步读侧吃的就是这份缓存

    async def test_writes_refresh_the_sync_reader_in_this_process(self):
        await models.load(force=True)
        self.assertIsNone(models.thinking_of("qwen-max"))
        await models.create("qwen-max", thinking="on")
        self.assertIs(models.thinking_of("qwen-max"), True)       # 不必等下一次请求
        await models.remove("qwen-max")
        self.assertIsNone(models.thinking_of("qwen-max"))

    async def test_the_table_is_created_by_init_db(self):
        """新表靠 create_all 落地，不往共享开发库上试 DDL。"""
        from sqlalchemy import inspect

        def _tables(conn):
            return set(inspect(conn).get_table_names())

        async with task_db._engine.connect() as conn:
            names = await conn.run_sync(_tables)
        self.assertIn("flow_models", names)


class ReferencesTest(_DbCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        # 把清单里所有模型键的环境值和 DB 覆盖都摘掉（数量由 SPEC 现算），引用扫描才只看本用例摆的那几处
        self._keys = models.model_setting_keys()
        self._saved = {k: settings._vals.get(k) for k in self._keys}
        for k in self._keys:
            settings._vals.pop(k, None)
        clean = {k: v for k, v in os.environ.items() if k not in self._keys}
        self._env = mock.patch.dict(os.environ, clean, clear=True)
        self._env.start()

    async def asyncTearDown(self) -> None:
        self._env.stop()
        for k, v in self._saved.items():
            settings._vals.pop(k, None)
            if v is not None:
                settings._vals[k] = v
        await super().asyncTearDown()

    async def _override(self, flow: str, node: str, name: str) -> None:
        async with task_db.session() as s:
            s.add(FlowPromptOverrideRow(flow_type=flow, node=node, part="model", content=name))
            await s.commit()

    async def test_the_code_fallbacks_always_count_as_references(self):
        refs = await models.references_all()
        self.assertIn(ll.FALLBACK_MODEL, refs)
        self.assertIn(ll.FALLBACK_VL_MODEL, refs)
        self.assertEqual(refs[ll.FALLBACK_MODEL][0]["kind"], "code")

    async def test_all_four_layers_are_scanned(self):
        await self._override("tag_extract", "extract.*", "qwen3.8-flash")
        await self._override("text_qc", "screen", "qwen3.8-flash")
        settings._vals["DASHSCOPE_MODEL"] = "qwen3.7-plus"
        with mock.patch.dict(os.environ, {"TAG_LLM_MODEL": "qwen-max"}):
            refs = await models.references_all()
        kinds = {r["kind"] for r in refs["qwen3.8-flash"]}
        # 覆盖表那两层之外还有「代码兜底 · 视觉调用」：视觉那一档的兜底名现在就是它，
        # 所以删掉它的登记行，不带档位的视觉调用照样发这个名字。
        self.assertEqual(kinds, {"node", "code"})
        used = [r for r in refs["qwen3.8-flash"] if r["kind"] == "node"]
        self.assertEqual(len(used), 2)
        self.assertTrue(any("公共段" in r["where"] for r in used))
        self.assertEqual(refs["qwen3.7-plus"][0]["kind"], "settings")
        self.assertEqual(refs["qwen-max"][0]["kind"], "env")
        self.assertIn(".env", refs["qwen-max"][0]["where"])
        # 流程名说人话，不是甩一个 key
        self.assertTrue(any("标签提取" in r["where"] for r in refs["qwen3.8-flash"]))

    async def test_db_override_wins_over_env_for_the_same_key(self):
        settings._vals["DASHSCOPE_MODEL"] = "qwen3.7-plus"
        with mock.patch.dict(os.environ, {"DASHSCOPE_MODEL": "qwen-max"}):
            refs = await models.references_all()
        # env 那一层没生效就不算引用（qwen-max 仍在，但那是代码兜底那一处）
        self.assertEqual({r["kind"] for r in refs["qwen-max"]}, {"code"})
        self.assertEqual(refs["qwen3.7-plus"][0]["kind"], "settings")

    async def test_model_setting_keys_are_derived_from_the_spec(self):
        keys = models.model_setting_keys()
        for want in ("DASHSCOPE_MODEL", "DASHSCOPE_VL_MODEL", "PROMPT_PARSE_MODEL",
                     "TAG_LLM_MODEL", "ASR_MODEL", "ASR_PARAFORMER_MODEL",
                     # 三档对照表也在里面：宏视点了档、名字却被删掉登记行，
                     # 「谁正在用它」必须报得出来
                     "TIER_HIGH_MODEL", "TIER_MID_MODEL", "TIER_LOW_MODEL"):
            self.assertIn(want, keys)
        for nope in ("LLM_TIMEOUT_SECS", "DASHSCOPE_API_KEY", "TAG_LLM_THINKING"):
            self.assertNotIn(nope, keys)

    async def test_board_surfaces_in_use_names_without_writing_them(self):
        with mock.patch.dict(os.environ, {"DASHSCOPE_MODEL": "qwen3.7-plus"}):
            rows = await models.board()
            hit = next(r for r in rows if r["name"] == "qwen3.7-plus")
            self.assertFalse(hit["registered"])
            self.assertEqual(hit["purpose"], "")                  # 用途待确认，不替人猜
            self.assertEqual(hit["thinking"], "auto")
            self.assertIsNone(hit["created_at"])
            self.assertTrue(hit["refs"])
            self.assertEqual(await models.list_models(), [])      # 一行种子都没写

    async def test_board_merges_a_registered_row_with_its_refs(self):
        await models.create("qwen3.7-plus", label="千问 plus", purpose="text", thinking="on")
        with mock.patch.dict(os.environ, {"DASHSCOPE_MODEL": "qwen3.7-plus"}):
            rows = await models.board()
        hits = [r for r in rows if r["name"] == "qwen3.7-plus"]
        self.assertEqual(len(hits), 1)                            # 登记了就不再补一行未登记
        self.assertTrue(hits[0]["registered"])
        self.assertEqual(hits[0]["label"], "千问 plus")
        self.assertEqual(hits[0]["refs"][0]["kind"], "env")

    async def test_choices_carry_labels_and_sort_disabled_last(self):
        await models.create("a-disabled", thinking="off")
        await models.create("b-enabled", label="乙", thinking="on")
        await models.set_status("a-disabled", models.STATUS_DISABLED)
        with mock.patch.dict(os.environ, {"DASHSCOPE_MODEL": "z-inuse"}):
            items = await models.choices()
        by = {r["name"]: r for r in items}
        self.assertEqual(by["b-enabled"]["purpose_label"], "文本")
        self.assertEqual(by["b-enabled"]["thinking_label"], models.THINKING_LABEL["on"])
        self.assertEqual(by["z-inuse"]["purpose_label"], "待确认")
        self.assertFalse(by["z-inuse"]["registered"])
        names = [r["name"] for r in items]
        self.assertLess(names.index("b-enabled"), names.index("z-inuse"))
        self.assertLess(names.index("z-inuse"), names.index("a-disabled"))
        # 停用行不剔掉：某个档位正指着它时，剔掉会让那个框显示成空
        self.assertIn("a-disabled", by)
        self.assertNotIn("refs", by["b-enabled"])                 # 候选只要这几个字段


if __name__ == "__main__":
    unittest.main(verbosity=2)