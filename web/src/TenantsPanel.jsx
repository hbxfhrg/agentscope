// 设置页里的「租户与密钥」这一屏：登记一家调用方、发钥匙、看这一家的账、停用、换钥匙。
//
// 为什么单独一个文件而不是长在 SettingsPage 里：SettingsPage 那张表讲的是「配置项吃哪份
// 值」，行是配置项；这一屏的行是**租户**，有它自己的新建、一次性明文、启停用、轮换四种
// 交互。混在一张页里，两边的排序和筛选会互相牵制。
//
// 「明文只显示一次」这件事在这儿是硬约束：库里存的是 SHA-256，连后台都读不回来，所以
// 这一屏没有「查看密钥」按钮可言 —— 发完没复制就只剩「轮换重发」一条路，而轮换会把
// 对方正在用的那把立刻打失效。钥匙区块因此一直摊在页面上，必须自己点「我已保存」。
import { Fragment, useCallback, useEffect, useState } from "react";
import * as api from "./api.js";
import { Badge, Btn, C, Field, KB, Panel, inputStyle, tokensText, when } from "./ui.jsx";

const STATUS_TINT = { enabled: C.green, disabled: C.red };
const STATUS_LABEL = { enabled: "启用中", disabled: "已停用" };

// 一次任务 9~19 步，一屏表格塞不下这么多列；这几格是「谁调的、调的哪个方法、量多大、
// 花了多少模型」的直接回答，剩下的账（步骤字节）挂在鼠标提示里。
function rateText(rate) {
  // null = 一条都没跑到终态。印成 0% 会被读成「全失败」
  if (rate == null) return "尚无终态";
  return `${(rate * 100).toFixed(1)}%`;
}

function CopyBox({ text, label }) {
  const [copied, setCopied] = useState(false);
  async function copy() {
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      // 非 https 或浏览器不给剪贴板权限时还得能带走：退回老办法
      const ta = document.createElement("textarea");
      ta.value = text;
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      document.body.removeChild(ta);
    }
    setCopied(true);
    setTimeout(() => setCopied(false), 1500);
  }
  return (
    <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
      <code
        style={{
          fontFamily: "Consolas, monospace",
          fontSize: 13,
          background: "#fff",
          border: `1px solid ${C.amber}80`,
          borderRadius: 6,
          padding: "6px 10px",
          wordBreak: "break-all",
          color: C.text,
        }}
      >
        {text}
      </code>
      <Btn onClick={copy}>{copied ? "已复制 ✓" : "复制"}</Btn>
      <span style={{ fontSize: 11, color: C.dim }}>{label}</span>
    </div>
  );
}

export default function TenantsPanel() {
  const [snapshot, setSnapshot] = useState(null);
  const [range, setRange] = useState({ created_from: "", created_to: "" });
  const [creating, setCreating] = useState(false);
  const [form, setForm] = useState({ name: "", contact: "", note: "", login: "", pass: "" });
  // 刚发出去/换出来的那把钥匙：只在页面上摊着，点「我已保存」才收走
  const [issued, setIssued] = useState(null);
  const [editing, setEditing] = useState("");
  const [editForm, setEditForm] = useState({ name: "", contact: "", note: "" });
  const [confirmRotate, setConfirmRotate] = useState("");
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState(null);

  const reload = useCallback(async (r) => {
    const res = await api.adminTenants(
      Object.fromEntries(Object.entries(r || range).filter(([, v]) => v)),
    );
    if (!res.ok) {
      setMsg({ tone: "err", text: res.error || "租户列表读取失败" });
      return;
    }
    setSnapshot(res.data);
  }, [range]);

  useEffect(() => {
    reload();
    // 只跑挂载那一次：区间变化由改日期时那一下显式 reload，不然打一个字发一次请求
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  function setBound(key, value) {
    const next = { ...range, [key]: value };
    // 止比起早是个空区间，接口会当场拒；就地跟着挪另一头，别让人对着空列表猜
    if (key === "created_from" && value && next.created_to && value > next.created_to) {
      next.created_to = value;
    }
    if (key === "created_to" && value && next.created_from && value < next.created_from) {
      next.created_from = value;
    }
    setRange(next);
    reload(next);
  }

  async function run(fn, okText) {
    setBusy(true);
    try {
      const r = await fn();
      if (!r.ok) {
        setMsg({ tone: "err", text: r.error || "操作失败" });
        return null;
      }
      setMsg({ tone: "ok", text: okText });
      return r.data;
    } finally {
      setBusy(false);
    }
  }

  async function create() {
    const name = form.name.trim();
    if (!name) {
      setMsg({ tone: "err", text: "名字不能空着：列表上认的就是这一格" });
      return;
    }
    if (form.pass.trim() && form.pass.trim().length < 6) {
      setMsg({ tone: "err", text: "首个密码至少 6 位，或留空只发钥匙" });
      return;
    }
    const data = await run(
      () => api.adminCreateTenant({
        name,
        contact: form.contact.trim(),
        note: form.note.trim(),
        admin_username: form.login.trim(),
        admin_passcode: form.pass.trim(),
      }),
      `${name} 已登记`,
    );
    if (!data) return;
    setIssued({
      name,
      tenant_id: data.tenant_id,
      api_key: data.api_key,
      once: data.once,
      usage_note: data.usage_note,
    });
    if (data.account_error) {
      setMsg({ tone: "err", text: `${data.account_error}（钥匙已经发出去了，登录名可在列表里补开）` });
    }
    setForm({ name: "", contact: "", note: "", login: "", pass: "" });
    setCreating(false);
    reload();
  }

  async function patch(tenantId, body, okText) {
    const data = await run(() => api.adminPatchTenant(tenantId, body), okText);
    if (data) reload();
  }

  // 登录账号：密码只写不读 —— 这一屏永远拿不到也显示不出那串字符，只能重置。
  // 和密钥、超管口令同一口径，理由也一样：能读出来就等于把哈希换成了明文仓库。
  // 一家可以有多个登录名，动作的对象因此是「哪个账号」而不是「哪一家」。
  async function addAccount(rec) {
    const name = accName.trim();
    const value = (accPass || "").trim();
    if (!name || value.length < 6) {
      setMsg({ tone: "err", text: "登录名要填，密码至少 6 位" });
      return;
    }
    const data = await run(
      () => api.adminCreateAccount({
        username: name, password: value, role: "tenant", tenant_id: rec.tenant_id,
      }),
      `${rec.name} 多了登录名「${name}」，门户和后台都用它登`,
    );
    setAccFor("");
    setAccName("");
    setAccPass("");
    if (data) reload();
  }

  async function resetAccountPassword() {
    const value = (accPass || "").trim();
    if (value.length < 6) {
      setMsg({ tone: "err", text: "密码至少 6 位" });
      return;
    }
    const data = await run(
      () => api.adminPatchAccount(accForId, { password: value }),
      `「${accNameOf(accForId)}」的密码已重置，他那边要重新登一次（这家的钥匙和别人的账号都不受影响）`,
    );
    setAccForId("");
    setAccPass("");
    if (data) reload();
  }

  async function toggleAccount(a) {
    const data = await run(
      () => api.adminPatchAccount(a.account_id, { enabled: !a.enabled }),
      a.enabled
        ? `「${a.username}」已停用：登不进来，已经登着的那几台当场退出；密码留着，重新启用就能登`
        : `「${a.username}」已重新启用`,
    );
    if (data) reload();
  }

  async function dropAccount(a) {
    const data = await run(
      () => api.adminDeleteAccount(a.account_id),
      `「${a.username}」已删除；这一家的密钥和别的登录名照旧能用`,
    );
    if (data) reload();
  }

  // 勾一格功能位 = PATCH 这一家的 capabilities（整串重发，后端负责规范化与丢弃未知位）。
  // 为什么不是「一位一次请求」：位是一列逗号串，一次只改一格会写出两次覆盖同一列的竞态。
  async function toggleFeature(rec, key, onNow) {
    const defs = (snapshot && snapshot.feature_defs) || [];
    const cur = new Set((rec.capabilities || "").split(",").map((x) => x.trim()).filter(Boolean));
    if (onNow) cur.add(key); else cur.delete(key);
    const next = defs.filter((f) => cur.has(f.key)).map((f) => f.key).join(",");
    const data = await run(
      () => api.adminPatchTenant(rec.tenant_id, { capabilities: next }),
      onNow
        ? `「${rec.name}」已开放 ${key}：他们的登录名刷新后能看到那一格菜单`
        : `「${rec.name}」的 ${key} 已收回：那一格菜单与会口的收权同时关掉`,
    );
    if (data) reload();
  }

  const tidName = (tid) => {
    const hit = ((snapshot && snapshot.items) || []).find((r) => r.tenant_id === tid);
    return hit ? hit.name : tid;
  };

  // 一把钥匙一个用途：给 OA 一把、给报表一把、给外包联调一把。
  // 停一把不影响别把 —— 这是这次改成多把的全部理由，共用一把时「怀疑泄露」只能整家轮换，
  // 而轮换会把两边同时打断。
  async function addKey(rec) {
    const data = await run(
      () => api.adminAddTenantKey(rec.tenant_id, newKeyLabel.trim()),
      `${rec.name} 多了一把钥匙，明文只显示这一次`,
    );
    setNewKeyFor("");
    if (!data) return;
    setIssued({
      name: `${rec.name}（${data.label || "未写用途"}）`,
      tenant_id: rec.tenant_id,
      api_key: data.api_key,
      once: data.once,
      warning: "关掉这一块就再也看不到；忘了只能再发一把或停用这把",
    });
    setNewKeyLabel("");
    reload();
  }

  async function revokeKey(rec, k) {
    const data = await run(
      () => api.adminRevokeTenantKey(rec.tenant_id, k.key_id),
      `已停用 ${k.key_hint || k.key_id}，这把钥匙现在调用会 401，别的不受影响`,
    );
    if (data) reload();
  }

  async function rotate(rec) {
    const data = await run(
      () => api.adminRotateTenantKey(rec.tenant_id),
      `${rec.name} 的钥匙已换新的`,
    );
    setConfirmRotate("");
    if (!data) return;
    setIssued({
      name: rec.name,
      tenant_id: rec.tenant_id,
      api_key: data.api_key,
      once: data.once,
      warning: data.warning,
    });
    reload();
  }

  const [accFor, setAccFor] = useState("");
  const [accForId, setAccForId] = useState("");
  const [accName, setAccName] = useState("");
  const [accPass, setAccPass] = useState("");
  const [newKeyFor, setNewKeyFor] = useState("");
  const [newKeyLabel, setNewKeyLabel] = useState("");
  const items = (snapshot && snapshot.items) || [];
  // 账号编号 -> 登录名：那句「重置了谁的密码」要说得出名字，不能只报 ac_xxx
  const allAccounts = items.flatMap((r) => r.accounts || []);
  const accNameOf = (id) => {
    const hit = allAccounts.find((a) => a.account_id === id);
    return hit ? hit.username : id;
  };
  const un = snapshot && snapshot.unassigned;
  const unTk = tokensText(un);
  const enabledCount = items.filter((r) => r.status === "enabled").length;

  return (
    <Panel
      title={`租户与密钥（${items.length} 家 · 启用 ${enabledCount}）`}
      style={{ marginBottom: 12 }}
      right={
        <div style={{ display: "flex", gap: 6, alignItems: "center" }}>
          {[["created_from", "账目起"], ["created_to", "止"]].map(([k, label]) => (
            <label
              key={k}
              style={{ display: "flex", alignItems: "center", gap: 4, fontSize: 11, color: C.mute }}
            >
              {label}
              <input
                type="date"
                value={range[k]}
                min={k === "created_to" ? range.created_from || undefined : undefined}
                max={k === "created_from" ? range.created_to || undefined : undefined}
                onChange={(e) => setBound(k, e.target.value)}
                style={{ ...inputStyle, width: 132, fontSize: 12 }}
              />
            </label>
          ))}
          <Btn onClick={() => reload()}>重新读取</Btn>
          {/* 门户开在新标签：这一屏正摊着刚发出去的那把明文钥匙，同标签跳走就等于把它冲掉 */}
          <a
            href="#/portal"
            target="_blank"
            rel="noopener noreferrer"
            style={{
              fontSize: 12,
              color: C.blue,
              border: `1px solid ${C.blue}`,
              borderRadius: 6,
              padding: "5px 10px",
              textDecoration: "none",
            }}
            title="用刚开的登录名进租户门户走一遍：那一屏只看得到这一家的数据"
          >
            打开租户门户
          </a>
          <Btn tone="primary" onClick={() => setCreating((v) => !v)}>
            {creating ? "收起" : "登记新租户"}
          </Btn>
        </div>
      }
    >
      <div style={{ fontSize: 12, color: C.mute, marginBottom: 10, lineHeight: 1.8 }}>
        谁是调用方看这把钥匙：任务落到库里时记的就是它所属的租户，请求体里的 user_id 不算归属。
        钥匙形态 {snapshot?.key_shape || "qk- + 32 位十六进制"}；库里只存 SHA-256，明文只在发的那一刻回显一次。
        这两个日期只管「账」那几列（按任务的创建时间筛），不改租户清单本身。
      </div>

      {msg && (
        <div
          style={{
            marginBottom: 10,
            padding: "6px 10px",
            borderRadius: 6,
            fontSize: 12,
            background: msg.tone === "err" ? "#cf222e1a" : "#1a7f371a",
            color: msg.tone === "err" ? C.red : C.green,
            border: `1px solid currentColor`,
          }}
        >
          {msg.text}
        </div>
      )}

      {issued && (
        <div
          style={{
            marginBottom: 12,
            padding: "10px 12px",
            borderRadius: 8,
            background: "#fff8e6",
            border: `1px solid ${C.amber}`,
          }}
        >
          <div style={{ fontSize: 13, fontWeight: 600, marginBottom: 6 }}>
            {`发给「${issued.name}」的钥匙（${issued.tenant_id}）`}
          </div>
          <CopyBox text={issued.api_key} label="贴进对方配置即生效；这一屏关掉就再也读不回来" />
          <div style={{ fontSize: 11, color: C.dim, marginTop: 6, lineHeight: 1.8 }}>
            {issued.warning && <div style={{ color: C.red }}>{issued.warning}</div>}
            {issued.usage_note ||
              "换钥匙后对方那边的旧钥匙当场认不出，中间那批请求会 401 —— 先贴新钥匙再重启。"}
            <div style={{ display: "flex", gap: 8, alignItems: "center", marginTop: 6 }}>
              <Btn
                tone="primary"
                onClick={() => setIssued(null)}
                title="确认已经复制走了：收走之后就只剩轮换重发这一条路"
              >
                我已保存，收走
              </Btn>
            </div>
          </div>
        </div>
      )}

      {creating && (
        <div
          style={{
            marginBottom: 12,
            padding: 10,
            border: `1px dashed ${C.blue}60`,
            borderRadius: 8,
            display: "flex",
            gap: 10,
            alignItems: "flex-end",
            flexWrap: "wrap",
          }}
        >
          <Field label="名称（列表上认的就是这一格，重名会被拒）">
            <input
              value={form.name}
              onChange={(e) => setForm((f) => ({ ...f, name: e.target.value }))}
              placeholder="如：宏视科技"
              style={{ ...inputStyle, width: 180 }}
            />
          </Field>
          <Field label="对接人（可选）">
            <input
              value={form.contact}
              onChange={(e) => setForm((f) => ({ ...f, contact: e.target.value }))}
              placeholder="谁在用这把钥匙"
              style={{ ...inputStyle, width: 160 }}
            />
          </Field>
          <Field label="备注（可选）">
            <input
              value={form.note}
              onChange={(e) => setForm((f) => ({ ...f, note: e.target.value }))}
              placeholder="接的哪条流程、什么时候上线"
              style={{ ...inputStyle, width: 220 }}
            />
          </Field>
          <Field label="首个登录名（可选，留空按租户名现取一个）">
            <input
              value={form.login}
              onChange={(e) => setForm((f) => ({ ...f, login: e.target.value }))}
              placeholder="如 hongshi.ops"
              style={{ ...inputStyle, width: 160 }}
            />
          </Field>
          <Field label="首个密码（可选，≥6 位；只写不读）">
            <input
              type="password"
              value={form.pass}
              onChange={(e) => setForm((f) => ({ ...f, pass: e.target.value }))}
              placeholder="留空就只发钥匙，不开登录名"
              style={{ ...inputStyle, width: 180 }}
            />
          </Field>
          <Btn tone="primary" onClick={create} disabled={busy}>
            {busy ? "处理中…" : "登记并发钥匙"}
          </Btn>
        </div>
      )}

      <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 12.5 }}>
        <thead>
          <tr style={{ textAlign: "left", color: C.dim, fontSize: 12 }}>
            {[
              "租户", "状态", "钥匙（可多把）", "登录账号（可多个）", "功能位", "调用条数", "成功/失败", "成功率",
              "执行耗时", "模型用量", "步骤正文", "调的哪个方法", "最后使用", "操作",
            ].map((h) => (
              <th key={h} style={{ padding: "5px 4px", borderBottom: `1px solid ${C.line}`, whiteSpace: "nowrap" }}>
                {h}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {items.map((r) => {
            const u = r.usage || {};
            const tk = tokensText(u);
            const flows = u.flows || [];
            const isEditing = editing === r.tenant_id;
            return (
              <Fragment key={r.tenant_id}>
                <tr style={{ borderTop: `1px solid ${C.line}` }}>
                  <td style={{ padding: "6px 4px" }}>
                    <div style={{ fontWeight: 600 }}>{r.name}</div>
                    <div style={{ fontSize: 11, color: C.mute, fontFamily: "Consolas, monospace" }}>
                      {r.tenant_id}
                    </div>
                    {(r.contact || r.note) && !isEditing && (
                      <div style={{ fontSize: 11, color: C.dim, marginTop: 2 }}>
                        {[r.contact, r.note].filter(Boolean).join(" · ")}
                      </div>
                    )}
                  </td>
                  <td>
                    <Badge color={STATUS_TINT[r.status]}>{STATUS_LABEL[r.status] || r.status}</Badge>
                  </td>
                  <td style={{ fontFamily: "Consolas, monospace", color: C.dim }}>
                    {(() => {
                      const keys = (r.keys || []).filter((k) => k.status === "enabled");
                      const dead = (r.keys || []).filter((k) => k.status !== "enabled").length;
                      if (!keys.length) return r.key_hint || "—";
                      return (
                        <div style={{ display: "flex", flexDirection: "column", gap: 3 }}>
                          {keys.map((k) => (
                            <span key={k.key_id} style={{ display: "inline-flex", gap: 5, alignItems: "center" }}>
                              <span title={k.label ? `用途：${k.label}` : "没写用途"}>
                                {k.key_hint || "—"}
                              </span>
                              <span style={{ fontSize: 11, color: C.mute }}>{k.label || ""}</span>
                              <Btn onClick={() => revokeKey(r, k)} title="只停这一把，别把不受影响">
                                停用
                              </Btn>
                            </span>
                          ))}
                          {newKeyFor === r.tenant_id ? (
                            <span style={{ display: "inline-flex", gap: 4, alignItems: "center" }}>
                              <input
                                type="text"
                                value={newKeyLabel}
                                onChange={(e) => setNewKeyLabel(e.target.value)}
                                placeholder="用途，如「报表任务」"
                                style={{ width: 130, padding: "2px 6px", border: `1px solid ${C.line}`, borderRadius: 5 }}
                              />
                              <Btn tone="primary" onClick={() => addKey(r)}>发一把</Btn>
                              <Btn onClick={() => setNewKeyFor("")}>取消</Btn>
                            </span>
                          ) : (
                            <Btn onClick={() => { setNewKeyFor(r.tenant_id); setNewKeyLabel(""); }}>
                              加一把{dead ? `（已停 ${dead}）` : ""}
                            </Btn>
                          )}
                        </div>
                      );
                    })()}
                  </td>
                  <td>
                    {(() => {
                      // 每一个状态都要有动作，包括「一个都还没开」：上一版只在已设时给按钮，
                      // 结果宏视那家屏幕上只有一个「未设」徽章 —— 想设置的人没有入口，
                      // 只能去 curl，而这一格本来就是给超管在界面上办的。
                      const accs = r.accounts || [];
                      return (
                        <div style={{ display: "flex", flexDirection: "column", gap: 3 }}>
                          {!accs.length && (
                            <span style={{ fontSize: 11, color: C.mute }}>还没开登录名</span>
                          )}
                          {accs.map((a) => (
                            <span key={a.account_id} style={{ display: "inline-flex", gap: 5, alignItems: "center" }}>
                              <code title={a.display_name || ""}>{a.username}</code>
                              <Badge color={a.enabled ? C.green : C.red}>
                                {a.enabled ? "在用" : "已停用"}
                              </Badge>
                              {a.active_sessions > 0 && (
                                <span style={{ fontSize: 11, color: C.mute }}
                                      title="这个人现在登着几台设备（含门户）">
                                  登着 {a.active_sessions} 台
                                </span>
                              )}
                              <Btn onClick={() => { setAccForId(a.account_id); setAccPass(""); }}>
                                重置密码
                              </Btn>
                              <Btn onClick={() => toggleAccount(a)}>{a.enabled ? "停用" : "启用"}</Btn>
                              <Btn onClick={() => dropAccount(a)} title="只删这个登录名；这家的钥匙和别的账号不受影响">
                                删
                              </Btn>
                            </span>
                          ))}
                          {accFor === r.tenant_id ? (
                            <span style={{ display: "inline-flex", gap: 4, alignItems: "center" }}>
                              <input
                                type="text"
                                value={accName}
                                onChange={(e) => setAccName(e.target.value)}
                                placeholder="登录名，如 hongshi.ops"
                                style={{ width: 140, padding: "2px 6px", border: `1px solid ${C.line}`, borderRadius: 5 }}
                              />
                              <input
                                type="password"
                                value={accPass}
                                onChange={(e) => setAccPass(e.target.value)}
                                placeholder="密码 ≥6 位"
                                style={{ width: 120, padding: "2px 6px", border: `1px solid ${C.line}`, borderRadius: 5 }}
                              />
                              <Btn tone="primary" onClick={() => addAccount(r)} disabled={busy}>开一个</Btn>
                              <Btn onClick={() => { setAccFor(""); setAccName(""); setAccPass(""); }}>取消</Btn>
                            </span>
                          ) : (
                            <Btn onClick={() => { setAccFor(r.tenant_id); setAccName(""); setAccPass(""); }}>
                              加登录名
                            </Btn>
                          )}
                        </div>
                      );
                    })()}
                  </td>
                  <td>
                    {(() => {
                      // 功能位：这一家能用哪几格控制台。清单和已勾状态都由后端给
                      // （feature_defs / capabilities），前端一份 key 表都不抄 —— 抄的那份
                      // 迟早和 common/tenant_features.py 漂开，出现「界面上有这一格、
                      // 后端不认识」那种勾了也没用的位。
                      const defs = (snapshot && snapshot.feature_defs) || [];
                      const on = new Set((r.capabilities || "").split(",").map((x) => x.trim()).filter(Boolean));
                      if (!defs.length) return <span style={{ fontSize: 11, color: C.mute }}>—</span>;
                      return (
                        <div style={{ display: "flex", flexDirection: "column", gap: 3 }}>
                          {defs.map((f) => (
                            <label key={f.key} title={f.hint}
                                   style={{ display: "inline-flex", gap: 5, alignItems: "center", fontSize: 12 }}>
                              <input
                                type="checkbox"
                                checked={on.has(f.key)}
                                disabled={busy}
                                onChange={(e) => toggleFeature(r, f.key, e.target.checked)}
                              />
                              <span style={{ color: on.has(f.key) ? C.text : C.mute }}>{f.label}</span>
                            </label>
                          ))}
                        </div>
                      );
                    })()}
                  </td>
                  <td style={{ fontVariantNumeric: "tabular-nums" }}>{u.tasks ?? 0}</td>
                  <td style={{ fontVariantNumeric: "tabular-nums" }}>
                    <span style={{ color: C.green }}>{u.succeeded ?? 0}</span>
                    {" / "}
                    <span style={{ color: u.failed ? C.red : C.mute }}>{u.failed ?? 0}</span>
                  </td>
                  <td>{rateText(u.success_rate)}</td>
                  <td title="这条流程从开始到结束的耗时合计">
                    {u.duration_ms ? `${(u.duration_ms / 1000).toFixed(1)} 秒` : "-"}
                  </td>
                  {/* 调用次数 + 输入/输出 token：flow_tasks 那四列按家 SUM 出来的。
                      这一列「—」= 这一家的任务里一条都没记过账，不代表没花钱。 */}
                  <td style={{ fontVariantNumeric: "tabular-nums" }} title={tk.detail}>
                    {tk.head}
                  </td>
                  <td title="步骤表里这一家存下的正文：原始 / 压缩后">
                    {u.step_rows ? `${KB(u.step_raw_bytes)} / ${KB(u.step_stored_bytes)}` : "-"}
                  </td>
                  <td style={{ maxWidth: 200 }}>
                    {flows.length ? (
                      flows.map((f) => (
                        <Badge key={f.flow_type} color={C.blue} title={f.flow_type} >
                          {f.name} {f.tasks}
                        </Badge>
                      ))
                    ) : (
                      <span style={{ color: C.mute }}>还没调过</span>
                    )}
                  </td>
                  <td style={{ color: C.dim }}>
                    {/* 库里那把钥匙的最近使用时间是 UTC，这里跟「账目起/止」那两个日期框
                        用同一个钟面：「今天用过」和「查不到今天的账」不能同时成立 */}
                    {r.last_used_at ? when(r.last_used_at) : "没用过"}
                  </td>
                  <td>
                    <div style={{ display: "flex", gap: 4, flexWrap: "wrap" }}>
                      <Btn
                        onClick={() => {
                          setEditing(isEditing ? "" : r.tenant_id);
                          setEditForm({ name: r.name, contact: r.contact || "", note: r.note || "" });
                        }}
                      >
                        {isEditing ? "收起" : "改名/备注"}
                      </Btn>
                      <Btn
                        tone={r.status === "enabled" ? "danger" : "primary"}
                        disabled={busy}
                        onClick={() =>
                          patch(
                            r.tenant_id,
                            { status: r.status === "enabled" ? "disabled" : "enabled" },
                            r.status === "enabled"
                              ? `${r.name} 已停用：这把钥匙的请求立刻 401，老任务的归属还在`
                              : `${r.name} 已启用`,
                          )
                        }
                      >
                        {r.status === "enabled" ? "停用" : "启用"}
                      </Btn>
                      <Btn onClick={() => setConfirmRotate(confirmRotate === r.tenant_id ? "" : r.tenant_id)}>
                        轮换钥匙
                      </Btn>
                    </div>
                  </td>
                </tr>
                {accForId && (r.accounts || []).some((a) => a.account_id === accForId) && (
                  <tr>
                    <td colSpan={14} style={{ padding: "6px 8px", background: "#f7fbff" }}>
                      <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
                        <input
                          type="password"
                          value={accPass}
                          onChange={(e) => setAccPass(e.target.value)}
                          placeholder={`给「${accNameOf(accForId)}」设新密码（≥6 位，只写不读）`}
                          style={{ flex: 1, padding: "5px 8px", border: `1px solid ${C.line}`, borderRadius: 6 }}
                        />
                        <Btn tone="primary" onClick={resetAccountPassword}>保存</Btn>
                        <Btn onClick={() => { setAccForId(""); setAccPass(""); }}>取消</Btn>
                        <span style={{ fontSize: 11, color: C.mute }}>
                          保存后这一个登录名的登录会话当场失效；这一家的 qk- 钥匙和别人的账号都不受影响
                        </span>
                      </div>
                    </td>
                  </tr>
                )}

                {isEditing && (
                  <tr style={{ background: "#f6f8fa" }}>
                    <td colSpan={14} style={{ padding: "8px 6px" }}>
                      <div style={{ display: "flex", gap: 10, alignItems: "flex-end", flexWrap: "wrap" }}>
                        <Field label="名称">
                          <input
                            value={editForm.name}
                            onChange={(e) => setEditForm((f) => ({ ...f, name: e.target.value }))}
                            style={{ ...inputStyle, width: 180 }}
                          />
                        </Field>
                        <Field label="对接人（清空就留空）">
                          <input
                            value={editForm.contact}
                            onChange={(e) => setEditForm((f) => ({ ...f, contact: e.target.value }))}
                            style={{ ...inputStyle, width: 160 }}
                          />
                        </Field>
                        <Field label="备注">
                          <input
                            value={editForm.note}
                            onChange={(e) => setEditForm((f) => ({ ...f, note: e.target.value }))}
                            style={{ ...inputStyle, width: 260 }}
                          />
                        </Field>
                        <Btn
                          tone="primary"
                          disabled={busy || !editForm.name.trim()}
                          onClick={async () => {
                            const ok = await patch(
                              r.tenant_id,
                              {
                                name: editForm.name.trim(),
                                contact: editForm.contact.trim(),
                                note: editForm.note.trim(),
                              },
                              `${r.name} → ${editForm.name.trim()} 已保存`,
                            );
                            if (ok) setEditing("");
                          }}
                        >
                          保存这一家
                        </Btn>
                        <span style={{ fontSize: 11, color: C.mute }}>
                          输入框留空是「清空这一格」，不是「不改」—— 三项一起写回，所以名字要连着填
                        </span>
                      </div>
                    </td>
                  </tr>
                )}
                {confirmRotate === r.tenant_id && (
                  <tr style={{ background: "#fff8e6" }}>
                    <td colSpan={14} style={{ padding: "8px 6px", fontSize: 12 }}>
                      <b style={{ color: C.red }}>轮换会把这把钥匙立刻打失效。</b>
                      {" 对方还在用旧钥匙的那段请求会全 401；新明文只在点完之后显示一次。"}
                      <div style={{ display: "flex", gap: 8, marginTop: 6 }}>
                        <Btn tone="danger" disabled={busy} onClick={() => rotate(r)}>
                          确认轮换
                        </Btn>
                        <Btn onClick={() => setConfirmRotate("")}>取消</Btn>
                      </div>
                    </td>
                  </tr>
                )}
              </Fragment>
            );
          })}
          {!items.length && (
            <tr>
              <td colSpan={14} style={{ padding: 14, color: C.mute, textAlign: "center" }}>
                还没有登记任何租户。现在所有任务都在下面那一档「后台/未登记」里。
              </td>
            </tr>
          )}
        </tbody>
      </table>

      {un && (
        <div style={{ marginTop: 10, fontSize: 12, color: C.dim, lineHeight: 1.8 }}>
          <Badge color={C.mute}>{un.label}</Badge>{" "}
          {`${un.tasks} 条 · 成功 ${un.succeeded} / 失败 ${un.failed} · 成功率 ${rateText(un.success_rate)} · 模型 ${unTk.head}（${unTk.detail}）`}
          <div style={{ fontSize: 11, color: C.mute }}>{un.note}</div>
        </div>
      )}
    </Panel>
  );
}

