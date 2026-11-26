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

const bad = cases.filter((c) => !c.ok);
for (const c of cases) console.log(`${c.ok ? "OK  " : "FAIL"} ${c.name}${c.detail ? " —— " + c.detail : ""}`);
console.log(`H5 那份交付物的声明断言：${cases.length} 项 / 红 ${bad.length}`);
process.exit(bad.length ? 1 : 0);
