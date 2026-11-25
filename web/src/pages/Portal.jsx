// 租户自助门户（#/portal）：这一家是谁、调了哪些方法、量多大、每条任务跑到哪一步。
//
// 和后台那几屏的分工
// ----------------
// 后台（运维中心 #/ops）看的是**任务档案** —— 每一步的状态、类型、耗时、中间正文，
// 用来排障；这一屏给的是**合同面** —— 一条任务一条结论（`result` 里就是流程对外声明
// 的那几个字段），和回调体里那份同一个算法，所以「门户上看到的」和「回调收到的」
// 不会漂。步骤正文不在这里提供：里面是生效提示词指纹、每组每标签的 token 与模型档、
// 原始对话整段回显（实测单步 55,773 字），那些属于后台，客户核的是自己那份取值。
//
// 凭证是另一套
// ------------
// 这一屏用后台发的**登录名 + 密码**进来（和后台同一个 /api/admin/login、同一枚
// HttpOnly cookie），换来的是「这一家」的身份；`qk-` 钥匙退回机器调用那一面，不再要求
// 人往页面上粘 66 个字符。它单独走一个 axios 实例（不带后台的 API_KEY），本机不留任何凭证。
// 隔离由后端保证：每一屏的查询都把 tenant_id 钉成过滤条件（从会话行或钥匙反查），页面上
// 没有任何参数能改成「看别人」；越权的 task_id 回 404 而不是 403。
import { useCallback, useEffect, useState } from "react";
import * as api from "../api.js";
import Layer from "../Layer.jsx";
import {
  Badge,
  Btn,
  C,
  CALLBACK_META,
  Field,
  KB,
  KV,
  HelpTip,
  Panel,
  STATUS_COLOR,
  STATUS_META,
  T,
  ago,
  inputStyle,
  tokensText,
  when,
} from "../ui.jsx";

const PAGE = 20;
// 任务态那一套词和色号沿用后台那份（ui.jsx）：门户和运维中心对同一个 status 说不同的话，
// 客户拿着状态来问，我们这边要对得上。
const STATUSES = ["pending", "running", "awaiting", "succeeded", "failed", "canceled"];

function rateText(rate) {
  // null = 一条都没跑到终态。印成 0% 会被客户读成「全失败」
  if (rate == null) return "尚无终态";
  return `${(rate * 100).toFixed(1)}%`;
}

function Stat({ label, value, sub, color }) {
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

// 一个登录名进来：门户的第一屏要的是后台发给你们的那个账号（不是 qk- 开头的机器密钥）。
// 输错的形态要分开说：401 是名字或密码不对，403 是这一家被停用了，500 一类才是门户坏了。
function LoginGate({ onDone, reason }) {
  const [user, setUser] = useState("");
  const [pass, setPass] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");

  async function enter() {
    const name = user.trim();
    if (!name || pass.length < 6) {
      setErr("登录名和密码都要填：密码至少 6 位");
      return;
    }
    setBusy(true);
    const r = await api.portalLogin(name, pass);
    if (!r.ok) {
      setErr(
        r.httpStatus === 401
          ? "登录名或密码不正确；忘了的话报给我们，这边重设。"
          : r.httpStatus === 403
            ? r.error || "这一家当前不放开门户"
            : r.error || "门户登录失败",
      );
      setBusy(false);
      return;
    }
    setBusy(false);
    // 登进来之后读一份身份，和「本机已有会话、直接进门」那条路拿的是同一份数据，
    // 页面下半部分不用区分两种来源。
    const me = await api.tenantMe();
    if (!me.ok) {
      setErr(me.error || "登进来了但这一家的账读不回来，请把这段话报给我们");
      return;
    }
    onDone(me.data);
  }

  return (
    <div
      style={{
        height: "100vh",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        background: C.bg,
      }}
    >
      <div
        style={{
          width: 400,
          background: "#fff",
          border: `1px solid ${C.line}`,
          borderRadius: 12,
          padding: "26px 28px 28px",
          boxShadow: "0 1px 2px rgba(31,35,40,.04), 0 10px 28px rgba(31,35,40,.07)",
        }}
      >
        <div style={{ display: "flex", alignItems: "center", gap: T.gap.sm }}>
          <div style={{ fontSize: 18, fontWeight: 600 }}>租户门户</div>
          <HelpTip title="这个门户给谁用">
            <div>登录名和密码由我们发给你们那一份：一个人一个，同事离职了报一声，我们停掉他那一个，别家不受影响。</div>
            <div>这里只看得到你们这一家的调用量和任务结论，看不到别家，也看不到中间步骤的正文。</div>
            <div>登录态存在服务端，这台机器上不留密码；换台电脑重输一次就行。</div>
          </HelpTip>
        </div>

        <div style={{ margin: "10px 0 22px", fontSize: T.aux, color: C.mute }}>
          看你们这一家的调用量与任务结论
        </div>

        <div style={{ marginBottom: T.gap.lg }}>
          <Field label="登录名">
            <input
              type="text"
              autoFocus
              className="qc-input"
              value={user}
              onChange={(e) => setUser(e.target.value)}
              onKeyDown={(e) => e.key === "Enter" && pass.length >= 6 && enter()}
              placeholder="我们发给你们那一个"
              style={{ width: "100%" }}
            />
          </Field>
        </div>

        <Field label="密码">
          <input
            type="password"
            className="qc-input"
            value={pass}
            onChange={(e) => setPass(e.target.value)}
            onKeyDown={(e) => e.key === "Enter" && enter()}
            placeholder="至少 6 位"
            style={{ width: "100%" }}
          />
        </Field>

        <Btn
          tone="primary"
          onClick={enter}
          disabled={busy || !user.trim() || pass.length < 6}
          style={{ width: "100%", height: 38, marginTop: T.gap.lg }}
        >
          {busy ? "校验中…" : "进入"}
        </Btn>

        {err || reason ? (
          <div style={{ marginTop: T.gap.md, fontSize: T.aux, color: C.red }}>{err || reason}</div>
        ) : null}
      </div>
    </div>
  );
}

// 一条任务的结论。result 就是回调体里那份（common/outward.public_result），
// 所以字段名和对接文档一致，这里不额外造词。
function ResultBlock({ value }) {
  const entries = Object.entries(value || {});
  if (!entries.length) {
    return (
      <div style={{ fontSize: 12, color: C.mute }}>
        这条任务没有对外结论字段（还在排队/在跑/挂起等确认时都是这样；跑成却是空的，看下面那句提示）。
      </div>
    );
  }
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
      {entries.map(([k, v]) => (
        <div key={k}>
          <div style={{ fontSize: 12, fontWeight: 600, color: C.dim, marginBottom: 3 }}>{k}</div>
          <pre
            style={{
              margin: 0,
              padding: 8,
              background: "#f6f8fa",
              border: `1px solid ${C.line}`,
              borderRadius: 6,
              fontSize: 12,
              lineHeight: 1.6,
              whiteSpace: "pre-wrap",
              wordBreak: "break-word",
              maxHeight: 320,
              overflow: "auto",
            }}
          >
            {typeof v === "string" ? v : JSON.stringify(v, null, 2)}
          </pre>
        </div>
      ))}
    </div>
  );
}

function TaskLayer({ detail, err, onClose }) {
  if (!detail) {
    return (
      <Layer title="我的任务" onClose={onClose}>
        <div style={{ fontSize: 12, color: err ? C.red : C.mute, lineHeight: 1.8 }}>
          {err || "读取中…"}
        </div>
      </Layer>
    );
  }
  return (
    <Layer
      title="这一条任务的结论"
      flowName={detail.flow_name}
      type={detail.flow_type}
      onClose={onClose}
    >
      <div style={{ display: "flex", gap: 18, flexWrap: "wrap" }}>
        <div style={{ flex: "1 1 300px" }}>
          <KV k="task_id" v={detail.task_id} mono />
          <KV k="业务键" v={detail.biz_key || "-"} mono />
          <KV k="状态" v={STATUS_META[detail.status] || detail.status} />
          <KV k="回调" v={CALLBACK_META[detail.callback_status] || "无需回调"} />
        </div>
        <div style={{ flex: "1 1 260px" }}>
          <KV k="提交" v={`${ago(detail.created_at)} · ${when(detail.created_at)}`} />
          <KV k="结束" v={detail.finished_at ? `${ago(detail.finished_at)} · ${when(detail.finished_at)}` : "进行中"} />
          <KV k="耗时" v={detail.elapsed_ms != null ? `${detail.elapsed_ms} ms` : "-"} />
        </div>
      </div>

      {detail.error && (
        <div
          style={{
            marginTop: 8,
            padding: "8px 10px",
            border: `1px solid ${C.red}50`,
            borderLeft: `3px solid ${C.red}`,
            background: "#fff8f8",
            borderRadius: 6,
            fontSize: 12,
            color: C.red,
            whiteSpace: "pre-wrap",
            wordBreak: "break-word",
          }}
        >
          <b>失败原因：</b>
          {String(detail.error)}
        </div>
      )}
      <div style={{ marginTop: 14, fontSize: 13, fontWeight: 600 }}>结果</div>
      <div style={{ fontSize: 11, color: C.mute, margin: "2px 0 8px", lineHeight: 1.7 }}>
        就是回调通知里那份内容，字段和对接文档一致。
      </div>
      <ResultBlock value={detail.result} />

      {detail.note && (
        <div style={{ marginTop: 8, fontSize: 12, color: C.amber, lineHeight: 1.7 }}>{detail.note}</div>
      )}

      <div
        style={{
          marginTop: 14,
          padding: "8px 10px",
          borderRadius: 6,
          background: "#f6f8fa",
          border: `1px solid ${C.line}`,
          fontSize: 11,
          color: C.dim,
          lineHeight: 1.8,
        }}
      >
        这里不展开中间步骤：步骤正文里是提示词指纹、模型档位和原始对话回显，属于服务内部的排障材料，
        不对外提供。要核某一条任务的过程，把 task_id 给对接人，由我们在后台查同一份档案。
      </div>
    </Layer>
  );
}

export default function PortalPage() {
  const [me, setMe] = useState(null);
  // 挂载时先问一次：这台浏览器要是已经登过（后台或门户），那枚 cookie 就是凭证，
  // 不必再让人输一遍。初始值必须是 true —— 写死 false 会先闪一下登录页再跳进来。
  const [checking, setChecking] = useState(true);
  const [gateErr, setGateErr] = useState("");
  // 用量按时间段看（默认全部）；任务列表另一套筛选，两者不共用，改日期不该把列表翻页状态也带走
  const [usageRange, setUsageRange] = useState({ created_from: "", created_to: "" });
  const [usage, setUsage] = useState(null);
  const [usageErr, setUsageErr] = useState("");
  const [filters, setFilters] = useState({ type: "", status: "", created_from: "", created_to: "" });
  const [rows, setRows] = useState([]);
  const [total, setTotal] = useState(0);
  const [counts, setCounts] = useState({});
  const [page, setPage] = useState(0);
  const [listErr, setListErr] = useState("");
  const [sel, setSel] = useState("");
  const [detail, setDetail] = useState(null);
  const [detailErr, setDetailErr] = useState("");

  // 已经登过就直接进门；读不回来分两种：401/403 是「没登录或这家不放开」，落到登录屏；
  // 其它（后端没起来）也落到登录屏，但原因那句话要留在上面，不能停在一屏空白上让人以为门户坏了。
  useEffect(() => {
    api.tenantMe().then((r) => {
      if (r.ok) {
        setMe(r.data);
        setChecking(false);
        return;
      }
      if (r.httpStatus !== 401 && r.httpStatus !== 403) {
        setGateErr(r.error || "门户读不回来");
      }
      setChecking(false);
    });
  }, []);

  const loadTasks = useCallback(async (f, p) => {
    const params = { limit: PAGE, offset: (p ?? page) * PAGE };
    Object.entries(f ?? filters).forEach(([k, v]) => {
      if (v) params[k] = v;
    });
    const r = await api.tenantTasks(params);
    if (r.ok) {
      setRows(r.data.items || []);
      setTotal(r.data.total || 0);
      setCounts(r.data.counts || {});
      setListErr("");
    } else {
      // 和后台那屏同一口径：区间读不出来就把列表清空并说原因，留着上一轮会读成「筛生效了」
      setRows([]);
      setTotal(0);
      setListErr(r.error || "任务读取失败");
    }
  }, [filters, page]);

  const loadUsage = useCallback(async (r) => {
    const bounds = Object.fromEntries(
      Object.entries(r ?? usageRange).filter(([, v]) => v),
    );
    const res = await api.tenantUsage(bounds);
    if (res.ok) {
      setUsage(res.data.usage);
      setUsageErr("");
    } else {
      setUsage(null);
      setUsageErr(res.error || "用量读取失败");
    }
  }, [usageRange]);

  useEffect(() => {
    if (me) loadUsage();
  }, [me, loadUsage]);
  useEffect(() => {
    if (me) loadTasks();
  }, [me, loadTasks]);

  // 点开一行读那一条的结论；列表每 10 秒跟着走一次（客户等的就是「跑到哪了」）
  useEffect(() => {
    if (!sel) return;
    setDetailErr("");
    api.tenantTask(sel).then((r) => {
      if (r.ok) setDetail(r.data);
      else setDetailErr(r.httpStatus === 404 ? "这一条不在你们家的任务里（task_id 打错了？）" : r.error);
    });
  }, [sel]);

  useEffect(() => {
    if (!me || sel) return undefined;
    const t = setInterval(() => {
      loadTasks();
      loadUsage();
    }, 10000);
    return () => clearInterval(t);
  }, [me, sel, loadTasks, loadUsage]);

  if (checking) {
    return (
      <div style={{ height: "100vh", display: "flex", alignItems: "center", justifyContent: "center", color: C.mute, fontSize: 13, background: C.bg }}>
        正在确认登录状态…
      </div>
    );
  }
  if (!me) {
    // 被停用/会话过期踢回来的那一次，原因要写在输入屏上：这一屏只有 LoginGate 会见到人，
    // 把 gateErr 摆在下面那个「已进门」的布局里等于永远显示不出来。
    return <LoginGate onDone={setMe} reason={gateErr} />;
  }

  const u = usage || me.usage || {};
  const tk = tokensText(u);
  // 「调的哪个方法」的下拉只列这一家真调过的：门户拿不到后台那份流程注册表
  // （/api/flow/* 是后台侧接口，租户钥匙进去是 403），而且这个口径正是这一屏要回答的。
  const flowOpts = (me.usage && me.usage.flows) || [];
  const setBound = (setter, key, value, extra) => {
    setter((prev) => {
      const next = { ...prev, [key]: value };
      if (key === "created_from" && value && next.created_to && value > next.created_to) {
        next.created_to = value;
      }
      if (key === "created_to" && value && next.created_from && value < next.created_from) {
        next.created_from = value;
      }
      if (extra) extra(next);
      return next;
    });
  };

  return (
    <div style={{ height: "100vh", display: "flex", flexDirection: "column", overflow: "hidden", background: C.bg }}>
      <div
        style={{
          flexShrink: 0,
          display: "flex",
          alignItems: "center",
          gap: 12,
          padding: "10px 16px",
          background: "#fff",
          borderBottom: `1px solid ${C.line}`,
        }}
      >
        <b style={{ fontSize: 15 }}>租户门户</b>
        <span style={{ fontSize: 13, fontWeight: 600 }}>{me.name}</span>
        <Badge color={me.status === "enabled" ? C.green : C.red}>
          {me.status === "enabled" ? "正常在用" : "已停用"}
        </Badge>
        <span style={{ fontSize: 11, color: C.mute, fontFamily: "Consolas, monospace" }} title={me.tenant_id}>
          {`登录 ${me.login_name || "（机器密钥调用，没有名字）"} · ${me.tenant_id}`}
        </span>
        <div style={{ marginLeft: "auto", display: "flex", alignItems: "center", gap: 10 }}>
          <span style={{ fontSize: 11, color: C.mute }}>
            这里只显示你们这一家的数据
          </span>
          <Btn
            onClick={async () => {
              // 先问服务端：撤销失败（后端没起来）就别把人说成已退出，
              // 那台设备在服务端还登着，界面上却显示「退出登录」。
              const r = await api.portalLogout();
              if (!r.ok) return;
              setMe(null);
              window.location.reload();
            }}
          >
            退出
          </Btn>
        </div>
      </div>

      <div style={{ flex: 1, minHeight: 0, overflow: "auto", padding: 16 }}>
        {me.status !== "enabled" && (
          <div
            style={{
              marginBottom: 12,
              padding: "8px 12px",
              borderRadius: 6,
              fontSize: 12,
              background: "#cf222e1a",
              border: `1px solid ${C.red}`,
              color: C.red,
            }}
          >
            这一家的钥匙已停用：现在的调用会被直接拒掉。下面的账是停用之前跑出来的。
          </div>
        )}

        <div style={{ display: "flex", gap: 10, marginBottom: 12, flexWrap: "wrap" }}>
          <Stat label="调用条数" value={u.tasks ?? 0} sub={u.last_created_at ? `最近提交 ${when(u.last_created_at)}` : "还没有过调用"} />
          <Stat label="成功" value={u.succeeded ?? 0} color={C.green} />
          <Stat label="失败" value={u.failed ?? 0} color={u.failed ? C.red : C.mute} />
          <Stat label="成功率" value={rateText(u.success_rate)} sub="只按已跑到终态的算" />
          <Stat
            label="执行耗时合计"
            value={u.duration_ms ? `${(u.duration_ms / 1000).toFixed(1)} 秒` : "0 秒"}
            sub="从开始跑完到出结论，不含排队"
          />
          <Stat
            label="正文占用"
            value={KB(u.step_raw_bytes)}
            sub={u.step_rows ? `${u.step_rows} 步 · 压缩后 ${KB(u.step_stored_bytes)}` : "尚无步骤记录"}
          />
          {/* 这四格数字是 flow_tasks 上那四列的 SUM：调用次数 + 输入/输出/缓存命中 token。
              钱不在这里 —— 换成本要一张价目表，后台没有，就不在客户屏上编一个数。 */}
          <Stat label="模型用量" value={tk.head} sub={tk.detail} />
        </div>

        <Panel
          title="我的用量"
          style={{ marginBottom: 12 }}
          right={
            <div style={{ display: "flex", gap: 6, alignItems: "center" }}>
              {[["created_from", "起"], ["created_to", "止"]].map(([k, label]) => (
                <label key={k} style={{ display: "flex", alignItems: "center", gap: 4, fontSize: 12, color: C.mute }}>
                  {label}
                  <input
                    type="date"
                    value={usageRange[k]}
                    min={k === "created_to" ? usageRange.created_from || undefined : undefined}
                    max={k === "created_from" ? usageRange.created_to || undefined : undefined}
                    onChange={(e) => setBound(setUsageRange, k, e.target.value, () => setPage(0))}
                    style={{ ...inputStyle, width: 132, fontSize: 12 }}
                  />
                </label>
              ))}
              <span style={{ fontSize: 11, color: C.mute }}>
                {(usageRange.created_from || usageRange.created_to) ? "按提交时间筛" : "默认全部时间"}
              </span>
              <Btn onClick={() => { setUsageRange({ created_from: "", created_to: "" }); setPage(0); }}>清空</Btn>
            </div>
          }
        >
          {usageErr ? (
            <div style={{ fontSize: 12, color: C.red }}>{usageErr}</div>
          ) : (
            <div>
              <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 12.5 }}>
                <thead>
                  <tr style={{ textAlign: "left", color: C.dim, fontSize: 12 }}>
                    {["调的哪个方法", "接口名", "条数", "占这一家的量"].map((h) => (
                      <th key={h} style={{ padding: "5px 4px", borderBottom: `1px solid ${C.line}` }}>{h}</th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {(u.flows || []).map((f) => (
                    <tr key={f.flow_type} style={{ borderTop: `1px solid ${C.line}` }}>
                      <td style={{ fontWeight: 600 }}>{f.name}</td>
                      <td style={{ fontFamily: "Consolas, monospace", color: C.dim }}>{f.flow_type}</td>
                      <td style={{ fontVariantNumeric: "tabular-nums" }}>{f.tasks}</td>
                      <td style={{ color: C.dim }}>
                        {u.tasks ? `${Math.round((f.tasks / u.tasks) * 100)}%` : "-"}
                      </td>
                    </tr>
                  ))}
                  {!(u.flows || []).length && (
                    <tr>
                      <td colSpan={4} style={{ padding: 12, color: C.mute, textAlign: "center" }}>
                        这个区间里没有调用记录
                      </td>
                    </tr>
                  )}
                </tbody>
              </table>
              <div style={{ marginTop: 10, fontSize: 11, color: C.mute, lineHeight: 1.8 }}>
                {me.usage_means}
              </div>
            </div>
          )}
        </Panel>

        <Panel
          title={`我的任务（共 ${total} 条，第 ${page + 1} / ${Math.max(1, Math.ceil(total / PAGE))} 页）`}
          right={<Btn onClick={() => { loadTasks(); loadUsage(); }}>刷新</Btn>}
        >
          <div style={{ display: "flex", gap: 8, marginBottom: 10, flexWrap: "wrap", alignItems: "center" }}>
            <select
              value={filters.type}
              onChange={(e) => { setPage(0); setFilters((f) => ({ ...f, type: e.target.value })); }}
              style={{ ...inputStyle, width: 170 }}
            >
              <option value="">全部方法</option>
              {flowOpts.map((f) => (
                <option key={f.flow_type} value={f.flow_type}>{f.name}</option>
              ))}
            </select>
            <select
              value={filters.status}
              onChange={(e) => { setPage(0); setFilters((f) => ({ ...f, status: e.target.value })); }}
              style={{ ...inputStyle, width: 130 }}
            >
              <option value="">全部状态</option>
              {STATUSES.map((s) => (
                <option key={s} value={s}>{STATUS_META[s]}</option>
              ))}
            </select>
            {[["created_from", "起"], ["created_to", "止"]].map(([k, label]) => (
              <label key={k} style={{ display: "flex", alignItems: "center", gap: 4, fontSize: 12, color: C.mute }}>
                {label}
                <input
                  type="date"
                  value={filters[k]}
                  min={k === "created_to" ? filters.created_from || undefined : undefined}
                  max={k === "created_from" ? filters.created_to || undefined : undefined}
                  onChange={(e) => { setPage(0); setBound(setFilters, k, e.target.value); }}
                  style={{ ...inputStyle, width: 132, fontSize: 12 }}
                />
              </label>
            ))}
            <Btn disabled={page === 0} onClick={() => setPage((p) => Math.max(0, p - 1))}>上一页</Btn>
            <Btn disabled={(page + 1) * PAGE >= total} onClick={() => setPage((p) => p + 1)}>下一页</Btn>
            {listErr && <span style={{ fontSize: 12, color: C.red }}>{listErr}</span>}
          </div>

          <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 12 }}>
            <thead>
              <tr style={{ textAlign: "left", color: C.dim }}>
                {["task_id / 业务键", "方法", "状态", "回调", "耗时", "提交时间", "结论"].map((h) => (
                  <th key={h} style={{ padding: "6px 4px", borderBottom: `1px solid ${C.line}` }}>{h}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.map((r) => (
                <tr
                  key={r.task_id}
                  onClick={() => { setSel(r.task_id); setDetail(null); }}
                  style={{
                    cursor: "pointer",
                    background: sel === r.task_id ? "#eef4ff" : "transparent",
                    borderBottom: `1px solid ${C.line}`,
                  }}
                >
                  <td style={{ padding: "6px 4px", minWidth: 220 }}>
                    <span style={{ fontFamily: "Consolas, monospace", wordBreak: "break-all" }}>
                      {r.task_id}
                    </span>
                    <div style={{ color: C.mute }}>{r.biz_key || "-"}</div>
                  </td>
                  <td>{r.flow_name}</td>
                  <td>
                    <Badge color={STATUS_COLOR[r.status]}>{STATUS_META[r.status] || r.status}</Badge>
                  </td>
                  <td style={{ color: C.dim }}>
                    {r.callback_status ? (CALLBACK_META[r.callback_status] || r.callback_status) : "无需回调"}
                  </td>
                  <td>{r.elapsed_ms != null ? `${r.elapsed_ms} ms` : "-"}</td>
                  <td style={{ color: C.mute }}>
                    <div>{ago(r.created_at)}</div>
                    <div style={{ fontSize: 11, color: C.dim }}>{when(r.created_at)}</div>
                  </td>
                  <td style={{ color: r.error ? C.red : C.mute, maxWidth: 260 }}>
                    {r.error ? (
                      <span title={r.error} style={{ wordBreak: "break-word" }}>{r.error}</span>
                    ) : (
                      <span style={{ color: C.blue }}>点开看</span>
                    )}
                  </td>
                </tr>
              ))}
              {!rows.length && !listErr && (
                <tr>
                  <td colSpan={7} style={{ padding: 16, color: C.mute, textAlign: "center" }}>
                    {me.usage && me.usage.tasks === 0
                      ? "你们还没有调用过：把钥匙填进你们那边的配置，发一次请求就会出现在这里。"
                      : "没有符合条件的任务"}
                  </td>
                </tr>
              )}
            </tbody>
          </table>
          <div style={{ marginTop: 8, fontSize: 11, color: C.dim, lineHeight: 1.8 }}>
            点任意一行看这一条的结论（内容就是回调通知里那份）。状态每 10 秒自己更新一次；
            「等待人工」表示这条停在需要你们确认的那一步。
            {Object.keys(counts).length > 0 && (
              <span style={{ marginLeft: 8, color: C.mute }}>
                {`全家状态分布：${Object.entries(counts).map(([k, v]) => `${STATUS_META[k] || k} ${v}`).join(" · ")}`}
              </span>
            )}
          </div>
        </Panel>

        <Panel title="我们这边的联系方式" style={{ marginBottom: 12 }}>
          <div style={{ display: "flex", gap: 24, flexWrap: "wrap" }}>
            <KV k="租户 ID" v={me.tenant_id} mono />
            <KV k="登记时间" v={me.created_at ? `${when(me.created_at)}` : "-"} />
            <KV k="最近一次调用" v={me.last_used_at ? `${ago(me.last_used_at)} · ${when(me.last_used_at)}` : "还没调用过"} />
            {(me.contact || me.note) && <KV k="对接" v={[me.contact, me.note].filter(Boolean).join(" · ")} />}
          </div>
          <div style={{ marginTop: 8, fontSize: 11, color: C.mute, lineHeight: 1.8 }}>
            门户上的账按提交时间统计，和你们那边发起调用的时刻可能有几秒到几分钟的差（排队、重试都会推后写完的时间）。
            要核对某一条任务，报 task_id 就行。
          </div>
        </Panel>
      </div>

      {sel && (
        <TaskLayer
          detail={detail && detail.task_id === sel ? detail : null}
          err={detailErr}
          onClose={() => setSel("")}
        />
      )}
    </div>
  );
}
