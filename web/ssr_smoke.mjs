// 前端一屏的「渲染得起来」离线检查：把 web/src 下每个组件用 react-dom/server 空跑一遍。
//
// 为什么要有这个：`vite build` 对「用了个没声明的名字」一声不响。escClose 那次就是这么
// 出去的 —— 契约层全绿、包也构建成功，浏览器点开那一屏整页白屏（ReferenceError）。
// 这一条不要浏览器、也不要 mock 接口：SSR 只跑 render 函数体，那正是这类名字写错的崩溃点；
// 接口调用都在 useEffect 里，SSR 不执行，所以不会打网络、不会碰开发库。
//
// 判定分三类，故意不合并：
//   BAD-NAME  「X is not defined」= 真写错了（没声明的名字）→ 红
//   SKIP      缺必填 props 导致的崩溃，本来就该由调用方给 → 不算失败
//   ENV       检查自己跑不起来（模块加载不了）→ 红，别把「没验」说成「验过」
// 所以这里一个 fixture 都不写，也就没有 fixture 腐坏这条路。
//
// 两遍跑的东西不一样，都要留：第一遍 render 函数体的初始状态，第二遍（文件末尾）不看
// 渲染、只看声明，覆盖 `{条件 && <整屏>}` 那种点一下才出现的分支。
import { build } from "esbuild";
import { createRequire } from "node:module";
import { mkdtempSync, readdirSync, readFileSync, rmSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import React from "react";
import { renderToString } from "react-dom/server";

const here = dirname(fileURLToPath(import.meta.url));
const req = createRequire(import.meta.url);
const srcDir = join(here, "src");

// 最小环境垫片：有的文件在模块顶层就碰 window/location（Shell 用 hash 路由算当前页），
// 纯 Node 里报的是「window is not defined」，那是环境缺、不是名字写错。只垫到能跑进
// render 函数体为止 —— DOM 的真实行为都在 useEffect 里，SSR 不执行。
globalThis.window = {
  location: { hash: "#/edit", href: "http://127.0.0.1:8000/web/", search: "" },
  addEventListener() {},
  removeEventListener() {},
  matchMedia: () => ({ matches: false, addListener() {}, removeListener() {} }),
};
globalThis.document = { getElementById: () => null, createElement: () => ({ style: {} }) };
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };

// 产物要能让 `import "react"` 这种裸名解析到，所以临时目录落在 web/ 里面（往上找得到
// node_modules），跑完删掉。main.jsx 是挂载入口，一上来就找 #root，纯 Node 没有 DOM，跳过。
//
// 两个目录都要扫：`src/*.jsx` 是共用件，`src/pages/*.jsx` 是整屏页面 —— 页面恰恰是最容易
// 「用了个没声明的名字」的地方（运维中心、模拟页都在这层），以前只扫上层目录，那三屏
// 一次都没被空跑过。
const workDir = mkdtempSync(join(here, ".ssr-smoke-"));
const SKIP_FILES = new Set(["main.jsx"]);
const results = [];

function listSources() {
  const out = [];
  for (const dir of [srcDir, join(srcDir, "pages")]) {
    const tag = dir === srcDir ? "" : "pages/";
    for (const name of readdirSync(dir)
      .filter((n) => /\.(jsx|js)$/.test(n) && !SKIP_FILES.has(n))
      .sort()) {
      out.push({ label: `${tag}${name}`, abs: join(dir, name) });
    }
  }
  return out;
}
const sources = listSources();

// 渲染这一遍只看 `.jsx`：`.js` 那几份（api.js、debugRun.js…）是普通模块，不是组件，
// 拿模块里随便一个函数去 renderToString 报的是检查器自己的毛病（ENV），不是页面的红点。
for (const { label, abs } of sources.filter((s) => s.label.endsWith(".jsx"))) {
  const outFile = join(workDir, `${label.replace(/\.jsx$/, "").replace("/", "-")}.cjs`);
  try {
    await build({
      stdin: { contents: readFileSync(abs, "utf8"), resolveDir: dirname(abs), loader: "jsx" },
      bundle: true,
      // cjs 而不是 esm：reactflow 的入口是 CJS，打成 ESM 后里面那句 `require("react")` 在
      // Node 里跑不动（Dynamic require is not supported），报的是检查器自己的毛病。
      format: "cjs",
      jsx: "automatic",
      // react 必须留成裸名 import：一旦把它打进临时模块，检查器和组件就是两份 React，
      // 渲染时 hooks 全报「Invalid hook call」，那一屏真正的崩溃点反而被盖住。
      // reactflow 反而不能打 externals：它自己的入口 `import "./style.css"`，纯 Node 读不了
      // 这个扩展名；打进来后由下面的 empty loader 吃掉样式。
      external: ["react", "react-dom", "react-dom/server", "axios", "dagre"],
      loader: { ".css": "empty" },
      outfile: outFile,
      write: true,
    });
  } catch (e) {
    results.push({ name: label, state: "BUILD-FAIL", detail: firstLine(e.message) });
    continue;
  }
  let Comp;
  try {
    const mod = req(outFile);
    Comp = mod.default || Object.values(mod).find((v) => typeof v === "function");
  } catch (e) {
    results.push({ name: label, state: verdict(e), detail: firstLine(e.message) });
    continue;
  }
  if (!Comp) {
    results.push({ name: label, state: "SKIP", detail: "没有默认导出，不是组件" });
    continue;
  }
  try {
    renderToString(React.createElement(Comp));
    results.push({ name: label, state: "OK", detail: "" });
  } catch (e) {
    results.push({ name: label, state: verdict(e), detail: firstLine(e.message) });
  }
}

function verdict(e) {
  const msg = String(e?.message || e);
  if (/is not defined/.test(msg)) return "BAD-NAME";
  if (/Cannot read|of undefined|of null|is not a function|Invalid hook call/.test(msg)) return "SKIP";
  return "ENV";
}
function firstLine(s) {
  return String(s || "").split("\n")[0].slice(0, 110);
}

rmSync(workDir, { recursive: true, force: true });
for (const r of results) console.log(`${r.state.padEnd(10)} ${r.name}  ${r.detail}`);

// ---------------------------------------------------------------------------
// 第二遍：静态作用域 —— 每个被引用的名字都得找得到声明
//
// 上面那一遍只跑到 render 函数体的初始状态，`{full !== null && <整屏>}` 这类懒分支里的
// 名字一个都读不到。cardBtn 就是这么漏出去的：改配色时把顶部那个 helper 删了，调用点在
// 分支里没跟着改 —— 契约层全绿、包也构建成功，浏览器点一下「看全文」整页白屏
// （ReferenceError 把 React 那棵树整个卸载了，看着像「接口没返回」）。
// 这一遍不看渲染，只看声明：JSX 里的 `<div>` 是另一种节点，不会误报；`undefined`、
// `window` 这些真全局由白名单放行。
// 解析器装不上时记 ENV 并红 —— 「没验」不能说成「验过」。
// ---------------------------------------------------------------------------
const GLOBALS = new Set([
  // 浏览器宿主
  "window", "document", "location", "navigator", "localStorage", "sessionStorage", "history",
  "fetch", "console", "alert", "confirm", "setTimeout", "clearTimeout", "setInterval",
  "clearInterval", "requestAnimationFrame", "getComputedStyle", "EventSource", "FormData",
  "Blob", "File", "FileReader", "URL", "URLSearchParams", "TextEncoder", "TextDecoder",
  "AbortController", "AbortSignal", "MutationObserver", "ResizeObserver", "IntersectionObserver",
  "Event", "CustomEvent", "MessageChannel", "crypto", "btoa", "atob", "CSS", "matchMedia",
  "HTMLElement", "Element", "Node", "NodeList", "KeyboardEvent", "MouseEvent", "ClipboardItem",
  "structuredClone", "Intl", "devicePixelRatio", "screen", "self",
  // JS 内建
  "Array", "Object", "String", "Number", "Boolean", "JSON", "Math", "Date", "RegExp", "Map",
  "Set", "WeakMap", "WeakSet", "Symbol", "Promise", "Error", "TypeError", "RangeError",
  "SyntaxError", "Infinity", "NaN", "undefined", "isNaN", "isFinite", "parseInt", "parseFloat",
  "encodeURIComponent", "decodeURIComponent", "encodeURI", "decodeURI", "globalThis", "arguments",
  // 构建期才有的名字
  "React", "process", "require", "module", "exports", "__dirname", "__filename",
]);

let scopeBad = [];
let scopeFiles = 0;
try {
  const [{ parse }, traverseMod] = await Promise.all([
    import("@babel/parser"),
    import("@babel/traverse"),
  ]);
  const traverse = traverseMod.default?.default ?? traverseMod.default;
  for (const { label, abs } of sources) {
    scopeFiles += 1;
    const hits = [];
    try {
      const ast = parse(readFileSync(abs, "utf8"), {
        sourceType: "module",
        plugins: ["jsx"],
      });
      traverse(ast, {
        Identifier(path) {
          const n = path.node.name;
          if (GLOBALS.has(n) || !path.isReferencedIdentifier()) return;
          if (path.scope.hasBinding(n, true)) return;
          hits.push(`${n}@${path.node.loc?.start.line ?? 0}`);
        },
      });
    } catch (e) {
      console.log(`ENV          ${label}  静态作用域这一遍跑不动: ${firstLine(e.message)}`);
      scopeBad.push({ name: label, state: "ENV", detail: firstLine(e.message) });
      continue;
    }
    if (hits.length) {
      console.log(`BAD-NAME     ${label}  没声明的名字: ${[...new Set(hits)].join(", ")}`);
      scopeBad.push({ name: label, state: "BAD-NAME", detail: hits.join(", ") });
    }
  }
  console.log(
    `静态作用域：${scopeFiles} 个文件 / 红 ${scopeBad.length}` +
      (scopeBad.length ? "" : "（每个被引用的名字都找得到声明）")
  );
} catch (e) {
  console.log(`ENV          静态作用域这一遍没跑：@babel/parser 装不上（${firstLine(e.message)}）`);
  scopeBad.push({ name: "(parser)", state: "ENV", detail: firstLine(e.message) });
}

const bad = results.filter((r) => !["OK", "SKIP"].includes(r.state)).concat(scopeBad);
console.log(
  `组件空跑：${results.length} 个文件 / 红 ${results.filter((r) => !["OK", "SKIP"].includes(r.state)).length} / ` +
    `跳过 ${results.filter((r) => r.state === "SKIP").length}（缺必填 props，属正常）`
);
process.exit(bad.length ? 1 : 0);
