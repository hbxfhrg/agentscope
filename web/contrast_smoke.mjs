// 配色离线断言：编排台那几屏的浅底/文字配对 + 深色主题色值清零。
//
// 为什么要有这个：换浅色那次是一条 hex→hex 的批量替换，它只改单边的值，看不见
// 「底和字是一对」这件事 —— 结果是 #30363d 的底配上原本就写在那儿的 #fff，浅字落进
// 浅底，保存按钮整块看不见；反过来 #1f6feb 的蓝底配上被换过去的 #1f2328 深字，也读不出。
// 这两类浏览器以外没人拦：`vite build` 过、ssr 空跑过、页签判据也全绿，页面上是白费劲。
// 截图这条路在当前环境里本来就不通，所以把判定写成不要浏览器的两条机械规则。
//
// 规则一：深色主题那套 hex 一个都不许再出现在前端源码里（清零 = 一眼看得见的验收）。
// 规则二：同一块 style 对象里，`color:` 的每个色配着同一块 `background:` 的每个色算
//         WCAG 相对亮度，低于 4.5 就红。条件写法（`primary ? (disabled ? "#a" : "#b") : "#c"`）
//         按分支对齐后只比「可能同时成立」的那几对，所以蓝底那支配白字、浅灰那支配灰字
//         各算各的，不会拿一支的底去问另一支的字。
// 两处明知管不到，留给浏览器实测兜：字色写在子元素上、底在父元素上（跨块配不出来）；
// 底色来自 CSS 类或 rgba()（这里只认块内的 3/6 位 hex）。字号也不识别，一律按正文档
// 4.5 要求 —— 宁严勿宽。跟另两条冒烟一样：不碰开发库、不打接口。
import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const srcDir = join(here, "src");

// 换浅色之前那一套 GitHub Dark 的色值：出现在任何前端源码里都算没换干净。
// #8b949e 不在这里：它同时也是浅色系统调色板里 C.mute 那个次要灰（ui.jsx），
// 跟深色壳撞了同一个 hex —— 它的问题是不达标（浏览器实测白底 3.08），不是没换干净。
const DARK_TOKENS = [
  "#0d1117", "#161b22", "#21262d", "#30363d", "#484f58", "#010409",
  "#e6edf3", "#c9d1d9", "#7ee787", "#ff7b72", "#f85149",
  "#e3b341", "#9a6700", "#79c0ff", "#d0bfff", "#f59e0b", "#238636", "rgba(31, 111, 235, 0.16)",
];

const cases = [];
const check = (name, fn) => {
  try {
    fn();
    cases.push({ name, ok: true });
  } catch (e) {
    cases.push({ name, ok: false, detail: String(e.message).split("\n")[0] });
  }
};

const files = readdirSync(srcDir)
  .filter((n) => /\.(jsx?|css)$/.test(n))
  .sort();

// —— 规则一：深色色值清零 ——
for (const name of files) {
  const text = readFileSync(resolve(srcDir, name), "utf8");
  check(`${name} 里没有深色主题色值`, () => {
    const hit = DARK_TOKENS.filter((t) => text.toLowerCase().includes(t.toLowerCase()));
    assert.deepEqual(hit, [], `还留着深色底/字：${hit.join(" ")}`);
  });
}

// —— 配色配对 ——
const hex = (s) => {
  const m = /^#?([0-9a-f]{3}|[0-9a-f]{6})$/i.exec(String(s).trim());
  if (!m) return null;
  const h = m[1].length === 3 ? [...m[1]].map((c) => c + c).join("") : m[1];
  return [parseInt(h.slice(0, 2), 16), parseInt(h.slice(2, 4), 16), parseInt(h.slice(4, 6), 16)];
};
const lum = (rgb) => {
  const c = rgb.map((v) => {
    const k = v / 255;
    return k <= 0.03928 ? k / 12.92 : Math.pow((k + 0.055) / 1.055, 2.4);
  });
  return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2];
};
const ratio = (a, b) => {
  const [x, y] = [lum(a), lum(b)].sort((p, q) => q - p);
  return (x + 0.05) / (y + 0.05);
};
const HEX_RE = /["'`](#(?:[0-9a-fA-F]{6}|[0-9a-fA-F]{3}))["'`]/g;

// 每一块 style 对象：`{`…`}` 按嵌套拆成「这一块的正文」= 整块去掉里面那些子块之后剩下的部分。
// 为什么要剥子块：不剥的话一整个组件会被当成一块，里面随便一句 `color: "#fff"` 都会跟组件
// 另一头的某个底色配对，报出来的全是「这两句根本不在同一个元素上」的假案。
function scanBlocks(text, onBlock) {
  const strip = text
    .replace(/\/\*[\s\S]*?\*\//g, "")
    .replace(/(^|[^:])\/\/[^\n]*/g, "$1");
  const spans = [];
  const stack = [];
  for (let i = 0; i < strip.length; i++) {
    if (strip[i] === "{") stack.push(i);
    else if (strip[i] === "}" && stack.length) spans.push({ start: stack.pop(), end: i });
  }
  // 每个区间收它直接/间嵌套的子区间；孙块挖不挖都行，父块那一段已经把它整块盖掉
  const children = new Map();
  for (const s of spans) {
    for (const t of spans) {
      if (t !== s && t.start > s.start && t.end < s.end) {
        const list = children.get(s) || [];
        list.push(t);
        children.set(s, list);
      }
    }
  }
  for (const s of spans) {
    const kids = (children.get(s) || []).sort((a, b) => a.start - b.start);
    let body = "";
    let cur = s.start + 1;
    for (const c of kids) {
      if (c.start < cur) continue; // 孙块已经被它父块那一段挖掉了
      body += strip.slice(cur, c.start) + "\n";
      cur = c.end + 1;
    }
    body += strip.slice(cur, s.end);
    if (/\b(color|background|backgroundColor)\s*:/.test(body)) onBlock(body);
  }
}

// 一个值拆成「走哪条分支 = 哪个色」：`primary ? (disabled ? "#a" : "#b") : "transparent"`
// 出来的是三条 (条件, 色)，不是三个可以随便两两配的颜色。字和底只在两边条件不打架时才配，
// 所以「蓝底配白字」和「浅灰底配浅灰字」各算各的，不会拿 A 分支的底去问 B 分支的字。
// 剥掉成对包在最外面的括号：`(disabled ? "#a" : "#b")` 先当成 `?` 那层再看，
// 不然整串被最外层括号挡住，分支拆不出来，两个色就变成「可以随便配」的一堆。
function peel(s) {
  let t = String(s).trim();
  while (t.startsWith("(") && t.endsWith(")")) {
    let d = 0, atEnd = false;
    for (let i = 0; i < t.length; i++) {
      if ("([{".includes(t[i])) d++;
      else if (")]}".includes(t[i])) { d--; if (d === 0) { atEnd = i === t.length - 1; break; } }
    }
    if (!atEnd) break;
    t = t.slice(1, -1).trim();
  }
  return t;
}
function splitTernary(raw) {
  const s = peel(raw);
  let d = 0;
  for (let i = 0; i < s.length; i++) {
    const ch = s[i];
    if ("([{".includes(ch)) d++;
    else if (")]}".includes(ch)) d--;
    else if (ch === "?" && d === 0 && s[i + 1] !== ".") {
      let e = 0;
      for (let j = i + 1; j < s.length; j++) {
        const c2 = s[j];
        if ("([{".includes(c2)) e++;
        else if (")]}".includes(c2)) e--;
        else if (c2 === ":" && e === 0) {
          return [s.slice(0, i).trim(), s.slice(i + 1, j).trim(), s.slice(j + 1).trim()];
        }
      }
    }
  }
  return null;
}
function branches(s, path = []) {
  const t = splitTernary(s);
  if (!t) return [{ path, val: s }];
  const cond = t[0].replace(/\s+/g, " ");
  return [...branches(t[1], [...path, cond]), ...branches(t[2], [...path, "!" + cond])];
}
// 两个分支条件能不能同时成立：同一个判据既取真又取假就不行，其余一律算可能同时成立
function compatible(p, q) {
  return !p.some((x) => q.some((y) => (x.startsWith("!") ? y === x.slice(1) : "!" + x === y)));
}

function colorEntries(value) {
  const out = [];
  for (const b of branches(value)) {
    for (const m of b.val.matchAll(HEX_RE)) out.push({ path: b.path, hex: m[1] });
  }
  return out;
}

for (const name of files) {
  if (!/\.jsx?$/.test(name)) continue;
  const text = readFileSync(resolve(srcDir, name), "utf8");
  const bad = new Map();
  scanBlocks(text, (body) => {
    const keys = [...body.matchAll(/(color|background|backgroundColor)\s*:\s*([^,\n]*)/g)];
    const texts = keys.filter((m) => m[1] === "color").flatMap((m) => colorEntries(m[2]));
    // 只比这一块的底色：没有 background 的行，字落在外层那层底上，同一块里配不出底，
    // 就不臆测一个白色给它（边框是线不是底，算进去会把「深字配浅边框」误报成看不清）。
    const bgs = keys.filter((m) => m[1] !== "color").flatMap((m) => colorEntries(m[2]));
    for (const f of texts) {
      for (const b of bgs) {
        if (!compatible(f.path, b.path)) continue;
        if (f.hex.toLowerCase() === b.hex.toLowerCase()) continue;
        const [fg, bgc] = [hex(f.hex), hex(b.hex)];
        if (!fg || !bgc) continue; // 认不出的写法（4/8 位、rgb()）不参与判定，别把检查器自己弄崩
        const r = ratio(fg, bgc);
        if (r < 4.5) bad.set(`${f.hex} on ${b.hex}`, +r.toFixed(2));
      }
    }
  });
  check(`${name} 字与底配得上（WCAG ≥ 4.5）`, () => {
    assert.equal(bad.size, 0, [...bad].map(([k, v]) => `${k}=${v}`).join("、"));
  });
}

const bad = cases.filter((c) => !c.ok);
for (const c of cases) {
  console.log(`${c.ok ? "OK  " : "FAIL"} ${c.name}${c.detail ? " —— " + c.detail : ""}`);
}
console.log(`配色断言：${cases.length} 项 / 红 ${bad.length}`);
process.exit(bad.length ? 1 : 0);
