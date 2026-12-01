import { useEffect, useState } from "react";
import * as api from "../api.js";
import SettingsConfig from "./SettingsConfig.jsx";
import { parseHash } from "../routeHash.js";
import { C, MsgBar } from "../ui.jsx";

// 这一屏只管一件事：**选哪家**。格子、校验、保存全在 SettingsConfig 里，和平台「配置项」
// 那一屏同一份 SPEC、同一套判据 —— 两处各写一份的话，「这家的页面上有这格、点保存说不是
// 合法键」那种分叉就回来了。
//
// 入口有两个：这里直接选，或从「租户与密钥」那一屏点某家的「参数」带 ?tenant= 进来。
export default function TenantConfig() {
  const fromHash = parseHash(window.location.hash).params;
  const [list, setList] = useState([]);
  const [tid, setTid] = useState(fromHash.tenant || "");
  const [who, setWho] = useState(fromHash.who || "");
  const [msg, setMsg] = useState(null);

  useEffect(() => {
    let alive = true;
    api.adminTenants().then((r) => {
      if (!alive) return;
      if (!r.ok) {
        setMsg({ tone: "err", text: r.error || "读不到租户清单" });
        return;
      }
      const items = r.data.items || [];
      setList(items);
      // 地址栏没写、或写了一家已经不在的：落到第一格，不留一屏空白让人以为没有这家
      setTid((cur) => (cur && items.some((t) => t.tenant_id === cur)
        ? cur : (items[0] || {}).tenant_id || ""));
      if (!fromHash.who) {
        const hit = items.find((t) => t.tenant_id === fromHash.tenant);
        if (hit) setWho(hit.name || "");
      }
    });
    return () => { alive = false; };
  }, []);

  function pick(id) {
    const rec = list.find((t) => t.tenant_id === id) || {};
    setTid(id);
    setWho(rec.name || "");
    const next = `#/settings/tenantcfg?tenant=${encodeURIComponent(id)}`
      + `&who=${encodeURIComponent(rec.name || "")}`;
    if (window.location.hash !== next) window.history.replaceState(null, "", next);
  }

  const cur = list.find((t) => t.tenant_id === tid) || null;

  return (
    <div>
      {msg && <MsgBar msg={msg} />}
      <div style={{ display: "flex", gap: 10, alignItems: "center", flexWrap: "wrap", marginBottom: 12 }}>
        <span style={{ fontSize: 13, color: C.dim }}>这一家</span>
        <select
          value={tid}
          onChange={(e) => pick(e.target.value)}
          style={{ fontSize: 13, padding: "5px 8px", borderRadius: 6, border: `1px solid ${C.line}`, background: "#fff" }}
        >
          {list.map((t) => (
            <option key={t.tenant_id} value={t.tenant_id}>
              {t.name}{String(t.status || "") === "disabled" ? "（已停用）" : ""}
            </option>
          ))}
        </select>
        <code style={{ background: "#f6f8fa", padding: "1px 6px", borderRadius: 4, fontSize: 12 }}>{tid || "—"}</code>
        <span style={{ fontSize: 12, color: C.mute }}>
          这一屏只摆这一家改得动的格子；没填的跟平台那一份，填了只影响这一家
          {who ? `（${who}）` : ""}
        </span>
      </div>
      {tid ? <SettingsConfig tenant={tid} /> : (
        <div style={{ fontSize: 13, color: C.mute }}>
          还没有登记过租户：先去「设置 → 租户与密钥」登记一家并发一把钥匙。
        </div>
      )}
    </div>
  );
}
