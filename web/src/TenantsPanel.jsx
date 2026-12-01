// 设置页里的「租户与密钥」这一屏：登记一家调用方、发钥匙、看这一家的账、停用、换钥匙。
//
// 为什么单独一个文件而不是长在 SettingsPage 里：SettingsPage 那张表讲的是「配置项吃哪份
// 值」，行是配置项；这一屏的行是**租户**，有它自己的新建、一次性明文、启停用、轮换四种
// 交互。混在一张页里，两边的排序和筛选会互相牵制。
//
// 「明文只显示一次」这件事在这儿是硬约束：库里存的是 SHA-256，连后台都读不回来，所以
// 这一屏没有「查看密钥」按钮可言 —— 发完没复制就只剩「轮换重发」一条路，而轮换会把
// 对方正在用的那把立刻打失效。钥匙区块因此一直摊在页面上，必须自己点「我已保存」。
//
// 表格只读、维护在弹层里（11-25）：以前每一行摊着停用/重置密码/删/加一把/加登录名/
// 改名备注/轮换七八个按钮，两家租户就占满一屏，改一件事要在按钮堆里找那一格。
// 现在行上只剩「编辑」，一家一屏的维护内容进 Layer，和任务运行详情、提示词总览同一层壳。
import { useCallback, useEffect, useState } from "react";
import * as api from "./api.js";
import Layer from "./Layer.jsx";
import { Badge, Btn, C, Field, HelpTip, KB, Panel, T, inputStyle, tokensText, when } from "./ui.jsx";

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

// 弹层里的一节：左边节名（下面直接带数量），右边内容。
// 四节同一个形状，免得「钥匙」那节有一句话、「登录账号」那节没有，读起来像漏了东西。
function Sec({ title, note, children }) {
  return (
    <div className="qc-sec">
      <div className="qc-sl">
        {title}
        {note && <span className="qc-n">{note}</span>}
      </div>
      <div>{children}</div>
    </div>
  );
}

// 一句回执：表上面和弹层里同一个形状。层里做的那一步（发了钥匙、停了某个登录名）
// 回执必须落在层里，落在被遮罩盖住的表面上等于没说。
function Notice({ msg }) {
  if (!msg) return null;
  return (
    <div
      style={{
        marginBottom: T.gap.md,
        padding: "7px 12px",
        borderRadius: 6,
        fontSize: T.body,
        background: msg.tone === "err" ? "#cf222e1a" : "#1a7f371a",
        color: msg.tone === "err" ? C.red : C.green,
        border: `1px solid currentColor`,
      }}
    >
      {msg.text}
    </div>
  );
}

// 刚发出去的那把明文：只显示这一次，所以收走必须由人自己点。
function IssuedBox({ issued, onHide }) {
  return (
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
      <div style={{ fontSize: T.aux, color: C.dim, marginTop: T.gap.xs, lineHeight: 1.8 }}>
        {issued.warning && <div style={{ color: C.red }}>{issued.warning}</div>}
        {issued.usage_note ||
          "换钥匙后对方那边的旧钥匙当场认不出，中间那批请求会 401 —— 先贴新钥匙再重启。"}
        <div style={{ display: "flex", gap: 8, alignItems: "center", marginTop: 6 }}>
          <Btn
            tone="primary"
            onClick={onHide}
            title="确认已经复制走了：收走之后就只剩轮换重发这一条路"
          >
            我已保存，收走
          </Btn>
        </div>
      </div>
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
  // 弹层开在哪一家（tenant_id）：层里的一切动作都对象这一家
  const [layerFor, setLayerFor] = useState("");
  const [editForm, setEditForm] = useState({ name: "", contact: "", note: "" });
  // 层内的三个展开态：同一时刻只有一家在维护，所以不用再按 tenant_id 区分
  const [confirmRotate, setConfirmRotate] = useState(false);
  const [addingKey, setAddingKey] = useState(false);
  const [newKeyLabel, setNewKeyLabel] = useState("");
  const [addingAccount, setAddingAccount] = useState(false);
  const [accName, setAccName] = useState("");
  const [accPass, setAccPass] = useState("");
  // 重置密码针对哪个账号（编号 -> 名字那句回执要说得出是谁）
  const [accForId, setAccForId] = useState("");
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
    setAddingAccount(false);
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

  // 打开弹层时把这一家的当前值抄进编辑格，并清掉上一次的展开态：不清的话看完 A 的
  // 轮换确认，再点 B 的「编辑」，B 一开就挂着一条红色的「确认轮换」。
  function openLayer(rec) {
    setEditForm({ name: rec.name, contact: rec.contact || "", note: rec.note || "" });
    setConfirmRotate(false);
    setAddingKey(false);
    setAddingAccount(false);
    setAccForId("");
    setAccPass("");
    setAccName("");
    setNewKeyLabel("");
    setLayerFor(rec.tenant_id);
  }

  // 一把钥匙一个用途：给 OA 一把、给报表一把、给外包联调一把。
  // 停一把不影响别把 —— 这是这次改成多把的全部理由，共用一把时「怀疑泄露」只能整家轮换，
  // 而轮换会把两边同时打断。
  async function addKey(rec) {
    const data = await run(
      () => api.adminAddTenantKey(rec.tenant_id, newKeyLabel.trim()),
      `${rec.name} 多了一把钥匙，明文只显示这一次`,
    );
    setAddingKey(false);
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
    setConfirmRotate(false);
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
      title={
        <span style={{ display: "inline-flex", alignItems: "center", gap: 7 }}>
          {`租户与密钥（${items.length} 家 · 启用 ${enabledCount}）`}
          <HelpTip title="这一屏的口径">
            <div>谁是调用方看这把钥匙：任务落到库里时记的就是它所属的租户，请求体里的 <code>user_id</code> 不算归属。</div>
            <div>钥匙形态 {snapshot?.key_shape || "qk- + 32 位十六进制"}；库里只存 SHA-256，明文只在发的那一刻回显一次。</div>
            <div>「账目起 / 止」两个日期只管账那几列（按任务的创建时间筛），不改租户清单本身。</div>
            <div>行上只留「编辑」：钥匙、登录名、功能位、改名与停用都在弹层里维护，一次维护一家。</div>
          </HelpTip>
        </span>
      }
      style={{ marginBottom: 12 }}
      right={
        <div style={{ display: "flex", gap: T.gap.sm, alignItems: "center" }}>
          {[["created_from", "账目起"], ["created_to", "止"]].map(([k, label]) => (
            <label
              key={k}
              style={{ display: "flex", alignItems: "center", gap: T.gap.xs, fontSize: T.aux, color: C.mute }}
            >
              {label}
              <input
                type="date"
                value={range[k]}
                min={k === "created_to" ? range.created_from || undefined : undefined}
                max={k === "created_from" ? range.created_to || undefined : undefined}
                onChange={(e) => setBound(k, e.target.value)}
                style={{ ...inputStyle, width: 132, height: T.hSm, fontSize: 12 }}
              />
            </label>
          ))}
          <Btn size="sm" onClick={() => reload()}>重新读取</Btn>
          {/* 门户开在新标签：这一屏正摊着刚发出去的那把明文钥匙，同标签跳走就等于把它冲掉 */}
          <a
            href="#/portal"
            target="_blank"
            rel="noopener noreferrer"
            className="qc-btn qc-btn--ghost qc-btn--sm"
            style={{ textDecoration: "none" }}
            title="用刚开的登录名进租户门户走一遍：那一屏只看得到这一家的数据"
          >
            打开租户门户
          </a>
          <Btn tone="primary" size="sm" onClick={() => setCreating((v) => !v)}>
            {creating ? "收起" : "登记新租户"}
          </Btn>
        </div>
      }
    >
      {/* 明文只显示一次，所以它得长在「刚做过那一步」的地方：层里发的钥匙在层里回显，
          登记新租户那种（没有层开着）才摊在表上面。 */}
      {issued && layerFor !== issued.tenant_id && (
        <IssuedBox issued={issued} onHide={() => setIssued(null)} />
      )}

      <Notice msg={msg} />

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

      {/* 14 列压到 8 列：列少了才敢把行高交给 padding，而不是把 padding 压到 4px 去迁就列数。
          步骤正文并到用量那一格，调的哪个方法并到调用那一格 —— 它们本来就是同一件事的两行。 */}
      <table style={{ width: "100%", borderCollapse: "collapse", fontSize: T.body }}>
        <thead>
          <tr>
            {["租户", "状态", "钥匙 / 登录名", "功能位", "调用 · 成败 · 方法", "耗时 / 用量", "最后使用", "操作"].map((h, i) => (
              <th key={h} className="qc-th" style={i === 7 ? { textAlign: "right" } : undefined}>{h}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {items.map((r) => {
            const u = r.usage || {};
            const tk = tokensText(u);
            const flows = u.flows || [];
            const keys = (r.keys || []).filter((k) => k.status === "enabled");
            const dead = (r.keys || []).length - keys.length;
            const accs = r.accounts || [];
            const defs = (snapshot && snapshot.feature_defs) || [];
            const on = new Set((r.capabilities || "").split(",").map((x) => x.trim()).filter(Boolean));
            const featOn = defs.filter((f) => on.has(f.key));
            const mono = { fontFamily: "Consolas, monospace", fontSize: 12.5 };
            return (
              <tr key={r.tenant_id} className="qc-row">
                <td className="qc-td">
                  <div style={{ fontWeight: 600 }}>{r.name}</div>
                  <div className="qc-aux" style={{ marginTop: 3 }}>
                    {[r.tenant_id, r.contact, r.note].filter(Boolean).join(" · ")}
                  </div>
                </td>
                <td className="qc-td">
                  <Badge color={STATUS_TINT[r.status]}>{STATUS_LABEL[r.status] || r.status}</Badge>
                </td>
                {/* 这一格与右边两格只报「有什么」，不动手：动手的地方在「编辑」那层里。
                    上一版把每把钥匙、每个登录名后面都挂两三个按钮，两家租户的行就顶满一屏。 */}
                <td className="qc-td">
                  <div style={{ display: "flex", flexDirection: "column", gap: 3 }}>
                    {keys.length ? keys.map((k) => (
                      <span key={k.key_id} style={mono} title={k.label ? `用途：${k.label}` : "没写用途"}>
                        {k.key_hint || "—"}
                        {k.label ? <span className="qc-aux"> {k.label}</span> : null}
                      </span>
                    )) : <span className="qc-aux">{`${r.key_hint || "—"}${dead ? `（已停 ${dead}）` : ""}`}</span>}
                    {keys.length && dead > 0 && <span className="qc-aux">另有 {dead} 把已停</span>}
                    <span className="qc-aux">
                      {accs.length
                        ? `登录名 ${accs.length} 个 · ${accs.filter((a) => a.enabled).length} 在用`
                        : "还没开登录名"}
                    </span>
                  </div>
                </td>
                <td className="qc-td">
                  {featOn.length ? (
                    <div style={{ display: "flex", gap: 4, flexWrap: "wrap" }}>
                      {featOn.map((f) => (
                        <Badge key={f.key} color={C.blue} title={f.hint}>{f.label}</Badge>
                      ))}
                    </div>
                  ) : (
                    <span className="qc-aux">未开</span>
                  )}
                </td>
                <td className="qc-td" style={{ fontVariantNumeric: "tabular-nums" }}>
                  <div><b>{u.tasks ?? 0}</b> 条</div>
                  <div className="qc-aux">
                    <span style={{ color: C.green }}>{u.succeeded ?? 0}</span>
                    {" / "}
                    <span style={{ color: u.failed ? C.red : C.mute }}>{u.failed ?? 0}</span>
                    {" · "}
                    {rateText(u.success_rate)}
                  </div>
                  <div style={{ display: "flex", gap: 4, flexWrap: "wrap", marginTop: 4 }}>
                    {flows.length ? flows.map((f) => (
                      <Badge key={f.flow_type} color={C.blue} title={f.flow_type}>{f.name} {f.tasks}</Badge>
                    )) : <span className="qc-aux">还没调过</span>}
                  </div>
                </td>
                {/* 调用次数 + 输入/输出 token：flow_tasks 那四列按家 SUM 出来的。
                    这一格「—」= 这一家的任务里一条都没记过账，不代表没花钱。 */}
                <td className="qc-td" style={{ fontVariantNumeric: "tabular-nums" }}>
                  <div title="这条流程从开始到结束的耗时合计">
                    {u.duration_ms ? `${(u.duration_ms / 1000).toFixed(1)} 秒` : "—"}
                  </div>
                  <div className="qc-aux" title={tk.detail}>{tk.head} · {tk.detail}</div>
                  <div className="qc-aux">
                    {u.step_rows ? `步骤正文 ${KB(u.step_raw_bytes)} / ${KB(u.step_stored_bytes)}` : "步骤正文 —"}
                  </div>
                </td>
                <td className="qc-td">
                  {/* 库里那把钥匙的最近使用时间是 UTC，这里跟「账目起/止」那两个日期框
                      用同一个钟面：「今天用过」和「查不到今天的账」不能同时成立 */}
                  <span className="qc-aux">{r.last_used_at ? when(r.last_used_at) : "没用过"}</span>
                </td>
                <td className="qc-td" style={{ textAlign: "right" }}>
                  <Btn size="sm" onClick={() => openLayer(r)}>编辑</Btn>
                </td>
              </tr>
            );
          })}
          {!items.length && (
            <tr>
              <td colSpan={8} style={{ padding: 14, color: C.mute, textAlign: "center" }}>
                还没有登记任何租户。现在所有任务都在下面那一档「后台/未登记」里。
              </td>
            </tr>
          )}
        </tbody>
      </table>

      {/* 一家的全部维护动作在这一层里：表上那一行只报「有什么」，改哪一样都点进来。
          层壳沿用 Layer（任务运行详情、提示词总览同一份），关闭只有「关闭（ESC）」一条。 */}
      {layerFor && (() => {
        const r = items.find((x) => x.tenant_id === layerFor);
        if (!r) return null;
        const allKeys = r.keys || [];
        const liveKeys = allKeys.filter((k) => k.status === "enabled");
        const accs = r.accounts || [];
        const defs = (snapshot && snapshot.feature_defs) || [];
        const on = new Set((r.capabilities || "").split(",").map((x) => x.trim()).filter(Boolean));
        return (
          <Layer title={`维护「${r.name}」`} onClose={() => setLayerFor("")} width="min(920px, 95vw)">
            <Notice msg={msg} />
            {issued && issued.tenant_id === r.tenant_id && (
              <IssuedBox issued={issued} onHide={() => setIssued(null)} />
            )}

            {/* 参数维护不在这一层里重复一遍：那一屏和平台「配置项」共用同一套格子与判据。
                这里只给一条过去的路，租户号带在地址上，回来还是这一家。 */}
            <div style={{ fontSize: 13, marginBottom: 12 }}>
              <a
                href={`#/settings/tenantcfg?tenant=${encodeURIComponent(r.tenant_id)}`
                  + `&who=${encodeURIComponent(r.name || "")}`}
                style={{ color: C.blue }}
              >
                打开这一家的参数页
              </a>
              <span style={{ color: C.mute }}>
                （模型档位与钥匙、回调地址与验签、判据与事件清单；改这儿只影响「{r.name}」）
              </span>
            </div>

            <Sec title="名称与备注">
              <div style={{ display: "flex", gap: 10, alignItems: "flex-end", flexWrap: "wrap" }}>
                <Field label="名称（列表上认的就是这一格，重名会被拒）">
                  <input
                    value={editForm.name}
                    onChange={(e) => setEditForm((f) => ({ ...f, name: e.target.value }))}
                    style={{ ...inputStyle, width: 200 }}
                  />
                </Field>
                <Field label="对接人">
                  <input
                    value={editForm.contact}
                    onChange={(e) => setEditForm((f) => ({ ...f, contact: e.target.value }))}
                    placeholder="谁在用这把钥匙"
                    style={{ ...inputStyle, width: 170 }}
                  />
                </Field>
                <Field label="备注">
                  <input
                    value={editForm.note}
                    onChange={(e) => setEditForm((f) => ({ ...f, note: e.target.value }))}
                    placeholder="接的哪条流程、什么时候上线"
                    style={{ ...inputStyle, width: 260 }}
                  />
                </Field>
                <Btn
                  tone="primary"
                  size="sm"
                  disabled={busy || !editForm.name.trim()}
                  onClick={() => patch(
                    r.tenant_id,
                    {
                      name: editForm.name.trim(),
                      contact: editForm.contact.trim(),
                      note: editForm.note.trim(),
                    },
                    `${r.name} → ${editForm.name.trim()} 已保存`,
                  )}
                >
                  保存
                </Btn>
              </div>
              <div className="qc-aux" style={{ marginTop: T.gap.sm }}>
                输入框留空是「清空这一格」，不是「不改」—— 三项一起写回，所以名字要连着填。
              </div>
            </Sec>

            <Sec title="这一家的开关" note={STATUS_LABEL[r.status] || r.status}>
              <div className="qc-lrow">
                <Badge color={STATUS_TINT[r.status]}>{STATUS_LABEL[r.status] || r.status}</Badge>
                <span className="qc-aux">
                  停用是这一家所有钥匙一起认不出；老任务的归属还在，账不会跟着消失。
                </span>
                <span className="qc-act">
                  <Btn
                    tone={r.status === "enabled" ? "danger" : "primary"}
                    size="sm"
                    disabled={busy}
                    onClick={() => patch(
                      r.tenant_id,
                      { status: r.status === "enabled" ? "disabled" : "enabled" },
                      r.status === "enabled"
                        ? `${r.name} 已停用：这把钥匙的请求立刻 401，老任务的归属还在`
                        : `${r.name} 已启用`,
                    )}
                  >
                    {r.status === "enabled" ? "停用这一家" : "启用这一家"}
                  </Btn>
                </span>
              </div>
            </Sec>

            <Sec title="钥匙" note={`${liveKeys.length} 在用${allKeys.length - liveKeys.length ? ` · ${allKeys.length - liveKeys.length} 已停` : ""}`}>
              {allKeys.map((k) => (
                <div key={k.key_id} className="qc-lrow">
                  <span style={{ fontFamily: "Consolas, monospace", fontSize: 12.5, color: k.status === "enabled" ? C.text : C.mute }}>
                    {k.key_hint || k.key_id}
                  </span>
                  <span className="qc-aux">{k.label || "没写用途"}</span>
                  <span className="qc-act">
                    {k.status === "enabled" ? (
                      <Btn size="sm" onClick={() => revokeKey(r, k)} title="只停这一把，别把不受影响">停用这把</Btn>
                    ) : (
                      <Badge color={C.red}>已停用</Badge>
                    )}
                  </span>
                </div>
              ))}
              {!allKeys.length && <div className="qc-aux">这把都还没发：{r.key_hint || "—"}</div>}
              <div style={{ display: "flex", gap: T.gap.sm, alignItems: "center", marginTop: T.gap.md, flexWrap: "wrap" }}>
                {addingKey ? (
                  <>
                    <input
                      type="text"
                      autoFocus
                      className="qc-input"
                      value={newKeyLabel}
                      onChange={(e) => setNewKeyLabel(e.target.value)}
                      placeholder="用途，如「报表任务」"
                      style={{ width: 200 }}
                    />
                    <Btn tone="primary" size="sm" disabled={busy} onClick={() => addKey(r)}>发一把</Btn>
                    <Btn size="sm" onClick={() => { setAddingKey(false); setNewKeyLabel(""); }}>取消</Btn>
                  </>
                ) : (
                  <>
                    <Btn size="sm" onClick={() => { setAddingKey(true); setNewKeyLabel(""); }}>加一把</Btn>
                    <Btn size="sm" onClick={() => setConfirmRotate(true)}>轮换钥匙</Btn>
                  </>
                )}
              </div>
              {confirmRotate && (
                <div
                  style={{
                    marginTop: T.gap.sm,
                    padding: "9px 12px",
                    borderRadius: T.gap.xs * 2,
                    fontSize: 12,
                    color: C.amber,
                    background: "#fff8e6",
                    border: `1px solid ${C.amber}55`,
                  }}
                >
                  轮换会把手上这几把立刻打失效，对方还在用旧钥匙的那段请求会全 401。
                  <Btn tone="danger" size="sm" disabled={busy} onClick={() => rotate(r)} style={{ marginLeft: T.gap.sm }}>
                    确认轮换
                  </Btn>
                  <Btn size="sm" onClick={() => setConfirmRotate(false)} style={{ marginLeft: T.gap.xs }}>取消</Btn>
                </div>
              )}
              <div className="qc-aux" style={{ marginTop: T.gap.sm }}>
                一把钥匙一个用途：给 OA 一把、给报表一把，停一把不影响别把。新发的明文只显示这一次，库里只存 SHA-256。
              </div>
            </Sec>

            <Sec title="登录账号" note={`${accs.length} 个`}>
              {!accs.length && <div className="qc-aux">还没开登录名：下面「加登录名」现开一个。</div>}
              {accs.map((a) => (
                <div key={a.account_id} className="qc-lrow">
                  <span style={{ fontFamily: "Consolas, monospace", fontSize: 12.5 }}>{a.username}</span>
                  {a.display_name && <span className="qc-aux">{a.display_name}</span>}
                  <Badge color={a.enabled ? C.green : C.red}>{a.enabled ? "在用" : "已停用"}</Badge>
                  {a.active_sessions > 0 && (
                    <span className="qc-aux" title="这个人现在登着几台设备（含门户）">
                      登着 {a.active_sessions} 台
                    </span>
                  )}
                  <span className="qc-act">
                    <Btn size="sm" onClick={() => { setAccForId(a.account_id); setAccPass(""); }}>重置密码</Btn>
                    <Btn size="sm" onClick={() => toggleAccount(a)}>{a.enabled ? "停用" : "启用"}</Btn>
                    <Btn size="sm" tone="ghost" onClick={() => dropAccount(a)} title="只删这个登录名；这家的钥匙和别的账号不受影响">删除</Btn>
                  </span>
                </div>
              ))}
              {accForId && accs.some((a) => a.account_id === accForId) && (
                <div style={{ display: "flex", gap: T.gap.sm, alignItems: "center", marginTop: T.gap.sm }}>
                  <input
                    type="password"
                    autoFocus
                    className="qc-input"
                    value={accPass}
                    onChange={(e) => setAccPass(e.target.value)}
                    placeholder={`给「${accNameOf(accForId)}」设新密码（≥6 位，只写不读）`}
                    style={{ width: 300 }}
                  />
                  <Btn tone="primary" size="sm" onClick={resetAccountPassword}>保存新密码</Btn>
                  <Btn size="sm" onClick={() => { setAccForId(""); setAccPass(""); }}>取消</Btn>
                </div>
              )}
              <div style={{ display: "flex", gap: T.gap.sm, alignItems: "center", marginTop: T.gap.md, flexWrap: "wrap" }}>
                {addingAccount ? (
                  <>
                    <input
                      type="text"
                      autoFocus
                      className="qc-input"
                      value={accName}
                      onChange={(e) => setAccName(e.target.value)}
                      placeholder="登录名，如 hongshi.ops"
                      style={{ width: 170 }}
                    />
                    <input
                      type="password"
                      className="qc-input"
                      value={accPass}
                      onChange={(e) => setAccPass(e.target.value)}
                      placeholder="密码 ≥6 位"
                      style={{ width: 150 }}
                    />
                    <Btn tone="primary" size="sm" disabled={busy} onClick={() => addAccount(r)}>开一个</Btn>
                    <Btn size="sm" onClick={() => { setAddingAccount(false); setAccName(""); setAccPass(""); }}>取消</Btn>
                  </>
                ) : (
                  <Btn size="sm" onClick={() => { setAddingAccount(true); setAccName(""); setAccPass(""); }}>加登录名</Btn>
                )}
              </div>
              <div className="qc-aux" style={{ marginTop: T.gap.sm }}>
                密码只写不读：这一层永远显示不出那串字符，只能重置。重置后那一个登录名的会话当场失效，别的人和这家的钥匙都不受影响。
              </div>
            </Sec>

            <Sec title="功能位" note={`${defs.filter((f) => on.has(f.key)).length} / ${defs.length} 已开`}>
              {defs.length ? (
                <div style={{ display: "flex", gap: T.gap.lg, flexWrap: "wrap" }}>
                  {defs.map((f) => (
                    <label key={f.key} title={f.hint}
                           style={{ display: "inline-flex", gap: T.gap.sm, alignItems: "center", fontSize: T.body }}>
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
              ) : (
                <span className="qc-aux">后端没给功能位清单</span>
              )}
              <div className="qc-aux" style={{ marginTop: T.gap.sm }}>
                勾了才在那一家的菜单和接口上放开；收回是同时关掉菜单那一格与会口的收权。清单由后端给，这一屏不抄一份位表。
              </div>
            </Sec>
          </Layer>
        );
      })()}

      {un && (
        <div style={{ marginTop: T.gap.md, fontSize: T.body, color: C.dim, lineHeight: 1.8 }}>
          <Badge color={C.mute}>{un.label}</Badge>{" "}
          {un.tasks} 条 · 成功 {un.succeeded} / 失败 {un.failed} · 成功率 {rateText(un.success_rate)} · 模型 {unTk.head}（{unTk.detail}）
          <div className="qc-aux">{un.note}</div>
        </div>
      )}
    </Panel>
  );
}

