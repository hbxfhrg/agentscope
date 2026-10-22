import { useCallback, useEffect, useMemo, useState } from "react";
import ReactFlow, { Background, Controls, MiniMap, Handle, Position } from "reactflow";
import dagre from "dagre";
import * as api from "./api.js";

const COLOR = {
  ok: "#1a7f37",
  failed: "#cf222e",
  cached: "#0969da",
  background_started: "#8250df",
  running: "#f59e0b",
  unknown: "#8b949e",
};
const META = {
  ok: "完成",
  failed: "失败",
  cached: "缓存命中",
  background_started: "后台启动",
  running: "运行中",
  unknown: "未运行",
};
const td = { padding: "6px 4px", borderBottom: "1px solid #eee" };

function QcNode({ data }) {
  const c = COLOR[data.status] || COLOR.unknown;
  return (
    <div
      style={{
        border: `2px solid ${c}`,
        borderRadius: 8,
        background: "#fff",
        padding: "8px 12px",
        minWidth: 180,
        maxWidth: 220,
        textAlign: "center",
        boxShadow: "0 1px 3px rgba(0,0,0,.1)",
      }}
    >
      <Handle type="target" position={Position.Top} />
      <div style={{ fontWeight: 600, fontSize: 13 }}>{data.label}</div>
      {data.desc ? (
        <div style={{ fontSize: 11, color: "#57606a", marginTop: 2, lineHeight: 1.3 }}>
          {data.desc}
        </div>
      ) : null}
      <div style={{ fontSize: 11, color: c, marginTop: 2 }}>
        {META[data.status] || ""}
      </div>
      <Handle type="source" position={Position.Bottom} />
    </div>
  );
}
const nodeTypes = { qcNode: QcNode };

function layout(nodes, edges) {
  const g = new dagre.graphlib.Graph()
    .setGraph({ rankdir: "TB", nodesep: 40, ranksep: 60 })
    .setDefaultEdgeLabel(() => ({}));
  nodes.forEach((n) => g.setNode(n.id, { width: 200, height: 70 }));
  edges.forEach((e) => g.setEdge(e.source, e.target));
  dagre.layout(g);
  return nodes.map((n) => {
    const p = g.node(n.id);
    return { ...n, position: { x: p.x - 100, y: p.y - 35 } };
  });
}

export default function App() {
  const [flows, setFlows] = useState([]);
  const [type, setType] = useState("badge_qc");
  const [dag, setDag] = useState({ nodes: [], edges: [] });
  const [trace, setTrace] = useState([]);
  const [selected, setSelected] = useState(null);
  const [file, setFile] = useState(null);
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState("");
  const [live, setLive] = useState({ running: false, current: null, trace: [] });

  const refresh = useCallback(
    async (t) => {
      const d = await api.getDag(t).catch(() => ({ nodes: [], edges: [] }));
      setDag(d);
      const tr = await api.getTrace(t).catch(() => ({ trace: [] }));
      setTrace(tr.trace || []);
    },
    []
  );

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

  const statusOf = useCallback(
    (label) => {
      const hit = trace.find((s) => s.step === label);
      return hit ? hit.status || "unknown" : "unknown";
    },
    [trace]
  );

  // 运行中活动节点（并行组期间含其所有子节点）
  const runningLabels = useMemo(() => {
    if (!live.running || !live.current) return [];
    const node = dag.nodes.find((n) => n.label === live.current);
    if (node && node.kind === "parallel") {
      return [
        live.current,
        ...dag.nodes.filter((n) => n.parent && n.parent === node.id).map((n) => n.label),
      ];
    }
    return [live.current];
  }, [live, dag]);

  const runningSetIds = useMemo(
    () => new Set(dag.nodes.filter((n) => runningLabels.includes(n.label)).map((n) => n.id)),
    [dag, runningLabels]
  );

  const liveStatusOf = useCallback(
    (label) => {
      if (runningLabels.includes(label)) return "running";
      const hit = live.trace.find((s) => s.step === label);
      if (hit) return hit.status;
      if (live.running) return "unknown"; // 还没轮到
      return statusOf(label); // 结束态用最终 trace
    },
    [runningLabels, live, statusOf]
  );

  const rfNodes = useMemo(() => {
    const ns = dag.nodes.map((n) => ({
      id: n.id,
      type: "qcNode",
      data: { label: n.label, kind: n.kind, status: liveStatusOf(n.label) },
      position: { x: 0, y: 0 },
    }));
    return layout(ns, dag.edges);
  }, [dag, liveStatusOf]);

  const rfEdges = useMemo(
    () =>
      dag.edges.map((e, i) => {
        const active = live.running && runningSetIds.has(e.target);
        return {
          id: "e" + i,
          source: e.source,
          target: e.target,
          animated: active, // 仅指向当前活动节点的入边在动
          style: e.dashed
            ? { strokeDasharray: "6 4", stroke: "#8250df" }
            : { stroke: active ? COLOR.running : "#94a3b8" },
        };
      }),
    [dag, live, runningSetIds]
  );

  const onRun = async () => {
    setBusy(true);
    setMsg("");
    const flowId = "web-" + Date.now();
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
    // SSE：订阅实时进度（服务端边跑边推，无需轮询）
    let finished = false;
    setLive({ running: true, current: null, trace: [] });
    const es = new EventSource(api.runStreamUrl(type, flowId, fileId));
    es.onmessage = (ev) => {
      let d;
      try {
        d = JSON.parse(ev.data);
      } catch {
        return;
      }
      if (d.kind === "progress") {
        setLive({ running: true, current: d.current, trace: d.trace || [] });
      } else if (d.kind === "result") {
        setMsg(d.ok ? "运行成功 ✓" : "失败: " + (d.error || ""));
      } else if (d.kind === "error") {
        setMsg("失败: " + d.message);
      } else if (d.kind === "end") {
        finished = true;
        es.close();
        setLive({ running: false, current: null, trace: [] });
        refresh(type);
        setBusy(false);
      }
    };
    es.onerror = () => {
      // EventSource 默认自动重连会再次触发运行，这里直接关闭
      es.close();
      if (finished) return;
      setLive({ running: false, current: null, trace: [] });
      setMsg("连接中断或运行失败");
      setBusy(false);
    };
  };

  const selInfo = selected ? trace.find((s) => s.step === selected) : null;
  const selReq = selected
    ? dag.nodes.find((n) => n.label === selected)?.requires ?? []
    : [];

  return (
    <div style={{ display: "flex", height: "100vh" }}>
      <div style={{ flex: 1, position: "relative" }}>
        <div
          style={{
            position: "absolute",
            zIndex: 5,
            top: 12,
            left: 12,
            background: "#fff",
            padding: "10px 14px",
            borderRadius: 8,
            boxShadow: "0 1px 4px rgba(0,0,0,.12)",
            display: "flex",
            flexDirection: "column",
            gap: 8,
          }}
        >
          <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
            <strong>流程看板</strong>
            <select
              value={type}
              onChange={(e) => {
                const t = e.target.value;
                setType(t);
                setSelected(null);
                setMsg("");
                refresh(t);
              }}
              style={{ padding: "4px 8px", borderRadius: 6, border: "1px solid #ccc" }}
            >
              {flows.map((f) => (
                <option key={f.key} value={f.key}>
                  {f.name}
                </option>
              ))}
            </select>
          </div>
          <div style={{ fontSize: 12, color: "#57606a" }}>
            {flows.find((f) => f.key === type)?.description || ""}
          </div>
          <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
            <input
              type="file"
              onChange={(e) => setFile(e.target.files[0])}
              style={{ fontSize: 12 }}
            />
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
          </div>
          {msg && (
            <div
              style={{
                fontSize: 12,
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
        <ReactFlow
          nodes={rfNodes}
          edges={rfEdges}
          nodeTypes={nodeTypes}
          fitView
          onNodeClick={(_, n) => setSelected(n.data.label)}
        >
          <Background />
          <Controls />
          <MiniMap />
        </ReactFlow>
      </div>
      <div
        style={{
          width: 320,
          background: "#fff",
          borderLeft: "1px solid #eee",
          padding: 16,
          overflow: "auto",
        }}
      >
        <h3 style={{ marginTop: 0 }}>运行详情</h3>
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
          </div>
        ) : (
          <div style={{ color: "#8b949e", fontSize: 13 }}>
            点击左侧任意节点查看运行详情。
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
    </div>
  );
}
