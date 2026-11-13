// 编排台和运维中心里「一整屏」那层的壳：盖住整页、ESC 关、顶部一条就地回话。
//
// 为什么单独一个文件：提示词总览层、它里面的「贴一份提示词让模型拆」、任务运行详情、
// 步骤全文都是这一屏，宽度、配色、关闭方式必须一样 —— 业务人员在同一层里跳来跳去时，
// 壳变了会让他以为换了一个工具。复制两份的代价就是这么出现的：一边改了圆角，另一边还是旧的。
//
// 关闭只有「关闭（ESC）」这一个出口（外加 ESC 键本身）：以前点空白处也关，而这一屏
// 装的是别人刚敲进去的草稿、刚取到的一万六千字正文，一次误点就没了 —— 关掉必须是他
// 自己动手，不能是鼠标滑到哪算哪。
import { useEffect, useRef } from "react";

const small = { fontSize: 11, color: "#57606a", lineHeight: 1.7 };

// 一层套一层时（任务运行详情里点「看全文」就是第二层），两层各自挂在 window 上的 ESC
// 监听器不分先后，一次按键会把内层和外层一起关掉 —— 里面那层刚取到的一万六千字还来不及
// 看就没了，外面那层也跟着没。所以打开的层按打开顺序进这个栈，按键只交给栈顶那层：
// 第一次 ESC 退最里面，再按一次才退外面。
//
// 栈里放的是每次挂载生成的稳定对象，不是 onClose 本身：父级一重渲染，行内写的 onClose
// 就是个小函数，拿它当身份的话「清理—重挂」会把它重新压到栈顶，栈顶就不再是最里面那层了。
const openLayers = [];

export default function Layer({
  title = "提示词模板", flowName, type, onClose, msg, children,
  width = "min(1180px, 96vw)", bodyPad = "10px 16px 16px",
}) {
  // 每次渲染都记下最新的 onClose；挂载效果只跑一次，只管进出栈
  const closeRef = useRef(onClose);
  closeRef.current = onClose;

  useEffect(() => {
    const entry = { close: () => closeRef.current && closeRef.current() };
    openLayers.push(entry);
    const onKey = (e) => {
      if (e.key === "Escape" && openLayers[openLayers.length - 1] === entry) entry.close();
    };
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("keydown", onKey);
      const i = openLayers.indexOf(entry);
      if (i >= 0) openLayers.splice(i, 1);
    };
  }, []);

  return (
    <div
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
        style={{
          width,
          maxHeight: "92vh",
          display: "flex",
          flexDirection: "column",
          background: "#fff",
          color: "#1f2328",
          border: "1px solid #d0d7de",
          borderRadius: 10,
          boxShadow: "0 16px 48px rgba(31,35,40,.18)",
          overflow: "hidden",
        }}
      >
        <div
          style={{
            display: "flex",
            alignItems: "center",
            gap: 10,
            padding: "12px 16px",
            borderBottom: "1px solid #d0d7de",
            background: "#f6f8fa",
          }}
        >
          <b style={{ fontSize: 15 }}>{title}</b>
          {/* 步骤全文那一屏只有一句话要说（多大、哪来的），没有流程可标；没有就不画，
              画一条空的「· 」看着像这层少读了个字段。 */}
          {(flowName || type) && (
            <span style={{ fontSize: 12, color: "#57606a" }}>
              {flowName || type} · <code>{type}</code>
            </span>
          )}
          {msg && <span style={{ fontSize: 12, color: "#1a7f37", maxWidth: 460 }}>{msg}</span>}
          <button
            onClick={onClose}
            aria-label="关闭"
            style={{
              marginLeft: "auto",
              padding: "2px 10px",
              fontSize: 13,
              border: "1px solid #d0d7de",
              borderRadius: 6,
              background: "transparent",
              color: "#57606a",
              cursor: "pointer",
            }}
          >
            关闭（ESC）
          </button>
        </div>
        <div style={{ overflowY: "auto", padding: bodyPad }}>{children}</div>
      </div>
    </div>
  );
}

export { small };
