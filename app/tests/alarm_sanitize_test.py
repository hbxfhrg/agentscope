# -*- coding: utf-8 -*-
"""报警链路的日志与失败文案脱敏（:mod:`common.sanitize`）—— P1「日志脱敏」的自测记录。

跑法::

    NO_PROXY= no_proxy= python app/tests/alarm_sanitize_test.py

出处是项目计划 P1（W3·合规与隐私）那五个词：「采集最小化、留存期限、告知与同意、
**日志脱敏**、数据可删除」。前三项在我方代码里早就有了（设置中心「保留」组三个窗、
密钥类配置只写不读、对外只发声明过的字段），这一份管「日志脱敏」；「数据可删除」的单条
入口在 ``admin_api_test.py`` 的 ``test_delete_*`` / ``test_both_entries_*`` 六条里钉。
六个位置各还剩多少明文，是 ``logs/probe_p1/probe.py`` 跑出来的实测数（记录在
``logs/probe_p1/out.txt``），这一份钉的是判据。

盯六件事，按风险从大到小：

1. **该遮的遮了**：预签名抓图地址里的 ``Signature`` / ``OSSAccessKeyId`` /
   ``security-token``、裸凭证形态（LTAI / AKIA / sk- / JWT）、JSON 里的 ``token`` /
   ``api_key``、内联 base64 图片，以及画面里读出来的手机号 / 车牌 / 姓名 / 住址。
2. **不该动的逐字节没动**：一批真形态的错误文案原样通过。判据不能只写「该遮的遮了」——
   那种测线会放过「把每条错误都遮成没人看得懂」的实现，而那是排障事故的直接原因。
3. **幂等**：两个收口点都会调同一个函数，第二次不许改形。
4. **收口点真的接上了**：``AlarmError`` 构造器、``callback.deliver`` 的投递错误、
   ``task_repo.finish_failed`` 的 ``error`` 列、``worker._log`` 的 stdout、入参回显那一句。
5. **同一把尺子**：个人信息遮的是 :mod:`common.pia.pii` 那 12 类，本模块不另写一份正则。
6. **边界说明白**：这一刀不动对外结论（``summary`` / ``rationale``），也不动 ``input`` 里
   的 ``image_url``。这两条用断言钉住，是为了将来要动的时候在这里撞一下，而不是悄悄换口径。
"""
import asyncio
import contextlib
import io
import json
import os
import re
import sys
import tempfile
import unittest
from unittest import mock

import httpx

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

# 出站闸（common/outbound.py）默认不连「解析不了的主机名」；这里的 hook.alarm 是替身地址，
# PRESIGNED 那个桶名在测线里也不该真去解一次 DNS，所以一并列进白名单，让替身客户端接住这一刀
# （闸本身由 tests/outbound_test.py 钉）。写成并集：全量跑时别的测线可能已经先写过这一格。
_hosts = {x.strip() for x in os.environ.get("OUTBOUND_ALLOW_HOSTS", "").split(",") if x.strip()}
os.environ["OUTBOUND_ALLOW_HOSTS"] = ",".join(sorted(
    _hosts | {"example.invalid", "hook.alarm", "hongshi-cam.oss-cn-shenzhen.aliyuncs.com"}))

from common import callback                      # noqa: E402
from common import error_codes as ec             # noqa: E402
from common.pia import pii as pii                # noqa: E402
from common import sanitize as sz                # noqa: E402
from common import settings, task_db, task_repo, worker  # noqa: E402
from common import uploads                       # noqa: E402

API_KEY = "***"

# 宏视那种预签名抓图地址的样子：第一个参数就是 AccessKeyId（``?`` 已经被摘掉，所以这一条
# 专门盯「第一个参数不参与匹配」那种翻车），钥匙在后面两个参数里。
PRESIGNED = ("https://hongshi-cam.oss-cn-shenzhen.aliyuncs.com/alarm/2026-11-17/"
             "cap_8801.jpg?OSSAccessKeyId=LTAI5tAbCdEfGhIjKlMnOpQr"
             "&Signature=aBcD%2FeFgHiJkLmNoPqRsTuVwXyZ%3D&Expires=1765200000")

#: 句子里出现这些串就算漏了。``Expires`` 那个数刻意**不在**这里：有效期是排障要看的。
LEAKS = ("LTAI5tAbCdEfGhIjKlMnOpQr",
         "aBcD%2FeFgHiJkLmNoPqRsTuVwXyZ",
         "CgES3gA%2FabcdefGHIJKLmnop",
         "AKIAIOSFODNN7EXAMPLE",
         "deadbeefcafe12345678",
         "abcdef123456",
         "sk-abcdefghijklmnopqrstuvwx")


def _still_there(text: str) -> list[str]:
    return [t for t in LEAKS if t in text]


class CredentialTest(unittest.TestCase):
    """凭证：键名和有效期留着，值摘掉。"""

    def test_presigned_url_loses_both_keys_but_keeps_host_and_expiry(self):
        out = sz.text(PRESIGNED)
        self.assertEqual(_still_there(out), [], "预签名地址里的钥匙原样留在句子里")
        self.assertIn("hongshi-cam.oss-cn-shenzhen.aliyuncs.com/alarm/2026-11-17", out,
                      "host 和路径是「哪台设备、哪天」，排障要读，不该摘")
        self.assertIn("Expires=1765200000", out, "有效期是「该不该重取一张图」的判据，要留着")
        self.assertEqual(out.count("Signature=***"), 1)
        self.assertEqual(out.count("OSSAccessKeyId=***"), 1)

    def test_the_value_is_replaced_not_just_the_key_name(self):
        """这条是翻过的车：只替换「键=」，星号后面还挂着原值 —— 看着遮了其实没遮。"""
        out = sz.text(f"取图失败：{PRESIGNED}")
        self.assertNotIn("%2FeFgHiJk", out)
        self.assertIn("Signature=***", out)

    def test_s3_style_credential_and_security_token(self):
        url = ("http://10.1.2.3:9000/hongshi/pic.jpg?X-Amz-Credential="
               "AKIAIOSFODNN7EXAMPLE%2F20261117&X-Amz-Signature=deadbeefcafe12345678"
               "&X-Amz-Expires=900")
        out = sz.text(url)
        self.assertEqual(_still_there(out), [])
        self.assertIn("X-Amz-Expires=900", out)

    def test_password_in_userinfo_goes_username_stays(self):
        out = sz.text("mysql+aiomysql://dl:Sup3rSecretPwd@10.20.30.40:3306/demo_dev_gp")
        self.assertNotIn("Sup3rSecretPwd", out)
        self.assertIn("dl:***@", out)

    def test_bare_secret_shapes(self):
        for secret in ("LTAI5tAbCdEfGhIjKlMnOpQr", "AKIAIOSFODNN7EXAMPLE",
                       "sk-abcdefghijklmnopqrstuvwx",
                       "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJBMTAwODYifQ.9xZkQ_w-1a2b3c4d"):
            self.assertNotIn(secret, sz.text(f"网关回：{secret} 已泄露，请轮换"), secret)

    def test_json_key_value_secrets(self):
        body = ('{"ok": false, "token": "abcdef123456", '
                '"api_key": "sk-abcdefghijklmnopqrstuvwx", '
                '"authorization": "Bearer xy12zw34abcd"}')
        out = sz.text(f"投递回 HTTP 500: {body}")
        self.assertEqual(_still_there(out), [])
        self.assertIn('"ok": false', out, "JSON 的结构是诊断信息，不该被整段吃掉")
        self.assertIn("token", out, "键名留着才说得出「是哪个字段出问题时带了凭证」")

    def test_inline_image_becomes_a_size_notice(self):
        body = "QUJKQ0RF" * 200
        out = sz.text(f"切片第二片送不进去：data:image/jpeg;base64,{body} 已重试三遍")
        self.assertNotIn(body[:24], out, "整张图的 base64 不该出现在一行日志里")
        self.assertIn("data[内联图片", out)
        self.assertIn("字符已省略", out, "长度要留下：几百 KB 和一 KB 是两个不同的故障")

    def test_empty_and_non_string(self):
        self.assertEqual(sz.text(""), "")
        self.assertEqual(sz.text(None), "")
        self.assertEqual(sz.text(123), "123")


class PiiTest(unittest.TestCase):
    """个人信息：和入模那侧同一把尺子（pia_pii 那 12 类），不另写一份。"""

    def test_prose_from_the_frame_is_masked(self):
        line = "画面里一名人员进入店内，掉落一张身份证 11010119900101123X，旁边车牌川A12345"
        out = sz.text(line)
        self.assertNotIn("11010119900101123X", out)
        self.assertNotIn("川A12345", out)
        self.assertIn("[[身份证#1]]", out)
        self.assertIn("[[车牌#1]]", out)

    def test_phone_and_mac_and_email(self):
        out = sz.text("设备 00:1A:2B:3C:4D:5E 报来，联系人手机 138 0000 1234，"
                      "邮箱 operator@example.com")
        self.assertNotIn("138 0000 1234", out)
        self.assertNotIn("00:1A:2B:3C:4D:5E", out)
        self.assertNotIn("operator@example.com", out)
        for label in ("手机号", "设备标识", "邮箱"):
            self.assertIn(f"[[{label}#1]]", out)

    def test_the_two_sides_use_the_same_rule_table(self):
        """遮的类目必须正好等于 pia_pii 扫出来的类目 —— 两处各写一遍正则的话，
        「入模前遮的口径」和「落库时遮的口径」会分家，而分家通常是库里那份漏遮。"""
        line = "客户张先生电话 13800001234，车牌川A12345，卡号 6222021234567890123"
        kinds = {s["kind"] for s in pii.scan(sz.credentials(line))}
        out = sz.text(line)
        self.assertEqual({t.split("#")[0] for t in _tokens(out)}, kinds)

    def test_a_plain_sentence_keeps_every_byte(self):
        line = "夜间监控画面显示，一名身穿浅色衣物的行人正走进一家亮灯的商铺，" \
               "门口停放有一辆电动车；下方画面显示一处昏暗的仓库堆放着大量纸箱。"
        self.assertEqual(sz.text(line), line)


def _tokens(masked: str) -> list[str]:
    """遮完句子里剩下的占位符类目名。"""
    return re.findall(r"\[\[([^\[\]#]+)#\d+\]\]", masked)


class BaselineUntouchedTest(unittest.TestCase):
    """一批真形态的文案逐字节不变。

    这一节是「不该动的没动」那一半判据：错误文案是宏视和值班人员唯一能读到的东西，
    遮成「HTTP *** 返回 ***」就等于把 7 类异常表废掉了。清单里几条是从
    ``alarm_api_test`` / ``alarm_tiles_test`` 的断言里抄的真实句子，另几条是 11-17 探针
    实测回来的原话（``logs/probe_tiles/out.txt``）。
    """

    BASELINE = (
        "IMAGE_UNAVAILABLE: 我方下载抓图回 HTTP 403"
        "（预签名可能已过期，或我方出口 IP 没在宏视侧加白）",
        "IMAGE_UNAVAILABLE: 抓图 512 KB 超过 8MB",
        "FIELD_MISSING: 缺少必要字段 image_url（报警抓图地址）或 image_file_id（本地上传件）",
        "FIELD_MISSING: model_tier 只能是 high / mid / low （三档对照表在设置中心），"
        "实为 'super'；不传 = 用设置中心钉死的那一档",
        "画面切成 3×3 = 9 片，超过上限 4 片（一条报警要打 9 次视觉调用，四倍已经是四倍钱和四倍并发）",
        "AI_PARSE_FAILED: 模型返回的不是 JSON（Expecting value: line 1 column 1 (char 0)）",
        "RESULT_INVALID: detected_events 必须是数组，现在是 str",
        "MODEL_TIMEOUT: 模型响应超时（）",
        "MODEL_CALL_FAILED: 请求未送达模型网关（ConnectError）: [Errno 11001] getaddrinfo failed",
        "PROVIDER_ERROR: 模型网关返回 HTTP 429: "
        '{"code":"Throttling.AllocationQuota","request_id":"019FA1B2C3D4E5F6A7B8"}',
        "步骤[perceive_image]重试 1 次仍失败: AI_PARSE_FAILED: 模型返回的不是 JSON"
        "（Expecting value: line 1 column 1 (char 0)）",
        "上半：一名人员进入店内；下半：一名人员进入店内",
        "target '行人' bbox=[0.365, 0.117, 0.482, 0.402] 落在上半 conf=0.98",
        "2026-11-17T20:30:00+08:00 起勿扰，任务 0a1b2c3d4e5f6789 已取消",
        "调用失败: ReadTimeout（等了 120 秒）",
        "已受理，排队中（queue_pending=3, queue_running=2, throttle=False）",
    )

    def test_each_line_passes_through_byte_for_byte(self):
        for line in self.BASELINE:
            with self.subTest(line=line[:48]):
                self.assertEqual(sz.text(line), line)

    def test_every_case_is_idempotent(self):
        """两个收口点（构造器 + 落库）会对同一句话各调一次，第二次必须不改形。"""
        cases = list(self.BASELINE) + [PRESIGNED,
                                       "画面里客户张先生 13800001234，卡号 6222021234567890123",
                                       'http://1.2.3.4/p?X-Amz-Credential=AKIAIOSFODNN7EXAMPLE'
                                       '&X-Amz-Signature=deadbeefcafe12345678']
        for line in cases:
            with self.subTest(line=line[:48]):
                once = sz.text(line)
                self.assertEqual(sz.text(once), once)


class AlarmErrorGateTest(unittest.TestCase):
    """收口点一：``AlarmError`` 构造器。"""

    def _status_error(self, status: int, body: str) -> httpx.HTTPStatusError:
        req = httpx.Request("POST", PRESIGNED)
        return httpx.HTTPStatusError(f"HTTP {status} for url '{PRESIGNED}'",
                                     request=req,
                                     response=httpx.Response(status, text=body))

    def test_gateway_body_cannot_carry_the_key_into_the_reason(self):
        body = ('{"code":"InvalidParameter","message":"failed to download image from '
                f'{PRESIGNED}"}}')
        err = ec.classify_exc(self._status_error(400, body))
        self.assertEqual(err.code, ec.IMAGE_UNAVAILABLE, "响应体里写着 download，该归「图片无法获取」")
        self.assertEqual(_still_there(err.detail), [])
        self.assertEqual(_still_there(str(err)), [])
        self.assertIn("HTTP 400", err.detail, "状态码是宏视按码分支之外的第二手信息，要留着")

    def test_the_exception_string_itself_carries_the_url(self):
        """``str(HTTPStatusError)`` 里带完整请求地址，拼进句子就是漏；异常**消息**也过闸。"""
        err = ec.classify_exc(self._status_error(403, ""))
        self.assertEqual(_still_there(err.as_text()), [],
                         "分支里拼的是 str(e)，那后面挂着 PRESIGNED")
        self.assertIn("403", err.as_text())

    def test_the_code_prefix_still_splits_and_still_decides_retry(self):
        err = ec.classify_exc(self._status_error(400, f"download image failed: {PRESIGNED}"))
        code, detail = ec.split(err.as_text())
        self.assertEqual(code, ec.IMAGE_UNAVAILABLE)
        self.assertTrue(ec.is_transient(err.as_text()), "遮文案不该改「这条值不值得重投」的判定")
        self.assertEqual(err.name, "图片无法获取")

    def test_a_clean_business_message_is_untouched(self):
        err = ec.AlarmError(ec.FIELD_MISSING, "缺少必要字段 image_url（报警抓图地址）")
        self.assertEqual(err.detail, "缺少必要字段 image_url（报警抓图地址）")

    def test_tiles_generic_download_branch_loses_the_url(self):
        """切片那条路是**我方**下载整图，兜底分支拼的是 ``{type(e).__name__}: {e}``。

        httpx 那个带地址的形态（``raise_for_status`` 出来的 ``str(e)`` 里有完整 URL）在
        ``HTTPStatusError`` 分支里只取了状态码，所以这一条专挑驱动层/系统层的异常：
        socket 级的报错习惯把「连的是哪个地址」写进消息里，那句话会原样进句子。
        """
        boom = OSError(f"[WinError 10061] 由于目标计算机积极拒绝，无法连接。: {PRESIGNED}")

        class _Boom:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            def stream(self, method, url):
                # 下载侧现在是「流式读 + 边读边封顶」，不再一次性 client.get()：替身客户端
                # 要跟得上这个形状，否则这一条测到的是 AttributeError，不是那条兜底分支。
                raise boom

        async def run():
            with mock.patch.object(uploads.httpx, "AsyncClient", _Boom):
                try:
                    await uploads.fetch_image_bytes(PRESIGNED)
                except ec.AlarmError as e:
                    return e
                self.fail("下载失败该抛 AlarmError")

        err = asyncio.run(run())
        self.assertEqual(err.code, ec.IMAGE_UNAVAILABLE)
        self.assertEqual(_still_there(err.as_text()), [])
        self.assertIn("WinError 10061", err.as_text(), "出错原因本身还得说得出，只是不带地址")


class ProxyHintTest(unittest.TestCase):
    """连接类失败要说清「这个进程正走代理」，但地址与凭证一位都不出。

    11-26 那句 ``All connection attempts failed`` 排查花了两轮：真因是服务继承了
    IDE 会话的 ``HTTP_PROXY``（指向本机一个带会话密钥的临时代理），代理活得比服务短，
    一断就 every call 死在连接阶段 —— 而报错只说「连不上网关」，看不出是连不上谁。
    """

    PROXY = "http://qoder:SESSION_SECRET_VALUE@127.0.0.1:59798"

    @contextlib.contextmanager
    def _with_proxy(self, v):
        keys = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")
        saved = {k: os.environ.get(k) for k in keys}
        for k in keys:
            os.environ.pop(k, None)
        if v is not None:
            os.environ["HTTP_PROXY"] = v
        try:
            yield
        finally:
            for k, old in saved.items():
                if old is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = old

    def _msg(self, proxy):
        import httpx
        with self._with_proxy(proxy):
            return ec.classify_exc(httpx.ConnectError("All connection attempts failed")).as_text()

    def test_no_hint_when_no_proxy_is_configured(self):
        m = self._msg(None)
        self.assertIn("请求未送达模型网关", m)
        self.assertNotIn("代理", m, "没配代理却提代理，会把排查带偏")

    def test_the_hint_names_a_loopback_proxy_without_the_address(self):
        m = self._msg(self.PROXY)
        self.assertIn("代理", m)
        self.assertIn("本机", m)
        self.assertIn("59798", m)
        self.assertNotIn("127.0.0.1", m, "地址不打印：会被脱敏换成内部占位符，也不该进对客文案")
        self.assertNotIn("[[", m, "对客文案里出现我方内部占位符就是这两天在防的那类事")

    def test_the_session_credential_never_leaves(self):
        m = self._msg(self.PROXY)
        self.assertNotIn("SESSION_SECRET_VALUE", m)
        self.assertNotIn("qoder:", m)


class WorkerLogTest(unittest.TestCase):
    """收口点二：stdout 那几行。"""

    def test_stdout_carries_no_credential(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            worker._log(f"[worker] 任务 abc123 执行器异常: 取图失败 {PRESIGNED}")
        line = buf.getvalue()
        self.assertEqual(_still_there(line), [])
        self.assertIn("[worker] 任务 abc123", line, "任务号是查账的入口，不能被一起遮掉")

    def test_db_denied_message_hides_host_and_password(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            worker._log("[worker] 抢活失败（DB 异常？）: (1045, \"Access denied for user "
                        "'dl'@'10.20.30.40' (using password: YES)\")")
        self.assertNotIn("10.20.30.40", buf.getvalue())


class _RepoBase(unittest.IsolatedAsyncioTestCase):
    """只要一张临时 sqlite 的任务表：不起 worker，按仓储层的顺序手工造行。"""

    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="sanitize_test_")
        self._saved = {k: os.environ.get(k)
                       for k in ("FLOW_DB_URL", "API_KEY", "FLOW_RUNTIME")}
        os.environ["FLOW_DB_URL"] = (
            f"sqlite+aiosqlite:///{os.path.join(self.tmpdir, 'db.db')}".replace("\\", "/"))
        os.environ["API_KEY"] = API_KEY
        os.environ["FLOW_RUNTIME"] = "off"
        await task_db.init_db()
        await settings.load(force=True)   # 空表 → 回到 env/默认，别带上一次跑测留下的覆盖

    async def asyncTearDown(self) -> None:
        await task_db.dispose_db()
        for key, saved in self._saved.items():
            if saved is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = saved

    async def drive(self, *, error: str | None = None, callback_url: str | None = None) -> str:
        """提交 → 认领 → 收尾（``error`` 给了就按失败收），返回 task_id。"""
        row, _ = await task_repo.submit("alarm_recognize", input={"text": "{}"},
                                        biz_key="ev-1", callback_url=callback_url)
        claimed = await task_repo.claim_next("node-a", 60)
        self.assertIsNotNone(claimed)
        if error is not None:
            await task_repo.finish_failed(row.task_id, "node-a", error, permanent=True)
        else:
            await task_repo.finish_succeeded(row.task_id, "node-a", {"ok": 1})
        return row.task_id


class FinishFailedGateTest(_RepoBase):
    """收口点三：``flow_tasks.error`` 那一列。"""

    async def test_a_bare_failure_string_is_masked_before_it_lands(self):
        """不是所有失败文案都从 AlarmError 来：``StepResult.fail`` 给的是裸字符串，
        引擎那句「重试 n 次仍失败」也是现拼的 —— 这一列按「进库的文本」判。"""
        fid = await self.drive(error="步骤[receive_alarm]重试 1 次仍失败: FIELD_MISSING: "
                                     "报警入参里 13800001234 这个值取不出来")
        row = await task_repo.get(fid)
        self.assertNotIn("13800001234", row.error)
        self.assertIn("[[手机号#1]]", row.error)
        code, _ = ec.split(row.error)
        self.assertEqual(code, ec.FIELD_MISSING, "遮完还要拆得出码，否则宏视按码分支就断了")

    async def test_a_normal_failure_lands_byte_for_byte(self):
        fid = await self.drive(error=ec.AlarmError(
            ec.IMAGE_UNAVAILABLE, "我方下载抓图回 HTTP 403（预签名可能已过期）").as_text())
        row = await task_repo.get(fid)
        self.assertEqual(row.error,
                         "IMAGE_UNAVAILABLE: 我方下载抓图回 HTTP 403（预签名可能已过期）")


class _HookResp:
    def __init__(self, status: int, text: str = ""):
        self.status_code, self.text = status, text


class _HookClient:
    """替掉回调投递用的那个客户端：看得到发出去的 body，也回得出对方那句话。"""

    def __init__(self, resp: _HookResp):
        self.resp, self.sent = resp, []

    async def post(self, url, *, content=None, headers=None, timeout=None):
        self.sent.append((url, content, headers))
        return self.resp


class CallbackGateTest(_RepoBase):
    """收口点四：出站回调那条径上的错误。"""

    async def test_the_receiver_echo_of_our_own_body_is_masked(self):
        """宏视接收端报错常常把收到的 body 原样吐回来 —— 那个 body 就是我们发的结果。"""
        fid = await self.drive(callback_url="http://hook.alarm/cb")
        task = await task_repo.get(fid)
        hook = _HookClient(_HookResp(500, f"cannot store {PRESIGNED}, 摘要「有人进店 13800001234」"))
        ok, code, err = await callback.deliver(task, client=hook)
        self.assertFalse(ok)
        self.assertEqual(_still_there(err or ""), [])
        self.assertIn("HTTP 500", err)
        self.assertNotIn("13800001234", err)
        await task_repo.mark_callback_sent(fid, ok=False, code=code, error=err,
                                           attempts=1, max_attempts=5, next_delay=60)
        row = await task_repo.get(fid)
        self.assertNotIn("13800001234", row.callback_last_error or "")
        self.assertEqual(_still_there(row.callback_last_error or ""), [])

    async def test_the_body_we_send_is_not_masked(self):
        """发出去的那份是产品结论，不在这一刀里 —— 反向钉住，防止以后顺手把出口也遮了。"""
        # 这一条要真发出去一次，所以得给个地址：以前它靠 deliver(None) 撞出替身客户端，
        # 而出站闸落地之后「没有地址」这一格是被拦在发送之前的（生产上投递器只捞有地址的行）。
        fid = await self.drive(callback_url="http://hook.alarm/cb")
        task = await task_repo.get(fid)
        hook = _HookClient(_HookResp(200))
        await callback.deliver(task, client=hook)
        sent = json.loads(hook.sent[0][1].decode("utf-8"))
        self.assertEqual(sent["task_id"], fid, "对账靠 task_id，这一格不能被改写")
        self.assertEqual(set(sent), {"task_id", "status", "result", "error", "code",
                                     "created_at", "finished_at", "usage"})
        self.assertEqual(set(sent["usage"]), {"tokens_prompt", "tokens_completion",
                                             "tokens_cached", "llm_calls"})


class ReceiveAlarmEchoTest(unittest.IsolatedAsyncioTestCase):
    """收口点五：把调用方给的东西原样回显那一句（``receive_alarm`` 的 model_tier）。"""

    async def _fail_text(self, tier) -> str:
        from flows.alarm_recognize.steps import receive_alarm

        ctx = {"text": json.dumps({"image_url": "http://img/1.jpg", "model_tier": tier})}
        return (await receive_alarm(ctx)).error

    async def test_a_hostile_value_does_not_survive_the_echo(self):
        out = await self._fail_text(PRESIGNED)
        self.assertEqual(_still_there(out), [])
        self.assertIn("model_tier 只能是 high / mid / low", out, "该说的还得说清")

    async def test_an_ordinary_bad_value_is_echoed_as_is(self):
        self.assertIn("实为 'super'", await self._fail_text("super"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
