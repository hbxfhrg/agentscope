# -*- coding: utf-8 -*-
"""进模型之前的入参边界：空值与超长都在接口层拒掉，一次模型都不该打。

跑法::

    python app/tests/input_bound_test.py
    python -m unittest tests.input_bound_test   （在 app/ 目录下）

这一份盯的是「哪一层拦」而不是「拦下之后说什么」。对客句子、错误码、边界值文案在
``alarm_api_test`` 里已经钉住（``test_message_over_the_limit_is_refused_before_any_call``
和 ``test_empty_required_field_is_400_with_the_public_name``）；这里补的是两件事：

1. **上限只有一个出处**：``IntentRequest`` 的 ``max_length`` 必须等于
   :data:`api.intent.MESSAGE_MAX_CHARS`，``message`` 的描述句也得跟着它 —— 数字写两遍，
   迟早有一遍不改。
2. **``/api/ai/tags`` 那道门以前是空的**：空串会照样登记成任务，等 worker 跑到第一步才由
   ``receive_dialogue`` 报「对话文本为空」。提交那一口回 200 + ``status=queued``，查结果
   才是 ``failed``。模型确实没被打，但调用方按成功分支解析，看不出是自己没传正文。
   现在和接口一同一把尺子：拦在登记之前，任务行都不写。
"""
import os
import sys
import unittest
from unittest import mock

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from tests.alarm_api_test import _AlarmBase, _Scripted  # noqa: E402

from common import error_codes as ec  # noqa: E402
from common import task_repo  # noqa: E402

#: 一句能跑通标签提取的最小对话（形状对得上，内容不重要 —— 这一层不看内容）。
DIALOG = "客户：我想看看GL8，预算二十多万。\n员工：您要看燃油的还是新能源的？"


class IntentBoundShapeTest(unittest.TestCase):
    """配置链路入口那一格的尺子：数字只有一个出处，空值判据在接口层。"""

    def test_the_limit_has_one_source(self) -> None:
        from api.intent import MESSAGE_MAX_CHARS, IntentRequest

        field = IntentRequest.model_fields["message"]
        caps = [m.max_length for m in getattr(field, "metadata", [])
                if getattr(m, "max_length", None) is not None]
        mins = [m.min_length for m in getattr(field, "metadata", [])
                if getattr(m, "min_length", None) is not None]
        self.assertEqual(caps, [MESSAGE_MAX_CHARS],
                         f"max_length 该现读 MESSAGE_MAX_CHARS，实际 {caps}")
        self.assertEqual(mins, [1], "空值要靠 min_length 在接口层判掉")
        # 对客描述里那句上限也必须和尺子同一个数
        self.assertIn(f"最长 {MESSAGE_MAX_CHARS} 字", field.description or "")

    def test_blank_and_overlong_are_rejected_by_the_model_layer(self) -> None:
        from api.intent import MESSAGE_MAX_CHARS, IntentRequest

        for blank in ("", "   ", "\n\t ", "　 "):
            with self.assertRaises(Exception, msg=f"空白 {blank!r} 竟然过了"):
                IntentRequest(message=blank)
        with self.assertRaises(Exception):
            IntentRequest(message="晚" * (MESSAGE_MAX_CHARS + 1))
        # 边界值放行，别让「正好上限」成为一个说不清的拒绝
        self.assertEqual(IntentRequest(message="晚" * MESSAGE_MAX_CHARS).message,
                         "晚" * MESSAGE_MAX_CHARS)
        self.assertEqual(IntentRequest(message="晚上10点后有人进店提醒我").message,
                         "晚上10点后有人进店提醒我")


class TagsApiBoundTest(_AlarmBase):
    """``/api/ai/tags`` 的 ``text``：空值拦在登记之前，正常句照旧进流程。"""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        # 替的是最底下一层（真正发 HTTP 的那个函数），标签提取走
        # ``rules.chat_with_retry`` → ``llm_client.chat_completion``，所以桩打在这里
        # 才拦得住；``script_chat`` 那层是 alarm 专用的名字，盖不到标签这条链。
        self.chat = _Scripted("{}")
        p = mock.patch("common.llm_client.chat_completion", new=self.chat)
        self._patches.append(p)
        p.start()

    async def _rows(self) -> dict:
        return await task_repo.count_by_status()

    async def test_empty_dialogue_is_400_before_the_task_row(self) -> None:
        for blank in ("", "   ", "　 ", "\n  \t"):
            before = await self._rows()
            resp = await self.client.post("/api/ai/tags", json={"text": blank})
            self.assertEqual(resp.status_code, 400, f"text={blank!r} 竟然 {resp.status_code}")
            body = resp.json()
            self.assertEqual(body["code"], ec.FIELD_MISSING, body)
            self.assertIn("text", body["error"], f"原因里该出现对外字段名：{body['error']}")
            self.assertIn("不能为空", body["error"],
                          f"空串该说人话，不该吐「至少 1 个字符」：{body['error']}")
            self.assertNotIn("at least", body["error"],
                             f"框架那句英文不该出现在对客报文里：{body['error']}")
            self.assertEqual(await self._rows(), before,
                             f"text={blank!r} 被拒了却仍登记了任务行")
        self.assertEqual(self.chat.n, 0, "空对话拦在登记之前，一次模型都不该打")

    async def test_missing_text_is_still_400(self) -> None:
        resp = await self.client.post("/api/ai/tags", json={})
        self.assertEqual(resp.status_code, 400, resp.text)
        self.assertEqual(resp.json()["code"], ec.FIELD_MISSING)
        self.assertEqual(self.chat.n, 0)

    async def test_a_real_dialogue_still_gets_a_task(self) -> None:
        """反向闸：正常短句不许被这道新尺子挡掉。"""
        before = await self._rows()
        resp = await self.client.post("/api/ai/tags", json={"text": DIALOG})
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertTrue(body.get("ok"), body)
        self.assertEqual(body["data"]["status"], "queued", body)
        task_id = body["data"]["task_id"]
        self.assertTrue(task_id)
        self.assertNotEqual(await self._rows(), before, "这句话该留下一条任务")
        # 这条任务交给 worker 会拿假回答空跑 13 组，测完就地取消
        await self.client.post(f"/api/ai/tasks/{task_id}/cancel")


class ChatCompletionIsTheChokepointTest(unittest.TestCase):
    """文本调模型确实只有 ``llm_client.chat_completion`` 这一个出口（桩打对地方的前提）。"""

    def test_retry_paths_call_it_in_module(self) -> None:
        import inspect

        from common import llm_client as ll

        src = inspect.getsource(ll)
        self.assertIn("await chat_completion(", src,
                      "chat_with_retry 若改成别调 chat_completion，上面那层桩就拦不住了")
        self.assertTrue(callable(ll.chat_completion))


if __name__ == "__main__":
    unittest.main(verbosity=2)
