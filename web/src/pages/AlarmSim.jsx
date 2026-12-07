// AI 值守「模拟实际操作」：把 APP 侧那条链在这里跑一遍完整闭环 ——
// 用自然语言配告警（真打 /api/ai/intent 的五态）→ 看清落成的一份 AlarmConfig →
// 推一条设备报警（真登记 alarm_recognize 任务）→ 读回这一帧识别到的对象与事件。
//
// 三个屏共用的是一条真实链路，不是演示脚本：配置那一屏会真的在 flow_tasks 里留下一条
// alarm_config 任务（挂起态、确认态都能在任务运维中心查到同一条），报警那一屏留下的就是
// 宏视将来推给我们时会出现的那条任务。所以这里不写「假如模型说……」。
//
// 11-24 起这一屏**没有替身分支**：每条报警都真打视觉模型。抓图有三个来源，默认用
// 「服务自带样张」（清单由 /api/ai/sim/scripts 现读，是本服务自己挂出去的真实抓图，
// 模型侧一定下载得到）—— 之前只有公网 URL 与本地上传两条路，宏视的预签名地址还没给，
// 于是这一屏经常「参数设不齐」，看着像功能坏了。后端仍认 perception_stand_in，那是测线
// 与烟测不花钱的那条路，不是给人点的开关。
//
// 命中判定也是真的，但 11-24 起**由模型判语义、不再比字符串**：你设「人员经过」、画面报
// 「人员出现」照样算命中，回包 focus_hit 里给的是**你自己写的那条**，依据写在 business_reason 里。
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import * as api from "../api.js";
import {
  alarmConfigPayload, clearTimeRange, configSummary, hostEvent, mergeTimeRange, shownTimeRange, timeText,
  winsOf, winsText,
} from "../alarmPush.js";
import TaskRunLayer from "../TaskRunLayer.jsx";
import { Badge, Btn, C, Field, KV, STATUS_META, inputStyle } from "../ui.jsx";

const STORE = "qc.alarm_sim";

// 演示平台上能选的那几种屏面语言（接口收 24 码，这里只放客户常拿来试的几门 + 中文默认）。
// 值用接口那套码表（cn/cht/en/th/ar…），空串 = 不带 lang = 现状中文基线，报文逐字节不变。
const LANG_CHOICES = [
  ["", "中文（默认）"], ["en", "English"], ["cht", "繁體中文"],
  ["th", "ไทย"], ["ar", "العربية"], ["ja", "日本語"], ["ru", "русский"],
];

// 贴在接口返回数据**旁边**的那些注解：跟着屏面语言走。
// 12-04 客户照出来的：块名选了英文、括号里却写着「（未绑定）」，看的人第一反应是
// 「接口怎么还吐中文」——其实那是本页加的字。所以凡是挨着数据的一律按 lang 出；
// 页面自己的控件标签（「值守区域」「重点关注」这类）仍然中文：这是我们的调试工具，不是交付界面。
const NOTES = {
  unbound: ["（未绑定）", " (not bound)"],
  areaFallback: ["区域{n}", "Area {n}"],
  previewAlt: ["检测区域示意（只读）", "Marked areas on this frame (read-only)"],
  legend: [
    "实线 = 有规则绑在这块上（只有这些块参与算命中）；虚线 = 只是圈在画面上，没绑的规则整张图都算。要改框去 ③ 那张图上拖。",
    "Solid = a rule is bound to this area (only these are used when matching); dashed = drawn on the frame only, an unbound rule still covers the whole frame. Drag boxes on the image in ③ to edit.",
  ],
  noImage: [
    "这一栏要显示带框的原图，得先在 ③ 选好一张抓图（本地图片或样张）—— 现在还没有可画的图。",
    "To show the framed picture here, pick a capture in ③ first (local upload or the built-in sample). There is no image to draw on yet.",
  ],
  inAreas: ["在 {areas}", "in {areas}"],
  outsideAll: ["在所有框外", "outside every drawn area"],
  unknownArea: ["落在哪块判不了", "which area it falls in was not judged"],
  boundOnly: ["只在 {areas} 里算", "counted only in {areas}"],
  boundNone: ["这条没绑块，整张图都算", "this rule is not bound to any area, so the whole frame counts"],
  noCapture: ["（没给）", "(not given)"],
  timeUnknown: ["说不清（拍摄时间和时间段，总有一个没给）",
                "can't tell — either the capture time or the window is missing"],
  timeIn: ["在时段内", "inside the window"],
  timeOut: ["不在时段内", "outside the window"],
  noHit: ["都没命中", "nothing matched"],
  hitNote: [
    " 按你写的原话回；依据写在上面那句归因里。要让它只在某几块里算，在 ① 那台手机上说一句「只在××那块…」或把这条规则绑到那块",
    " shown as you wrote it; the basis is in the sentence above. To count it only inside certain areas, say e.g. \"alert me only in that area\" on the phone in ①, or bind this rule to that area",
  ],
};
// 块名列表的连接符：英文串里用中文顿号，客户会以为那是名字的一部分
const sepOf = (lang) => (lang && lang !== "cn" && lang !== "cht" ? ", " : "、");
const note = (key, lang, slots) => {
  let t = (lang && lang !== "cn" && lang !== "cht") ? NOTES[key][1] : NOTES[key][0];
  Object.entries(slots || {}).forEach(([k, v]) => { t = t.split(`{${k}}`).join(v); });
  return t;
};

// 对客文字的取法（接口文档 §2.8）：有 _display 就用它，没有就用主格（中文底稿）。

const shownText = (disp, base) => (disp && String(disp).trim() ? disp : base);
const hint = { fontSize: 11, color: C.dim, lineHeight: 1.7 };
const sub = { fontSize: 11, color: C.mute };

const EMPTY_CONFIG = {
  scene: "未提及", focus_events: [], mute_events: [], mute_abstract: false,
  time_ranges: [], region: null,
};

function shortId() {
  return Math.random().toString(36).slice(2, 8);
}

function loadStore() {
  try {
    return JSON.parse(localStorage.getItem(STORE) || "{}") || {};
  } catch {
    return {};
  }
}

// 一块可以点选的小标签：关注/勿扰两列都用它，配色跟着「有没有选中」走
function Chip({ text, on, tone, onClick, title }) {
  return (
    <span
      title={title}
      // Field 是 <label>，而 label 会把落在它范围内的点击转给「第一个可标注控件」。
      // 「什么时候拍的」那一格里 chip 旁边就站着「不填」：不拦这一下，点「时段内」刚填上的
      // 时间戳会立刻被那一次转发的点击清空 —— 看着像芯片没反应。
      onClick={onClick ? (e) => { e.preventDefault(); onClick(); } : undefined}
      style={{
        cursor: onClick ? "pointer" : "default",
        padding: "2px 8px",
        borderRadius: 12,
        fontSize: 12,
        marginRight: 6,
        marginBottom: 4,
        display: "inline-block",
        border: `1px solid ${on ? tone : C.line}`,
        background: on ? `${tone}1a` : "#fff",
        color: on ? tone : C.mute,
      }}
    >
      {text}
    </span>
  );
}

function Col({ title, right, children, flex = "1 1 360px", minWidth = 300, style }) {
  return (
    <div
      style={{
        flex,
        minWidth,
        display: "flex",
        flexDirection: "column",
        background: C.panel,
        border: `1px solid ${C.line}`,
        borderRadius: 8,
        overflow: "hidden",
        ...style,
      }}
    >
      <div
        style={{
          padding: "8px 10px",
          borderBottom: `1px solid ${C.line}`,
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 8,
        }}
      >
        <div style={{ fontSize: 13, fontWeight: 600 }}>{title}</div>
        <div style={{ display: "flex", gap: 6, alignItems: "center" }}>{right}</div>
      </div>
      <div style={{ flex: 1, minHeight: 0, overflow: "auto", padding: 10 }}>{children}</div>
    </div>
  );
}

// ---------------------------------------------------------------------------
// ① 那一栏：APP 侧那份 H5 设置界面（同源嵌进来，不是另存一份副本）
// ---------------------------------------------------------------------------
//
// 11-25 之前这一栏是门户自己写的一份对话，右上角再弹一台「模拟 H5」—— 同一件事两处入口，
// 两处各自维护会话：H5 那份已经做对的「代称套默认值、被排除的时段填补集、问句只答不存」，
// 这边还得再实现一遍，改一处忘一处就是必然。现在 ① 直接嵌交付物那份 /h5/index.html：
// 客户在真机上看到什么，这一栏就是什么；它保存后的那份契约字段回传给 ②，③ 推报警带的
// 就是这一份 —— 三栏连着看才是那条完整的链。
//
// 会话号也跟着这一栏走：H5 里那句真打 /api/ai/intent 的请求拿到 session_id 后 postMessage
// 上来，门户顶部显示的号、③ 登记任务时记的号，与那一屏用的是同一个。

function Phone({ reloadKey }) {
  return (
    <iframe
      key={reloadKey}
      src="/h5/index.html"
      title="AI 值守 H5 设置界面（APP 侧那份）"
      style={{
        display: "block",
        width: "100%",
        border: `1px solid ${C.line}`,
        borderRadius: 8,
        background: "#fff",
        // 手机那一屏自己滚动；这里给足高度，别在外面再套一层滚动条（两层滚动很难判断
        // 哪一层在跟手）。矮屏时按视口收，长屏留 860px 让「一句话设置」那屏不用来回拖。
        height: "min(860px, calc(100vh - 184px))",
        minHeight: 520,
      }}
    />
  );
}

// ---------------------------------------------------------------------------
// 值守区域的几何框：唯一存放处就是 config.regions（要随告警发出去的那一份）
// ---------------------------------------------------------------------------
//
// 为什么不另存一份「候选池」：候选先进池子、勾选才写进 config，是两份状态，迟早出现
// 「屏幕上三个框、发出去两个」。这里模型回的候选直接写入 config.regions，不要的删掉 ——
// 推送带的和屏幕上看到的必须是同一份。
//
// 块数上限与名字长度都从 /api/ai/sim/scripts 现读（后端只有一处定义：
// alarm_core.REGION_LIMIT / REGION_NAME_MAX_CHARS，入参校验读的是同一枚）。清单还没
// 读回来时不演一个数字，宁可不拦。
//
// 这一格只在「本地图片」那一路可用：候选接口认的是上传件 file_id —— 本地图没有公网地址，
// 发 URL 给模型只会得到「图片无法获取」。所以没传图时这里不给按钮，只说清为什么。

const pctOf = (v) => `${(v * 100).toFixed(2)}%`;
const round4 = (v) => Math.round(v * 10000) / 10000;
// 按下之后算「点」还是「拖」的位移阈值：手指接触面直径约 30px，抬起时中心抖动常见 4~8px
const MOVE_TOL = 8;
const MIN_BOX = 0.04;   // 比这还小的框点不中，也不发给模型

function RegionPane({ catalog, config, setConfig, fileId, lang, setLang }) {
  const limit = catalog?.region_limit || 0;
  const nameMax = catalog?.region_name_max_chars || 0;
  const regions = config.regions || [];
  const [msg, setMsg] = useState("");
  const [loading, setLoading] = useState(false);
  const wrapRef = useRef(null);
  const dragRef = useRef(null);

  const patch = useCallback((fn) => {
    setConfig((c) => ({ ...c, regions: fn((c && c.regions) || []) }));
  }, [setConfig]);

  const toXY = (e) => {
    const r = wrapRef.current.getBoundingClientRect();
    return { x: (e.clientX - r.left) / r.width, y: (e.clientY - r.top) / r.height };
  };

  const startDrag = (e, i, mode) => {
    const p = toXY(e);
    dragRef.current = {
      i, mode, sx: e.clientX, sy: e.clientY, px: p.x, py: p.y, moved: false,
      start: i >= 0 ? [...regions[i].bbox] : null, box: null,
    };
    e.preventDefault();
    e.stopPropagation();
  };

  const onMove = (e) => {
    const d = dragRef.current;
    if (!d) return;
    if (!d.moved && Math.abs(e.clientX - d.sx) + Math.abs(e.clientY - d.sy) <= MOVE_TOL) return;
    d.moved = true;
    const p = toXY(e);
    if (d.mode === "new") {
      d.box = [round4(Math.min(d.px, p.x)), round4(Math.min(d.py, p.y)),
               round4(Math.max(d.px, p.x)), round4(Math.max(d.py, p.y))];
      return;
    }
    const b = [...d.start];
    const dx = p.x - d.px, dy = p.y - d.py;
    if (d.mode === "move") {
      const w = b[2] - b[0], h = b[3] - b[1];
      b[0] = round4(Math.min(Math.max(0, b[0] + dx), 1 - w));
      b[1] = round4(Math.min(Math.max(0, b[1] + dy), 1 - h));
      b[2] = round4(b[0] + w);
      b[3] = round4(b[1] + h);
    } else {  // 右下角拉手：左上锚住，只动右下（角能表达四个自由度，边中点在触屏上会互相压住）
      b[2] = round4(Math.min(Math.max(b[0] + MIN_BOX, b[2] + dx), 1));
      b[3] = round4(Math.min(Math.max(b[1] + MIN_BOX, b[3] + dy), 1));
    }
    patch((rs) => rs.map((r, i) => (i === d.i ? { ...r, bbox: b } : r)));
  };

  const onUp = () => {
    const d = dragRef.current;
    dragRef.current = null;
    if (!d || d.mode !== "new" || !d.moved || !d.box) return;
    const [x1, y1, x2, y2] = d.box;
    if (x2 - x1 < 0.03 || y2 - y1 < 0.03) return;   // 拉太小按误触处理，不占名额
    if (limit && regions.length >= limit) {
      setMsg(`最多 ${limit} 块（与入参校验同一个数），先删一块再框新的。`);
      return;
    }
    setMsg("");
    patch((rs) => rs.concat([{ name: `区域${rs.length + 1}`, bbox: d.box }]));
  };

  const suggest = async () => {
    setLoading(true);
    setMsg("");
    try {
      const env = await api.suggestRegions(fileId, lang);
      if (!env || !env.ok) {
        setMsg((env && env.error) || "候选区域没认出来");
        return;
      }
      const got = ((env.data && env.data.regions) || [])
        .map((r, i) => ({ name: r.name || `区域${i + 1}`, bbox: r.bbox }));
      if (!got.length) {
        setMsg("模型说这张图切不出可勾选的功能区（画面太平整或认不出来）；可以在图上自己拖一块。");
        return;
      }
      const kept = regions.slice();
      let cut = 0;
      for (const g of got) {
        if (limit && kept.length >= limit) { cut += 1; continue; }
        if (!kept.some((r) => r.name === g.name)) kept.push(g);
      }
      patch(() => kept);
      const u = (env.data && env.data.usage) || {};
      setMsg(`候选 ${got.length} 块，收到 ${kept.length} 块`
        + (cut ? `（超上限没收 ${cut} 块）` : "")
        + `；这次真打了 ${u.llm_calls || 1} 次模型、${((env.data && env.data.elapsed_ms) || 0) / 1000} 秒。`);
    } finally {
      setLoading(false);
    }
  };

  return (
    <div style={{ marginTop: 8 }}>
      <div
        ref={wrapRef}
        onPointerDown={(e) => startDrag(e, -1, "new")}
        onPointerMove={onMove}
        onPointerUp={onUp}
        onPointerCancel={onUp}
        style={{
          position: "relative", lineHeight: 0, borderRadius: 6, overflow: "hidden",
          border: `1px solid ${C.line}`, touchAction: "none", cursor: "crosshair",
        }}
      >
        <img
          src={`/api/upload/${fileId}`} alt="用于框选值守区域的抓图"
          style={{ width: "100%", display: "block", userSelect: "none" }}
          draggable={false}
        />
        {regions.map((r, i) => (
          <div
            key={`${r.name}-${i}`}
            onPointerDown={(e) => startDrag(e, i, "move")}
            style={{
              position: "absolute", left: pctOf(r.bbox[0]), top: pctOf(r.bbox[1]),
              width: pctOf(r.bbox[2] - r.bbox[0]), height: pctOf(r.bbox[3] - r.bbox[1]),
              border: "2px solid #0f766e", background: "rgba(20,184,166,.18)",
              borderRadius: 4, touchAction: "none", cursor: "grab", lineHeight: 1.4,
            }}
          >
            <span style={{
              position: "absolute", left: -2, top: -2, transform: "translateY(-100%)",
              background: "rgba(15,23,22,.82)", color: "#fff", fontSize: 10,
              padding: "1px 6px", borderRadius: "5px 5px 5px 0",
              pointerEvents: "none", whiteSpace: "nowrap",
            }}>{r.name}</span>
            <span
              onPointerDown={(e) => startDrag(e, i, "se")}
              style={{
                position: "absolute", right: -6, bottom: -6, width: 12, height: 12,
                background: "#fff", border: "2px solid #0f766e", borderRadius: 3,
                cursor: "nwse-resize", touchAction: "none",
              }}
            />
          </div>
        ))}
      </div>
      <div style={{ display: "flex", flexWrap: "wrap", gap: 6, marginTop: 6, alignItems: "center" }}>
        <Btn onClick={suggest} disabled={loading || !fileId}>
          {loading ? "识别中…" : "识别候选区域（真打一次视觉模型）"}
        </Btn>
        <Btn onClick={() => patch(() => [])} disabled={!regions.length}>清空</Btn>
        {/* 宏视 12-02 那条「选英文时识别区域还是中文」：块名是客户随后要勾的那一格，
            所以这一格语言必须在这里能选，而不是只在接口参数里支持着 */}
        <label style={{ display: "flex", gap: 4, alignItems: "center", fontSize: 12, color: C.mute }}>
          块名语言
          <select
            value={lang || ""}
            onChange={(e) => setLang && setLang(e.target.value)}
            style={{ ...inputStyle, width: 108 }}
          >
            {LANG_CHOICES.map(([v, t]) => <option key={v || "zh"} value={v}>{t}</option>)}
          </select>
        </label>
        <span style={{ ...hint, flex: "1 1 160px" }}>
          改这里只影响「识别候选区域」吐出来的块名；已经勾好的名字不会被改写（那是规则比对的键）。
        </span>
      </div>
      {regions.map((r, i) => (
        <div key={`row-${i}`} style={{ display: "flex", gap: 6, alignItems: "center", marginTop: 4 }}>
          <input
            value={r.name}
            maxLength={nameMax || undefined}
            onChange={(e) => patch((rs) => rs.map((x, j) => (j === i ? { ...x, name: e.target.value } : x)))}
            style={{ ...inputStyle, width: 150 }}
          />
          <span style={sub}>
            {[round4(r.bbox[0]), round4(r.bbox[1]), round4(r.bbox[2]), round4(r.bbox[3])].join(", ")}
          </span>
          <Btn onClick={() => patch((rs) => rs.filter((_, j) => j !== i))}>删除</Btn>
        </div>
      ))}
      <div style={{ ...hint, marginTop: 4 }}>
        拖一下加一块，按住框拖是移动，拖右下角白点是改大小；名字随告警回在
        <code> targets[].in_region_names </code>里。这一格只告诉我方目标落在哪块，
        <b>不参与任何过滤</b>，推不推由你们规则判。
      </div>
      {msg && <div style={{ ...hint, color: C.amber, marginTop: 2 }}>{msg}</div>}
    </div>
  );
}

// ---------------------------------------------------------------------------
// 中：当前这份 AlarmConfig（可读，也能直接改）
// ---------------------------------------------------------------------------
function ConfigPane({ catalog, config, setConfig, saved, receipt, fileId, lang }) {
  const events = catalog?.events || [];
  const scenes = catalog?.scenes || [];
  // 只填了一边时，那半条留在这一屏的草稿里。以前是直接写回 null：选完开始时间、结束还空着，
  // 配置就变成「没设时段」，重绘时输入框被抹回 --:-- —— 看着就像「这个框点不动、没法选」。
  // H5 那份是把两个值分开存的，没有这个毛病，所以这里按它的行为改。
  const [trDraft, setTrDraft] = useState(null);
  const tr = shownTimeRange(config, trDraft);
  // 被任何一条规则绑到的块名：判定读的就是这一份（后端同一判据见 alarm_core.bound_blocks），
  // 页面拿它决定缩略图里哪几块是实线 —— 别在这里再发明一套「算不算绑定」的说法。
  const boundBlocks = Array.from(new Set(
    [...(config.focus_events || []), ...(config.mute_events || [])]
      .filter((it) => it && typeof it === "object")
      .flatMap((it) => it.regions || [])
      .map((n) => String(n || ""))
      .filter(Boolean),
  ));
  const toggle = (key, ev) => {
    const list = config[key] || [];
    const next = list.includes(ev) ? list.filter((x) => x !== ev) : [...list, ev];
    // 同一件事不该既「重点关注」又「勿扰」：分析层现在两类命中都如实返回、不替宏视裁决，
    // 同时勾等于把一份自相矛盾的规则交给下游的规则引擎，所以在这儿就互斥掉
    const other = key === "focus_events" ? "mute_events" : "focus_events";
    setConfig({ ...config, [key]: next,
                [other]: (config[other] || []).filter((x) => !next.includes(x)) });
  };
  const setTime = (which, v) => {
    const { draft, config: next } = mergeTimeRange(config, tr, which, v);
    setTrDraft(draft);
    setConfig(next);
  };
  const clearTime = () => {
    setTrDraft(null);
    setConfig(clearTimeRange(config));
  };
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
      <div style={{ display: "flex", gap: 6, alignItems: "center", flexWrap: "wrap" }}>
        {saved
          ? <Badge color={C.green}>已确认保存</Badge>
          : <Badge color={C.amber}>还没保存（① 那台手机上确认后才算）</Badge>}
        <span style={sub}>改这里不影响已保存的那份，但会跟着下一条报警一起发出去</span>
      </div>

      {/* ① 保存后落在这儿的一行回执：这一栏的值是从那一屏过来的、什么时候过来的。
          没有这一行的话，「② 和 ① 一样」与「② 还是上一台手机留下的」在屏幕上看不出差别。 */}
      {receipt && (
        <div style={{ ...hint, borderLeft: `2px solid ${C.green}`, paddingLeft: 8 }}>
          {`来自 ① 的保存 · ${receipt.at} · `}
          {configSummary(receipt.config)}
        </div>
      )}

      <Field label={`场景（${scenes.join(" / ")}）`}>
        <div>
          {scenes.map((s) => (
            <Chip key={s} text={s} on={config.scene === s} tone={C.blue}
              onClick={() => setConfig({ ...config, scene: s })} />
          ))}
          <span style={sub}> 这一格只决定这一屏读哪一份清单（尺寸闸、区域上限跟着场景读），识别接口的配置里没有 scene。</span>
        </div>
      </Field>

      <Field label={`重点关注（共 ${events.length} 个可检测事件，点一下加上/去掉）`}>
        <div>
          {events.map((e) => (
            <Chip key={`f-${e}`} text={e} on={(config.focus_events || []).includes(e)}
              tone={C.green} onClick={() => toggle("focus_events", e)} />
          ))}
        </div>
      </Field>

      <Field label="勿扰事件">
        <div>
          {events.map((e) => (
            <Chip key={`m-${e}`} text={e} on={(config.mute_events || []).includes(e)}
              tone={C.red} onClick={() => toggle("mute_events", e)} />
          ))}
        </div>
      </Field>

      <Field label="检测时间段（开始 > 结束 表示跨天，界面上写成「当天 22:00 至次日 08:00」）">
        <div style={{ display: "flex", gap: 6, alignItems: "center" }}>
          <input type="time" value={tr.start} onChange={(e) => setTime("start", e.target.value)}
            style={inputStyle} />
          <span style={sub}>到</span>
          <input type="time" value={tr.end} onChange={(e) => setTime("end", e.target.value)}
            style={inputStyle} />
          {(winsOf(config).length || trDraft) && <Btn onClick={clearTime}>清空</Btn>}
        </div>
        {/* 原生时间框只能一格一格敲，这里给两个常用窗点一下就填好 —— 与对话那一屏
            「打烊后」套出来的默认值是同一个数，别两处各演一套 */}
        <div style={{ display: "flex", gap: 6, marginTop: 6, flexWrap: "wrap" }}>
          {[{ s: "22:00", e: "08:00", t: "夜间 22:00 至次日 08:00" },
            { s: "08:00", e: "22:00", t: "白天 08:00 至 22:00" }].map((q) => (
            <Chip key={q.s} text={q.t} on={winsOf(config).some(
              (w) => w.start === q.s && w.end === q.e)}
              tone={C.blue} onClick={() => { setTrDraft(null);
                setConfig({ ...config, time_ranges: [{ start: q.s, end: q.e }] }); }} />
          ))}
        </div>
        {!winsOf(config).length && (tr.start || tr.end) && (
          <div style={{ ...hint, color: C.amber, marginTop: 4 }}>
            {`还差${tr.start ? "结束" : "开始"}时间。只填一边不算设了时段，也不会发给后端。`}
          </div>
        )}
        {!winsOf(config).length && !tr.start && !tr.end && (
          <div style={{ ...hint, color: C.amber, marginTop: 4 }}>没填时间段 = 全天都检测。</div>
        )}
        {winsOf(config).length > 1 && (
          // 这一栏的输入框只有一对：配置里原本有几段时，改这一段会替掉其余几段，必须当场说
          <div style={{ ...hint, color: C.amber, marginTop: 4 }}>
            {`配置里有 ${winsOf(config).length} 段时间，这一栏一次只编辑一段；改完会只剩这一段。要配多段请用 ① 那一栏（APP 侧那份）。`}
          </div>
        )}
      </Field>

      <Field label="环境类干扰不提醒（起雾、反光…）">
        <label style={{ fontSize: 12 }}>
          <input type="checkbox" checked={!!config.mute_abstract}
            onChange={(e) => setConfig({ ...config, mute_abstract: e.target.checked })} />
          {" 勾上后：画面只有这类干扰、没有有效目标时不提醒；真识别到关注事件照样提醒"}
        </label>
        <div style={hint}>
          {`可认定的干扰说法：${(catalog?.abstract_mute_keywords || []).join("、")}`}
        </div>
      </Field>

      <Field label="值守区域（注意力提示，不过滤任何东西）">
        <input
          value={config.region || ""}
          onChange={(e) => setConfig({ ...config, region: e.target.value || null })}
          placeholder="留空表示不给模型任何指向"
          style={{ ...inputStyle, width: "100%" }}
        />
        <div style={hint}>
          这一格只让模型优先看这儿，<b>不参与算命中</b>；要「只在这几块里才算」，
          得把规则绑到块上（在 ① 那台手机上说一句「只在××那块…」）。几何块在下面列出来。
        </div>

        {/* 宏视 12-02 那条「区域确认时直接显示图片会更直观」：这一栏以前只有文字坐标，
            客户要核对「这条到底绑在哪块」得切到 ③ 去看图。这里补一张只读缩略图，
            画的是同一份 config.regions（不另存一份几何），绑了规则的块实线、没绑的虚线。 */}
        {(config.regions || []).length > 0 && (
          fileId ? (
            <div style={{ marginTop: 8 }}>
              <div style={{
                position: "relative", lineHeight: 0, borderRadius: 6, overflow: "hidden",
                border: `1px solid ${C.line}`,
              }}>
                <img src={`/api/upload/${fileId}`} alt={note("previewAlt", lang)}
                  style={{ width: "100%", display: "block", userSelect: "none" }} draggable={false} />
                {(config.regions || []).map((r, i) => {
                  const b = r.bbox || [0, 0, 0, 0];
                  const bound = boundBlocks.includes(String(r.name || ""));
                  return (
                    <div key={`pv-${r.name}-${i}`} style={{
                      position: "absolute", left: `${(b[0] * 100).toFixed(2)}%`,
                      top: `${(b[1] * 100).toFixed(2)}%`,
                      width: `${((b[2] - b[0]) * 100).toFixed(2)}%`,
                      height: `${((b[3] - b[1]) * 100).toFixed(2)}%`,
                      border: bound ? "2px solid #0f766e" : "2px dashed #94a3b8",
                      background: bound ? "rgba(20,184,166,.16)" : "transparent",
                      borderRadius: 4, pointerEvents: "none",
                    }}>
                      <span style={{
                        position: "absolute", left: -2, top: -2, transform: "translateY(-100%)",
                        background: bound ? "rgba(15,23,22,.82)" : "rgba(100,116,139,.8)",
                        color: "#fff", fontSize: 10, padding: "1px 6px",
                        borderRadius: "5px 5px 5px 0", whiteSpace: "nowrap",
                      }}>{`${r.name || note("areaFallback", lang, { n: i + 1 })}${bound ? "" : note("unbound", lang)}`}</span>
                    </div>
                  );
                })}
              </div>
              <div style={{ ...hint, marginTop: 4 }}>{note("legend", lang)}</div>
            </div>
          ) : (
            <div style={{ ...hint, marginTop: 8 }}>{note("noImage", lang)}</div>
          )
        )}

        {/* 圈好的框必须在这栏看得见：以前只有一句「已选 N 块」写在旁话里，
            ① 保存过来 5 块、这里一行都不显示，客户自然觉得两处不是一件事。 */}
        {(config.regions || []).length > 0 ? (
          <div style={{ marginTop: 8, display: "flex", flexDirection: "column", gap: 4 }}>
            {(config.regions || []).map((r, i) => {
              const b = r.bbox || [0, 0, 0, 0];
              // 报坐标，不报「宽×高」：一块框的大小本身没意义，人要看的是它在图上的哪儿。
              // 像素那一版就是「归一值 × 整图宽高」（W/H 取这条报警回显的
              // image_width/height），和接口回的目标框是同一把尺子。
              const W = catalog?.sample_images?.[0]?.width || 0;
              const H = catalog?.sample_images?.[0]?.height || 0;
              const px = (v, total) => Math.round(v * total);
              const box = W && H
                ? `像素框 (${px(b[0], W)},${px(b[1], H)}) → (${px(b[2], W)},${px(b[3], H)})`
                : `归一化坐标 [${b.map((x) => Math.round(x * 100)).join(", ")}]（百分数 × 整图宽高）`;
              return (
                <div key={`${r.name}-${i}`} style={{ display: "flex", gap: 6, alignItems: "center" }}>
                  <Chip text={r.name || `区域${i + 1}`} on tone={C.blue}
                    onClick={() => setConfig({ ...config, regions: (config.regions || []).filter((_, j) => j !== i) })} />
                  <span style={sub}>{`${box} · 点名字去掉`}</span>
                </div>
              );
            })}
            <span style={sub}>
              这 {` ${(config.regions || []).length}`.trim()} 块会随 ① 里每一句话一起发出去，
              也会随下一条报警带过去；只报每个目标落在哪块里，<b>不做任何过滤</b>。
            </span>
          </div>
        ) : (
          <div style={{ ...hint, marginTop: 8 }}>
            这一屏还没圈几何区域。要圈就在 ① 那台手机的画面上直接拉框（或识别候选后勾），
            勾上的块会立刻出现在这里。
          </div>
        )}
      </Field>
    </div>
  );
}

// ---------------------------------------------------------------------------
// 右：推一条报警（替身感知 / 真图 + 真模型）
// ---------------------------------------------------------------------------
function PushPane({
  catalog, config, setConfig, times, form, setForm, onPush, onPickTime, busy,
  localImg, onPickLocal, onUploadLocal, lang, setLang,
}) {
  // 抓图来源三种：服务自带的默认样张（只一张，一定能下载到）、用户上传件、宏视给的公网 URL。
  // 替身剧本这一屏已经没有入口了（后端仍认 perception_stand_in，那是测线与烟测不花钱的
  // 那条路，不是给人点的开关）—— 界面上留一个「不打模型」的按钮，客户点了看到的就不是
  // 产品真实会给的答案，11-24 就为这个绕了一圈。
  const samples = catalog?.sample_images || [];
  // 只留一张默认图（11-26 他定的：不要双目三目两个按钮，一张默认图 + 一个上传按钮）
  const sample = samples[0] || null;
  const usingSample = form.imageSource === "sample" && !!sample;
  const local = form.imageSource === "local";
  // 尺寸闸的数只有一处权威（common/uploads.MAX_IMAGE_BYTES），随剧本清单现读带过来；
  // 清单还没读回来时不写数字，免得前端自己演一个「8MB」。
  const maxImgMb = Math.round((catalog?.max_image_bytes || 0) / 1024 / 1024) || null;
  // 把「按哪个窗算的」写在时间戳旁边：界面显示 22:00~08:00 而算的却是全天，
  // 是这一屏最容易骗人的一处，所以由后端把两件事分开回（time_ranges / displayed_as）。
  const windowText = !times
    ? "时间段窗口还在读…"
    : (times.time_ranges || []).length
      ? `这两个时间戳按 ${winsText({ time_ranges: times.time_ranges })} 算出来（任一段内都算时段内）`
      : `还没配时间段，按全天摊开（${times.displayed_as.start}~${times.displayed_as.end}）算出来`;
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
      <Field label="抓图从哪来">
        <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
          <Chip text="服务自带样张" on={usingSample} tone={C.blue}
            title="本服务 /h5/assets 下的真实宏视抓图：模型侧一定下载得到，尺寸也现读带过去 —— 联调前先拿它跑通"
            onClick={() => setForm({ ...form, imageSource: "sample" })} />
          <Chip text="上传图片" on={local} tone={C.blue}
            title="选一张本机抓图传进服务，按上传件内联送模型 —— 不需要公网地址"
            onClick={() => setForm({ ...form, imageSource: "local" })} />
          <Chip text="公网 URL" on={form.imageSource === "url"} tone={C.blue}
            title="宏视报警服务器给的预签名地址：模型侧要能自己下载得到（有效期一类的口径见对客稿）"
            onClick={() => setForm({ ...form, imageSource: "url" })} />
        </div>
      </Field>
      {usingSample ? (
            <Field label="默认样张（服务自带那一张，清单由服务现读）">
              <div style={{ ...hint }}>
                {`${sample?.label || "清单还在读…"}　${sample?.width || "?"}×${sample?.height || "?"}`
                  + ` · 这条报警会带 image_url=${sample?.url || "?"}，并把 image_width/height 填成`
                  + ` ${sample?.width || "?"}×${sample?.height || "?"}（那两个数原样回显，前端换算像素框就靠它）。`
                  + "要圈几何块请切到「上传图片」。"}
              </div>
            </Field>
          ) : local ? (
            <Field label="本地抓图（传进服务后内联送模型）">
              <input type="file" accept="image/*"
                onChange={(e) => onPickLocal(e.target.files && e.target.files[0])}
                style={{ ...inputStyle, width: "100%" }} />
              <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap", marginTop: 6 }}>
                <span style={sub}>
                  {localImg.uploading
                    ? "正在传进服务…"
                    : (maxImgMb
                      ? `超过 ${maxImgMb}MB 的图模型那一路不收，先压到 1~2MB 再选。`
                      : "模型那一路有尺寸闸，过大的图先压到 1~2MB 再选。")}
                </span>
                {/* 只在真传失败时给这一颗：尺寸闸没过重传一百次也过不去，那颗按钮只会浪费一次点击 */}
                {localImg.errRetry && localImg.file && (
                  <Btn onClick={() => onUploadLocal(localImg.file)}>重传</Btn>
                )}
              </div>
              {localImg.err && (
                <div style={{ ...hint, color: C.red, marginTop: 4 }}>{localImg.err}</div>
              )}
              {localImg.uploaded && (
                <div style={{ display: "flex", gap: 10, alignItems: "flex-start", marginTop: 8 }}>
                  <img src={`/api/upload/${localImg.uploaded.file_id}`} alt="已上传的抓图"
                    style={{ width: 132, borderRadius: 6, border: `1px solid ${C.line}` }} />
                  <div style={{ flex: 1 }}>
                    <KV k="文件名" v={localImg.uploaded.filename} />
                    <KV k="大小" v={`${Math.round(localImg.uploaded.size / 1024)} KB`} />
                    <div style={{ ...hint, marginTop: 2 }}>换一张图要重新传。</div>
                  </div>
                </div>
              )}
              {localImg.uploaded ? (
                <RegionPane
                  catalog={catalog} config={config} setConfig={setConfig}
                  fileId={localImg.uploaded.file_id}
                  lang={lang} setLang={setLang}
                />
              ) : (
                <div style={{ ...hint, marginTop: 6 }}>
                  {localImg.uploading
                    ? "图传进服务后才能圈区域。"
                    : (localImg.errRetry
                      ? "这张图还没传进服务，圈不了区域：点「重传」再试一次。"
                      : "这张图还没传进服务，圈不了区域：换一张没超尺寸的再选。")}
                </div>
              )}
            </Field>
          ) : (
            <Field label="报警抓图 URL（公网可下载）">
              <input value={form.imageUrl} onChange={(e) => setForm({ ...form, imageUrl: e.target.value })}
                placeholder="https://…/snapshot.jpg" style={{ ...inputStyle, width: "100%" }} />
            </Field>
          )}
      <div style={{ ...hint, color: C.amber }}>
        每条报警都真打视觉模型：等十几秒，产生一次真实调用费用。
      </div>

      <Field label="什么时候拍的（决定「在不在检测时段内」这一条）">
        <div style={{ display: "flex", gap: 6, flexWrap: "wrap", alignItems: "center" }}>
          {(times?.in_range ? [{ k: "in_range", label: "时段内", tone: C.green }, { k: "out_of_range", label: "时段外", tone: C.red }] : [])
            .filter((o) => times[o.k])
            .map((o) => (
              <Chip key={o.k} text={`${o.label} ${times[o.k].time}`} on={form.capturedAt === times[o.k].captured_at}
                tone={o.tone} onClick={() => onPickTime(times[o.k].captured_at)} />
            ))}
          <Chip text="不填" on={form.capturedAt === ""} tone={C.dim}
            title="不给拍摄时间：判定会写成「无法判断」，而不是假装在时段内"
            onClick={() => onPickTime("")} />
        </div>
        <input value={form.capturedAt} onChange={(e) => setForm({ ...form, capturedAt: e.target.value })}
          placeholder="2026-11-05T23:00:00" style={{ ...inputStyle, width: "100%", marginTop: 6 }} />
        <div style={sub}>{windowText}</div>
        {times?.note && <div style={{ ...hint, color: C.amber, marginTop: 4 }}>{times.note}</div>}
      </Field>

      <Field label="event_id（幂等键：宏视重推同一条不会起第二次模型调用）">
        <div style={{ display: "flex", gap: 6 }}>
          <input value={form.eventId} onChange={(e) => setForm({ ...form, eventId: e.target.value })}
            style={{ ...inputStyle, flex: 1 }} />
          <Btn onClick={() => setForm({ ...form, eventId: `sim-${shortId()}` })}>换一个</Btn>
        </div>
      </Field>

      <Field label="怎么等结果">
        <div style={{ display: "flex", gap: 6 }}>
          <Chip text="同步等（这一屏里等到底）" on={!form.async} tone={C.blue}
            onClick={() => setForm({ ...form, async: false })} />
          <Chip text="异步（先拿回执，再查结果）" on={form.async} tone={C.blue}
            onClick={() => setForm({ ...form, async: true })} />
        </div>
      </Field>

      <Btn tone="primary" disabled={busy} onClick={onPush}>
        {busy ? "跑流程中…" : "推这条报警（真打模型）"}
      </Btn>
      <div style={hint}>{configSummary(config)}</div>
    </div>
  );
}

// ---------------------------------------------------------------------------
// 结果：这一条报警判成了什么
// ---------------------------------------------------------------------------
// 这一条报警的 token 账，从感知那一步的正文读（和「用的模型」同一性质：记账不进契约）。
// 三种形态必须分得开：没这格 = 这一条压根没走到模型；0 遍 = 替身跑的、确实没花钱；
// 有数 = 真打了这么多遍。把它们混成「-」，这一屏就没法回答「这条报警值多少钱」。
function tokenText(usage) {
  if (!usage) return null;
  if (usage.calls === 0) return "0 遍（模型没参与）";
  if (!usage.prompt && !usage.calls) return "打了模型，网关没回 token 数";
  const hit = usage.cached ? ` · 缓存命中 ${usage.cached}` : "";
  return `${usage.prompt || 0} 入 / ${usage.completion || 0} 出${hit}（打了 ${usage.calls || 1} 遍）`;
}

function ResultPane({ push, detail, err, onOpenRun }) {
  // 注解跟着这条报警发出去时用的语言走（不是页面当前选的那个）：
  // 结果与注解必须同一次调用对应，否则切了下拉再看历史结果会张冠李戴。
  const lang = (push && push.sentLang) || "";
  if (!push) {
    return (
      <div style={{ fontSize: 12, color: C.mute, lineHeight: 1.9 }}>
        还没推过报警。左边配好规则、中间给一张抓图，右边点「推这条报警」，这里会给出该不该告警、为什么。
      </div>
    );
  }
  const m = push.match_rules;
  // 区域归属这一层（12-03 客户照出来的「店门口约束无效」）：回包本来就给了账 ——
  // 每条事件落在哪几块在 region_check.events_by_block，落在所有框外在 events_outside_region，
  // 几何判不了在 events_unknown。以前这一屏一个都不显示，客户只能看到「照样建议告警」，
  // 于是判定成「约束没生效」。实际是那条规则没绑块（绑法写在发出去的 config 里）。
  // ``m`` 可能是空的：任务还在跑、或失败在匹配之前 —— 这一屏下面两条分支就是留给这两种的，
  // 所以这里的取值全部要先容空（12-04 白屏一次就是这么来的）。
  const done = m || {};
  const rc = done.region_check || {};
  const byBlock = rc.events_by_block || {};
  const outside = new Set(done.events_outside_region || []);
  const unknown = new Set(rc.events_unknown || []);
  const areaOf = (ev) => {
    const blocks = Object.keys(byBlock).filter((n) => (byBlock[n] || []).includes(ev));
    if (blocks.length) return note("inAreas", lang, { areas: blocks.join(sepOf(lang)) });
    if (outside.has(ev)) return note("outsideAll", lang);
    if (unknown.has(ev)) return note("unknownArea", lang);
    return "";
  };
  const boundOf = (label) => {
    const items = [...((push.sentConfig || {}).focus_events || []),
                   ...((push.sentConfig || {}).mute_events || [])];
    const hit = items.find((it) => (typeof it === "string" ? it : (it || {}).label) === label);
    const regs = hit && typeof hit !== "string" ? hit.regions || [] : [];
    return regs.length ? note("boundOnly", lang, { areas: regs.join(sepOf(lang)) }) : note("boundNone", lang);
  };
  const areas = (done.detected_events || []).map(areaOf).filter(Boolean);
  if (push.error && !m) {
    // 失败也得把 task_id 和「看运算过程」留着：停在这儿的人要的是「哪一步红的」，
    // 而那句话写在任务详情里，不在这条错误文案里。
    return (
      <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
        <div style={{ fontSize: 12, color: C.red, whiteSpace: "pre-wrap", wordBreak: "break-word" }}>
          {push.error}
        </div>
        <KV k="状态" v={STATUS_META[push.status] || push.status || "-"} />
        {/* 红的这一条也要看得见钱：三次都没出合规结果是三遍真打出去的调用，
            那笔账写在失败信封里，这一屏不读就永远只有「失败」两个字。 */}
        {tokenText(push.usage) && <KV k="token 账" v={tokenText(push.usage)} />}
        <KV k="task_id" v={push.task_id || "-"} mono />
        <Btn onClick={onOpenRun} disabled={!push.task_id}>看运算过程</Btn>
      </div>
    );
  }
  if (!m) {
    return (
      <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
        <div style={{ fontSize: 12, color: C.dim }}>
          {`任务已登记（${STATUS_META[push.status] || push.status || "未知状态"}），结果还没回来。`}
        </div>
        <KV k="task_id" v={push.task_id} mono />
        {push.async && <KV k="查询" v={`/api/ai/recognize/${push.biz_key || ""}`} mono />}
      </div>
    );
  }
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
      <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
        {/* 这里原来有一枚「建议推送告警 / 不建议告警」的红绿牌。拿掉了：推不推是贵方规则引擎
            按逻辑组合判的事，demo 上摆一个我方给的建议色，看的人就把它当成结论用了。
            这一屏只发识别到的对象与事件；接口里的 suggest_alarm 暂时照旧带着。 */}
        <Badge color={C.amber}>
          {push.local ? "感知：本地上传图 + 模型" : "感知：公网真图 + 模型"}
        </Badge>
        <span style={sub}>{`${push.ms != null ? `${push.ms} ms` : ""}`}</span>
      </div>
      {/* 对客文字的取法（接口文档 §2.8）：有 _display 就用它，没有就用主格（中文底稿） */}
      <div style={{ fontSize: 12.5, lineHeight: 1.8 }}>
        {shownText(m.business_reason_display, m.business_reason)}
      </div>
      <KV k="拍摄时间" v={`${push.captured_at || note("noCapture", lang)} → ${
        m.time_in_range === true ? note("timeIn", lang)
          : m.time_in_range === false ? note("timeOut", lang)
            : note("timeUnknown", lang)}`} />
      <div style={{ fontSize: 12 }}>
        <span style={{ color: C.mute }}>识别到：</span>
        {(m.detected_events || []).length
          ? (m.detected_events || []).map((e) => (
            <span key={e} style={{ marginRight: 6, whiteSpace: "nowrap" }}>
              <Chip text={e} />
              {areaOf(e) && <span style={sub}>{areaOf(e)}</span>}
            </span>
          ))
          : <span style={sub}>（没有任何可确认事件）</span>}
        {!areas.length && (m.detected_events || []).length
          && <span style={sub}> 这条没圈几何区域，归属无账可核</span>}
      </div>
      <div style={{ fontSize: 12 }}>
        <span style={{ color: C.mute }}>命中：</span>
        {(m.focus_hit || []).map((e) => (
          <span key={`h-${e}`} style={{ marginRight: 6, whiteSpace: "nowrap" }}>
            <Chip text={`关注 ${e}`} on tone={C.green} />
            <span style={sub}>{boundOf(e)}</span>
          </span>
        ))}
        {(m.mute_hit || []).map((e) => (
          <span key={`u-${e}`} style={{ marginRight: 6, whiteSpace: "nowrap" }}>
            <Chip text={`勿扰 ${e}`} on tone={C.red} />
            <span style={sub}>{boundOf(e)}</span>
          </span>
        ))}
        {!(m.focus_hit || []).length && !(m.mute_hit || []).length && (
          <span style={sub}>{note("noHit", lang)}</span>
        )}
        {/* 命中是按语义判的：这里显示的是你配置里写的那条原话，不是画面报告的那个词。
            依据（画面里认出的那个事件）在上一行那句归因里。 */}
        <span style={sub}>{note("hitNote", lang)}</span>
      </div>
      <KV k="画面摘要" v={m.summary} />
      <KV k="目标框" v={`${(m.targets || []).length} 个${
        (m.targets || []).length ? ` · ${JSON.stringify(m.targets[0].bbox)}` : ""}`} mono />
      {/* 每个目标落在哪块：核对「区域约束」靠的就是这一行，光看框坐标对不上画面。 */}
      {(m.targets || []).map((t, i) => (
        <div key={`t-${i}`} style={{ ...sub, fontSize: 11.5, marginLeft: 12 }}>
          {`${i + 1}. ${t.label || t.base || "?"} · ${JSON.stringify(t.bbox)} · ${
            (t.in_region_names || []).length
              ? note("inAreas", lang, { areas: (t.in_region_names || []).join(sepOf(lang)) })
              : t.in_region === false ? note("outsideAll", lang) : note("unknownArea", lang)}`}
        </div>
      ))}
      {/* 模型名与 token 账都不在对外契约里（那是记账），从感知那一步的全文读；替身这一条要
          照实说「没打过」，否则这屏会把没花的那次调用记成花了。 */}
      <KV k="用的模型" v={push.model || "-"} mono />
      {tokenText(push.usage) && <KV k="token 账" v={tokenText(push.usage)} />}
      <div style={{ display: "flex", gap: 8, alignItems: "center", marginTop: 2, flexWrap: "wrap" }}>
        <Btn onClick={onOpenRun}>看运算过程</Btn>
        <span style={sub}>{`task_id ${push.task_id || "-"}`}</span>
        {detail && <span style={sub}>{`详情读到 ${STATUS_META[detail.status] || detail.status}`}</span>}
      </div>
      {err && <div style={{ ...hint, color: C.amber }}>{err}</div>}
    </div>
  );
}

// ---------------------------------------------------------------------------
export default function AlarmSim() {
  const stored = useMemo(loadStore, []);
  const [sessionId, setSessionId] = useState(stored.session_id || `sim-${shortId()}`);
  const [config, setConfig] = useState({ ...EMPTY_CONFIG, ...(stored.config || {}) });
  // 屏面语言（宏视 12-02 那条「选英文时识别区域还是中文」）：跟着这一台演示设备存，
  // 默认空串 = 不带 lang = 现状中文基线，接口那边一个字节都不会多给。
  const [lang, setLang] = useState(stored.lang || "");
  const [saved, setSaved] = useState(!!stored.saved);
  const [h5Key, setH5Key] = useState(0);
  const [receipt, setReceipt] = useState(null);
  const [catalog, setCatalog] = useState(null);
  const [times, setTimes] = useState(null);
  const [pushBusy, setPushBusy] = useState(false);
  const [push, setPush] = useState(null);
  const [detail, setDetail] = useState(null);
  const [layerErr, setLayerErr] = useState("");
  const [form, setForm] = useState({
    imageSource: "sample", imageUrl: "", capturedAt: "",
    eventId: `sim-${shortId()}`, async: false,
  });
  // 本地抓图这一路：选中的 File 与上传回执单独放，切回公网 URL 再切回来不用重传。
  const [localImg, setLocalImg] = useState({ file: null, uploaded: null, uploading: false, err: "", errRetry: false });

  // 剧本清单：场景跟着配置走，这样替身里的 scene 就是用户口里那个场景
  useEffect(() => {
    (async () => {
      const r = await api.simScripts(config.scene && config.scene !== "未提及" ? config.scene : "");
      if (r.ok) setCatalog(r.data);
    })();
  }, [config.scene]);

  // 时段内/时段外两个时间戳由后端按当前时间段算 —— 判定规则只写在 alarm_core 那一处。
  // 还没配时间段也照算：后端会按全天摊开，并把「按什么窗算的」回给你（见下面那条窗口说明）。
  useEffect(() => {
    const wins = winsOf(config);
    let live = true;
    (async () => {
      const r = await api.simTimes(wins);
      if (live && r.ok) setTimes(r.data);
    })();
    return () => { live = false; };
  }, [config.time_ranges]);

  useEffect(() => {
    localStorage.setItem(STORE, JSON.stringify({ session_id: sessionId, config, saved, lang }));
  }, [sessionId, config, saved, lang]);

  // ① 那一屏（交付物那份 H5）发上来的两件事：会话号、保存后的那份契约字段。
  // 只收同源、只认带 zhiliuH5 标记的那两种，其它窗口消息一概不动状态 ——
  // 「保存之后的值进 ②」这条链只有这一个入口，门户不再自己打一次 /api/ai/intent。
  useEffect(() => {
    const onHost = (e) => {
      const act = hostEvent(e.data, e.origin === window.location.origin);
      if (!act) return;
      if (act.session) setSessionId(act.session);
      if (act.saved) {
        const next = { ...EMPTY_CONFIG, ...act.saved };
        setConfig(next);
        setSaved(true);
        setReceipt({ at: new Date().toLocaleTimeString("zh-CN", { hour12: false }), config: next });
      }
    };
    window.addEventListener("message", onHost);
    return () => window.removeEventListener("message", onHost);
  }, []);

  const reloadPhone = useCallback(() => {
    // 「重开这台手机」= 换一台没配过规则的设备：H5 重新加载后自己起新会话，
    // 这里把上一屏的回执与「已保存」那枚徽章一起抹掉，免得 ② 还挂着旧的那一行。
    setH5Key((k) => k + 1);
    setReceipt(null);
    setSaved(false);
  }, []);

  const openRun = useCallback(async (taskId) => {
    if (!taskId) return;
    setDetail(null);
    const r = await api.taskDetail(taskId);
    if (r.ok) setDetail(r.data);
    else setLayerErr(r.error || "详情没读回来");
  }, []);

  // 选完就传：以前这里停一步、要再点一颗「传到服务器」，而这一路只有「传了」和「没传」
  // 两种状态，中间那一步不给客户任何信息，只是多一次点击。失败时才出「重传」那一颗。
  const uploadLocal = useCallback(async (file) => {
    if (!file) return;
    // 尺寸闸只有一个数：common/uploads.MAX_IMAGE_BYTES，随剧本清单现读带过来。
    // 先在这里说清，别让用户等一次 50MB 的上传再吃一句网关错误；清单还没读回来
    // 时不拦，后端那道闸照样在 —— 前端不自己演一个数字。
    const limit = catalog?.max_image_bytes || 0;
    if (limit && file.size > limit) {
      setLocalImg((s) => ({
        ...s,
        err: `这张图 ${Math.round(file.size / 1024 / 1024)}MB，超过 ${Math.round(limit / 1024 / 1024)}MB：先压到 1~2MB 再选。`,
        errRetry: false,
      }));
      return;
    }
    setLocalImg((s) => ({ ...s, uploading: true, err: "" }));
    try {
      const d = await api.uploadFile(file);
      if (!d || !d.file_id) throw new Error("上传接口没回 file_id");
      setLocalImg((s) => ({ ...s, uploading: false, uploaded: d }));
    } catch (e) {
      const msg = e?.response?.data?.error || e?.message || "上传没成";
      setLocalImg((s) => ({ ...s, uploading: false, err: `上传没成：${msg}`, errRetry: true }));
    }
  }, [catalog]);

  const pickLocal = useCallback((file) => {
    setLocalImg({ file: file || null, uploaded: null, uploading: false, err: "", errRetry: false });
    if (file) uploadLocal(file);
  }, [uploadLocal]);

  const pushAlarm = useCallback(async () => {
    const source = form.imageSource;
    const samples = catalog?.sample_images || [];
    const sample = samples[0];
    const local = source === "local";
    if (local && !localImg.uploaded) {
      setPush({ error: "这张图还没传进服务：换一张重选（选完自动传），传进去后再推这条报警。" });
      return;
    }
    if (source === "url" && !form.imageUrl.trim()) {
      setPush({ error: "没给抓图：填一条模型侧下载得到的公网 URL，或切到「服务自带样张」「本地图片」。" });
      return;
    }
    if (source === "sample" && !sample) {
      setPush({ error: "样张清单还没读回来（或服务上没有 /h5/assets 那批图）：先切「本地图片」或「公网 URL」。" });
      return;
    }
    const payload = {
      // 样张走 URL：那是本服务自己挂出去的文件，模型侧一定下载得到 —— 「参数设不齐」
      // 多数就是缺这一格。绝对地址由前端拼，相对地址模型那边取不到。
      image_url: source === "sample" ? `${window.location.origin}${sample.url}`
        : source === "url" ? form.imageUrl.trim() : "",
      captured_at: form.capturedAt || null,
      event_id: form.eventId || null,
      config: alarmConfigPayload(config),
    };
    // 屏面语言：带了 lang 这条识别的对客文字才出 _display 那一版（不带 = 中文基线）
    if (lang) payload.lang = lang;
    if (source === "sample" && sample.width) {
      // 尺寸用现读的数带过去（原样回显给前端换算像素框用），不写死
      payload.image_width = sample.width;
      payload.image_height = sample.height;
    }
    if (local) payload.image_file_id = localImg.uploaded.file_id;
    const input = { text: JSON.stringify(payload) };

    setPushBusy(true);
    setDetail(null);
    setLayerErr("");
    try {
      const r = await api.postRaw("POST", "/api/ai/tasks", {
        type: "alarm_recognize", input, biz_key: payload.event_id,
        session_id: sessionId, wait_secs: form.async ? 0 : 90, max_attempts: 1,
      });
      if (!r.ok) {
        const body = r.data || {};
        setPush({ error: body.error || body.detail?.toString?.() || `HTTP ${r.httpStatus}`,
                  task_id: body?.data?.task_id });
        return;
      }
      let d = r.data.data;
      // 异步 / 等超时都先给回执：这一屏按秒轮询到终态，最多再等 90 秒
      for (let i = 0; i < 90 && !["succeeded", "failed", "canceled"].includes(d.status); i += 1) {
        await new Promise((res) => setTimeout(res, 1000));
        const again = await api.postRaw("GET", `/api/ai/tasks/${d.task_id}`, null, { timeoutMs: 8000 });
        if (!again.ok) break;
        d = again.data.data;
      }
      const res = await api.taskResult(d.task_id);
      // 这一屏给的就是宏视会拿到的那几格（流程声明的 output），中间步骤与记账不在里面。
      // 替身标记、「实际用的哪一档」和这一条的 token 账属于排障信息，另从感知那一步的全文取。
      // 失败的那条也要取：三次都没出合规结果是三遍真花出去的调用，那笔账就写在这一步的
      // 失败信封里（见 common/result.py 的 data 那格），不读就等于没有。
      const view = res.ok ? res.data.result : null;
      const m = view && Object.keys(view).length ? view : null;
      const perc = ["succeeded", "failed"].includes(d.status)
        ? await api.taskStepFull(d.task_id, "perceive_image").catch(() => null)
        : null;
      const p = perc?.ok ? perc.data.data : null;
      const why = d.error || (res.ok ? "" : (res.error || "结果没读回来"));
      setPush({
        task_id: d.task_id, status: d.status, error: d.status === "succeeded" ? "" : why,
        biz_key: payload.event_id, async: form.async, ms: d.elapsed_ms,
        captured_at: payload.captured_at,
        match_rules: m,
        // 规则绑没绑块，只有发出去的那份 config 知道（回包给的是判定，不是配置）
        sentConfig: JSON.parse(JSON.stringify(config || {})),
        // 这条报警发出去时用的屏面语言：④ 的注解按它出，不按页面当前选择
        sentLang: (typeof lang === "string" && lang) ? lang : "",
        local,
        model: p?.model || null,
        usage: p?.usage || null,
      });
    } finally {
      setPushBusy(false);
    }
  }, [catalog, config, form, sessionId, localImg, lang]);

  return (
    <div style={{ height: "100%", display: "flex", flexDirection: "column", background: C.bg }}>
      <div
        style={{
          flexShrink: 0, display: "flex", gap: 10, alignItems: "center", flexWrap: "wrap",
          padding: "8px 12px", background: "#fff", borderBottom: `1px solid ${C.line}`,
          fontSize: 12,
        }}
      >
        <b style={{ fontSize: 13 }}>AI 值守模拟</b>
        <Badge color={C.blue}>{`会话 ${sessionId}`}</Badge>
        <Btn onClick={reloadPhone} title="重开 ① 那一屏：换一台没配过规则的设备（新的 session_id），上一屏的回执一起抹掉">
          重开这台手机
        </Btn>
        <span style={sub}>
          ① 就是 APP 侧那份 H5（同源嵌进来，交付物同一份文件）→ 它保存后的配置进 ② →
          ③ 用这份配置推一条报警（真登记 alarm_recognize 任务）→ ④ 看判定
        </span>
        <span style={{ marginLeft: "auto", ...sub }}>
          {`关注 ${config.focus_events.length} 项 · 勿扰 ${config.mute_events.length} 项 · 时段 ${
            winsText(config)}`}
        </span>
      </div>

      {/* 允许换行：手机那一屏 430px 才不挤，三栏硬并排时窄窗口只能横向溢出，
          看着像界面坏了。宽屏（≥1200）三栏照样一行，跟原来一样。 */}
      <div style={{ flex: 1, minHeight: 0, display: "flex", flexWrap: "wrap", gap: 10, padding: 10, overflow: "auto" }}>
        {/* 下限就是手机那一屏的宽度：窗口不够宽时宁可整行独占，也不把 430px 的界面压扁 */}
        <Col title="① 说清你要的告警规则（APP 侧那份 H5）" flex="1 1 440px" minWidth={430}>
          <Phone reloadKey={h5Key} />
        </Col>

        <Col title="② 现在这份告警配置">
          <ConfigPane
            catalog={catalog} config={config}
            setConfig={(c) => { setConfig(c); }}
            saved={saved} receipt={receipt}
            fileId={(localImg.uploaded || {}).file_id} lang={lang}
          />
        </Col>

        <div style={{ flex: "1 1 360px", minWidth: 320, display: "flex", flexDirection: "column", gap: 10 }}>
          <Col title="③ 推一条设备报警" flex="1 1 auto" style={{ minHeight: 360 }}>
            <PushPane
              catalog={catalog} config={config} setConfig={setConfig} times={times} form={form}
              busy={pushBusy} onPush={pushAlarm}
              setForm={setForm}
              onPickTime={(v) => setForm({ ...form, capturedAt: v })}
              localImg={localImg} onPickLocal={pickLocal} onUploadLocal={uploadLocal}
              lang={lang} setLang={setLang}
            />
          </Col>
          <Col title="④ 这条报警判成什么" flex="1 1 auto" style={{ minHeight: 240 }}
            right={push && push.task_id ? <Btn onClick={() => openRun(push.task_id)}>运算过程</Btn> : null}>
            <ResultPane
              push={push} detail={detail} err={layerErr}
              onOpenRun={() => push && push.task_id && openRun(push.task_id)}
            />
          </Col>
        </div>
      </div>

      {detail && (
        <TaskRunLayer detail={detail} err={layerErr} onClose={() => setDetail(null)} />
      )}

    </div>
  );
}
