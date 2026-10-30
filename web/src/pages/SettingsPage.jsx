import { useCallback, useEffect, useState } from "react";
import * as api from "../api.js";
import { Badge, Btn, C, Field, Panel, inputStyle } from "../ui.jsx";

const GROUP_HINT = {
  存储: "正文怎么写、怎么截断 —— 直接影响响应体积和库的增长速度",
  执行: "worker 池与租约 —— 改了要重启进程才生效（池大小是启动时定的）",
  标签提取: "标签提取这条流程：模型、思考开关、追问、字数预算 —— 六项都热生效",
  模型调用: "所有流程共用的模型 HTTP 层 —— 超时改这里，长 prompt 不再被掐成「调用失败」",
  回调: "出站投递：超时、批量、退避",
  保留: "清理窗口 —— 热生效，sweeper 下一轮就按新窗口删",
  鉴权: "密钥只写不读；后台口令单独设在下面",
};

function Editor({ item, value, onChange }) {
  const v = value === undefined || value === null ? "" : String(value);
  if (item.kind === "bool") {
    return (
      <select
        value={v}
        onChange={(e) => onChange(e.target.value)}
        style={{ ...inputStyle, width: 110 }}
      >
        <option value="">{item.default ? "true（默认）" : "false（默认）"}</option>
        <option value="true">true</option>
        <option value="false">false</option>
      </select>
    );
  }
  if (item.kind === "secret") {
    return (
      <input
        type="password"
        value={v}
        placeholder={item.has_value ? "已设置（只写不读），输入新值覆盖" : "未设置，输入以覆盖 env"}
        onChange={(e) => onChange(e.target.value)}
        style={{ ...inputStyle, width: 220 }}
      />
    );
  }
  const numeric = item.kind === "int" || item.kind === "float";
  return (
    <input
      type={numeric ? "number" : "text"}
      step={item.kind === "float" ? "any" : "1"}
      min={item.min ?? undefined}
      max={item.max ?? undefined}
      value={v}
      placeholder={`${item.default}${item.unit ? " " + item.unit : ""}（默认）`}
      onChange={(e) => onChange(e.target.value)}
      style={{ ...inputStyle, width: numeric ? 140 : 220 }}
    />
  );
}

export default function SettingsPage() {
  const [groups, setGroups] = useState({});
  const [meta, setMeta] = useState({ pending_restart: [], dialect: "" });
  const [draft, setDraft] = useState({});
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState(null);
  const [pass, setPass] = useState({ old: "", next: "" });
  const [health, setHealth] = useState(null);

  const reload = useCallback(async () => {
    const r = await api.adminSettings();
    if (!r.ok) {
      setMsg({ tone: "err", text: r.error || "读取设置失败" });
      return;
    }
    setGroups(r.data.by_group || {});
    setMeta(r.data);
    setDraft({});
  }, []);

  useEffect(() => {
    reload();
  }, [reload]);

  const dirty = Object.keys(draft).filter((k) => draft[k] !== "");
  const savedCold = meta.pending_restart || [];

  async function save() {
    if (!dirty.length) return;
    setBusy(true);
    try {
      const r = await api.adminSaveSettings(
        Object.fromEntries(dirty.map((k) => [k, draft[k]])),
      );
      if (!r.ok) {
        setMsg({ tone: "err", text: r.error || "保存失败" });
      } else {
        const cold = r.data.needs_restart || [];
        setMsg({
          tone: cold.length ? "warn" : "ok",
          text: `已写入 ${Object.keys(r.data.written).length} 项：${r.data.note}`,
        });
        await reload();
      }
    } finally {
      setBusy(false);
    }
  }

  async function resetOne(key) {
    await api.adminResetSettings([key]);
    setMsg({ tone: "ok", text: `${key} 已恢复默认（删掉 DB 覆盖）` });
    await reload();
  }

  async function changePasscode() {
    setBusy(true);
    try {
      const r = await api.adminSetPasscode(pass.old || null, pass.next);
      if (!r.ok) {
        setMsg({ tone: "err", text: r.error || "口令修改被拒" });
      } else {
        api.setAdminToken(r.data.token, r.data.expires_at);
        setMsg({
          tone: "ok",
          text: r.data.bootstrap ? "后台口令已设置，已自动登录" : "后台口令已更新",
        });
        setPass({ old: "", next: "" });
        await reload();
      }
    } finally {
      setBusy(false);
    }
  }

  return (
    <div style={{ padding: 16, overflow: "auto", height: "100%", background: C.bg }}>
      {msg && (
        <div
          style={{
            marginBottom: 12,
            padding: "8px 12px",
            borderRadius: 6,
            fontSize: 13,
            background:
              msg.tone === "err" ? "#cf222e1a" : msg.tone === "warn" ? "#d299221a" : "#1a7f371a",
            color:
              msg.tone === "err" ? C.red : msg.tone === "warn" ? C.amber : C.green,
            border: `1px solid currentColor`,
          }}
        >
          {msg.text}
        </div>
      )}

      {savedCold.length > 0 && (
        <Panel title={`${savedCold.length} 项待重启生效`} style={{ marginBottom: 12 }}>
          <div style={{ fontSize: 12, color: C.dim, lineHeight: 1.8 }}>
            这些值已经写进库，但当前进程用的还是启动时那一套：
            {savedCold.map((k) => (
              <code
                key={k}
                style={{ background: "#f6f8fa", padding: "1px 5px", borderRadius: 4, marginRight: 4 }}
              >
                {k}
              </code>
            ))}
            <div>重启方式：停掉服务再起来（<code style={{ background: "#f6f8fa", padding: "1px 5px", borderRadius: 4 }}>cd app && python main.py</code>）—— 仓库根那个 dev.ps1 起的是 examples/agent_service，不是这个服务。</div>
          </div>
        </Panel>
      )}

      <div style={{ display: "flex", gap: 12, alignItems: "center", marginBottom: 12 }}>
        <Btn tone="primary" onClick={save} disabled={!dirty.length || busy}>
          {busy ? "处理中…" : `保存 ${dirty.length} 项改动`}
        </Btn>
        <Btn onClick={reload}>重新读取</Btn>
        <span style={{ fontSize: 12, color: C.mute }}>
          优先级：DB 覆盖 &gt; 环境变量 &gt; 代码默认；留空 = 不改。方言：{meta.dialect}
        </span>
      </div>

      {Object.entries(groups).map(([group, items]) => (
        <Panel key={group} title={`${group}（${items.length} 项）`} style={{ marginBottom: 12 }}>
          <div style={{ fontSize: 12, color: C.mute, marginBottom: 8 }}>
            {GROUP_HINT[group]}
          </div>
          <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 13 }}>
            <thead>
              <tr style={{ textAlign: "left", color: C.dim, fontSize: 12 }}>
                <th style={{ padding: "4px 6px" }}>配置项</th>
                <th style={{ padding: "4px 6px", width: 300 }}>当前生效值 / 修改</th>
                <th style={{ padding: "4px 6px", width: 70 }}>来源</th>
                <th style={{ padding: "4px 6px", width: 70 }}>生效</th>
                <th style={{ padding: "4px 6px" }}>说明</th>
              </tr>
            </thead>
            <tbody>
              {items.map((it) => (
                <tr key={it.key} style={{ borderTop: `1px solid ${C.line}` }}>
                  <td style={{ padding: "6px" }}>
                    <div style={{ fontWeight: 600 }}>{it.label}</div>
                    <div style={{ fontSize: 11, color: C.mute }}>{it.key}</div>
                  </td>
                  <td style={{ padding: "6px" }}>
                    {it.editable ? (
                      <div>
                        {/* 当前生效值和「准备写入的值」分开展示：只看到输入框的话，
                            改了热项不知道现在吃的是哪个，改了冷项不知道要重启才生效 */}
                        <div style={{ fontSize: 12, color: C.dim, marginBottom: 4 }}>
                          <span style={{ color: it.source === "default" ? C.mute : C.text }}>
                            当前 {it.masked ? (it.has_value ? "已设置（掩码）" : "未设置")
                              : `${it.value === "" ? "—" : it.value}${it.unit ? ` ${it.unit}` : ""}`}
                          </span>
                          {draft[it.key] !== undefined && draft[it.key] !== "" && (
                            <span style={{ color: C.amber }}>
                              {" "}→ 待写入 {draft[it.key]}
                              {it.hot ? "" : "（重启后生效）"}
                            </span>
                          )}
                        </div>
                        <div style={{ display: "flex", gap: 6, alignItems: "center" }}>
                          <Editor
                            item={it}
                            value={draft[it.key]}
                            onChange={(v) => setDraft((d) => ({ ...d, [it.key]: v }))}
                          />
                          {it.source === "db" && (
                            <Btn onClick={() => resetOne(it.key)} title="删掉 DB 覆盖，回到 env/默认">
                              恢复默认
                            </Btn>
                          )}
                        </div>
                      </div>
                    ) : (
                      <span style={{ color: C.mute }}>
                        {it.kind === "passcode" ? "见下方「后台口令」" : `只读（${it.value}）`}
                      </span>
                    )}
                  </td>
                  <td style={{ padding: "6px" }}>
                    <Badge
                      color={it.source === "db" ? C.blue : it.source === "env" ? C.amber : C.mute}
                    >
                      {it.source === "db" ? "DB 覆盖" : it.source === "env" ? "环境变量" : "默认"}
                    </Badge>
                  </td>
                  <td style={{ padding: "6px" }}>
                    <Badge color={it.hot ? C.green : C.red}>
                      {it.hot ? "热生效" : "需重启"}
                    </Badge>
                  </td>
                  <td style={{ padding: "6px", color: C.dim, fontSize: 12, lineHeight: 1.6 }}>
                    <div>
                      默认 <b>{String(it.default)}</b>
                      {it.unit ? ` ${it.unit}` : ""}
                      {it.min != null || it.max != null ? `（可填 ${it.min ?? "—"}~${it.max ?? "—"}）` : ""}
                    </div>
                    <div style={{ marginTop: 2 }}>{it.desc}</div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </Panel>
      ))}

      <Panel title="后台口令" style={{ marginBottom: 12 }}>
        <div style={{ fontSize: 12, color: C.mute, marginBottom: 10 }}>
          管理接口在 API Key 之外的第二道门。库里只存 PBKDF2 加盐哈希，不可回读；忘了就重新设一个覆盖掉。
        </div>
        <div style={{ display: "flex", gap: 10, alignItems: "flex-end", flexWrap: "wrap" }}>
          <Field label="原口令（首次设置可留空）">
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
              style={{ ...inputStyle, width: 180 }}
            />
          </Field>
          <Btn tone="primary" onClick={changePasscode} disabled={busy || pass.next.length < 6}>
            修改口令
          </Btn>
        </div>
      </Panel>

      <Panel
        title="自检：当前每一项吃的是哪份配置"
        right={<Btn onClick={() => api.adminHealth().then((r) => setHealth(r.data))}>刷新</Btn>}
      >
        {health ? (
          <div style={{ fontSize: 12, color: C.dim, lineHeight: 1.9 }}>
            <div>
              任务库：<code style={{ background: "#f6f8fa", padding: "1px 5px", borderRadius: 4 }}>{health.db}</code>
              （密码已掩码）· 方言 {health.dialect} · DB 覆盖 {health.override_rows} 行 · 回调最大尝试 {health.callback_max_attempts} 次
            </div>
            <div style={{ marginTop: 6, display: "flex", flexWrap: "wrap", gap: 6 }}>
              {Object.entries(health.settings_source || {}).map(([k, src]) => (
                <Badge key={k} color={src === "db" ? C.blue : src === "env" ? C.amber : C.mute} title={k}>
                  {k}:{src}
                </Badge>
              ))}
            </div>
            <div style={{ marginTop: 6, color: C.mute }}>
              运行时：{health.runtime ? JSON.stringify(health.runtime) : "未启动（FLOW_RUNTIME=off，只走接口执行）"}
            </div>
          </div>
        ) : (
          <div style={{ fontSize: 12, color: C.mute }}>点右上角「刷新」读取。</div>
        )}
      </Panel>
    </div>
  );
}
