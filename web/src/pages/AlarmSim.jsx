// AI 值守「模拟实际操作」：把 APP 侧那条链在这里跑一遍完整闭环 ——
// 用自然语言配告警（真打 /api/ai/intent 的五态）→ 看清落成的一份 AlarmConfig →
// 推一条设备报警（真登记 alarm_recognize 任务）→ 读回建议告警与否。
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
  alarmConfigPayload, clearTimeRange, configSummary, mergeTimeRange, shownTimeRange, timeText,
} from "../alarmPush.js";
import TaskRunLayer from "../TaskRunLayer.jsx";
import Layer from "../Layer.jsx";
import { Badge, Btn, C, Field, KV, STATUS_META, inputStyle } from "../ui.jsx";

const STORE = "qc.alarm_sim";
const hint = { fontSize: 11, color: C.dim, lineHeight: 1.7 };
const sub = { fontSize: 11, color: C.mute };

const EMPTY_CONFIG = {
  scene: "未提及", focus_events: [], mute_events: [], mute_abstract: false,
  time_range: null, region: null,
};

// 五态里哪些该把回参的配置接过来：unsupported / running 那两态带的是「一份空草稿」
// （接口每态都填了这个键），照单全收会把用户刚配好的东西抹掉。
const ADOPT = new Set(["clarify", "pending_confirm", "saved"]);

const STATUS_TONE = {
  clarify: C.amber, pending_confirm: C.blue, saved: C.green,
  unsupported: C.red, running: C.amber,
};
const STATUS_LABEL = {
  clarify: "等补充", pending_confirm: "等确认", saved: "已保存",
  unsupported: "没落成", running: "还在跑",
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

function Col({ title, right, children, flex = "1 1 33%", style }) {
  return (
    <div
      style={{
        flex,
        minWidth: 300,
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
// 左：配置对话（真的五态，不是假对话）
// ---------------------------------------------------------------------------
function Chat({ turns, busy, catalog, onSend, onReset }) {
  const [text, setText] = useState("");
  const send = (msg, action) => {
    if (!msg || busy) return;
    onSend(msg, action);
  };
  return (
    <div style={{ display: "flex", flexDirection: "column", height: "100%" }}>
      <div style={{ flex: 1, minHeight: 0, overflow: "auto", paddingBottom: 8 }}>
        <div style={{ ...hint, marginBottom: 8 }}>
          {`按 APP 侧的说法直接讲，例如「晚上10点以后有人进店提醒我，宠物不要吵」。`
            + `画面里认得出什么就能设什么，下面这些只是常见写法示例（不是允许清单）：`
            + `${(catalog?.events || []).join("、") || "清单还在读…"}。`}
        </div>
        {!turns.length && (
          <div style={{ fontSize: 12, color: C.mute, lineHeight: 1.9 }}>
            这一屏真打 <code>/api/ai/intent</code>：只说代称（「打烊后」「上班时间」）不反问你，
            按宏视那张默认值表先填上、并在复述里说出来让你改；说「8-10不要提醒」这类**被排除的时段**，
            填的是它的补集（= 那两小时之外才提醒），同样会在复述里写明；两样都说不清才反问你（等补充）。
            超出口径的诉求不会硬凑一份配置，会把原因带出来。
          </div>
        )}
        {turns.map((t, i) => (
          <div
            key={`${i}-${t.role}`}
            style={{
              display: "flex",
              justifyContent: t.role === "me" ? "flex-end" : "flex-start",
              marginBottom: 8,
            }}
          >
            <div
              style={{
                maxWidth: "88%",
                padding: "7px 10px",
                borderRadius: 8,
                fontSize: 12.5,
                lineHeight: 1.7,
                whiteSpace: "pre-wrap",
                wordBreak: "break-word",
                background: t.role === "me" ? "#eef4ff" : "#f6f8fa",
                border: `1px solid ${t.role === "me" ? "#cfe0ff" : C.line}`,
                color: C.text,
              }}
            >
              {t.error && <span style={{ color: C.red }}>{t.text}</span>}
              {!t.error && t.text}
              {(t.status || t.ms != null) && (
                <div style={{ marginTop: 5, display: "flex", gap: 6, alignItems: "center", flexWrap: "wrap" }}>
                  {t.status && (
                    <Badge color={STATUS_TONE[t.status] || C.mute}>
                      {STATUS_LABEL[t.status] || t.status}
                    </Badge>
                  )}
                  {t.ms != null && <span style={sub}>{`${t.ms} ms`}</span>}
                </div>
              )}
              {t.status === "clarify" && (t.options || []).length > 0 && (
                <div style={{ marginTop: 6 }}>
                  {t.options.map((o) => (
                    <Chip key={o} text={o} on tone={C.blue} onClick={() => send(o)} />
                  ))}
                </div>
              )}
              {t.status === "pending_confirm" && (
                <div style={{ marginTop: 6, display: "flex", gap: 6 }}>
                  <Btn tone="primary" onClick={() => send("确认", "confirm")} disabled={busy}>
                    确认保存
                  </Btn>
                  <Btn onClick={() => send("取消")} disabled={busy}>驳回</Btn>
                </div>
              )}
            </div>
          </div>
        ))}
      </div>
      <div style={{ flexShrink: 0, borderTop: `1px solid ${C.line}`, paddingTop: 8 }}>
        <div style={{ display: "flex", gap: 6 }}>
          <input
            value={text}
            onChange={(e) => setText(e.target.value)}
            onKeyDown={(e) => e.key === "Enter" && (send(text.trim()), setText(""))}
            placeholder={busy ? "等这一句回话…" : "说你想要什么告警规则"}
            disabled={busy}
            style={{ ...inputStyle, flex: 1 }}
          />
          <Btn
            tone="primary"
            disabled={busy || !text.trim()}
            onClick={() => { send(text.trim()); setText(""); }}
          >
            {busy ? "…" : "发送"}
          </Btn>
          <Btn onClick={onReset} title="换一个新的 session_id：挂起中的那半截配置就作废">
            新会话
          </Btn>
        </div>
      </div>
    </div>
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

function RegionPane({ catalog, config, setConfig, fileId }) {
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
      const env = await api.suggestRegions(fileId);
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
      <div style={{ display: "flex", flexWrap: "wrap", gap: 6, marginTop: 6 }}>
        <Btn onClick={suggest} disabled={loading || !fileId}>
          {loading ? "识别中…" : "识别候选区域（真打一次视觉模型）"}
        </Btn>
        <Btn onClick={() => patch(() => [])} disabled={!regions.length}>清空</Btn>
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
function ConfigPane({ catalog, config, setConfig, saved }) {
  const events = catalog?.events || [];
  const scenes = catalog?.scenes || [];
  // 只填了一边时，那半条留在这一屏的草稿里。以前是直接写回 null：选完开始时间、结束还空着，
  // 配置就变成「没设时段」，重绘时输入框被抹回 --:-- —— 看着就像「这个框点不动、没法选」。
  // H5 那份是把两个值分开存的，没有这个毛病，所以这里按它的行为改。
  const [trDraft, setTrDraft] = useState(null);
  const tr = shownTimeRange(config, trDraft);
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
          : <Badge color={C.amber}>还没保存（对话里确认后才算）</Badge>}
        <span style={sub}>改这里不影响已保存的那份，但会跟着下一条报警一起发出去</span>
      </div>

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
          {(config.time_range || trDraft) && <Btn onClick={clearTime}>清空</Btn>}
        </div>
        {/* 原生时间框只能一格一格敲，这里给两个常用窗点一下就填好 —— 与对话那一屏
            「打烊后」套出来的默认值是同一个数，别两处各演一套 */}
        <div style={{ display: "flex", gap: 6, marginTop: 6, flexWrap: "wrap" }}>
          {[{ s: "22:00", e: "08:00", t: "夜间 22:00 至次日 08:00" },
            { s: "08:00", e: "22:00", t: "白天 08:00 至 22:00" }].map((q) => (
            <Chip key={q.s} text={q.t} on={!!config.time_range
              && config.time_range.start === q.s && config.time_range.end === q.e}
              tone={C.blue} onClick={() => { setTrDraft(null);
                setConfig({ ...config, time_range: { start: q.s, end: q.e } }); }} />
          ))}
        </div>
        {!config.time_range && (tr.start || tr.end) && (
          <div style={{ ...hint, color: C.amber, marginTop: 4 }}>
            {`还差${tr.start ? "结束" : "开始"}时间。只填一边不算设了时段，也不会发给后端。`}
          </div>
        )}
        {!config.time_range && !tr.start && !tr.end && (
          <div style={{ ...hint, color: C.amber, marginTop: 4 }}>没填时间段 = 全天都检测。</div>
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

      <Field label="值守区域">
        <input
          value={config.region || ""}
          onChange={(e) => setConfig({ ...config, region: e.target.value || null })}
          placeholder="留空表示不限定区域"
          style={{ ...inputStyle, width: "100%" }}
        />
        <div style={hint}>
          这一格是一句话提示（原样附加给模型「优先关注该区域」），不过滤任何东西。
          要几何框（回 <code>targets[].in_region</code> 那种）在右边「推一条报警」的图上传后框选，
          已选 {((config.regions || []).length)} 块 —— 配置接口自己不产坐标，
          坐标只随告警请求带过去。
        </div>
      </Field>
    </div>
  );
}

// ---------------------------------------------------------------------------
// 右：推一条报警（替身感知 / 真图 + 真模型）
// ---------------------------------------------------------------------------
function PushPane({
  catalog, config, setConfig, times, form, setForm, onPush, onPickTime, busy,
  localImg, onPickLocal, onUploadLocal,
}) {
  // 抓图来源三种：服务自带的样张（默认，一定能下载到）、本地上传件、宏视给的公网 URL。
  // 替身剧本这一屏已经没有入口了（后端仍认 perception_stand_in，那是测线与烟测不花钱的
  // 那条路，不是给人点的开关）—— 界面上留一个「不打模型」的按钮，客户点了看到的就不是
  // 产品真实会给的答案，11-24 就为这个绕了一圈。
  const samples = catalog?.sample_images || [];
  const sample = samples[form.sampleIndex] || samples[0] || null;
  const usingSample = form.imageSource === "sample" && !!sample;
  const local = form.imageSource === "local";
  // 尺寸闸的数只有一处权威（common/uploads.MAX_IMAGE_BYTES），随剧本清单现读带过来；
  // 清单还没读回来时不写数字，免得前端自己演一个「8MB」。
  const maxImgMb = Math.round((catalog?.max_image_bytes || 0) / 1024 / 1024) || null;
  // 把「按哪个窗算的」写在时间戳旁边：界面显示 22:00~08:00 而算的却是全天，
  // 是这一屏最容易骗人的一处，所以由后端把两件事分开回（time_range / displayed_as）。
  const windowText = !times
    ? "时间段窗口还在读…"
    : times.time_range
      ? `这两个时间戳按 ${timeText(times.time_range)} 算出来`
      : `还没配时间段，按全天摊开（${times.displayed_as.start}~${times.displayed_as.end}）算出来`;
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
      <Field label="抓图从哪来">
        <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
          <Chip text="服务自带样张" on={usingSample} tone={C.blue}
            title="本服务 /h5/assets 下的真实宏视抓图：模型侧一定下载得到，尺寸也现读带过去 —— 联调前先拿它跑通"
            onClick={() => setForm({ ...form, imageSource: "sample" })} />
          <Chip text="本地图片" on={local} tone={C.blue}
            title="选一张本机抓图传进服务，按上传件内联送模型 —— 不需要公网地址"
            onClick={() => setForm({ ...form, imageSource: "local" })} />
          <Chip text="公网 URL" on={form.imageSource === "url"} tone={C.blue}
            title="宏视报警服务器给的预签名地址：模型侧要能自己下载得到（有效期一类的口径见对客稿）"
            onClick={() => setForm({ ...form, imageSource: "url" })} />
        </div>
      </Field>
      {usingSample ? (
            <Field label={`样张（${samples.length} 张，清单由服务现读）`}>
              <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
                {samples.map((s, i) => (
                  <Chip key={s.url}
                    text={`${s.label}　${s.width || "?"}×${s.height || "?"}`}
                    on={(form.sampleIndex || 0) === i} tone={C.blue}
                    title={s.url}
                    onClick={() => setForm({ ...form, sampleIndex: i })} />
                ))}
              </div>
              <div style={{ ...hint, marginTop: 6 }}>
                {`这条报警会带 image_url=${sample.url}，并把 image_width/height 填成 ${sample.width}×${sample.height}`
                  + "（那两个数原样回显，前端换算像素框就靠它）。要试几何区域框选请用「本地图片」——"
                  + "候选识别认的是上传件 file_id。"}
              </div>
            </Field>
          ) : local ? (
            <Field label="本地抓图（传进服务后内联送模型）">
              <input type="file" accept="image/*"
                onChange={(e) => onPickLocal(e.target.files && e.target.files[0])}
                style={{ ...inputStyle, width: "100%" }} />
              <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap", marginTop: 6 }}>
                <Btn onClick={onUploadLocal} disabled={!localImg.file || localImg.uploading}>
                  {localImg.uploading ? "上传中…" : "传到服务器"}
                </Btn>
                <span style={sub}>
                  {maxImgMb
                    ? `超过 ${maxImgMb}MB 的图模型那一路不收，先压到 1~2MB 再选。`
                    : "模型那一路有尺寸闸，过大的图先压到 1~2MB 再选。"}
                </span>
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
                    <div style={{ ...hint, marginTop: 2 }}>
                      已落进服务 uploads/，推报警时按这个件内联送模型；换一张图要重新传。
                    </div>
                  </div>
                </div>
              )}
              {localImg.uploaded ? (
                <RegionPane
                  catalog={catalog} config={config} setConfig={setConfig}
                  fileId={localImg.uploaded.file_id}
                />
              ) : (
                <div style={{ ...hint, marginTop: 6 }}>
                  要选几何区域，先把图传进服务：候选识别认的是上传件 file_id ——
                  本地图没有公网地址，发 URL 给模型只会得到「图片无法获取」。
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
        这一屏没有替身分支：每条报警都真打视觉模型，一条要等十几秒、并产生一次真实调用费用。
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
  if (!push) {
    return (
      <div style={{ fontSize: 12, color: C.mute, lineHeight: 1.9 }}>
        还没推过报警。左边配好规则、中间给一张抓图，右边点「推这条报警」，这里会给出该不该告警、为什么。
      </div>
    );
  }
  const m = push.match_rules;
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
  const yes = m.suggest_alarm === true;
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
      <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
        <span
          style={{
            fontSize: 15, fontWeight: 600, padding: "4px 12px", borderRadius: 6,
            color: "#fff", background: yes ? C.red : C.green,
          }}
        >
          {yes ? "建议推送告警" : "不建议告警"}
        </span>
        <Badge color={C.amber}>
          {push.local ? "感知：本地上传图 + 模型" : "感知：公网真图 + 模型"}
        </Badge>
        <span style={sub}>{`${push.ms != null ? `${push.ms} ms` : ""}`}</span>
      </div>
      <div style={{ fontSize: 12.5, lineHeight: 1.8 }}>{m.business_reason}</div>
      <KV k="拍摄时间" v={`${push.captured_at || "（没给）"} → ${
        m.time_in_range === true ? "在时段内"
          : m.time_in_range === false ? "不在时段内"
            : "说不清（拍摄时间和时间段，总有一个没给）"}`} />
      <div style={{ fontSize: 12 }}>
        <span style={{ color: C.mute }}>识别到：</span>
        {(m.detected_events || []).length
          ? (m.detected_events || []).map((e) => <Chip key={e} text={e} />)
          : <span style={sub}>（没有任何可确认事件）</span>}
      </div>
      <div style={{ fontSize: 12 }}>
        <span style={{ color: C.mute }}>命中：</span>
        {(m.focus_hit || []).map((e) => <Chip key={`h-${e}`} text={`关注 ${e}`} on tone={C.green} />)}
        {(m.mute_hit || []).map((e) => <Chip key={`u-${e}`} text={`勿扰 ${e}`} on tone={C.red} />)}
        {!(m.focus_hit || []).length && !(m.mute_hit || []).length && (
          <span style={sub}>都没命中</span>
        )}
        {/* 命中是按语义判的：这里显示的是你配置里写的那条原话，不是画面报告的那个词。
            依据（画面里认出的那个事件）在上一行那句归因里。 */}
        <span style={sub}> 按你写的原话回；依据写在上面那句归因里</span>
      </div>
      <KV k="画面摘要" v={m.summary} />
      <KV k="目标框" v={`${(m.targets || []).length} 个${
        (m.targets || []).length ? ` · ${JSON.stringify(m.targets[0].bbox)}` : ""}`} mono />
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
  const [saved, setSaved] = useState(!!stored.saved);
  const [turns, setTurns] = useState([]);
  const [catalog, setCatalog] = useState(null);
  const [times, setTimes] = useState(null);
  const [chatBusy, setChatBusy] = useState(false);
  const [pushBusy, setPushBusy] = useState(false);
  const [push, setPush] = useState(null);
  const [detail, setDetail] = useState(null);
  const [layerErr, setLayerErr] = useState("");
  const [h5Open, setH5Open] = useState(false);
  const [form, setForm] = useState({
    imageSource: "sample", sampleIndex: 0, imageUrl: "", capturedAt: "",
    eventId: `sim-${shortId()}`, async: false,
  });
  // 本地抓图这一路：选中的 File 与上传回执单独放，切回公网 URL 再切回来不用重传。
  const [localImg, setLocalImg] = useState({ file: null, uploaded: null, uploading: false, err: "" });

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
    const tr = config.time_range || {};
    let live = true;
    (async () => {
      const r = await api.simTimes(tr.start || "", tr.end || "");
      if (live && r.ok) setTimes(r.data);
    })();
    return () => { live = false; };
  }, [config.time_range]);

  useEffect(() => {
    localStorage.setItem(STORE, JSON.stringify({ session_id: sessionId, config, saved }));
  }, [sessionId, config, saved]);

  const send = useCallback(async (message, action) => {
    setTurns((t) => [...t, { role: "me", text: message }]);
    setChatBusy(true);
    try {
      const r = await api.postRaw("POST", "/api/ai/intent", {
        message, session_id: sessionId, action: action || null, wait_secs: 90,
      });
      const body = r.data || {};
      const d = body.data || {};
      const text = r.ok
        ? (d.reply || d.error || "（这一句没带回复文案）")
        : (body.error || (body.detail && JSON.stringify(body.detail)) || `HTTP ${r.httpStatus}`);
      setTurns((t) => [...t, {
        role: "ai", text, error: !r.ok,
        status: r.ok ? d.status : null, ms: d.elapsed_ms ?? r.ms,
        options: (d.clarify && d.clarify.options) || [],
      }]);
      if (r.ok) {
        if (ADOPT.has(d.status) && d.config) setConfig({ ...EMPTY_CONFIG, ...d.config });
        setSaved(d.status === "saved");
      }
    } finally {
      setChatBusy(false);
    }
  }, [sessionId]);

  const resetSession = useCallback(() => {
    setSessionId(`sim-${shortId()}`);
    setTurns([]);
  }, []);

  const openRun = useCallback(async (taskId) => {
    if (!taskId) return;
    setDetail(null);
    const r = await api.taskDetail(taskId);
    if (r.ok) setDetail(r.data);
    else setLayerErr(r.error || "详情没读回来");
  }, []);

  const pickLocal = useCallback((file) => {
    setLocalImg({ file: file || null, uploaded: null, uploading: false, err: "" });
  }, []);

  const uploadLocal = useCallback(async () => {
    const f = localImg.file;
    if (!f) return;
    // 尺寸闸只有一个数：common/uploads.MAX_IMAGE_BYTES，随剧本清单现读带过来。
    // 先在这里说清，别让用户等一次 50MB 的上传再吃一句网关错误；清单还没读回来
    // 时不拦，后端那道闸照样在 —— 前端不自己演一个数字。
    const limit = catalog?.max_image_bytes || 0;
    if (limit && f.size > limit) {
      setLocalImg((s) => ({
        ...s,
        err: `这张图 ${Math.round(f.size / 1024 / 1024)}MB，超过 ${Math.round(limit / 1024 / 1024)}MB：先压到 1~2MB 再选。`,
      }));
      return;
    }
    setLocalImg((s) => ({ ...s, uploading: true, err: "" }));
    try {
      const d = await api.uploadFile(f);
      if (!d || !d.file_id) throw new Error("上传接口没回 file_id");
      setLocalImg((s) => ({ ...s, uploading: false, uploaded: d }));
    } catch (e) {
      const msg = e?.response?.data?.error || e?.message || "上传没成";
      setLocalImg((s) => ({ ...s, uploading: false, err: `上传没成：${msg}` }));
    }
  }, [localImg.file, catalog]);

  const pushAlarm = useCallback(async () => {
    const source = form.imageSource;
    const samples = catalog?.sample_images || [];
    const sample = samples[form.sampleIndex || 0] || samples[0];
    const local = source === "local";
    if (local && !localImg.uploaded) {
      setPush({ error: "本地图片还没传进服务：选完图点「传到服务器」，再推这条报警。" });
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
        local,
        model: p?.model || null,
        usage: p?.usage || null,
      });
    } finally {
      setPushBusy(false);
    }
  }, [catalog, config, form, sessionId, localImg]);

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
        <Btn onClick={() => setH5Open(true)} title="弹出一台手机：APP 侧那份 H5 设置界面，与交付物同一份文件">
          模拟 H5
        </Btn>
        <span style={sub}>
          左边说需求（真打 /api/ai/intent 的五态）→ 中间看这份配置 → 右边推一条报警（真登记 alarm_recognize 任务）
        </span>
        <span style={{ marginLeft: "auto", ...sub }}>
          {`关注 ${config.focus_events.length} 项 · 勿扰 ${config.mute_events.length} 项 · 时段 ${
            timeText(config.time_range)}`}
        </span>
      </div>

      <div style={{ flex: 1, minHeight: 0, display: "flex", gap: 10, padding: 10, overflow: "auto" }}>
        <Col title="① 说清你要的告警规则" right={chatBusy && <Badge color={C.amber}>等模型回话</Badge>}>
          <Chat turns={turns} busy={chatBusy} catalog={catalog} onSend={send} onReset={resetSession} />
        </Col>

        <Col title="② 现在这份告警配置">
          <ConfigPane
            catalog={catalog} config={config}
            setConfig={(c) => { setConfig(c); }}
            saved={saved}
          />
        </Col>

        <div style={{ flex: "1 1 34%", minWidth: 320, display: "flex", flexDirection: "column", gap: 10 }}>
          <Col title="③ 推一条设备报警" flex="1 1 auto" style={{ minHeight: 360 }}>
            <PushPane
              catalog={catalog} config={config} setConfig={setConfig} times={times} form={form}
              busy={pushBusy} onPush={pushAlarm}
              setForm={setForm}
              onPickTime={(v) => setForm({ ...form, capturedAt: v })}
              localImg={localImg} onPickLocal={pickLocal} onUploadLocal={uploadLocal}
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

      {h5Open && (
        <Layer
          title="H5 设置界面（模拟）"
          width="min(432px, 96vw)"
          bodyPad="0"
          onClose={() => setH5Open(false)}
        >
          {/* 同源加载交付物那份 index.html（服务挂在 /h5），不另存一份副本：
              双击离线开和这里弹出来的是同一个文件，改一处两边一起变。 */}
          <iframe
            src="/h5/index.html"
            title="AI 值守 H5 设置界面模拟"
            style={{
              display: "block", width: "100%", border: 0, background: "#fff",
              height: "min(844px, calc(92vh - 108px))",
            }}
          />
          <div style={{ ...hint, padding: "8px 12px", borderTop: `1px solid ${C.line}` }}>
            与双击打开的 index.html 是同一份文件；此处同源加载，值域与「用一句话设置」读真实接口。
            关闭只认右上角按钮或 ESC。
          </div>
        </Layer>
      )}
    </div>
  );
}
