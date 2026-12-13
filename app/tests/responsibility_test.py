"""R5 职责测线：把"谁越界"变成红测，而不是靠人记着。

12-13 他这句是根因：「该删的不删，指不定啥时又搞错了，一次次的转圈 —— 我觉得是功能职责
没画清。」职责表写在 `common/alarm_core` 文件头，但注释拦不住下一个人（也拦不住我）：
今天同一条「原因→结果状态」修了四轮，每轮都是往同一格提示词追加句子。所以这一组测线把
四条边界变成机器判据。

两条设计约定：

1. **棘轮**（能少不能多）：越界处今天还有存量（提示词里的程序行为叙述、方向判断的硬编码、
   中文正则尺子），一次性清完会把这轮改动撑爆。所以基线钉在**当前实测值**，任何新增当场红；
   每清一处就把基线往下调，直到归零。目标值写在每条断言旁边。
2. **只数结构，不数措辞**：判据是"这个 key 有没有人读""这行有没有写死方向"，不是"这句话
   写得好不好"—— 后者没有稳定答案，也不该由测线判。

跑法（项目根）：
    cd app/tests && python -m unittest responsibility_test
"""
import io
import os
import re
import sys
import unittest

_APP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP not in sys.path:
    sys.path.insert(0, _APP)

from common import alarm_core as core  # noqa: E402

NL = chr(10)


def _sources():
    """app 下非测试源码。测试里的引用不算消费者 —— 那会把死文案读成活的。"""
    out = {}
    for root, _dirs, files in os.walk(_APP):
        if "__pycache__" in root or os.path.basename(root) == "tests":
            continue
        for name in files:
            if name.endswith(".py"):
                path = os.path.join(root, name)
                with io.open(path, encoding="utf-8") as f:
                    out[path] = f.read()
    return out


class TableHasAConsumerTest(unittest.TestCase):
    """文案层的每一条句子必须有人读 —— 这条直接治「该删的不删」。

    判据是**出现次数 >= 2**：key 名在表里定义算 1 次，第二次必须来自真实读取处
    （`ui_text("k")` / 族映射 / 挂点表）。只出现 1 次 = 写在表里但从没上屏，
    它不会自己消失，下一次改动还会被当成现役文案读（12-13 那张流程图就被一个
    走不到的征询屏骗过一次）。
    """

    def _orphans(self, table, blob):
        out = []
        for key in table:
            n = len(re.findall(r"""['"]%s['"]""" % re.escape(key), blob))
            if n < 2:
                out.append(key)
        return out

    def test_ui_texts_all_have_a_consumer(self) -> None:
        blob = NL.join(_sources().values())
        self.assertEqual([], self._orphans(core.UI_TEXTS, blob))

    def test_reason_texts_all_have_a_consumer(self) -> None:
        blob = NL.join(_sources().values())
        self.assertEqual([], self._orphans(core.REASON_TEXTS, blob))


class PromptCarriesNoProgramNarrationTest(unittest.TestCase):
    """提示词正文里不该出现「程序会怎么做」和我方来历（目标：0，现在是棘轮）。

    这些句子对模型没有约束力，只会挤占正文预算 —— 而预算已经紧到"加一条规矩得先删一句"
    （12-13 那次 12k 正文只剩 47 字余量）。程序行为由代码负责，模型知道得越多，规则之间
    越容易互相压：今天 absent 一族 12 次丢写法，就是「supported=true 时这两格都给空」与
    通则互相压出来的。
    """

    PATTERN = re.compile("程序会|程序拿|测线|DEV|[0-9][0-9]-[0-9][0-9]")
    LIMIT = 12                      # 棘轮基线（12-13 实测：发给模型的正文里 12 处）

    def test_the_count_does_not_grow(self) -> None:
        from common import alarm_prompts as ap
        # 只数**发给模型的那份正文**：模块里的大写字符串常量才是提示词，
        # 文件里的 Python 注释是写给我们看的，不该算进这一格
        text = NL.join(v for n, v in vars(ap).items() if n.isupper() and isinstance(v, str))
        hits = self.PATTERN.findall(text)
        self.assertLessEqual(len(hits), self.LIMIT,
                             "提示词里又多了 %d 处程序叙述/来历（基线 %d）：先删再加" % (
                                 len(hits), self.LIMIT))


class OneSourceForDirectionTest(unittest.TestCase):
    """方向否决只能有一个出处：CAPABILITY 表（目标：<=1，现在是棘轮）。

    12-13 实测过这件事的代价：把否决权搬进表之后，路由那几处写死的 `if` 还在，
    表的 `ready` 没人读 —— 填错一格没人报红，方向相反的出路一路跑到客户屏上。
    """

    # 只数**用 in + 名单判方向**的行：CAPABILITY 表本身的键、值域枚举不算
    PATTERN = re.compile("in \([^\n]*?\"absent\"")
    LIMIT = 0                       # R2 已收口（12-13）：方向名单只存在于 CAPABILITY 表

    def test_the_count_does_not_grow(self) -> None:
        total, where = 0, []
        for path, text in _sources().items():
            # 注释里引用旧写法（"以前是 if direction in (...)"）不算出处 —— 只数代码行
            code = NL.join(ln for ln in text.split(NL) if not ln.strip().startswith("#"))
            n = len(self.PATTERN.findall(code))
            if n:
                total += n
                where.append("%s:%d" % (os.path.relpath(path, _APP), n))
        self.assertLessEqual(total, self.LIMIT,
                             "方向判断又多了硬编码出处（%s，基线 %d）：改 CAPABILITY 表" % (
                                 "、".join(where), self.LIMIT))


class SemanticWordListsStayClosedTest(unittest.TestCase):
    """代码层不许新增「用中文词判语义」的正则尺子（棘轮：只减不增）。

    他这条说过三次（「我给你讲了这么多例子，你不是又落成正则」）。现在这 48 条绝大多数是
    **形状**尺子（钟点、日期、词根、坐标写法、承诺禁用词），不是语义映射表 —— 这一格的
    作用是不让它继续长：新加一条中文正则就得同时说明它量的是哪种形状，并把基线往下调
    或把另一条清掉。
    """

    PATTERN = re.compile(r"re\.compile\(\s*[rR]?['\"][^'\"]*[一-鿿]")
    LIMIT = 48                      # 棘轮基线（12-13 实测）

    def test_no_new_chinese_regex_ruler(self) -> None:
        found = []
        for path, text in _sources().items():
            for m in self.PATTERN.finditer(text):
                line = text[:m.start()].count(NL) + 1
                found.append("%s:%d" % (os.path.relpath(path, _APP), line))
        self.assertLessEqual(len(found), self.LIMIT,
                             "中文正则尺子变多了（%d > %d）：%s" % (
                                 len(found), self.LIMIT, found[:8]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
