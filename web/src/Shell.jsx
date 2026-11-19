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
// 一条子导航分开。以前「设置」是一屏装了配置项八组表 + 大模型 + 租户与密钥 + 后台口令 +
// 配置自检，实测 10,660px ≈ 13.8 个视口，「租户的维护界面在哪」在界面上问不出来 ——
// 二级菜单是这件事的解。
// subs 的清单在 settingsSubs.js：那一屏自己按同一份选屏，这里只画条，两边不各写一遍。
// 角色决定菜单：租户管理员只有「任务运维中心」，而且那一屏的写操作在后端也是 403。
// 这里藏菜单是为了让人**看得见**自己能用什么，不是为了收权 —— 收权在服务端
// （`api/_auth.require_superadmin`），直接敲 #/settings 或 curl 都拦得住。
const NAV_ADMIN_ONLY = new Set(["#/run", "#/edit", "#/sim", "#/asr", "#/settings"]);

const NAV = [
  { hash: "#/run", label: "业务流程台", hint: "上传/输入 → 运行一次 → 实时看进度和结果" },
  { hash: "#/edit", label: "流程编排台", hint: "看 DAG、改步骤源码、热重载" },
  { hash: "#/sim", label: "AI 值守模拟", hint: "说需求 → 确认配置 → 推一条设备报警，整条链在浏览器里跑一遍" },
  { hash: "#/asr", label: "ASR 验证台", hint: "上传一段录音 → 选厂商跑转写 → 看角色分离和热词替换各做成了什么" },
  {
    hash: "#/ops",
    label: "任务运维中心",
    hint: "任务检索、详情、回调重投、保留窗口清理",
    // 同一格在租户管理员那儿只读：提示语必须跟着角色改，否则界面在承诺点不动的动作
    hintTenant: "任务检索与详情（这一家）—— 回调重投、删除任务、保留窗口清理属超级管理员",
  },
  {
    hash: "#/settings",
    label: "设置",
    hint: "配置项 / 大模型 / 租户与密钥 / 后台口令 / 配置自检 —— 五屏已拆开，用下面那条二级菜单切",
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
// 登录：只输后台口令。会话是服务端 flow_admin_sessions 里的一行，浏览器拿 HttpOnly cookie
// ---------------------------------------------------------------------------
function Login({ onDone }) {
  // null = 还没读到后端状态。把「没读到」当成「没设置」会在已有口令的机器上摆出
  // 一个「设置并进入」按钮，点下去只会拿到一句「口令不正确」，让人以为口令错了。
  const [passcodeSet, setPasscodeSet] = useState(null);
  const [pass, setPass] = useState("");
  const [tenantName, setTenantName] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");
  // 后端设了 API_KEY 时，浏览器必须先带这把入口密钥才摸得到 /api/*（包括读状态和
  // 输口令这两步）。没这一格，交付环境的登录页就永远停在「读不到后台状态」。
  const [needKey, setNeedKey] = useState(false);
  const [keyInput, setKeyInput] = useState(api.getEntryKey());

  // 401 有两种完全不同的原因：入口密钥没带对，和口令不对。合成一句「口令不正确」
  // 会让人反复重输口令 —— 那台测试 ECS 第一次打开就是这么卡住的。
  function whyFailed(e) {
    const st = e.response && e.response.status;
    const body = (e.response && e.response.data) || {};
    const why = `${body.error || ""} ${body.detail || ""}`;
    if (st === 401 && /api.?key|入口密钥|api key/i.test(why)) {
      setNeedKey(true);
      return "这台后端设了入口密钥（API_KEY）：先把它填进来，才谈得上输口令";
    }
    if (st === 401) return "口令不正确";
    return `连不上后端：${e.message}`;
  }

  const probe = useCallback(async () => {
    setErr("");
    try {
      const r = await api.adminSession();
      if (r && r.ok) {
        // 11-19 起 passcode_set 对匿名调用回 null（不再无条件说「口令设过没有」）。
        // 读到 null 就是「得先证明自己是自己人」：摆出入口密钥那一格，
        // 填对之后再探一次，那时才拿得到 true/false。
        if (r.data.passcode_set === null || r.data.passcode_set === undefined) {
          // 11-19 收紧后匿名读不到「口令设过没有」。但**登录这一步本来就不需要入口密钥**
          // （只有首次设置/改口令要），所以这里按「已设置」处理、照常给口令输入框 ——
          // 上一版把它当成「先填钥匙」，结果没有钥匙的人连口令都没地方输，把自己锁在门外。
          setPasscodeSet(true);
          return;
        }
        setPasscodeSet(!!r.data.passcode_set);
        return;
      }
      setErr(r.error || "读不到后台状态");
    } catch (e) {
      setErr(whyFailed(e));
    }
    setPasscodeSet(null);
  }, []);

  useEffect(() => {
    probe();
  }, [probe]);

  async function saveKey() {
    api.setEntryKey(keyInput);
    setErr("");
    await probe();
  }

  // 填了租户名/ID 就是登那家的管理员：这时「口令已设置」那格不该再拦着，
  // 因为这一家的管理口令和超管口令是两串，登录页得让人说清登哪个身份。
  const asTenant = !!tenantName.trim();
  async function enter() {
    setBusy(true);
    setErr("");
    try {
      // 库里没口令 = 第一次部署：这一串直接成为口令并顺手登录（后端只在首次引导时允许）。
      const r = passcodeSet
        ? await api.adminLogin(pass, tenantName.trim())
        : await api.adminSetPasscode(null, pass);
      if (!r.ok) {
        const why = String(r.error || "");
        if (/尚未设置/.test(why)) {
          // 库里还没有口令 = 全新部署：这一串要成为口令，就必须带入口密钥
          setNeedKey(true);
          setPasscodeSet(false);
          setErr("这台后端还没设后台口令。首次设置要带入口密钥：先填钥匙，再定口令。");
          return;
        }
        setErr(why || (passcodeSet ? "口令不正确" : "设置口令失败"));
        return;
      }
      // 身份从这次登录的返回值里取，不靠上层再问一次：登录后菜单要立刻按角色画，
      // 而上一版只在页面挂载时读过一次 /api/admin/session，结果用租户口令登进来
      // 还是按超管画六格菜单（11-19 公网实测撞出来的）。
      onDone({
        role: r.data.role || (asTenant ? "tenant" : "admin"),
        tenantId: r.data.tenant_id || "",
      });
    } catch (e) {
      // 后端那句人话原样显示；口令错才回「口令不正确」。
      setErr(whyFailed(e));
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
          后台口令一道门。口令换来的会话存在服务端（<code>flow_admin_sessions</code> 里的一行），
          浏览器只拿一枚 HttpOnly cookie —— 登录态不留本机，换台电脑或换个浏览器，
          口令对了就登得进来。谁登着、什么时候踢掉某一台，在「设置 → 后台口令」里。
          只有首次设置口令、或改口令时才需要多填一把入口密钥（后端设了 <code>API_KEY</code> 才要），
          到那时这一格才会出现；填一次存本机，源码和构建产物里都没有明文。平时登录只输口令。
        </div>

        <div style={{ margin: "0 0 12px", fontSize: 12 }}>
          {passcodeSet === null ? (
            <span style={{ color: C.mute }}>正在读后台状态…</span>
          ) : passcodeSet ? (
            <Badge color={C.green}>后台口令已设置</Badge>
          ) : (
            <Badge color={C.amber}>首次使用：接下来输入的这串会成为后台口令</Badge>
          )}
        </div>

        {/* 只在真需要的时候摆这一格（首次设口令，或某一步被要求验入口密钥）。
             以前「本机存过钥匙」也摆，登录页就多一格可填可不填的框，人人都以为必须填。
             注意：JSX 子节点里 // 不是注释而是文本，要写注释必须用这种花括号形式。 */}
        {needKey && (
          <Field label="入口密钥（这台后端设了 API_KEY 才要填，只存这台浏览器）">
            <div style={{ display: "flex", gap: 6 }}>
              <input
                type="password"
                value={keyInput}
                onChange={(e) => setKeyInput(e.target.value)}
                onKeyDown={(e) => e.key === "Enter" && keyInput.trim() && saveKey()}
                style={{ ...inputStyle, flex: 1 }}
              />
              <Btn tone="primary" onClick={saveKey} disabled={!keyInput.trim()}>
                保存并重试
              </Btn>
            </div>
          </Field>
        )}

        <Field label="租户（不填 = 超级管理员；填租户 ID 或名称）">
          <input
            type="text"
            value={tenantName}
            onChange={(e) => setTenantName(e.target.value)}
            placeholder="例如 tn_1a2b3c4d5e6f7a8b 或「南网测试租户」"
            style={{ ...inputStyle, width: "100%" }}
          />
        </Field>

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
  // 这次登录是谁：role=admin（超管）或 role=tenant（那家的管理员）+ tenantId。
  // 值来自服务端 /api/admin/session，不是本机自己记的 —— 菜单只是照它画，收权在后端。
  const [who, setWho] = useState({ role: "admin", tenantId: "" });

  useEffect(() => {
    const onHash = () => setNav(currentNav());
    window.addEventListener("hashchange", onHash);
    return () => window.removeEventListener("hashchange", onHash);
  }, []);

  // 登录态问服务端：cookie 里那枚会话在 flow_admin_sessions 里还认，就放行。
  // 不再看本机存过什么 —— 本机什么凭证都没存。
  useEffect(() => {
    (async () => {
      try {
        const r = await api.adminSession();
        const ok = !!(r && r.ok && r.data.logged_in);
        setAuthed(ok);
        if (ok) setWho({ role: r.data.role || "admin", tenantId: r.data.tenant_id || "" });
      } catch {
        setAuthed(false);
      }
      setChecked(true);
    })();
  }, []);

  // 门户在口令门**之前**判：它自己有一道门（租户那把 qk- 钥匙），后台口令与它无关。
  // 顺序放反了会这样：客户拿着钥匙点开链接，先撞见「后台口令」输入框。
  if (nav.top === PORTAL) return <PortalPage />;

  if (!checked) return null;
  if (!authed) {
    return (
      <Login
        onDone={(whoInfo) => {
          if (whoInfo) setWho(whoInfo);
          setAuthed(true);
        }}
      />
    );
  }

  const role = who.role;
  const navs = role === "tenant" ? NAV.filter((n) => !NAV_ADMIN_ONLY.has(n.hash)) : NAV;

  // 租户管理员敲 #/settings 这类地址：菜单里没有它，这里直接落到第一格，
  // 而不是留一个空白屏 —— 后端那道 403 才是真拦，这一层只是不让人卡在空页上。
  const allowed = navs.some((n) => n.hash === nav.top);
  const shown = allowed ? nav : { top: (navs[0] || NAV[0]).hash, sub: "" };
  const active = navs.find((n) => n.hash === shown.top);
  const subs = (active && active.subs) || [];
  // 二级清单只在有第二级的那一格出现；右边那句话跟着当前屏走，比模块级那句更管用。
  // pickSub 和那一屏选内容是同一条判据，所以条上点得开的名字背后一定有东西。
  const cur = pickSub(subs, shown.sub);
  const subKey = cur ? cur.key : "";
  const hintText = cur
    ? cur.hint
    : active && (role === "tenant" && active.hintTenant ? active.hintTenant : active.hint);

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
        {navs.map((n) => (
          <a
            key={n.hash}
            href={n.hash}
            title={n.hint}
            style={{
              fontSize: 13,
              textDecoration: "none",
              padding: "5px 10px",
              borderRadius: 6,
              background: shown.top === n.hash ? "#eef4ff" : "transparent",
              color: shown.top === n.hash ? C.blue : C.dim,
              fontWeight: shown.top === n.hash ? 600 : 400,
            }}
          >
            {n.label}
          </a>
        ))}
        <div style={{ marginLeft: "auto", display: "flex", alignItems: "center", gap: 10 }}>
          {/* 当前身份摆在角上：同一台机器上超管和租户管理员看到的菜单不一样，
              不写清楚就会发生「我刚才还能看到设置，现在没了」这种互相说不清的排查。 */}
          <span style={{ fontSize: 12, color: role === "tenant" ? C.amber : C.mute }}>
            {role === "tenant" ? "租户管理员" : "超级管理员"}
          </span>
          <span style={{ fontSize: 12, color: C.mute }}>{hintText}</span>
          <Btn
            onClick={async () => {
              // 先问服务端：撤销失败（后端没起来）就别把人说成已退出，
              // 否则那台设备在服务端还登着，界面上却显示「退出登录」。
              try {
                await api.adminLogout();
              } catch {
                return;
              }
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
        {shown.top === "#/run" && <App mode="run" />}
        {shown.top === "#/edit" && <App mode="edit" />}
        {shown.top === "#/sim" && <AlarmSimPage />}
        {shown.top === "#/asr" && <AsrWorkbenchPage />}
        {shown.top === "#/ops" && <OpsPage role={role} />}
        {shown.top === "#/settings" && <SettingsPage sub={subKey} />}
      </div>
    </div>
  );
}
