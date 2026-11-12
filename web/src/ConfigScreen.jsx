// 编排台大页签里「整条流程级」那两屏共用的壳：参数配置、接口示例。
//
// 为什么单独一个文件：这两屏并排摆在同一条页签条上，配色、留白、顶上那行标题必须一样，
// 业务在两个页签之间跳不该觉得换了工具。以前参数是一层弹层（自己的深色壳 + 关闭按钮），
// 升成页签之后那层壳就多余了 —— 关掉页签这件事由页签条本身负责，不该再有一个「关闭」。
//
// 提示词那一屏（PromptOverview）没并进来：它里面还有筛选、分组和一层套一层的模板编辑器，
// 头部要放的东西比这里多，硬共一个壳只会把壳改成一堆可选参数。
import { small } from "./Layer.jsx";

const wrap = {
  height: "100%",
  display: "flex",
  flexDirection: "column",
  background: "#f6f8fa",
  color: "#1f2328",
  overflow: "hidden",
};

export default function ConfigScreen({ title, flowName, type, msg, children }) {
  return (
    <div style={wrap}>
      <div
        style={{
          display: "flex",
          alignItems: "center",
          gap: 10,
          padding: "10px 14px",
          borderBottom: "1px solid #d0d7de",
          background: "#fff",
          flex: "0 0 auto",
        }}
      >
        <b style={{ fontSize: 15 }}>{title}</b>
        <span style={{ fontSize: 12, color: "#57606a" }}>
          {flowName || type} · <code>{type}</code>
        </span>
        {/* 页签条那行的副标题在头顶上，这一行的 msg 是这一屏里操作的回话（已保存 / 已删除）：
            两个说的是两件事，各留各的位置。 */}
        {msg && (
          <span style={{ fontSize: 12, color: "#1a7f37", marginLeft: "auto", maxWidth: 460 }}>
            {msg}
          </span>
        )}
      </div>
      <div style={{ flex: "1 1 auto", minHeight: 0, overflowY: "auto", padding: "10px 16px 16px" }}>
        {children}
      </div>
    </div>
  );
}

export { small };
