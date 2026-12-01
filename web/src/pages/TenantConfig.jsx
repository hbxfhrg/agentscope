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
//
// 第三种走法是自服务（`self`）：租户账号登进来，「哪家」由会话定，页面不查租户清单、
// 也不摆下拉。少这一步的话，那一屏对租户只剩一条死路 —— `adminTenants()` 是超管口，
// 租户会话拿到的是一屏 403，连「这一家是谁」都显示不出来。
export default function TenantConfig({ self = false, tenantId = "", tenantName = "" }) {
  const fromHash = parseHash(window.location.hash).params;
  const [list, setList] = useState([]);
  // 自服务那一支不认地址栏上的 ?tenant=：号由会话给，写别人的号也点不到别人的格子
  const [tid, setTid] = useState(self ? tenantId : (fromHash.tenant || ""));
  const [who, setWho] = useState(self ? tenantName : (fromHash.who || ""));
  const [msg, setMsg] = useState(null);

  useEffect(() => {
    if (self) return;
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
  }, [self]);

  function pick(id) {
    const rec = list.find((t) => t.tenant_id === id) || {};
    setTid(id);
    setWho(rec.name || "");
    const next = `#/settings/tenantcfg?tenant=${encodeURIComponent(id)}`
      + `&who=${encodeURIComponent(rec.name || "")}`;
    if (window.location.hash !== next) window.history.replaceState(null, "", next);
  }

  const box = {
    fontSize: 13, padding: "5px 8px", borderRadius: 6,
    border: `1px solid ${C.line}`, background: "#fff",
  };

  return (
    <div>
      {msg && <MsgBar msg={msg} />}
      <div style={{ display: "flex", gap: 10, alignItems: "center", flexWrap: "wrap", marginBottom: 12 }}>
        {self ? (
          // 没有下拉：这一家只有他自己，摆一个只有一个选项的框是假控件
          <>
            <span style={{ fontSize: 13, color: C.dim }}>这一家</span>
            <span style={{ ...box, fontWeight: 600 }}>{who || tid || "—"}</span>
            <code style={{ background: "#f6f8fa", padding: "1px 6px", borderRadius: 4, fontSize: 12 }}>{tid || "—"}</code>
            <span style={{ fontSize: 12, color: C.mute }}>
              这里改的只影响你们这一家，碰不到别家；没填的跟平台那一份
            </span>
          </>
        ) : (
          <>
            <span style={{ fontSize: 13, color: C.dim }}>这一家</span>
            <select value={tid} onChange={(e) => pick(e.target.value)} style={box}>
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
          </>
        )}
      </div>
      {tid ? <SettingsConfig tenant={tid} self={self} /> : (
        <div style={{ fontSize: 13, color: C.mute }}>
          {self ? "这个登录账号没有归属的租户，改不了任何一家的参数（找对接人确认账号）。"
            : "还没有登记过租户：先去「设置 → 租户与密钥」登记一家并发一把钥匙。"}
        </div>
      )}
    </div>
  );
}
