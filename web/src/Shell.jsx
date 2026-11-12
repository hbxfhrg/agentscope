import { useCallback, useEffect, useState } from "react";
import * as api from "./api.js";
import App from "./App.jsx";
import AlarmSimPage from "./pages/AlarmSim.jsx";
import AsrWorkbenchPage from "./pages/AsrWorkbench.jsx";
import OpsPage from "./pages/Ops.jsx";
import PortalPage from "./pages/Portal.jsx";
import SettingsPage from "./pages/SettingsPage.jsx";
import { Badge, Btn, C, Field, inputStyle } from "./ui.jsx";
import { buildNav, parseNav } from "./routeHash.js";
import { SETTINGS_SUBS, pickSub } from "./settingsSubs.js";

// 顶部一级 + 可选的二级（`subs`）：一级只有六个模块，模块里再叠了多件事的那一个用自己的
// 一条子导航分开。以前「设置」是一屏装了配置项八组表 + 租户与密钥 + 后台口令 + 配置自检，
// 实测 10,660px ≈ 13.8 个视口，「租户的维护界面在哪」在界面上问不出来 —— 二级菜单是这件事的解。
// subs 的清单在 settingsSubs.js：那一屏自己按同一份选屏，这里只画条，两边不各写一遍。
const NAV = [
  { hash: "#/run", label: "业务流程台", hint: "上传/输入 → 运行一次 → 实时看进度和结果" },
  { hash: "#/edit", label: "流程编排台", hint: "看 DAG、改步骤源码、热重载" },
  { hash: "#/sim", label: "AI 值守模拟", hint: "说需求 → 确认配置 → 推一条设备报警，整条链在浏览器里跑一遍" },
  { hash: "#/asr", label: "ASR 验证台", hint: "上传一段录音 → 选厂商跑转写 → 看角色分离和热词替换各做成了什么" },
  { hash: "#/ops", label: "任务运维中心", hint: "任务检索、详情、回调重投、保留窗口清理" },
  {
    hash: "#/settings",
    label: "设置",
    hint: "配置项 / 租户与密钥 / 后台口令 / 配置自检 —— 四屏已拆开，用下面那条二级菜单切",
    subs: SETTINGS_SUBS,
  },
];

// 租户门户不在 NAV 里：那一屏是给客户看的，凭证是他们自己那把 qk- 钥匙，和后台的
// API_KEY + 管理口令两套都不搭。挂在导航条上会变成「客户点开链接先撞见后台菜单」，
// 所以它走自己的一条路由，入口在「设置 → 租户与密钥」那一屏右上角。
const PORTAL = "#/portal";

// 一级 + 二级一起算：`#/settings/tenants` 落在设置那一格的 tenants 屏，
// 只写 `#/settings`（老链接、收藏夹里那些）sub 为空，由 SettingsPage 自己落第一屏。
function currentNav() {
  const { top, sub } = parseNav(window.location.hash);
  if (top === PORTAL) return { top: PORTAL, sub: "" };
  const hit = NAV.find((n) => n.hash === top);
  return hit ? { top: hit.hash, sub } : { top: "#/run", sub: "" };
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
  const [nav, setNav] = useState(() => currentNav());
  const [authed, setAuthed] = useState(false);
  const [checked, setChecked] = useState(false);

  useEffect(() => {
    const onHash = () => setNav(currentNav());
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

  // 门户在口令门**之前**判：它自己有一道门（租户那把 qk- 钥匙），后台口令与它无关。
  // 顺序放反了会这样：客户拿着钥匙点开链接，先撞见「后台口令」输入框。
  if (nav.top === PORTAL) return <PortalPage />;

  if (!checked) return null;
  if (!authed) return <Login onDone={() => setAuthed(true)} />;

  const active = NAV.find((n) => n.hash === nav.top);
  const subs = (active && active.subs) || [];
  // 二级清单只在有第二级的那一格出现；右边那句话跟着当前屏走，比模块级那句更管用。
  // pickSub 和那一屏选内容是同一条判据，所以条上点得开的名字背后一定有东西。
  const cur = pickSub(subs, nav.sub);
  const subKey = cur ? cur.key : "";
  const hintText = cur ? cur.hint : active && active.hint;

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
          borderBottom: subs.length ? "none" : `1px solid ${C.line}`,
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
              background: nav.top === n.hash ? "#eef4ff" : "transparent",
              color: nav.top === n.hash ? C.blue : C.dim,
              fontWeight: nav.top === n.hash ? 600 : 400,
            }}
          >
            {n.label}
          </a>
        ))}
        <div style={{ marginLeft: "auto", display: "flex", alignItems: "center", gap: 10 }}>
          <span style={{ fontSize: 12, color: C.mute }}>{hintText}</span>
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

      {subs.length > 0 && (
        <div
          style={{
            height: 38,
            flexShrink: 0,
            display: "flex",
            alignItems: "center",
            gap: 4,
            padding: "0 14px",
            background: "#fff",
            borderTop: `1px solid ${C.line}`,
            borderBottom: `1px solid ${C.line}`,
          }}
        >
          <span style={{ fontSize: 12, color: C.mute, marginRight: 8 }}>{active.label}</span>
          {subs.map((s) => {
            const on = s.key === subKey;
            return (
              <a
                key={s.key}
                href={buildNav(active.hash, s.key)}
                title={s.hint}
                style={{
                  fontSize: 12.5,
                  textDecoration: "none",
                  padding: "4px 10px",
                  borderRadius: 6,
                  background: on ? "#eef4ff" : "transparent",
                  color: on ? C.blue : C.dim,
                  fontWeight: on ? 600 : 400,
                }}
              >
                {s.label}
              </a>
            );
          })}
        </div>
      )}

      <div style={{ flex: 1, minHeight: 0 }}>
        {nav.top === "#/run" && <App mode="run" />}
        {nav.top === "#/edit" && <App mode="edit" />}
        {nav.top === "#/sim" && <AlarmSimPage />}
        {nav.top === "#/asr" && <AsrWorkbenchPage />}
        {nav.top === "#/ops" && <OpsPage />}
        {nav.top === "#/settings" && <SettingsPage sub={subKey} />}
      </div>
    </div>
  );
}
