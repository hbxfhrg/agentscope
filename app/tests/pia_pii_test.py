# -*- coding: utf-8 -*-
"""``common.pia_pii`` 的离线断言。

这一层的失败形态都很安静，所以每条都要当场钉住：

1. **同一个人在一次任务里被换成两个假名** —— 一致性类的问题（「上述两处是不是同一
   名员工」）从此永远答不对，而且报告读起来一切正常。
2. **正则把「员工满意度」里的「满意」当姓名遮掉** —— 判断依据被吃掉，能力①和③会
   在下游表现为「模型没说」，没人往遮罩上想。
3. **18 位身份证被判成银行卡** —— 报告里凭空多出一张不存在的卡。
4. **回填排在校验之前** —— 出处明明是真的，因为多了两个汉字而被 :func:`pia_docs.locate`
   判成编造（这是本层最贵的一种错，所以留了一条串到 :mod:`common.pia_docs` 的测试）。
5. **映射表被顺手 ``str(vault)`` 写进留痕** —— ``__repr__`` 和 :func:`report` 都是
   「不回明文」的接口，改坏了没人报错。
6. **模型把占位符写成全角括号或吞掉 ``#1``** —— 认不下来时选择「原样留着 + 记账」，
   而不是删掉或瞎填。

真模型、真客户材料都不在这里；这里只保证「送出去的那份文本里没有个人信息」这件事
是可复现的。
"""
from __future__ import annotations

import os
import sys
import unittest

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from common import pia_docs as pd  # noqa: E402
from common import pia_pii as pp  # noqa: E402


class RecognizerTest(unittest.TestCase):
    """每类识别器各认各的，且一个位置只归一个类型。"""

    def _kind(self, text: str) -> str:
        got = pp.scan(text)
        self.assertEqual(len(got), 1, f"{text!r} 期望恰好一处命中，实得 {got}")
        return got[0]["kind"]

    def test_id_card_wins_over_bank_card(self):
        # 510100199001011234 同时是合法证号和「51 开头 19 位卡号」
        self.assertEqual(self._kind("身份证号 510100199001011234"), "身份证")

    def test_bank_card_still_recognised(self):
        for t in ("6222020000000000000", "4111111111111111", "5182123456789012"):
            self.assertEqual(self._kind(f"卡号：{t}"), "银行卡", t)

    def test_mobile_variants(self):
        for t in ("13812345678", "138-1234-5678", "138 1234 5678",
                  "+8613812345678", "＋86 138 1234 5678", "86-13812345678"):
            self.assertEqual(self._kind(f"电话{t}"), "手机号", t)

    def test_landline(self):
        self.assertEqual(self._kind("座机 010-12345678"), "座机")
        self.assertEqual(self._kind("028 87654321"), "座机")

    def test_email(self):
        self.assertEqual(self._kind("邮箱 zhang.san+pia@example.com.cn"), "邮箱")

    def test_mac_and_ip(self):
        self.assertEqual(self._kind("网卡 00:1A:2B:3C:4D:5E"), "设备标识")
        self.assertEqual(self._kind("终端 10.20.30.40 在线"), "IP地址")

    def test_plate(self):
        self.assertEqual(self._kind("川A12345"), "车牌")
        self.assertEqual(self._kind("渝AD1234D"), "车牌")

    def test_passport_and_other_cert(self):
        self.assertEqual(self._kind("护照号 E12345678"), "护照号")
        self.assertEqual(self._kind("旧证 510100900101123"), "证件号")

    def test_label_driven_name(self):
        for t in ("联系人：张三", "负责人 李四", "申请人、王五", "姓名:赵六"):
            self.assertEqual(self._kind(t), "姓名", t)

    def test_name_does_not_eat_ordinary_words(self):
        """「员工满意度」「联系人所在部门」这类没有分隔符的写法不算姓名。

        宁可漏遮一个「申请人张三」，也不要吃掉判断依据 —— 漏遮的下游是「材料里还有个
        名字」，错遮的下游是「模型没答上来」，后者查不出来。
        """
        for t in ("员工满意度调查结果", "联系人所在部门为研发中心", "用户画像分析"):
            self.assertEqual([h for h in pp.scan(t) if h["kind"] == "姓名"], [], t)

    def test_extras_beat_regex_for_a_real_name(self):
        # 正则认不出没有标签的四字名，但表单字段知道它是姓名
        v = pp.Vault()
        out = pp.mask_text("经办人欧阳卓尔于今日提交", v, extras=[("姓名", "欧阳卓尔")])
        self.assertEqual(out, "经办人[[姓名#1]]于今日提交")
        self.assertEqual(v.value_of("[[姓名#1]]"), "欧阳卓尔")

    def test_bare_prose_name_is_left_for_extras_to_catch(self):
        """叙述里裸出现的姓名遮不住 —— 这一条是「调用方必须传 extras」的证据，不是 bug。

        百家姓正则会把「方便的话」这种判断依据一起吃掉，所以宁可不认；流程侧要送模型前
        把表单里的姓名类字段传进 ``extras``，:func:`scan` 负责让人看到还剩多少没遮。
        """
        self.assertEqual(pp.scan("员工张三于今日提交了申请"), [])
        v = pp.Vault()
        self.assertEqual(
            pp.mask_text("员工张三于今日提交了申请", v, extras=[("姓名", "张三")]),
            "员工[[姓名#1]]于今日提交了申请")

    def test_doorplate_address_masked_city_only_not(self):
        self.assertEqual(self._kind("住成都市高新区天府大道100号3栋2单元401"), "住址")
        self.assertEqual(pp.scan("现居住于上海市"), [])

    def test_dates_and_demographics_untouched(self):
        """日期、性别、民族、学历、岗位是判断输入，不是隐私泄漏面。"""
        for t in ("出生日期 1990-01-01", "2024.05.01 至 2024.11.01",
                  "性别男，汉族，本科学历，岗位为产品经理",
                  "处理时长 6 个月，涉及 12 人"):
            self.assertEqual(pp.scan(t), [], t)

    def test_empty_and_none(self):
        self.assertEqual(pp.scan(""), [])
        self.assertEqual(pp.mask_text("", pp.Vault()), "")
        self.assertEqual(pp.mask_text(None, pp.Vault()), "")


class VaultTest(unittest.TestCase):
    """占位符的稳定性与账目。"""

    def test_same_value_same_token_distinct_values_numbered_by_appearance(self):
        v = pp.Vault()
        out = pp.mask_text("张三的电话是13812345678；张三的邮箱是lisi@example.com",
                           v, extras=[("姓名", "张三")])
        self.assertEqual(out, "[[姓名#1]]的电话是[[手机号#1]]；[[姓名#1]]的邮箱是[[邮箱#1]]")
        self.assertEqual(v.count, 3, "两个号码 + 一个姓名 = 三个不同取值")
        self.assertEqual(v.report()["occurrences"], 4, "姓名算了两次")
        self.assertEqual(v.report()["by_type"], {"姓名": 1, "手机号": 1, "邮箱": 1})

    def test_kind_is_case_insensitive_but_value_keeps_original(self):
        v = pp.Vault()
        self.assertEqual(v.token("邮箱", "Lisa@Example.com"), "[[邮箱#1]]")
        self.assertEqual(v.token("邮箱", "lisa@example.com"), "[[邮箱#1]]")
        self.assertEqual(v.value_of("[[邮箱#1]]"), "Lisa@Example.com")

    def test_empty_value_yields_no_token(self):
        v = pp.Vault()
        self.assertEqual(v.token("姓名", "  "), "")
        self.assertEqual(v.count, 0)

    def test_report_has_types_and_counts_only(self):
        v = pp.Vault()
        pp.mask_text("联系人：张三 13812345678 510100199001011234 "
                     "住北京市朝阳区建国路1号", v)
        rep = v.report()
        self.assertEqual(rep["masked"], 4)
        self.assertEqual(set(rep["by_type"]), {"姓名", "手机号", "身份证", "住址"})
        for s in (str(rep), repr(v)):
            for secret in ("张三", "13812345678", "510100199001011234", "建国路"):
                self.assertNotIn(secret, s)
        self.assertIn("不落库", rep["note"])

    def test_repr_does_not_leak(self):
        v = pp.Vault()
        v.token("姓名", "张三")
        self.assertEqual(repr(v), "<Vault masked=1 occurrences=1>")

    def test_unknown_kind_uses_its_own_label(self):
        v = pp.Vault()
        self.assertEqual(v.token("工号", "A00123"), "[[工号#1]]")


class RoundTripTest(unittest.TestCase):
    """遮出去、收回来，以及收不回来时怎么办。"""

    def test_round_trip(self):
        v = pp.Vault()
        body = "联系人：张三，手机13812345678，邮箱 zhang@example.com"
        masked = pp.mask_text(body, v)
        self.assertNotIn("张三", masked)
        self.assertEqual(pp.unmask(masked, v), body)
        self.assertEqual(v.restored, 3)

    def test_full_width_brackets_and_missing_seq_still_restore(self):
        v = pp.Vault()
        v.token("手机号", "13812345678")
        for t in ("〔手机号#1〕", "【手机号#1】】", "[[手机号]]"):
            self.assertEqual(pp.unmask(f"见 {t} 处", v), "见 13812345678 处", t)
        # 单层方括号不在本层的语法里：那是模型引用编号的写法，认下来会把它一起吃掉
        self.assertEqual(pp.strip_tokens("见 [1] 与 【2024】条目"), "见 [1] 与 【2024】条目")

    def test_unknown_token_left_in_place_and_recorded(self):
        v = pp.Vault()
        out = pp.unmask("见 [[姓名#9]] 的说明", v)
        self.assertEqual(out, "见 [[姓名#9]] 的说明", "删掉会让句子读起来像模型本来就那么写")
        self.assertEqual(v.unresolved, ["[[姓名#9]]"])
        self.assertEqual(v.report()["unresolved"], ["[[姓名#9]]"])
        pp.unmask("[[姓名#9]]", v)
        self.assertEqual(len(v.unresolved), 1, "同一处只记一次")

    def test_unmask_answer_walks_the_payload_not_its_keys(self):
        v = pp.Vault()
        v.token("姓名", "张三")
        payload = {"答案": [{"问": "12", "值": "申请人[[姓名#1]]签字", "空": None}],
                   "计数": 3, "标志": True}
        out = pp.unmask_answer(payload, v)
        self.assertEqual(out["答案"][0]["值"], "申请人张三签字")
        self.assertEqual(out["答案"][0]["问"], "12")
        self.assertIsNone(out["答案"][0]["空"])
        self.assertEqual(out["计数"], 3)
        self.assertIs(out["标志"], True)

    def test_strip_tokens_is_for_existence_checks(self):
        self.assertEqual(pp.strip_tokens("手机号[[手机号#1]]已填"), "手机号已填")
        self.assertTrue(pp.looks_masked("结论：[[身份证#2]]"))
        self.assertFalse(pp.looks_masked("结论：已填"))


class DocMaskTest(unittest.TestCase):
    """整份片段表假名化，以及「校验在假名空间做」这条顺序。"""

    EXTRA = [("姓名", "张三")]      # 表单里已知的那个名字，由调用方带进来

    @staticmethod
    def _doc() -> dict:
        return pd.parse(
            ("本次拟处理员工张三的人脸信息，联系电话 13812345678，"
             "采集设备为终端 10.20.30.40。\n\n"
             "张三已于 2024-05-01 单独同意，同意书编号 GR-2024-0117。\n").encode("utf-8"),
            "张三-评估说明.txt",
        )

    def test_text_name_and_merged_loc_all_masked(self):
        v = pp.Vault()
        m = pp.mask_doc(self._doc(), v, extras=self.EXTRA)
        self.assertEqual(m["name"], "[[姓名#1]]-评估说明.txt", "文件名里挂着姓名等于没遮")
        for s in m["segments"]:
            self.assertNotIn("张三", s["text"] + s["loc"])
            self.assertNotIn("13812345678", s["text"])
        merged = pd.merge([m])
        self.assertIn("[[姓名#1]]-评估说明.txt · 第 1 行", merged["segments"][0]["loc"])
        self.assertTrue(m["masked"])
        self.assertEqual(m["pii"]["masked"], v.count)

    def test_shape_survives_so_downstream_keys_are_safe(self):
        v = pp.Vault()
        origin, m = self._doc(), pp.mask_doc(self._doc(), v, extras=self.EXTRA)
        self.assertEqual(set(origin) | {"masked", "pii"}, set(m))
        self.assertEqual(len(origin["segments"]), len(m["segments"]))
        for a, b in zip(origin["segments"], m["segments"]):
            self.assertEqual(set(a), set(b))
            self.assertEqual(a["type"], b["type"])
        self.assertEqual(origin["chars"], m["chars"], "原对象没被就地改掉")

    def test_evidence_verified_in_masked_space_then_unmasked(self):
        """模型在假名空间里抄的那句，必须在假名空间里判逐字。"""
        v = pp.Vault()
        m = pp.mask_doc(self._doc(), v, extras=self.EXTRA)
        quote = "本次拟处理员工[[姓名#1]]的人脸信息，联系电话 [[手机号#1]]"
        out = pd.locate(m, quote)
        self.assertTrue(out["found"], out["note"])
        self.assertEqual(out["how"], "逐字")
        self.assertIn("[[IP地址#1]]", m["segments"][0]["text"], "机器地址也是标识符")
        self.assertIn("2024-05-01", m["segments"][1]["text"], "日期留看：它本身是判断依据")

    def test_the_same_quote_fails_once_backfilled(self):
        """回填后再校验就会出现「出处明明是真的，因为多了两个汉字而被判成编造」。"""
        v = pp.Vault()
        m = pp.mask_doc(self._doc(), v, extras=self.EXTRA)
        filled = pp.unmask("本次拟处理员工[[姓名#1]]的人脸信息，联系电话[[手机号#1]]", v)
        self.assertEqual(filled, "本次拟处理员工张三的人脸信息，联系电话13812345678")
        self.assertTrue(pd.locate(self._doc(), filled)["found"], "同空间才是逐字")
        self.assertFalse(pd.locate(m, filled)["found"], "拿回填后的明文去比遮过的片段表就黄了")

    def test_merged_docs_keep_provenance_without_plaintext(self):
        v = pp.Vault()
        a = pp.mask_doc(self._doc(), v, extras=self.EXTRA)
        b = pp.mask_doc(pd.parse("负责人：李四 13800001111".encode("utf-8"), "负责人.txt"), v)
        merged = pd.merge([a, b])
        body = pd.flat_text(merged)
        self.assertNotIn("张三", body)
        self.assertNotIn("李四", body)
        self.assertIn("负责人.txt", merged["segments"][-1]["loc"])
        self.assertEqual(v.report()["by_type"], {"姓名": 2, "手机号": 2, "IP地址": 1},
                         "合集里同一个人还是同一个假名，跨文件也只有一个号")

    def test_unreadable_doc_still_maskable(self):
        v = pp.Vault()
        out = pp.mask_doc(pd._doc("张三-台账.xlsx", "xlsx", pd.VIA_NONE), v,
                          extras=self.EXTRA)
        self.assertEqual(out["segments"], [])
        self.assertEqual(out["name"], "[[姓名#1]]-台账.xlsx")


if __name__ == "__main__":
    unittest.main()
