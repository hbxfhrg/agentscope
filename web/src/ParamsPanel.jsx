import { useEffect, useMemo, useState } from "react";
import * as api from "./api.js";

// 流程预设参数：点编排台左侧流程卡片上的「参数」打开的弹层里的内容。
//
// 它和隔壁「提示词」页签改的是同一类东西（数据，不是代码），但对象不同：提示词页签
// 改正文，这里改正文里那几个花括号的值。三类参数（提示词变量 / 入参默认值 / 运行参数
// 别名）语义差别很大，所以分成三组各说各话，而不是排成一张大表格让人猜。
//
// 名字、能不能删、别名指得对不对，判断全在后端（那份规则要and渲染、校验器共用）。
// 这里只负责把接口现算的三句状况说出来：正文引用了没定义的变量、定义了没人用、
// 别名现在读到哪一层的值。

const box = { border: "1px solid #30363d", borderRadius: 6, padding: 8, margin: "6px 0" };
const small = { fontSize: 11, color: "#8b949e", lineHeight: 1.7 };
const input = {
  width: "100%",
  boxSizing: "border-box",
  padding: "5px 7px",
  border: "1px solid #30363d",
  borderRadius: 6,
  background: "#161b22",
  color: "#e6edf3",
  fontSize: 12,
};
const btn = (primary, disabled) => ({
  padding: "4px 10px",
  border: primary ? "0" : "1px solid #30363d",
  borderRadius: 6,
  background: primary ? (disabled ? "#30363d" : "#1f6feb") : "transparent",
  color: "#e6edf3",
  cursor: disabled ? "not-allowed" : "pointer",
  fontSize: 12,
});

// 别名回的是回落链的层标签原值，中文说法和「提示词」页签那套一致；后端不再抄一份对照表。
const SOURCE_LABEL = {
  node: "本节点",
  flow: "公共段",
  settings: "设置中心",
  global: "设置中心 · 默认大模型",
  env: ".env",
  default: "代码兜底",
};

const KIND_TIP = {
  prompt:
    "正文里写 {变量名}，跑的时候按这里的值填。改了下一批任务的 prompt 指纹就变了 —— 事后的结果能对上「当时用的是哪个值」。单次任务还能在提交时传 params 覆盖这一行的预设值。",
  input:
    "提交任务时没带这个字段，就用这里的预设值；带了就以传的为准。只有流程真读得到的字段才列在下面。",
  alias:
    "把「现在生效的运行参数」摆到同一屏上看。值是现取的，本表不留副本 —— 抄一份进来就是第二份事实，两处迟早各说各话。",
};

function Row({ row, meta, onSaved, onMsg, busy, setBusy }) {
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState(row);
  const [err, setErr] = useState("");
  const isAlias = row.kind === "alias";

  const save = async () => {
    setErr("");
    setBusy(true);
    try {
      const r = await api.saveParam({
        type: meta.type,
        name: draft.name,
        kind: draft.kind,
        value: draft.value || "",
        label: draft.label || "",
        note: draft.note || "",
        binds_to: draft.binds_to || "",
      });
      if (!r.ok) {
        setErr(r.error || "没存进去");
        return;
      }
      setEditing(false);
      await onSaved();
    } finally {
      setBusy(false);
    }
  };

  const remove = async () => {
    setBusy(true);
    try {
      const r = await api.deleteParam(meta.type, row.name);
      if (!r.ok) {
        setErr(r.error || "没删掉");
        return;
      }
      onMsg(`已删除参数「${row.name}」`);
      await onSaved();
    } finally {
      setBusy(false);
    }
  };

  const label = (text, child) => (
    <div style={{ marginTop: 6 }}>
      <div style={{ ...small, marginBottom: 3 }}>{text}</div>
      {child}
    </div>
  );

  return (
    <div style={box}>
      {editing ? (
        <>
          {label("名字（正文里就写 {" + (draft.name || "变量名") + "}）",
            // 名字是主键的一半：改名等于换一行，旧行的引用还会指着老名字。要改名就删了重建。
            <input style={input} value={draft.name} readOnly />)}
          {label("中文名（页面上给业务看的说法）",
            <input style={input} value={draft.label || ""}
              onChange={(e) => setDraft({ ...draft, label: e.target.value })} />)}
          {isAlias ? (
            label("指向哪里（值现取，这里不存）",
              <select style={input} value={draft.binds_to || ""}
                onChange={(e) => setDraft({ ...draft, binds_to: e.target.value })}>
                <option value="">— 选一个 —</option>
                {(meta.alias_targets || []).map((t) => (
                  <option key={t.binds_to} value={t.binds_to}>{t.label}</option>
                ))}
              </select>)
          ) : (
            label(
              row.kind === "input" ? "默认值（提交时不带这个字段就用它）" : "预设值",
              <textarea style={{ ...input, minHeight: 62, resize: "vertical" }}
                value={draft.value || ""} maxLength={meta.max_value_chars}
                onChange={(e) => setDraft({ ...draft, value: e.target.value })} />
            )
          )}
          {label("备注（为什么是这个值，给下一个人看）",
            <input style={input} value={draft.note || ""}
              onChange={(e) => setDraft({ ...draft, note: e.target.value })} />)}
          {err && <div style={{ fontSize: 12, color: "#ff7b72", marginTop: 6 }}>{err}</div>}
          <div style={{ display: "flex", gap: 6, marginTop: 8 }}>
            <button style={btn(true, busy)} disabled={busy} onClick={save}>保存</button>
            <button style={btn(false)} onClick={() => { setEditing(false); setDraft(row); setErr(""); }}>
              取消
            </button>
          </div>
        </>
      ) : (
        <>
          <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
            <b style={{ fontSize: 13 }}>{row.name}</b>
            {row.label && <span style={{ fontSize: 12, color: "#8b949e" }}>{row.label}</span>}
            {row.kind === "prompt" && (
              <span style={{ ...small, marginLeft: "auto" }}>
                被 {row.refs} 处正文引用
              </span>
            )}
            {isAlias && (
              <span style={{ ...small, marginLeft: "auto" }}>只读</span>
            )}
          </div>
          {isAlias ? (
            <div style={{ fontSize: 12, marginTop: 4, lineHeight: 1.7 }}>
              <span style={{ color: "#8b949e" }}>
                {(meta.alias_targets || []).find((t) => t.binds_to === row.binds_to)?.label ||
                  row.binds_to}
              </span>
              <span> · 现在 = </span>
              <b style={{ color: row.resolved?.error ? "#ff7b72" : "#7ee787" }}>
                {row.resolved?.error || row.resolved?.value || "（空）"}
              </b>
              {row.resolved?.source && (
                <span style={{ color: "#8b949e" }}>
                  {" "}（{SOURCE_LABEL[row.resolved.source] || row.resolved.source}）
                </span>
              )}
            </div>
          ) : (
            <div style={{ fontSize: 12, marginTop: 4, whiteSpace: "pre-wrap", wordBreak: "break-all" }}>
              {row.value ? row.value : <span style={{ color: "#8b949e" }}>（还没填值）</span>}
            </div>
          )}
          {row.note && <div style={{ ...small, marginTop: 4 }}>备注：{row.note}</div>}
          {row.kind === "prompt" && row.refs === 0 && (
            <div style={{ ...small, color: "#d29922", marginTop: 4 }}>
              还没有一段正文用到它：填了也不影响模型收到的内容。
            </div>
          )}
          <div style={{ display: "flex", gap: 6, marginTop: 6 }}>
            <button style={btn(false)} onClick={() => { setDraft(row); setEditing(true); setErr(""); }}>
              编辑
            </button>
            <button style={btn(false)} disabled={busy} onClick={remove}>删除</button>
            {err && <span style={{ fontSize: 12, color: "#ff7b72", alignSelf: "center" }}>{err}</span>}
          </div>
        </>
      )}
    </div>
  );
}

export default function ParamsPanel({ type, onMsg }) {
  const [meta, setMeta] = useState(null);
  const [loadErr, setLoadErr] = useState("");
  const [addErr, setAddErr] = useState("");
  const [busy, setBusy] = useState(false);
  const [adding, setAdding] = useState(null); // 新增那行的草稿

  const load = () =>
    api.configParams(type).then((r) => {
      if (!r.ok) {
        setLoadErr(r.error || "读不到参数");
        return;
      }
      setLoadErr("");
      setMeta(r.data);
    });

  useEffect(() => {
    setMeta(null);
    setAdding(null);
    setAddErr("");
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [type]);

  const groups = useMemo(() => {
    const g = {};
    (meta?.params || []).forEach((r) => {
      (g[r.kind] = g[r.kind] || []).push(r);
    });
    return g;
  }, [meta]);

  if (loadErr) return <div style={{ fontSize: 13, color: "#ff7b72" }}>{loadErr}</div>;
  if (!meta) return <div style={{ fontSize: 13, color: "#8b949e" }}>参数读取中…</div>;

  const startAdd = (kind) =>
    setAdding({ kind, name: "", label: "", value: "", note: "", binds_to: "" });

  const saveNew = async () => {
    setBusy(true);
    try {
      const r = await api.saveParam({ type, ...adding });
      if (!r.ok) {
        setAddErr(r.error || "没存进去");
        return;
      }
      setAdding(null);
      setAddErr("");
      await load();
    } finally {
      setBusy(false);
    }
  };

  const section = (kind, title, tip) => {
    const rows = groups[kind] || [];
    return (
      <div style={{ marginTop: 14, minWidth: 0 }}>
        <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
          <b style={{ fontSize: 13 }}>{title}</b>
          <span style={small}>{rows.length} 个</span>
          <button style={{ ...btn(false), marginLeft: "auto" }} onClick={() => startAdd(kind)}>
            加一个
          </button>
        </div>
        <div style={{ ...small, marginTop: 3 }}>{tip}</div>
        {/* 新增那行跟在它属于的分组里：三类参数的规则差别很大，表单出现在页面顶上、
            却要人回头找「我刚点的是哪一类」，比多滚两屏更糟。 */}
        {adding?.kind === kind && addForm}
        {rows.length === 0 && adding?.kind !== kind && (
          <div style={{ ...small, marginTop: 6 }}>还没有配过。点右上「加一个」建第一行。</div>
        )}
        {rows.map((r) => (
          <Row key={r.name} row={r} meta={meta} busy={busy} setBusy={setBusy}
            onSaved={load} onMsg={onMsg} />
        ))}
      </div>
    );
  };

  const addForm = !adding ? null : (
    <div style={{ ...box, borderColor: "#1f6feb" }}>
      <div style={{ display: "flex", gap: 6, alignItems: "center" }}>
        <b style={{ fontSize: 12 }}>
          新增 · {(meta.kinds.find((k) => k.key === adding.kind) || {}).label || adding.kind}
        </b>
        {meta.kinds.length > 1 && (
          <select
            style={{ ...input, width: "auto" }}
            value={adding.kind}
            onChange={(e) => setAdding({ ...adding, kind: e.target.value, binds_to: "" })}
          >
            {meta.kinds.map((k) => (
              <option key={k.key} value={k.key}>{k.label}</option>
            ))}
          </select>
        )}
      </div>
      <div style={{ marginTop: 6 }}>
        <input
          style={input}
          placeholder={`名字（${adding.kind === "alias" ? "页面上的叫法" : "正文里写的变量名 / 入参字段名"}）`}
          value={adding.name}
          maxLength={meta.max_name_chars}
          onChange={(e) => setAdding({ ...adding, name: e.target.value })}
        />
      </div>
      {adding.kind === "alias" ? (
        <select
          style={{ ...input, marginTop: 6 }}
          value={adding.binds_to}
          onChange={(e) => setAdding({ ...adding, binds_to: e.target.value })}
        >
          <option value="">— 指向哪里 —</option>
          {meta.alias_targets.map((t) => (
            <option key={t.binds_to} value={t.binds_to}>{t.label}</option>
          ))}
        </select>
      ) : (
        <div style={{ ...small, marginTop: 6 }}>
          {adding.kind === "input"
            ? `这条流程读得到的入参字段：${(meta.input_fields || []).join(" / ") || "（没解析出来）"}`
            : `名字随便起，中文也行（如 品牌名）；${meta.reserved.join(" / ")} 是程序自己要用占位符，占了存不进去。`}
        </div>
      )}
      {adding.kind !== "alias" && (
        <textarea
          style={{ ...input, minHeight: 54, marginTop: 6 }}
          placeholder={adding.kind === "input" ? "默认值" : "预设值（整段塞进 prompt，别贴长篇对话）"}
          value={adding.value}
          maxLength={meta.max_value_chars}
          onChange={(e) => setAdding({ ...adding, value: e.target.value })}
        />
      )}
      {addErr && (
        <div style={{ fontSize: 12, color: "#ff7b72", marginTop: 6 }}>{addErr}</div>
      )}
      <div style={{ display: "flex", gap: 6, marginTop: 8 }}>
        <button style={btn(true, busy || !adding.name || (adding.kind === "alias" && !adding.binds_to))}
          disabled={busy || !adding.name || (adding.kind === "alias" && !adding.binds_to)}
          onClick={saveNew}>
          建
        </button>
        <button style={btn(false)} onClick={() => { setAdding(null); setAddErr(""); }}>
          算了
        </button>
      </div>
    </div>
  );

  // 三栏自动排：弹层给到近满屏宽就是三栏并排，容器窄下来（320px 一栏）自动折成一栏，
  // 不用为两种宽度写两套布局。
  return (
    <div style={{ paddingBottom: 8 }}>
      <div style={{ ...small, marginTop: 4 }}>
        {meta.flow_name}：这一页改的只影响 <b>{type}</b> 这一条流程。
      </div>

      {meta.dangling?.length > 0 && (
        <div style={{ ...box, borderColor: "#9e6a03" }}>
          <b style={{ fontSize: 12, color: "#e3b341" }}>
            {meta.dangling.length} 处正文写了花括号，但这一页没有建这个变量
          </b>
          <div style={small}>
            填充是空操作：模型收到的就是字面的 {"{名字}"}，不是它的值。要么把变量建上，要么把那对花括号去掉。
          </div>
          {meta.dangling.slice(0, 6).map((w, i) => (
            <div key={i} style={{ fontSize: 12, marginTop: 3 }}>
              <code style={{ color: "#e3b341" }}>{"{" + w.name + "}"}</code>
              <span style={{ color: "#8b949e" }}> —— {w.node_label}·{w.part_label}</span>
            </div>
          ))}
          {meta.dangling.length > 6 && (
            <div style={small}>还有 {meta.dangling.length - 6} 处，改完上面这些会自己少下去。</div>
          )}
        </div>
      )}

      <div
        style={{
          display: "grid",
          gridTemplateColumns: "repeat(auto-fit, minmax(320px, 1fr))",
          gap: "0 14px",
          alignItems: "start",
        }}
      >
        {section("prompt", "提示词变量", KIND_TIP.prompt)}
        {section("input", "任务入参默认值", KIND_TIP.input)}
        {section("alias", "运行参数别名", KIND_TIP.alias)}
      </div>
    </div>
  );
}
