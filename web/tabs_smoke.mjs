// 大页签判据、深链读写（一级 + 二级）、接口示例那一屏「调试」的判据、模型档位那一格的候选
// 判据、AI 值守推送带出去的配置、菜单按角色与功能位收窄 —— 七处纯函数的离线断言：
// web/src/mainTabs.js 那四条规则、
// web/src/routeHash.js 的拆/拼、web/src/settingsSubs.js 的二级菜单清单与配置分组、
// web/src/navGrant.js 的「哪一格画得出来、二级收窄成哪几屏」、
// web/src/debugRun.js 的「什么时候该跟任务 / 内容该塞进哪个字段」、web/src/modelOptions.js 的
// 「当前值不在清单里 / 停用行 / 清单没回来」、web/src/alarmPush.js 的「五项配置一个不许少」。
//
// 为什么不靠组件空跑（ssr_smoke.mjs）覆盖：那个只把 render 函数体跑一遍，抓的是
// 「用了个没声明的名字」；页签给不给、叫什么名、状态停在不可配的流程上落在哪儿，
// 是同一屏里的分支，空跑只会走默认那一条。所以判据抽成纯函数、在这里逐条断言，
// 渲染本身仍归浏览器走查。跟 ssr_smoke 一样：不要浏览器、不 mock 接口、不碰开发库。
import assert from "node:assert/strict";
import { buildEditHash, buildNav, parseHash, parseNav } from "./src/routeHash.js";
import { SETTINGS_SUBS, buildConfigHash, configGroupView, pickSub } from "./src/settingsSubs.js";
import { navView } from "./src/navGrant.js";
import { debugActions, followTarget, isRealContent, isTerminal, writeContent } from "./src/debugRun.js";
import { effectNote, promptTabLabel, tabView } from "./src/mainTabs.js";
import { CUSTOM, modelHint, modelOptions, optionLabel } from "./src/modelOptions.js";
import {
  alarmConfigPayload, clearTimeRange, configSummary, hostEvent, mergeTimeRange, ruleText,
  shownTimeRange, winsOf, winsText,
} from "./src/alarmPush.js";

const cases = [];
const check = (name, fn) => {
  try {
    fn();
    cases.push({ name, ok: true });
  } catch (e) {
    cases.push({ name, ok: false, detail: String(e.message).split("\n")[0] });
  }
};

const TAG = { key: "tag_extract", configurable: true, editable_text: true, nodes: 13, overridden: 0 };
const QC = { key: "text_qc", configurable: true, editable_text: false, nodes: 4, overridden: 0 };
const RAW = { key: "badge_qc_old", configurable: false, editable_text: false, nodes: 0, overridden: 0 };

// —— 入口判据（问题 3、8）——
check("有段落清单且能改正文 → 四个页签，提示词排第二", () => {
  const v = tabView(TAG, "prompt");
  assert.deepEqual(v.tabs.map((t) => t.key), ["flow", "prompt", "params", "api"]);
  assert.equal(v.active, "prompt");
  assert.equal(v.whyNoTabs, "");
});

check("只有模型档位 → 页签不叫「提示词」，副标题说清改不到正文", () => {
  const v = tabView(QC, "prompt");
  assert.equal(v.tabs[1].label, "模型档位 · 4 项");
  assert.match(v.note, /打给哪个模型/);
  assert.doesNotMatch(v.note, /每一步读到什么文字/);
});

check("没开段落清单 → 只少「提示词」那一格，默认值和调用方式照样给", () => {
  const v = tabView(RAW, "prompt");
  assert.deepEqual(v.tabs.map((t) => t.key), ["flow", "params", "api"]);
  assert.equal(v.active, "flow");
  assert.match(v.whyNoTabs, /正文写在流程代码里/);
});

check("清单还没回来（flow 为 undefined）→ 不解释、不报错，落流程图", () => {
  const v = tabView(undefined, "prompt");
  assert.deepEqual(v.tabs.map((t) => t.key), ["flow", "params", "api"]);
  assert.equal(v.active, "flow");
  assert.equal(v.whyNoTabs, "");
  assert.equal(v.note, "");
});

// —— 两个新页签不依赖段落清单（参数和接口对任何流程都成立）——
check("停在「接口示例」上换了一条不可配的流程 → 就地留着，不落回流程图", () => {
  assert.equal(tabView(RAW, "api").active, "api");
  assert.equal(tabView(undefined, "params").active, "params");
});

check("参数配置 / 接口示例各自那句副标题，且清单没回来时也在", () => {
  assert.match(tabView(TAG, "params").note, /整条流程共用/);
  assert.match(tabView(TAG, "api").note, /只收业务文本/);
  assert.match(tabView(undefined, "api").note, /只收业务文本/);
});

check("页签文案不再把人指向卡片上那个已删掉的「参数」按钮", () => {
  assert.doesNotMatch(tabView(RAW, "flow").whyNoTabs, /流程卡片上/);
});

// —— 页签上的数字（问题 2）——
check("一段没改 → 「全部默认」，不报总格数", () => {
  assert.equal(promptTabLabel(TAG), "提示词 · 全部默认");
});

check("改过 4 段 → 「已改 4 段」", () => {
  assert.equal(promptTabLabel({ ...TAG, overridden: 4 }), "提示词 · 已改 4 段");
});

check("overridden 缺失（老接口）→ 当全部默认，不显示 undefined", () => {
  assert.equal(promptTabLabel({ ...TAG, overridden: undefined }), "提示词 · 全部默认");
});

// —— 状态守卫：不可配的流程上停在 prompt 会怎样 ——
check("在配置视图里换到不可配的流程 → 就地落回流程图", () => {
  assert.equal(tabView(RAW, "prompt").active, "flow");
});

check("流程本身可配但只想去掉页签（清单为空）→ 同样落回", () => {
  assert.equal(tabView({ ...QC, configurable: false }, "prompt").active, "flow");
});

check("看流程图时不弹配置副标题", () => {
  assert.equal(tabView(TAG, "flow").note, "");
});

// —— 生效对照（问题 4）——
check("没改过任何一段 → 明说是全默认，不算待生效", () => {
  const n = effectNote({}, { created_at: "2026-10-30 10:00:00", status: "succeeded" });
  assert.match(n.text, /全是代码里的默认正文/);
  assert.equal(n.pending, false);
});

check("改动晚于最后一次运行 → 说「这一版还没跑过」", () => {
  const n = effectNote(
    { "extract.*": { red_lines: { at: "2026-10-30 12:00:00" } } },
    { created_at: "2026-10-30 10:00:00", status: "succeeded" }
  );
  assert.match(n.text, /还没跑过/);
  assert.equal(n.pending, true);
});

check("改动早于最后一次运行 → 说已经用过这一版", () => {
  const n = effectNote(
    { a: { x: { at: "2026-10-29 09:00:00" } }, b: { y: { at: "2026-10-30 08:00:00" } } },
    { created_at: "2026-10-30 10:00:00", status: "succeeded" }
  );
  assert.match(n.text, /已经用过这一版/);
  assert.equal(n.pending, false);
});

check("从没跑过 → 催一次运行，不谎称已生效", () => {
  const n = effectNote({ a: { x: { at: "2026-10-30 08:00:00" } } }, {});
  assert.match(n.text, /还没有过运行记录/);
  assert.equal(n.pending, true);
});

check("归因数据形状残缺（后端没回 stamps）→ 按全默认处理，不崩", () => {
  assert.doesNotThrow(() => effectNote(null, null));
  assert.match(effectNote({ a: null }, null).text, /全是代码里的默认正文/);
});

// —— 深链（问题 7）：地址栏读写 ——
check("带查询串的 hash 仍认得出当前页（以前全等比较会踢回 #/run）", () => {
  assert.equal(parseHash("#/edit?type=tag_extract&tab=prompt").route, "#/edit");
});

check("查询串里的页签和流程读得回来", () => {
  const p = parseHash("#/edit?type=tag_extract&tab=prompt").params;
  assert.deepEqual(p, { type: "tag_extract", tab: "prompt" });
});

check("裸 #/edit 不带任何参数", () => {
  assert.deepEqual(parseHash("#/edit"), { route: "#/edit", params: {} });
});

check("空 hash（首次进站）→ 路由为空串，由外壳决定默认页", () => {
  assert.equal(parseHash("").route, "");
});

check("流程图是默认态：URL 只带 type，不带 tab=flow", () => {
  assert.equal(buildEditHash("tag_extract", "flow"), "#/edit?type=tag_extract");
});

check("配置视图把页签写进 URL，链接转发出去能开到同一屏", () => {
  assert.equal(buildEditHash("tag_extract", "prompt"), "#/edit?type=tag_extract&tab=prompt");
});

check("新页签（参数配置 / 接口示例）走同一套深链，不用为它们加规则", () => {
  assert.equal(buildEditHash("tag_extract", "api"), "#/edit?type=tag_extract&tab=api");
  assert.deepEqual(parseHash("#/edit?type=text_qc&tab=params").params, {
    type: "text_qc",
    tab: "params",
  });
});

check("写出去的 hash 读回来是同一对值", () => {
  const h = buildEditHash("text_qc", "prompt");
  const back = parseHash(h);
  assert.equal(back.route, "#/edit");
  assert.deepEqual(back.params, { type: "text_qc", tab: "prompt" });
});

// —— 二级菜单（设置那一级的四屏）：地址读写 + 清单与选屏同源 ——
check("子页地址拆成一级 + 二级，老的一级链接二级为空", () => {
  assert.deepEqual(parseNav("#/settings/tenants"), { top: "#/settings", sub: "tenants", params: {} });
  assert.deepEqual(parseNav("#/settings"), { top: "#/settings", sub: "", params: {} });
});

check("子页 + 查询串一起写也能拆干净（配置项那一屏的分组深链走的就是这条）", () => {
  const n = parseNav("#/settings/config?group=%E5%9B%9E%E8%B0%83");
  assert.equal(n.top, "#/settings");
  assert.equal(n.sub, "config");
  assert.deepEqual(n.params, { group: "回调" });
});

check("编排台那种只有一级 + 查询串的地址不受影响，不会多出一段空二级", () => {
  const n = parseNav("#/edit?type=tag_extract&tab=prompt");
  assert.equal(n.top, "#/edit");
  assert.equal(n.sub, "");
});

check("空 hash / 只有一个 # 都不炸，一级为空由外壳落默认页", () => {
  assert.deepEqual(parseNav(""), { top: "", sub: "", params: {} });
  assert.equal(parseNav("#").top, "");
});

check("拼子页：有二级才带斜杠，没有时和老地址一字不差", () => {
  assert.equal(buildNav("#/settings", "tenants"), "#/settings/tenants");
  assert.equal(buildNav("#/settings", ""), "#/settings");
  assert.equal(buildNav("#/settings", undefined), "#/settings");
});

check("写出去的子页地址读回来是同一对值", () => {
  const n = parseNav(buildNav("#/settings", "check"));
  assert.deepEqual([n.top, n.sub], ["#/settings", "check"]);
});

check("清单六格齐、key 不重复，每格都有名字和一句话", () => {
  assert.deepEqual(SETTINGS_SUBS.map((s) => s.key),
    ["config", "tenantcfg", "models", "tenants", "passcode", "check"]);
  assert.equal(new Set(SETTINGS_SUBS.map((s) => s.key)).size, SETTINGS_SUBS.length);
  assert.ok(SETTINGS_SUBS.every((s) => s.label && s.hint), "有一格没写名字或提示");
});

check("认不出的二级（手敲的、老的、半截的）落回第一格，不给一屏空白", () => {
  assert.equal(pickSub(SETTINGS_SUBS, "bogus").key, "config");
  assert.equal(pickSub(SETTINGS_SUBS, "").key, "config");
  assert.equal(pickSub(SETTINGS_SUBS, undefined).key, "config");
});

check("没有二级的模块（运行台这类）拿到的是 null，外壳据此不画子导航条", () => {
  assert.equal(pickSub(undefined, "x"), null);
  assert.equal(pickSub([], "x"), null);
});

// —— 菜单按角色与功能位收窄（web/src/navGrant.js）——
const NAV_FIX = [
  { hash: "#/run", label: "业务流程台" },
  { hash: "#/sim", label: "AI 值守模拟" },
  { hash: "#/ops", label: "任务运维中心" },
  { hash: "#/settings", label: "设置", subs: SETTINGS_SUBS },
];
const subKeys = (navs, hash) => (navs.find((n) => n.hash === hash) || { subs: [] }).subs.map((s) => s.key);
const hashes = (navs) => navs.map((n) => n.hash);

check("超管六格全在，设置那一格六屏都给", () => {
  const navs = navView("admin", [], NAV_FIX);
  assert.deepEqual(hashes(navs), ["#/run", "#/sim", "#/ops", "#/settings"]);
  assert.deepEqual(subKeys(navs, "#/settings"), SETTINGS_SUBS.map((s) => s.key));
});

check("租户一格都没勾：只剩任务运维中心", () => {
  assert.deepEqual(hashes(navView("tenant", [], NAV_FIX)), ["#/ops"]);
});

check("勾了一级入口（#/sim）：那一格出现，设置照旧不出现", () => {
  const navs = navView("tenant", ["#/sim"], NAV_FIX);
  assert.deepEqual(hashes(navs), ["#/sim", "#/ops"]);
});

check("勾的是二级入口（#/settings/tenantcfg）：设置出现，但只放开租户参数那一屏", () => {
  const navs = navView("tenant", ["#/settings/tenantcfg"], NAV_FIX);
  assert.deepEqual(hashes(navs), ["#/ops", "#/settings"]);
  assert.deepEqual(subKeys(navs, "#/settings"), ["tenantcfg"]);
});

check("整格被放开时（entry 写在一級）二级不收窄", () => {
  const navs = navView("tenant", ["#/settings"], NAV_FIX);
  assert.deepEqual(subKeys(navs, "#/settings"), SETTINGS_SUBS.map((s) => s.key));
});

check("配置分组：清单和顺序都跟着后端走，前端不写死组名", () => {
  const g = { 存储: [1], 回调: [2, 3] };
  assert.deepEqual(configGroupView(g, "").keys, ["存储", "回调"]);
  assert.equal(configGroupView(g, "").active, "存储");
  assert.equal(configGroupView(g, "回调").active, "回调");
  // 后端删了某个组、地址栏上还挂着旧名字：落回首组，不渲染一张空表
  assert.equal(configGroupView(g, "已改名的组").active, "存储");
  assert.deepEqual(configGroupView(null, "x"), { keys: [], active: "" });
});

check("分组深链：第一组不进 URL，中文组名编码后能读回来", () => {
  assert.equal(buildConfigHash("存储", "存储"), "#/settings/config");
  assert.equal(parseNav(buildConfigHash("回调", "存储")).params.group, "回调");
});

// 租户参数屏用同一个函数写地址：切组时如果只带 group，?tenant= 就丢了，
// 页面会掉回「第一家」—— 人刚在这一家改到一半，翻个组回来编辑的是别家。
check("租户屏切组不丢这一家：base 换成 tenantcfg 且 ?tenant= 跟着走", () => {
  const hashed = parseNav(buildConfigHash("回调", "存储",
    { base: "#/settings/tenantcfg", tenant: "tn_8f2a" }));
  assert.equal(hashed.top, "#/settings");
  assert.equal(hashed.sub, "tenantcfg");
  assert.equal(hashed.params.tenant, "tn_8f2a");
  assert.equal(hashed.params.group, "回调");
  // 平台屏（不带 keep）地址与老写法逐字相同
  assert.equal(buildConfigHash("存储", "存储", {}), "#/settings/config");
});

// —— 模型档位那一格（modelOptions.js）——
// 这一格的失败形态不是报错，是「看着像没配」：当前值不在清单里时 select 会落到第一格
// （留空），人以为自己没配，实际配着一个清单外的名字。下面几条就是把这种静默错钉住。
const M_ON = { name: "qwen3.8-flash", label: "千问极速", purpose: "text", purpose_label: "文本",
               thinking: "on", thinking_label: "认这个参数", status: "enabled", registered: true };
const M_OFF = { name: "legacy-max", label: "", purpose: "text", purpose_label: "文本",
                thinking: "off", thinking_label: "不认这个参数", status: "disabled", registered: true };
const M_RAW = { name: "qwen-max", label: "", purpose: "", purpose_label: "待确认",
                thinking: "auto", thinking_label: "按模型族判（没表态）", status: "enabled", registered: false };

check("留空和「自己填一个名字」两格永远在：清单是候选，不是闸门", () => {
  for (const list of [[], [M_ON], null]) {
    const opts = modelOptions(list, "", "留空 = 跟随设置中心");
    assert.equal(opts[0].value, "");
    assert.equal(opts[0].label, "留空 = 跟随设置中心");
    assert.equal(opts[opts.length - 1].value, CUSTOM);
  }
});

check("当前值不在清单里 → 补一格并写明「当前正用着」，不许显示成留空", () => {
  const opts = modelOptions([M_ON], "deepseek-v3", "");
  const hit = opts.find((o) => o.value === "deepseek-v3");
  assert.ok(hit, "当前值被吞了：select 会显示成第一格（留空）");
  assert.equal(hit.kind, "current");
  assert.match(hit.label, /当前正用着/);
});

check("当前值就在清单里 → 不再补一格（同一个名字出现两次会让人以为配了两处）", () => {
  const opts = modelOptions([M_ON, M_RAW], "qwen-max", "");
  assert.equal(opts.filter((o) => o.value === "qwen-max").length, 1);
  assert.equal(opts.find((o) => o.value === "qwen-max").kind, "inuse");
});

check("停用行不剔掉、标「已停用」；在用未登记的标「未登记」", () => {
  const opts = modelOptions([M_ON, M_OFF, M_RAW], "legacy-max", "");
  assert.match(opts.find((o) => o.value === "legacy-max").label, /已停用/);
  assert.match(opts.find((o) => o.value === "qwen-max").label, /未登记/);
  assert.equal(opts.find((o) => o.value === "legacy-max").value, "legacy-max");
});

check("清单里重名收敛成一格；没名字的脏行直接跳过", () => {
  const opts = modelOptions([M_ON, { ...M_ON }, null, {}, { name: "" }], "", "");
  assert.equal(opts.filter((o) => o.value === M_ON.name).length, 1);
  assert.equal(opts.length, 3); // 留空 + 那一格 + 自己填
});

check("清单还没回来时不下结论：null 和「空清单」不是一回事", () => {
  assert.equal(modelHint(null, "deepseek-v3"), "");
  assert.match(modelHint([], "deepseek-v3"), /还没登记/);
  assert.equal(modelHint([M_ON], ""), "");        // 留空 = 跟随，没什么可说
  assert.equal(modelHint([M_ON], "  "), "");
});

check("选中之后那行小字说用途和能力，说法来自后端不写死在前端", () => {
  assert.equal(modelHint([M_ON], M_ON.name), "文本 · 认这个参数");
  assert.match(modelHint([M_OFF], M_OFF.name), /已停用（仍会照发/);
  assert.match(modelHint([M_RAW], M_RAW.name), /按模型族判/);
  assert.match(modelHint([M_RAW], M_RAW.name), /补一行/);
  // 前后空格不该让人被判成「没登记」
  assert.equal(modelHint([M_ON], " qwen3.8-flash "), "文本 · 认这个参数");
});

check("租户那一屏把「去设置→大模型登记」换掉：那一格他们看不见", () => {
  const own = "这个名字不在你们这一档的清单里：填了会照发，网关不认就是这次调用失败。";
  // 清单里没有这个名字 → 说他能办的那句，而不是「去登记一行」
  assert.equal(modelHint([], "deepseek-v3", own), own);
  assert.equal(modelHint(null, "deepseek-v3", own), "");   // 清单还没回来仍然不下结论
  // 在清单里的行：只留这一档本身的说法，台账那句「还没登记」不再出现
  assert.doesNotMatch(modelHint([M_RAW], M_RAW.name, own), /补一行|没登记/);
  assert.match(modelHint([M_RAW], M_RAW.name, own), /按模型族判/);
  assert.match(modelHint([M_RAW], M_RAW.name), /补一行/);  // 不传第三参 = 超管那一份不变
});

check("附加信息为空时光显示名字，不拖一对空括号", () => {
  assert.equal(optionLabel({ name: "x", registered: true, status: "enabled" }), "x");
  assert.equal(optionLabel(M_ON), "qwen3.8-flash（千问极速 · 文本）");
});

// 「调试」按钮背后的判据（debugRun.js）：什么时候该跟任务、内容该塞进哪个字段。
check("直调那条：queued 和 running 都要跟，done 不跟但任务号留着", () => {
  assert.deepEqual(followTarget({ data: { status: "queued", task_id: "t-1" } }),
                   { taskId: "t-1", watching: true });
  assert.deepEqual(followTarget({ data: { status: "running", task_id: "t-1" } }),
                   { taskId: "t-1", watching: true });
  assert.deepEqual(followTarget({ data: { status: "done", task_id: "t-1" } }),
                   { taskId: "", watching: false });
});

check("任务那条：pending 要跟，succeeded/failed/canceled/awaiting 都算停", () => {
  assert.equal(followTarget({ data: { status: "pending", task_id: "t-2" } }).watching, true);
  for (const s of ["succeeded", "failed", "canceled", "awaiting"]) {
    assert.equal(isTerminal(s), true, s);
  }
});

check("没回 task_id（同步跑完的直调、被拒的请求）→ 不跟；信封为空也不崩", () => {
  assert.deepEqual(followTarget({ data: { status: "done" } }), { taskId: "", watching: false });
  assert.deepEqual(followTarget(null), { taskId: "", watching: false });
  assert.deepEqual(followTarget({}), { taskId: "", watching: false });
});

check("后端新加一个不认识的状态 → 当没跑完继续跟，不当终态停掉", () => {
  // 停早了是「看不见结果」，跟多了人还能点「停止跟随」—— 两个错里挑能救回来的那个
  assert.equal(isTerminal("paused"), false);
  assert.equal(followTarget({ data: { status: "paused", task_id: "t-3" } }).watching, true);
});

check("登记任务那条路的内容塞进 input，直调那条塞在顶层，且不改原对象", () => {
  const task = { type: "tag_extract", input: { text: "<占位>" } };
  const next = writeContent(task, "text", "真对话");
  assert.deepEqual(next, { type: "tag_extract", input: { text: "真对话" } });
  assert.equal(task.input.text, "<占位>", "原对象被改了");
  const direct = { text: "<占位>", wait_secs: 0 };
  assert.deepEqual(writeContent(direct, "text", "真对话"),
                   { text: "真对话", wait_secs: 0 });
});

check("空串、只有空白、非字符串都不算「一条真提交过的内容」", () => {
  for (const v of ["", "   ", null, undefined, 123, {}, ["a"]]) {
    assert.equal(isRealContent(v), false, JSON.stringify(v));
  }
  assert.equal(isRealContent("客户：你好"), true);
});

// 任务号下面两枚按钮的出现判据。awaiting 这一条是重点：它自己永远不会变（得有人点续跑），
// 但后端允许直接取消 —— 判据写反就是「挂起的那条不能取消、反倒给一个白打接口的继续跟随」。
check("继续跟随只对还在动的任务；取消对一切没落定的状态（含 awaiting）", () => {
  for (const s of ["", "pending", "queued", "running", "canceling"]) {
    assert.deepEqual(debugActions(s), { follow: true, cancel: true }, s);
  }
  assert.deepEqual(debugActions("awaiting"), { follow: false, cancel: true });
  for (const s of ["done", "succeeded", "failed", "canceled"]) {
    assert.deepEqual(debugActions(s), { follow: false, cancel: false }, s);
  }
});

// —— AI 值守「推这条报警」带出去的配置 ——
// 这一段钉的是一条真出过的洞：勾选框写 config.mute_abstract，推送时手写的 config 只列
// 四个键，那条勾从来没离开过页面。键集少一个就是静默丢掉用户的一项设置。
check("推送带出去的配置：八个键一个不少，环境类干扰那一条真在里面", () => {
  const p = alarmConfigPayload({
    scene: "园区", focus_events: ["人员进入"], mute_events: ["宠物出现"],
    mute_abstract: true, time_ranges: [{ start: "22:00", end: "08:00" }], region: "东门",
    regions: [{ name: "门口", bbox: [0, 0, 0.5, 0.5] }],
    watch_objects: ["电动车"], days: ["周六", "周日"],
  });
  assert.deepEqual(Object.keys(p).sort(),
                   ["days", "focus_events", "mute_abstract", "mute_events", "region",
                    "regions", "time_ranges", "watch_objects"]);
  // 老字段那一格仍要折得进来：界面上任何一处还在写 time_range 时，配置不能变成没设时段
  assert.deepEqual(alarmConfigPayload({ time_range: { start: "09:00", end: "11:00" } })
                     .time_ranges, [{ start: "09:00", end: "11:00" }]);
  assert.deepEqual(p.regions, [{ name: "门口", bbox: [0, 0, 0.5, 0.5] }],
                   "几何区域原样带出去：后端拿它算 targets[].in_region");
  assert.deepEqual(p.watch_objects, ["电动车"],
                   "点名要坐标的那一格也要带出去，否则后端永远收不到");
  assert.deepEqual(p.days, ["周六", "周日"],
                   "生效日（12-06 那一格）也要带出去：漏了它，客户勾的「周末」等于没勾");
  assert.equal(p.mute_abstract, true);
  assert.equal("scene" in p, false, "scene 只影响替身剧本，识别接口没有这一格");
});

check("没勾 / 没配过的格子给得出确定值，不带 undefined 出去", () => {
  const p = alarmConfigPayload({});
  assert.deepEqual(p, {
    focus_events: [], mute_events: [], mute_abstract: false,
    time_ranges: [], region: null, regions: null, watch_objects: null, days: [],
  });
  assert.equal(alarmConfigPayload(undefined).mute_abstract, false);
  assert.deepEqual(alarmConfigPayload(undefined).days, [],
                   "没配生效日 = 空表（每天），不是 undefined、也不是 null");
});

check("界面那句「带出去的配置」把五项都说出来，且跟着勾选变", () => {
  const on = configSummary({ focus_events: ["人员进入"], mute_abstract: true,
                             time_range: { start: "22:00", end: "08:00" }, region: "东门" });
  assert.match(on, /环境类干扰 无有效目标时不提醒/);
  assert.match(on, /重点关注 人员进入/);
  // 跨天必须写「次日」，跟后端 alarm_core.tr_text 同一口径；非跨天保持 09:00~18:00 那种写法。
  assert.match(on, /时间段 当天 22:00 至次日 08:00/);
  assert.match(configSummary({ time_range: { start: "09:00", end: "18:00" } }),
               /时间段 09:00~18:00/);
  assert.match(on, /区域 东门/);
  // 带几何区域时那句要把「只报位置、不过滤」说出来：这一格的口径是宏视自己判推送
  assert.match(configSummary({ regions: [{ name: "门口", bbox: [0, 0, 0.5, 0.5] }] }),
               /几何区域 1 块（只报位置，不过滤）/);
  assert.doesNotMatch(on, /几何区域/, "没配几何区域时这句不该出现");
  // 生效日同理：配了才念，没配（= 每天）不天天念一遍
  assert.match(configSummary({ days: ["周六", "周日"], time_range: { start: "22:00", end: "08:00" } }),
               /生效日 周六、周日/);
  assert.doesNotMatch(on, /生效日/, "没配生效日时这句不该出现");
  const off = configSummary({});
  assert.match(off, /环境类干扰 不额外压/);
  assert.match(off, /时间段 全天/);
  assert.match(off, /区域 （不限）/);
  // 语义翻正以后这句不许再回到「有目标也压掉」的说法
  assert.equal(/整类不提醒|只记录不报警/.test(on + off), false);
});

check("规则是对象写法（{label, regions}）时，那句里不许出现 [object Object]", () => {
  // 11-30 起规则可以是对象写法，而这里以前直接 join —— 用户在自己屏幕上看到的
  // 不是他配的那条规则，是一个类型名。上面那条断言只喂了字符串写法，所以没抓到。
  const obj = configSummary({
    focus_events: [{ label: "两只猫出现", regions: ["门口"] }, "人员出现"],
    mute_events: [{ label: "车辆出现", regions: [] }],
  });
  assert.match(obj, /重点关注 两只猫出现（仅 门口）、人员出现/);
  assert.match(obj, /勿扰 车辆出现/);
  assert.doesNotMatch(obj, /\[object/, "拼出来的那句必须是人话");
  assert.equal(ruleText({ label: "人员出现", regions: ["门口", "车道"] }),
               "人员出现（仅 门口、车道）");
  assert.equal(ruleText("人员出现"), "人员出现");
  assert.equal(ruleText({ regions: ["门口"] }), "", "没有写法就不编一个");
});

check("时间段只填一边：值留在屏幕上，配置仍是没设时段", () => {
  // 这条钉的是 11-25 报的「时间框没法选」：判据本身没错（半条规则不能发给后端），
  // 错在把「不发」实现成「抹掉」—— 填完开始时间，配置被写回 null，重绘把那一格抹回 --:--。
  const empty = { time_ranges: [] };

  // 第一步：只填开始。值必须留在草稿里，配置仍是没设时段
  const a = mergeTimeRange(empty, shownTimeRange(empty, null), "start", "22:00");
  assert.deepEqual(a.draft, { start: "22:00", end: "" }, "填过的那一格没留在草稿里，屏幕上就会自己消失");
  assert.deepEqual(a.config.time_ranges, [], "只填一边不该发半条规则");
  assert.equal(shownTimeRange(a.config, a.draft).start, "22:00");

  // 第二步：再填结束。上一格在**草稿**里，不在配置里 —— 判据若从 config 读就会把 22:00 丢掉
  const b = mergeTimeRange(a.config, shownTimeRange(a.config, a.draft), "end", "08:00");
  assert.equal(b.draft, null, "两边齐了就该提交，不留草稿");
  assert.deepEqual(b.config.time_ranges, [{ start: "22:00", end: "08:00" }]);

  // 清空：配置与草稿一起归零，不能留个半截草稿让输入框显示旧值
  const c = clearTimeRange(b.config);
  assert.deepEqual(c.time_ranges, []);
  assert.deepEqual(shownTimeRange(c, null), { start: "", end: "" });

  // 反向：已经设好的窗，用户清掉其中一格 → 配置回到没设时段，屏幕仍显示他改剩下的那格
  const d = mergeTimeRange(b.config, shownTimeRange(b.config, null), "start", "");
  assert.deepEqual(d.config.time_ranges, []);
  assert.deepEqual(d.draft, { start: "", end: "08:00" });

  // 跨天与全天两种写法都由 timeText 说破，这里只确认提交出去的是原始两个钟点
  assert.deepEqual(mergeTimeRange(empty, { start: "08:00", end: "" }, "end", "22:00")
                     .config.time_ranges, [{ start: "08:00", end: "22:00" }]);
  // 几段时间念成一句（与后端 windows_text 同一顿号），② 那一栏摘要与推送出去的是同一份
  assert.equal(winsText({ time_ranges: [{ start: "09:00", end: "11:00" },
                                         { start: "22:00", end: "08:00" }] }),
               "09:00~11:00、当天 22:00 至次日 08:00");
  assert.deepEqual(winsOf({ time_range: { start: "09:00", end: "11:00" } }),
                   [{ start: "09:00", end: "11:00" }]);
});

// —— ① 那一屏（H5）跨窗口发上来的消息 ——
check("跨窗口这条链只认同源发来的那两种消息", () => {
  const cfg = { scene: "商铺/门店", focus_events: ["人员进入"],
                time_range: { start: "22:00", end: "08:00" } };
  assert.deepEqual(hostEvent({ zhiliuH5: "saved", config: cfg }, true), { saved: cfg });
  assert.deepEqual(hostEvent({ zhiliuH5: "session", session: "sim-abc" }, true), { session: "sim-abc" });
  // 外站页面也能往我们的窗口 postMessage：这一条必须整条丢掉，否则一个假消息就能改配置
  assert.equal(hostEvent({ zhiliuH5: "saved", config: cfg }, false), null);
  assert.equal(hostEvent({ zhiliuH5: "session", session: "sim-abc" }, false), null);
  assert.equal(hostEvent({ zhiliuH5: "other" }, true), null);
  assert.equal(hostEvent(null, true), null);
  assert.equal(hostEvent("saved", true), null);
  // 缺值的两条都不该动状态：空会话号会让顶部那枚徽章变成「会话 」（空格），
  // 没有 config 的 saved 会把 ② 整栏抹成空配置
  assert.equal(hostEvent({ zhiliuH5: "session", session: "  " }, true), null);
  assert.equal(hostEvent({ zhiliuH5: "saved" }, true), null);
  assert.equal(hostEvent({ zhiliuH5: "saved", config: [1, 2] }, true), null);
});

const bad = cases.filter((c) => !c.ok);
for (const c of cases) {
  console.log(`${c.ok ? "OK  " : "FAIL"} ${c.name}${c.detail ? " —— " + c.detail : ""}`);
}
console.log(
  `大页签判据与深链断言：${cases.length} 项 / 红 ${bad.length}`
);
process.exit(bad.length ? 1 : 0);
