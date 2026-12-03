// 后台页面共用的最小 UI 件：样式沿用现有前端的做法（内联 style，不引额外 UI 库），
// 把这四个模块页长得一样的东西收在一处，省得每页复制一遍色号。
import { useEffect, useState } from "react";

export const C = {
  bg: "#f6f8fa",
  panel: "#fff",
  line: "#e5e7eb",
  text: "#1f2328",
  dim: "#57606a",
  // 次要灰从 #8b949e 换到 #656d76：白底 3.08、页面底 2.89，都不到 WCAG 4.5，
  // 「字号小看着累」有一半其实是这一支灰造成的，不是字号。
  mute: "#656d76",
  // 蓝换深一档：#1f6feb 作为文字落在 #f6f8fa 上只有 4.35；作填充时白字 4.63 勉强够。
  // #1a5fd0 两头都过（字 5.49 / 白字 5.85），一个值不用分填充和文字两支。
  blue: "#1a5fd0",
  green: "#1a7f37",
  red: "#cf222e",
  // 琥珀 #d29922 作文字是 2.6，「首次使用」「租户管理员」那几处提示根本读不出；
  // #8a5f00 在白底 5.65、在 #fff8e6 提示底上 5.33。它和配色自检里那条「深色主题琥珀」
  // 只差一档，所以刻意错开 —— 撞上一个记号，整条清零规则就废了。
  amber: "#8a5f00",
};

// 排版与控件的刻度：字号只留三档，间距只走这一串，控件高度只有两个值。
// 为什么写在这：以前每屏自己挑 11/12/12.5/13/14 和 4/6/8/10 的 padding，
// 六屏摆在一起就没有节奏 —— 不是哪一屏写得错，是六屏各写各的。
export const T = {
  title: 15,
  body: 13,
  aux: 11.5,
  h: 32,
  hSm: 28,
  gap: { xs: 4, sm: 8, md: 12, lg: 16, xl: 24 },
};

export const STATUS_COLOR = {
  pending: C.mute,
  running: C.amber,
  awaiting: C.blue,
  succeeded: C.green,
  failed: C.red,
  canceled: C.mute,
  canceling: C.amber,
};

export const STATUS_META = {
  pending: "排队中",
  running: "执行中",
  awaiting: "等待人工",
  succeeded: "成功",
  failed: "失败",
  canceled: "已取消",
  canceling: "取消中",
};

// 回调那一列的四个值。投递中的那一档库里仍叫 pending（送达才写 succeeded），所以它读
// 「待投」而不是「投递中」—— 界面上说「正在投」而库里写着 pending，排障时会对不上号。
export const CALLBACK_META = {
  pending: "待投",
  sending: "投递中",
  succeeded: "已送达",
  failed: "投递失败",
  skipped: "无需回调",
};

// 步骤态：引擎写在 trace 每一行上的 status（ok/cached/retry/awaiting/…），和上面那个
// 「任务态」是两套词：任务跑成叫 succeeded，它下面某一步可能叫 cached；任务在排队时
// 一步都没有。以前这两套只分得清运行台，运维中心要看同一条 trace，就把这份配色/文案
// 抽到公共处 —— 抄一份的代价是两处对同一个 status 叫不同名字，或者新状态在一边没配色
// 而读起来像没跑。
export const STEP_COLOR = {
  ok: "#1a7f37",
  failed: "#cf222e",
  cached: "#0969da",
  background_started: "#8250df",
  running: "#bc4c00",
  retrying: "#9e6a03",
  retry: "#9e6a03",
  awaiting: "#0969da",
  unknown: "#57606a",
};

export const STEP_META = {
  ok: "完成",
  failed: "失败",
  cached: "缓存命中",
  background_started: "后台启动",
  running: "运行中",
  retrying: "重试中",
  retry: "重试中",
  awaiting: "等待确认",
  unknown: "未运行",
};

export const stepColor = (s) => STEP_COLOR[s] || STEP_COLOR.unknown;
export const stepMeta = (s) => STEP_META[s] || s || STEP_META.unknown;

// 一屏上不该常驻的说明，收在这枚小问号后面：点开才给，关掉就回到干净的那一屏。
// 以前这些句子直接摊在标题下面（登录页那一段最长），第一次用要读、以后每次都要跳过。
// 关闭只留问号本身和 ESC：和 Layer 那条口径一样，不用「点到别处就算关」。
export function HelpTip({ title = "说明", children }) {
  const [open, setOpen] = useState(false);
  useEffect(() => {
    if (!open) return undefined;
    const onKey = (e) => e.key === "Escape" && setOpen(false);
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open]);

  return (
    <span style={{ position: "relative", display: "inline-block" }}>
      <button
        onClick={() => setOpen((v) => !v)}
        aria-label={title}
        aria-expanded={open}
        style={{
          width: 17,
          height: 17,
          lineHeight: "15px",
          padding: 0,
          borderRadius: "50%",
          fontSize: 11,
          fontWeight: 600,
          cursor: "pointer",
          color: open ? C.blue : C.mute,
          background: "#fff",
          border: `1px solid ${open ? C.blue : "#d0d7de"}`,
        }}
      >
        ?
      </button>
      {open && (
        <div
          style={{
            position: "absolute",
            top: 24,
            left: -8,
            width: 330,
            zIndex: 30,
            padding: "10px 12px",
            background: "#fff",
            border: `1px solid ${C.line}`,
            borderRadius: 8,
            boxShadow: "0 8px 24px rgba(31,35,40,.14)",
            fontSize: 12,
            color: C.dim,
            lineHeight: 1.8,
            textAlign: "left",
          }}
        >
          {children}
        </div>
      )}
    </span>
  );
}

export function Panel({ title, right, children, style }) {
  return (
    <div
      style={{
        background: C.panel,
        border: `1px solid ${C.line}`,
        borderRadius: 10,
        padding: T.gap.lg,
        ...style,
      }}
    >
      {(title || right) && (
        <div
          style={{
            display: "flex",
            justifyContent: "space-between",
            alignItems: "center",
            gap: T.gap.md,
            marginBottom: T.gap.md,
          }}
        >
          <div style={{ fontWeight: 600, fontSize: T.title }}>{title}</div>
          <div style={{ display: "flex", alignItems: "center", gap: T.gap.sm }}>{right}</div>
        </div>
      )}
      {children}
    </div>
  );
}

// 一屏操作完之后那句回执。设置那几屏（配置项 / 后台口令 / 配置自检）共用一个形状：
// 同一句「已写入 2 项」在一屏是绿的、另一屏是灰的，读起来就像两屏没走同一套状态。
export function MsgBar({ msg }) {
  return (
    <div
      style={{
        marginBottom: 12,
        padding: "8px 12px",
        borderRadius: 6,
        fontSize: 13,
        background:
          msg.tone === "err" ? "#cf222e1a" : msg.tone === "warn" ? "#d299221a" : "#1a7f371a",
        color: msg.tone === "err" ? C.red : msg.tone === "warn" ? C.amber : C.green,
        border: `1px solid currentColor`,
      }}
    >
      {msg.text}
    </div>
  );
}

// 一行「标签 · 值」。运维中心和任务运行详情那一屏都是这种档案式的读法，左边那条窄列
// 写两遍就会一边 88px、一边 96px，两份对齐永远差几个像素。
export function KV({ k, v, mono }) {
  return (
    <div style={{ display: "flex", gap: 8, fontSize: 12, lineHeight: 1.9 }}>
      <div style={{ width: 88, color: C.mute, flexShrink: 0 }}>{k}</div>
      <div
        style={{
          color: C.text,
          fontFamily: mono ? "Consolas, monospace" : undefined,
          wordBreak: "break-all",
        }}
      >
        {v ?? "-"}
      </div>
    </div>
  );
}

export function Badge({ children, color, title }) {
  return (
    <span
      title={title}
      style={{
        display: "inline-block",
        padding: "1px 8px",
        borderRadius: 999,
        fontSize: 11.5,
        lineHeight: "18px",
        color: color || C.dim,
        background: (color || C.dim) === C.mute ? "#f0f2f4" : `${color || C.dim}14`,
        border: `1px solid ${(color || C.dim)}33`,
        whiteSpace: "nowrap",
      }}
    >
      {children}
    </span>
  );
}

// 按钮分四档：一行只给一个主按钮（primary），常规动作走描边，次要的走文字档，
// 危险动作填红并且只出现在确认那一步。以前只有一档描边、九颗排一行，眼睛分不出主次，
// 这就是「像控件堆」的直接原因；档位收在类里（index.css），态（hover/focus/disabled）
// 一次全屏幕生效，不用每屏自己补 onMouseEnter。
const BTN_CLS = {
  default: "qc-btn",
  primary: "qc-btn qc-btn--pri",
  danger: "qc-btn qc-btn--dgr",
  ghost: "qc-btn qc-btn--ghost",
};

export function Btn({ children, onClick, tone = "default", size = "md", disabled, title, style }) {
  const cls = `${BTN_CLS[tone] || BTN_CLS.default}${size === "sm" ? " qc-btn--sm" : ""}`;
  return (
    <button onClick={onClick} disabled={disabled} title={title} className={cls} style={style}>
      {children}
    </button>
  );
}

export function Field({ label, children, hint }) {
  return (
    <label style={{ display: "block", fontSize: 12.5, color: C.dim }}>
      <div style={{ marginBottom: 5 }}>{label}</div>
      {children}
      {hint && <div style={{ marginTop: 5, fontSize: T.aux, color: C.mute }}>{hint}</div>}
    </label>
  );
}

export const inputStyle = {
  height: T.h,
  padding: "0 10px",
  border: `1px solid #d0d7de`,
  borderRadius: 6,
  fontSize: 13,
  background: "#fff",
  color: C.text,
  outline: "none",
};

export function KB(n) {
  const v = Number(n || 0);
  if (v < 1024) return `${v} B`;
  if (v < 1024 * 1024) return `${(v / 1024).toFixed(1)} KB`;
  return `${(v / 1024 / 1024).toFixed(2)} MB`;
}

// 模型用量那一格。四格数字来自 ``flow_tasks.usage_*``（单任务）或它们的 SUM（按家汇总），
// 两边键名同一套，所以这一处格式化能同时喂任务列表的每一行、租户账目和门户。
// 返回 {head, detail}：表格那一列只放得下 head（调用次数），把入/出/缓存塞进去会把行挤散；
// 卡片那一屏 head 做大字、detail 做副行。分两处写数字迟早有一处的口径和另一处对不上。
// 一处不出数就全出数，一处没账就整格「—」：历史任务在记账列落地之前跑完，读出来是四个 0，
// 印成「0 次 · 0」会被当成「这条没花模型」，那是假账。
export function tokensText(usage) {
  const u = usage || {};
  const calls = Number(u.llm_calls || 0);
  const tin = Number(u.tokens_prompt || 0);
  const tout = Number(u.tokens_completion || 0);
  const cached = Number(u.tokens_cached || 0);
  if (!calls && !tin && !tout) return { empty: true, head: "—", detail: "没有记账" };
  const hit = tin >= 1000 ? ` · 缓存占 ${Math.round((cached / tin) * 100)}%` : "";
  return {
    empty: false,
    head: `${calls} 次`,
    detail: `入 ${nfmt(tin)} / 出 ${nfmt(tout)}${hit}`,
  };
}

// token 动辄几万，四位一切比 MB 那套更常用；不给小数，读的人要的是量级
function nfmt(v) {
  return String(v).replace(/\B(?=(\d{3})+(?!\d))/g, ",");
}

export function ago(iso) {
  if (!iso) return "-";
  const t = new Date(iso.endsWith("Z") ? iso : iso + "Z").getTime();
  const s = Math.max(0, Math.round((Date.now() - t) / 1000));
  if (s < 60) return `${s} 秒前`;
  if (s < 3600) return `${Math.round(s / 60)} 分钟前`;
  if (s < 86400) return `${Math.round(s / 3600)} 小时前`;
  return `${Math.round(s / 86400)} 天前`;
}

// 「N 天前」过了一天就糊成一片：按日期筛的时候恰恰要看每一行、每一步是哪天几点。
// 库里那些刻度是 UTC，这一格换算成本机钟面时间 —— 和日期选择框同一个时钟，对得上。
export function when(iso) {
  if (!iso) return "-";
  const d = new Date(iso.endsWith("Z") ? iso : `${iso}Z`);
  const p = (n) => String(n).padStart(2, "0");
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}
