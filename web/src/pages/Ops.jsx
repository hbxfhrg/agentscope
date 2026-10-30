import { useCallback, useEffect, useRef, useState } from "react";
import * as api from "../api.js";
import { Badge, Btn, C, KB, Panel, STATUS_COLOR, STATUS_META, ago, inputStyle } from "../ui.jsx";

// 状态值要和 task_db 里的常量一致，否则筛出来永远是空的：
// 任务态没有 "cancelled"，回调态没有 "sent"/"delivering"（投递中仍是 pending，
// 投递成功才写 succeeded）。
const STATUSES = ["", "pending", "running", "awaiting", "succeeded", "failed",
                  "canceling", "canceled"];
const CB = {
  pending: "待投", succeeded: "已送达", failed: "投递失败", skipped: "无需回调",
};

function Card({ label, value, sub, color }) {
  return (
    <div
      style={{
        flex: "1 1 150px",
        background: C.panel,
        border: `1px solid ${C.line}`,
        borderRadius: 8,
        padding: "10px 12px",
      }}
    >
      <div style={{ fontSize: 12, color: C.mute }}>{label}</div>
      <div style={{ fontSize: 20, fontWeight: 600, color: color || C.text, marginTop: 2 }}>
        {value}
      </div>
      {sub && <div style={{ fontSize: 11, color: C.dim, marginTop: 2 }}>{sub}</div>}
    </div>
  );
}

function KV({ k, v, mono }) {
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

export default function OpsPage() {
  const [ov, setOv] = useState(null);
  // 流程下拉从 /api/flow/list 取：写死一份的话，新流程上线就筛不到它的任务
  const [types, setTypes] = useState([""]);
  const [filters, setFilters] = useState({ type: "", status: "", callback_status: "", keyword: "" });
  const [rows, setRows] = useState([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(0);
  const [sel, setSel] = useState(null);
  const [detail, setDetail] = useState(null);
  const [full, setFull] = useState({});
  const [auto, setAuto] = useState(true);
  const [note, setNote] = useState("");
  const [clean, setClean] = useState(null);
  const pageSize = 20;
  const timer = useRef(null);
  const lastSel = useRef(null);

  const loadOv = useCallback(async () => {
    const r = await api.adminOverview();
    if (r.ok) setOv(r.data);
  }, []);

  const loadRows = useCallback(async () => {
    const params = { limit: pageSize, offset: page * pageSize };
    Object.entries(filters).forEach(([k, v]) => {
      if (v) params[k] = v;
    });
    const r = await api.adminTasks(params);
    if (r.ok) {
      setRows(r.data.items || []);
      setTotal(r.data.total || 0);
    }
  }, [filters, page]);

  const loadDetail = useCallback(async (taskId) => {
    const r = await api.taskDetail(taskId);
    if (r.ok) {
      setDetail(r.data);
      // 自动刷新会反复重读同一条详情：已经把某步全文展开的，不该被这一轮收回去
      setFull((f) => (lastSel.current === taskId ? f : {}));
      lastSel.current = taskId;
    } else {
      setNote(r.error || "详情读取失败");
    }
  }, []);

  useEffect(() => {
    loadOv();
  }, [loadOv]);
  useEffect(() => {
    // 流程类型跟着后端注册表走：新流程上线不用回来改这份列表
    api.listFlows().
      then((f) => setTypes(["", ...(f || []).map((x) => x.key)])).
      catch(() => {});
  }, []);
  useEffect(() => {
    loadRows();
  }, [loadRows]);
  useEffect(() => {
    if (sel) loadDetail(sel);
  }, [sel, loadDetail]);

  // 自动刷新：只在列表页刷，详情打开时不抢它的节奏
  useEffect(() => {
    if (!auto) return undefined;
    timer.current = setInterval(() => {
      loadRows();
      loadOv();
      if (sel) loadDetail(sel);
    }, 5000);
    return () => clearInterval(timer.current);
  }, [auto, loadRows, loadOv, sel, loadDetail]);

  async function replay(taskId) {
    const r = await api.adminReplay(taskId);
    setNote(
      r.ok
        ? `${taskId.slice(0, 8)} 回调已重置为待投，投递器下一轮会再发一次`
        : `重投失败：${r.error}`,
    );
    loadOv();
    if (sel === taskId) loadDetail(taskId);
  }

  async function cleanup(dryRun) {
    const r = await api.adminCleanup(dryRun);
    if (!r.ok) {
      setNote(`清理失败：${r.error}`);
      return;
    }
    const d = r.data;
    setNote(
      d.dry_run
        ? `影响面：任务 ${d.tasks} 条 / 步骤 ${d.steps_rows} 行 / 事件 ${d.events_rows} 行，约释放 ${KB(d.freed_bytes_est)}（未删除）`
        : `已删除：任务 ${d.deleted.tasks} 条、步骤 ${d.deleted.steps} 行、事件 ${d.deleted.events} 行`,
    );
    loadOv();
    loadRows();
  }

  const counts = (ov && ov.task_counts) || {};
  const storage = (ov && ov.storage) || {};
  const retention = (ov && ov.retention) || {};

  return (
    <div style={{ padding: 16, overflow: "auto", height: "100%", background: C.bg }}>
      <div style={{ display: "flex", gap: 10, marginBottom: 12, flexWrap: "wrap" }}>
        {STATUSES.filter(Boolean).map((s) => (
          <Card key={s} label={STATUS_META[s]} value={counts[s] ?? 0} color={STATUS_COLOR[s]} />
        ))}
        <Card
          label="回调"
          value={`${(ov && ov.callbacks && ov.callbacks.failed) ?? "-"}`}
          sub={`失败 / 共 ${(ov && ov.callbacks && ov.callbacks.total) ?? "-"} 条`}
          color={(ov && ov.callbacks && ov.callbacks.failed) ? C.red : C.green}
        />
        <Card
          label="运行时"
          value={ov && ov.runtime ? `${ov.runtime.concurrency ?? "-"} worker` : "未启动"}
          sub={
            ov && ov.runtime
              ? `在跑 ${ov.runtime.running ?? 0} · 完成 ${ov.runtime.completed ?? 0}`
                + ` · 失败 ${ov.runtime.failed ?? 0} · store=${ov.runtime.store || "-"}`
              : "FLOW_RUNTIME=off"
          }
        />
        <Card
          label="回调投递"
          value={
            ov && ov.runtime
              ? `${ov.runtime.callbacks_delivered ?? 0} / ${ov.runtime.callbacks_failed ?? 0}`
              : "-"
          }
          sub="已送达 / 失败（本节点累计）"
        />
      </div>

      {note && (
        <div
          style={{
            marginBottom: 12,
            padding: "8px 12px",
            borderRadius: 6,
            fontSize: 13,
            background: "#eef4ff",
            border: `1px solid ${C.blue}40`,
            color: C.dim,
          }}
        >
          {note}
        </div>
      )}

      <Panel
        title="任务"
        right={
          <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
            <label style={{ fontSize: 12, color: C.mute }}>
              <input type="checkbox" checked={auto} onChange={(e) => setAuto(e.target.checked)} /> 5 秒自动刷新
            </label>
            <Btn onClick={() => { loadRows(); loadOv(); }}>刷新</Btn>
          </div>
        }
        style={{ marginBottom: 12 }}
      >
        <div style={{ display: "flex", gap: 8, marginBottom: 10, flexWrap: "wrap" }}>
          {["type", "status", "callback_status"].map((k) => (
            <select
              key={k}
              value={filters[k]}
              onChange={(e) => {
                setPage(0);
                setFilters((f) => ({ ...f, [k]: e.target.value }));
              }}
              style={{ ...inputStyle, width: 150 }}
            >
              <option value="">
                {k === "type" ? "全部流程" : k === "status" ? "全部状态" : "全部回调状态"}
              </option>
              {(k === "type" ? types : k === "status" ? STATUSES : Object.keys(CB)).
                filter(Boolean).
                map((v) => (
                  <option key={v} value={v}>
                    {k === "status" ? STATUS_META[v] : k === "callback_status" ? CB[v] : v}
                  </option>
                ))}
            </select>
          ))}
          <input
            placeholder="按 task_id / 业务键搜索"
            value={filters.keyword}
            onChange={(e) => {
              setPage(0);
              setFilters((f) => ({ ...f, keyword: e.target.value }));
            }}
            style={{ ...inputStyle, width: 240 }}
          />
          <span style={{ fontSize: 12, color: C.mute, alignSelf: "center" }}>
            共 {total} 条，第 {page + 1} / {Math.max(1, Math.ceil(total / pageSize))} 页
          </span>
          <Btn disabled={page === 0} onClick={() => setPage((p) => Math.max(0, p - 1))}>上一页</Btn>
          <Btn disabled={(page + 1) * pageSize >= total} onClick={() => setPage((p) => p + 1)}>下一页</Btn>
        </div>

        <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 12 }}>
          <thead>
            <tr style={{ textAlign: "left", color: C.dim }}>
              {["任务", "流程", "状态", "尝试", "回调", "耗时", "创建", ""].map((h) => (
                <th key={h} style={{ padding: "6px 4px", borderBottom: `1px solid ${C.line}` }}>{h}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <tr
                key={r.task_id}
                onClick={() => setSel(r.task_id)}
                style={{
                  cursor: "pointer",
                  background: sel === r.task_id ? "#eef4ff" : "transparent",
                  borderBottom: `1px solid ${C.line}`,
                }}
              >
                <td style={{ padding: "6px 4px" }}>
                  <div style={{ fontFamily: "Consolas, monospace" }}>{r.task_id.slice(0, 12)}</div>
                  <div style={{ color: C.mute }}>{r.biz_key || "-"}</div>
                </td>
                <td>{r.flow_type}</td>
                <td>
                  <Badge color={STATUS_COLOR[r.status]}>{STATUS_META[r.status] || r.status}</Badge>
                  {r.status === "awaiting" && r.suspend_step && (
                    <span style={{ color: C.mute, marginLeft: 4 }}>@{r.suspend_step}</span>
                  )}
                </td>
                <td>{r.attempt}/{r.max_attempts}</td>
                <td>
                  {r.callback_status ? (
                    <Badge color={r.callback_status === "failed" ? C.red : r.callback_status === "succeeded" ? C.green : C.mute}>
                      {CB[r.callback_status] || r.callback_status}
                    </Badge>
                  ) : (
                    "-"
                  )}
                </td>
                <td>{r.elapsed_ms != null ? `${r.elapsed_ms} ms` : "-"}</td>
                <td style={{ color: C.mute }}>{ago(r.created_at)}</td>
                <td>
                  {r.callback_url && r.callback_status !== "pending" && (
                    <Btn
                      onClick={(e) => {
                        e.stopPropagation();
                        replay(r.task_id);
                      }}
                    >
                      重投
                    </Btn>
                  )}
                </td>
              </tr>
            ))}
            {!rows.length && (
              <tr>
                <td colSpan={8} style={{ padding: 16, color: C.mute, textAlign: "center" }}>
                  没有符合条件的任务
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </Panel>

      <div style={{ display: "flex", gap: 12, alignItems: "flex-start" }}>
        <Panel title="任务详情" style={{ flex: "2 1 480px" }}>
          {!detail && <div style={{ fontSize: 12, color: C.mute }}>点上面任意一行选择任务。</div>}
          {detail && (
            <div>
              <div style={{ display: "flex", gap: 10, flexWrap: "wrap" }}>
                <div style={{ flex: "1 1 260px" }}>
                  <KV k="task_id" v={detail.task_id} mono />
                  <KV k="流程 / 业务键" v={`${detail.flow_type} · ${detail.biz_key || "-"}`} />
                  <KV k="状态" v={`${STATUS_META[detail.status] || detail.status}（第 ${detail.attempt} 次）`} />
                  <KV k="回调" v={`${CB[detail.callback_status] || detail.callback_status || "-"}${detail.callback_code ? ` · HTTP ${detail.callback_code}` : ""}`} />
                  <KV k="错误" v={detail.error ? String(detail.error).slice(0, 160) : "-"} />
                </div>
                <div style={{ flex: "1 1 220px" }}>
                  <KV k="创建 / 开始" v={`${ago(detail.created_at)} / ${ago(detail.started_at)}`} />
                  <KV k="结束" v={detail.finished_at ? ago(detail.finished_at) : "进行中"} />
                  <KV k="耗时" v={detail.elapsed_ms != null ? `${detail.elapsed_ms} ms` : "-"} />
                  <KV k="输入" v={JSON.stringify(detail.input).slice(0, 120)} mono />
                </div>
              </div>

              <div style={{ marginTop: 10, fontWeight: 600, fontSize: 13 }}>步骤输出（预览）</div>
              <div style={{ marginTop: 6, display: "flex", flexDirection: "column", gap: 6 }}>
                {Object.entries(detail.result || {}).map(([name, val]) => {
                  if (name.endsWith("__truncated")) return null;
                  const ref = val && typeof val === "object" && val.__ref;
                  const shown = full[name] !== undefined
                    ? JSON.stringify(full[name], null, 2)
                    : ref
                      ? `（全文 ${KB(val.bytes)} 存在步骤表，点「取全文」）`
                      : typeof val === "string" ? val : JSON.stringify(val, null, 2);
                  return (
                    <div key={name} style={{ border: `1px solid ${C.line}`, borderRadius: 6, padding: 8 }}>
                      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                        <b style={{ fontSize: 12 }}>{name}</b>
                        <div style={{ display: "flex", gap: 6, alignItems: "center" }}>
                          {val && val.unavailable && <Badge color={C.amber}>正文已清理</Badge>}
                          <Btn
                            onClick={() => {
                              // 「收起」不该又去取一遍全文：本地把这个键删掉就回到预览
                              if (full[name] !== undefined) {
                                setFull((f) => {
                                  const n = { ...f };
                                  delete n[name];
                                  return n;
                                });
                                return;
                              }
                              api.taskStepFull(detail.task_id, name).then((r) => {
                                if (r.ok) setFull((f) => ({ ...f, [name]: r.data.data }));
                                else setNote(`${name}: ${r.error}`);
                              });
                            }}
                            disabled={!!val && val.unavailable}
                          >
                            {full[name] !== undefined ? "收起" : "取全文"}
                          </Btn>
                        </div>
                      </div>
                      <pre
                        style={{
                          margin: "6px 0 0",
                          fontSize: 11,
                          whiteSpace: "pre-wrap",
                          wordBreak: "break-all",
                          maxHeight: full[name] !== undefined ? 260 : 80,
                          overflow: "auto",
                          background: "#f6f8fa",
                          padding: 6,
                          borderRadius: 4,
                        }}
                      >
                        {shown}
                      </pre>
                    </div>
                  );
                })}
                {!Object.keys(detail.result || {}).length && (
                  <div style={{ fontSize: 12, color: C.mute }}>还没有步骤结果</div>
                )}
              </div>
            </div>
          )}
        </Panel>

        <div style={{ flex: "1 1 300px", display: "flex", flexDirection: "column", gap: 12 }}>
          <Panel title="存储占用">
            <KV k="任务行" v={storage.tasks ?? "-"} />
            <KV k="事件行" v={storage.events ?? "-"} />
            <KV k="步骤行" v={`${storage.step_rows ?? "-"}（正文 ${KB(storage.step_stored_bytes)} / 原始 ${KB(storage.step_raw_bytes)}）`} />
            <KV k="压缩比" v={storage.step_raw_bytes ? `${(storage.step_raw_bytes / Math.max(1, storage.step_stored_bytes)).toFixed(1)}×` : "-"} />
            <KV k="预览占用" v={KB(storage.preview_bytes)} />
            <KV k="主表 JSON" v={`${KB(storage.main_json_bytes)}（正常是 KB 级，涨了就是有人把正文写回主表了）`} />
            {storage.mysql_table_bytes && (
              <KV
                k="MySQL 表大小"
                v={Object.entries(storage.mysql_table_bytes)
                  .map(([t, b]) => `${t} ${KB(b)}`)
                  .join(" · ")}
              />
            )}
          </Panel>

          <Panel
            title="保留窗口清理"
            right={<Btn onClick={() => api.adminCleanupPlan().then((r) => setClean(r.data))}>重算影响面</Btn>}
          >
            {(() => {
              const p = clean || retention.will_delete ? { ...retention.will_delete, windows: retention.windows } : null;
              if (!p) return <div style={{ fontSize: 12, color: C.mute }}>点右上角读取一次。</div>;
              return (
                <div>
                  <KV k="事件窗口" v={`${((p.windows?.events_secs ?? 0) / 86400).toFixed(1)} 天`} />
                  <KV k="正文窗口" v={`${p.windows?.steps_secs ? p.windows.steps_secs / 86400 : 0} 天`} />
                  <KV k="任务窗口" v={`${p.windows?.tasks_secs ? p.windows.tasks_secs / 86400 : 0} 天`} />
                  <div style={{ height: 1, background: C.line, margin: "8px 0" }} />
                  <KV k="将删任务" v={`${p.tasks ?? retention.tasks ?? 0} 条（连带步骤 ${p.task_steps ?? 0}、事件 ${p.task_events ?? 0}）`} />
                  <KV k="将删步骤行" v={`${p.steps_rows ?? 0} 行`} />
                  <KV k="将删事件行" v={`${p.events_rows ?? 0} 行`} />
                  <KV k="预计释放" v={KB(p.freed_bytes_est ?? retention.freed_bytes_est)} />
                  <div style={{ display: "flex", gap: 8, marginTop: 10 }}>
                    <Btn onClick={() => cleanup(true)}>只看 dry-run</Btn>
                    <Btn tone="danger" onClick={() => cleanup(false)} title="真删，不可回滚">执行清理</Btn>
                  </div>
                  <div style={{ fontSize: 11, color: C.mute, marginTop: 6 }}>
                    sweeper 每 {`FLOW_EVENT_PURGE_EVERY`} 轮会自动做一次，窗口在「设置 → 保留」里改，改完热生效。
                  </div>
                </div>
              );
            })()}
          </Panel>

          <Panel title="等待人工 / 执行中样本">
            {(ov?.awaiting_sample || []).length === 0 && (ov?.running_sample || []).length === 0 && (
              <div style={{ fontSize: 12, color: C.mute }}>没有挂起或在跑的任务</div>
            )}
            {(ov?.awaiting_sample || []).map((r) => (
              <div key={r.task_id} style={{ fontSize: 12, lineHeight: 1.9 }}>
                <Badge color={C.blue}>等待人工</Badge>{" "}
                <span style={{ cursor: "pointer", textDecoration: "underline" }} onClick={() => setSel(r.task_id)}>
                  {r.task_id.slice(0, 12)}
                </span>{" "}
                {r.flow_type} @ {r.suspend_step}
              </div>
            ))}
            {(ov?.running_sample || []).map((r) => (
              <div key={r.task_id} style={{ fontSize: 12, lineHeight: 1.9 }}>
                <Badge color={C.amber}>执行中</Badge>{" "}
                <span style={{ cursor: "pointer", textDecoration: "underline" }} onClick={() => setSel(r.task_id)}>
                  {r.task_id.slice(0, 12)}
                </span>{" "}
                节点 {r.processing_node || "-"} · 租约到 {r.lease_expires_at || "-"}
              </div>
            ))}
          </Panel>
        </div>
      </div>
    </div>
  );
}
