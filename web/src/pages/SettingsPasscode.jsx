import { useCallback, useEffect, useState } from "react";
import * as api from "../api.js";
import { Badge, Btn, C, Field, MsgBar, Panel, inputStyle } from "../ui.jsx";

// 登录账号单独一屏：它是「进得来这个后台」这件事本身，和「后台里那些值是多少」不是一回事。
// 叠在配置项后面时，改密码要在九张表底下找；现在它是二级菜单里点得着的一个名字。
//
// 「登录中的设备」也放这一屏：它回答的是同一件事的另一半 —— 除了「谁能进来」，
// 还有「现在谁登着、怎么让某一个人出去」。分开摆就会变成两处各说一半。
//
// 这一屏只管超级管理员账号（能进编排台和设置中心的那些名字）。各家租户自己的登录名在
// 「租户与密钥」那一屏，动作的对象是那家的哪个人，不归这儿。
export default function SettingsPasscode() {
  const [pass, setPass] = useState({ old: "", next: "" });
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState(null);
  // null = 还没读到 / 读失败了。这一格决定按钮写「设置账号」还是「修改密码」，
  // 把「没读到」当成「没设置」会在已有账号的机器上摆出一个留空的原密码框。
  const [passcodeSet, setPasscodeSet] = useState(null);
  // null = 没读到（不显示列表）；数组 = 读到了，空数组就是「只有你一台」。
  const [sessions, setSessions] = useState(null);
  const [ttlSecs, setTtlSecs] = useState(0);
  // 超管账号清单（role=admin）。一家多账号之后「后台口令」这一格变成一整列人，
  // 而加一个能进设置中心的名字这件事，本来就发生在这一屏。
  const [admins, setAdmins] = useState(null);
  const [adding, setAdding] = useState(false);
  const [newAcc, setNewAcc] = useState({ username: "", password: "" });
  // 正在重置密码的那个账号编号；空串 = 没有
  const [resetFor, setResetFor] = useState("");
  const [resetPass, setResetPass] = useState("");

  const reloadAccounts = useCallback(async () => {
    try {
      const r = await api.adminAccounts();
      setAdmins(r.ok ? (r.data.items || []).filter((a) => a.role === "admin") : null);
    } catch {
      setAdmins(null);
    }
  }, []);

  const reloadSessions = useCallback(async () => {
    try {
      const r = await api.adminSessions();
      if (r.ok) {
        setSessions(r.data.items);
        setTtlSecs(r.data.ttl_secs || 0);
      } else {
        setSessions(null);
      }
    } catch {
      setSessions(null);
    }
  }, []);

  const reload = useCallback(async () => {
    try {
      const r = await api.adminSession();
      setPasscodeSet(r.ok ? !!(r.data && r.data.passcode_set) : null);
    } catch {
      setPasscodeSet(null);
    }
    await reloadSessions();
    await reloadAccounts();
  }, [reloadSessions, reloadAccounts]);

  useEffect(() => {
    reload();
  }, [reload]);

  async function change() {
    setBusy(true);
    try {
      const r = await api.adminSetPasscode(pass.old || null, pass.next);
      if (!r.ok) {
        setMsg({ tone: "err", text: r.error || "密码修改被拒" });
      } else {
        setMsg({
          tone: "ok",
          text: r.data.bootstrap
            ? `超管账号「${r.data.username || "?"}」已建好，这一台已自动登录`
            : `「${r.data.username || "当前账号"}」的密码已更新，同一个人的其他 ${r.data.revoked_others || 0} 台设备同时退出`,
        });
        setPass({ old: "", next: "" });
        await reload();
      }
    } finally {
      setBusy(false);
    }
  }

  async function addAdmin() {
    const name = newAcc.username.trim();
    const value = newAcc.password.trim();
    if (!name || value.length < 6) {
      setMsg({ tone: "err", text: "登录名要填，密码至少 6 位" });
      return;
    }
    setBusy(true);
    try {
      const r = await api.adminCreateAccount({
        username: name, password: value, role: "admin",
      });
      if (!r.ok) {
        setMsg({ tone: "err", text: r.error || "开账号失败" });
        return;
      }
      setMsg({ tone: "ok", text: `多了一个能进设置中心的账号「${r.data.username}」` });
      setNewAcc({ username: "", password: "" });
      setAdding(false);
      await reload();
    } finally {
      setBusy(false);
    }
  }

  async function resetAdmin() {
    const value = (resetPass || "").trim();
    if (value.length < 6) {
      setMsg({ tone: "err", text: "密码至少 6 位" });
      return;
    }
    const r = await api.adminPatchAccount(resetFor, { password: value });
    if (!r.ok) {
      setMsg({ tone: "err", text: r.error || "重置失败" });
      return;
    }
    setMsg({ tone: "ok", text: `「${r.data.username}」的密码已重置，他那几台设备当场退出` });
    setResetFor("");
    setResetPass("");
    await reload();
  }

  async function toggleAdmin(a) {
    const r = await api.adminPatchAccount(a.account_id, { enabled: !a.enabled });
    if (!r.ok) {
      setMsg({ tone: "err", text: r.error || "启停用失败" });
      return;
    }
    setMsg({
      tone: "ok",
      text: a.enabled
        ? `「${a.username}」已停用：登不进来，已登着的 ${r.data.revoked_sessions || 0} 台当场退出`
        : `「${a.username}」已重新启用`,
    });
    await reload();
  }

  async function dropAdmin(a) {
    const r = await api.adminDeleteAccount(a.account_id);
    if (!r.ok) {
      setMsg({ tone: "err", text: r.error || "删除失败" });
      return;
    }
    setMsg({ tone: "ok", text: `「${a.username}」已删除` });
    await reload();
  }

  async function revoke(ref) {
    const r = await api.adminRevokeSession(ref);
    if (!r.ok) {
      setMsg({ tone: "err", text: r.error || `撤销 ${ref} 失败` });
      return;
    }
    setMsg({ tone: "ok", text: `已撤销 ${ref}，那一台接下来要重新输密码` });
    await reloadSessions();
  }

  async function quitThis() {
    try {
      await api.adminLogout();
    } catch (e) {
      setMsg({ tone: "err", text: `退出失败：${e.message}` });
      return;
    }
    setMsg({ tone: "ok", text: "这一台已退出，重新进后台要再登一次" });
    await reloadSessions();
  }

  return (
    <div>
      {msg && <MsgBar msg={msg} />}
      <Panel title="我的密码" style={{ marginBottom: 12 }}>
        <div style={{ fontSize: 12, color: C.mute, marginBottom: 10, lineHeight: 1.8 }}>
          改的是<b>当前登录的这个账号</b>的密码 —— 别人的登录、各家租户的账号都不受影响，
          只有你自己另一些设备要重登。库里只存 PBKDF2 加盐哈希，不可回读。
          {passcodeSet !== null && (
            <Badge color={passcodeSet ? C.green : C.amber}>
              {passcodeSet
                ? "当前：已有超管账号"
                : "当前：还没有任何超管账号，这一笔就是首次设置（原密码留空）"}
            </Badge>
          )}
        </div>
        <div style={{ display: "flex", gap: 10, alignItems: "flex-end", flexWrap: "wrap" }}>
          <Field label={`原密码${passcodeSet ? "" : "（首次设置留空）"}`}>
            <input
              type="password"
              value={pass.old}
              onChange={(e) => setPass((p) => ({ ...p, old: e.target.value }))}
              style={{ ...inputStyle, width: 180 }}
            />
          </Field>
          <Field label="新密码（至少 6 位）">
            <input
              type="password"
              value={pass.next}
              onChange={(e) => setPass((p) => ({ ...p, next: e.target.value }))}
              onKeyDown={(e) => e.key === "Enter" && pass.next.length >= 6 && change()}
              style={{ ...inputStyle, width: 180 }}
            />
          </Field>
          <Btn tone="primary" onClick={change} disabled={busy || pass.next.length < 6}>
            {busy ? "处理中…" : passcodeSet ? "修改密码" : "设置账号并进入"}
          </Btn>
        </div>
      </Panel>

      <Panel
        title={`超级管理员账号${admins ? `（${admins.length}）` : ""}`}
        style={{ marginBottom: 12 }}
        right={
          <Btn onClick={() => setAdding((v) => !v)}>{adding ? "收起" : "加一个登录名"}</Btn>
        }
      >
        <div style={{ fontSize: 12, color: C.mute, marginBottom: 10, lineHeight: 1.8 }}>
          一行 = 一个能进编排台与设置中心的人，和各家租户自己的登录名同表不同角色。
          密码只写不读，忘了只能重置 —— 重置只踢掉那一个人自己的设备。最后一个启用的超管
          停不掉、正在用的这个删不掉，否则下一次进来只能靠数据库凭证跑
          <code> scripts/reset_passcode.py</code>。
          {admins === null && <span style={{ color: C.amber }}> 读不到清单：这一屏需要已登录。</span>}
        </div>
        {adding && (
          <div style={{ display: "flex", gap: 10, alignItems: "flex-end", flexWrap: "wrap", marginBottom: 10 }}>
            <Field label="登录名">
              <input
                value={newAcc.username}
                onChange={(e) => setNewAcc((a) => ({ ...a, username: e.target.value }))}
                placeholder="如 ops.zhang"
                style={{ ...inputStyle, width: 180 }}
              />
            </Field>
            <Field label="密码（≥6 位，只写不读）">
              <input
                type="password"
                value={newAcc.password}
                onChange={(e) => setNewAcc((a) => ({ ...a, password: e.target.value }))}
                style={{ ...inputStyle, width: 180 }}
              />
            </Field>
            <Btn tone="primary" onClick={addAdmin} disabled={busy}>开一个</Btn>
          </div>
        )}
        {resetFor && (
          <div style={{ display: "flex", gap: 8, alignItems: "center", marginBottom: 10 }}>
            <input
              type="password"
              value={resetPass}
              onChange={(e) => setResetPass(e.target.value)}
              placeholder="给这个账号设新密码（≥6 位）"
              style={{ ...inputStyle, width: 260 }}
            />
            <Btn tone="primary" onClick={resetAdmin}>保存</Btn>
            <Btn onClick={() => { setResetFor(""); setResetPass(""); }}>取消</Btn>
          </div>
        )}
        {admins && admins.length > 0 && (
          <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 12.5 }}>
            <thead>
              <tr style={{ textAlign: "left", color: C.mute }}>
                {["登录名", "说明", "状态", "登着几台", "最近改动", ""].map((h) => (
                  <th key={h} style={{ padding: "6px 8px", fontWeight: 500 }}>{h}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {admins.map((a) => (
                <tr key={a.account_id} style={{ borderTop: `1px solid ${C.line}` }}>
                  <td style={{ padding: "6px 8px" }}><code>{a.username}</code></td>
                  <td style={{ padding: "6px 8px", color: C.dim }}>{a.display_name || "—"}</td>
                  <td style={{ padding: "6px 8px" }}>
                    <Badge color={a.enabled ? C.green : C.red}>{a.enabled ? "在用" : "已停用"}</Badge>
                  </td>
                  <td style={{ padding: "6px 8px" }}>{a.active_sessions || 0}</td>
                  <td style={{ padding: "6px 8px", color: C.dim }}>
                    {fmt(a.updated_at)}{a.updated_by ? ` · ${a.updated_by}` : ""}
                  </td>
                  <td style={{ padding: "6px 8px", textAlign: "right", whiteSpace: "nowrap" }}>
                    <Btn onClick={() => { setResetFor(a.account_id); setResetPass(""); }}>重置密码</Btn>
                    {" "}
                    <Btn onClick={() => toggleAdmin(a)}>{a.enabled ? "停用" : "启用"}</Btn>
                    {" "}
                    <Btn onClick={() => dropAdmin(a)}>删</Btn>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </Panel>

      <Panel
        title={`登录中的设备${sessions ? `（${sessions.length}）` : ""}`}
        style={{ marginBottom: 12 }}
        right={<Btn onClick={quitThis} title="只退出眼前这一台，别人的登录不受影响">退出这一台</Btn>}
      >
        <div style={{ fontSize: 12, color: C.mute, marginBottom: 10, lineHeight: 1.8 }}>
          一次登录 = <code>flow_admin_sessions</code> 里的一行，行上带着是哪个登录名登的。
          库里只存会话号的 SHA-256，读走也用不了；编号只用来指认是哪一台。
          {ttlSecs > 0 && ` 有效期 ${Math.round(ttlSecs / 3600)} 小时，到期自动要重新登录。`}
          {sessions === null && (
            <span style={{ color: C.amber }}> 读不到列表：这一屏需要已登录。</span>
          )}
        </div>
        {sessions && sessions.length === 0 && (
          <div style={{ fontSize: 12, color: C.mute }}>
            一台都没有 —— 刚才那步退出把这台也退掉了，重新登录后这里会列出它。
          </div>
        )}
        {sessions && sessions.length > 0 && (
          <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 12.5 }}>
            <thead>
              <tr style={{ textAlign: "left", color: C.mute }}>
                {["编号", "登录名", "设备", "来源", "登录时间", "最近使用", "到期", ""].map((h) => (
                  <th key={h} style={{ padding: "6px 8px", fontWeight: 500 }}>{h}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {sessions.map((s) => (
                <tr key={s.ref} style={{ borderTop: `1px solid ${C.line}` }}>
                  <td style={{ padding: "6px 8px" }}>
                    <code>{s.ref}</code>
                    {s.current && (
                      <span style={{ marginLeft: 6 }}>
                        <Badge color={C.green}>这台</Badge>
                      </span>
                    )}
                  </td>
                  <td style={{ padding: "6px 8px" }}>
                    {s.username || "—"}
                    {s.role === "tenant" && (
                      <span style={{ marginLeft: 6, fontSize: 11, color: C.amber }}>租户</span>
                    )}
                  </td>
                  <td
                    style={{
                      padding: "6px 8px", maxWidth: 260, overflow: "hidden",
                      textOverflow: "ellipsis", whiteSpace: "nowrap",
                    }}
                    title={s.ua || ""}
                  >
                    {s.ua || "（没带 UA，多半是脚本或探针）"}
                  </td>
                  <td style={{ padding: "6px 8px" }}>{s.ip || "—"}</td>
                  <td style={{ padding: "6px 8px" }}>{fmt(s.created_at)}</td>
                  <td style={{ padding: "6px 8px" }}>{fmt(s.last_seen_at)}</td>
                  <td style={{ padding: "6px 8px" }}>{fmt(s.expires_at)}</td>
                  <td style={{ padding: "6px 8px", textAlign: "right" }}>
                    <Btn onClick={() => revoke(s.ref)}>撤销</Btn>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </Panel>

      <div style={{ fontSize: 12, color: C.mute, lineHeight: 1.8 }}>
        这道门只管<b>写接口</b>（发钥匙、改配置、重投回调这类）；只读的后台接口
        （任务列表、租户列表）不需要它。登录态不再存在这台浏览器的 localStorage 里，
        而是一枚 HttpOnly cookie —— 前端脚本读不到它，换设备也不需要重新粘什么密钥，
        只要登录名和密码。刷新页面时这一屏会向服务端问一次「这枚 cookie 还认不认」。
      </div>
    </div>
  );
}

// 后端时间一律带 Z 的 ISO（_utc_iso），这里收成一行里看得下的「月-日 时:分」。
function fmt(iso) {
  if (!iso) return "—";
  const m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/.exec(iso);
  return m ? `${m[2]}-${m[3]} ${m[4]}:${m[5]}` : iso;
}
