// 设置页里的「大模型」这一屏：登记有哪些模型可用、每个模型认不认思考开关、谁正在用它。
//
// 为什么需要这一屏：模型名以前散在编排台和设置中心的自由文本框里，全仓没有一份清单，
// 加减一个模型只能去改 .env 再重启。现在 .env 里的模型名和那把钥匙都进了设置中心（热生效），
// 这一屏管的是「有哪些名字可选、这个名字的能力是什么」。
//
// 两条边界写在页面上，因为它们决定了这一屏能承诺什么：
//   清单是候选不是闸门 —— 档位里存的是名字字符串，停用/删行都不改已经在跑的调用；
//   能力声明才是真会改行为的那一格 —— 写成「不认这个参数」，这个模型的调用就不再下发
//   enable_thinking，而不是页面上开了、程序静默不发。
import { Fragment, useCallback, useEffect, useState } from "react";
import * as api from "./api.js";
import { invalidateModelChoices } from "./ModelSelect.jsx";
import { buildConfigHash } from "./settingsSubs.js";
import { Badge, Btn, C, Field, Panel, inputStyle, when } from "./ui.jsx";

const EMPTY = { name: "", label: "", purpose: "text", thinking: "auto", note: "" };
const STATUS_LABEL = { enabled: "启用中", disabled: "已停用" };
// 引用来自四层，颜色只用来一眼分开「页面上配的」和「代码/环境里写着的」
const REF_TINT = { node: C.blue, settings: C.green, env: C.amber, code: C.mute };

function ModelForm({ form, setForm, purposes, thinkingChoices, lockedName, busy, onSubmit, submitLabel }) {
  return (
    <div style={{ display: "flex", gap: 10, alignItems: "flex-end", flexWrap: "wrap" }}>
      <Field label="模型名（就是发给网关的那个字符串）">
        <input
          value={form.name}
          disabled={lockedName}
          onChange={(e) => setForm((f) => ({ ...f, name: e.target.value }))}
          placeholder="如 qwen3.8-flash"
          style={{ ...inputStyle, width: 200, fontFamily: "Consolas, monospace" }}
        />
      </Field>
      <Field label="中文名（可选，下拉里跟着名字一起显示）">
        <input
          value={form.label}
          onChange={(e) => setForm((f) => ({ ...f, label: e.target.value }))}
          placeholder="如 通义千问3.8 极速版"
          style={{ ...inputStyle, width: 170 }}
        />
      </Field>
      <Field label="用途">
        <select
          value={form.purpose}
          onChange={(e) => setForm((f) => ({ ...f, purpose: e.target.value }))}
          style={{ ...inputStyle, width: 90 }}
        >
          {purposes.map((p) => (
            <option key={p.key} value={p.key}>{p.label}</option>
          ))}
        </select>
      </Field>
      <Field label="认不认 enable_thinking（这一格真会改调用）">
        <select
          value={form.thinking}
          onChange={(e) => setForm((f) => ({ ...f, thinking: e.target.value }))}
          style={{ ...inputStyle, width: 190 }}
        >
          {thinkingChoices.map((t) => (
            <option key={t.key} value={t.key}>{t.label}</option>
          ))}
        </select>
      </Field>
      <Field label="备注（可选）">
        <input
          value={form.note}
          onChange={(e) => setForm((f) => ({ ...f, note: e.target.value }))}
          placeholder="档位、单价、什么时候上线"
          style={{ ...inputStyle, width: 220 }}
        />
      </Field>
      <Btn tone="primary" onClick={onSubmit} disabled={busy || !form.name.trim()}>
        {busy ? "处理中…" : submitLabel}
      </Btn>
      {lockedName && (
        <span style={{ fontSize: 11, color: C.mute, maxWidth: 260, lineHeight: 1.6 }}>
          名字不可改：改了等于把指着旧名字的档位全部悬空。要换名字是「登记新的 → 把档位指过去 → 删旧的」三步。
        </span>
      )}
    </div>
  );
}

export default function ModelsPanel() {
  const [snapshot, setSnapshot] = useState(null);
  const [creating, setCreating] = useState(false);
  const [form, setForm] = useState(EMPTY);
  const [editing, setEditing] = useState("");
  const [editForm, setEditForm] = useState(EMPTY);
  const [confirmDelete, setConfirmDelete] = useState("");
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState(null);

  const reload = useCallback(async () => {
    const r = await api.adminModels();
    if (!r.ok) {
      setMsg({ tone: "err", text: r.error || "模型清单读取失败" });
      return;
    }
    setSnapshot(r.data);
    invalidateModelChoices();
  }, []);

  useEffect(() => {
    reload();
  }, [reload]);

  async function run(fn, okText) {
    setBusy(true);
    try {
      const r = await fn();
      if (!r.ok) {
        setMsg({ tone: "err", text: r.error || "操作失败" });
        return null;
      }
      setMsg({ tone: "ok", text: okText });
      return r.data;
    } finally {
      setBusy(false);
    }
  }

  async function create() {
    const body = {
      name: form.name.trim(),
      label: form.label.trim(),
      purpose: form.purpose,
      thinking: form.thinking,
      note: form.note.trim(),
    };
    const data = await run(() => api.adminCreateModel(body), `「${body.name}」已登记`);
    if (!data) return;
    setForm(EMPTY);
    setCreating(false);
    reload();
  }

  async function patch(name, body, okText) {
    const data = await run(() => api.adminPatchModel(name, body), okText);
    if (data) reload();
    return data;
  }

  async function remove(rec) {
    // force 只在人看过「谁正在用」这一列之后才给；接口那边还会再拦一次，
    // 因为确认框弹出之后别人可能刚把某个档位指过来。
    const data = await run(
      () => api.adminDeleteModel(rec.name, (rec.refs || []).length > 0),
      `「${rec.name}」的登记行已删（指着这个名字的档位没动）`,
    );
    setConfirmDelete("");
    if (data) reload();
  }

  const items = (snapshot && snapshot.items) || [];
  const purposes = (snapshot && snapshot.purposes) || [{ key: "text", label: "文本" }];
  const thinkingChoices = (snapshot && snapshot.thinking_choices) || [{ key: "auto", label: "按模型族判（没表态）" }];

  return (
    <Panel
      title={`大模型清单（登记 ${snapshot?.registered ?? 0} · 在用未登记 ${snapshot?.unregistered ?? 0}）`}
      style={{ marginBottom: 12 }}
      right={
        <div style={{ display: "flex", gap: 6, alignItems: "center" }}>
          <Btn onClick={() => reload()}>重新读取</Btn>
          <Btn
            tone="primary"
            onClick={() => {
              setCreating((v) => !v);
              setEditing("");
            }}
          >
            {creating ? "收起" : "登记新模型"}
          </Btn>
        </div>
      }
    >
      <div style={{ fontSize: 12, color: C.mute, marginBottom: 10, lineHeight: 1.8 }}>
        这一屏管「有哪些名字可选、这个名字认不认思考开关」；编排台的模型框和设置中心的模型项都从这里取候选。
        打给网关的那把钥匙在
        <a href={buildConfigHash("模型调用")} style={{ color: C.blue, margin: "0 4px" }}>配置项 · 模型调用</a>
        那一格（只写不读），全清单共用；换端点（DASHSCOPE_BASE_URL）仍要重启。
        ASR 那两档转写模型不在这里 —— 它们打的是另一个端点，能力由厂商注册表声明。
      </div>

      {msg && (
        <div
          style={{
            marginBottom: 10,
            padding: "6px 10px",
            borderRadius: 6,
            fontSize: 12,
            background: msg.tone === "err" ? "#cf222e1a" : "#1a7f371a",
            color: msg.tone === "err" ? C.red : C.green,
            border: "1px solid currentColor",
          }}
        >
          {msg.text}
        </div>
      )}

      {creating && (
        <div
          style={{
            marginBottom: 12,
            padding: 10,
            border: `1px dashed ${C.blue}60`,
            borderRadius: 8,
          }}
        >
          <ModelForm
            form={form}
            setForm={setForm}
            purposes={purposes}
            thinkingChoices={thinkingChoices}
            busy={busy}
            onSubmit={create}
            submitLabel="登记"
          />
          <div style={{ fontSize: 11, color: C.mute, marginTop: 6, lineHeight: 1.7 }}>
            名字重不重、写法对不对，接口当场判；名字真不真（网关认不认）要跑一次任务才知道。
            「按模型族判」= 沿用今天的行为：名字以 qwen3 开头就下发 enable_thinking，否则不发。
          </div>
        </div>
      )}

      <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 12.5 }}>
        <thead>
          <tr style={{ textAlign: "left", color: C.dim, fontSize: 12 }}>
            {["模型名", "中文名", "用途", "思考开关", "状态", "谁正在用", "操作"].map((h) => (
              <th key={h} style={{ padding: "5px 4px", borderBottom: `1px solid ${C.line}`, whiteSpace: "nowrap" }}>
                {h}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {items.map((r) => {
            const refs = r.refs || [];
            const isEditing = editing === r.name;
            return (
              <Fragment key={r.name}>
                <tr style={{ borderTop: `1px solid ${C.line}` }}>
                  <td style={{ padding: "6px 4px" }}>
                    <div style={{ fontWeight: 600, fontFamily: "Consolas, monospace", wordBreak: "break-all" }}>
                      {r.name}
                    </div>
                    <div style={{ fontSize: 11, color: C.mute, marginTop: 2 }}>
                      {r.registered
                        ? `${when(r.created_at)} 登记${r.created_by ? ` · ${r.created_by}` : ""}`
                        : "还没登记：能力按模型族猜"}
                    </div>
                    {r.note && !isEditing && (
                      <div style={{ fontSize: 11, color: C.dim, marginTop: 2 }}>{r.note}</div>
                    )}
                  </td>
                  <td style={{ color: r.label ? C.text : C.mute }}>{r.label || "—"}</td>
                  <td>
                    <Badge color={r.purpose ? C.blue : C.amber}>{r.purpose_label}</Badge>
                  </td>
                  <td>
                    {/* auto 是这一屏要消掉的那一格：能力靠猜，就会出现「页面上开了思考、
                        程序静默不发这个参数」而账上还写着来自本节点 */}
                    <Badge color={r.thinking === "auto" ? C.amber : C.green} title={r.thinking}>
                      {r.thinking_label || r.thinking}
                    </Badge>
                  </td>
                  <td>
                    {r.registered ? (
                      <Badge color={r.status === "enabled" ? C.green : C.red}>
                        {STATUS_LABEL[r.status] || r.status}
                      </Badge>
                    ) : (
                      <Badge color={C.mute}>在用</Badge>
                    )}
                  </td>
                  <td style={{ maxWidth: 300 }}>
                    {refs.length ? (
                      refs.map((x, i) => (
                        <div key={i} style={{ fontSize: 11, color: REF_TINT[x.kind] || C.dim, lineHeight: 1.7 }}>
                          {x.where}
                        </div>
                      ))
                    ) : (
                      <span style={{ fontSize: 11, color: C.mute }}>没有档位指着它</span>
                    )}
                  </td>
                  <td>
                    <div style={{ display: "flex", gap: 4, flexWrap: "wrap" }}>
                      {r.registered ? (
                        <>
                          <Btn
                            onClick={() => {
                              setEditing(isEditing ? "" : r.name);
                              setCreating(false);
                              setEditForm({
                                name: r.name,
                                label: r.label || "",
                                purpose: r.purpose || "text",
                                thinking: r.thinking || "auto",
                                note: r.note || "",
                              });
                            }}
                          >
                            {isEditing ? "收起" : "修改"}
                          </Btn>
                          <Btn
                            disabled={busy}
                            onClick={() =>
                              patch(
                                r.name,
                                { status: r.status === "enabled" ? "disabled" : "enabled" },
                                r.status === "enabled"
                                  ? `「${r.name}」已停用：仍会照发，只是排到下拉末尾`
                                  : `「${r.name}」已启用`,
                              )
                            }
                          >
                            {r.status === "enabled" ? "停用" : "启用"}
                          </Btn>
                          <Btn onClick={() => setConfirmDelete(confirmDelete === r.name ? "" : r.name)}>
                            删除
                          </Btn>
                        </>
                      ) : (
                        <Btn
                          tone="primary"
                          onClick={() => {
                            setForm({ ...EMPTY, name: r.name });
                            setCreating(true);
                            setEditing("");
                          }}
                        >
                          登记它
                        </Btn>
                      )}
                    </div>
                  </td>
                </tr>

                {isEditing && (
                  <tr style={{ background: "#f6f8fa" }}>
                    <td colSpan={7} style={{ padding: "8px 6px" }}>
                      <ModelForm
                        form={editForm}
                        setForm={setEditForm}
                        purposes={purposes}
                        thinkingChoices={thinkingChoices}
                        lockedName
                        busy={busy}
                        submitLabel="保存这一行"
                        onSubmit={async () => {
                          const ok = await patch(
                            r.name,
                            {
                              label: editForm.label.trim(),
                              purpose: editForm.purpose,
                              thinking: editForm.thinking,
                              note: editForm.note.trim(),
                            },
                            `「${r.name}」已保存${editForm.thinking !== r.thinking ? "：能力声明下一次调用就按新的走" : ""}`,
                          );
                          if (ok) setEditing("");
                        }}
                      />
                    </td>
                  </tr>
                )}

                {confirmDelete === r.name && (
                  <tr style={{ background: "#fff8e6" }}>
                    <td colSpan={7} style={{ padding: "8px 6px", fontSize: 12, lineHeight: 1.8 }}>
                      {refs.length ? (
                        <>
                          <b style={{ color: C.red }}>{`还有 ${refs.length} 处正在用这个名字。`}</b>
                          {" 删掉登记行不会改这些档位（它们存的是名字字符串），只会让它从候选里消失、能力退回按模型族猜。"}
                          <div style={{ marginTop: 4 }}>
                            {refs.map((x, i) => (
                              <div key={i} style={{ fontSize: 11, color: REF_TINT[x.kind] || C.dim }}>
                                {x.where}
                              </div>
                            ))}
                          </div>
                        </>
                      ) : (
                        <span>没有档位指着它，删掉只是从候选里去掉这个名字。</span>
                      )}
                      <div style={{ display: "flex", gap: 8, marginTop: 6 }}>
                        <Btn tone="danger" disabled={busy} onClick={() => remove(r)}>
                          确认删除
                        </Btn>
                        <Btn onClick={() => setConfirmDelete("")}>取消</Btn>
                      </div>
                    </td>
                  </tr>
                )}
              </Fragment>
            );
          })}
          {!items.length && (
            <tr>
              <td colSpan={7} style={{ padding: 14, color: C.mute, textAlign: "center" }}>
                {snapshot ? "清单和引用都是空的：连代码兜底那一层都没读到，先看上面那条错误。" : "正在读取…"}
              </td>
            </tr>
          )}
        </tbody>
      </table>

      <div style={{ marginTop: 10, fontSize: 11, color: C.mute, lineHeight: 1.8 }}>
        {snapshot?.note}
        <div>
          「在用未登记」那几行是从编排台覆盖、设置中心现值、.env 现值、代码兜底四处现扫出来的，没有写进库 ——
          点「登记它」才算登记。历史任务的账单里记的是模型名字面量，删行不会让老账变成匿名 ID。
        </div>
      </div>
    </Panel>
  );
}