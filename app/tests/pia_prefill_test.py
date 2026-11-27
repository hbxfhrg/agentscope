# -*- coding: utf-8 -*-
"""能力②（flows/pia_prefill）的流程级测试。

跑法::

    cd app && ../.venv/Scripts/python.exe -m unittest tests.pia_prefill_test

和 ``pia_necessity_test`` 同一套打法：知识底座落在临时 SQLite、行由测试自己写进去（不跑
示例种子），模型一律打桩 —— 这一层要判的是「闸门拦住了什么、每组各管各的、对外那几格是
不是契约」，跟随机性和钱都没关系。

六块对着六件真会出的错写：

1. **收单面**：一份附件都没传 = 事故，当场红；传了两份有一份取不到 = 常态，那一份写明
   原因、另一份照读；``path`` 指向 ``uploads/`` 外面 = 按安全收口拒读，不是「读到了空的」；
2. **要素闸门**：抽回来的值只有出处逐字对上**本次实际送出去**的那份正文才进 ``elements``，
   抄岔的那条照样进 ``basis`` 并写明为什么；值里的假名占位符回填成明文；
3. **逐问闸门**：漏答、自造编号、出处不成立、结论不是「是/否/不适用」、光有结论没理由 ——
   五种形态各回一句原因，都不许静默变成「这一格空着」；
4. **失败隔离**：一组没判成只废那一组，别组的预填照给；失败那一趟的 token 照样记账；
5. **遮罩与送出形状**：明文手机号不出现在任何一次调用里；材料在前、问题在后（公共前缀）；
   正文被截时校验范围跟着缩，模型引用没送出去的那一段就是「编号越界」而不是「出处成立」；
6. **契约字段**：对外那十格由 ``FLOW_META["output"]["fields"]`` 声明，材料原文、每组
   成败、token 账、假名化的记账留在步骤表里 —— 尤其 ``cite.snippets``：那是每处最多
   120 字的材料原文，回填明文之后发回 OA 等于把带姓名的材料再传一遍。
"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock
from unittest.async_case import IsolatedAsyncioTestCase

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from common.pia import knowledge as pk            # noqa: E402
from common.pia import material as pimat          # noqa: E402
from common.pia import pipeline as pipe           # noqa: E402
from common import task_db                        # noqa: E402
from flows.engine import FlowFailure, MockStore   # noqa: E402
from flows.pia_prefill import FLOW_META, build_flow   # noqa: E402
from flows.pia_prefill import steps as st         # noqa: E402

#: 一份五行、每行一句话的材料。行数与编号一一对应（``plain`` 解析按行切段），
#: 所以「引第几行」在测试里是能数出来的。
TEXT = "\n".join([
    "活动名称：员工人脸识别登录上线，2026 年 3 月 1 日起试点。",
    "试点部门共有 120 名员工参与，覆盖人事、财务两个部门。",
    "供应商为某某人脸识别服务有限公司，负责设备部署与运维。",
    "处理环节包括人脸信息采集、存储与比对，数据保存在本地机房。",
    "项目负责人张三，联系电话 13800001111，工号 A001。",
])

PHONE = "13800001111"
TOKEN = "[[手机号#1]]"

USAGE = {"prompt": 1000, "completion": 20, "total": 1020, "calls": 1, "model": "qwen-test"}

#: 三条要素：两条出处成立、一条是模型编的（材料里没有那句话）。
ELEMENTS = [
    {"name": "参与人数", "value": "120 名员工",
     "cite": {"no": 2, "quote": "共有 120 名员工参与"}},
    {"name": "数据处理环节", "value": "采集、存储与比对",
     "cite": {"no": 4, "quote": "人脸信息采集、存储与比对"}},
    {"name": "活动地点", "value": "三楼会议室",
     "cite": {"no": 1, "quote": "会议室在三楼东侧登记处"}},
]

#: 五问里模型只回四问（D2-3 漏答），其中一条编号是自造的（D9-9）、一条结论填不进表单
#: （D2-2「基本满足」）、一条光有结论（D2-1 没理由）。
ANSWERS = [
    {"qno": "D1-1", "satisfy": "是", "reason": "材料写了试点覆盖两个部门",
     "cite": {"no": 2, "quote": "覆盖人事、财务两个部门"}},
    {"qno": "D1-2", "satisfy": "否", "reason": "材料里只写了采集与比对",
     "cite": {"no": 4, "quote": "人脸信息采集、存储与比对"}},
    {"qno": "D2-1", "satisfy": "是", "reason": "",
     "cite": {"no": 3, "quote": "负责设备部署与运维"}},
    {"qno": "D2-2", "satisfy": "基本满足", "reason": "材料提到了供应商",
     "cite": {"no": 3, "quote": "负责设备部署与运维"}},
    {"qno": "D9-9", "satisfy": "是", "reason": "模型自己加的一问",
     "cite": {"no": 1, "quote": "员工人脸识别登录上线"}},
]

#: 五问全判成、出处全对上的那一份。凡是断言「链路本身跑成了」的用例都得用它 ——
#: 拿上面那份带四种降级的桩去判「不该转人工」，红的是桩不是实现。
CLEAN_ANSWERS = [
    {"qno": "D1-1", "satisfy": "是", "reason": "试点覆盖两个部门",
     "cite": {"no": 2, "quote": "覆盖人事、财务两个部门"}},
    {"qno": "D1-2", "satisfy": "否", "reason": "只写了采集与比对",
     "cite": {"no": 4, "quote": "人脸信息采集、存储与比对"}},
    {"qno": "D2-1", "satisfy": "是", "reason": "供应商负责运维",
     "cite": {"no": 3, "quote": "负责设备部署与运维"}},
    {"qno": "D2-2", "satisfy": "不适用", "reason": "数据不出本地机房",
     "cite": {"no": 4, "quote": "数据保存在本地机房"}},
    {"qno": "D2-3", "satisfy": "否", "reason": "材料没提跨境传输",
     "cite": {"no": 4, "quote": "数据保存在本地机房"}},
]


def _item(text: str = TEXT, name: str = "方案.txt") -> dict:
    """一条「内容就在提交体里」的附件引用（最省事的那种，不落 uploads）。"""
    return {"filename": name, "payload": text.encode("utf-8")}


class _FlowCase(IsolatedAsyncioTestCase):
    """两条主题组：G1 两问、G2 三问 —— 扇出正好两段，够演「一组炸了别组照跑」。"""

    QUESTIONS = (("D1-1", "G1", "主题组一", 1), ("D1-2", "G1", "主题组一", 2),
                 ("D2-1", "G2", "主题组二", 1), ("D2-2", "G2", "主题组二", 2),
                 ("D2-3", "G2", "主题组二", 3))

    async def asyncSetUp(self) -> None:
        self.patches: list[mock._patch] = []
        # sqlite 的文件句柄在 Windows 上要等 dispose 之后才放开，清理失败不算用例失败
        self.tmp = tempfile.TemporaryDirectory(prefix="pia_prefill_",
                                               ignore_cleanup_errors=True)
        self.tmp_path = self.tmp.name
        self._calls: dict | None = None
        await task_db.init_db("sqlite+aiosqlite:///"
                              + os.path.join(self.tmp_path, "flow.db").replace("\\", "/"))
        # 附件的落点也挪进临时目录：app/uploads 是运行时目录，测试不该往里写文件
        self._patch(pimat, "UPLOAD_DIR", pimat.Path(self.tmp_path) / "uploads")
        pk._cache.clear()
        pk._loaded_at = 0.0
        await self._put("scenario", {"code": "1", "label": "场景 1", "kind": "fixed",
                                     "enabled": 1, "demo": 0,
                                     "tree": {"all": [{"f": "meta.scenario", "op": "eq",
                                                       "v": "1", "why": "走的是场景 1"}]}})
        # 一条生效的 hard 规则：纯粹为了让 notice 只说真话（预填写本身不吃规则，那是
        # 能力③的活）。少了它，每个用例的 notice 都多带一句「一条审查规则都没有」。
        await self._put("rule", {"rid": "DR-1", "label": "名单人数超线", "kind": "hard",
                                 "check": {"f": "doc.roster_count", "op": "gt", "v": 100,
                                           "why": "名单超过 100 人"}, "demo": 0})
        for qno, gk, gl, seq in self.QUESTIONS:
            await self._put("question", {"qno": qno, "group_key": gk, "group_label": gl,
                                         "seq": seq, "text": f"{qno} 的问题原文", "demo": 0})

    async def asyncTearDown(self) -> None:
        # 反着停：同一属性打两次桩时，正着停会把最外层那份桩留在模块上（teardown 形同没做）。
        for p in reversed(self.patches):
            p.stop()
        await task_db.dispose_db()
        pk._cache.clear()
        pk._loaded_at = 0.0
        self.tmp.cleanup()

    async def _put(self, kind: str, payload: dict) -> None:
        spec = pk.spec_of(kind)
        row = await pk.put(kind, payload, updated_by="测试", refresh=False)
        if spec["versioned"]:
            await pk.promote(kind, str(payload[spec["pk"]]), int(row["version"]),
                             updated_by="测试", refresh=False)
        await pk.load(force=True)

    def _stub(self, *, elements: list | None = ELEMENTS,
              answers: list | None = ANSWERS, fail_on: str = "",
              error: str = "调用失败: 网关超时（等了 120 秒）") -> dict:
        """把 ``model_json`` 换成按提示词分派的桩，并记下送出去的每一段正文。

        分派键就是那两段 system 提示词本身：这一条流程只有两种调用，第三种一出现就是
        有人新加了打模型的步骤而忘了登记 —— 让它在测试里当场炸，比悄悄回一份空结果好。
        """
        seen: dict = {"calls": []}

        async def fake(system, user, **kw):
            seen["calls"].append({"system": system, "user": user, "kw": kw})
            if system == pipe.EXTRACT_SYSTEM:
                return {"ok": True, "data": {"elements": list(elements or [])},
                        "error": "", "usage": dict(USAGE)}
            if system == st.ANSWER_SYSTEM:
                if fail_on and fail_on in user:
                    return {"ok": False, "data": None, "error": error, "usage": dict(USAGE)}
                return {"ok": True, "data": {"answers": list(answers or [])},
                        "error": "", "usage": dict(USAGE)}
            raise AssertionError("出现了第三种提示词，桩没登记")

        self._calls = seen
        self._patch(st, "model_json", fake)
        return seen

    def _patch(self, target, name: str, value) -> None:
        p = mock.patch.object(target, name, value)
        p.start()
        self.patches.append(p)

    async def _run(self, **form) -> dict:
        return await build_flow().run(dict(form), MockStore(), "task-1")

    async def _run_ok(self, **form) -> tuple[dict, dict]:
        """正常那一趟：附件给一份可读的，桩没打过就顺手打，回（上下文, 对外那十格）。

        已经自己 ``_stub(fail_on=…)`` 过的用例不在这里重复打桩 —— 重复一次会把带故障的
        那份桩换成正常那份，于是「一组失败」的用例跑出来全是绿的假象。
        """
        if self._calls is None:
            self._stub()
        form.setdefault("form_id", "OA-2026-0001")
        form.setdefault("scenario", "1")
        form.setdefault("activity_type", "新增人脸登录")
        form.setdefault("attachments", [_item()])
        ctx = await self._run(**form)
        out = ctx["assemble_form"]
        return ctx, {k: out[k] for k in FLOW_META["output"]["fields"]}

    def _users(self, system: str) -> list[str]:
        return [c["user"] for c in self._calls["calls"] if c["system"] == system]

    @staticmethod
    def _card(out: dict, qno: str) -> dict:
        return next(c for c in out["questions"] if c["qno"] == qno)


class IntakeTest(_FlowCase):
    """收单面：一份都没传是事故，传两份坏一份是常态。"""

    async def test_no_attachment_fails_at_the_gate(self) -> None:
        """没附件当场红，不让它流下去变成「五问全部需人工」。"""
        self._stub()
        with self.assertRaises(FlowFailure) as got:
            await self._run(form_id="OA-1", scenario="1", activity_type="新增人脸登录")
        self.assertIn("步骤[read_material]", str(got.exception))
        self.assertIn("预填写需要看到材料原文", str(got.exception))
        self.assertIn("file_id", str(got.exception))
        self.assertEqual(self._calls["calls"], [], "红之前一次模型都不该打")

    async def test_one_unreadable_attachment_does_not_sink_the_form(self) -> None:
        """一份取不到不废整单：另一份照读，坏那一份的名字和原因写进 missing。"""
        broken = {"filename": "名单.xlsx", "file_id": "0" * 32}   # uploads 里没这个件
        ctx, out = await self._run_ok(attachments=[_item(), broken])
        counts = ctx["read_material"]["counts"]
        self.assertEqual((counts["asked"], counts["resolved"], counts["missing"]),
                         (2, 1, 1))
        self.assertEqual(out["summary"]["questions"], 5, "该问的五问一条没少")
        self.assertIn("uploads/ 里找不到", " ".join(ctx["read_material"]["missing"]))
        self.assertIn("这些附件没读到内容", out["escalate_reason"])

    async def test_path_outside_uploads_is_refused_not_read(self) -> None:
        """``path`` 指向 uploads/ 外面 = 拒读。这一条读成功就是任意文件洞。"""
        outside = pimat.Path(self.tmp_path) / "secret.txt"
        outside.write_bytes(TEXT.encode("utf-8"))
        self._stub()
        with self.assertRaises(FlowFailure) as got:
            await self._run(form_id="OA-2", attachments=[{"filename": "越界.txt",
                                                          "path": str(outside)}])
        self.assertIn("uploads/", str(got.exception))
        self.assertNotIn("活动名称", str(got.exception), "拒读不许把文件内容打回给调用方")

    async def test_path_inside_uploads_is_read(self) -> None:
        """收口只拦外面：同机部署时 OA 直接落盘到 uploads/，那一条路要能走。"""
        uploads = pimat.Path(self.tmp_path) / "uploads"
        uploads.mkdir(parents=True)
        inside = uploads / "方案.txt"
        inside.write_bytes(TEXT.encode("utf-8"))
        ctx, out = await self._run_ok(attachments=[{"path": str(inside)}])
        self.assertEqual(ctx["read_material"]["items"][0]["via"], "path")
        self.assertEqual(out["summary"]["questions"], 5)

    async def test_bare_filename_is_reported_as_no_content(self) -> None:
        """只给文件名（挡板期的常态）：整单没内容才红，但原因要说清「没给内容」。"""
        self._stub()
        with self.assertRaises(FlowFailure) as got:
            await self._run(form_id="OA-3", attachments=["名单.xlsx"])
        self.assertIn("只给了文件名，没给内容", str(got.exception))

    async def test_fact_card_carries_names_not_reference_reprs(self) -> None:
        """事实卡片的 ``attachments`` 是文件名列表。

        业务写的条件长这样「附件里有没有同意书」（``op=contains``），把整条引用塞进去会
        变成 ``{'filename': '同意书.docx', ...}`` 那种 repr：侥幸还能比中，页面读起来像坏了。
        """
        ctx, _ = await self._run_ok(attachments=[_item(), {"filename": "同意书.docx",
                                                           "payload": "同意书正文".encode()}])
        self.assertEqual(ctx["read_material"]["facts"]["attachments"],
                         ["方案.txt", "同意书.docx"])

    async def test_top_level_file_id_counts_as_an_attachment(self) -> None:
        """平台上传口那个 ``file_id`` 也是一条引用：不用调用方再拼一遍 attachments。"""
        uploads = pimat.Path(self.tmp_path) / "uploads"
        uploads.mkdir(parents=True)
        fid = "a" * 32
        (uploads / f"{fid}.txt").write_bytes(TEXT.encode("utf-8"))
        ctx, out = await self._run_ok(attachments=[], file_id=fid)
        self.assertEqual(out["summary"]["questions"], 5)
        self.assertEqual(ctx["read_material"]["items"][0]["via"], "file_id")
        self.assertEqual(ctx["read_material"]["facts"]["attachments"], [f"{fid}.txt"],
                         "给人看的那一格是真文件名，不是 32 位串")

    async def test_step_row_does_not_carry_the_material_bytes(self) -> None:
        """步骤行的每条引用只有名字/成败/字节数。

        原文已经进 ``doc``，引用再带一份 payload 等于同一份材料在库里存两遍 —— 13MB
        那种单子会把保留窗口直接撑爆。
        """
        ctx, _ = await self._run_ok()
        row = ctx["read_material"]["items"][0]
        self.assertEqual(sorted(row), ["bytes", "name", "ok", "via", "why"])
        self.assertEqual(row["bytes"], len(TEXT.encode("utf-8")))
        self.assertNotIn("payload", json.dumps(ctx["read_material"], ensure_ascii=False))


class ElementGateTest(_FlowCase):
    """要素那一道闸：出处成立才有值，抄岔的那条也要看得见。"""

    async def test_only_verified_values_reach_the_form(self) -> None:
        _, out = await self._run_ok()
        self.assertEqual(out["elements"], {"参与人数": "120 名员工",
                                           "数据处理环节": "采集、存储与比对"})
        self.assertNotIn("活动地点", out["elements"], "编出来的那句不能进表单")

    async def test_dropped_element_still_shows_its_reason(self) -> None:
        """没通过核验的要素照样进依据，并写明是哪一种没通过。"""
        _, out = await self._run_ok()
        line = [b for b in out["basis"] if b.startswith("要素｜活动地点")][0]
        self.assertIn("出处不成立", line)
        self.assertIn(pipe.HOW_NOT_FOUND, line)
        self.assertNotIn("出处 方案.txt · 第 1 行", line, "没核验过的位置不许印出来")

    async def test_model_side_failure_does_not_stop_the_questions(self) -> None:
        """抽取整次失败不拦流程：那七格空着由人填，五问照样问。"""
        async def failing(system, user, **kw):
            if system == pipe.EXTRACT_SYSTEM:
                return {"ok": False, "data": None, "error": "没配 DASHSCOPE_API_KEY",
                        "usage": {}}
            return {"ok": True, "data": {"answers": list(ANSWERS)}, "error": "",
                    "usage": dict(USAGE)}

        self._stub()
        self._patch(st, "model_json", failing)
        ctx, out = await self._run_ok()
        self.assertEqual(out["elements"], {})
        self.assertEqual(out["summary"]["questions"], 5)
        self.assertIn("没配 DASHSCOPE_API_KEY", ctx["assemble_form"]["element_error"])

    async def test_placeholder_in_the_value_is_restored_to_plaintext(self) -> None:
        """值里的占位符回填明文：表单上要看到的是那个号码，不是 ``[[手机号#1]]``。

        两头都断言：入模那一次只见假名，交出去那一份是明文。少了前一半，「回填」这条路上
        哪天有人把遮罩也一起去掉，测试不会响。
        """
        elements = [{"name": "第三方与供应商", "value": f"联系电话 {TOKEN}",
                     "cite": {"no": 5, "quote": "项目负责人张三"}}]
        self._stub(elements=elements)
        ctx, out = await self._run_ok()
        self.assertEqual(out["elements"], {"第三方与供应商": f"联系电话 {PHONE}"})
        extract_call = self._users(pipe.EXTRACT_SYSTEM)[0]
        self.assertIn(TOKEN, extract_call)
        self.assertNotIn(PHONE, extract_call)
        # 只 dumps 步骤行：ctx 本身就是提交体，attachments 里那份 payload 是 bytes，
        # 整份序列化会先炸在类型上，判不到假名这一件事。
        rows = {s["name"]: ctx[s["name"]] for s in build_flow().steps_info()
                if s["name"] in ctx}
        self.assertNotIn(TOKEN, json.dumps(rows, ensure_ascii=False),
                         "假名不许留在步骤行里：它和明文那张表是同一件事的两半")

    async def test_naked_person_name_is_admitted_not_masked(self) -> None:
        """裸出现的姓名遮不住（本机没有中文人名标注器），这条把限度钉在测试里。

        ``项目负责人张三`` 没有「：」这类标签分隔，而 :mod:`common.pia.pii` 按标签认姓名，
        所以它照原文进模型。承认它，比拿同一套正则自扫一遍装作「全遮住了」诚实。
        """
        await self._run_ok()
        self.assertIn("项目负责人张三", self._users(pipe.EXTRACT_SYSTEM)[0])


class QuestionGateTest(_FlowCase):
    """逐问那一道闸：五种降级各回一句原因。"""

    async def test_verified_answer_is_submittable(self) -> None:
        _, out = await self._run_ok()
        card = self._card(out, "D1-1")
        self.assertEqual(card["status"], pipe.ITEM_PREFILL)
        self.assertEqual(card["satisfy"], "是")
        self.assertEqual(card["confidence"], "高", "话和位置同时对上才是最强那一档")
        self.assertEqual(card["cite"]["loc"], "方案.txt · 第 2 行")
        self.assertEqual(card["cite"]["no"], 2)
        self.assertIn("D1-1｜是｜可提交｜置信度高｜出处 方案.txt · 第 2 行", out["basis"])

    async def test_unanswered_question_is_manual_not_blank(self) -> None:
        """漏答的那一问要写明「模型没有回答」，不许只留一个空格。"""
        _, out = await self._run_ok()
        card = self._card(out, "D2-3")
        self.assertEqual(card["status"], pipe.ITEM_MANUAL)
        self.assertEqual(card["why"], "这一问模型没有回答")
        self.assertEqual(card["confidence"], "低")
        self.assertIn("D2-3", out["summary"]["manual_qnos"])

    async def test_invented_qno_is_dropped(self) -> None:
        """模型自造的那一问不进清单：问答对不上号比少答一问更难查。"""
        _, out = await self._run_ok()
        self.assertEqual([c["qno"] for c in out["questions"]],
                         ["D1-1", "D1-2", "D2-1", "D2-2", "D2-3"])
        self.assertEqual(out["summary"]["questions"], 5)

    async def test_fabricated_quote_leaves_no_position(self) -> None:
        """出处不成立时 ``loc`` 空着、模型声称的位置放在 ``claimed_loc``。"""
        answers = [{"qno": "D1-1", "satisfy": "是", "reason": "凭感觉",
                    "cite": {"no": 3, "quote": "这句材料里从来没写过的一段话"}}]
        self._stub(answers=answers)
        _, out = await self._run_ok()
        card = self._card(out, "D1-1")
        self.assertEqual(card["status"], pipe.ITEM_MANUAL)
        self.assertEqual(card["cite"]["loc"], "")
        self.assertEqual(card["cite"]["claimed_loc"], "方案.txt · 第 3 行")
        self.assertIn(pipe.HOW_NOT_FOUND, card["why"])

    async def test_satisfy_outside_three_values_cannot_be_written(self) -> None:
        """「基本满足」归不进那三个说法：话可能是真的，但填不进表单。"""
        _, out = await self._run_ok()
        card = self._card(out, "D2-2")
        self.assertEqual(card["cite_status"], pipe.CITE_OK, "出处是真的")
        self.assertEqual(card["status"], pipe.ITEM_MANUAL)
        self.assertIn("填不进表单", card["why"])

    async def test_conclusion_without_reason_is_manual(self) -> None:
        """光有结论没有理由的预填没人敢直接用。"""
        _, out = await self._run_ok()
        card = self._card(out, "D2-1")
        self.assertEqual(card["cite_status"], pipe.CITE_OK)
        self.assertIn("没有理由阐述", card["why"])

    async def test_quote_without_number_still_counts_and_loc_comes_back(self) -> None:
        """只给引文不给编号：成立，位置由程序按引文查回来（置信度只给「中」）。"""
        answers = [{"qno": "D1-1", "satisfy": "是", "reason": "材料写了试点范围",
                    "cite": {"quote": "覆盖人事、财务两个部门"}}]
        self._stub(answers=answers)
        _, out = await self._run_ok()
        card = self._card(out, "D1-1")
        self.assertEqual(card["cite"]["how"], pipe.HOW_FOUND)
        self.assertEqual(card["cite"]["loc"], "方案.txt · 第 2 行")
        self.assertEqual(card["confidence"], "中")


class GroupIsolationTest(_FlowCase):
    """扇出：一组没判成只废那一组。"""

    async def test_failed_group_does_not_take_the_other_down(self) -> None:
        self._stub(fail_on="主题组二")
        ctx, out = await self._run_ok()
        self.assertEqual(self._card(out, "D1-1")["status"], pipe.ITEM_PREFILL,
                         "G1 的答案不能因为 G2 挂了就没落")
        self.assertEqual(self._card(out, "D2-1")["status"], pipe.ITEM_MANUAL)
        self.assertIn("这一组没判成", self._card(out, "D2-1")["why"])
        groups = {g["name"]: g for g in ctx["assemble_form"]["groups"]}
        self.assertTrue(groups["主题组一"]["ok"])
        self.assertFalse(groups["主题组二"]["ok"])
        self.assertIn("网关超时", out["escalate_reason"])

    async def test_paid_call_is_billed_even_when_the_group_fails(self) -> None:
        """失败那一趟的 token 也进账：否则灰度期的成本账比实际便宜。"""
        self._stub(fail_on="主题组二")
        ctx, _ = await self._run_ok()
        usage = ctx["assemble_form"]["llm"]["usage"]
        self.assertEqual(usage["calls"], 2, "两趟都花了钱")
        self.assertEqual(usage["prompt"], 2000)

    async def test_fan_out_units_come_from_the_data_not_from_code(self) -> None:
        """扇出形状由问题项现算：加一问就多一段，不用改代码也不用重启。"""
        await self._put("question", {"qno": "D3-1", "group_key": "G3",
                                     "group_label": "主题组三", "seq": 1,
                                     "text": "D3-1 的问题原文", "demo": 0})
        ctx, out = await self._run_ok()
        self.assertEqual(ctx["plan_questions"]["counts"],
                         {"groups": 3, "questions": 6, "themes": 3})
        self.assertEqual(out["summary"]["questions"], 6)
        self.assertEqual(len(self._users(st.ANSWER_SYSTEM)), 3, "三组就是三次调用")
        self.assertEqual(sorted(ctx["assemble_form"]["knowledge"]["versions"]),
                         ["D1-1", "D1-2", "D2-1", "D2-2", "D2-3", "D3-1"])

    async def test_scenario_filter_narrows_the_questions(self) -> None:
        """带场景的问题项只在那个场景下问；不传场景就是全部生效问题项。"""
        await self._put("question", {"qno": "D9-1", "group_key": "G9",
                                     "group_label": "绑场景 6", "seq": 1,
                                     "text": "只有场景 6 才问", "demo": 0,
                                     "scenarios": ["6"]})
        _, out = await self._run_ok(scenario="1")
        self.assertNotIn("D9-1", [c["qno"] for c in out["questions"]])
        self.assertEqual(out["summary"]["questions"], 5)

        _, out_all = await self._run_ok(scenario="")
        self.assertEqual([c["qno"] for c in out_all["questions"]],
                         ["D1-1", "D1-2", "D2-1", "D2-2", "D2-3", "D9-1"],
                         "不传 scenario = 全部生效问题项，含绑在别的场景那一问")


class PromptShapeTest(_FlowCase):
    """送出去的那段正文：遮罩位置、公共前缀、截断后的校验范围。"""

    async def test_plaintext_phone_never_leaves_the_machine(self) -> None:
        self._stub()
        ctx, _ = await self._run_ok()
        self.assertEqual(len(self._calls["calls"]), 3, "一次抽取 + 两组判定")
        for seen in self._calls["calls"]:
            self.assertNotIn(PHONE, seen["user"], "入模那一次必须只见假名")
            self.assertIn(TOKEN, seen["user"])
        self.assertIn(PHONE, json.dumps(ctx["read_material"]["doc"], ensure_ascii=False),
                      "留在任务里给人看的那一份仍是明文")

    async def test_material_is_the_shared_prefix(self) -> None:
        """材料在前、问题在后：同一份任务那 N 次调用的前缀逐字节相同，缓存吃这一口。"""
        await self._run_ok()
        users = self._users(st.ANSWER_SYSTEM)
        self.assertEqual(len(users), 2)
        for user in users:
            self.assertTrue(user.startswith("材料：\n材料[1]｜方案.txt · 第 1 行｜"), user[:60])
        prefix = users[0][:users[0].index("本组主题")]
        self.assertTrue(all(u.startswith(prefix) for u in users[1:]),
                        "两次调用的材料段必须逐字节相同")

    async def test_truncated_material_shrinks_the_check_scope(self) -> None:
        """正文被截 → 校验范围跟着缩到送出去的那几段。

        这条是「凭空的结婚证」的反向保险：如果校验拿全量片段表去比，模型引用一段根本没
        送出去的正文也会被算成出处成立，而那一句话是它自己编的。
        """
        orig = pipe.render_material
        self._patch(pipe, "render_material", lambda index, **kw: orig(index, max_chars=120))
        answers = [{"qno": "D1-1", "satisfy": "是", "reason": "引了没送出去的那一段",
                    "cite": {"no": 5, "quote": "项目负责人张三"}}]
        self._stub(answers=answers)
        ctx, out = await self._run_ok()
        sent = ctx["answer_questions"]["material"]
        self.assertTrue(sent["truncated"])
        self.assertLess(sent["upto"], sent["segments"])

        card = self._card(out, "D1-1")
        self.assertEqual(card["status"], pipe.ITEM_MANUAL)
        self.assertEqual(card["cite"]["how"], pipe.HOW_OUT_OF_RANGE)
        self.assertEqual(card["cite"]["requested_no"], 5)
        self.assertEqual(card["cite"]["loc"], "")
        self.assertIn("后面那几段模型根本没看到", out["escalate_reason"])

    async def test_temperature_is_pinned_to_zero(self) -> None:
        await self._run_ok()
        for seen in self._calls["calls"]:
            self.assertEqual(seen["kw"]["temperature"], 0.0)
            self.assertIn("model", seen["kw"]["runtime"])


class ContractTest(_FlowCase):
    """对外那十格：声明的都在，没声明的都不在。"""

    async def test_declared_fields_are_the_whole_outward_view(self) -> None:
        ctx, out = await self._run_ok()
        produced = set(ctx["assemble_form"])
        declared = set(FLOW_META["output"]["fields"])
        self.assertEqual(set(out), declared)
        diagnostics = produced - declared
        for key in ("facts_notes", "undeclared_paths", "material_counts", "material_sent",
                    "element_dropped", "element_error", "element_counts", "groups", "llm"):
            self.assertIn(key, diagnostics)

    async def test_no_material_snippets_in_the_outward_payload(self) -> None:
        """出处卡不带 ``snippets``：那是每处最多 120 字的材料原文，回填明文之后要发回 OA。"""
        answers = [{"qno": "D1-1", "satisfy": "是", "reason": "多处都写着",
                    "cite": {"quote": "负责设备部署与运维"}},
                   {"qno": "D1-2", "satisfy": "是", "reason": "只给编号不引句",
                    "cite": {"no": 3}}]
        self._stub(answers=answers)
        _, out = await self._run_ok()
        body = json.dumps(out, ensure_ascii=False)
        for card in out["questions"]:
            self.assertNotIn("snippets", card["cite"])
        self.assertNotIn("员工人脸识别登录上线，2026", body, "整段材料原文不回传")

    async def test_vault_report_only_counts(self) -> None:
        """假名化的记账只报类型和条数，映射表不落进步骤行。"""
        ctx, _ = await self._run_ok()
        reports = ctx["assemble_form"]["llm"]["pii"]
        self.assertEqual(sorted(reports), ["answer", "extract"])
        for rep in reports.values():
            self.assertEqual(rep["by_type"], {"手机号": 1})
            self.assertNotIn(PHONE, json.dumps(rep, ensure_ascii=False))

    async def test_knowledge_stamp_records_question_versions(self) -> None:
        """留痕记「实际问过的那几问的哪一版」，不是库里当前生效的全部。"""
        await self._put("question", {"qno": "D1-1", "group_key": "G1",
                                     "group_label": "主题组一", "seq": 1,
                                     "text": "D1-1 改了口径", "demo": 0})
        await self._put("question", {"qno": "D9-1", "group_key": "G9",
                                     "group_label": "绑场景 6", "seq": 1,
                                     "text": "场景 6 才问", "demo": 0,
                                     "scenarios": ["6"]})
        _, out = await self._run_ok(scenario="1")
        self.assertEqual(out["knowledge"]["versions"]["D1-1"], 2)
        self.assertNotIn("D9-1", out["knowledge"]["versions"],
                         "被场景筛掉的那一问没吃，不该算成自己的依据")
        self.assertEqual(len(out["knowledge"]["versions"]), 5)
        self.assertTrue(out["knowledge"]["ready"])
        self.assertFalse(out["knowledge"]["demo_only"])

    async def test_knowledge_base_warnings_land_in_notice(self) -> None:
        """知识底座本身的警告走 ``notice``，不和 ``escalate_reason`` 混成一处。

        两者是两个动作：``notice`` 是「这套口径还缺什么」（后台该去补），
        ``escalate_reason`` 是「这一单为什么要人看」。混在一处，运维会把链路正常、
        只是知识底座没备全的单子转给人工。
        """
        await pk.remove("rule", "DR-1")
        self._stub(answers=CLEAN_ANSWERS, elements=ELEMENTS[:2])
        _, out = await self._run_ok()
        self.assertEqual(out["notice"],
                         ["一条生效的审查规则都没有：预审核会只剩大模型语义那一半，"
                          "方案里「硬冲突零漏报」那条承诺不成立。"])
        self.assertFalse(out["escalate"], "链路本身全跑成了，不该转人工")
        self.assertEqual(out["escalate_reason"], "")

    async def test_empty_library_stops_at_the_plan_step_before_paying(self) -> None:
        """问题项为空 = 这一单问不出任何东西，在计划那一步就红。

        而且一次模型都不打：计划不要钱、抽取要钱，先抽一遍要素等于为一个必然为空的产物
        付一次整份材料的调用。这条同时钉住 ``build_flow`` 的顺序 —— 谁把抽取挪回计划前面，
        这里就会看见 ``calls`` 非空。
        """
        for qno, _, _, _ in self.QUESTIONS:
            await pk.remove("question", qno)
        self._stub()
        with self.assertRaises(FlowFailure) as got:
            await self._run(form_id="OA-8", attachments=[_item()])
        self.assertIn("步骤[plan_questions]", str(got.exception))
        self.assertIn("这一单问不出任何东西", str(got.exception))
        self.assertIn("问题项库还没导入", str(got.exception))
        self.assertEqual(self._calls["calls"], [], "红之前一次模型都不该打")

    async def test_clean_run_does_not_escalate(self) -> None:
        """五问全判成、出处全对上时不许转人工：那面旗一插，预审报告就变成人工单。"""
        self._stub(answers=CLEAN_ANSWERS, elements=ELEMENTS[:2])
        _, out = await self._run_ok()
        self.assertEqual(out["summary"]["prefill"], 5)
        self.assertEqual(out["summary"]["manual"], 0)
        self.assertEqual(out["summary"]["cite_ok"], 5)
        self.assertFalse(out["escalate"], out["escalate_reason"])


if __name__ == "__main__":
    unittest.main()
