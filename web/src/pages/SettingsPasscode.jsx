import { useCallback, useEffect, useState } from "react";
import * as api from "../api.js";
import { Badge, Btn, C, Field, MsgBar, Panel, inputStyle } from "../ui.jsx";

// 后台口令单独一屏：它是「进得来这个后台」这件事本身，和「后台里那些值是多少」不是一回事。
// 叠在配置项后面时，改口令要在九张表底下找；现在它是二级菜单里点得着的一个名字。
export default function SettingsPasscode() {
  const [pass, setPass] = useState({ old: "", next: "" });
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState(null);
  // null = 还没读到 / 读失败了。这一格决定按钮写「设置口令」还是「修改口令」，
  // 把「没读到」当成「没设置」会在已有口令的机器上摆出一个留空的原口令框。
  const [passcodeSet, setPasscodeSet] = useState(null);

  const reload = useCallback(async () => {
    try {
      const r = await api.adminSession();
      setPasscodeSet(r.ok ? !!(r.data && r.data.passcode_set) : null);
    } catch {
      setPasscodeSet(null);
    }
  }, []);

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
        api.setAdminToken(r.data.token, r.data.expires_at);
        setMsg({
          tone: "ok",
          text: r.data.bootstrap
            ? "后台口令已设置，已自动登录（这台浏览器接下来不用再登一次）"
            : "后台口令已更新，新 token 已换到本机",
        });
        setPass({ old: "", next: "" });
        await reload();
      }
    } finally {
      setBusy(false);
    }
  }

  return (
    <div>
      {msg && <MsgBar msg={msg} />}
      <Panel title="后台口令" style={{ marginBottom: 12 }}>
        <div style={{ fontSize: 12, color: C.mute, marginBottom: 10, lineHeight: 1.8 }}>
          管理接口在 API Key 之外的第二道门。库里只存 PBKDF2 加盐哈希，不可回读；忘了就重新设一个覆盖掉。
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
      <div style={{ fontSize: 12, color: C.mute, lineHeight: 1.8 }}>
        这道门只管<b>写接口</b>（发钥匙、改配置、重投回调这类）；只读的后台接口
        （任务列表、租户列表）不需要它，所以刷新页面不会又跳一次登录 —— token 存在本机
        localStorage，到期前一直有效。
      </div>
    </div>
  );
}
