# -*- coding: utf-8 -*-
"""能力③（flows/pia_prereview）的流程级测试。

跑法::

    cd app && ../.venv/Scripts/python.exe -m unittest tests.pia_prereview_test

知识底座落在临时 SQLite、行由测试自己写进去，模型一律打桩 —— 这一层要判的是「两级审查
各管各的、闸门拦住了什么、增量到底复用了谁、对外那几格是不是契约」，跟随机性和钱都没关系。
只有「上一条预审当基线」那几例需要真步骤行：流程跑在 :class:`common.flow_store.DbStore`
上（``_touch_lease`` 在没有租约时只是个 ``updated_at`` 更新，不炸），再把那条任务标成
跑成了 —— 走的就是线上那条 ``task_repo.step_full`` + ``step_view.unwrap`` 的路，不造假数据。

七块对着七件真会出的错写：

1. **收单面**：表单没填 = 事故（预审审的是已填那条），当场红且一次模型都不打；只填理由
   不填结论 = 那一问没得审；一份附件都没读到 = 红；坏一份 = 另一份照审；
2. **基线拒收**：基线不存在、是预填写那条、没跑成、不属于本租户、表单实例对不上 ——
   五种都在 ``load_baseline`` / ``read_material`` 当场响，不静默退化成全量重跑；
3. **第一级**：名单条数只从材料数（并顶掉表单自报的那个）、材料数不出来就让规则判不了、
   红线的附件规则吃的是明文（遮了罩就永远比不中）、标了 hard 却没写比较式的那条在写库
   当口就被拒（进了库它会静默不参与，报告上永远看不见）；
4. **第二级闸门**：出处不成立、结论归不进三态、模型漏答、自造条文/案例编号 —— 四种降级
   各落一行卡，都不许静默变成「未见异常」；一组失败只废那一组；
5. **遮罩**：材料正文和**人已填的那两列**一起遮（后者最容易漏：理由里就写着姓名和手机号），
   回填只发生在结果侧，假名化的记账只有类型和条数；
6. **增量重审**：只有改过那一问重跑，其余沿用旧卡并在依据行上标出来；材料换内容、口径
   换版、表单抬头换了 —— 三种都退回全量，各说一句为什么；
7. **契约字段**：对外十五格由 ``FLOW_META["output"]["fields"]`` 声明；材料原文、每组成败、
   token 账、假名记账留在步骤表；``risk_level`` 那一格根本不存在，``risk_advice`` 永远
   和免责声明成对出现。
"""
import io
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

from common import flow_store, task_db, task_repo    # noqa: E402
from common import pia_knowledge as pk               # noqa: E402
from common import pia_material as pimat             # noqa: E402
from common import pia_pipeline as pipe              # noqa: E402
from common import pia_review as pr                  # noqa: E402
from flows.engine import FlowFailure, MockStore      # noqa: E402
from flows.pia_prereview import FLOW_META, build_flow   # noqa: E402
from flows.pia_prereview import steps as st          # noqa: E402

#: 一份五行、每行一句话的材料（行数 = 编号，测试里能数出来）。第五行专门埋了姓名和
#: 手机号：那是「明文不许进模型」那几例的靶子，正常那几问都不引用它。姓名写成
#: 「项目负责人：张三」这个带标签的形态 —— :mod:`common.pia_pii` 靠标签紧邻认姓名，
#: 裸出现在叙述里的「员工张三」它认不出（表单字段那种要靠 ``extras`` 显式传进来）。
TEXT = "\n".join([
    "活动名称：员工人脸识别登录上线，2026 年 3 月 1 日起试点。",
    "试点部门共有 120 名员工参与，覆盖人事、财务两个部门。",
    "供应商为某某人脸识别服务有限公司，负责设备部署与运维。",
    "处理环节包括人脸信息采集、存储与比对，数据保存在本地机房。",
    "项目负责人：张三，联系电话 13800001111，工号 A001。",
])

PHONE = "13800001111"
NAME = "张三"
NAME_TOKEN = "[[姓名#1]]"
PHONE_TOKEN = "[[手机号#1]]"

USAGE = {"prompt": 1000, "completion": 20, "total": 1020, "calls": 1, "model": "qwen-test"}

#: 表单上已经填好的那五问。D2-1 的理由是业务手写的，里面就写着姓名和手机号 —— 预审必须
#: 连着它一起遮，否则等于把明文送进模型。
ANSWERS = [
    {"qno": "D1-1", "satisfy": "是", "reason": "试点只覆盖人事、财务两个部门"},
    {"qno": "D1-2", "satisfy": "否", "reason": "只做采集与比对，不落库"},
    {"qno": "D2-1", "satisfy": "是", "reason": f"供应商负责运维，联系人：{NAME}，电话 {PHONE}"},
    {"qno": "D2-2", "satisfy": "是", "reason": "数据都留在本地机房"},
    {"qno": "D2-3", "satisfy": "不适用", "reason": "不涉及跨境传输"},
]

#: 表单自报的名单人数。材料里数得出条数时它会被顶掉（拿自己跟自己比永远相等）。
ELEMENTS = {"roster_count": "120"}

#: 五种降级形态一次演全：成立（还顺手编了一个条文号和一个案例号）、材料指向相反结论、
#: 三态之外的说法、引了一句材料里没有的话、整问漏答。
REVIEWS = [
    {"qno": "D1-1", "upheld": "成立", "reason": "试点范围只写了两个部门",
     "cite": {"no": 2, "quote": "覆盖人事、财务两个部门"},
     "rids": ["SR-1", "SR-9"], "case_ids": ["CS-1", "CS-9"]},
    {"qno": "D1-2", "upheld": "不成立", "reason": "材料写了存储，已填那条说不落库",
     "cite": {"no": 4, "quote": "人脸信息采集、存储与比对"}, "rids": ["SR-1"]},
    {"qno": "D2-1", "upheld": "基本成立", "reason": "供应商确实负责运维",
     "cite": {"no": 3, "quote": "负责设备部署与运维"}, "rids": ["SR-3"]},
    {"qno": "D2-2", "upheld": "成立", "reason": "材料里没这句话",
     "cite": {"no": 1, "quote": "会议室在三楼东侧登记处"}},
]

#: 五问全判成「成立」、出处全对上。凡是断言「链路本身跑成了」的用例都得用它 ——
#: 拿上面那份带降级的桩去判「不该转人工」，红的是桩不是实现。
CLEAN_REVIEWS = [
    {"qno": "D1-1", "upheld": "成立", "reason": "覆盖两个部门",
     "cite": {"no": 2, "quote": "覆盖人事、财务两个部门"}, "rids": ["SR-1"]},
    {"qno": "D1-2", "upheld": "成立", "reason": "采集与比对都写在材料里",
     "cite": {"no": 4, "quote": "人脸信息采集、存储与比对"}, "rids": ["SR-1"]},
    {"qno": "D2-1", "upheld": "成立", "reason": "供应商负责运维",
     "cite": {"no": 3, "quote": "负责设备部署与运维"}, "rids": ["SR-3"]},
    {"qno": "D2-2", "upheld": "成立", "reason": "数据留在本地机房",
     "cite": {"no": 4, "quote": "数据保存在本地机房"}, "rids": ["SR-3"]},
    {"qno": "D2-3", "upheld": "成立", "reason": "本地机房不涉及出境",
     "cite": {"no": 4, "quote": "数据保存在本地机房"}, "rids": ["SR-3"]},
]


def _item(text: str = TEXT, name: str = "方案.txt") -> dict:
    """一条「内容就在提交体里」的附件引用（最省事的那种，不落 uploads）。"""
    return {"filename": name, "payload": text.encode("utf-8")}


def _roster(rows: int, *, name: str = "名单.xlsx") -> dict:
    """一份带表头的名单（``rows`` 行内容）—— 第一级那个「人数对不对得上」的靶子。"""
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws.append(["姓名", "工号"])
    for i in range(1, rows + 1):
        ws.append([f"员工{i:03d}", f"A{i:04d}"])
    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    return {"filename": name, "payload": buf.getvalue()}


class _FlowCase(IsolatedAsyncioTestCase):
    """两条主题组：G1 两问、G2 三问 —— 扇出正好两段，够演「一组炸了别组照跑」。

    ``D2-3`` 刻意不写表单位置：风险视图对没写位置的那一问也要能落一处标记。
    """

    QUESTIONS = (("D1-1", "G1", "主题组一", 1, "二、处理目的 · 第 1 栏"),
                 ("D1-2", "G1", "主题组一", 2, "二、处理目的 · 第 2 栏"),
                 ("D2-1", "G2", "主题组二", 1, "三、安全措施 · 第 1 栏"),
                 ("D2-2", "G2", "主题组二", 2, "三、安全措施 · 第 2 栏"),
                 ("D2-3", "G2", "主题组二", 3, ""))

    async def asyncSetUp(self) -> None:
        self.patches: list[mock._patch] = []
        # sqlite 的文件句柄在 Windows 上要等 dispose 之后才放开，清理失败不算用例失败
        self.tmp = tempfile.TemporaryDirectory(prefix="pia_prereview_",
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
        # 第一级两条：比名单条数（吃材料数出来的那个数）、比附件里有没有同意书（红线，
        # 吃的是明文附件名）；第二级三条：两条挂问题项、一条通用，外加一条挂到没人问的
        # D9-9 —— 它一条都不该出现在送出去的提示词里。
        await self._put("rule", {"rid": "DR-1", "label": "名单人数超线", "kind": "hard",
                                 "grade": pk.GRADE_ADVICE, "action": pk.ACTION_CONFLICT,
                                 "question_ids": ["D1-1"],
                                 "check": {"f": "doc.roster_count", "op": "gt", "v": 100,
                                           "why": "名单超过 100 人"}, "demo": 0})
        await self._put("rule", {"rid": "DR-2", "label": "缺告知同意材料", "kind": "hard",
                                 "grade": pk.GRADE_REDLINE, "action": pk.ACTION_CONFLICT,
                                 "question_ids": ["D2-1"],
                                 "check": {"f": "attachments", "op": "contains",
                                           "v": "同意书", "why": "附件里没有同意书"},
                                 "demo": 0})
        await self._put("rule", {"rid": "SR-1", "label": "最小必要", "kind": "soft",
                                 "grade": pk.GRADE_REDLINE, "text": "采集范围不得超出目的",
                                 "question_ids": ["D1-1", "D1-2"],
                                 "source_ref": "GB/T 35273 5.2", "demo": 0})
        await self._put("rule", {"rid": "SR-2", "label": "挂在没人问的编号上", "kind": "soft",
                                 "text": "这一条本单不该被送出去",
                                 "question_ids": ["D9-9"], "demo": 0})
        await self._put("rule", {"rid": "SR-3", "label": "告知义务", "kind": "soft",
                                 "text": "处理前须逐项告知", "demo": 0})
        await self._put("case", {"case_id": "CS-1", "scenario": "1",
                                 "activity_type": "新增人脸登录", "title": "同类活动判例",
                                 "text": "同一供应商、同样本地存储", "gold": 1, "demo": 0})
        for qno, gk, gl, seq, pos in self.QUESTIONS:
            await self._put("question", {"qno": qno, "group_key": gk, "group_label": gl,
                                         "seq": seq, "text": f"{qno} 的问题原文",
                                         "position": pos, "demo": 0})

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

    def _stub(self, *, reviews: list | None = REVIEWS, fail_on: str = "",
              error: str = "调用失败: 网关超时（等了 120 秒）") -> dict:
        """把 ``model_json`` 换成按提示词分派的桩，并记下送出去的每一段正文。

        分派键就是那一格 system 提示词本身：这条流程只有第二级打模型（第一级是规则引擎
        比字段、附件是文档不认字），第三种提示词一出现就是有人新加了打模型的步骤而忘了
        登记 —— 让它在测试里当场炸，比悄悄回一份空结果好。
        """
        seen: dict = {"calls": []}

        async def fake(system, user, **kw):
            seen["calls"].append({"system": system, "user": user, "kw": kw})
            if system == st.REVIEW_SYSTEM:
                if fail_on and fail_on in user:
                    return {"ok": False, "data": None, "error": error, "usage": dict(USAGE)}
                return {"ok": True,
                        "data": {"reviews": [dict(r) for r in (reviews or [])]},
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
        """进程内 store 跑一趟（不产生任务行）。``flow_id`` 指到一个不存在的行 = 匿名。"""
        return await build_flow().run({**form, "flow_id": "task-1"}, MockStore(), "task-1")

    async def _run_ok(self, **form) -> tuple[dict, dict]:
        """正常那一趟：表单填好、附件给一份可读的，桩没打过就顺手打。"""
        if self._calls is None:
            self._stub()
        form.setdefault("form_id", "OA-2026-0001")
        form.setdefault("scenario", "1")
        form.setdefault("activity_type", "新增人脸登录")
        form.setdefault("answers", [dict(a) for a in ANSWERS])
        form.setdefault("elements", dict(ELEMENTS))
        form.setdefault("attachments", [_item()])
        ctx = await self._run(**form)
        out = ctx["assemble_report"]
        return ctx, {k: out[k] for k in FLOW_META["output"]["fields"]}

    # -- 需要真步骤行的那几例（增量重审）------------------------------------------------

    async def _seed(self, *, flow_type: str = st.pp.FLOW_TYPE,
                    status: str = task_db.PENDING, tenant_id: str | None = None) -> str:
        """登记一条任务行 —— ``load_baseline`` 认的就是这一行的流程、状态与租户。"""
        row, _ = await task_repo.submit(flow_type, tenant_id=tenant_id, input={})
        if row.status != status:
            async with task_db.session() as s:
                got = await s.get(task_db.FlowTaskRow, row.task_id)
                got.status = status
                await s.commit()
        return row.task_id

    async def _run_on_db(self, task_id: str, **form) -> dict:
        """把这一趟的步骤正文真写进 ``flow_task_steps``：基线读的就是那里。"""
        return await build_flow().run({**form, "flow_id": task_id},
                                      flow_store.DbStore(), task_id)

    async def _reviewed(self, **form) -> str:
        """跑成一条**能当基线**的预审：任务行、步骤正文、终态三样都齐。"""
        if self._calls is None:
            self._stub()
        form.setdefault("form_id", "OA-2026-0001")
        form.setdefault("scenario", "1")
        form.setdefault("activity_type", "新增人脸登录")
        form.setdefault("answers", [dict(a) for a in ANSWERS])
        form.setdefault("elements", dict(ELEMENTS))
        form.setdefault("attachments", [_item()])
        task_id = await self._seed()
        await self._run_on_db(task_id, **form)
        async with task_db.session() as s:
            got = await s.get(task_db.FlowTaskRow, task_id)
            got.status = task_db.SUCCEEDED
            await s.commit()
        return task_id

    def _users(self, system: str = st.REVIEW_SYSTEM) -> list[str]:
        return [c["user"] for c in self._calls["calls"] if c["system"] == system]

    @staticmethod
    def _card(out: dict, qno: str) -> dict:
        return next(c for c in out["cards"] if c["qno"] == qno)

    @staticmethod
    def _hard(out: dict, rid: str) -> dict:
        return next(r for r in out["hard_rules"] if r["rid"] == rid)


class IntakeTest(_FlowCase):
    """收单面：没人填表是事故，坏一份附件是常态。"""

    async def test_empty_answers_fails_before_any_call(self) -> None:
        """answers 一空就红：预审审的是「已填那条成不成立」，没填就每问都是需人工。"""
        self._stub()
        with self.assertRaises(FlowFailure) as got:
            await self._run(form_id="OA-1", scenario="1", attachments=[_item()])
        self.assertIn("步骤[read_material]", str(got.exception))
        self.assertIn("预审核审的是", str(got.exception))
        self.assertIn("pia_prefill", str(got.exception), "要指个能干的门给用户")
        self.assertEqual(self._calls["calls"], [], "红之前一次模型都不该打")

    async def test_answer_without_a_conclusion_is_not_a_review(self) -> None:
        """只填理由不填结论 = 这一问没得审：一次模型都不打，五问全部需人工。"""
        self._stub()
        answers = [{"qno": qno, "satisfy": "", "reason": "业务随手写的一句"}
                   for qno, *_ in self.QUESTIONS]
        _, out = await self._run_ok(answers=answers)
        self.assertEqual(self._calls["calls"], [], "没结论就别去问模型")
        self.assertEqual({c["status"] for c in out["cards"]}, {pr.REVIEW_MANUAL})
        self.assertEqual(out["summary"]["manual"], 5)
        self.assertIn(pr.NOT_FILLED_NOTE,
                      {c["why"] for c in out["cards"]})

    async def test_no_material_at_all_fails_with_the_two_ways_in(self) -> None:
        """没附件又没基线 = 没有可审的原文。报错要说清两条来路，别让人去猜。"""
        self._stub()
        with self.assertRaises(FlowFailure) as got:
            await self._run(form_id="OA-2", scenario="1",
                            answers=[dict(ANSWERS[0])])
        self.assertIn("这一单没有可审的材料原文", str(got.exception))
        self.assertIn("base_task_id", str(got.exception))

    async def test_only_a_filename_is_reported_as_no_content(self) -> None:
        """挡板期只把文件名贴上来：原因要说「没给内容」，不是「读到了空的」。"""
        self._stub()
        with self.assertRaises(FlowFailure) as got:
            await self._run(form_id="OA-3", scenario="1", answers=[dict(ANSWERS[0])],
                            attachments=["名单.xlsx"])
        self.assertIn("只给了文件名", str(got.exception))

    async def test_one_unreadable_attachment_does_not_sink_the_form(self) -> None:
        """一份取不到不废整单：另一份照审，坏那一份的名字和原因写进 missing。"""
        broken = {"filename": "台账.pdf", "file_id": "0" * 32}   # uploads 里没这个件
        ctx, out = await self._run_ok(attachments=[_item(), broken])
        counts = ctx["read_material"]["counts"]
        self.assertEqual((counts["asked"], counts["resolved"], counts["missing"]),
                         (2, 1, 1))
        self.assertEqual(out["summary"]["questions"], 5, "该审的五问一条没少")
        self.assertIn("这些附件没读到内容", out["escalate_reason"])

    async def test_the_stated_answers_reach_the_model_verbatim(self) -> None:
        """人已填的那两列要原样进 prompt：预审判的就是这一条，换个说法就是判错题。"""
        _, _ = await self._run_ok()
        body = " ".join(self._users())
        self.assertIn("表单已填：是｜理由：试点只覆盖人事、财务两个部门", body)


class BaselineRejectTest(_FlowCase):
    """基线用不上就当场响。静默退化成全量重跑，是笔看不见的钱、一条会写进评审记录的错。"""

    async def test_unknown_baseline_task_fails(self) -> None:
        self._stub()
        with self.assertRaises(FlowFailure) as got:
            await self._run_ok(base_task_id="f" * 32)
        self.assertIn("步骤[load_baseline]", str(got.exception))
        self.assertIn("不存在", str(got.exception))
        self.assertEqual(self._calls["calls"], [])

    async def test_baseline_from_the_prefill_capability_fails(self) -> None:
        """预填写那条卡答的是「该填什么」，贴到「已填的成不成立」上是两个不同的问题。"""
        base = await self._seed(flow_type="pia_prefill", status=task_db.SUCCEEDED)
        self._stub()
        with self.assertRaises(FlowFailure) as got:
            await self._run_ok(base_task_id=base)
        self.assertIn("pia_prefill", str(got.exception))
        self.assertIn("不是本流程的", str(got.exception))

    async def test_baseline_that_did_not_finish_fails(self) -> None:
        base = await self._seed(status="failed")
        self._stub()
        with self.assertRaises(FlowFailure) as got:
            await self._run_ok(base_task_id=base)
        self.assertIn("没跑成", str(got.exception))
        self.assertIn("failed", str(got.exception))

    async def test_baseline_from_another_tenant_fails(self) -> None:
        """跨租户复用 = 把 A 的审查结论贴到 B 的单子上，比多花一次钱严重得多。"""
        base = await self._reviewed()
        mine = await self._seed(tenant_id="T-B")
        self._stub()
        with self.assertRaises(FlowFailure) as got:
            await self._run_on_db(mine, form_id="OA-2026-0001", scenario="1",
                                  activity_type="新增人脸登录",
                                  answers=[dict(a) for a in ANSWERS],
                                  elements=dict(ELEMENTS), attachments=[_item()],
                                  base_task_id=base)
        self.assertIn("不属于本租户", str(got.exception))

    async def test_different_form_instance_fails(self) -> None:
        """base_task_id 要和 form_id 成对出现、两边一致 —— 缺一个就等于没证据。"""
        base = await self._reviewed()
        self._stub()
        with self.assertRaises(FlowFailure) as got:
            await self._run_ok(base_task_id=base, form_id="OA-2026-9999")
        self.assertIn("base_task_id 要和 form_id 成对出现", str(got.exception))
        self.assertIn("OA-2026-0001", str(got.exception), "两边各是什么要写出来")

    async def test_first_review_says_it_was_full(self) -> None:
        """没传基线就是首次全量 —— 报告上那一格要自己说清是哪一种、为什么。"""
        _, out = await self._run_ok()
        self.assertEqual(out["incremental"]["mode"], "全量审查")
        self.assertEqual(out["incremental"]["reused"], 0)
        self.assertIn("没传 base_task_id", " ".join(out["incremental"]["reasons"]))


class HardCheckTest(_FlowCase):
    """第一级：规则引擎比字段，一次模型都不打，要求是「零漏报」。"""

    async def test_roster_count_comes_from_the_material(self) -> None:
        """表单写 120、名单里数出 3 条 —— 进规则的是 3，而且那句差额要看得见。"""
        ctx, out = await self._run_ok(attachments=[_item(), _roster(3)])
        self.assertEqual(ctx["read_material"]["facts"]["doc"]["roster_count"], 3)
        self.assertEqual(ctx["read_material"]["roster"]["declared"], "120")
        self.assertIn("名单实际 3 条（来自「名单.xlsx」），表单上写的是 120",
                      ctx["read_material"]["roster"]["note"])
        self.assertEqual(self._hard(out, "DR-1")["hit"], pipe.HIT_NO)

    async def test_declared_count_is_dropped_when_the_material_says_nothing(self) -> None:
        """纯文本材料数不出条数：把表单自报那个数摘掉，让规则判不了，而不是自证自清白。"""
        ctx, out = await self._run_ok()
        self.assertNotIn("roster_count", ctx["read_material"]["facts"]["doc"])
        row = self._hard(out, "DR-1")
        self.assertEqual(row["hit"], pipe.HIT_UNKNOWN)
        self.assertEqual(row["confidence"], "低")
        self.assertEqual(row["advice"], "中", "「程序没判出来」不能算过了")
        self.assertIn("名单条数没能从材料里数出来", out["escalate_reason"])

    async def test_a_big_roster_trips_the_rule(self) -> None:
        """名单真超过 100 人 —— 第一级要能自己把这一单抬起来，一次模型都不问。"""
        self._stub(reviews=CLEAN_REVIEWS)
        _, out = await self._run_ok(attachments=[_item(), _roster(150)])
        row = self._hard(out, "DR-1")
        self.assertEqual(row["hit"], pipe.HIT_YES)
        self.assertEqual(row["advice"], "中")
        self.assertEqual(out["summary"]["conflicts"], 1)
        self.assertEqual(out["summary"]["redline"], 0)
        self.assertIn("DR-1", out["summary"]["conflict_rids"])
        # 建议级的命中也要出现在「这一单为什么要人看」里：只列红线等于把建议级漏报掉
        self.assertIn("1 条确定性规则命中（其中红线 0 条）：DR-1", out["escalate_reason"])
        self.assertTrue([b for b in out["basis"]
                         if b.startswith("规则｜DR-1") and "名单人数超线" in b])

    async def test_redline_attachment_rule_is_checked_in_plaintext(self) -> None:
        """「附件里有没有同意书」吃的是明文文件名：遮过罩再比 contains 永远比不中。"""
        self._stub(reviews=CLEAN_REVIEWS)
        _, out = await self._run_ok(
            attachments=[_item(), _item("同意书正文", name="告知同意书.txt")])
        row = self._hard(out, "DR-2")
        self.assertEqual(row["hit"], pipe.HIT_YES)
        self.assertEqual(out["summary"]["redline"], 1)
        self.assertEqual(out["risk_advice"], "高")
        self.assertIn("三、安全措施 · 第 1 栏", row["positions"])

    async def test_a_hard_rule_without_check_is_refused_at_the_door(self) -> None:
        """标了 hard 却没写比较式：写库当场报错，而不是跑起来静默少一条。

        第一级要「零漏报」，靠的是每条确定性规则都有一行落点。这种规则如果进了库，
        放行的代价是报告上永远看不见它 —— 报错写在门上是这里唯一还来得及说人话的时机。
        同一份口径改标 soft 就能进：判据本身没错，错的是「谁来判」那一格。
        """
        bad = {"rid": "DR-3", "label": "只有口径没有比较式",
               "kind": "hard", "text": "看情况", "demo": 0}
        with self.assertRaises(pk.KnowledgeError) as caught:
            await self._put("rule", bad)
        self.assertIn("静默不参与第一级审查", str(caught.exception))
        self.assertIn("DR-3", str(caught.exception))
        await self._put("rule", {**bad, "kind": "soft"})
        _, out = await self._run_ok()
        self.assertIn("DR-3", [r["rid"] for r in out["soft_rules"]])
        self.assertNotIn("DR-3", [r["rid"] for r in out["hard_rules"]])

    async def test_every_rule_gets_a_line_hit_or_not(self) -> None:
        """零漏报在报告上的样子：查过的每条都有一行，不命中的也在。"""
        _, out = await self._run_ok()
        lines = [b for b in out["basis"] if b.startswith("规则｜")]
        self.assertEqual([l.split("｜")[1] for l in lines], ["DR-1", "DR-2"])
        self.assertIn(pipe.HIT_NO, [b for b in lines if b.startswith("规则｜DR-2")][0])

    async def test_the_first_level_makes_no_model_call(self) -> None:
        """两次调用 = 两条主题组，一条也不多 —— 抬档抬不到第一级头上。"""
        _, _ = await self._run_ok()
        self.assertEqual(len(self._calls["calls"]), 2)
        self.assertEqual({c["kw"]["temperature"] for c in self._calls["calls"]}, {0.0})


class SemanticGateTest(_FlowCase):
    """第二级：模型只交「成立 / 不成立 / 判不了」和它依据的那句原句，其余由程序判。"""

    async def test_supported_conclusion_is_low_even_under_a_redline_rule(self) -> None:
        self._stub()
        _, out = await self._run_ok()
        card = self._card(out, "D1-1")
        self.assertEqual(card["status"], pr.REVIEW_PASS)
        self.assertTrue(card["redline"], "引用到了红线条款")
        self.assertEqual(card["advice"], "低", "撑得住的结论不因引了红线就变高")
        self.assertEqual(card["rule_ids"], ["SR-1"])
        self.assertEqual(card["case_ids"], ["CS-1"])

    async def test_material_pointing_the_other_way_is_a_finding(self) -> None:
        """「材料指向相反」是一条发现，不是 AI 没干成活：它落「有风险」，档位跟着分级走。"""
        _, out = await self._run_ok()
        card = self._card(out, "D1-2")
        self.assertEqual((card["upheld"], card["status"], card["advice"]),
                         (pr.UPHOLD_NO, pr.REVIEW_RISK, "高"))
        self.assertEqual(out["summary"]["risk_qnos"], ["D1-2"])
        self.assertIn("已填的结论材料不支持", out["escalate_reason"])

    async def test_uphold_outside_three_states_says_what_it_saw(self) -> None:
        self._stub()
        _, out = await self._run_ok()
        card = self._card(out, "D2-1")
        self.assertEqual(card["status"], pr.REVIEW_MANUAL)
        self.assertIn("结论归不进三态", card["why"])
        self.assertIn("基本成立", card["why"])
        self.assertTrue(card["cite"]["found"], "出处是真的，只是那句话归不进三态")

    async def test_a_quote_that_is_not_in_the_material_voids_the_card(self) -> None:
        """编出来的引文：结论不作数、位置不印出来，读的人点开材料会发现没这句话。"""
        _, out = await self._run_ok()
        card = self._card(out, "D2-2")
        self.assertEqual(card["status"], pr.REVIEW_MANUAL)
        self.assertFalse(card["cite"]["found"])
        self.assertEqual(card["cite"]["loc"], "")
        self.assertIn(pipe.HOW_NOT_FOUND, card["why"])
        self.assertNotIn("出处 方案.txt · 第 1 行",
                         " ".join(b for b in out["basis"] if b.startswith("D2-2")))

    async def test_a_question_the_model_skipped_still_gets_a_row(self) -> None:
        """漏答要补一张卡：让人自己数「五问怎么报告里只有四条」是老坑。"""
        _, out = await self._run_ok()
        card = self._card(out, "D2-3")
        self.assertEqual(card["status"], pr.REVIEW_MANUAL)
        self.assertEqual(card["why"], "这一问模型没有回答")
        self.assertEqual(out["summary"]["questions"], 5)

    async def test_the_books_add_up(self) -> None:
        """分母是「该审的条数」，出处成立率正着数：没跑过校验的既不算成立也不算不成立。"""
        _, out = await self._run_ok()
        got = out["summary"]
        self.assertEqual((got["questions"], got["pass"], got["risk"], got["manual"]),
                         (5, 1, 1, 3))
        self.assertEqual((got["cite_ok"], got["cite_bad"], got["cite_ok_rate"]),
                         (3, 2, 0.6))
        self.assertEqual(got["manual_qnos"], ["D2-1", "D2-2", "D2-3"])
        self.assertEqual(got["reused"], 0)

    async def test_only_the_unfilled_group_stays_out_of_the_fan_out(self) -> None:
        """G2 三问压根没填：那一段一次都不该打，卡照样有，理由写「还没填」。"""
        self._stub()
        _, out = await self._run_ok(answers=[dict(a) for a in ANSWERS[:2]])
        users = self._users()
        self.assertEqual(len(users), 1)
        self.assertIn("问题编号 D1-1", users[0])
        self.assertNotIn("问题编号 D2-1", users[0])
        self.assertEqual(out["summary"]["manual"], 3)
        self.assertEqual(len(out["cards"]), 5)

    async def test_one_group_failing_only_kills_that_group(self) -> None:
        """失败隔离：一组没判成只废那一组，别组照审，失败那一趟的 token 照样记账。"""
        self._stub(fail_on="主题组二")
        ctx, out = await self._run_ok()
        self.assertEqual(len(out["cards"]), 5)
        self.assertEqual({c["status"] for c in out["cards"] if c["qno"].startswith("D2")},
                         {pr.REVIEW_MANUAL})
        self.assertIn("这一组没审成", self._card(out, "D2-1")["why"])
        self.assertEqual(self._card(out, "D1-1")["status"], pr.REVIEW_PASS)
        self.assertEqual(out["summary"]["pass"], 1)
        self.assertIn("这 1 组没审成", out["escalate_reason"])
        self.assertIn("网关超时", out["escalate_reason"])
        self.assertEqual(ctx["semantic_review"]["usage"]["total"], 2040,
                         "失败那一趟也是真打了模型的，钱不能不记")
        self.assertEqual({g["ok"] for g in ctx["semantic_review"]["groups"]},
                         {True, False})

    async def test_invented_ids_are_dropped_and_counted(self) -> None:
        """模型顺手编一个看着像的条款号：这条不算，而且不能当没发生。"""
        _, out = await self._run_ok()
        self.assertEqual(self._card(out, "D1-1")["rule_ids"], ["SR-1"])
        self.assertEqual(self._card(out, "D1-1")["case_ids"], ["CS-1"])
        self.assertIn("2 处引用了没送给模型的条文/案例编号", out["escalate_reason"])
        self.assertEqual(len(out["summary"]["risk_qnos"]), 1)

    async def test_a_group_only_sees_the_rules_that_apply_to_it(self) -> None:
        """送出去的编号清单就是回来后的准入清单：没送出去的编号写回来也白写。"""
        _, _ = await self._run_ok()
        users = self._users()
        one = next(u for u in users if "主题组一" in u)
        two = next(u for u in users if "主题组二" in u)
        self.assertIn("[SR-1] 最小必要", one)
        self.assertNotIn("[SR-1]", two)
        self.assertIn("[SR-3] 告知义务", two)
        for body in users:
            self.assertNotIn("SR-2", body, "挂在没人问的编号上的那条不该送出去")
            self.assertIn("CS-1", body, "同场景历史案例要跟着进 prompt")

    async def test_the_model_is_asked_for_no_risk_level(self) -> None:
        """定级权在合规人员：提示词里明写不要等级，回来的卡上也不会有那一格。"""
        self.assertIn("不要输出风险等级", st.REVIEW_SYSTEM)
        _, out = await self._run_ok()
        self.assertNotIn("risk_level", json.dumps(out, ensure_ascii=False))
        advices = ({c["advice"] for c in out["cards"]} |
                   {r["advice"] for r in out["hard_rules"]})
        self.assertTrue(advices <= set(pr.RISK_LEVELS), advices)
        self.assertEqual(out["risk_advice"], "高")
        self.assertEqual(out["disclaimer"], pr.DISCLAIMER)

    async def test_risk_advice_is_the_highest_rung_not_an_average(self) -> None:
        """一条红线就是高：平均分和「三条以上才抬」都会把唯一那条要命的结论稀释掉。"""
        self._stub()
        _, out = await self._run_ok()
        self.assertEqual({c["advice"] for c in out["cards"]}, {"低", "高", "中"})
        self.assertEqual(out["risk_advice"], pr.overall_advice(out["cards"],
                                                               out["hard_rules"]))


class PiiTest(_FlowCase):
    """三样东西一起遮（同一个 vault）：材料正文、人已填的那两列、历史案例。"""

    async def test_plaintext_never_leaves_the_process(self) -> None:
        self._stub()
        await self._run_ok()
        for call in self._calls["calls"]:
            self.assertNotIn(PHONE, call["user"])
            self.assertNotIn(NAME, call["user"])
        joined = " ".join(self._users())
        self.assertIn(NAME_TOKEN, joined, "材料里那句「项目负责人张三」要变成占位符")
        self.assertIn(PHONE_TOKEN, joined)

    async def test_the_business_side_answer_is_masked_too(self) -> None:
        """最容易漏的是第二样：表单理由是业务手写的，里面就写着姓名和手机号。"""
        self._stub()
        ctx, _ = await self._run_ok(
            answers=[{**ANSWERS[2], "reason": f"联系人：{NAME}，{PHONE} 全程跟进"},
                     dict(ANSWERS[0])])
        joined = " ".join(self._users())
        self.assertNotIn(NAME, joined)
        self.assertNotIn(PHONE, joined)
        self.assertIn(f"表单已填：是｜理由：联系人：{NAME_TOKEN}，{PHONE_TOKEN} 全程跟进",
                      joined)
        # 遮只发生在送模型那一趟：事实卡片（落库、给人看的那份）留的是明文
        self.assertEqual(ctx["read_material"]["facts"]["q"]["D2-1"]["reason"],
                         f"联系人：{NAME}，{PHONE} 全程跟进")

    async def test_placeholders_come_back_as_plaintext(self) -> None:
        """回填只发生在结果侧：模型引用占位符，报告上那句要读得通。"""
        self._stub(reviews=[{**CLEAN_REVIEWS[0],
                             "reason": f"负责人 {NAME_TOKEN} 的电话是 {PHONE_TOKEN}"}])
        _, out = await self._run_ok()
        self.assertEqual(self._card(out, "D1-1")["reason"],
                         f"负责人 {NAME} 的电话是 {PHONE}")

    async def test_the_vault_report_carries_counts_only(self) -> None:
        """假名映射表只活在本次任务对象里：记账只报类型和条数。"""
        self._stub()
        ctx, _ = await self._run_ok()
        rep = ctx["semantic_review"]["pii"]
        self.assertEqual(sorted(rep), ["by_type", "masked", "note", "occurrences",
                                       "restored", "unresolved"])
        self.assertEqual(rep["by_type"], {"姓名": 1, "手机号": 1})
        body = json.dumps(rep, ensure_ascii=False)
        self.assertNotIn(PHONE, body)
        self.assertNotIn(NAME, body)


class IncrementalTest(_FlowCase):
    """整改后的二次回传：只重跑受影响的那几问，其余沿用旧结论并当场标出来。"""

    async def _second(self, base: str, **form) -> dict:
        task_id = await self._seed()
        merged = {"form_id": "OA-2026-0001", "scenario": "1",
                  "activity_type": "新增人脸登录",
                  "answers": [dict(a) for a in ANSWERS],
                  "elements": dict(ELEMENTS), "attachments": [_item()], **form}
        return await self._run_on_db(task_id, base_task_id=base, **merged)

    async def test_only_the_touched_question_is_asked_again(self) -> None:
        """改了 D1-1 的一句理由：只重问 D1-1，另外四问沿用旧卡，一次模型都不多打。"""
        self._stub(reviews=CLEAN_REVIEWS)
        base = await self._reviewed()
        self._stub(reviews=CLEAN_REVIEWS)
        answers = [dict(a) for a in ANSWERS]
        answers[0]["reason"] = "整改后补了范围说明：只覆盖人事一个部门"
        ctx = await self._second(base, answers=answers)
        out = ctx["assemble_report"]
        users = self._users()
        self.assertEqual(len(users), 1)
        self.assertIn("问题编号 D1-1", users[0])
        self.assertNotIn("问题编号 D1-2", users[0])
        self.assertIn("本次重审 1/2 问", users[0])
        self.assertEqual(out["incremental"]["mode"], "增量重审")
        self.assertEqual(out["incremental"]["rerun"], 1)
        self.assertEqual(out["incremental"]["reused"], 4)
        self.assertEqual(out["incremental"]["changed_qnos"], ["D1-1"])
        self.assertEqual(out["incremental"]["reasons"], [])
        self.assertEqual(out["summary"]["reused"], 4)
        self.assertEqual(self._card(out, "D1-1")["reused"], False)

    async def test_reused_cards_say_so_on_their_line(self) -> None:
        """「这一条是这次查的」和「这一条是上次查的这次没变」对合规人员是两个动作。"""
        self._stub(reviews=CLEAN_REVIEWS)
        base = await self._reviewed()
        self._stub(reviews=CLEAN_REVIEWS)
        answers = [dict(a) for a in ANSWERS]
        answers[1]["satisfy"] = "是"
        ctx = await self._second(base, answers=answers)
        lines = {c["qno"]: pr.render_review_line(c) for c in ctx["assemble_report"]["cards"]}
        self.assertIn("沿用上次结论", lines["D2-1"])
        self.assertNotIn("沿用上次结论", lines["D1-2"])
        self.assertEqual(self._card(ctx["assemble_report"], "D1-2")["stated"], "是")

    async def test_a_question_the_model_skipped_comes_back(self) -> None:
        """上次漏答 / 整组没审成的那几问必须回来：程序补的需人工卡不算「答过」。"""
        self._stub(reviews=CLEAN_REVIEWS[:4])       # 首审就没回 D2-3
        base = await self._reviewed()
        self._stub(reviews=CLEAN_REVIEWS)
        ctx = await self._second(base)
        scope = ctx["diff_baseline"]
        self.assertEqual(scope["rerun"], ["D2-3"])
        self.assertEqual(scope["reused"], ["D1-1", "D1-2", "D2-1", "D2-2"])
        users = self._users()
        self.assertEqual(len(users), 1)
        self.assertIn("问题编号 D2-3", users[0])
        self.assertNotIn("问题编号 D2-2", users[0])
        card = self._card(ctx["assemble_report"], "D2-3")
        self.assertEqual((card["reused"], card["status"]), (False, pr.REVIEW_PASS))

    async def test_changed_material_forces_a_full_rerun(self) -> None:
        """文件名一样、正文不一样：旧结论的引文在新材料里未必还在，逐问全部重审。"""
        self._stub(reviews=CLEAN_REVIEWS)
        base = await self._reviewed()
        self._stub(reviews=CLEAN_REVIEWS)
        ctx = await self._second(base, attachments=[_item(TEXT + "\n补充：新增一条导出功能。")])
        self.assertEqual(ctx["assemble_report"]["incremental"]["mode"], "全量审查")
        self.assertIn("材料内容变了", " ".join(ctx["assemble_report"]["incremental"]["reasons"]))
        self.assertEqual(len(self._users()), 2)

    async def test_new_knowledge_version_forces_a_full_rerun(self) -> None:
        """口径换版：旧结论引的条文可能已经不是那一条了。"""
        self._stub(reviews=CLEAN_REVIEWS)
        base = await self._reviewed()
        await self._put("rule", {"rid": "SR-3", "label": "告知义务", "kind": "soft",
                                 "text": "告知须留痕并可回溯", "demo": 0})
        self._stub(reviews=CLEAN_REVIEWS)
        ctx = await self._second(base)
        out = ctx["assemble_report"]
        self.assertEqual(out["incremental"]["mode"], "全量审查")
        self.assertIn("知识底座的口径换版了", " ".join(out["incremental"]["reasons"]))
        self.assertEqual(out["incremental"]["reused"], 0)

    async def test_changed_meta_forces_a_full_rerun(self) -> None:
        """活动类型换了 = 条文和案例的筛选范围跟着换了。"""
        self._stub(reviews=CLEAN_REVIEWS)
        base = await self._reviewed()
        self._stub(reviews=CLEAN_REVIEWS)
        ctx = await self._second(base, activity_type="换成指纹打卡")
        out = ctx["assemble_report"]
        self.assertEqual(out["incremental"]["mode"], "全量审查")
        self.assertIn("表单抬头（场景 / 活动类型）变了",
                      " ".join(out["incremental"]["reasons"]))

    async def test_no_attachment_this_time_reviews_the_baseline_material(self) -> None:
        """二次回传常常不带材料：回看基线那份，报告上要写明出处指向哪一份。"""
        self._stub(reviews=CLEAN_REVIEWS)
        base = await self._reviewed()
        self._stub(reviews=CLEAN_REVIEWS)
        ctx = await self._second(base, attachments=[])
        out = ctx["assemble_report"]
        self.assertTrue(out["material_from"].startswith("基线"))
        self.assertIn("这一单审的是基线任务的同一份材料", out["escalate_reason"])
        self.assertEqual(out["incremental"]["mode"], "增量重审",
                         "清单换了名字但正文指纹没变，就该继续复用")
        self.assertTrue(all("方案.txt" in (c["cite"].get("loc") or "")
                            for c in out["cards"] if c["cite"].get("found")))


class ContractTest(_FlowCase):
    """对外那十五格：声明的都在，没声明的都不在。"""

    async def test_declared_fields_are_the_whole_outward_view(self) -> None:
        ctx, out = await self._run_ok()
        declared = set(FLOW_META["output"]["fields"])
        self.assertEqual(set(out), declared)
        diagnostics = set(ctx["assemble_report"]) - declared
        for key in ("facts_notes", "undeclared_paths", "material_counts", "material_sent",
                    "roster", "groups", "dropped_refs", "llm", "material_from"):
            self.assertIn(key, diagnostics)

    async def test_no_material_text_in_the_receipt(self) -> None:
        """出处卡不带 ``snippets``：那是遮过罩的材料原文，发回 OA 等于材料再传一遍。"""
        self._stub(reviews=[{**CLEAN_REVIEWS[0], "cite": {"quote": "负责设备部署与运维"}}])
        _, out = await self._run_ok()
        body = json.dumps(out, ensure_ascii=False)
        for card in out["cards"]:
            self.assertNotIn("snippets", card["cite"])
        self.assertNotIn("员工人脸识别登录上线，2026", body)
        self.assertNotIn("工号 A001", body)

    async def test_soft_rules_carry_pointers_not_their_text(self) -> None:
        """报告带着 rid 和出处，正文人去知识底座那一行看：抄进回执就是同一句话 N 遍。"""
        _, out = await self._run_ok()
        # 指针清单收的是「这个场景生效的软规则」，跟「实际送给模型的那几条」不是一回事：
        # SR-2 挂在没人问的编号上，正文一个字都没进模型，回执里仍要留它的编号，
        # 否则下一个人查知识底座时以为这条根本没生效。
        self.assertEqual({r["rid"] for r in out["soft_rules"]},
                         {"SR-1", "SR-2", "SR-3"})
        self.assertEqual(set(out["soft_rules"][0]),
                         {"rid", "label", "grade", "action", "source_ref", "version"})
        self.assertNotIn("采集范围不得超出目的", json.dumps(out, ensure_ascii=False))

    async def test_risk_view_points_at_cards_it_does_not_copy_them(self) -> None:
        """风险视图按表单位置收指针和计数，正文一律从 cards / hard_rules 里取。"""
        _, out = await self._run_ok()
        for slot in out["risk_view"]:
            self.assertEqual(set(slot), {"position", "qnos", "rids", "risk",
                                         "manual", "conflicts", "advice"})
            for qno in slot["qnos"]:
                self.assertIn(qno, [c["qno"] for c in out["cards"]])
        self.assertTrue(any(s["position"] == pr.NO_POSITION for s in out["risk_view"]),
                        "没写表单位置的那一问也要有落点")

    async def test_basis_holds_one_line_per_question_and_per_rule(self) -> None:
        """每一问、每一条规则各一行依据：读的人不用自己数「58 问怎么只有 51 条」。"""
        _, out = await self._run_ok()
        lines = out["basis"]
        self.assertEqual(len(lines), 5 + 2)
        self.assertTrue(all(isinstance(l, str) and l for l in lines))

    async def test_knowledge_stamp_records_versions(self) -> None:
        """留痕记「实际吃过的那几行哪一版」，不是库里当前生效的全部。"""
        await self._put("question", {"qno": "D1-1", "group_key": "G1",
                                     "group_label": "主题组一", "seq": 1,
                                     "text": "D1-1 改了口径", "demo": 0})
        await self._put("question", {"qno": "D9-1", "group_key": "G9",
                                     "group_label": "绑场景 6", "seq": 1,
                                     "text": "场景 6 才问", "demo": 0,
                                     "scenarios": ["6"]})
        _, out = await self._run_ok(scenario="1")
        self.assertEqual(out["knowledge"]["versions"]["D1-1"], 2)
        self.assertEqual(out["knowledge"]["versions"]["DR-2"], 1)
        self.assertNotIn("D9-1", out["knowledge"]["versions"])
        self.assertTrue(out["knowledge"]["fingerprint"])

    async def test_a_clean_case_asks_for_no_one(self) -> None:
        """链路全跑通、规则一条不命中、出处全对上：这一单不该被抬去人工。"""
        self._stub(reviews=CLEAN_REVIEWS)
        _, out = await self._run_ok(attachments=[_item(), _roster(3)])
        self.assertEqual(out["escalate"], False, out["escalate_reason"])
        self.assertEqual(out["escalate_reason"], "")
        self.assertEqual(out["risk_advice"], "低")
        summary = out["summary"]
        self.assertEqual((summary["questions"], summary["pass"]), (5, 5))
        self.assertEqual((summary["risk"], summary["manual"]), (0, 0))
        self.assertEqual((summary["cite_ok"], summary["cite_ok_rate"]), (5, 1.0))
        self.assertEqual((summary["conflicts"], summary["hard_unknown"],
                          summary["redline"]), (0, 0, 0))


if __name__ == "__main__":
    unittest.main(verbosity=2)
