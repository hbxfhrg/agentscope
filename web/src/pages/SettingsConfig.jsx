import { useCallback, useEffect, useState } from "react";
import * as api from "../api.js";
import ModelSelect from "../ModelSelect.jsx";
import { parseHash } from "../routeHash.js";
import { buildConfigHash, configGroupView } from "../settingsSubs.js";
import { Badge, Btn, C, MsgBar, Panel, inputStyle } from "../ui.jsx";

const GROUP_HINT = {
  存储: "正文怎么写、怎么截断 —— 直接影响响应体积和库的增长速度",
  执行: "worker 池与租约 —— 改了要重启进程才生效（池大小是启动时定的）",
  标签提取: "标签提取这条流程：模型、思考开关、追问、字数预算 —— 六项都热生效",
  模型调用: "所有流程共用的模型 HTTP 层 —— 超时改这里，长 prompt 不再被掐成「调用失败」",
  回调: "出站投递：超时、批量、退避，以及哪些地址我方根本不去连 —— 内网与云元数据一律拒，接收端跟我们在同一个 VPC 里就得先进白名单",
  限流: "一家每分钟能调多少次，配置类与识别各一桶。超了回 RATE_LIMITED（HTTP 仍是 200），这次不跑模型、不计费。计数在进程内存里，多实例各记一份 —— 两台机器就是两份额度",
  运维自检: "两行「看不见的账」：区域约束最近有多少次其实没核上；回调最近有多少条最终没投出去。单条都是合法报文、都不报错，攒成一片才等于那件事没在生效 —— 过了报警线就在配置自检页喊出来",
  保留: "清理窗口 —— 热生效，sweeper 下一轮就按新窗口删",
  鉴权: "这一项是后台自己那把 API_KEY；发给调用方的租户钥匙在二级菜单「租户与密钥」那一屏发",
  ASR: "录音转写：厂商、两个模型档位、超时与等待上限 —— 八项都热生效。它打的是另一套端点，模型名不从「大模型」那份清单里选",
  AI值守: "报警识别这条链：时段按哪个时区判、排队到多少条报拥塞、两路模型打不通时换谁 —— 四项都热生效。时区与两个备用档留空 = 保持今天的行为（认时间戳自带的偏移、失败不换档）",
};

// 按家那一版（超管点某一家 / 租户自己那一屏）只剩这一家改得动的格子，组说得不一样：
// 「鉴权」在平台那一屏指后台那把 API_KEY，按家这一屏只有回调验签密钥（CALLBACK_SIGN_SECRET），
// 沿用原句会把人指到一条他点不到的出路（「租户与密钥」是超管屏）。
const SCOPED_HINT = {
  鉴权: "这一格是回调验签密钥（HMAC-SHA256）：这一家投出去的回调体用它签，接收方拿同一把验，" +
        "没填跟平台那一份。入口那把 API_KEY 与发给调用方的 qk- 钥匙不在这一屏。",
};

function Editor({ item, value, onChange, self = false }) {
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
  if (item.is_model) {
    // 值是模型名的那几格从清单取候选（后端标的 is_model，前端不抄「键名以 MODEL 结尾」那条规则）。
    // 留空在这一层的含义是「不覆盖」，往下落哪一档由「当前生效值」和说明那两列说。
    // 租户自己那一屏走 self 那份清单：平台台账那个口对租户会话是 403，而「去设置 → 大模型
    // 登记一行」这一屏他们看不见，所以清单外的名字要换成一句他能办的话。
    return (
      <ModelSelect
        value={v}
        onChange={onChange}
        emptyLabel="留空（这一层不覆盖）"
        source={self ? "self" : "admin"}
        unknownHint={
          self
            ? "这个名字不在你们这一档的清单里：填了会照发，网关不认就是这次调用失败。"
            : ""
        }
        style={{ width: 220, fontSize: 12 }}
      />
    );
  }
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

// 一组一屏之后，「这一组里有几项还没保存」必须写在分组条上：不然在「存储」改了三项、
// 翻到「回调」看一眼，回来只看见一个数字，谁也说不清那三项还在不在。
function dirtyCount(draft, items) {
  return items.filter((it) => draft[it.key] !== undefined && draft[it.key] !== "").length;
}

export default function SettingsConfig({ tenant = "", self = false }) {
  // 同一套格子摆三处：不带 tenant 是平台那一份，带 tenant 是超管按号点的某一家，
  // self 是租户账号看自己那一家（号在会话里，路径上不带）。
  // 分三个文件写会立刻漂 —— 平台侧加一种来源（比如这次的 tenant）时，
  // 页面只会红一半，而「看不出来这格跟谁走」正是这一屏要避免的那件事。
  const scoped = !!tenant || self;
  const [groups, setGroups] = useState({});
  const [meta, setMeta] = useState({ pending_restart: [], dialect: "" });
  const [draft, setDraft] = useState({});
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState(null);
  // 分组是这一屏内部的第三级：地址栏上写了 ?group=… 就从那一组打开（和编排台同一套写法）
  const [group, setGroup] = useState(
    () => parseHash(window.location.hash).params.group || ""
  );

  // 三个走法各自的口：格子、校验、回执文案全共用一份，只有「读哪一口」不同
  const load = () => (self ? api.adminSelfTenantSettings()
    : tenant ? api.adminTenantSettings(tenant) : api.adminSettings());
  const saveValues = (values) => (self ? api.adminSaveSelfTenantSettings(values)
    : tenant ? api.adminSaveTenantSettings(tenant, values) : api.adminSaveSettings(values));

  const reload = useCallback(async () => {
    const r = await load();
    if (!r.ok) {
      setMsg({ tone: "err", text: r.error || "读取设置失败" });
      return;
    }
    setGroups(r.data.by_group || {});
    setMeta(r.data);
    setDraft({});
  }, [self, tenant]);

  useEffect(() => {
    reload();
  }, [reload]);

  const dirty = Object.keys(draft).filter((k) => draft[k] !== "");
  const savedCold = meta.pending_restart || [];
  const gv = configGroupView(groups, group);
  const items = groups[gv.active] || [];

  function pickGroup(key) {
    setGroup(key);
    // 自服务那一支不往地址栏写号：那一口认的是会话里那一家，写了反而是个能改却改了没用的参数
    const next = buildConfigHash(key, gv.keys[0],
      { base: scoped ? "#/settings/tenantcfg" : "#/settings/config",
        tenant: scoped && !self ? tenant : "" });
    if (window.location.hash !== next) window.history.replaceState(null, "", next);
  }

  async function save() {
    if (!dirty.length) return;
    setBusy(true);
    try {
      const values = Object.fromEntries(dirty.map((k) => [k, draft[k]]));
      const r = await saveValues(values);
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
    // 租户那一屏不另发一个 reset 口：写空串就是撤掉这一家的覆盖，与平台侧删行同一语义
    const r = scoped ? await saveValues({ [key]: "" })
      : await api.adminResetSettings([key]);
    if (!r.ok) {
      setMsg({ tone: "err", text: r.error || "没撤掉" });
      return;
    }
    setMsg({
      tone: "ok",
      text: scoped ? `${key} 已撤掉这一家的覆盖，跟回平台那一份`
        : `${key} 已恢复默认（删掉 DB 覆盖）`,
    });
    await reload();
  }

  return (
    <div>
      {msg && <MsgBar msg={msg} />}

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
            <div>重启方式：<code style={{ background: "#f6f8fa", padding: "1px 5px", borderRadius: 4 }}>.\scripts\restart.ps1</code>（仓库根跑；起完回显代码指纹，当场能看见换成没换成）；手工起是 <code style={{ background: "#f6f8fa", padding: "1px 5px", borderRadius: 4 }}>cd app && python main.py</code>。</div>
          </div>
        </Panel>
      )}

      <div style={{ display: "flex", gap: 12, alignItems: "center", marginBottom: 10, flexWrap: "wrap" }}>
        <Btn tone="primary" onClick={save} disabled={!dirty.length || busy}>
          {busy ? "处理中…" : `保存 ${dirty.length} 项改动`}
        </Btn>
        <Btn onClick={reload}>重新读取</Btn>
        <span style={{ fontSize: 12, color: C.mute }}>
          {scoped
            ? <>这一家的值 &gt; 平台那一份（DB 覆盖 &gt; 环境变量 &gt; 代码默认）；这一屏只摆{` `}
              {gv.keys.reduce((n, g) => n + (groups[g] || []).length, 0)} 格这一家改得动的，
              其余那些是这台机器怎么跑的，改了会影响别家</>
            : <>优先级：DB 覆盖 &gt; 环境变量 &gt; 代码默认；留空 = 不改。</>}
          {`方言：${meta.dialect}`}
        </span>
      </div>

      <div
        style={{
          display: "flex",
          gap: 6,
          flexWrap: "wrap",
          marginBottom: 12,
          paddingBottom: 8,
          borderBottom: `1px solid ${C.line}`,
        }}
      >
        {gv.keys.map((g) => {
          const n = dirtyCount(draft, groups[g] || []);
          const on = g === gv.active;
          return (
            <button
              key={g}
              type="button"
              onClick={() => pickGroup(g)}
              style={{
                fontSize: 12,
                padding: "5px 10px",
                borderRadius: 6,
                cursor: "pointer",
                border: `1px solid ${on ? C.blue : C.line}`,
                background: on ? "#eef4ff" : "#fff",
                color: on ? C.blue : C.dim,
                fontWeight: on ? 600 : 400,
              }}
            >
              {g} {(groups[g] || []).length}
              {n > 0 && <span style={{ color: C.amber }}> · 待保存 {n}</span>}
            </button>
          );
        })}
      </div>

      <Panel title={`${gv.active}（${items.length} 项）`} style={{ marginBottom: 12 }}>
        <div style={{ fontSize: 12, color: C.mute, marginBottom: 8 }}>
          {scoped ? (SCOPED_HINT[gv.active] || GROUP_HINT[gv.active]) : GROUP_HINT[gv.active]}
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
                          self={self}
                          onChange={(v) => setDraft((d) => ({ ...d, [it.key]: v }))}
                        />
                        {it.source === (scoped ? "tenant" : "db") && (
                          <Btn onClick={() => resetOne(it.key)}
                            title={scoped ? "撤掉这一家的覆盖，跟回平台那一份"
                              : "删掉 DB 覆盖，回到 env/默认"}>
                            {scoped ? "跟平台" : "恢复默认"}
                          </Btn>
                        )}
                      </div>
                    </div>
                  ) : (
                    <span style={{ color: C.mute }}>
                      {`只读（${it.value}）`}
                    </span>
                  )}
                </td>
                <td style={{ padding: "6px" }}>
                  <Badge
                    color={it.source === "tenant" ? C.green
                      : it.source === "db" ? C.blue : it.source === "env" ? C.amber : C.mute}
                  >
                    {it.source === "tenant" ? "这一家"
                      : it.source === "db" ? "DB 覆盖"
                        : it.source === "env" ? "环境变量" : "默认"}
                  </Badge>
                  {/* 盖过的那格要看得见「撤掉会落到哪儿」，否则客户不敢点「跟平台」 */}
                  {scoped && it.source === "tenant" && (
                    <div style={{ fontSize: 11, color: C.mute, marginTop: 2 }}>
                      平台 {it.platform_value === "" ? "—" : String(it.platform_value)}
                    </div>
                  )}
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
    </div>
  );
}
