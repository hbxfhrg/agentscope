import { useEffect, useMemo, useState } from "react";
import * as api from "./api.js";

// 编排台「参数配置」那一屏：一条流程跑起来要用、但调接口的人不会给的那些值。
//
// 这一屏原来读不懂。三栏并排、每栏一个抽象名字（提示词变量 / 入参默认值 / 运行参数别名），
// 说明里写的是「prompt 指纹」「回落链」，而正文一个空都没挖的时候三栏都写着「0 个」——
// 业务看不出这些格子跟自己的流程有什么关系。所以按**填的人手上有几件事**重排：
//
//   一、正文里留的空 —— 后端扫生效正文现算出有哪些空（slots），逐个填；
//   二、接口没传的字段 —— 字段名从流程代码现读，直接铺成一行行，不用人自己想起名；
//   三、现在生效的运行参数 —— 只读，本来就不需要动手。
//
// 主轴是 slots 而不是参数表：空位在正文里，那个事实由提示词那一侧说了算。参数表里建了、
// 正文却没用到的那一行仍然列出来（后端叫 orphans），但当面说清「填了也不影响模型收到的内容」。
//
// 名字能不能用、能不能删、别名指得对不对，判断全在后端 —— 那份规则要和渲染、校验器共用。

const box = { border: "1px solid #d0d7de", borderRadius: 6, padding: "8px 10px", margin: "6px 0" };
const small = { fontSize: 11, color: "#57606a", lineHeight: 1.7 };
const warn = { ...small, marginTop: 4, color: "#9e6a03" };
const shown = { fontSize: 12, marginTop: 4, whiteSpace: "pre-wrap", wordBreak: "break-all" };
const input = {
  width: "100%",
  boxSizing: "border-box",
  padding: "5px 7px",
  border: "1px solid #d0d7de",
  borderRadius: 6,
  background: "#fff",
  color: "#1f2328",
  fontSize: 12,
};
const btn = (primary, disabled) => ({
  padding: "4px 10px",
  border: primary ? "0" : "1px solid #d0d7de",
  borderRadius: 6,
  background: primary ? (disabled ? "#eaeef2" : "#1f6feb") : "transparent",
  // 白字只配蓝底；置灰以后底变浅，字必须跟着换成浅底上的深灰字
  color: primary ? (disabled ? "#57606a" : "#fff") : "#1f2328",
  cursor: disabled ? "not-allowed" : "pointer",
  fontSize: 12,
});
// 描边不填底：同一支警示字落在黄底（#fff8c5）上只有 4.31，白底上才够 4.65。
const chip = {
  fontSize: 11,
  color: "#9e6a03",
  border: "1px solid #9e6a03",
  borderRadius: 10,
  padding: "1px 7px",
};

// 别名回的是回落链的层标签原值，中文说法和「提示词」那一屏一致；后端不再抄一份对照表。
const SOURCE_LABEL = {
  node: "本节点",
  flow: "公共段",
  settings: "设置中心",
  global: "设置中心 · 默认大模型",
  env: ".env",
  default: "代码兜底",
};

function Field({ label, children }) {
  return (
    <div style={{ marginTop: 6 }}>
      <div style={{ ...small, marginBottom: 3 }}>{label}</div>
      {children}
    </div>
  );
}

function Section({ title, sub, action, intro, children }) {
  return (
    <div style={{ marginTop: 20, minWidth: 0 }}>
      <div style={{ display: "flex", alignItems: "baseline", gap: 8, flexWrap: "wrap" }}>
        <b style={{ fontSize: 14 }}>{title}</b>
        <span style={small}>{sub}</span>
        {action && <span style={{ marginLeft: "auto" }}>{action}</span>}
      </div>
      <div style={{ ...small, marginTop: 3 }}>{intro}</div>
      {children}
    </div>
  );
}

/**
 * 一行的两种状态：读 / 改。三类参数共用这一个组件，差别全由外面传进来的 `head` 和
 * `valueLine` 说清楚 —— 组件内部不认「这是变量还是字段」，以后加一栏不用回来堆分支。
 *
 * `name` 是这一行**应该**叫什么：正文里留的空、接口里读到的字段名，名字都在别处定好了，
 * 这里只负责填值。没有 `name` 也没 `row` 就是「自己起一个名字」那种新建。
 * `isNew` 时名字可编辑；已存在的行名字锁死：它是主键的一半，改名等于换一行，
 * 老正文还会指着老名字。
 */
function Item({ kind, row, isNew, name, meta, head, valueLine, onSaved, onMsg, onClose }) {
  const seed = () => ({
    name: row?.name || name || "",
    value: row?.value || "",
    label: row?.label || "",
    note: row?.note || "",
    binds_to: row?.binds_to || "",
  });
  const [draft, setDraft] = useState(seed);
  const [open, setOpen] = useState(Boolean(isNew));
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");

  const save = async () => {
    setErr("");
    setBusy(true);
    try {
      const r = await api.saveParam({ type: meta.type, kind, ...draft, name: draft.name.trim() });
      if (!r.ok) {
        setErr(r.error || "没存进去");
        return;
      }
      onMsg(`已保存「${draft.name.trim()}」，下一批任务就按这一版`);
      await onSaved();
      // 存完就回读态：这一行的新值是刚从服务取回来的，留着编辑框等于让人再确认一遍自己刚打的字
      if (isNew) onClose?.();
      else setOpen(false);
    } finally {
      setBusy(false);
    }
  };

  const remove = async () => {
    setErr("");
    setBusy(true);
    try {
      const r = await api.deleteParam(meta.type, row.name);
      // 「还被 N 处正文引用」那句由后端说，它知道是哪几段
      if (!r.ok) {
        setErr(r.error || "没删掉");
        return;
      }
      onMsg(`已删除「${row.name}」`);
      await onSaved();
    } finally {
      setBusy(false);
    }
  };

  const blocked = busy || !draft.name.trim() || (kind === "alias" && !draft.binds_to);

  return (
    <div style={open ? { ...box, borderColor: "#1f6feb" } : box}>
      <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
        <b style={{ fontSize: 13 }}>
          {kind === "prompt" && !isNew ? `{${draft.name}}` : draft.name || "（还没起名）"}
        </b>
        {row?.label && <span style={{ fontSize: 12, color: "#57606a" }}>{row.label}</span>}
        {isNew && <span style={chip}>新建</span>}
        {kind === "alias" && !isNew && (
          <span style={{ ...small, marginLeft: "auto" }}>只读，不用填</span>
        )}
      </div>
      {head && <div style={{ ...small, marginTop: 3 }}>{head}</div>}
      {!open && valueLine}
      {open ? (
        <>
          <Field
            label={isNew
              ? "名字（中文也行，如 门店名。正文里要写同名的花括号才用得上）"
              : "名字（它是主键的一半：改名字等于换一行，老正文还会指着老名字）"}
          >
            <input
              style={isNew ? input : { ...input, background: "#f6f8fa", color: "#57606a" }}
              value={draft.name}
              readOnly={!isNew}
              maxLength={meta.max_name_chars}
              autoFocus={isNew}
              placeholder={isNew && kind === "prompt" ? "门店名" : ""}
              onChange={(e) => setDraft({ ...draft, name: e.target.value })}
            />
          </Field>
          {kind === "alias" ? (
            <Field label="看哪一层的值（这里不存值，每次现取）">
              <select
                style={input}
                value={draft.binds_to}
                onChange={(e) => setDraft({ ...draft, binds_to: e.target.value })}
              >
                <option value="">— 选一个 —</option>
                {(meta.alias_targets || []).map((t) => (
                  <option key={t.binds_to} value={t.binds_to}>{t.label}</option>
                ))}
              </select>
            </Field>
          ) : (
            <Field
              label={kind === "input"
                ? "默认值（提交时没带这个字段就用它，带了以带的为准）"
                : "填什么（模型收到的就是这段文字）"}
            >
              <textarea
                style={{ ...input, minHeight: 68, resize: "vertical" }}
                value={draft.value}
                maxLength={meta.max_value_chars}
                onChange={(e) => setDraft({ ...draft, value: e.target.value })}
              />
            </Field>
          )}
          <Field label="中文名（页面上给业务看的叫法，可不填）">
            <input style={input} value={draft.label}
              onChange={(e) => setDraft({ ...draft, label: e.target.value })} />
          </Field>
          <Field label="备注（为什么是这个值，留给下一个人看）">
            <input style={input} value={draft.note}
              onChange={(e) => setDraft({ ...draft, note: e.target.value })} />
          </Field>
          {kind === "prompt" && isNew && meta.reserved.length > 0 && (
            <div style={warn}>
              先别用这几个名：{meta.reserved.join(" / ")} —— 那是程序自己往里填内容的，占了存不进去。
            </div>
          )}
          {err && <div style={{ fontSize: 12, color: "#cf222e", marginTop: 6 }}>{err}</div>}
          <div style={{ display: "flex", gap: 6, marginTop: 8 }}>
            <button style={btn(true, blocked)} disabled={blocked} onClick={save}>保存</button>
            <button style={btn(false)} onClick={() => { if (isNew) onClose?.(); else { setOpen(false); setDraft(seed()); } setErr(""); }}>
              算了
            </button>
          </div>
        </>
      ) : (
        <div style={{ display: "flex", gap: 6, marginTop: 6, alignItems: "center", flexWrap: "wrap" }}>
          <button
            style={btn(kind !== "alias" && !row?.value, false)}
            onClick={() => { setErr(""); setDraft(seed()); setOpen(true); }}
          >
            {kind === "alias" ? "换看哪一层" : row?.value ? "改" : "填值"}
          </button>
          {/* 还没落库的行没有可删的东西：这时「删」只会打到后端拿一个「不存在」。 */}
          {row && (
            <button style={btn(false)} disabled={busy} onClick={remove}>删除</button>
          )}
          {err && <span style={{ fontSize: 12, color: "#cf222e" }}>{err}</span>}
        </div>
      )}
    </div>
  );
}

const place = (r) => `${r.node_label}·${r.part_label}`;

export default function ParamsPanel({ type, onMsg, onSwitchTab, editableText }) {
  const [meta, setMeta] = useState(null);
  const [loadErr, setLoadErr] = useState("");
  const [adding, setAdding] = useState(""); // "prompt" | "alias" | ""

  const load = () =>
    api.configParams(type).then((r) => {
      if (!r.ok) {
        setLoadErr(r.error || "读不到参数");
        return;
      }
      setLoadErr("");
      setMeta(r.data);
    });

  useEffect(() => {
    setMeta(null);
    setLoadErr("");
    setAdding("");
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [type]);

  const rows = useMemo(() => {
    const by = {};
    (meta?.params || []).forEach((r) => { by[r.name] = r; });
    return by;
  }, [meta]);

  if (loadErr) return <div style={{ fontSize: 13, color: "#cf222e" }}>{loadErr}</div>;
  if (!meta) return <div style={{ fontSize: 13, color: "#57606a" }}>参数读取中…</div>;

  const slots = meta.slots || [];
  const orphans = meta.orphans || [];
  const aliases = (meta.params || []).filter((r) => r.kind === "alias");
  const inputs = (meta.params || []).filter((r) => r.kind === "input");
  const fields = meta.input_fields || [];
  // 存过、但流程代码里读不到这个字段名：多半是名字打错了，那一行永远不会被取用
  const stray = inputs.filter((r) => !fields.includes(r.name));
  const common = { meta, onSaved: load, onMsg };

  return (
    <div style={{ paddingBottom: 8, maxWidth: 880 }}>
      <div style={{ ...box, background: "#fff", fontSize: 12, lineHeight: 1.9 }}>
        调接口的人通常只给一段业务文本，<b>其余要用的值从这一屏拿</b>。
        改的都是数据：落一行，下一批任务就按这一版走；删掉那一行就回到默认。
        <span style={{ color: "#57606a" }}>
          这一页只影响 {meta.flow_name}；接口收哪些字段、怎么调，写在隔壁「接口示例」那一屏。
        </span>
      </div>

      <Section
        title="一、正文里留的空"
        intro={
          editableText ? (
            <>
              提示词正文里写 <code>{"{门店名}"}</code>，这里给「门店名」填一个值，模型收到的就是填好的那一句。
              想让某个值能在这一屏改，得先在「提示词」那一屏把它写成一个空。
            </>
          ) : (
            <>
              这条流程的正文写在流程代码里，<b>这一栏配不了</b>：没有能在这一屏填的空，
              自己建一个变量也不会有任何一步读到它。这条流程能配的是下面两栏。
            </>
          )
        }
        sub={
          editableText
            ? (slots.length ? `${slots.length} 处（扫的是现在真正生效的那份正文）` : "一处都没有")
            : "正文在代码里"
        }
        action={editableText
          ? <button style={btn(false)} onClick={() => setAdding("prompt")}>自己起一个名字</button>
          : null}
      >
        {adding === "prompt" && (
          <Item kind="prompt" isNew {...common} onClose={() => setAdding("")} />
        )}

        {slots.map((s) => (
          <Item
            key={s.name}
            kind="prompt"
            row={rows[s.name]}
            name={s.name}
            {...common}
            head={
              <>用在 {s.refs.length} 段：{s.refs.slice(0, 4).map(place).join("、")}
                {s.refs.length > 4 ? ` 等 ${s.refs.length} 段` : ""}</>
            }
            valueLine={s.defined ? (
              s.value ? (
                <div style={shown}>{s.value}</div>
              ) : (
                <div style={warn}>
                  这一行建了但还没填值：模型收到的就是空字符串，那句正文等于少了这块内容。
                </div>
              )
            ) : (
              <div style={warn}>
                正文写了 <code>{"{" + s.name + "}"}</code>，但这一页还没建它：填充是空操作，
                模型收到的就是「{"{" + s.name + "}"}」这几个字。点下面「填值」存一行，
                或者回提示词把那对花括号去掉。
              </div>
            )}
          />
        ))}

        {slots.length === 0 && adding !== "prompt" && editableText && (
          <div style={{ ...box, borderStyle: "dashed" }}>
            <div style={{ fontSize: 12, lineHeight: 1.8 }}>
              现在<b>没有空要填</b>：这条流程的正文里一个花括号都没留 —— 每一句要么写死了，
              要么那个值是程序自己填的（<code>{"{对话}"}</code>、<code>{"{值域}"}</code> 这类，
              在这儿填了也会被覆盖回去，所以不列在这一栏）。
              <div style={{ ...small, marginTop: 4 }}>
                想加一个空：去「提示词」那一屏，把正文里那几个字换成 <code>{"{你的名字}"}</code> 存下来，
                回到这一屏就多出<em>一行</em>给你填值。
              </div>
              {onSwitchTab && (
                <button style={{ ...btn(false), marginTop: 6 }} onClick={() => onSwitchTab("prompt")}>
                  去提示词那一屏
                </button>
              )}
            </div>
          </div>
        )}

        {orphans.map((n) => (
          <Item
            key={`orphan-${n}`}
            kind="prompt"
            row={rows[n]}
            {...common}
            head={
              <>这一行建了，但<em>没有一段正文写 {"{" + n + "}"}</em>：填了也不影响模型收到的内容。
                要么去提示词里用它，要么删掉这一行。</>
            }
            valueLine={rows[n]?.value
              ? <div style={shown}>{rows[n].value}</div>
              : <div style={small}>（还没填值）</div>}
          />
        ))}
      </Section>

      <Section
        title="二、接口没传的字段"
        intro="提交任务时没带这个字段，就用这里的值；带了以带的为准。不填就是不设预设，不传时那个字段没有值。"
        sub={fields.length ? `${fields.length} 个字段（名字现读流程代码）` : "没从流程代码里读出来"}
      >
        {fields.map((f) => {
          const r = inputs.find((x) => x.name === f);
          // 已有预设时不许再说「现在没预设」：同一行两句相反的话，读的人不知道信哪句。
          return (
          <Item
            key={`field-${f}`}
            kind="input"
            name={f}
            row={r}
            {...common}
            head={r?.note ? `备注：${r.note}` : (r ? "" : "现在没预设：不传这个字段就是没有这个值")}
            valueLine={r?.value
              ? <div style={shown}>没传时用：<b>{r.value}</b></div>
              : <div style={small}>（没预设）</div>}
          />);
        })}
        {stray.map((r) => (
          <Item
            key={`stray-${r.name}`}
            kind="input"
            row={r}
            {...common}
            head={<>流程的步骤里没读到这个字段名，可能是名字打错了：这一行存着，但跑的时候没人取它。</>}
            valueLine={<div style={shown}>{r.value || "（还没填值）"}</div>}
          />
        ))}
      </Section>

      <Section
        title="三、现在生效的运行参数"
        intro={
          <>
            这一栏不用动手：每一步打哪个模型、开不开思考，改的地方在「提示词」那一屏和设置中心。
            这里只把<em>下一次调用真会用的那个值</em>摆出来看一眼 —— 本表不留副本，
            抄一份进来就是第二份事实，两处迟早各说各话。
          </>
        }
        sub={aliases.length ? `${aliases.length} 项，值每次现取` : "还没摆项上来"}
        action={<button style={btn(false)} onClick={() => setAdding("alias")}>摆一项上来</button>}
      >
        {adding === "alias" && <Item kind="alias" isNew {...common} onClose={() => setAdding("")} />}
        {aliases.map((r) => (
          <Item
            key={`alias-${r.name}`}
            kind="alias"
            row={r}
            {...common}
            head={
              <>看的是：{(meta.alias_targets || []).find((t) => t.binds_to === r.binds_to)?.label
                || r.binds_to}</>
            }
            valueLine={
              <div style={{ ...shown, lineHeight: 1.7 }}>
                现在 ={" "}
                <b style={{ color: r.resolved?.error ? "#cf222e" : "#1a7f37" }}>
                  {r.resolved?.error || r.resolved?.value || "（空）"}
                </b>
                {r.resolved?.source && (
                  <span style={{ color: "#57606a" }}>
                    {" "}（{SOURCE_LABEL[r.resolved.source] || r.resolved.source}）
                  </span>
                )}
              </div>
            }
          />
        ))}
        {aliases.length === 0 && adding !== "alias" && (
          <div style={{ ...box, borderStyle: "dashed", ...small }}>
            点右上「摆一项上来」，选一个（比如「设置中心 · 默认大模型」，或某个节点 · 模型），
            这一栏就常驻显示它现在读到的值。
          </div>
        )}
      </Section>
    </div>
  );
}
