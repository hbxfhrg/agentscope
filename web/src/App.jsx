import { useCallback, useEffect, useMemo, useState } from "react";
import ReactFlow, { Background, Controls, MiniMap, Handle, Position } from "reactflow";
import "reactflow/dist/style.css";
import dagre from "dagre";
import * as api from "./api.js";

const COLOR = {
  ok: "#1a7f37",
  failed: "#cf222e",
  cached: "#0969da",
  background_started: "#8250df",
  running: "#f59e0b",
  retrying: "#d29922",
  awaiting: "#0969da",
  unknown: "#8b949e",
};
const META = {
  ok: "完成",
  failed: "失败",
  cached: "缓存命中",
  background_started: "后台启动",
  running: "运行中",
  retrying: "重试中",
  awaiting: "等待确认",
  unknown: "未运行",
};
const td = { padding: "6px 4px", borderBottom: "1px solid #eee" };

function QcNode({ data }) {
  const c = COLOR[data.status] || COLOR.unknown;
  const emoji =
    data.kind === "parallel" ? "▣" : data.kind === "background" ? "⚙" : "◆";
  const bg = data.kind === "background" ? "rgba(130,80,223,0.06)" : "#fff";
  const border = data.isParallelChild
    ? "1px dashed #d0bfff"
    : `1px solid ${c}`;
  return (
    <div
      style={{
        padding: "8px 12px",
        borderRadius: 8,
        background: bg,
        border,
        minWidth: 120,
        textAlign: "center",
        fontSize: 13,
        boxShadow: "0 1px 2px rgba(0,0,0,0.06)",
      }}
    >
      <Handle type="target" position={Position.Top} style={{ background: "#999" }} />
      <div style={{ fontWeight: 600 }}>
        {emoji} {data.label}
      </div>
      <div style={{ fontSize: 11, color: c, marginTop: 2 }}>
        {META[data.status] || ""}
      </div>
      <Handle type="source" position={Position.Bottom} style={{ background: "#999" }} />
    </div>
  );
}

const nodeTypes = { qc: QcNode };

function layout(dag) {
  const g = new dagre.graphlib.Graph();
  g.setDefaultEdgeLabel(() => ({}));
  g.setGraph({ rankdir: "TB", nodesep: 40, ranksep: 60 });
  (dag.nodes || []).forEach((n) =>
    g.setNode(n.id, { label: n.label, width: 150, height: 56 })
  );
  (dag.edges || []).forEach((e) => g.setEdge(e.source, e.target));
  dagre.layout(g);
  return {
    nodes: (dag.nodes || []).map((n) => {
      const p = g.node(n.id);
      let x = p.x - 75;
      let y = p.y - 28;
      if (n.parent) x += 30; // 并行子节点缩进
      return { ...n, x, y };
    }),
    edges: dag.edges || [],
  };
}

export default function App() {
  const [flows, setFlows] = useState([]);
  const [type, setType] = useState("badge_qc");
  const [dag, setDag] = useState({ nodes: [], edges: [] });
  const [trace, setTrace] = useState([]);
  const [selected, setSelected] = useState(null);
  const [file, setFile] = useState(null);
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState("");
  const [live, setLive] = useState({
    running: false,
    current: null,
    trace: [],
    awaiting: false,
    reason: null,
    suspendStep: null,
  });
  const [flowId, setFlowId] = useState(null);
  const [showCode, setShowCode] = useState(false);
  const [codeText, setCodeText] = useState("");
  const [saving, setSaving] = useState(false);
  const [suspendText, setSuspendText] = useState("");
  const [copied, setCopied] = useState("");

  const refresh = useCallback(async (t) => {
    const d = await api.getDag(t).catch(() => ({ nodes: [], edges: [] }));
    setDag(d);
    const tr = await api.getTrace(t).catch(() => ({ trace: [] }));
    setTrace(tr.trace || []);
  }, []);

  useEffect(() => {
    api
      .listFlows()
      .then((list) => {
        setFlows(list);
        const first = list[0]?.key || "badge_qc";
        setType(first);
        refresh(first);
      })
      .catch(() => {});
  }, [refresh]);

  const flowInput = flows.find((f) => f.key === type)?.input || "file";

  const selectFlow = (t) => {
    setType(t);
    setSelected(null);
    setShowCode(false);
    setMsg("");
    setText("");
    setFile(null);
    refresh(t);
  };

  const statusOf = useCallback(
    (label) => {
      const hit = trace.find((s) => s.step === label);
      return hit ? hit.status || "unknown" : "unknown";
    },
    [trace]
  );

  const liveStatusOf = useCallback(
    (label) => {
      if (live.awaiting && label === live.suspendStep) return "awaiting";
      const retries = live.trace.filter(
        (s) => s.step === label && s.status === "retry"
      );
      const finalHit = live.trace.find(
        (s) => s.step === label && s.status !== "retry"
      );
      if (retries.length && !finalHit) return "retrying";
      if (live.running && live.current === label) return "running";
      const hit = live.trace.find((s) => s.step === label);
      if (hit) return hit.status;
      if (live.running) return "unknown";
      return statusOf(label);
    },
    [live, statusOf]
  );

  const rfNodes = useMemo(() => {
    const { nodes } = layout(dag);
    return nodes.map((n) => ({
      id: n.id,
      type: "qc",
      position: { x: n.x, y: n.y },
      data: {
        label: n.label,
        status: liveStatusOf(n.label),
        desc: n.desc,
        kind: n.kind,
        parent: n.parent,
        isParallelChild: !!n.parent,
      },
    }));
  }, [dag, live]);

  const rfEdges = useMemo(
    () =>
      (dag.edges || []).map((e) => ({
        id: e.id,
        source: e.source,
        target: e.target,
        animated: false,
        style: { stroke: "#cbd5e1" },
      })),
    [dag]
  );

  const startStream = useCallback(
    (fid, opts = {}) => {
      setLive({
        running: true,
        current: null,
        trace: [],
        awaiting: false,
        reason: null,
        suspendStep: null,
        options: [],
      });
      setMsg("");
      const es = new EventSource(
        api.runStreamUrl(type, fid, opts.file_id || null, opts)
      );
      let suspended = false;
      es.onmessage = (ev) => {
        let d;
        try {
          d = JSON.parse(ev.data);
        } catch {
          return;
        }
        if (d.kind === "progress") {
          setLive((p) => ({
            ...p,
            running: true,
            current: d.current,
            trace: d.trace || [],
          }));
        } else if (d.kind === "suspended") {
          suspended = true;
          setLive((p) => ({
            ...p,
            running: true,
            current: d.step,
            awaiting: true,
            reason: d.reason,
            suspendStep: d.step,
            options: d.options || [],
          }));
        } else if (d.kind === "result") {
          setMsg(d.ok ? "运行成功 ✓" : "失败: " + (d.error || ""));
        } else if (d.kind === "error") {
          setMsg("失败: " + d.message);
        } else if (d.kind === "end") {
          es.close();
          if (suspended) return;
          setLive({
            running: false,
            current: null,
            trace: [],
            awaiting: false,
            reason: null,
            suspendStep: null,
            options: [],
          });
          refresh(type);
          setBusy(false);
        }
      };
      es.onerror = () => {
        es.close();
        if (suspended) return;
        setLive({
          running: false,
          current: null,
          trace: [],
          awaiting: false,
          reason: null,
          suspendStep: null,
          options: [],
        });
        setMsg("连接中断或运行失败");
        setBusy(false);
      };
    },
    [type, refresh]
  );

  const onRun = async () => {
    setBusy(true);
    setMsg("");
    const fid = "web-" + Date.now();
    setFlowId(fid);
    if (flowInput === "text") {
      if (!text.trim()) {
        setMsg("请先在文本框中输入待质检文本");
        setBusy(false);
        return;
      }
      startStream(fid, { text });
      return;
    }
    let fileId;
    try {
      if (file) {
        const u = await api.uploadFile(file);
        fileId = u.file_id;
      }
    } catch (e) {
      setMsg("上传失败: " + e.message);
      setBusy(false);
      return;
    }
    startStream(fid, { file_id: fileId });
  };

  const onConfirm = (decision) => {
    if (!flowId) return;
    setSuspendText("");
    startStream(flowId, { resume: true, decision });
  };

  const copyAddr = async (key, value) => {
    try {
      await navigator.clipboard.writeText(value);
    } catch {
      const ta = document.createElement("textarea");
      ta.value = value;
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      document.body.removeChild(ta);
    }
    setCopied(key);
    setTimeout(() => setCopied(""), 1500);
  };

  const onSaveCode = async () => {
    if (!selNode || selNode.lineno == null || selNode.end == null) {
      setMsg("该节点无法定位源码，无法保存");
      return;
    }
    setSaving(true);
    try {
      const res = await api.saveCode({
        type,
        step: selected,
        lineno: selNode.lineno,
        end: selNode.end,
        code: codeText,
      });
      if (res && res.ok) {
        setMsg("代码已保存 ✓（下次运行生效，可重新运行验证）");
        setShowCode(false);
        refresh(type);
      } else {
        setMsg("保存失败: " + ((res && res.error) || "未知错误"));
      }
    } catch (e) {
      setMsg("保存失败: " + e.message);
    } finally {
      setSaving(false);
    }
  };

  const selInfo = selected ? trace.find((s) => s.step === selected) : null;
  const selNode = selected
    ? dag.nodes.find((n) => n.label === selected) || null
    : null;
  const selReq = selNode?.requires ?? [];
  const selCode = selNode?.code ?? null;

  return (
    <div style={{ display: "flex", height: "100vh", overflow: "hidden" }}>
      {/* 列1：树型（仅流程名称） */}
      <div
        style={{
          width: 200,
          borderRight: "1px solid #e5e7eb",
          padding: 12,
          background: "#fff",
          overflow: "auto",
        }}
      >
        <h3 style={{ marginTop: 0 }}>流程</h3>
        {flows.map((f) => (
          <div
            key={f.key}
            onClick={() => selectFlow(f.key)}
            style={{
              padding: "8px 10px",
              borderRadius: 6,
              cursor: "pointer",
              marginBottom: 6,
              background: type === f.key ? "#eef4ff" : "transparent",
              borderLeft: "3px solid #1f6feb",
            }}
          >
            <div style={{ fontSize: 13, fontWeight: 600 }}>{f.name}</div>
            <div style={{ fontSize: 11, color: "#8b949e", marginTop: 2 }}>
              {f.description}
            </div>
          </div>
        ))}
      </div>

      {/* 列2：输入参数 + 最终结果 */}
      <div
        style={{
          width: 300,
          borderRight: "1px solid #e5e7eb",
          padding: 12,
          background: "#fff",
          overflow: "auto",
          display: "flex",
          flexDirection: "column",
          gap: 10,
        }}
      >
        <div>
          <h3 style={{ marginTop: 0 }}>输入参数</h3>
          <div style={{ fontSize: 12, color: "#57606a" }}>
            {flows.find((f) => f.key === type)?.description}
          </div>
          <div
            style={{
              fontSize: 11,
              color: "#57606a",
              marginTop: 6,
              marginBottom: 8,
              lineHeight: 1.9,
            }}
          >
            {(() => {
              const origin = window.location.origin;
              const apiRaw = flows.find((f) => f.key === type)?.api || "";
              const apiMethod = apiRaw.split(" ")[0] || "POST";
              const apiPath = apiRaw.split(" ")[1] || "";
              const apiUrl = apiPath ? origin + apiPath : "";
              const sseUrl = origin + "/api/flow/stream?type=" + type;
              const codeStyle = {
                background: "#f6f8fa",
                padding: "1px 5px",
                borderRadius: 4,
                fontFamily: "Consolas, monospace",
                wordBreak: "break-all",
              };
              const btnStyle = {
                padding: "0 6px",
                fontSize: 10,
                border: "1px solid #d0d7de",
                borderRadius: 4,
                background: "#fff",
                color: "#57606a",
                cursor: "pointer",
                flexShrink: 0,
              };
              return (
                <>
                  <div
                    style={{
                      display: "flex",
                      alignItems: "flex-start",
                      gap: 4,
                    }}
                  >
                    <span style={{ flexShrink: 0 }}>看板/SSE：</span>
                    <code style={{ ...codeStyle, flex: 1 }}>{sseUrl}</code>
                    <button
                      onClick={() => copyAddr("sse", sseUrl)}
                      style={btnStyle}
                    >
                      {copied === "sse" ? "已复制" : "复制"}
                    </button>
                  </div>
                  {apiUrl && (
                    <div
                      style={{
                        display: "flex",
                        alignItems: "flex-start",
                        gap: 4,
                      }}
                    >
                      <span style={{ flexShrink: 0 }}>同步接口：</span>
                      <code style={{ ...codeStyle, flex: 1 }}>
                        {apiMethod + " " + apiUrl}
                      </code>
                      <button
                        onClick={() => copyAddr("api", apiUrl)}
                        style={btnStyle}
                      >
                        {copied === "api" ? "已复制" : "复制"}
                      </button>
                    </div>
                  )}
                </>
              );
            })()}
          </div>
          {flowInput === "text" && (
            <textarea
              value={text}
              onChange={(e) => setText(e.target.value)}
              placeholder="粘贴待质检文本（支持长文本）…"
              rows={6}
              style={{
                fontSize: 13,
                width: "100%",
                maxWidth: 640,
                resize: "vertical",
                padding: 8,
                border: "1px solid #ccc",
                borderRadius: 6,
              }}
            />
          )}
          {flowInput === "file" && (
            <input
              type="file"
              onChange={(e) => setFile(e.target.files[0])}
              style={{ fontSize: 13 }}
            />
          )}
          {flowInput === "none" && (
            <div style={{ fontSize: 12, color: "#8b949e" }}>
              此流程无需输入参数
            </div>
          )}
          <div style={{ display: "flex", gap: 8, marginTop: 8, alignItems: "center" }}>
            <button
              onClick={onRun}
              disabled={busy}
              style={{
                padding: "6px 14px",
                border: 0,
                borderRadius: 6,
                background: "#1f6feb",
                color: "#fff",
                cursor: "pointer",
              }}
            >
              {busy ? "运行中…" : "运行一次"}
            </button>
            {live.awaiting && (
              <>
                <span style={{ color: COLOR.awaiting, fontSize: 12 }}>
                  ⏸ {live.reason}
                </span>
                {(live.options || []).length > 0 ? (
                  <>
                    {live.options.map((opt) => (
                      <button
                        key={opt}
                        onClick={() => onConfirm(opt)}
                        style={{ padding: "4px 10px", border: "1px solid #0969da", borderRadius: 6, background: "#fff", color: "#0969da", cursor: "pointer" }}
                      >
                        {opt}
                      </button>
                    ))}
                    <input
                      value={suspendText}
                      onChange={(e) => setSuspendText(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === "Enter" && suspendText.trim()) {
                          onConfirm(suspendText.trim());
                        }
                      }}
                      placeholder="输入回答…"
                      style={{ padding: "4px 8px", border: "1px solid #d0d7de", borderRadius: 6, fontSize: 12, width: 140 }}
                    />
                    <button
                      onClick={() => {
                        if (suspendText.trim()) onConfirm(suspendText.trim());
                      }}
                      disabled={!suspendText.trim()}
                      style={{ padding: "4px 10px", border: 0, borderRadius: 6, background: "#0969da", color: "#fff", cursor: "pointer" }}
                    >
                      发送
                    </button>
                  </>
                ) : (
                  <>
                    <button
                      onClick={() => onConfirm("approve")}
                      style={{ padding: "4px 10px", border: 0, borderRadius: 6, background: "#1a7f37", color: "#fff", cursor: "pointer" }}
                    >
                      确认放行
                    </button>
                    <button
                      onClick={() => onConfirm("reject")}
                      style={{ padding: "4px 10px", border: 0, borderRadius: 6, background: "#cf222e", color: "#fff", cursor: "pointer" }}
                    >
                      驳回
                    </button>
                  </>
                )}
              </>
            )}
          </div>
          {msg && (
            <div
              style={{
                fontSize: 12,
                marginTop: 8,
                color:
                  msg.startsWith("失败") || msg.startsWith("请求")
                    ? "#cf222e"
                    : "#1a7f37",
              }}
            >
              {msg}
            </div>
          )}
        </div>

        {live.running && (
          <div style={{ borderTop: "1px solid #eee", paddingTop: 10 }}>
            <h3 style={{ marginTop: 0 }}>运行过程</h3>
            <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
              {live.trace.map((s, i) => (
                <div
                  key={i}
                  style={{
                    display: "flex",
                    justifyContent: "space-between",
                    fontSize: 13,
                  }}
                >
                  <span>{s.step}</span>
                  <span style={{ color: COLOR[s.status] || COLOR.unknown }}>
                    {META[s.status] || s.status}
                  </span>
                </div>
              ))}
              {live.current && (
                <div
                  style={{ fontSize: 12, color: COLOR.running, marginTop: 2 }}
                >
                  ▶ 当前步骤：{live.current}
                </div>
              )}
            </div>
          </div>
        )}

        <div style={{ borderTop: "1px solid #eee", paddingTop: 10 }}>
          <h3 style={{ marginTop: 0 }}>最终结果</h3>
          {trace.filter((s) => s.data != null).length > 0 ? (
            <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
              {trace
                .filter((s) => s.data != null)
                .map((s, i) => (
                  <div key={i}>
                    <div style={{ fontWeight: 600, fontSize: 13, marginBottom: 4 }}>
                      {s.step}
                      <span
                        style={{
                          marginLeft: 6,
                          color: COLOR[s.status] || COLOR.unknown,
                          fontSize: 12,
                        }}
                      >
                        {META[s.status] || s.status}
                      </span>
                    </div>
                    <pre
                      style={{
                        background: "#f6f8fa",
                        padding: 8,
                        borderRadius: 6,
                        fontSize: 12,
                        whiteSpace: "pre-wrap",
                        wordBreak: "break-all",
                        margin: 0,
                      }}
                    >
                      {JSON.stringify(s.data, null, 2)}
                    </pre>
                  </div>
                ))}
            </div>
          ) : (
            <div style={{ color: "#8b949e", fontSize: 13 }}>
              运行后这里展示各步骤的最终输出。
            </div>
          )}
        </div>
      </div>

      {/* 列3：原图形流程 */}
      <div style={{ flex: 1, minWidth: 0, position: "relative" }}>
        <ReactFlow
          nodes={rfNodes}
          edges={rfEdges}
          nodeTypes={nodeTypes}
          fitView
          proOptions={{ hideAttribution: true }}
          onNodeClick={(_, n) => {
            setSelected(n.data.label);
            setShowCode(false);
          }}
          style={{ width: "100%", height: "100%" }}
        >
          <Background />
          <Controls />
          <MiniMap pannable zoomable />
        </ReactFlow>
      </div>

      {/* 列4：原流程详细 */}
      <div
        style={{
          width: 320,
          borderLeft: "1px solid #e5e7eb",
          padding: 12,
          background: "#fff",
          overflow: "auto",
        }}
      >
        <h3 style={{ marginTop: 0 }}>流程详细</h3>
        {selected ? (
          <div>
            <div style={{ fontWeight: 600, fontSize: 15 }}>{selected}</div>
            {selInfo ? (
              <table
                style={{
                  width: "100%",
                  borderCollapse: "collapse",
                  marginTop: 8,
                  fontSize: 13,
                }}
              >
                <tbody>
                  <tr>
                    <td style={td}>状态</td>
                    <td style={td}>
                      <b style={{ color: COLOR[selInfo.status] || COLOR.unknown }}>
                        {META[selInfo.status] || selInfo.status}
                      </b>
                    </td>
                  </tr>
                  <tr>
                    <td style={td}>类型</td>
                    <td style={td}>{selInfo.valuetype || "-"}</td>
                  </tr>
                  <tr>
                    <td style={td}>耗时</td>
                    <td style={td}>
                      {selInfo.duration_ms != null
                        ? selInfo.duration_ms + " ms"
                        : "-"}
                    </td>
                  </tr>
                  <tr>
                    <td style={td}>错误</td>
                    <td style={td}>{selInfo.error || "-"}</td>
                  </tr>
                  {selInfo.attempts != null && (
                    <tr>
                      <td style={td}>尝试次数</td>
                      <td style={td}>{selInfo.attempts}</td>
                    </tr>
                  )}
                  {selInfo.data != null && (
                    <tr>
                      <td style={td}>数据</td>
                      <td style={td}>
                        <pre
                          style={{
                            background: "#f6f8fa",
                            padding: 6,
                            borderRadius: 6,
                            fontSize: 12,
                            whiteSpace: "pre-wrap",
                            wordBreak: "break-all",
                            margin: 0,
                          }}
                        >
                          {JSON.stringify(selInfo.data, null, 2)}
                        </pre>
                      </td>
                    </tr>
                  )}
                </tbody>
              </table>
            ) : (
              <div style={{ color: "#8b949e", fontSize: 13, marginTop: 8 }}>
                该节点暂无运行记录（如并行组/汇合节点）。
              </div>
            )}
            {selReq.length > 0 && (
              <div style={{ fontSize: 13, marginTop: 8, color: "#57606a" }}>
                依赖上游：{selReq.join("、")}
              </div>
            )}
            {selCode && (
              <div style={{ marginTop: 10 }}>
                <button
                  onClick={() => {
                    setCodeText(selCode);
                    setShowCode(true);
                  }}
                  style={{
                    padding: "6px 12px",
                    border: "1px solid #1f6feb",
                    borderRadius: 6,
                    background: "#fff",
                    color: "#1f6feb",
                    cursor: "pointer",
                    fontSize: 13,
                  }}
                >
                  📄 查看完整代码
                </button>
              </div>
            )}
          </div>
        ) : (
          <div style={{ color: "#8b949e", fontSize: 13 }}>
            点击图形节点或下方步骤查看详情。
          </div>
        )}
        <h4>全部步骤</h4>
        <ul style={{ listStyle: "none", padding: 0, margin: 0, fontSize: 13 }}>
          {trace.map((s, i) => (
            <li
              key={i}
              onClick={() => setSelected(s.step)}
              style={{
                display: "flex",
                justifyContent: "space-between",
                padding: "6px 4px",
                borderBottom: "1px solid #f0f0f0",
                cursor: "pointer",
              }}
            >
              <span>{s.step}</span>
              <span style={{ color: COLOR[s.status] || COLOR.unknown }}>
                {META[s.status] || s.status}
              </span>
            </li>
          ))}
        </ul>
      </div>

      {showCode && selCode && (
        <div
          onClick={() => setShowCode(false)}
          style={{
            position: "fixed",
            inset: 0,
            background: "rgba(0,0,0,0.55)",
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            zIndex: 1000,
          }}
        >
          <div
            onClick={(e) => e.stopPropagation()}
            style={{
              background: "#0d1117",
              color: "#e6edf3",
              width: "82vw",
              maxWidth: 960,
              height: "82vh",
              borderRadius: 10,
              display: "flex",
              flexDirection: "column",
              padding: 16,
              boxShadow: "0 10px 40px rgba(0,0,0,0.4)",
            }}
          >
            <div
              style={{
                display: "flex",
                justifyContent: "space-between",
                alignItems: "center",
                marginBottom: 10,
              }}
            >
              <span style={{ fontWeight: 600, fontSize: 15 }}>
                {selected} · 步骤代码
              </span>
              <button
                onClick={() => setShowCode(false)}
                style={{
                  border: "1px solid #30363d",
                  background: "transparent",
                  color: "#e6edf3",
                  borderRadius: 6,
                  padding: "4px 10px",
                  cursor: "pointer",
                  fontSize: 13,
                }}
              >
                ✕ 关闭
              </button>
            </div>
            <div style={{ display: "flex", gap: 8, marginBottom: 8 }}>
              <button
                onClick={onSaveCode}
                disabled={saving}
                style={{
                  padding: "6px 14px",
                  border: 0,
                  borderRadius: 6,
                  background: "#1f6feb",
                  color: "#fff",
                  cursor: "pointer",
                  fontSize: 13,
                }}
              >
                {saving ? "保存中…" : "💾 保存"}
              </button>
              <button
                onClick={() => setCodeText(selCode)}
                style={{
                  padding: "6px 14px",
                  border: "1px solid #30363d",
                  borderRadius: 6,
                  background: "transparent",
                  color: "#e6edf3",
                  cursor: "pointer",
                  fontSize: 13,
                }}
              >
                重置
              </button>
            </div>
            <textarea
              value={codeText}
              onChange={(e) => setCodeText(e.target.value)}
              spellCheck={false}
              style={{
                flex: 1,
                width: "100%",
                resize: "none",
                overflow: "auto",
                fontSize: 13,
                lineHeight: 1.6,
                fontFamily: "Consolas, 'Courier New', monospace",
                whiteSpace: "pre",
                color: "#e6edf3",
                background: "#0d1117",
                border: "1px solid #30363d",
                borderRadius: 6,
                padding: 10,
                margin: 0,
                outline: "none",
              }}
            />
          </div>
        </div>
      )}
    </div>
  );
}
