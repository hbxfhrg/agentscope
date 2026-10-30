import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import ReactFlow, { Background, Controls, MiniMap, Handle, Position } from "reactflow";
import "reactflow/dist/style.css";
import dagre from "dagre";
import * as api from "./api.js";
import PromptPanel from "./PromptPanel.jsx";
import PromptOverview from "./PromptOverview.jsx";
import ParamsPanel from "./ParamsPanel.jsx";

// 流程卡片上的小按钮（参数）：浅底页面里的一枚小 chip，激活时反色。
const cardBtn = (active) => ({
  padding: "2px 8px",
  fontSize: 11,
  border: "1px solid #d0d7de",
  borderRadius: 5,
  background: active ? "#0969da" : "#fff",
  color: active ? "#fff" : "#0969da",
  cursor: "pointer",
});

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

// 节点相关方法的分类（/api/flow/symbols 的 role 字段）
const ROLE_LABEL = {
  step: "步骤函数",
  helper: "同文件 helper",
  const: "同文件常量",
  class: "同文件类",
  dependency: "外部业务函数",
  external_const: "外部常量",
  external_class: "外部类",
  assembly: "流程装配",
};
const ROLE_TINT = {
  step: "#1f6feb",
  helper: "#57606a",
  const: "#9e6a03",
  class: "#57606a",
  dependency: "#8250df",
  external_const: "#9e6a03",
  external_class: "#8250df",
  assembly: "#1a7f37",
};

function QcNode({ data }) {
  const c = COLOR[data.status] || COLOR.unknown;
  const emoji =
    data.kind === "parallel" ? "▣" : data.kind === "background" ? "⚙" : "◆";
  const bg = data.kind === "background" ? "rgba(130,80,223,0.06)" : "#fff";
  const border = data.isParallelChild
    ? "1px dashed #d0bfff"
    : `1px solid ${c}`;
  // 一张卡只留一行：名称 +（跑过时才出现的）状态。以前名称一行、状态一行，
  // 十层链路叠下来卡片总高接近 90px，fitView 只能把整张图缩到看不清。
  // 中文描述不占地方，挂到 title 上，鼠标停上去看。
  return (
    <div
      title={data.desc || ""}
      style={{
        display: "flex",
        alignItems: "center",
        gap: 6,
        padding: "4px 10px",
        borderRadius: 7,
        background: bg,
        border,
        minWidth: 118,
        fontSize: 12.5,
        lineHeight: 1.3,
        boxShadow: "0 1px 2px rgba(0,0,0,0.06)",
      }}
    >
      <Handle type="target" position={Position.Top} style={{ background: "#999" }} />
      <span style={{ fontWeight: 600, whiteSpace: "nowrap" }}>
        {emoji} {data.label}
      </span>
      {data.status !== "unknown" && (
        <span style={{ fontSize: 11, color: c, whiteSpace: "nowrap" }}>
          {META[data.status] || data.status}
        </span>
      )}
      <Handle type="source" position={Position.Bottom} style={{ background: "#999" }} />
    </div>
  );
}

const nodeTypes = { qc: QcNode };

// dagre 只按这里给的宽高排布：卡片实际尺寸改了就要同步这两个数，
// 给大了链路之间空一大截、给小了相邻节点压在一起。
const NODE_W = 150;
const NODE_H = 26;

function layout(dag) {
  const g = new dagre.graphlib.Graph();
  g.setDefaultEdgeLabel(() => ({}));
  // 层间距 30：标签提取那条链路一共 10 层，含卡片高约 560px，编排台那一列在
  // 常见笔记本高度下正好一屏装下，不用放大再拖。
  g.setGraph({ rankdir: "TB", nodesep: 26, ranksep: 30 });
  (dag.nodes || []).forEach((n) =>
    g.setNode(n.id, { label: n.label, width: NODE_W, height: NODE_H })
  );
  (dag.edges || []).forEach((e) => g.setEdge(e.source, e.target));
  dagre.layout(g);
  return {
    nodes: (dag.nodes || []).map((n) => {
      const p = g.node(n.id);
      let x = p.x - NODE_W / 2;
      let y = p.y - NODE_H / 2;
      if (n.parent) x += 18; // 并行子节点缩进
      return { ...n, x, y };
    }),
    edges: dag.edges || [],
  };
}

export default function App({ mode = "run" }) {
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
  // 编排台：选中节点的相关方法清单（每项单独编辑、单独保存）
  const [syms, setSyms] = useState([]);
  const [symErr, setSymErr] = useState("");
  const [symLoading, setSymLoading] = useState(false);
  const [activeSym, setActiveSym] = useState("");
  const [drafts, setDrafts] = useState({});
  const symLoaded = useRef("");
  const [suspendText, setSuspendText] = useState("");
  const [copied, setCopied] = useState("");
  const [scanning, setScanning] = useState(false);
  // 编排台右栏的两个页签：改代码（写回 .py + 热重载）/ 改提示词（只写覆盖表，回滚删一行）。
  // 预设参数不放这儿 —— 它按流程存（flow_params 主键是 flow_type + name），跟选中节点无关，
  // 排在节点面板的页签条里会被读成「节点的第三层」；改成流程卡片上的弹层。
  const [panelTab, setPanelTab] = useState("code");
  const [paramsOpen, setParamsOpen] = useState(false);
  // 编排台主区的大页签：流程（图）/ 提示词（整条流程的配置总览）。这一屏管的是
  // 「整条流程」，不是选中那个节点，所以排在图上方、占满中间整列；右栏那个 430px
  // 面板是跟着选中节点走的，看配置时用不上，整个让开。
  const [mainTab, setMainTab] = useState("flow");
  // 哪些流程开放了提示词配置：没声明段落清单的流程不该出现这个入口，否则点开是句
  // 「读不出来」，看着像坏了。读失败就当没有（少一个按钮，不影响跑流程）。
  const [promptable, setPromptable] = useState({});
  // 运行台：这条流程的预设变量 + 本次要覆盖的那几个（空着 = 用预设值）
  const [pvars, setPvars] = useState([]);
  const [pover, setPover] = useState({});

  const refresh = useCallback(async (t) => {
    const d = await api.getDag(t).catch(() => ({ nodes: [], edges: [] }));
    setDag(d);
    const tr = await api.getTrace(t).catch(() => ({ trace: [] }));
    setTrace(tr.trace || []);
  }, []);

  // 选中节点 → 拉出它相关的全部可编辑方法。同一个 type:step 只解析一次；
  // force=true 用在「保存成功之后」——那次替换会让同文件其它符号的行号整体位移。
  const loadSymbols = useCallback(async (t, step, force = false) => {
    const ck = `${t}:${step}`;
    if (!force && symLoaded.current === ck) return;
    symLoaded.current = ck;
    setSymLoading(true);
    setSymErr("");
    const r = await api
      .getNodeSymbols(t, step)
      .catch((e) => ({ ok: false, error: "解析失败: " + e.message }));
    if (symLoaded.current !== ck) return; // 期间又切了节点，这一轮作废
    const items = r.ok ? r.data.items || [] : [];
    if (!r.ok) setSymErr(r.error || "没有解析到可编辑源码");
    setSyms(items);
    if (!force) setDrafts({}); // 换节点：丢掉上一个节点的未保存编辑
    setActiveSym(items.length ? items[0].key : "");
    setSymLoading(false);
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

  // 「这条流程能不能配提示词」由后端说：判据是它有没有 prompt_parts 段落清单，
  // 前端不按流程名猜（猜一次就要在每个新流程上重猜一遍）。
  const loadPromptable = useCallback(() => {
    api
      .configFlows()
      .then((r) => {
        if (!r.ok) return;
        const m = {};
        for (const f of r.data.flows || []) if (f.configurable) m[f.key] = f.nodes || 0;
        setPromptable(m);
      })
      .catch(() => {});
  }, []);

  useEffect(() => {
    loadPromptable();
  }, [loadPromptable]);

  const flowInput = flows.find((f) => f.key === type)?.input || "file";

  // 运行台要把「这条流程有哪些预设变量」摆出来，才能让业务只改本次那一次的值。
  // 读失败就当没有变量：输入卡照常工作，不该因为参数接口挂了而跑不了流程。
  useEffect(() => {
    setPover({});
    setPvars([]);
    if (mode !== "run" || !type) return;
    let alive = true;
    api
      .configParams(type)
      .then((r) => {
        if (alive && r.ok) setPvars((r.data.params || []).filter((p) => p.kind === "prompt"));
      })
      .catch(() => {});
    return () => {
      alive = false;
    };
  }, [type, mode]);

  // 弹层用 ESC 关掉：里面正在编辑一行时键盘操作本来就多，鼠标要点到右上角才能退出太绕。
  useEffect(() => {
    if (!paramsOpen) return;
    const onKey = (e) => e.key === "Escape" && setParamsOpen(false);
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [paramsOpen]);

  const selectFlow = (t) => {
    setType(t);
    setSelected(null);
    setShowCode(false);
    setParamsOpen(false);
    // 大页签不跟着重置：在配置视图里换一条流程，配置视图就地换成那条的清单；
    // 新流程不可配时由上面的派生守卫落回流程图，不需要这里抢先退页签。
    setMsg("");
    setText("");
    setFile(null);
    refresh(t);
  };

  // 服务常驻时新增流程目录，靠后端重扫 flows/ 补登记，不用重启。
  // 只登记新流程：已有流程的实现一概不动（改代码走节点方法保存）。
  const rescan = async () => {
    setScanning(true);
    const r = await api
      .rescanFlows()
      .catch((e) => ({ ok: false, error: e.message }));
    setScanning(false);
    if (!r.ok) {
      setMsg(`重扫失败：${r.error || "接口没有响应"}`);
      return;
    }
    const d = r.data;
    setFlows(d.flows || []);
    loadPromptable();   // 新扫进来的流程能不能配提示词，也在这次回答里
    const failed = Object.entries(d.failed || {});
    const line = d.added?.length
      ? `已登记新流程：${d.added.join("、")}（当前共 ${d.total} 个）`
      : `没有新流程，当前 ${d.total} 个`;
    setMsg(failed.length ? `${line}；没扫进来：${failed.map(([k, v]) => `${k} —— ${v}`).join("；")}` : line);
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

  // 图形实例 + 默认视图那一档：fitView 不许放大到 100% 以上（三四个节点的流程会
  // 被撑成满屏大卡片），也不许缩到 70% 以下（十几个节点的链路会糊成一片看不清）。
  // 装不下时靠滚轮平移 —— 滚轮设成平移而不是缩放，省掉「先放大、再拖」那两下。
  const rf = useRef(null);
  const FIT = { padding: 0.05, minZoom: 0.7, maxZoom: 1 };
  const fitAll = () => rf.current?.fitView(FIT);
  const fitActual = () => rf.current?.fitView({ ...FIT, minZoom: 1 });
  // 换一条流程就是换一张图：不重新取景的话，上一张图留下的缩放会带过来，看着就
  // 是「又变小了，得放大」。等节点真正排完（下一帧 + 一点余量）再取一次景。
  useEffect(() => {
    const t = setTimeout(() => rf.current?.fitView(FIT), 80);
    return () => clearTimeout(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [dag]);
  // 编排台顶上那排步骤按钮：并行组和汇合点没有独立实现，点了也只能看提示，不列。
  const graphSteps = useMemo(
    () =>
      (dag.nodes || []).filter(
        (n) => n.kind !== "parallel" && n.kind !== "join"
      ),
    [dag]
  );
  const pickStep = (n) => {
    setSelected(n.label);
    setShowCode(false);
    const hit = rfNodes.find((x) => x.id === n.id);
    const inst = rf.current;
    if (hit && inst?.setCenter) {
      inst.setCenter(hit.position.x + NODE_W / 2, hit.position.y + NODE_H / 2, {
        zoom: Math.max(inst.getZoom?.() || 1, 0.9),
        duration: 300,
      });
    }
  };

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

  const overrideParams = () => {
    const o = {};
    Object.entries(pover).forEach(([k, v]) => {
      if (v !== "") o[k] = v;
    });
    return o;
  };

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
      startStream(fid, { text, params: overrideParams() });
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
    startStream(fid, { file_id: fileId, params: overrideParams() });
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

  // 编排模式：选中步骤节点就把「这个节点相关的方法」全部列出来，逐个编辑逐个保存
  useEffect(() => {
    if (mode !== "edit") return;
    if (!selected || selCode == null) {
      symLoaded.current = "";
      setSyms([]);
      setSymErr("");
      return;
    }
    loadSymbols(type, selected);
  }, [mode, type, selected, selCode, loadSymbols]);

  const activeItem = useMemo(
    () => syms.find((s) => s.key === activeSym) || syms[0] || null,
    [syms, activeSym]
  );
  const symGroups = useMemo(() => {
    const m = new Map();
    syms.forEach((it) => {
      if (!m.has(it.file)) m.set(it.file, []);
      m.get(it.file).push(it);
    });
    return [...m.entries()];
  }, [syms]);

  const symValue = (it) =>
    it ? (drafts[it.key] !== undefined ? drafts[it.key] : it.code) : "";
  const symDirty = (it) =>
    !!it && drafts[it.key] !== undefined && drafts[it.key] !== it.code;

  const onSaveSymbol = async (it) => {
    if (!it) return;
    setSaving(true);
    try {
      const res = await api.saveCode({
        type,
        step: selected,
        file: it.file,
        symbol: it.name,
        lineno: it.lineno,
        end: it.end,
        code: symValue(it),
      });
      if (res && res.ok) {
        // 接口层等不可编辑目录也 import 了它时，那边绑的还是旧函数，只有重启换得掉
        const tail = (res.data.restart_needed || []).length
          ? "；接口层也用到它，重启后才全量生效"
          : "";
        setMsg(`已保存 ${it.name}（${it.file} 第 ${it.lineno}-${it.end} 行）${tail}`);
        setDrafts((d) => {
          const n = { ...d };
          delete n[it.key];
          return n;
        });
        await refresh(type);
        await loadSymbols(type, selected, true);
        setActiveSym(`${res.data.module}::${it.name}`);
      } else {
        setMsg("保存失败: " + ((res && res.error) || "未知错误"));
      }
    } catch (e) {
      setMsg("保存失败: " + e.message);
    } finally {
      setSaving(false);
    }
  };

  // 大页签真正落在哪个：流程没声明段落清单时「提示词」点不开，页签条里也不会出现它，
  // 这时就算状态停在 prompt（比如清单刚好加载完之前），主区也回流程图，不留一屏空。
  const tab = mainTab === "prompt" && promptable[type] == null ? "flow" : mainTab;

  return (
    <div style={{ display: "flex", height: "100%", overflow: "hidden" }}>
      {/* 列1：树型（仅流程名称） */}
      <div
        style={{
          width: 200,
          borderRight: "1px solid #e5e7eb",
          padding: 12,
          background: "#fff",
          overflow: "auto",
          order: 1,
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
            {type === f.key && mode === "edit" && (
              /* 「参数」管的也是「一条流程」，不跟着选中节点走，所以挂在卡片上，
                 点开是一整屏：右侧那列只有 430px，装不下三类参数。
                 提示词不再放这张卡片：它升成了图上方的大页签，和「流程」对着切。 */
              <div style={{ display: "flex", gap: 6, marginTop: 6 }}>
                <button
                  onClick={(e) => {
                    e.stopPropagation();
                    setMsg("");  // 标题栏那行回话只该是这一层里的操作产生的
                    setParamsOpen(true);
                  }}
                  style={cardBtn(paramsOpen)}
                >
                  参数
                </button>
              </div>
            )}
          </div>
        ))}
        <div style={{ marginTop: 12, borderTop: "1px solid #e5e7eb", paddingTop: 10 }}>
          <button
            onClick={rescan}
            disabled={scanning}
            style={{
              padding: "4px 10px",
              border: "1px solid #0969da",
              borderRadius: 6,
              background: "#fff",
              color: "#0969da",
              cursor: scanning ? "default" : "pointer",
              fontSize: 12,
            }}
          >
            {scanning ? "扫描中…" : "重扫流程目录"}
          </button>
          <div style={{ fontSize: 11, color: "#8b949e", marginTop: 6, lineHeight: 1.6 }}>
            新增的流程目录点这个就能挂进来，不用重启服务；已有流程的实现不会被这次扫描换掉。
          </div>
        </div>
      </div>

      {/* 列2（运行台）：输入参数 + 运行过程 + 最终结果 */}
      {mode === "edit" && tab === "flow" ? (
        /* 编排台的节点相关方法面板挪到最右：中间那列是流程图，改代码时一边看图
           一边看源码，图占的位置越大越好读。大页签切到「提示词」时整块让开 ——
           那一屏管的是整条流程，右栏这 430px 只会把它挤窄。 */
        <div
          style={{
            width: 430,
            borderLeft: "1px solid #e5e7eb",
            padding: 12,
            background: "#0d1117",
            color: "#e6edf3",
            display: "flex",
            flexDirection: "column",
            gap: 8,
            overflow: "hidden",
            order: 3,
          }}
        >
          <div style={{ display: "flex", gap: 6, alignItems: "center" }}>
            {[
              ["code", "节点方法"],
              ["prompt", "提示词"],
            ].map(([k, label]) => (
              <button
                key={k}
                onClick={() => setPanelTab(k)}
                style={{
                  padding: "3px 10px",
                  border: `1px solid ${panelTab === k ? "#1f6feb" : "#30363d"}`,
                  borderRadius: 6,
                  background: panelTab === k ? "rgba(31,111,235,.16)" : "transparent",
                  color: panelTab === k ? "#e6edf3" : "#8b949e",
                  cursor: "pointer",
                  fontSize: 12,
                }}
              >
                {label}
              </button>
            ))}
            <h3 style={{ margin: 0, fontSize: 14 }}>
              {panelTab === "code" ? "节点相关方法" : "提示词分段"}
            </h3>
          </div>
          {panelTab === "code" && (
            <div style={{ fontSize: 12, color: "#8b949e", lineHeight: 1.7 }}>
              点左侧节点（图上或图上方那排节点名都行），这里列出它用到的全部源码：步骤本体、同文件的 helper/常量、
              <code>common/</code> 里的业务函数、以及流程装配。每一项单独编辑、单独保存，
              保存即写回它所在的文件并热重载，下一次运行生效；有任务在跑时不允许改实现。
            </div>
          )}
          {panelTab === "prompt" && (
            <div style={{ fontSize: 12, color: "#8b949e", lineHeight: 1.7 }}>
              这两个页签改的都是<b>选中那个节点</b>的东西。想先看整条流程每一步读到什么文字，
              走图上方的大页签「提示词」；正文里花括号的值在那一屏里就能改，
              「参数」页是同一行数据的另一个入口。
            </div>
          )}

          {panelTab === "prompt" ? (
            selected ? (
              <PromptPanel type={type} node={selected} onMsg={setMsg} />
            ) : (
              <div style={{ fontSize: 13, color: "#8b949e", marginTop: 8 }}>
                还没有选中节点：点一个 <b>extract_…</b> / <b>summary_…</b> 步骤节点，
                就能改它那段提示词和它涉及维度的值域、条数上限。
              </div>
            )
          ) : (
          <>
          {selected && selCode != null ? (
            <>
              <div style={{ fontSize: 12, color: "#8b949e" }}>
                <b style={{ color: "#e6edf3" }}>{selected}</b> · {type}
                {symLoading
                  ? " · 解析中…"
                  : ` · 共 ${syms.length} 项 / ${symGroups.length} 个文件`}
                {Object.keys(drafts).length > 0 && (
                  <span style={{ color: "#d29922" }}>
                    {" "}
                    · {Object.keys(drafts).length} 项未保存
                  </span>
                )}
              </div>

              {!symLoading && syms.length === 0 && (
                <div style={{ fontSize: 13, color: "#ff7b72" }}>
                  {symErr || "这个节点没解析出可编辑源码。"}
                </div>
              )}

              {/* 清单区：可能十几项，给个独立滚动条，别把编辑器挤没 */}
              <div style={{ overflowY: "auto", maxHeight: "34%", flex: "0 0 auto" }}>
              {symGroups.map(([file, list]) => (
                <div key={file}>
                  <div style={{ fontSize: 11, color: "#8b949e", margin: "4px 0" }}>
                    {file}
                    {(list[0].shared_with || []).length > 1 && (
                      <span style={{ color: "#d29922" }}>
                        {" · "}
                        {list[0].shared_with.join(" / ")} 共用
                      </span>
                    )}
                  </div>
                  {list.map((it) => (
                    <div
                      key={it.key}
                      onClick={() => setActiveSym(it.key)}
                      style={{
                        display: "flex",
                        alignItems: "center",
                        gap: 6,
                        padding: "4px 6px",
                        borderRadius: 6,
                        cursor: "pointer",
                        background:
                          activeItem?.key === it.key ? "rgba(31,111,235,.16)" : "transparent",
                        borderLeft: `2px solid ${
                          activeItem?.key === it.key ? ROLE_TINT[it.role] : "#30363d"
                        }`,
                        fontSize: 12,
                      }}
                    >
                      <span
                        style={{ color: ROLE_TINT[it.role], fontSize: 11, flex: "0 0 auto" }}
                      >
                        {ROLE_LABEL[it.role] || it.role}
                      </span>
                      <span style={{ fontFamily: "Consolas, 'Courier New', monospace" }}>
                        {it.name}
                      </span>
                      <span
                        style={{ color: "#8b949e", marginLeft: "auto", flex: "0 0 auto" }}
                      >
                        {symDirty(it) ? (
                          <span style={{ color: "#d29922" }}>已修改</span>
                        ) : (
                          `第 ${it.lineno} 行`
                        )}
                      </span>
                    </div>
                  ))}
                </div>
              ))}
              </div>

              {activeItem && (
                <>
                  <div
                    style={{
                      display: "flex",
                      gap: 8,
                      alignItems: "center",
                      flexWrap: "wrap",
                      marginTop: 4,
                    }}
                  >
                    <button
                      onClick={() => onSaveSymbol(activeItem)}
                      disabled={saving || !symDirty(activeItem)}
                      style={{
                        padding: "5px 12px",
                        border: 0,
                        borderRadius: 6,
                        background: symDirty(activeItem) ? "#1f6feb" : "#30363d",
                        color: "#fff",
                        cursor: saving || !symDirty(activeItem) ? "not-allowed" : "pointer",
                        fontSize: 13,
                      }}
                    >
                      {saving ? "保存中…" : "💾 保存并热重载"}
                    </button>
                    <button
                      onClick={() =>
                        setDrafts((d) => {
                          const n = { ...d };
                          delete n[activeItem.key];
                          return n;
                        })
                      }
                      disabled={!symDirty(activeItem)}
                      style={{
                        padding: "5px 12px",
                        border: "1px solid #30363d",
                        borderRadius: 6,
                        background: "transparent",
                        color: "#e6edf3",
                        cursor: symDirty(activeItem) ? "pointer" : "not-allowed",
                        fontSize: 13,
                      }}
                    >
                      重置
                    </button>
                    <span style={{ fontSize: 11, color: "#8b949e" }}>
                      {activeItem.file} 第 {activeItem.lineno}-{activeItem.end} 行
                      {activeItem.via?.length ? ` ← 被 ${activeItem.via.join("、")} 引用` : ""}
                    </span>
                  </div>
                  <textarea
                    value={symValue(activeItem)}
                    onChange={(e) =>
                      setDrafts((d) => ({ ...d, [activeItem.key]: e.target.value }))
                    }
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
                </>
              )}
            </>
          ) : (
            <div style={{ fontSize: 13, color: "#8b949e", marginTop: 8 }}>
              {selected
                ? "该节点没有独立步骤实现（并行组/汇合节点），换一个试试。"
                : "还没有选中节点：点图形节点，或点流程图上方那排节点名。"}
            </div>
          )}
          </>
          )}
          {msg && (
            <div
              style={{
                fontSize: 12,
                color: msg.startsWith("保存失败") ? "#ff7b72" : "#7ee787",
              }}
            >
              {msg}
            </div>
          )}
        </div>
      ) : (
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
          order: 2,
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
          {pvars.length > 0 && (
            <div
              style={{
                marginTop: 10,
                padding: 8,
                border: "1px solid #e5e7eb",
                borderRadius: 6,
                background: "#f6f8fa",
              }}
            >
              <div style={{ fontSize: 12, fontWeight: 600 }}>本次覆盖的预设变量</div>
              <div style={{ fontSize: 11, color: "#57606a", marginTop: 3, lineHeight: 1.7 }}>
                空着就用这条流程配好的预设值（输入框里写着当前预设）；填了只影响这一次运行，不会写回预设。
              </div>
              {pvars.map((v) => (
                <div key={v.name} style={{ display: "flex", gap: 6, alignItems: "center", marginTop: 6 }}>
                  <span style={{ fontSize: 12, width: 92, color: "#57606a" }}>
                    {"{" + v.name + "}"}
                    {v.label ? ` · ${v.label}` : ""}
                  </span>
                  <input
                    value={pover[v.name] ?? ""}
                    placeholder={`本次用别的值（预设：${v.value || "空"}）`}
                    onChange={(e) => setPover({ ...pover, [v.name]: e.target.value })}
                    style={{
                      flex: 1,
                      fontSize: 12,
                      padding: "4px 6px",
                      border: "1px solid #ccc",
                      borderRadius: 5,
                      boxSizing: "border-box",
                    }}
                  />
                </div>
              ))}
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
      )}

      {/* 列2（编排台）/列3（运行台）：图形流程。编排台里这列挪到中间，右边整块让给
          节点相关方法 —— 改代码时看的是「这个节点用到哪些源码」，流程详细那栏在编排台
          没有用处（它报的是运行状态、耗时、结果，那些是运行台的事）。 */}
      <div
        style={{
          flex: 1,
          minWidth: 0,
          order: mode === "edit" ? 2 : 3,
          display: "flex",
          flexDirection: "column",
        }}
      >
        {mode === "edit" && (
          <div
            style={{
              display: "flex",
              flexDirection: "column",
              gap: 2,
              borderBottom: "1px solid #e5e7eb",
              background: "#fff",
              flex: "0 0 auto",
            }}
          >
            {/* 大页签占一行、节点行另起一行：页签管「这一屏看什么」，节点行管「看流程时
                挑哪个节点」，两件事不挤一行 —— 标签提取 19 个节点名，挤在同一行页签就被
                挤到看不见了。没声明段落清单的流程只有流程一个页签，页签条不空着也不假装能点。 */}
            {promptable[type] != null && (
              <div style={{ display: "flex", alignItems: "center", gap: 8, padding: "6px 8px" }}>
                <div style={{ display: "flex", gap: 4, flex: "0 0 auto" }}>
                  {[
                    ["flow", "流程"],
                    ["prompt", `提示词 · ${promptable[type]} 项`],
                  ].map(([k, label]) => (
                    <button
                      key={k}
                      onClick={() => setMainTab(k)}
                      style={{
                        padding: "6px 16px",
                        fontSize: 13,
                        fontWeight: 600,
                        whiteSpace: "nowrap",
                        cursor: "pointer",
                        borderRadius: 6,
                        border: `1px solid ${tab === k ? "#0969da" : "#d0d7de"}`,
                        background: tab === k ? "#eef4ff" : "#fff",
                        color: tab === k ? "#0969da" : "#57606a",
                      }}
                    >
                      {label}
                    </button>
                  ))}
                </div>
                {tab === "prompt" && (
                  <span style={{ fontSize: 12, color: "#57606a", flex: "1 1 auto" }}>
                    看配置：这条流程每一步读到什么文字、现在是谁说了算；改完落库，下一次运行就按这一版拼。
                  </span>
                )}
              </div>
            )}
            {tab === "flow" && (
              <div style={{ display: "flex", alignItems: "center", gap: 8, padding: "6px 8px" }}>
            {/* 节点名那一排自己横向滚动：标签提取有 19 个可编辑节点，一排放不下；
                右边的取景按钮不参与滚动，什么时候都点得到。 */}
            <div
              style={{
                display: "flex",
                alignItems: "center",
                gap: 6,
                flex: "1 1 auto",
                minWidth: 0,
                overflowX: "auto",
              }}
            >
            <span style={{ fontSize: 11, color: "#8b949e", flex: "0 0 auto" }}>
              选节点
            </span>
            {graphSteps.map((n) => (
              <button
                key={n.id}
                title={n.desc || ""}
                onClick={() => pickStep(n)}
                style={{
                  padding: "3px 9px",
                  borderRadius: 999,
                  fontSize: 12,
                  whiteSpace: "nowrap",
                  cursor: "pointer",
                  flex: "0 0 auto",
                  fontFamily: "Consolas, 'Courier New', monospace",
                  border:
                    selected === n.label
                      ? "1px solid #1f6feb"
                      : "1px solid #d0d7de",
                  background: selected === n.label ? "#eef4ff" : "#fff",
                  color: selected === n.label ? "#0969da" : "#57606a",
                }}
              >
                {n.label}
              </button>
            ))}
            </div>
            <span
              style={{
                display: "flex",
                gap: 6,
                flex: "0 0 auto",
              }}
            >
              <button
                onClick={fitAll}
                title="整条链路缩到一屏里（不低于 70%，再小就看不清了）"
                style={{
                  padding: "3px 9px",
                  border: "1px solid #d0d7de",
                  borderRadius: 6,
                  background: "#fff",
                  color: "#57606a",
                  cursor: "pointer",
                  fontSize: 12,
                  whiteSpace: "nowrap",
                }}
              >
                适应窗口
              </button>
              <button
                onClick={fitActual}
                title="按 1:1 显示，装不下的部分滚轮往下走"
                style={{
                  padding: "3px 9px",
                  border: "1px solid #d0d7de",
                  borderRadius: 6,
                  background: "#fff",
                  color: "#57606a",
                  cursor: "pointer",
                  fontSize: 12,
                  whiteSpace: "nowrap",
                }}
              >
                原始大小
              </button>
            </span>
              </div>
            )}
          </div>
        )}
        <div style={{ flex: 1, minHeight: 0, position: "relative" }}>
          {mode === "edit" && tab === "prompt" ? (
            /* 提示词那屏占满中间整列：左边流程清单还在，换一条流程继续配；
               右栏节点面板是「选中节点」的东西，这一屏整个让开（见下面的右栏条件）。 */
            <PromptOverview
              type={type}
              flowName={flows.find((f) => f.key === type)?.name || type}
              msg={msg}
              onMsg={setMsg}
              onClose={() => setMainTab("flow")}
            />
          ) : (
          <ReactFlow
            nodes={rfNodes}
            edges={rfEdges}
            nodeTypes={nodeTypes}
            fitView
            fitViewOptions={FIT}
            onInit={(inst) => (rf.current = inst)}
            minZoom={0.2}
            maxZoom={2.5}
            zoomOnScroll={false}
            panOnScroll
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
          )}
        </div>
      </div>

      {/* 列4：流程详细 —— 只在运行台出现。状态、耗时、错误、全部步骤都是「跑过之后」
          的信息，编排台要的是「这个节点的源码/提示词怎么改」，那一栏的位置让给它了。 */}
      {mode === "run" && (
      <div
        style={{
          width: 320,
          borderLeft: "1px solid #e5e7eb",
          padding: 12,
          background: "#fff",
          overflow: "auto",
          order: 4,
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
      )}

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

      {/* 流程预设参数：整条流程共用，点卡片上的「参数」开这个层。
          用弹层而不是右侧那列，是因为它跟选中节点无关、且三类参数各有各的说明和编辑框，
          430px 的列里一行只能竖着排；这里给到近满屏宽，三栏并排。 */}
      {paramsOpen && (
        <div
          onClick={() => setParamsOpen(false)}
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
              width: "min(1120px, 96vw)",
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
              <b style={{ fontSize: 15 }}>流程预设参数</b>
              <span style={{ fontSize: 12, color: "#8b949e" }}>
                {flows.find((f) => f.key === type)?.name || type} · <code>{type}</code>
              </span>
              {/* 这层盖在页面最上面，底部那条状态栏看不见，所以「已删除参数 X」这类回话
                  必须就地显示，否则点完没反应像是没生效。 */}
              {msg && (
                <span style={{ fontSize: 12, color: "#7ee787", maxWidth: 420 }}>{msg}</span>
              )}
              <button
                onClick={() => setParamsOpen(false)}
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
                关闭（ESC）
              </button>
            </div>
            <div style={{ padding: "10px 16px 0", fontSize: 12, color: "#8b949e", lineHeight: 1.7 }}>
              整条流程共用，不分节点：正文里写 <code>{"{品牌名}"}</code>，值在这里配一次；
              单次任务还能在提交时传 <code>params</code> 盖掉预设值。改的是数据，落一行下一批任务就按新值拼
              prompt，回滚就是删那一行。改提示词那一屏里也能直接改这些值 ——
              两处读的是同一行，不会各存一份。
            </div>
            <div style={{ overflowY: "auto", padding: "0 16px 16px" }}>
              <ParamsPanel type={type} onMsg={setMsg} />
            </div>
          </div>
        </div>
      )}

    </div>
  );
}
