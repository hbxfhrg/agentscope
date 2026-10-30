import { useCallback, useEffect, useState } from "react";
import * as api from "./api.js";
import App from "./App.jsx";
import OpsPage from "./pages/Ops.jsx";
import SettingsPage from "./pages/SettingsPage.jsx";
import { Badge, Btn, C, Field, inputStyle } from "./ui.jsx";

const NAV = [
  { hash: "#/run", label: "业务流程台", hint: "上传/输入 → 运行一次 → 实时看进度和结果" },
  { hash: "#/edit", label: "流程编排台", hint: "看 DAG、改步骤源码、热重载" },
  { hash: "#/ops", label: "任务运维中心", hint: "任务检索、详情、回调重投、保留窗口清理" },
  { hash: "#/settings", label: "设置", hint: "配置项、后台口令、配置自检" },
];

function currentRoute() {
  const h = window.location.hash || "#/run";
  return NAV.some((n) => n.hash === h) ? h : "#/run";
}

// ---------------------------------------------------------------------------
// 登录：两道凭证，先 API Key（接口入口），再后台口令（管理接口）
// ---------------------------------------------------------------------------
function Login({ onDone }) {
  const [key, setKey] = useState(api.getApiKey());
  const [passcodeSet, setPasscodeSet] = useState(null);
  const [pass, setPass] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");

  const probe = useCallback(async (k) => {
    setErr("");
    try {
      const r = await api.client.get("/api/admin/session", {
        headers: { "X-API-Key": k || api.getApiKey() },
      });
      if (r.data && r.data.ok) {
        setPasscodeSet(!!r.data.data.passcode_set);
        return true;
      }
    } catch (e) {
      if (e.response && e.response.status === 401) setErr("API Key 不正确（后端拒了）");
      else setErr(`连不上后端：${e.message}`);
    }
    setPasscodeSet(null);
    return false;
  }, []);

  useEffect(() => {
    probe();
  }, [probe]);

  async function saveKey() {
    api.setApiKey(key);
    await probe(key);
  }

  async function enter() {
    setBusy(true);
    try {
      if (!passcodeSet) {
        const r = await api.adminSetPasscode(null, pass);
        if (!r.ok) {
          setErr(r.error || "设置口令失败");
          return;
        }
        api.setAdminToken(r.data.token, r.data.expires_at);
        onDone();
        return;
      }
      const r = await api.adminLogin(pass);
      if (!r.ok) {
        setErr(r.error || "登录失败");
        return;
      }
      api.setAdminToken(r.data.token, r.data.expires_at);
      onDone();
    } finally {
      setBusy(false);
    }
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
          width: 420,
          background: "#fff",
          border: `1px solid ${C.line}`,
          borderRadius: 10,
          padding: 22,
          boxShadow: "0 8px 30px rgba(0,0,0,0.06)",
        }}
      >
        <div style={{ fontSize: 17, fontWeight: 600, marginBottom: 4 }}>流程后台</div>
        <div style={{ fontSize: 12, color: C.mute, marginBottom: 16, lineHeight: 1.7 }}>
          接口密钥 + 后台口令两道门。密钥只存在这台浏览器的 localStorage，不会写进前端源码。
        </div>

        <Field label="API Key（后端 .env / 设置中心里的 API_KEY）">
          <div style={{ display: "flex", gap: 6 }}>
            <input
              type="password"
              value={key}
              onChange={(e) => setKey(e.target.value)}
              placeholder="留空表示后端没配密钥（开发直通）"
              style={{ ...inputStyle, flex: 1 }}
            />
            <Btn onClick={saveKey}>校验</Btn>
          </div>
        </Field>

        <div style={{ margin: "12px 0", fontSize: 12 }}>
          {passcodeSet === null ? (
            <span style={{ color: C.mute }}>先校验 API Key…</span>
          ) : passcodeSet ? (
            <Badge color={C.green}>后台口令已设置</Badge>
          ) : (
            <Badge color={C.amber}>首次使用：接下来输入的这串会成为后台口令</Badge>
          )}
        </div>

        {passcodeSet !== null && (
          <Field label={passcodeSet ? "后台口令" : "设置后台口令（≥6 位）"}>
            <div style={{ display: "flex", gap: 6 }}>
              <input
                type="password"
                value={pass}
                onChange={(e) => setPass(e.target.value)}
                onKeyDown={(e) => e.key === "Enter" && pass.length >= 6 && enter()}
                style={{ ...inputStyle, flex: 1 }}
              />
              <Btn tone="primary" onClick={enter} disabled={busy || pass.length < 6}>
                {busy ? "…" : passcodeSet ? "登录" : "设置并进入"}
              </Btn>
            </div>
          </Field>
        )}

        {err && (
          <div style={{ marginTop: 12, fontSize: 12, color: C.red }}>{err}</div>
        )}
      </div>
    </div>
  );
}

// ---------------------------------------------------------------------------
// 外壳：hash 路由 + 模块导航
// ---------------------------------------------------------------------------
export default function Shell() {
  const [route, setRoute] = useState(currentRoute());
  const [authed, setAuthed] = useState(false);
  const [checked, setChecked] = useState(false);

  useEffect(() => {
    const onHash = () => setRoute(currentRoute());
    window.addEventListener("hashchange", onHash);
    return () => window.removeEventListener("hashchange", onHash);
  }, []);

  // 有密钥 + token 未过期 = 直接进入，省掉每次刷新都要登一遍
  useEffect(() => {
    (async () => {
      const token = api.getAdminToken();
      const exp = api.adminTokenExpiresAt();
      if (token && exp && exp > Math.floor(Date.now() / 1000)) {
        setAuthed(true);
      } else if (token) {
        api.setAdminToken("");
      }
      setChecked(true);
    })();
  }, []);

  if (!checked) return null;
  if (!authed) return <Login onDone={() => setAuthed(true)} />;

  const active = NAV.find((n) => n.hash === route);

  return (
    <div style={{ height: "100vh", display: "flex", flexDirection: "column", overflow: "hidden" }}>
      <div
        style={{
          height: 46,
          flexShrink: 0,
          display: "flex",
          alignItems: "center",
          gap: 14,
          padding: "0 14px",
          background: "#fff",
          borderBottom: `1px solid ${C.line}`,
        }}
      >
        <b style={{ fontSize: 14 }}>流程后台</b>
        {NAV.map((n) => (
          <a
            key={n.hash}
            href={n.hash}
            title={n.hint}
            style={{
              fontSize: 13,
              textDecoration: "none",
              padding: "5px 10px",
              borderRadius: 6,
              background: route === n.hash ? "#eef4ff" : "transparent",
              color: route === n.hash ? C.blue : C.dim,
              fontWeight: route === n.hash ? 600 : 400,
            }}
          >
            {n.label}
          </a>
        ))}
        <div style={{ marginLeft: "auto", display: "flex", alignItems: "center", gap: 10 }}>
          <span style={{ fontSize: 12, color: C.mute }}>{active && active.hint}</span>
          <Btn
            onClick={() => {
              api.setAdminToken("");
              setAuthed(false);
            }}
          >
            退出登录
          </Btn>
        </div>
      </div>

      <div style={{ flex: 1, minHeight: 0 }}>
        {route === "#/run" && <App mode="run" />}
        {route === "#/edit" && <App mode="edit" />}
        {route === "#/ops" && <OpsPage />}
        {route === "#/settings" && <SettingsPage />}
      </div>
    </div>
  );
}
