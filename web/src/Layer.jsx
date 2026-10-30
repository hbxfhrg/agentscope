// 编排台里「一整屏」那层的壳：盖住整页、点空白处关、ESC 关、顶部一条就地回话。
//
// 为什么单独一个文件：提示词总览层和它里面的「贴一份提示词让模型拆」都是这一屏，
// 宽度、配色、关闭方式必须一样 —— 业务人员在同一层里跳来跳去时，壳变了会让他以为
// 换了一个工具。复制两份的代价就是这么出现的：一边改了圆角，另一边还是旧的。
import { useEffect } from "react";

const small = { fontSize: 11, color: "#8b949e", lineHeight: 1.7 };

export default function Layer({
  title = "提示词模板",
  flowName,
  type,
  onClose,
  msg,
  listenEsc = true,
  children,
}) {
  useEffect(() => {
    // listenEsc=false 给「一层套一层」的调用者：外层自己按「先退最里面那层」的顺序
    // 统一处理 ESC，两层都装监听器的话，一次按键会把内层和外层一起关掉。
    if (!listenEsc) return undefined;
    const onKey = (e) => e.key === "Escape" && onClose();
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose, listenEsc]);

  return (
    <div
      onClick={onClose}
      style={{
        position: "fixed",
        inset: 0,
        zIndex: 60,
        background: "rgba(27,31,36,.55)",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        padding: 20,
      }}
    >
      <div
        onClick={(e) => e.stopPropagation()}
        style={{
          width: "min(1180px, 96vw)",
          maxHeight: "92vh",
          display: "flex",
          flexDirection: "column",
          background: "#0d1117",
          color: "#e6edf3",
          border: "1px solid #30363d",
          borderRadius: 10,
          boxShadow: "0 16px 48px rgba(0,0,0,.45)",
          overflow: "hidden",
        }}
      >
        <div
          style={{
            display: "flex",
            alignItems: "center",
            gap: 10,
            padding: "12px 16px",
            borderBottom: "1px solid #30363d",
            background: "#161b22",
          }}
        >
          <b style={{ fontSize: 15 }}>{title}</b>
          <span style={{ fontSize: 12, color: "#8b949e" }}>
            {flowName || type} · <code>{type}</code>
          </span>
          {msg && <span style={{ fontSize: 12, color: "#7ee787", maxWidth: 460 }}>{msg}</span>}
          <button
            onClick={onClose}
            aria-label="关闭"
            style={{
              marginLeft: "auto",
              padding: "2px 10px",
              fontSize: 13,
              border: "1px solid #30363d",
              borderRadius: 6,
              background: "transparent",
              color: "#8b949e",
              cursor: "pointer",
            }}
          >
            {listenEsc ? "关闭（ESC）" : "返回"}
          </button>
        </div>
        <div style={{ overflowY: "auto", padding: "10px 16px 16px" }}>{children}</div>
      </div>
    </div>
  );
}

export { small };
