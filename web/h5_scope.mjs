// H5 那份交付物的离线断言：不要浏览器、不 mock 接口、不碰开发库。
//
// 为什么要有这一份：11-24 删演示分支时把函数 `renderMode` 删了，两处调用点留着 ——
// `node --check` 只判语法，照样过；页面看起来也正常（断点之前的渲染都跑了），
// 但 boot() 从那一行就抛出去，**后面那句读服务清单的代码再也没执行过**：
// 值域、推荐表、默认那一张图，全部停在代码默认值上，界面上只有一行小字说「演示值域」。
// 这类「删了一半」的错在交付物里是静默的，所以这里钉两条：
//   ① 被调用但全文没声明过的函数名（= 删函数时漏掉的调用点）；
//   ② `$("某个id")` / getElementById 指到一个 HTML 里不存在的 id（= 删按钮时漏掉的取元素）。
import fs from "node:fs";
import path from "node:path";
import assert from "node:assert/strict";

const FILE = path.resolve(import.meta.dirname, "../deliverables/AI值守-H5设置界面模拟/index.html");
const html = fs.readFileSync(FILE, "utf-8");
const scripts = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].map((m) => m[1]);
assert.ok(scripts.length >= 1, "内联脚本一块都没抓到，检查 <script> 标签");
const js = scripts.join("\n");

// 浏览器与 JS 自带的名字不算是「我方函数」
const GLOBALS = new Set([
  "if", "for", "while", "switch", "catch", "return", "typeof", "function", "new", "do", "else",
  "try", "await", "async", "yield", "void", "delete", "in", "of", "case",
  "Array", "Object", "JSON", "Math", "Number", "String", "Boolean", "Date", "RegExp", "Error",
  "Promise", "Map", "Set", "WeakMap", "Symbol", "Intl", "BigInt",
  "parseInt", "parseFloat", "isNaN", "isFinite", "encodeURIComponent", "decodeURIComponent",
  "encodeURI", "decodeURI", "setTimeout", "setInterval", "clearTimeout", "clearInterval",
  "requestAnimationFrame", "structuredClone", "fetch", "alert", "confirm", "prompt",
  "Blob", "File", "FileReader", "FormData", "URL", "Image", "Audio", "Event", "CustomEvent",
  "KeyboardEvent", "MouseEvent", "PointerEvent", "TouchEvent", "DragEvent", "ErrorEvent",
  "document", "window", "navigator", "location", "history", "console", "localStorage",
  "sessionStorage", "screen", "self", "crypto", "btoa", "atob", "getComputedStyle",
  // CSS 函数会出现在 style 字符串里（calc/min/max/translate…），不是我方函数名
  "calc", "var", "env", "min", "max", "clamp", "translate", "translateX", "translateY",
  "rotate", "scale", "rgba", "rgb", "hsl", "cubic", "steps", "url", "linear", "radial",
]);

/* 判「那句旧写法还留着没有」之前先把注释剥掉：新写的说明里会引用被撤掉的那一行原句，
   不剥就会自己写的注释把自己判红（12-13 加 ⑬⑭ 时撞过一次）。 */
const noComments = (src) => src.replace(/\/\*[\s\S]*?\*\//g, "").replace(/^[ \t]*\/\/.*$/gm, "");

const cases = [];
const check = (name, fn) => {
  try { fn(); cases.push({ name, ok: true }); }
  catch (e) { cases.push({ name, ok: false, detail: String(e.message).split("\n")[0] }); }
};

// —— ① 调用了但没声明的名字 ——
check("没有一个函数是「删了定义、留着调用点」的", () => {
  const declared = new Set();
  for (const m of js.matchAll(/(?:^|\s)(?:async\s+)?function\s+([A-Za-z_$][\w$]*)/g)) declared.add(m[1]);
  for (const m of js.matchAll(/(?:^|\s)(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=/g)) declared.add(m[1]);
  // 解构与参数里的名字也算声明（`({x} = ...)`, `function f(x)`）—— 保守起见把参数一并抓进来
  for (const m of js.matchAll(/function\s*[A-Za-z_$\w]*\s*\(([^)]*)\)/g)) {
    m[1].split(",").forEach((p) => {
      const n = p.trim().replace(/[=?].*$/, "").trim();
      if (/^[A-Za-z_$][\w$]*$/.test(n)) declared.add(n);
    });
  }
  const called = new Map();
  for (const m of js.matchAll(/(?:^|[^.\w$])([a-z_$][\w$]*)\s*\(/g)) {
    const n = m[1];
    if (GLOBALS.has(n) || declared.has(n)) continue;
    if (!called.has(n)) called.set(n, js.slice(0, m.index).split("\n").length);
  }
  assert.deepEqual([...called.keys()], [], `这些名字被调用但全文没声明：${[...called.entries()].map(([k, v]) => k + "@" + v).join(", ")}`);
});

// —— ② 取元素取不到 ——
check("每个 $() 与 getElementById 指的 id 都在 HTML 里", () => {
  const ids = new Set([...html.matchAll(/\sid="([^"]+)"/g)].map((m) => m[1]));
  const wanted = new Set();
  for (const m of js.matchAll(/\$\(\s*"([^"]+)"\s*\)/g)) wanted.add(m[1]);
  for (const m of js.matchAll(/getElementById\(\s*"([^"]+)"\s*\)/g)) wanted.add(m[1]);
  const missing = [...wanted].filter((w) => !ids.has(w));
  assert.deepEqual(missing, [], `HTML 里没有这些 id：${missing.join(", ")}`);
});

// —— ③ 动态建出来的 id（弹层之类）也要能查到：靠 data-close / openLayer 的字面量兜 ——
check("openLayer 与 data-close 指的层 id 都存在", () => {
  const ids = new Set([...html.matchAll(/\sid="([^"]+)"/g)].map((m) => m[1]));
  const used = new Set();
  for (const m of js.matchAll(/openLayer\(\s*"([^"]+)"|closeLayer\(\s*"([^"]+)"/g)) used.add(m[1] || m[2]);
  for (const m of html.matchAll(/data-close="([^"]+)"/g)) used.add(m[1]);
  const missing = [...used].filter((u) => !ids.has(u));
  assert.deepEqual(missing, [], `这些层找不到对应的元素：${missing.join(", ")}`);
});

// —— ④ 识别 ≠ 选中 ——
check("AI 认回来的候选区域一块都不预选，亮由那句话决定", () => {
  const fn = js.match(/async function recognizeRegions\([\s\S]*?\n\}/);
  assert.ok(fn, "找不到 recognizeRegions");
  assert.match(fn[0], /on: false/, "recognizeRegions 里候选块要给 on:false（虚线待点亮）");
  assert.doesNotMatch(fn[0], /on: true/, "识别那一步出现 on:true = 又变回「一认完就全选中」");
  assert.match(js, /function lightHit\(cfg\)/, "点亮命中块的那一步（lightHit）不见了");
});

// —— ⑤ 确认屏的三个动作 ——
check("pending_confirm 那一屏给的是「确认 / 新增一块 / 改这几块」", () => {
  const blk = js.match(/if \(st === "pending_confirm"\) \{[\s\S]*?\n      \}/);
  assert.ok(blk, "找不到 pending_confirm 那一屏的渲染");
  ["data-confirm", "data-add", "data-edit"].forEach((a) =>
    assert.ok(blk[0].includes(a), `确认屏少了 ${a} 这个动作`));
  ["confirmNl", "addRegionFor", "applyToScene"].forEach((f) =>
    assert.ok(new RegExp(`function ${f}\\(`).test(js), `${f} 声明不见了，按钮会点了没反应`));
});

// —— ⑥ 落库只交点亮过的块 ——
check("两条保存路都只送已点亮的块（draft(true)）", () => {
  ["btnSave", "btnConfirmSave"].forEach((id) => {
    const blk = js.match(new RegExp(`\\$\\("${id}"\\)\\.addEventListener[\\s\\S]{0,320}`));
    assert.ok(blk, `找不到 ${id} 的点击处理`);
    assert.match(blk[0], /draft\(true\)/, `${id} 落库必须用 draft(true)，否则虚线候选会混进客户的选择`);
  });
});

// —— ⑦ 「全天检测」开了，时间框与那句说明都不许留 ——
check("hidden 属性真能隐藏（有一条 CSS 压住带 display 的规则）", () => {
  const css = [...html.matchAll(/<style>([\s\S]*?)<\/style>/g)].map((m) => m[1]).join("\n");
  assert.match(css, /\[hidden\]\s*\{[^}]*display\s*:\s*none\s*!important/, "CSS 里少了 [hidden]{display:none !important}：.timerow 是 flex，会把浏览器的 hidden 默认值盖掉，「全天检测」开着时两个时间框照旧露着（他 11-30 圈出来过）");
  assert.match(js, /\$\("timeRow"\)\.hidden = S\.allDay/, "时间框的显隐没跟着「全天检测」走");
  assert.match(js, /\$\("timeHint"\)\.hidden = S\.allDay/, "那句跨天说明没跟着时间框一起收");
});

// —— ⑧ 删除/改名的热区不许缩回 chip 本体里 ——
check("✎ 与 × 各自是一块够大的热区，删除还进撤销历史", () => {
  const css = [...html.matchAll(/<style>([\s\S]*?)<\/style>/g)].map((m) => m[1]).join("\n");
  const rule = css.match(/\.rchip \.x\{[^}]*\}/);
  assert.ok(rule, "找不到 .rchip .x 这条规则");
  assert.match(rule[0], /min-height\s*:\s*24px/, "× 的热区高度缩回去了：chip 本体 24px，14px 的字面点偏 5px 就落到 chip 上 = 勾选/取消，客户读成「删不掉」");
  assert.match(rule[0], /min-width\s*:\s*20px/, "× 的宽度热区缩回去了");
  const fn = js.match(/function renderRegionChips\([\s\S]*?\n\}/);
  assert.ok(fn, "找不到 renderRegionChips");
  assert.match(fn[0], /closest\("\[data-ren\],\[data-del\]"\)/, "点的是哪个动作要用 closest 认，光看 e.target 会漏掉撑开后的热区");
  assert.match(fn[0], /S\.hist\.push\(JSON\.parse\(JSON\.stringify\(S\.regions\)\)\)/, "删掉一块要进撤销历史（那是模型看了 7 秒才认出来的）");
});

// —— ⑨ 追问候选那一排 ——
check("可点选项两屏都画：追问屏与确认屏（12-07「建议 + 点选」）", () => {
  const render = js.match(/if \(\(st === "clarify" \|\| st === "pending_confirm"\)[\s\S]*?\n      \}/);
  assert.ok(render, "确认屏那一支没接可点选项：模型给了 nearest 也画不出来");
  assert.match(render[0], /m\.clarify\.options\.map/, "选项没被映射成按钮");
  assert.match(render[0], /data-opt=/, "按钮要带 data-opt，answerOpt 才认得出点的是哪一个");
});

check("clarify 那一格在构造气泡时真的给了（渲染读的是它）", () => {
  const build = js.match(/const m = \{role: "ai"[\s\S]*?\};/);
  assert.ok(build, "找不到成功那一趟的气泡构造点（这一条要跟着改写法）");
  // 渲染分支那一半由上面那条「两屏都画」管；这里只钉 12-05 那个真 bug：
  // 接口回了 data.clarify.options、渲染也读 m.clarify.options，但构造时从来没给过这一格，
  // 于是那一排一次都没画出来过 —— 页面不报错、接口也没错，缺的只是中间那一格。
  assert.match(build[0], /clarify:\s*d\.clarify/,
    "渲染读 m.clarify，构造却没给这一格 = 候选项永远不画（接口回了也没用）");
});

// —— ⑩ note 这一句要看得见 ——
check("note 在构造气泡时给了、渲染两版任一非空都画", () => {
  const build = js.match(/const m = \{role: "ai"[\s\S]*?\};/);
  assert.ok(build, "找不到成功那一趟的气泡构造点");
  // 12-08 客户照出来的同一形状：接口回包里有 note，页面上一个字都看不到。
  // 构造只给了 note_display、渲染判的是 m.note —— 中文会话后端根本不发 note_display，
  // 于是这一句从来没画出来过。两头都得钉。
  assert.match(build[0], /note:\s*d\.note/,
    "构造没给 m.note：渲染判 m.note 就永远为假，note 只在接口回包里存在");
  assert.match(js, /m\.note \|\| m\.note_display/,
    "渲染只判 m.note：外语那一屏只回 note_display 时同样画不出来");
});

// —— ⑪ 超时接回那一屏：内容与正常回包同源 ——
check("接回那一屏也带 note 与出路那排", () => {
  const poll = js.match(/async function pollTask\(i\)[\s\S]*?\n    \}/);
  assert.ok(poll, "找不到 pollTask：超时接回那条路没了");
  // 12-08 客户照出来的缺口：慢的那一次接回来只有问句和候选，
  // 「这句我按 X 设的」与「换成这些说法试试」两样都不见 —— 同一个问题两屏不一样。
  assert.match(poll[0], /note:\s*p\.note \|\| null/,
    "接回那一屏没带 note：慢轮次少一句解释");
  assert.match(poll[0], /alternatives:\s*p\.alternatives \|\| null/,
    "接回那一屏没带出路那排：慢轮次少一排可换的说法");
});

// —— ⑫ 生效日那一行 ——
check("生效日这一行有渲染、有点击处理、也真进了 draft()", () => {
  assert.match(js, /function renderDays\(\)/, "renderDays 不见了：那一排 chip 没人画");
  assert.match(js, /\$\("dayChips"\)\.addEventListener\("click"/,
    "dayChips 没有点击处理：画出来点不动，和没画一样");
  assert.match(js, /days:\s*S\.days\.slice\(\)/,
    "draft() 没带 days：界面上勾了日子，发出去的配置里却没有这一格");
  assert.match(js, /S\.days = WEEK\.filter\(d => \(cfg\.days \|\| \[\]\)\.indexOf\(d\) >= 0\)/,
    "接口回来的 config.days 没同步回页面：下一句会把客户刚勾的日子顶掉");
});

// —— ⑬ 整图是独立状态：既不预勾，也不等于「把块全勾上」 ——
check("开局五块都是候选，整图不靠预勾几块来表达（12-13 他这条）", () => {
  const seed = js.match(/const DEVICES = \{[\s\S]*?\n\};/);
  assert.ok(seed, "找不到 DEVICES 那份演示机位定义");
  assert.doesNotMatch(seed[0], /on:\s*true/,
    "种子块里出现 on:true = 客户一句没说的整图状态，落库份已经带着两块了");
});
check("亮哪几块由这条挂的块决定；一块都没挂就全灭（回到整图）", () => {
  const fn = js.match(/function lightHit\(cfg\) \{[\s\S]*?\n\}/);
  assert.ok(fn, "找不到 lightHit");
  assert.match(fn[0], /r\.on = hit;/,
    "lightHit 没做精确赋值：上一句的勾会留在图上，屏上写「整张画面」而 regions 还带着块");
  assert.doesNotMatch(noComments(fn[0]), /if \(!used\.length\) return/,
    "lightHit 在没挂块时早退：那正是「整图 ≠ 全勾」被写成「整图 = 保留旧勾」的地方");
});

// —— ⑭ 选定/取消要精确赋值，不许只加不减 ——
check("勾某几块时没勾上的要灭（ASKS.region.commit 只做精确赋值）", () => {
  const fn = js.match(/commit: \(picked, m\) => \{[\s\S]*?\n    \},/);
  assert.ok(fn, "找不到 ASKS.region.commit");
  assert.match(fn[0], /r\.on = picked\.indexOf\(r\.name\) >= 0;/,
    "commit 没做精确赋值：从两块改成一块，图上还亮着三块");
  assert.doesNotMatch(noComments(fn[0]), /if \(picked\.indexOf\(r\.name\) >= 0\) r\.on = true;/,
    "commit 里留着「只加不减」那一句");
});

// —— ⑮ 双向同步：图上改勾 → 规则绑定与整屏读数跟着走 ——
check("syncBlocks 把图上的勾刷进这条规则，并整屏重画", () => {
  const fn = js.match(/function syncBlocks\(\) \{[\s\S]*?\n\}/);
  assert.ok(fn, "syncBlocks 不见了：图上勾与文本要各写一份，迟早对不上");
  assert.match(fn[0], /S\.regions\.filter\(r => r\.on\)\.map\(r => r\.name\)/,
    "没从图上的勾取块名（勾着块 = 区域模式，一块都不勾 = 整图）");
  assert.match(fn[0], /S\.evScope\[e\] = names\.slice\(\)/, "勾了块没写进这条规则的绑定");
  assert.match(fn[0], /delete S\.evScope\[e\]/, "全不选时没把绑定摘掉 —— 整图要的是 regions 空，不是保留旧块");
  assert.match(fn[0], /refreshAll\(\);/, "同步完没整屏重画：模板那句、状态条、落库预览停在旧的一份");
});
["renderRegionChips", "btnRegionNone", "btnRegionReset", "btnUndo"].forEach((where) => {
  check(`改勾的出口都接上了 syncBlocks：${where}`, () => {
    // 按钮的处理函数有的是单行箭头体，按「取那一句往后 420 字」取片段最稳（跨行正则会漏）
    const blk = where === "renderRegionChips"
      ? js.match(/function renderRegionChips\(\) \{[\s\S]*?\n\}/)
      : (() => {
          const i = js.indexOf(`$("` + where + `").addEventListener("click"`);
          return i < 0 ? null : { 0: js.slice(i, i + 420) };
        })();
    assert.ok(blk, `找不到 ${where} 的点击处理`);
    assert.match(blk[0], /syncBlocks\(\);/,
      `${where} 只重画不同步：屏上亮了、文本与落库份不动（12-13 走查量的就是这一处）`);
  });
});
check("画面上拉新框 / 点一下选中取消也接上 syncBlocks", () => {
  const up = js.match(/shot\.addEventListener\("pointerup"[\s\S]*?\n  \}\);/);
  assert.ok(up, "找不到画面 pointerup 处理");
  assert.match(up[0], /syncBlocks\(\);/,
    "图上的勾改完不同步 = 只有那一排 chip 会同步，两个入口两套结果");
});

// —— ⑯ 落库那份的 regions 就是屏上勾着的块 ——
check("draft(true) 仍只交勾着的块（整图 ⇒ regions 空）", () => {
  assert.match(js, /const drawn = onlyChosen \? S\.regions\.filter\(r => r\.on\) : S\.regions;/,
    "draft(true) 不再按勾取块：整图与区域模式在落库份里又分不开了");
});

// —— ⑰ 重新开始回到整图 ——
check("重新开始把勾与绑定一起清回整图", () => {
  const btn = js.match(/\$\("btnClearChat"\)\.addEventListener\("click", async \(\) => \{[\s\S]*?\n\}\);/);
  assert.ok(btn, "找不到「重新开始」的处理");
  assert.match(btn[0], /S\.regions\.forEach\(r => \{ r\.on = false; \}\);/,
    "重新开始没清勾：上一轮的块还亮着，屏上却写着整张画面");
  assert.match(btn[0], /S\.evScope = \{\};/, "重新开始没清绑定");
});

const bad = cases.filter((c) => !c.ok);
for (const c of cases) console.log(`${c.ok ? "OK  " : "FAIL"} ${c.name}${c.detail ? " —— " + c.detail : ""}`);
console.log(`H5 那份交付物的声明断言：${cases.length} 项 / 红 ${bad.length}`);
process.exit(bad.length ? 1 : 0);
