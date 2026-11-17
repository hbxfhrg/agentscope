import { useCallback, useEffect, useState } from "react";
import * as api from "../api.js";
import { Badge, Btn, C, Field, MsgBar, Panel, inputStyle } from "../ui.jsx";

// 后台口令单独一屏：它是「进得来这个后台」这件事本身，和「后台里那些值是多少」不是一回事。
// 叠在配置项后面时，改口令要在九张表底下找；现在它是二级菜单里点得着的一个名字。
//
// 「登录中的设备」也放这一屏：它回答的是同一件事的另一半 —— 除了「口令是什么」，
// 还有「现在谁拿着口令登进来了、怎么让某一个人出去」。分开摆就会变成两处各说一半。
export default function SettingsPasscode() {
  const [pass, setPass] = useState({ old: "", next: "" });
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState(null);
  // null = 还没读到 / 读失败了。这一格决定按钮写「设置口令」还是「修改口令」，
  // 把「没读到」当成「没设置」会在已有口令的机器上摆出一个留空的原口令框。
  const [passcodeSet, setPasscodeSet] = useState(null);
  // null = 没读到（不显示列表）；数组 = 读到了，空数组就是「只有你一台」。
  const [sessions, setSessions] = useState(null);
  const [ttlSecs, setTtlSecs] = useState(0);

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
  }, [reloadSessions]);

  useEffect(() => {
    reload();
  }, [reload]);

  async function change() {
    setBusy(true);
    try {
      const r = await api.adminSetPasscode(pass.old || null, pass.next);
      if (!r.ok) {
        setMsg({ tone: "err", text: r.error || "口令修改被拒" });
      } else {
        setMsg({
          tone: "ok",
          text: r.data.bootstrap
            ? "后台口令已设置，这一台已自动登录"
            : `后台口令已更新，其他 ${r.data.revoked_others || 0} 台设备的登录同时失效`,
        });
        setPass({ old: "", next: "" });
        await reload();
      }
    } finally {
      setBusy(false);
    }
  }

  async function revoke(ref) {
    const r = await api.adminRevokeSession(ref);
    if (!r.ok) {
      setMsg({ tone: "err", text: r.error || `撤销 ${ref} 失败` });
      return;
    }
    setMsg({ tone: "ok", text: `已撤销 ${ref}，那一台接下来要重新输口令` });
    await reloadSessions();
  }

  async function quitThis() {
    try {
      await api.adminLogout();
    } catch (e) {
      setMsg({ tone: "err", text: `退出失败：${e.message}` });
      return;
    }
    setMsg({ tone: "ok", text: "这一台已退出，重新进后台要再输一次口令" });
    await reloadSessions();
  }

  return (
    <div>
      {msg && <MsgBar msg={msg} />}
      <Panel title="后台口令" style={{ marginBottom: 12 }}>
        <div style={{ fontSize: 12, color: C.mute, marginBottom: 10, lineHeight: 1.8 }}>
          管理接口在 API Key 之外的第二道门。库里只存 PBKDF2 加盐哈希，不可回读；
          忘了或要发给同事，就在这里重新设一个 —— <b>改完除这台外所有人的登录当场失效</b>，
          他们得用新口令重登。
          {passcodeSet !== null && (
            <Badge color={passcodeSet ? C.green : C.amber}>
              {passcodeSet ? "当前：已设置" : "当前：还没设置，这一笔就是首次设置（原口令留空）"}
            </Badge>
          )}
        </div>
        <div style={{ display: "flex", gap: 10, alignItems: "flex-end", flexWrap: "wrap" }}>
          <Field label={`原口令${passcodeSet ? "" : "（首次设置留空）"}`}>
            <input
              type="password"
              value={pass.old}
              onChange={(e) => setPass((p) => ({ ...p, old: e.target.value }))}
              style={{ ...inputStyle, width: 180 }}
            />
          </Field>
          <Field label="新口令（至少 6 位）">
            <input
              type="password"
              value={pass.next}
              onChange={(e) => setPass((p) => ({ ...p, next: e.target.value }))}
              onKeyDown={(e) => e.key === "Enter" && pass.next.length >= 6 && change()}
              style={{ ...inputStyle, width: 180 }}
            />
          </Field>
          <Btn tone="primary" onClick={change} disabled={busy || pass.next.length < 6}>
            {busy ? "处理中…" : passcodeSet ? "修改口令" : "设置口令"}
          </Btn>
        </div>
      </Panel>

      <Panel
        title={`登录中的设备${sessions ? `（${sessions.length}）` : ""}`}
        style={{ marginBottom: 12 }}
        right={<Btn onClick={quitThis} title="只退出眼前这一台，别人的登录不受影响">退出这一台</Btn>}
      >
        <div style={{ fontSize: 12, color: C.mute, marginBottom: 10, lineHeight: 1.8 }}>
          一次登录 = <code>flow_admin_sessions</code> 里的一行。库里只存会话号的
          SHA-256，读走也用不了；编号只用来指认是哪一台。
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
                {["编号", "设备", "来源", "登录时间", "最近使用", "到期", ""].map((h) => (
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
                  <td
                    style={{
                      padding: "6px 8px", maxWidth: 320, overflow: "hidden",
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
        只要口令。刷新页面时这一屏会向服务端问一次「这枚 cookie 还认不认」。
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
