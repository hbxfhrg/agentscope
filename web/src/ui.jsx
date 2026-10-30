// 后台页面共用的最小 UI 件：样式沿用现有前端的做法（内联 style，不引额外 UI 库），
// 把这四个模块页长得一样的东西收在一处，省得每页复制一遍色号。
export const C = {
  bg: "#f6f8fa",
  panel: "#fff",
  line: "#e5e7eb",
  text: "#1f2328",
  dim: "#57606a",
  mute: "#8b949e",
  blue: "#1f6feb",
  green: "#1a7f37",
  red: "#cf222e",
  amber: "#d29922",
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

export function Panel({ title, right, children, style }) {
  return (
    <div
      style={{
        background: C.panel,
        border: `1px solid ${C.line}`,
        borderRadius: 8,
        padding: 12,
        ...style,
      }}
    >
      {(title || right) && (
        <div
          style={{
            display: "flex",
            justifyContent: "space-between",
            alignItems: "center",
            marginBottom: 10,
          }}
        >
          <div style={{ fontWeight: 600, fontSize: 14 }}>{title}</div>
          <div>{right}</div>
        </div>
      )}
      {children}
    </div>
  );
}

export function Badge({ children, color, title }) {
  return (
    <span
      title={title}
      style={{
        display: "inline-block",
        padding: "1px 7px",
        borderRadius: 10,
        fontSize: 11,
        lineHeight: "18px",
        color: color || C.dim,
        background: (color || C.dim) === C.mute ? "#f0f2f4" : `${color || C.dim}1a`,
        border: `1px solid ${(color || C.dim)}40`,
        whiteSpace: "nowrap",
      }}
    >
      {children}
    </span>
  );
}

export function Btn({ children, onClick, tone = "default", disabled, title }) {
  const pal = {
    default: { bg: "#fff", fg: C.text, bd: "#d0d7de" },
    primary: { bg: C.blue, fg: "#fff", bd: C.blue },
    danger: { bg: C.red, fg: "#fff", bd: C.red },
    ghost: { bg: "transparent", fg: C.blue, bd: C.blue },
  }[tone];
  return (
    <button
      onClick={onClick}
      disabled={disabled}
      title={title}
      style={{
        padding: "5px 12px",
        borderRadius: 6,
        fontSize: 13,
        cursor: disabled ? "not-allowed" : "pointer",
        background: pal.bg,
        color: pal.fg,
        border: `1px solid ${pal.bd}`,
        opacity: disabled ? 0.5 : 1,
      }}
    >
      {children}
    </button>
  );
}

export function Field({ label, children, hint }) {
  return (
    <label style={{ display: "block", fontSize: 12, color: C.dim }}>
      <div style={{ marginBottom: 4 }}>{label}</div>
      {children}
      {hint && <div style={{ marginTop: 4, color: C.mute }}>{hint}</div>}
    </label>
  );
}

export const inputStyle = {
  padding: "5px 8px",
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

export function ago(iso) {
  if (!iso) return "-";
  const t = new Date(iso.endsWith("Z") ? iso : iso + "Z").getTime();
  const s = Math.max(0, Math.round((Date.now() - t) / 1000));
  if (s < 60) return `${s} 秒前`;
  if (s < 3600) return `${Math.round(s / 60)} 分钟前`;
  if (s < 86400) return `${Math.round(s / 3600)} 小时前`;
  return `${Math.round(s / 86400)} 天前`;
}
