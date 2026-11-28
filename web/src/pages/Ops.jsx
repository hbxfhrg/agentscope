import { useCallback, useEffect, useRef, useState } from "react";
import * as api from "../api.js";
import TaskRunLayer from "../TaskRunLayer.jsx";
import {
  Badge,
  Btn,
  C,
  CALLBACK_META,
  KB,
  KV,
  Panel,
  STATUS_COLOR,
  STATUS_META,
  ago,
  inputStyle,
  when,
} from "../ui.jsx";

// 状态值要和 task_db 里的常量一致，否则筛出来永远是空的：
// 任务态没有 "cancelled"，回调态没有 "sent"/"delivering"（投递中仍是 pending，
// 投递成功才写 succeeded）。
const STATUSES = ["", "pending", "running", "awaiting", "succeeded", "failed",
                  "canceling", "canceled"];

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

// task_id 是 32 位定长串，也是唯一能拿去搜索/查详情的键。以前列表只显前 12 位，
// 剩下 20 位没人看得见 —— 这一格的作用就是「认得出是哪一条」，缩了等于没有。
// break-all：列被挤窄就换行显完，不做省略号。
function TaskId({ id, style }) {
  return (
    <span style={{ fontFamily: "Consolas, monospace", wordBreak: "break-all", ...style }}>
      {id}
    </span>
  );
}

function offsetLabel(mins) {
  if (mins == null) return "";
  const m = Number(mins);
  if (!m) return "UTC";
  const h = Math.abs(m) / 60;
  return `UTC${m > 0 ? "+" : "-"}${Number.isInteger(h) ? h : h.toFixed(1)}`;
}

export default function OpsPage({ role = "admin" }) {
  // 只读角色（租户管理员）：这一屏的写操作在后端是 403，按钮就不该摆在这儿让人点。
  // 后端那道门才是真拦；这里收的是「界面承诺了它做不到的事」。
  const readOnly = role === "tenant";
  const [ov, setOv] = useState(null);
  // 流程下拉从 /api/flow/list 取：写死一份的话，新流程上线就筛不到它的任务
  const [types, setTypes] = useState([""]);
  // 调用方下拉同理从 /api/admin/tenants 取。「后台/未登记」那一档是保留值 unassigned，
  // 不是某个租户的 ID —— 后台自己跑的、以及历史上没记归属的都在这档里。
  const [tenantOpts, setTenantOpts] = useState([]);
  const [filters, setFilters] = useState({
    type: "", status: "", callback_status: "", keyword: "", tenant: "",
    created_from: "", created_to: "",
  });
  const [range, setRange] = useState(null);
  const [rows, setRows] = useState([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(0);
  // sel 非空 == 那一整屏「任务运行详情」是开着的：列表行、「等待人工/执行中」样本都往这儿点。
  const [sel, setSel] = useState(null);
  const [detail, setDetail] = useState(null);
  const [detailErr, setDetailErr] = useState("");
  const [auto, setAuto] = useState(true);
  const [note, setNote] = useState("");
  const [clean, setClean] = useState(null);
  const pageSize = 20;
  const timer = useRef(null);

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
      setRange(r.data.range || null);
    } else {
      // 区间反了/日期读不出来时不能把上一次的列表留在屏幕上：那看着像「筛选生效了」
      setRows([]);
      setTotal(0);
      setRange(null);
      setNote(r.error || "任务检索失败");
    }
  }, [filters, page]);

  const loadDetail = useCallback(async (taskId) => {
    const r = await api.taskDetail(taskId);
    if (r.ok) {
      setDetail(r.data);
      setDetailErr("");
    } else {
      // 自动刷新会反复重读：这一轮失败不清掉上一轮的内容，只把原因记下来交给那一屏说，
      // 否则点开一条任务看着像「它没有正文」。
      setDetailErr(r.error || "详情读取失败");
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
    // 这一屏只认「名字 → ID」这一件事，租户的账（那几列用量）在设置页看。
    // 读失败就只留「后台/未登记」一档：任务列表照旧能筛，不该因为租户接口挂了而筛不了。
    if (readOnly) return;   // 这一家不需要「调用方」下拉：它本来就只看得到自己
    api.adminTenants({}).
      then((r) => setTenantOpts(r.ok ? r.data.items || [] : [])).
      catch(() => setTenantOpts([]));
  }, []);
  useEffect(() => {
    loadRows();
  }, [loadRows]);
  useEffect(() => {
    if (!sel) return;
    // 上一条任务留下的「读不回来」不该跟着这一条：先擦掉，读回来再说
    setDetailErr("");
    loadDetail(sel);
  }, [sel, loadDetail]);

  // 每 5 秒把这一屏重读一遍：开着的那一屏也跟着走 —— 排队/执行中的任务正是在这里看
  // 它一步一步跑到终态的，不刷就停在点开那一刻，读起来像「卡住了」。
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
              {(k === "type" ? types : k === "status" ? STATUSES : Object.keys(CALLBACK_META)).
                filter(Boolean).
                map((v) => (
                  <option key={v} value={v}>
                    {k === "status" ? STATUS_META[v] : k === "callback_status" ? CALLBACK_META[v] : v}
                  </option>
                ))}
            </select>
          ))}
          <select
            value={filters.tenant}
            onChange={(e) => {
              setPage(0);
              setFilters((f) => ({ ...f, tenant: e.target.value }));
            }}
            style={{ ...inputStyle, width: 170 }}
          >
            <option value="">全部调用方</option>
            {tenantOpts.map((t) => (
              <option key={t.tenant_id} value={t.tenant_id}>
                {t.name}
                {t.status === "enabled" ? "" : "（已停用）"}
              </option>
            ))}
            <option value="unassigned">后台/未登记</option>
          </select>
          <input
            placeholder="按 task_id / 业务键搜索"
            value={filters.keyword}
            onChange={(e) => {
              setPage(0);
              setFilters((f) => ({ ...f, keyword: e.target.value }));
            }}
            style={{ ...inputStyle, width: 240 }}
          />
          {[["created_from", "起"], ["created_to", "止"]].map(([k, label]) => (
            <label
              key={k}
              style={{ display: "flex", alignItems: "center", gap: 4, fontSize: 12, color: C.mute }}
            >
              {label}
              <input
                type="date"
                value={filters[k]}
                min={k === "created_to" ? filters.created_from || undefined : undefined}
                max={k === "created_from" ? filters.created_to || undefined : undefined}
                onChange={(e) => {
                  setPage(0);
                  const v = e.target.value;
                  setFilters((f) => ({
                    ...f,
                    [k]: v,
                    // 止比起还早是个空区间，但页面不该显示一个「查不到」的空列表：
                    // 当场把另一头挪过来，接口那道反向区间的拒绝只留给手打参数的人
                    ...(k === "created_from" && v && f.created_to && v > f.created_to
                      ? { created_to: v } : {}),
                    ...(k === "created_to" && v && f.created_from && v < f.created_from
                      ? { created_from: v } : {}),
                  }));
                }}
                style={{ ...inputStyle, width: 150 }}
              />
            </label>
          ))}
          <span style={{ fontSize: 12, color: C.mute, alignSelf: "center" }}>
            共 {total} 条，第 {page + 1} / {Math.max(1, Math.ceil(total / pageSize))} 页
          </span>
          <Btn disabled={page === 0} onClick={() => setPage((p) => Math.max(0, p - 1))}>上一页</Btn>
          <Btn disabled={(page + 1) * pageSize >= total} onClick={() => setPage((p) => p + 1)}>下一页</Btn>
        </div>

        {/* 库里那一列是 UTC naive，页面上选的是本地日历日：这里把接口展开的那两条边摊开，
            查出来对不上时先看得见是按时区切的，而不是猜「那天是不是没跑」。 */}
        {range && (range.created_from || range.created_to) && (
          <div style={{ margin: "-4px 0 10px", fontSize: 11, color: C.dim }}>
            {`按 ${offsetLabel(range.service_offset_minutes)} 展开成库里的创建时间：`}
            {`${range.created_from || "（不限）"} ≤ 创建 < ${range.created_to || "（不限）"}`}
            {"　左闭右开，止的那一天含整天"}
          </div>
        )}

        <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 12 }}>
          <thead>
            <tr style={{ textAlign: "left", color: C.dim }}>
              {["任务", "流程", "谁调的", "状态", "尝试", "回调", "耗时", "创建", ""].map((h) => (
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
                <td style={{ padding: "6px 4px", minWidth: 220 }}>
                  <TaskId id={r.task_id} />
                  <div style={{ color: C.mute }}>{r.biz_key || "-"}</div>
                </td>
                <td>{r.flow_type}</td>
                <td>
                  {/* 这一列的名字是后端整批从租户缓存取的（tenant_name），不在每行查一次库。
                      没有归属不是「不知道是谁」：那一档真的是后台自己跑的，或者是还没记归属
                      那批历史任务 —— 要有话，不能留空白让人以为漏了。 */}
                  {r.tenant_name ? (
                    <span>{r.tenant_name}</span>
                  ) : (
                    <span
                      style={{ color: C.mute }}
                      title={r.tenant_id ? "有归属，但这个名字这一轮没在租户缓存里（改名/停用后最迟 5 秒跟上）" : undefined}
                    >
                      {r.tenant_id ? r.tenant_id.slice(0, 11) : "后台/未登记"}
                    </span>
                  )}
                </td>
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
                      {CALLBACK_META[r.callback_status] || r.callback_status}
                    </Badge>
                  ) : (
                    "-"
                  )}
                </td>
                <td>{r.elapsed_ms != null ? `${r.elapsed_ms} ms` : "-"}</td>
                <td style={{ color: C.mute }}>
                  <div>{ago(r.created_at)}</div>
                  <div style={{ fontSize: 11, color: C.dim }}>{when(r.created_at)}</div>
                </td>
                <td>
                  {!readOnly && r.callback_url && r.callback_status !== "pending" && (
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
                <td colSpan={9} style={{ padding: 16, color: C.mute, textAlign: "center" }}>
                  没有符合条件的任务
                </td>
              </tr>
            )}
          </tbody>
        </table>
        <div style={{ marginTop: 8, fontSize: 11, color: C.dim }}>
          点任意一行：一整屏看这条任务的运算过程（每一步的状态、类型、耗时、尝试次数、错误）和每一步的中间输出。
          <br />
          「谁调的」这一列读的是任务上记的归属 —— 按这次请求携带的钥匙认定，请求体里的 user_id 不参与；
          「后台/未登记」是走全局 API_KEY 的那批，加上还没记归属的历史任务。
        </div>
      </Panel>

      {/* 三个面板并排吃满这一行。以前这行左边挂着一块「任务详情」面板、右边三块挤在一列里；
          详情搬进点开任务的那一整屏之后，留着它只会让同一件事有两个地方、两种完整度。 */}
      <div style={{ display: "flex", gap: 12, alignItems: "flex-start", flexWrap: "wrap" }}>
        <Panel title="存储占用" style={{ flex: "1 1 320px" }}>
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
          style={{ flex: "1 1 320px" }}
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
                <KV k="挂起等待" v={`${p.windows?.await_secs ? p.windows.await_secs / 86400 : 0} 天（超期关成已取消）`} />
                <div style={{ height: 1, background: C.line, margin: "8px 0" }} />
                <KV k="将关挂起" v={`${p.awaiting_closed ?? 0} 条`} />
                <KV k="将删任务" v={`${p.tasks ?? retention.tasks ?? 0} 条（连带步骤 ${p.task_steps ?? 0}、事件 ${p.task_events ?? 0}）`} />
                <KV k="将删步骤行" v={`${p.steps_rows ?? 0} 行`} />
                <KV k="将删事件行" v={`${p.events_rows ?? 0} 行`} />
                <KV k="预计释放" v={KB(p.freed_bytes_est ?? retention.freed_bytes_est)} />
                <div style={{ display: "flex", gap: 8, marginTop: 10 }}>
                  {!readOnly && (
                    <>
                      <Btn onClick={() => cleanup(true)}>只看 dry-run</Btn>
                      <Btn tone="danger" onClick={() => cleanup(false)} title="真删，不可回滚">执行清理</Btn>
                    </>
                  )}
                </div>
                <div style={{ fontSize: 11, color: C.mute, marginTop: 6 }}>
                  sweeper 每 {`FLOW_EVENT_PURGE_EVERY`} 轮会自动做一次，窗口在「设置 → 保留」里改，改完热生效。
                </div>
              </div>
            );
          })()}
        </Panel>

        <Panel title="等待人工 / 执行中样本" style={{ flex: "1 1 320px" }}>
          {(ov?.awaiting_sample || []).length === 0 && (ov?.running_sample || []).length === 0 && (
            <div style={{ fontSize: 12, color: C.mute }}>没有挂起或在跑的任务</div>
          )}
          {(ov?.awaiting_sample || []).map((r) => (
            <div key={r.task_id} style={{ fontSize: 12, lineHeight: 1.9 }}>
              <Badge color={C.blue}>等待人工</Badge>{" "}
              <span
                style={{ cursor: "pointer", textDecoration: "underline" }}
                onClick={() => setSel(r.task_id)}
              >
                <TaskId id={r.task_id} />
              </span>{" "}
              {r.flow_type} @ {r.suspend_step}
            </div>
          ))}
          {(ov?.running_sample || []).map((r) => (
            <div key={r.task_id} style={{ fontSize: 12, lineHeight: 1.9 }}>
              <Badge color={C.amber}>执行中</Badge>{" "}
              <span
                style={{ cursor: "pointer", textDecoration: "underline" }}
                onClick={() => setSel(r.task_id)}
              >
                <TaskId id={r.task_id} />
              </span>{" "}
              节点 {r.processing_node || "-"} · 租约到 {r.lease_expires_at || "-"}
            </div>
          ))}
        </Panel>
      </div>

      {/* 点开一行就是这一整屏。关闭只有那一个出口（右上角「关闭（ESC）」和 ESC 键本身），
          点空白处不关 —— 这一屏里可能正摊着一万六千字刚取回来的正文。
          里面「看全文」再开一层时，ESC 先退最里面那层（Layer.jsx 里那个栈）。 */}
      {sel && (
        <TaskRunLayer
          // 上一轮的详情不该在点开新一条时空转着显示：task_id 对不上就当还没读回来
          detail={detail && detail.task_id === sel ? detail : null}
          err={detailErr}
          // 档案那一屏也要能回答「谁调的」：详情接口只回 tenant_id，名字在这儿按列表那行现算
          who={(() => {
            const hit = rows.find((x) => x.task_id === sel);
            if (!hit) return null;
            return hit.tenant_name || (hit.tenant_id ? hit.tenant_id : "后台/未登记");
          })()}
          onClose={() => setSel(null)}
        />
      )}
    </div>
  );
}
