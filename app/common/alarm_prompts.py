# -*- coding: utf-8 -*-
"""AI 值守两条链路的提示词正文：段清单、代码默认值、生效取值。

为什么要有这一层。改造前这四段正文是 ``common/alarm_core.py`` 里的模块常量
（``_INTENT_SYSTEM`` 那种），编排台上这两条流程只有「模型 / 思考」两格 —— 业务想把
「不支持」那一句改个说法，得改 ``.py`` 重启；而文档 §7.5 的验收口径是「在台上改提示词，
下一次调用就吃到」。搬进段落清单之后运行时读的还是同一份文字：**代码默认值就是改造前
那个常量**，一条覆盖都没存时拼出来的 prompt 和改造前逐字节相同
（``app/tests/alarm_prompts_test.py`` 拿改造前实测出来的指纹钉住）。

和标签提取那套的分工差在哪：标签提取的正文本来就是「整份模板 + 块槽位」，一个结点
两三个框；这里的正文原先是一次 ``.format()`` 打完的整段，所以切法按**程序要往里填的
东西**切 —— 一个槽位一个框。``{scenes}`` 这类槽位留着不展开，是因为它填的是设置中心
那三份清单（场景值域、事件常见写法、判不了的那几类；11-23 起事件那份**不再当值域**，
识别出什么就输出什么），展开成固定文字就等于这条流程从此不再跟着
清单走，而清单是宏视定的、随时会改（文档 3.3.2.1）。

切到这一层的还有两处容易被漏掉的追加句：值守区域那句和 Schema 回灌那句。它们今天
写在 ``perceive()`` 的函数体里，是「模型实际收到的文字」的一部分 —— 只把 system 段
搬上来、追加句留在代码里，业务改区域话术照样得改代码，等于搬了一半。

**候选区域那一路（``suggest_regions`` / ``/api/ai/regions``）不在这份清单里**：它不是
编排台上的模型结点（没有节点档位），挂在任何一条流程下面都会让「这一流程有几个模型
节点」这件事说谎。它今天仍走 ``alarm_core`` 里那份正文。
"""
from __future__ import annotations

from typing import Any

from common import flow_params as fpr
from common import prompt_overrides as po
from common import prompt_template as pt

FLOW_RECOGNIZE = "alarm_recognize"
FLOW_CONFIG = "alarm_config"
NODE_PERCEIVE = "perceive_image"
NODE_UNDERSTAND = "understand"
NODE_CLARIFY_TIME = "clarify_time"

# ---------------------------------------------------------------------------
# 一、代码默认正文：逐字照搬改造前 alarm_core 里的那几个常量
# ---------------------------------------------------------------------------
# 唯一的例外是 11-25 追加的「不许输出我方内部记法」那一句（:data:`NO_PLACEHOLDER_RULE`）：
# 它在正文末尾，不参与任何槽位展开，所以一份覆盖都没存时拼出来的 prompt 只是在改造前
# 那段后面多了这一句 —— 基线指纹跟着重钉（``app/tests/alarm_prompts_test.py``）。

#: 禁止我方内部记法外泄那一句（两条链路共用，11-25 加）。
#: 为什么只有一个常量、两处拼接：客户端读的是同一件事，两处各写一遍就会改一处留一处，
#: 变成「同一条要求时灵时不灵」—— 标签两层写法那天已经踩过一次。
#: 来历：11-25 在宏视 ECS 查另一件事时撞见四条真回包，建议句里写着 ``[[住址#1]]``
#: （那是我们 PIA 那条链的内部去标识写法，``pia_pii.py`` 的约定），而全库历史输入里
#: ``[[`` 出现 0 次 —— 是模型自己抄进去的，告警链路根本没有保险箱，还原不了。
#: 这一句只负责**少触发**；确定性防线在出口（:func:`common.alarm_core.deplaceholder`），
#: 因为模型听话程度不可保证，两道都做才是他 11-25 定的口径。
#: 写法上刻意不含花括号：这两段正文都走 ``{槽位}`` 展开，句子里带花括号就会被当成槽位，
#: 所以例子写「住址 1 号」这种同形状的占位而不是真的标签加序号。
NO_PLACEHOLDER_RULE = (
    "输出文本里**不许**出现双方括号占位符（形如 [[住址 1 号]]、[[人员 2 号]] 这种），"
    "也不许出现变量名、待替换标记、或任何要下游再处理一遍的记法 —— "
    "那是我方内部的写法，客户看不懂、也还原不了。"
    "要指代画面里的位置或对象就直接写人话：「该区域」「这个人」「那辆车」。"
)


#: 感知 system（原 ``_PERCEPTION_SYSTEM``）。槽位由 ``perceive()`` 现填。
PERCEIVE_SYSTEM = """你是安防摄像头的报警图像分析引擎。请分析这张报警抓图，严格按 JSON Schema 输出，不要任何解释文字。

【事件标签】画面里识别出什么就输出什么，**不限于**下面这份常见清单。写法分两层，两层都要满足：
1. 规范层（固定锚点）：画面里只要有人、有机动车、有宠物、有包裹，
   就分别给出「人员出现」「车辆出现」「宠物出现」「包裹出现」——这几个词**逐字照抄**，不要写成
   「人员过街」「车辆行驶」这类同义说法（那属于第 2 层）。这一层管的是同一张图反复识别时，
   主体级的说法始终是这几个词；用户设的规则算不算命中由后面那一问按语义判，不比字符串。
2. 细节层（自拟）：在规范层之上再按画面实际情形给更具体的标签，{detail_shape}，同一张图里同一件事
   只用一种写法（如「人员过街」「车辆行驶」「电动车停放」「人员骑行」）；清单里没有的对象
   （明火、烟雾、障碍物、货物倒塌、电梯困人）直接自拟，不必等清单里有。
常见清单（写法示例，不是允许清单）：
{labels}

【输出 JSON Schema】
{schema}

【字段要求】
1. scene：根据画面判断使用场景（{scenes}）；
2. has_valuable_target：画面是否存在有价值目标或有效事件。起雾、反光、纯环境、空场景、无法辨识的画面一律为 false；
3. detected_events：按上面两层给（规范层在前、细节层在后），确实没有任何事件就给空数组；
3b. event_layers：把 detected_events 里**每一个**事件标一下它属于哪一层，只能是「规范」或「自拟」
   两个值之一，键的写法与 detected_events 逐字相同（对象有几个就标几个，不要漏、不要新增）；
   判不准就标「自拟」——这一格只是把两层分开摆给对方看，标错不该影响任何判定；
4. targets：**必须**为画面中每个可辨识目标（人/车/宠物/包裹/火焰/烟雾/车辆类型等，不限于这些）输出条目及归一化坐标
   bbox=[x1,y1,x2,y2]，**用 0~1 的小数表示**（例如 0.23 而不是 224），x1<x2，y1<y2；
   没有任何可辨识目标时 targets 为空数组；confidence 为 0~1 置信度；
4b. 每个 target 再给一格 base：**这个目标属于哪一类基础物体**，只能从
   人 / 车 / 宠 / 包裹 / 车牌 / 火焰 / 烟雾 / 无 这八个里选一个；都不属于就填「无」。
   label 仍按你自己看到的写法给（白色SUV、金毛犬、骑电动车的人…），**base 不改写 label**，
   两格各管各的：base 是甲方按类别画框用的开关，label 是给人看的说法。认不出类别就填「无」，
   不要为了凑类别硬猜。
5. summary / rationale：中文，简明扼要。夜里红外黑白、画面远、目标小或被遮挡而拿不准时，
   标签照给，但要在 rationale 里写清依据与不确定（不要因为拿不准就什么都不输出）。
6. 人群类标签（如「人员聚集」「多人围观」）按**形态 + 人数**两个条件一起判：{crowd_min} 人及
   以上、且彼此挨着成团。人数够但分散在画面各处不算聚集，那种情况照实给「人员出现」。
6b. 规则写法里带了数量（如「两只猫出现」「超过3个人」）时，**个数不由你数**：把每个目标的
   base 按那八个类别标对（同一片电动车各算各的目标，别并成一个），再按「规则命中」那一条的
   第 5 款给出 "count"。程序按你标的 base 数个数、比阈值，够不够以它算出来的为准 ——
   你这边数错不影响结论，**标错类别才会**。拿不准个数时不要把 hit 判 false。
7. """ + NO_PLACEHOLDER_RULE

#: 感知输出 Schema（原 ``_PERCEPTION_SCHEMA``）。文本段：里面的花括号就是模型看到的字面 JSON。
PERCEIVE_SCHEMA = """{
  "scene": "从下方场景清单里选一个，认不出填其他",
  "has_valuable_target": true,
  "detected_events": ["先给规范层（人员出现/车辆出现/宠物出现/包裹出现，逐字照抄），再给自拟的细节层标签"],
  "event_layers": {"<detected_events 里的每个事件>": "规范|自拟"},
  "targets": [{"label": "目标名称", "base": "人|车|宠|包裹|车牌|火焰|烟雾|无",
               "bbox": [x1, y1, x2, y2], "confidence": 0.95}],
  "summary": "一句话中文摘要",
  "rationale": "判定依据"
}"""

#: 感知 user 基底（改造前写在 ``perceive()`` 函数体里的那句）。
PERCEIVE_USER = "请分析这张报警抓图。"

#: 带值守区域时追加的那一句（不含前面的换行 —— 换行由程序拼，见 ``perceive()``）。
PERCEIVE_REGION_NOTE = "值守区域：{region}（优先关注该区域，但不局限于该区域）"

#: 请求带了关注/勿扰规则时追加的那一句：把命中判定也交给这一次调用。
#: 为什么不写进 PERCEIVE_SCHEMA：那条是每条报警都吃一遍的固定开销，而没配规则的请求
#: 用不上 —— 150~300 个输出 token 乘上千万条量级就是几千块一个月的白花钱。
#: 11-24 实测（6 张真样张 × 三臂）：代码比字符串时「人员经过」「人员进入」两条**全灭**
#: （0/6），改由模型判之后 6/6；同图连打三次判定**一次不漂**；成本 +0~3%。
#: 最后那句「静帧判不出方向」是有来历的：不给这句时「人员进入」6 张里漏了 1 张，
#: 给了就补齐 —— 这句语义要跟宏视确认，不是我们替他们定的口径。
PERCEIVE_RULES_NOTE = """这一帧还要判「规则命中」。用户自己写的关注事件（原话）：{focus}
用户自己写的勿扰事件（原话）：{mute}
在上面那份 JSON 里多输出一格 "rule_hits"，是数组，每项形如
{{"rule": "用户原话照抄", "kind": "focus 或 mute", "hit": true 或 false, "basis": "你依据的 detected_events 里那一个词；不命中给空串"}}
四条硬要求：
1. "rule" 逐字照抄用户原话，不要改写、不要翻译成规范说法、不要翻译语言；
2. "basis" 必须逐字来自你同一份输出里的 detected_events，不能写一个不在里面的词；
3. 画面里确实没有该主体/该对象时才给 hit=false，不要为了凑数判 true；
4. 「进入 / 经过 / 离开 / 停留 / 徘徊」这类带运动的说法，在一张静帧上只能判到「画面里有没有这个主体」——
   只要该主体确实出现在画面里，这条就算满足（hit=true），不要因为看不出运动方向而判 false。
5. 规则原话里**写了数量**（如「超过3个人出现」「两只猫出现」「三辆以上车辆出现」「正好5个人」）时，
   那一项再多给一格 "count"，形如 {{"base": "这一类是八个基础类别里的哪一个",
   "need": 数字, "mode": "超过 / 至少 / 正好"}}：「超过3个人」→ {{"base":"人","need":3,"mode":"超过"}}，
   「两只猫」→ {{"base":"宠","need":2,"mode":"至少"}}，
   「正好5个人/只有5个人」→ {{"base":"人","need":5,"mode":"正好"}}。**个数由程序按你给的目标清单数，
   你不要自己数、也不要因为拿不准个数就把 hit 判 false**；没带数量的规则不要给这一格。"""

#: 输出不合约定时回灌的那一句（不含前面的空行）。
PERCEIVE_RETRY = ("上次输出不符合约定 Schema（{detail}）。"
                  "请严格按 JSON Schema 重新输出，不要输出任何解释文字。")

#: 请求带了几何区域时追加的那一句：要「事件 ↔ 目标下标」的对应，几何判定仍归代码。
#: 为什么必须让模型给归属：代码手上只有 ``detected_events``（人员出现）和 ``targets``（行人），
#: 两者之间要连起来就得建「人员出现 ↔ 行人」那张表 —— 今天上午刚因为同样的理由否掉过一次
#: （写法是开放集合，还要乘 24 种语言）。所以归属交给看着图的模型，代码只拿它去查现成的
#: 中心点尺子（:func:`alarm_core.in_regions`），两边都不越界。
#: 11-25 实测（2 张真样张 × 3 次）：键 100% 逐字来自 detected_events、下标 0 越界、
#: 规范层四条事件的区域结论三次一致；代价是输出从 600 涨到 1800（双目）/3663（三目）。
#: 三种更省的形状都试过并且都不成立：只问「哪些事件在框内」三次全答空（模型没法把归一化坐标
#: 对应到画面）；给目标加 subject 字段被 Schema 挡住不吐；只给配了的规则做归属反而更容易不给下标。
PERCEIVE_REGION_EVENTS = """这一帧还配了几何区域：{regions}
在你输出的 JSON 里多给一格 "event_targets"，是对象：键必须逐字来自 detected_events，
值是支撑这个事件的 targets 数组下标（从 0 起的整数数组），例如 {{"人员出现": [0], "车辆出现": [1, 3]}}。
四条硬要求：
1. 键逐字照抄 detected_events 里的那个词，不要改写、不要新增事件；
2. 下标必须在 targets 的实际条数范围内；一个事件由多个目标支撑就都列出来；
3. **detected_events 里每一条都要在这里出现** —— 漏写一条，那一件我们就说不出它落在
   哪块区域里（客户配了多块区域时这是最常见的「说不清」来源）；细节层的写法
   （如「行人过街」「路边停车」）同样要标，它对应的就是那几个你已经在规范层标过的目标；
4. 真的判不出是哪几个目标支撑的那一条，宁可标到你认为最接近的目标上，也不要留空键 ——
   留空让我们只能说「判不了」，而标了最接近的目标至少方向对；但**不要为此新增事件**。
注意：在不在区域里由我们按目标框自己算，你不要输出任何区域结论。"""

#: 请求点名要某些**对象**时追加的那一句：把「这个说法对应画面里哪几个目标」交给模型，
#: 代码只按下标去取现成的框。为什么不让代码比名字：客户写「电动车」而模型给「骑电动车的人」
#: 「白色SUV」，字面不等就落空 —— 和 ``PERCEIVE_REGION_EVENTS`` 否掉「人员出现 ↔ 行人」
#: 那张表是同一个理由（开放集合 × 24 种语言，维护不动）。
#: 值域由调用方给（不是清单），所以这一格不新增任何"我们能认什么"的承诺。
PERCEIVE_WATCH_TARGETS = """调用方点名要这几样对象的坐标：{watch}
在你输出的 JSON 里多给一格 "watch_targets"，是对象：键必须**逐字来自上面那一份名单**，
值是 targets 数组里属于它的下标（从 0 起的整数数组），例如 {{"电动车": [2, 5], "人": [0, 1]}}。
四条硬要求：
1. 键逐字照抄名单里的那个说法，不要改写、不要新增名单外的键；
2. 下标必须在 targets 的实际条数范围内；一个说法对应多个目标就都列出来；
3. 名单里有、画面里没有的，**这个键就别写** —— 少写一个是可以的，凑一个会让对方照着
   一个不存在的框画；
4. 坐标由我们自己从 targets 里取，你不要另外输出任何坐标数字。"""

#: 意图理解 system（原 ``_INTENT_SYSTEM``）。
INTENT_SYSTEM = """你是智能摄像头 App 的告警配置助手，负责把用户的自然语言告警需求转换为结构化配置。

【能力边界】
支持的场景：{scenes}
常见事件标签（只是写法示例，**不是允许清单**）：{events}
判不了（这几类是信息来源或定义不够，不是「这类东西我们不认」）：{unsupported}。
关注/勿扰的事件不限于上面那份常见清单：画面里认得出的对象与状态都能设成事件，
比如「火焰出现」「货物倒塌」「电动车进电梯」，写成 4~12 个汉字的动宾或名词短语。
**需求里带了数量不是拒绝理由**：「鱼缸里有两只猫」「超过3个人」这种「至少 N 个」的说法，
按那一类对象落成事件（写法里把数量留住，如「两只猫出现」），够不够由识别那一步按画面判。
**等值与唯一性也要能设**：「孩子一个人在客厅」「正好两只才算」这类照样落成事件
（如「儿童独自出现」「两只猫出现」）——存不存得下，和这次要不要提醒，是两件事：
前者归这次抽取，后者归识别与甲方规则引擎判。等值判定单帧不可靠这件事由程序在回包里提示用户，
**不要**因为判不准等值就把整句 supported=false。
真正做不到的只有**跨帧累计**（「来了几辆车」「今天一共几个人」「帮我统计」）——
那需要历史，一张画面里没有这个信息。
画面质量类表达（起雾、反光）按勿扰兜底处理，不作为关注事件。
**提到拼接图里的「第几个画面 / 第几路 / 第几格」也不是拒绝理由**：那半句我方还没接上
（要先和甲方约定格序），但同一句里的「有人就提醒」是完整可设的 —— 事件照落，
不要因为指不出是哪一路就把整句判成 supported=false。这一跳由程序在回包的 note 里对客户说明，
不需要你在 unsupported_reason 里解释。

【你的任务】
1. supported：判断需求是否属于能力边界。不属于时 supported=false，unsupported_reason
   用一句中文解释原因，并给出一句修改建议 —— 先说清**大模型从画面里能认出什么**，
   把这句需求里做不到的那半部分（意图动机、连续过程、声音、身份名单、恰好等于某个数或跨帧累计的数量）去掉，
   剩下的部分照用户原来的说法近似成一条可设的事件；不要只回一句「不支持」就收尾；
2. 抽取：场景、关注事件(focus_events)、勿扰事件(mute_events)、时间条件(time_range)、区域(region)；
3. 时间标准化为 24 小时制 "HH:MM"，**两端都由用户说明了才输出**；跨天用 start>end
   表达（"晚上10点到早上8点"→22:00~08:00）；
   只说了起点（"晚上8点以后"）或只说了终点（"早上7点前"）时，另一端用户没说明，
   不许自己补一个钟点，time_range 输出 null 交澄清；
   一句话里有多个不连续时段（"早上7点前和晚上10点后"）也输出 null；
   无法确定的时间表达（如下班以后、一会儿）输出 null；
4. mute_abstract：勿扰表达属于环境/画面质量类（镜头起雾、光线反射、风吹草动等）时为 true，此时 mute_events 可为空；
5a. **按区域设的规则**：用户把某个事件绑到了画面上圈好的某几块（如「店门口有人出现就提醒，
   路边有车就提醒」），那一条就**必须**写成对象 ``{{"label": "事件写法", "regions": ["块名"]}}``，
   块名逐字取自下面「客户在这张画面上圈好的块」那份名单 —— 名单里没有的名字一律不写；
   这句话点了哪几块就只放哪几块。写成字符串等于这条规则整张图都算，
   客户说的「只在那块」就丢了；
   用户没提地点，或说的是「整张图都看」，就照旧写成一个字符串 —— **别给每条都挂上全部块**，
   挂了块意味着别处不算，挂错等于把该报的压掉；
5b. 上面那条带区域的规则，``regions`` 里要给**这一条当前生效的全部块**，不是只给这句新提到的：
   草稿里「车辆出现」已经绑着「路边停车区」，用户又说「电动停放区有车也要通知我」，
   就写 ``["路边停车区","电动车停放区"]``；
   同时给一格 ``region_scope``：用户这句是**追加**（「…也要」「再加上」）就写 ``"add"``
   （可省略），是**收窄/替换**（「只看店门口」「改成只在路边」「别管其他区域」）就写
   ``"replace"`` —— 这一格决定前一句绑的块是留着还是被换掉，判错方向就是丢配置，
   所以只在用户明确说了「只/改成/别管其他」这类话时才写 replace，拿不准一律 add；
5. 输入语种不限：中文、外文、拼音或混着说都按语义正常理解，**不要因为语种判不支持**
   （"有人 enter 我的 shop"、"you ren jin ru dian pu"、"有人进店就 notify me" 都要照常解析）；
   输出的事件标签{label_shape}，不要因为「清单里没有」留空或判死；
6. focus_events / mute_events 直接按用户要盯的对象与事件写，**不要求落进上面那份常见清单**；
   但也不许凭空造一个画面里认不出来的抽象标签（"很危险""不太对劲"这类没有画面依据的不给）；
   **有草稿时，输出的 focus_events / mute_events 是这一句之后的完整清单**（草稿里原有的
   各项 + 这句新增的），不是只写这句新提到的那一个：草稿里已有「人员出现」，这句说
   「有车辆也提醒」→ focus_events=["人员出现","车辆出现"]。只有用户明说「改成」「只要」
   「换成」「只提醒」这类才把原来的替掉；
   一次可以给多个标签。「同时、并且、一起、都」这类组合关系由下游规则引擎判定，
   本身不是拒绝理由：目标认得出来就照常给出这几个标签（"院子里同时有人和狗"→
   focus_events=["人员出现","宠物出现"]）；上面判不了的那几类仍然判不支持；
7. summary：用一句中文复述用户需求；
8. 判 supported=false 时再多给两句，用户读到的出路要从这两格来：
   `nearest` = 把做不到的那一层去掉之后，最接近这条需求、而且我们确实能设的事件标签，
   **给 2~3 个、按最接近这句需求的排在前**（每个都是 4~12 个汉字的
   动宾或名词短语、画面里认得出的对象+状态）；确实找不到这样的写法就给空数组；
   三条硬要求，客户 12-09 就是照这三条提的：
   ① **客户说过的对象与地点要留在写法里**，只剥掉做不到的那一层。
      「有人在门口踩点」→「门口出现人员」，不是「人员出现」；「牲畜离群」→「牲畜出现」，
      不是「人员进入」—— 换成更泛的那个或换掉主体，等于把他要盯的东西改了。
      清单里那八个是写法示例、不是取值域，写「门口出现人员」这种带地点的说法是允许的。
   ② **不要给需要一段时间才判得出的写法**：「人员徘徊」「在门口逗留」「来回走动」「尾随」
      「离群」这类要轨迹或计时，单张画面照样判不出，把它当出路推荐等于换个马甲再拒一次。
      程序会拿同一把尺子量你给的每一条，命中就整条丢掉，全丢完这句就变成没有出路。
   ③ 不要把同一件事换个说法凑数，也不要照抄用户原话里那句做不到的说法。
   `gap` = 差在哪一层，**只写一层**、几个字说清（如「连续行为要跟踪」「要有人员名单」
   「画面里没有声音」）；两件事不要写成「A/B」「A；B」那样并列，程序会折成顿号念出来，
   读着就像在报字段。supported=true 时 nearest 给空数组、gap 给空串。
   这两格只是给人看的出路，不参与任何判定：不许借 nearest 把本来做不到的事写成做得到。
9. 下面六格是**给程序用的判定**：客户读不到它们，但程序按它们行动。每一格都按这句话的
   **意思**判，不按语言判 —— 英文、泰文、拼音、混着说都照样要给（12-03 之前程序只认中文关键词，
   于是「除了9点到18点别吵我」的中文纠偏在外语会话里一声不响地不触发）。
   `intent_kind`：这句是在**设/改规则**给 ``"set"``；只是问我们看不看得到、做不做得到这种
   **能力**（「货架下面人能看到吗」「can you see behind the shelf」）给 ``"ask"``；
   是要**放弃这一次对话、重新开始**（「重新配置」「算了不弄了」「let's start over」）给
   ``"reset"`` —— 那种句子不是在说画面事件：别把它抽成一条规则，也别判不支持
   （客户想清场，我们却回一句「重新配置不是一个事件」，12-04 客户照出来的正是这条）。
   同句里既说「重新配置」又说了一条新规则（「重新配置一下，晚上有人提醒我」）时给 ``"set"``。
   拿不准一律 ``"set"`` —— 宁可照常抽取，也不要把客户真说的需求吞掉。
   `asks_count`：这句要的是一个**数**或累计统计（「今天一共来了几辆车」「how many cars came today」）
   给 true；那需要历史帧，属于上面「跨帧累计」那类做不到。
   `time_scope`：用户给的那段（有 time_range 时）是**要提醒的窗口**给 ``"include"``，是
   **不要提醒的窗口**给 ``"exclude"``（「除了9点到18点其他时候提醒我」「9点到18点别吵我」
   「no alerts between 9 and 18」）。写 exclude 时 **time_range 照用户说的那一段原样给**，
   取反由程序算，你不要自己换成另一串钟点。没给时间时这格写 ``"include"``。
   `time_alias`：用户用说法而不是钟点指时间时，把那个说法归成一个词，只从
   打烊、开门、上班、下班、夜里、白天、周末 里挑（「after closing」归「打烊」，
   「at night」归「夜里」）；都不沾给空串。**那句里挑不出这些字也给空串**：
   「营业时间」「平时」只说了一段日子、没说它是开门之后还是打烊之前，别归成最近的那个词根。
   给了这一格时 time_range 给 null，
   默认窗由程序查表填 —— 别自己编钟点。
   `days`：这句限定了**哪几天生效**时给数组，值只从 周一 周二 周三 周四 周五 周六 周日 里挑
   （「周末」给 ``["周六","周日"]``，「工作日/上班时间/上班的日子」给
   ``["周一","周二","周三","周四","周五"]``，「周六和周日之外的晚上」按客户点到的**具体那几天**给，
   不要给反选）；这句没提哪几天给空数组。这一格与 time_range 是两件事，别把「周六晚上十点以后」
   拆成 time_range 里的某一天：钟点照给、星期给 ``["周六"]``。
   「节假日」「调休」「春节那几天」「法定假日」这种**不是星期几**的说法 days 给空数组，
   并在 summary 里保留客户那种说法 —— 程序会另说一句这一层没接上；不要替客户决定哪天算工作日。
   `inferred_events`：你给的事件里，哪些**不是画面直接认出的动作或物件**、而是按姿态/位置/
   场景推断出来的（摔倒、吸烟、打电话、睡觉、钱箱被打开、牲畜倒地…），照那一格的写法原样列出；
   没有给空数组。程序据此在确认屏说一句「这一类单帧会误判」，**不影响能不能设**。
   给了 `inferred_events` 时**同时把 `nearest` 填上**：那是「改成什么说法就能直接设」的
   2~3 条写法，按第 8 条那三条要求给（留住客户说过的对象与地点、不给要轨迹/要计时的写法、
   不拿最泛的那个凑数），`gap` 写清差在哪一层。
   程序会把这几条当可点选项发给界面 —— 不填就等于我方知道这句会误判、却不给出路。
   `frame_said`：这句指了拼接图里的第几格/第几路时（「第二个画面有人就提醒」
   「motion on the 2nd camera」），把用户**自己的那个说法**原样摘进来（不超过 12 个字，
   外文说法也照抄原字）；没指到就给空串。我方还没接上格序这一层，程序会把这句话念回
   给客户说明白；事件仍照第 6 条给全，不要因为指不出是哪一路就判不支持。

【当前会话状态】
已确认草稿配置：{draft}
当前待澄清问题：{pending}
若存在待澄清问题，用户输入通常是其回答，请据此抽取更新；**这句如果其实是在另说一条需求**
（挂着「要不要特定时间段？」，用户回的是「有车辆也提醒」），照常按下面那条追加规则把它并进
清单，不要因为"这不是对这个问题的回答"就把它丢了。
没提到某一格时那一格原样保留；这句里新增了哪一项，按上面第 6 条那份「完整清单」的写法给全。{region_names}

【输出 JSON Schema】只输出 JSON：
{{"understood": true, "supported": true, "unsupported_reason": "",
  "nearest": [], "gap": "",
  "scene": "{scene_enum}|未提及",
  "focus_events": ["事件写法；这一条只在某几块检测区域里算时写成 {{\"label\": \"事件写法\", \"regions\": [\"检测区域名\"]}}"],
  "mute_events": [同上两种写法都行],
  "mute_abstract": false, "time_range": null, "time_ranges": [], "region": null, "region_scope": "add|replace",
  "intent_kind": "set|ask|reset", "asks_count": false, "time_scope": "include|exclude",
  "time_alias": "", "days": [], "inferred_events": [], "frame_said": "",{region_pick} "summary": ""}}
time_range 结构：{{"start": "HH:MM", "end": "HH:MM"}} 或 null。
time_ranges：一句里说了**几段**要提醒的时间就给几段（最多 3 段），每段同上结构，按客户说的顺序排。
             一段时这里也照给一份，time_range 同时给那一段（老字段，两处都给是为了不出现
             「这里有一段、那里有另一段」）；超过 3 段只给前 3 段，并在 summary 里说一句。

【输出写法】""" + NO_PLACEHOLDER_RULE + """
unsupported_reason 和 summary 是客户在手机上直接读的那两句，改一句话术不许带出内部记法。"""

#: 意图理解 user 基底。
INTENT_USER = "用户输入：{message}"

#: 输出不是 JSON / 缺字段时回灌的那一句（不含前面的空行）。
INTENT_RETRY = "（系统提示：请严格按 JSON Schema 输出，不要任何解释文字。）"

#: 时间澄清 system（原 ``_TIME_SYSTEM``）。文本段：这段从来没走过 ``format``，
#: 里面那个 ``{"start": ...}`` 是给模型看的字面例子，别转成槽位。
TIME_SYSTEM = """从用户输入中抽取告警检测时间段。24 小时制，跨天如 22:00~08:00，全天为 00:00~23:59。
两端都由用户说明了才输出：只说起点（"晚上8点以后"）或只说终点（"早上7点前"）时不许自己补另一端，
多个不连续时段（"早上7点前和晚上10点后"）同样输出 null。
无法确定时输出 null。只输出 JSON：{"start": "HH:MM", "end": "HH:MM"} 或 null"""

#: 只问「这一句里提到哪些关注/勿扰事件」的小正文。
#: 它存在的理由是一条实测：草稿里已有「人员出现」时，客户再说「有车辆也提醒」，
#: 整份意图正文那一趟 6 轮里只并上 3 轮 —— 小模型倾向把草稿里那份清单原样抄回来。
#: 追问轮里再拿这一份小正文单独抽一遍、由程序并集，才是「说过的话不丢」。
EVENTS_ONLY_SYSTEM = """只看这一句里用户想设的告警事件，输出 JSON，不要解释：
{{"focus_events": ["要提醒的事件"], "mute_events": ["不要提醒的事件"]}}
规则：
- 只写这一句里说到的；这句没说到某一类就给空数组；
- 写法用 4~12 个汉字的动宾或名词短语（「车辆出现」「宠物出现」）；「有…也提醒」「还要」「另外」
  这种追加说法，只写它新提到的那一个，不要复述别的；
- 「不要提醒」「别吵我」「勿扰」归 mute_events；
- 画面质量类（起雾、反光、风吹晃动）归 mute_events，能整类勿扰就写「环境干扰」。{region_note}{lang_line}"""


# 它们一句都不发往模型 —— 但**不因此就该写成 steps.py 里的字符串**：同一句会原样填进
# ``INTENT_SYSTEM`` 的 ``{pending}``，用户自由回答时模型就是靠这句知道自己刚问了什么。
# 也就是说这既是给用户看的文案，也是给模型看的上下文，两处同源才不会出现「用户选完，
# 模型答非所问」。清单（事件、场景、位置）留在槽位里由程序现填，宏视改口径时改设置中心。

#: 标签歧义：需求听得懂，但没落到任何一个事件上。
#: 11-23 起清单不是值域，这句就不能再写「支持这些」——那会让用户以为只有 7 类能设，
#: 而我们转头就能把「火焰出现」发出去。改成「常见的是这些 + 也可以直接说别的对象」。
ASK_EVENTS = ("还没听出你要盯哪一类事件。常见的是这些：{events}；"
              "也可以直接说画面里认得出的别的对象（比如火焰、电动车、货物倒塌），"
              "或者把需求再说具体一句。")

#: 场景歧义：没说这是家里、店里还是院子里。选了场景才谈得上照推荐把关注/勿扰配齐。
#: 区域歧义：说了「那块」「那边」这类画面里对不上的位置。
ASK_REGION = ("你说的这块区域，暂时对不上画面里认得出的位置。认得出的位置有：{places}；"
              "也可以回「不区分区域」（整个画面都管），或到设备预览图上框选候选区域。")

#: 整屏本地化那一次调用的正文（11-25）。
#: **为什么不进下面的段清单**：它不是流程里的一个结点 —— 配置流程那两步（understand /
#: clarify_time）跑完、响应体已经拼好了才轮到它，挂在任何结点下面都会让「这一流程有几个
#: 模型结点」这件事说谎（和文件头 ``suggest_regions`` 同一个理由）。它读的档跟着
#: ``understand`` 走，正文留在这里，要搬上编排台得先把它做成真步骤。
#: 为什么要有这一次调用：``lang=th`` 的请求今天拿到的追问句、确认复述、note 是整句中文
#: （11-25 实测 5 种语言 × 3 屏，15 屏里 11 屏混着中文）—— 客户读的是那一屏，不是 ``config``。
LOCALIZE_SYSTEM = """你在给一个告警配置助手做界面文案本地化：把 source 里那几句改写成 target_language，让用户在这一屏只读到一种语言。

规则：
1. 只用 {script} 写；不要用简体中文（日文、韩文这类本来就含汉字的按上面这个范围算），也不要夹另一种语言的整词 —— 唯一的例外是**用户自己写的规则名**：它在 ``business_reason`` 里可以原样留着，那是他当初配进去的那句话，不是我方没翻的文案；
2. 时间、数字、单位必须与 source 等价：不许换算成另一种说法、不许四舍五入、不许补一个 source 里没有的钟点。要写 12 小时制就写清上午/下午；
3. keep 里给的事件名、场景名、时间段是**取值清单**（我们要拿它落库，不给你照抄），你在译文里要用 target_language 把同一个东西说出来 —— 说的是同一件事，不是同一串汉字；
4. source.options 与 source.names 是**回传键和规范值**，不要照抄、也不要改动它们；你要给的是同样条数、同样顺序的显示文字：options_display 对 source.options，names_display 对 source.names（去重后的事件名/场景名，每个只给一种说法）；
5. 数字与钟点照抄 source，不要换算成当地习惯（比如把 22:00 写成 10 点）——除非你同时写明上午/下午；
6. ``business_reason`` 是识别结果里给客户看的那句归因（「命中重点关注事件：…」「拍摄时间不在检测时间段内…」这类），同样要改写成 target_language，但句子里念到的规则名按第 1 条的例外处理；
7. 只输出 JSON，不要解释文字，不要用任何占位符或中括号标记：
{"reply": "...", "question": "...", "note": "...", "confirm_text": "...", "business_reason": "...", "alt_note": "...", "options_display": ["..."], "names_display": ["..."]}
只输出 source 里出现过的那些键；options_display 只在 source 给了 options 时输出，names_display 同理。``alt_note`` 是「这句做不到」那一屏给可点选项配的那句解释（「最接近、而且能设上的有这几个…（差在…这一层）」），跟着本屏走；选项本身（``alternatives.options``）是取值，不翻。"""

#: 一句说法同时挨上客户自己圈的两块以上时问的那一句。
#: 和「区域对不上」那一句的区别要说清：那一句是**谁也不认**，这一句是**认下好几块** ——
#: 画面上的框本来就标着名字，所以这里只把撞上的那几块摆出来让他点，不重念整个清单。
ASK_REGION_MULTI = ("你刚才说的这块，对上了你在画面上圈的好几块："
                    "{places}。指一下是哪一块就行（点一个，或者把那块的名字说一句），"
                    "也可以回「不区分区域」（整个画面都管）。")

# ---------------------------------------------------------------------------
# 追问句的英文版（``lang=en`` 时生效）
# ---------------------------------------------------------------------------

# 为什么单独开三格而不是在代码里另写一张英文表：这三句本来就是编排台上能改、有历史账的
# 正文，英文再开一份代码常量就成了第二份事实 —— 业务改了中文格没英文格的账，
# 或者反过来，最后没人说得清线上发出去的是哪一版。
# 其余 11 种语言暂时回退中文那格：没经母语者校对的小语种句子不该由我方机翻后当成
# 对客文案发出去；要补就在上面这三格旁边按同样形状加 ``.xx``，程序按 lang 后缀挑格子。
ASK_EVENTS_EN = ("I could not tell which event you want me to watch. "
                 "Common ones are: {events}. You can also name any object you expect to "
                 "see in the frame (fire, an electric bike, fallen goods), or say it in "
                 "one more specific sentence.")
ASK_REGION_MULTI_EN = ("The area you mentioned matches several of the boxes you drew: "
                       "{places}. Tell me which one (pick one, or say its name), or answer "
                       "'ignore regions' (cover the whole frame).")
ASK_REGION_EN = ("The area you mentioned does not match any location I can recognize in the "
                 "picture. Recognized locations: {places}. You can also answer "
                 "'ignore regions' (cover the whole frame), or draw candidate regions "
                 "on the device preview.")

#: 客户圈过块、但这句说法对不上任何一块时问的那一句。
#: 这一格存在的理由是 11-26 他指出的那条差别：话术说「认得出的位置有：商铺、门店、门口…」
#: 是在告诉客户「没找到」，而他刚圈的那几块就在屏幕下面一排 —— 那不叫确认。
#: 候选项本来就把圈好的块排在最前（region_words），是这句问话没跟着走。
ASK_REGION_BLOCKS = ("你说的这块，我在你圈好的这几块里没认出来是哪一块：{places}。"
                     "点一下那一块就行，也可以回「不区分区域」（整个画面都管）。")
ASK_REGION_BLOCKS_EN = ("I could not tell which of the areas you drew this refers to: "
                        "{places}. Tap that one, or answer 'ignore regions' "
                        "(cover the whole frame).")

#: 这台设备一个框都没圈、而客户这句说的位置落不成范围时问的那一句（12-08 他拍的）。
#: 不做「我方自动认一遍候选区域」：框是他界面上的东西，替他画一个「门口」，以后他说
#: 「门口」就永远说不清指哪块。改成一句能点的话：按整张画面都算，可以吗？
ASK_REGION_WHOLE = ("这台设备还没圈过画面范围，你说的这块落不成具体范围。"
                    "这条按整张画面都算，可以吗？也可以先在画面上圈一块，圈好再说一句。")
ASK_REGION_WHOLE_EN = ("This device has no drawn areas yet, so that spot cannot become a "
                       "range. Should this rule cover the whole frame? You can also draw an "
                       "area on the picture first, then say it again.")

# ---------------------------------------------------------------------------
# 二、段清单：一个结点有哪些框、各自填什么槽位
# ---------------------------------------------------------------------------
#
# 形状和标签提取的段规格表一致（``common/node_runtime`` 里 ``validate_body`` 吃的就是
# 这几键），差别只在这里每一段都是**结点私有**：``understand`` 和 ``clarify_time`` 的
# 正文是两句话，没有「改一处管两步」的公共档可言，所以一段都不 ``shared``。
# 档位两格（模型 / 思考）仍然有公共档，那是 ``RuntimeNodes`` 自己声明的，不在这里。

def _part(key: str, label: str, kind: str, scope: str, default: str, *,
          whole: bool = False, placeholders: tuple[str, ...] = (),
          optional: tuple[str, ...] = (), max_chars: int = 4000,
          hint: str = "") -> dict[str, Any]:
    return {"key": key, "label": label, "kind": kind, "scope": scope,
            "default": default, "whole": whole, "shared": False,
            "placeholders": placeholders, "optional": optional,
            "max_chars": max_chars, "hint": hint}


_TEXT = "text"        # 不做花括号展开：里面的花括号就是模型看到的字面
_TEMPLATE = "template"  # 先填流程变量，再按花括号填程序槽位

TEXT_PARTS: dict[str, dict[str, list[dict[str, Any]]]] = {
    FLOW_CONFIG: {
        NODE_UNDERSTAND: [
            _part("system", "意图理解正文（整份 system）", _TEMPLATE, "system",
                  INTENT_SYSTEM, whole=True, max_chars=12000,
                  placeholders=("scenes", "events", "unsupported",
                                "scene_enum", "draft", "pending", "label_shape",
                                "region_names", "region_pick"),
                  hint="这段就是配置助手收到的那条 system 消息。{scenes} {events} "
                       "{unsupported} 三处填设置中心里的场景值域 / 事件常见写法 / 判不了的那几类"
                       "（11-23 起事件那份**只是写法示例，不再当值域**）；"
                       "{scene_enum} 是同一份场景清单的竖线写法（模型拿来当取值范围），"
                       "{draft} {pending} 填当前会话状态 —— 把这四个花括号展开成固定文字，"
                       "这一节点从此不再跟着清单走。{label_shape} 填「事件标签怎么写」那一句："
                       "中文会话是『一律写成简洁中文短语…』，非中文会话换成用那一门语言写"
                       "（规范层四个词仍给中文原词）。{region_names} 与 {region_pick} 是"
                       "「按检测区域设」那两格：草稿里画了框才填得进东西（挑哪几块的说明句 +"
                       " 输出 Schema 里的 region_choice 那一行），没画框时两处都是空串 —— "
                       "删掉这两个花括号，带框会话的追问和输出形状会一起漂。"
                       "第 9 条那六格（intent_kind / asks_count / time_scope / time_alias / "
                       "inferred_events / frame_said）是**程序判据**：外语会话里「时段取反、"
                       "代称套默认窗、问句只答不存、格序说明、推断类降预期」全靠它们，"
                       "删掉正文这一段不会报错，但那五道兜底在外语句子上会退回只认中文关键词的老路。"
                       "要输出字面花括号写两个。"),
            _part("user", "用户消息（整份）", _TEMPLATE, "user",
                  INTENT_USER, whole=True, max_chars=2000,
                  placeholders=("message",),
                  hint="{message} 由程序填进用户这句话的原话。回灌提示不写在这里，"
                       "它在「回灌追加句」那一格，改这句不影响第一轮。"),
            _part("events_only", "追问轮的事件补抽（整份 system）", _TEMPLATE, "system",
                  EVENTS_ONLY_SYSTEM, whole=True, max_chars=2000,
                  placeholders=("lang_line", "region_note"),
                  hint="草稿里已经有事件时，第二遍只问这一句新提到了哪些事件，"
                       "由程序做并集 —— 整份意图正文那一趟会倾向把草稿原样抄回来。"
                       "{region_note} 由程序按客户圈好的块现填（没圈时那一整段为空，"
                       "正文逐字节不变）：追问轮挂在「要不要特定时间段？」后面时，"
                       "understand 那一步是缓存的，块的归属只能从这一格拿。"),
            _part("retry", "回灌追加句", _TEXT, "user", INTENT_RETRY,
                  max_chars=500,
                  hint="上一轮答的不是合规 JSON 时，程序把这句话空两行追加到用户消息后面"
                       "再问一次（最多三遍）。这里只写要追加的那一句，分隔用的空行由程序加。"),
            _part("ask_events", "追问：没落到事件", _TEMPLATE, "system",
                  ASK_EVENTS, max_chars=500, placeholders=("events",),
                  hint="用户这句话落不到任何事件时问他的那句（文档 3.3.2.2 C 类）。"
                       "{events} 填设置中心的事件常见写法（示例，不是允许清单），"
                       "问完这句和候选一起下发给前端。"
                       "同一句还会填进上面正文那格的 {pending}，模型靠它知道刚问过什么。"),
            _part("ask_region", "追问：区域对不上", _TEMPLATE, "system",
                  ASK_REGION, max_chars=500, placeholders=("places",),
                  hint="用户说的区域和画面里认得出的位置对不上时问的那句。{places} 是场景"
                       "清单拆出来的位置词，和「值守区域附加句」用的是同一份口径；"
                       "框选候选区域是 /api/ai/regions 的事，这里只负责怎么说。"),
            _part("ask_region_blocks", "追问：圈过块但对不上是哪一块", _TEMPLATE, "system",
                  ASK_REGION_BLOCKS, max_chars=500, placeholders=("places",),
                  hint="客户圈过块、可这句说法对不上任何一块时问的那句。{places} 填**他圈的那几块**"
                       "的名字（不是场景清单的位置词）—— 候选项里摆的就是这几块，"
                       "问话不能念另一份清单，那样客户读到的是「没找到」而不是「你要哪个」。"),
            _part("ask_region_blocks.en", "追问：圈过块但对不上是哪一块（英文）", _TEMPLATE, "system",
                  ASK_REGION_BLOCKS_EN, max_chars=500, placeholders=("places",),
                  hint="同一句问话的英文版。{places} 仍是块名原词 —— 候选值同时是回传值。"),
            _part("ask_region_whole", "追问：这台设备没圈过范围", _TEMPLATE, "system",
                  ASK_REGION_WHOLE, max_chars=500,
                  hint="客户说的位置落不成范围、而**这台设备一块都没圈**时问的那一句：不替他"
                       "自动认候选区域（框是他界面上的东西，画一个「门口」以后就说不清指哪块），"
                       "改成问一句「按整张画面都算可以吗」。这一格没有槽位 —— 没有块名可念。"),
            _part("ask_region_whole.en", "追问：这台设备没圈过范围（英文）", _TEMPLATE, "system",
                  ASK_REGION_WHOLE_EN, max_chars=500,
                  hint="同一句问话的英文版。"),
            _part("ask_region_multi", "追问：一句说法撞了好几块", _TEMPLATE, "system",
                  ASK_REGION_MULTI, max_chars=500, placeholders=("places",),
                  hint="客户圈了不止一块，而他这句话同时挨上了其中几块时问的那一句 —— "
                       "不是「你说的是哪儿」，是「你圈的这几块里是哪一块」。{places} 填**撞上的那几块**"
                       "（不是整个清单），点选与自由回答都落那一块的原词。"),
            # 英文那几格：只有请求带 lang=en 时才生效，缺格或清空都回退中文格。
            _part("ask_events.en", "追问：没落到事件（英文）", _TEMPLATE, "system",
                  ASK_EVENTS_EN, max_chars=500, placeholders=("events",),
                  hint="同一句问话的英文版，``lang=en`` 时用。清单词仍填中文原值 —— "
                       "候选值同时是回传值，翻译了就对不上设置中心的事件清单。"),
            _part("ask_region_multi.en", "追问：一句说法撞了好几块（英文）", _TEMPLATE, "system",
                  ASK_REGION_MULTI_EN, max_chars=500, placeholders=("places",),
                  hint="撞块那一问的英文版。{places} 仍是撞上的那几块的中文原词 —— 候选值同时是回传值。"),
            _part("ask_region.en", "追问：区域对不上（英文）", _TEMPLATE, "system",
                  ASK_REGION_EN, max_chars=500, placeholders=("places",),
                  hint="区域那一问的英文版。{places} 仍是中文位置词；"
                       "「不区分区域」这类固定回答按中文识别，别在这格里换成英文。"),
        ],
        NODE_CLARIFY_TIME: [
            _part("system", "时间澄清正文（整份 system）", _TEXT, "system",
                  TIME_SYSTEM, whole=True, max_chars=2000,
                  hint="这段从没走过花括号展开，里面那个 {\"start\": \"HH:MM\"} 就是"
                       "给模型看的例子，照原样留着。用户消息直接是用户的回答，没有脚手架。"),
        ],
    },
    FLOW_RECOGNIZE: {
        NODE_PERCEIVE: [
            _part("system", "感知正文（整份 system）", _TEMPLATE, "system",
                  PERCEIVE_SYSTEM, whole=True, max_chars=8000,
                  placeholders=("labels", "schema", "scenes", "crowd_min", "detail_shape"),
                  hint="{labels} {scenes} 填设置中心的事件常见写法与场景清单（场景末尾多一个"
                       "「其他」）—— 事件那份 11-23 起只是写法示例，不是允许清单，"
                       "画面里认得出的对象都能输出；{schema} 填下面「输出 JSON Schema」那一格；"
                       "{crowd_min} 填「几个人算聚集」那一格（ALARM_CROWD_MIN，默认 3）；"
                       "{detail_shape} 填细节层标签的量法：中文会话是「4~12 个汉字」，"
                       "非中文会话是「用那一门语言写、不超过 6 个词」。"),
            _part("schema", "输出 JSON Schema", _TEXT, "system",
                  PERCEIVE_SCHEMA, max_chars=2000,
                  hint="这一格整份填进正文里的 {schema}。里面写什么模型就看到什么，"
                       "不改这里就只是「换一种说法」；改了字段名，程序那边的清洗闸"
                       "（scene / detected_events / targets / summary / rationale）"
                       "并不跟着改，判定会当场失效 —— 要动字段请先和开发确认。"),
            _part("user", "用户消息（整份）", _TEXT, "user",
                  PERCEIVE_USER, whole=True, max_chars=2000,
                  hint="抓图本身由程序随这条消息一起发给模型，不在文字里。区域附加句和"
                       "回灌追加句各在自己那一格。"),
            _part("region_note", "值守区域附加句", _TEMPLATE, "user",
                  PERCEIVE_REGION_NOTE, max_chars=500,
                  placeholders=("region",),
                  hint="只在报警请求带了值守区域时才追加，程序空一行把这句接在用户消息后面；"
                       "{region} 填请求里的那个区域名。这一句只管「模型先看哪儿」，"
                       "真正的区域裁剪不在这里。"),
            _part("rule_hits_note", "规则命中附加句", _TEMPLATE, "user",
                  PERCEIVE_RULES_NOTE, max_chars=2000,
                  placeholders=("focus", "mute"),
                  hint="只在报警请求真带了关注/勿扰事件时才追加，程序空一行接在用户消息后面。"
                       "这一格把「用户设的这条规则在这一帧成不成立」交给感知那一次调用判，"
                       "不再拿字符串比写法——11-24 实测：代码比对时「人员经过」「人员进入」"
                       "两条全灭，改这里之后 6/6 命中、同图三次判定不漂、成本 +0~3%。"
                       "程序侧还有一道闸：basis 不在 detected_events 里的命中会被退回不命中，"
                       "所以这一格写错字段名不会把假命中放进判定，但会把命中整条丢掉。"),
            _part("region_events_note", "几何区域归属附加句", _TEMPLATE, "user",
                  PERCEIVE_REGION_EVENTS, max_chars=2000,
                  placeholders=("regions",),
                  hint="只在报警请求带了 config.regions 时追加。这一格要的是「每条事件由画面里"
                       "哪些目标支撑」的下标，几何（在不在区域内）由程序按目标框中心点自己算 —— "
                       "程序不认「人员出现」和「行人」是同一类东西，那种对应表维护不动，"
                       "所以只能由看着图的模型来标。代价说清楚：只有带区域的请求会多花输出，"
                       "实测双目一条从约 600 涨到 1800 token、三目涨到 3600 左右。"),
            _part("watch_targets_note", "点名对象坐标附加句", _TEMPLATE, "user",
                  PERCEIVE_WATCH_TARGETS, max_chars=2000,
                  placeholders=("watch",),
                  hint="只在报警请求带了 config.watch_objects 时追加。这一格要的是「客户点名的"
                       "这个说法对应画面里哪几个目标」的下标，坐标由程序从 targets 里现取 —— "
                       "客户写「电动车」、模型给「骑电动车的人」，拿字符串比就落空，那张对应表"
                       "维护不动（与几何区域归属那一格同一个理由）。名单外的一律不认，画面里"
                       "没有的说法整条不出现，不替客户凑框。"),
            _part("retry", "Schema 回灌追加句", _TEMPLATE, "user",
                  PERCEIVE_RETRY, max_chars=500, placeholders=("detail",),
                  hint="上一轮输出不合约定时，程序把这句空两行追加到用户消息后面再问一次"
                       "（最多三遍）。{detail} 填程序说出的那一条不对（缺字段、不是数组……）。"),
        ],
    },
}


# ---------------------------------------------------------------------------
# 三、读：段规格、代码默认值、生效正文
# ---------------------------------------------------------------------------

def parts_for(flow_type: str, node: str) -> list[dict[str, Any]]:
    """这个结点的正文段清单（给 ``RuntimeNodes(text_parts=…)`` 和页面用）。"""
    return TEXT_PARTS.get(flow_type, {}).get(node) or []


def spec_of(flow_type: str, node: str, part: str) -> dict[str, Any] | None:
    for sp in parts_for(flow_type, node):
        if sp["key"] == part:
            return sp
    return None


def default_body(flow_type: str, node: str, part: str) -> str:
    """代码默认正文（不查覆盖）—— 页面上的「原文」和 diff 左边用它。"""
    sp = spec_of(flow_type, node, part)
    if sp is None:
        raise KeyError(f"{flow_type}:{node}/{part}")
    return sp["default"]


def raw_body(flow_type: str, node: str, part: str) -> str:
    """生效**原文**：节点 > 代码默认；变量和槽位都还没填。

    页面上的「当前生效」要看得见 ``{region}`` 本身，不然配了变量以后每格都显示成
    已填充，谁也不知道正文里到底引用了什么 —— 和标签提取同一口径。
    """
    sp = spec_of(flow_type, node, part)
    if sp is None:
        raise KeyError(f"{flow_type}:{node}/{part}")
    got, _ = po.resolve(flow_type, node, part, sp["default"])
    return got


def body(flow_type: str, node: str, part: str, **values: Any) -> str:
    """这一格现在生效的正文，流程变量与程序槽位都已填好 —— 运行时读的就是这个。

    填的顺序和标签提取一致：先 ``{变量名}``（业务在参数页定义的那些），剩下的花括号才
    轮到 ``format_map``。模板段引用了没在 ``values`` 里的键时原样留回花括号
    （见 ``prompt_template._KeepLiteral``）：那一次调用已经付过钱了，宁可让模型看见
    一串花括号，也不把跑到一半的报警识别炸掉。
    """
    got = _substitute(flow_type, raw_body(flow_type, node, part))
    sp = spec_of(flow_type, node, part)
    if not got or not sp or sp["kind"] != _TEMPLATE:
        return got
    return pt.render(got, {k: ("" if v is None else str(v)) for k, v in values.items()})


def _substitute(flow_type: str, text_: str) -> str:
    """把 ``{变量名}`` 换成预设值；只碰这条流程定义过的名字，其余花括号原样留着。"""
    if not text_:
        return text_
    for name, value in fpr.effective_prompt_values(flow_type).items():
        text_ = text_.replace("{" + name + "}", "" if value is None else str(value))
    return text_
