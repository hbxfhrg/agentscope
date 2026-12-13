# -*- coding: utf-8 -*-
"""C 组（S0 盘点表 §C「兜底与转写」）10 条的处置账，落成机器判据。

口径出处：12-13 R1 职责表（`common/alarm_core.py` 文件头）—— 判「客户说了什么」读模型答案格，
代码只做值域/出处/长度/几何四类形状校验；允许的词表是**封闭值域**。
按 S5 §1 那条规矩，撤尺子时对应断言逐条判「撤/换/留」，不为通过而删。

成文清单在 `logs/S0-盘点表.md` §C（7 行 / 11 个函数名），本次认领的 10 条 = 去掉
`inferred_events`（无正则，纯「模型给的名单 ∩ 真标签」的出处核对，本就属 A 类形状校验）。

| 条 | 位置 | 分类 | 处置 | 依据 |
|---|---|---|---|---|
| 1 `alias_tr` | alarm_core.py | 时段链 | 保留，与 2 合并为一处扫描 | 表是甲方给的默认值表（封闭值域），段数/钟点一律从表出；命中判定原先两处各写一遍 |
| 2 `alias_windows_from_text` | alarm_core.py | 时段链 | 保留，与 1 共用 `_alias_hits` | 同上；12-10 探针那两处（覆盖已有两段、模型自编钟点）靠它钉住 |
| 3 `negated_window` | alarm_core.py | 时段链 | 保留 | 钟点形状（`_RANGE_RE`）+ 补集算术归代码；`time_excluded` 里中文尺子先判、外语才吃模型格 |
| 4 `negated_alias_fill` | alarm_core.py | 时段链 | 保留 | 方向读模型 `time_alias` 那一格，代码只做「原话里是否被排除」的形状核对 + `complement_tr` |
| 5 `days_from_text` | alarm_core.py | 时段链 | 保留，补 `legacy_fallback("days")` 记账 | 七天枚举是封闭值域；模型没答 `days` 时由尺子补位 —— 不记账就分不清「模型答上」与「悄悄退回词表」 |
| 6 `excluded_windows` | alarm_core.py | 时段链 | 保留（纯算术，不动） | 方向来自模型 `time_scope`，代码只取补集；有一段取不出就整条不猜 |
| 7 `guided_downgrade` | alarm_core.py | 非正则 | **移出 C 组**，本次不改代码 | 落草稿/说破层，没有中文正则尺子；越界处在 `misread_keys`（B 组那一笔账） |
| 8 `guided_parts` | alarm_core.py | 非正则 | **移出 C 组**，本次不改代码 | R3 已把 note 收成 `core.events_sentences` 一处，这里是出口组装 |
| 9 `risk_ways` | alarm_core.py | 非正则 | **移出 C 组**，本次不改代码 | 查 `RISK_WAY_LABELS` 表出出路，判定复用 `misread_keys`（随 B 组一起过） |
| 10 `misread_note` | alarm_core.py | 非正则 | **移出 C 组**，本次不改代码 | 句子装配（`ui_text` + `join_notes`），本身不判语义 |

名单外的死代码 `excluded_window`（单数）：除测线外零调用，已删，对应断言换到现役的
`excluded_windows` 上（见 `alarm_lang_test.ModelSignalTest`）。
`misread_keys`（B 组）另开一笔账，本文件不覆盖它。

跑法（项目根）：
    cd app/tests && python -m unittest legacy_regex_test
"""
import inspect
import os
import sys
import unittest

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from common import alarm_core as core  # noqa: E402


class AliasScanIsOnePlaceTest(unittest.TestCase):
    """条 1 + 条 2：两个入口必须真的共用同一处扫描，否则合并只是改了个名字。"""

    def test_both_entries_call_the_shared_scan(self) -> None:
        for fn in (core.alias_tr, core.alias_windows_from_text):
            self.assertIn("_alias_hits", fn.__code__.co_names,
                          "%s 没有走那处共用的扫描" % fn.__name__)

    def test_the_two_agree_on_the_same_sentence(self) -> None:
        """同一句里，单段那一份取到的就是多段那一份的第一段（判据不能两处漂）。"""
        for text in ("晚上有人进院子就提醒我", "白天所有事件都通知", "打烊后有人靠近收银台提醒"):
            tr, word, _note = core.alias_tr(text)
            pairs = core.alias_windows_from_text(text)
            self.assertEqual(word, pairs[0][0], text)
            self.assertEqual(tr, pairs[0][1], text)

    def test_alias_tr_shape_unchanged(self) -> None:
        # 有钟点整条让路（客户的说法优先）
        self.assertIsNone(core.alias_tr("晚上10点后有人进院子就提醒")[0])
        self.assertIsNone(core.alias_tr("19:30以后有人进院子就提醒")[0])
        # 代称被否定跟着：不填也不给词
        self.assertEqual(core.alias_tr("白天不用管，其他时间都要报"), (None, "", ""))
        # 非 range 那种只回词与备注（time_range 装不下周期）
        tr, word, _ = core.alias_tr("周末有人靠近店铺告诉我")
        self.assertIsNone(tr)
        self.assertEqual(word, "周末")
        # 没提到代称
        self.assertEqual(core.alias_tr("有人进店就提醒我"), (None, "", ""))

    def test_alias_windows_shape_unchanged(self) -> None:
        # 段序跟着**表序**（不是句中字序），两条都在：合并前后同一份表序
        got = core.alias_windows_from_text("白天所有事件都通知，晚上只通知有人靠近收银台")
        self.assertEqual({"白天", "晚上"}, {w for w, _t in got})
        self.assertEqual(2, len(got))
        self.assertEqual([], core.alias_windows_from_text("晚上10点到早上8点有人出现提醒我"))
        # 「白天不用管」里白天是被排除那段：不许填它
        self.assertEqual([], [w for w, _t in
                              core.alias_windows_from_text("白天不用管，其他时间都要报")])
        # 互相包含的两个代称只算一段
        self.assertEqual([w for w, _t in core.alias_windows_from_text("晚上有人出现提醒我，夜里也别漏")],
                         ["晚上"])

    def test_room_cap_still_limits_segments(self) -> None:
        """段数上限那格仍是调用方给的：room=1 时只留第一段。"""
        got = core.alias_windows_from_text("白天和晚上和夜里都提醒我", room=1)
        self.assertEqual(1, len(got))


class DaysFallbackIsCountedTest(unittest.TestCase):
    """条 5：模型没答 `days` 时中文尺子补位，补了几次要看得见（口径同 `asks_count`）。"""

    def setUp(self) -> None:
        core.LEGACY_FALLBACKS.clear()
        self.addCleanup(core.LEGACY_FALLBACKS.clear)

    def test_fallback_fires_and_is_counted(self) -> None:
        got = core.reconcile_days({}, "周六周日有人进店提醒我")
        self.assertEqual(["周六", "周日"], got["days"])
        self.assertEqual(1, core.LEGACY_FALLBACKS.get("days"))

    def test_model_answer_is_not_overridden_nor_counted(self) -> None:
        got = core.reconcile_days({"days": ["周三"]}, "周六周日有人进店提醒我")
        self.assertEqual(["周三"], got["days"])
        self.assertIsNone(core.LEGACY_FALLBACKS.get("days"), "模型答了这一格就不算兜底")

    def test_sentence_without_days_falls_through_uncounted(self) -> None:
        """尺子量不到东西时既不写这一格、也不记账 —— 否则读数永远是正数。"""
        got = core.reconcile_days({}, "有人进店就提醒我")
        self.assertEqual([], got.get("days", []))
        self.assertIsNone(core.LEGACY_FALLBACKS.get("days"))


class DeadCodeRemovedTest(unittest.TestCase):
    """名单外的单数那份已摘掉，现役那份仍在（断言换过、判据没少，见 alarm_lang_test）。"""

    def test_singular_excluded_window_is_gone(self) -> None:
        self.assertFalse(hasattr(core, "excluded_window"),
                         "名单外的死代码又回来了：方向翻面只有 excluded_windows 一份出口")

    def test_plural_excluded_windows_is_still_there(self) -> None:
        self.assertTrue(callable(getattr(core, "excluded_windows", None)))
        comps, word = core.excluded_windows(core.signals({"time_scope": "exclude"}),
                                             [{"start": "09:00", "end": "18:00"}])
        self.assertEqual([{"start": "18:00", "end": "09:00"}], comps)
        self.assertEqual("09:00~18:00", word)

    def test_no_source_left_calling_the_dead_one(self) -> None:
        """源码里不许再出现那个调用点（测线里提名字说明删过，不算调用）。"""
        hits = []
        for root, dirs, files in os.walk(_APP_ROOT):
            dirs[:] = [d for d in dirs if d not in ("__pycache__", "tests")]
            for name in files:
                if not name.endswith(".py"):
                    continue
                path = os.path.join(root, name)
                with open(path, encoding="utf-8") as f:
                    for i, line in enumerate(f, 1):
                        if "excluded_window(" in line.replace("excluded_windows(", ""):
                            hits.append("%s:%d" % (os.path.relpath(path, _APP_ROOT), i))
        self.assertEqual([], hits)


class GroupCLedgerStaysWithinScopeTest(unittest.TestCase):
    """四条「移出 C 组」的尺子本轮没被改动（它们的越界处在 `misread_keys`，另开一笔账）。"""

    MOVED_OUT = ("guided_downgrade", "guided_parts", "risk_ways", "misread_note")

    def test_the_four_entries_still_exist(self) -> None:
        for name in self.MOVED_OUT:
            self.assertTrue(callable(getattr(core, name, None)), name)

    def test_the_time_chain_kept_its_shape(self) -> None:
        """时段链那六条的公开签名不变：调用点形状与先后照旧。"""
        kept = ("alias_tr", "alias_windows_from_text", "negated_window",
                "negated_alias_fill", "days_from_text", "excluded_windows")
        for name in kept:
            self.assertTrue(callable(getattr(core, name, None)), name)
        self.assertEqual(1, len(inspect.signature(core.alias_tr).parameters))
        self.assertEqual(2, len(inspect.signature(core.alias_windows_from_text).parameters))
        self.assertEqual(2, len(inspect.signature(core.negated_alias_fill).parameters))
        self.assertEqual(2, len(inspect.signature(core.excluded_windows).parameters))


if __name__ == "__main__":
    unittest.main(verbosity=2)
