import { useEffect, useMemo, useRef, useState } from "react";
import * as api from "./api.js";

// 整份模板的编辑器：一框 = 模型收到的一条消息（system 或 user）的全部正文。
//
// 为什么单开一层：这一框动辄几千字，节与节之间的顺序、小标题、空行才是要调的东西，
// 把它们塞进右侧那条窄栏里，等于让人在一列里改一篇文章 —— 改完看不见全貌，也说不清
// 哪儿和代码里那份不一样。所以这里给一整屏，段清单里那一行只做入口。
//
// 花括号有两种，页面必须当场分得清，这是「在哪里用基本上都不清楚」的根：
//   {persona} {dim_defs} {dialogue}… = 程序往里填内容的槽位，名字不许自己造；
//   {品牌名} = 业务在「参数」页签建的预设变量，先填变量再填槽位。
// 槽位少了不报错（format 会原样留着），所以少写一个花括号这种事由服务端的写入校验挡；
// 页面上再把「这次会脱钩的块」当场列出来，不等人去对两份正文。

const small = { fontSize: 11, color: "#8b949e", lineHeight: 1.7 };
const btn = (primary, disabled) => ({
  padding: "4px 10px",
  border: primary ? "0" : "1px solid #30363d",
  borderRadius: 6,
  background: primary ? (disabled ? "#30363d" : "#1f6feb") : "transparent",
  color: "#e6edf3",
  cursor: disabled ? "not-allowed" : "pointer",
  fontSize: 12,
});
const code = { fontFamily: "Consolas, 'Courier New', monospace" };

// 槽位是不是还在这份草稿里（写成 {x} 才算；{{x}} 是转义后的字面文本，不算）
const hasSlot = (text, name) => new RegExp(`\\{${name}\\}`).test(text || "");

// 把一块内容贴进模板正文前必须翻倍花括号：红线、输出契约里本来就写着 JSON 例子，
// 直接粘会被 format 当成占位符。填进槽位的值不需要这一步（那是程序填的，不再过一遍）。
// 唯一的例外是 {品牌名} 这类业务预设变量：它们在 format 之前由参数页填掉，翻倍以后
// 就变成字面的 {品牌名}，变量等于白配 —— 所以先藏起来，转完义再放回去。
const materialize = (text, varNames) => {
  const names = new Set(varNames || []);
  const keep = [];
  const hidden = String(text || "").replace(/\{([^{}\n]*)\}/g, (m, inner) => {
    if (!names.has(inner.trim())) return m;
    keep.push(m);
    return `\u0000${keep.length - 1}\u0000`;
  });
  return hidden
    .replace(/\{/g, "{{")
    .replace(/\}/g, "}}")
    .replace(/\u0000(\d+)\u0000/g, (_, i) => keep[Number(i)]);
};

export default function TemplateEditor({
  type, owner, part, vars, dangling, onMsg, onSaved, onClose,
}) {
  const [detail, setDetail] = useState(null);
  const [draft, setDraft] = useState("");
  const [loadErr, setLoadErr] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");
  const [ok, setOk] = useState(false); // 已勾上「这几块不再跟随公共段」
  const [showDefault, setShowDefault] = useState(false);
  const [varDrafts, setVarDrafts] = useState({}); // 变量名 -> 正在打的值
  const [varBusy, setVarBusy] = useState(false);
  const [varMsg, setVarMsg] = useState("");
  const areaRef = useRef(null);

  useEffect(() => {
    let alive = true;
    setDetail(null);
    setErr("");
    setOk(false);
    api
      .configPrompt(type, owner.node, part.key)
      .then((r) => {
        if (!alive) return;
        if (r.ok) {
          setDetail(r.data);
          setDraft(r.data.effective ?? "");
        } else {
          setLoadErr(r.error || "这一段读不出来");
        }
      })
      .catch((e) => alive && setLoadErr("读取失败: " + e.message));
    return () => {
      alive = false;
    };
  }, [type, owner.node, part.key]);

  useEffect(() => {
    const onKey = (e) => e.key === "Escape" && onClose();
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  // 槽位的中文名和「这一块现在是什么内容」都从同节点的段清单里现取：persona → 「角色设定」
  // + 那段生效正文。后端不用另发一份对照表，也不会出现「页面上的名字和段清单不是一回事」。
  const slotInfo = useMemo(() => {
    const sibling = (name) => (owner.parts || []).find((x) => x.key === name);
    const need = detail?.placeholders || [];
    const opt = detail?.optional || [];
    return [...need, ...opt].map((name) => {
      const s = sibling(name);
      return {
        name,
        label: s?.label || name,
        optional: opt.includes(name),
        kept: hasSlot(draft, name),
        // 只有「同名的那一段」有生效正文时才谈得上展开；{dialogue} {dim_defs} 这类
        // 是运行时才知道的内容，页面上没有可贴的文字。
        text: s?.effective || "",
      };
    });
  }, [detail, owner.parts, draft]);

  const dropped = slotInfo.filter((s) => !s.optional && !s.kept);
  const materialized = slotInfo.filter((s) => s.optional && !s.kept);
  const over = detail ? draft.length > detail.max_chars : false;
  const dirty = detail ? draft !== detail.effective : false;

  const insert = (name) => {
    const el = areaRef.current;
    const tok = `{${name}}`;
    if (!el) return setDraft((d) => d + tok);
    const s = el.selectionStart ?? draft.length;
    const e = el.selectionEnd ?? s;
    setDraft(draft.slice(0, s) + tok + draft.slice(e));
    requestAnimationFrame(() => {
      el.focus();
      el.setSelectionRange(s + tok.length, s + tok.length);
    });
  };

  const expand = (s) => {
    const tok = `{${s.name}}`;
    const literal = materialize(s.text, (vars || []).map((v) => v.name));
    setDraft(
      draft.includes(tok)
        ? draft.split(tok).join(literal)
        : `${draft.replace(/\s+$/, "")}\n\n${literal}`,
    );
  };

  const save = async () => {
    setErr("");
    setBusy(true);
    const r = await api
      .savePrompt({
        type, node: owner.node, part: part.key, content: draft,
        updated_by: "编排台", materialize: dropped.length > 0,
      })
      .catch((e) => ({ ok: false, error: e.message }));
    setBusy(false);
    if (!r.ok) {
      setErr(r.error || "没存进去");
      return;
    }
    onSaved({ node: owner.node, part: part.key, effective: r.data.effective,
              source: r.data.source, detached: r.data.detached || [] });
    onMsg(
      `已保存 ${owner.node} / ${part.label}（生效指纹 ${r.data.effective_sha1}）` +
      (r.data.detached?.length
        ? `；${r.data.detached.map((s) => `{${s}}`).join(" ")} 已按你写的文字固定，不再跟随公共段`
        : ""),
    );
    onClose();
  };

  const reset = async () => {
    setErr("");
    setBusy(true);
    const r = await api.resetPrompt(type, owner.node, part.key).catch((e) => ({ ok: false, error: e.message }));
    setBusy(false);
    if (!r.ok) {
      setErr(r.error || "没能回落");
      return;
    }
    onSaved({ node: owner.node, part: part.key, removed: true });
    onMsg(`已回落 ${owner.node} / ${part.label}（删掉 ${r.data.deleted} 行覆盖，回到${detail?.source === "flow" ? "公共段那份" : "代码默认那份"}）`);
    onClose();
  };

  // 变量值就地改：以前这一屏底下只留一句「值在隔壁参数页配」，结果是改一份正文的人
  // 要跳到另一个层里找那个花括号，再跳回来对。存的是同一行 flow_params，两个入口
  // 读的是同一份底账，所以这里写完照样要重拉段清单（字数、引用数都会跟着变）。
  const saveVar = async (name, value) => {
    setVarBusy(true);
    setVarMsg("");
    const r = await api
      .saveParam({ type, name, kind: "prompt", value, updated_by: "编排台" })
      .catch((e) => ({ ok: false, error: e.message }));
    setVarBusy(false);
    if (!r.ok) {
      setVarMsg(`「${name}」没存进去：${r.error || "未知错误"}`);
      return;
    }
    setVarDrafts((d) => {
      const n = { ...d };
      delete n[name];
      return n;
    });
    onSaved?.();
    setVarMsg(`已存「${name}」= ${value || "（空）"}，下一次运行的正文按这个值拼`);
    onMsg(`已存变量 ${name}`);
  };

  if (loadErr) {
    return (
      <Layer onClose={onClose} title="整份模板">
        <div style={{ fontSize: 13, color: "#ff7b72" }}>{loadErr}</div>
      </Layer>
    );
  }
  if (!detail) {
    return (
      <Layer onClose={onClose} title="整份模板">
        <div style={{ fontSize: 12, color: "#8b949e" }}>正文读取中…</div>
      </Layer>
    );
  }

  return (
    <Layer
      onClose={onClose}
      title={`${part.label} · ${owner.label || owner.node}`}
      subtitle={
        <>
          {owner.node}
          <span style={{ ...small, marginLeft: 8 }}>
            {detail.scope === "system" ? "这条消息进 system" : "这条消息进 user"}
          </span>
        </>
      }
      badge={
        <span style={{ ...small, color: detail.overridden ? "#7ee787" : "#8b949e" }}>
          {detail.source === "flow" ? "现在生效的是公共段那一份"
            : detail.source === "node" ? "本节点已覆盖" : "代码默认"}
        </span>
      }
    >
      <div style={{ ...small, marginTop: 0 }}>{detail.hint}</div>

      <div style={{ display: "flex", gap: 6, flexWrap: "wrap", margin: "8px 0 4px" }}>
        {slotInfo.map((s) => (
          <span key={s.name} style={{ display: "flex", alignItems: "center", gap: 2 }}>
            <button
              onClick={() => insert(s.name)}
              title={s.kept ? "点一下插到光标处；要换成自己写的文字用右边那个「展开」"
                            : "这份正文里没有它了"}
              style={{
                ...btn(false),
                ...code,
                fontSize: 11,
                padding: "3px 7px",
                border: `1px solid ${s.kept ? "#30363d" : "#9e6a03"}`,
                color: s.kept ? "#8b949e" : "#e3b341",
                borderRadius: "6px 0 0 6px",
              }}
            >
              {`{${s.name}}`} {s.label}
              {!s.kept && (s.optional ? " · 没写" : " · 已按文字固定")}
            </button>
            {s.text && (
              <button
                onClick={() => expand(s)}
                title={`把 {${s.name}} 换成这一段现在生效的文字（${s.text.length} 字）`}
                disabled={!s.kept}
                style={{
                  ...btn(false, !s.kept),
                  fontSize: 11,
                  padding: "3px 7px",
                  borderRadius: "0 6px 6px 0",
                  border: "1px solid #30363d",
                  borderLeft: "0",
                }}
              >
                展开成文字
              </button>
            )}
          </span>
        ))}
      </div>
      <div style={small}>
        上面这些花括号是程序往里填内容的槽位，点一下插到光标处；名字由后端给，自己造一个存不进去。
      </div>

      <VarStrip
        vars={vars || []}
        missing={(dangling || []).filter(
          (d) => d.node === owner.node && d.part === part.key
        )}
        drafts={varDrafts}
        onDraft={(name, v) => setVarDrafts((d) => ({ ...d, [name]: v }))}
        onSave={saveVar}
        busy={varBusy || busy}
        msg={varMsg}
        onInsert={(name) => insert(name)}
      />

      <textarea
        ref={areaRef}
        value={draft}
        spellCheck={false}
        onChange={(e) => setDraft(e.target.value)}
        style={{
          ...code,
          width: "100%",
          boxSizing: "border-box",
          minHeight: "48vh",
          marginTop: 8,
          resize: "vertical",
          fontSize: 12.5,
          lineHeight: 1.65,
          color: "#e6edf3",
          background: "#0d1117",
          border: `1px solid ${over || dropped.length ? "#9e6a03" : "#30363d"}`,
          borderRadius: 6,
          padding: 10,
        }}
      />

      <div style={{ ...small, marginTop: 4 }}>
        上限 {detail.max_chars} 字，当前 <b style={{ color: over ? "#ff7b72" : "#e6edf3" }}>{draft.length}</b> 字
        {over && <span style={{ color: "#ff7b72" }}> · 超了，保存会被拒</span>}
        {dirty && (
          <span style={{ color: "#ff7b72" }}>
            {" "}· 改了还没保存，库里生效的仍是上一版
          </span>
        )}
      </div>

      {/* 可选项没写是设计里的常态（总结默认就不带 {dialogue}），不该和「这块从此脱钩」
          用同一个警示框 —— 每次都黄一下，人就不信黄色了。 */}
      {materialized.length > 0 && dropped.length === 0 && (
        <div style={small}>
          这份正文里没有{" "}
          {materialized.map((s) => `{${s.name}}`).join(" ")} —— 这几块本来就是可选的，
          不写就是不给模型看，不算脱钩。
        </div>
      )}

      {dropped.length > 0 && (
        <div style={{ border: "1px solid #9e6a03", borderRadius: 6, padding: 8, marginTop: 8 }}>
          <div style={{ fontSize: 12, color: "#e3b341" }}>
            这份正文里没有 {dropped.map((s) => `{${s.name}}`).join(" ")} 了
          </div>
          <div style={small}>
            这几块从此<b style={{ color: "#e6edf3" }}>不再跟随公共段</b>
            ：改「角色设定」「三条红线」那类公共段、改维度值域，都不会再进到这一块里来；
            内容由这份文字负责。每次任务的 quality 会留一行「已字面化」的账，编排台的
            段清单上也会挂同样一句。
          </div>
          <label style={{ ...small, display: "block", marginTop: 6, cursor: "pointer" }}>
            <input
              type="checkbox"
              checked={ok}
              onChange={(e) => setOk(e.target.checked)}
              style={{ marginRight: 6 }}
            />
            我确认：这几块以后由我写的文字负责
          </label>
        </div>
      )}

      {detail.default !== detail.effective && (
        <div style={{ marginTop: 8 }}>
          <button style={btn(false)} onClick={() => setShowDefault(!showDefault)}>
            {showDefault ? "收起代码里的默认正文" : "对照：代码里的默认正文"}
          </button>
          {showDefault && (
            <pre style={{ ...small, ...code, whiteSpace: "pre-wrap", background: "#161b22", border: "1px solid #30363d", borderRadius: 6, padding: 8, maxHeight: 220, overflow: "auto" }}>
              {detail.default}
            </pre>
          )}
        </div>
      )}

      {err && <div style={{ fontSize: 12, color: "#ff7b72", marginTop: 8 }}>{err}</div>}

      <div style={{ display: "flex", gap: 6, marginTop: 10, alignItems: "center" }}>
        <button
          style={btn(true, busy || !dirty || over || (dropped.length > 0 && !ok))}
          disabled={busy || !dirty || over || (dropped.length > 0 && !ok)}
          onClick={save}
        >
          {busy ? "保存中…" : "保存并生效"}
        </button>
        <button style={btn(false, busy || !detail.overridden)}
                disabled={busy || !detail.overridden} onClick={reset}>
          恢复默认
        </button>
        <button style={btn(false)} onClick={onClose}>取消（ESC）</button>
        {dropped.length > 0 && !ok && (
          <span style={small}>勾上上面那句确认才能保存</span>
        )}
        {detail.source === "flow" && (
          <span style={{ color: "#d29922", fontSize: 11 }}>
            现在读的是公共段那一份，保存会只改 {owner.node} 这一个节点
          </span>
        )}
      </div>
    </Layer>
  );
}

// 业务预设变量就地配值。这一屏底下以前只留一句「值在隔壁参数页配」，结果改正文的人要
// 跳到另一个层里找那个花括号、再跳回来对 —— 同一个意图两个入口，谁都不确定自己改的是
// 不是对方那一行。存的还是同一张 flow_params 表，只是把入口收进来了。
function VarStrip({ vars, missing, drafts, onDraft, onSave, busy, msg, onInsert }) {
  if (!vars.length && !missing.length) return null;
  return (
    <div style={{ border: "1px solid #30363d", borderRadius: 6, padding: 8, marginTop: 8 }}>
      <div style={small}>
        这些是业务预设变量：正文里写 <code style={code}>{"{品牌名}"}</code>，跑的时候按这里的值填。
        值落在「流程预设参数」那一行，和卡片上「参数」页看到的是同一份，改哪边都一样；
        单次任务还能在提交时传 <code style={code}>params</code> 只盖那一次。
      </div>
      {vars.map((v) => (
        <VarRow
          key={v.name}
          name={v.name}
          value={v.value ?? ""}
          refs={v.refs ?? 0}
          draft={drafts[v.name]}
          onDraft={onDraft}
          onSave={onSave}
          onInsert={onInsert}
          busy={busy}
        />
      ))}
      {missing.map((m) => (
        <VarRow
          key={m.name}
          name={m.name}
          value=""
          refs={0}
          undef
          draft={drafts[m.name]}
          onDraft={onDraft}
          onSave={onSave}
          onInsert={onInsert}
          busy={busy}
        />
      ))}
      {msg && <div style={{ ...small, color: "#7ee787", marginTop: 6 }}>{msg}</div>}
    </div>
  );
}

function VarRow({ name, value, refs, draft, undef, onDraft, onSave, onInsert, busy }) {
  const cur = draft ?? value;
  const dirty = cur !== value;
  return (
    <div style={{ display: "flex", alignItems: "center", gap: 6, marginTop: 6, flexWrap: "wrap" }}>
      <code style={{ ...code, color: undef ? "#e3b341" : "#7ee787", fontSize: 11, minWidth: 96 }}>
        {`{${name}}`}
      </code>
      <input
        value={cur}
        placeholder={undef ? "（正文用了它，还没建这一行）" : "（还没配值）"}
        onChange={(e) => onDraft(name, e.target.value)}
        style={{
          ...code,
          flex: "1 1 240px",
          fontSize: 12,
          padding: "3px 6px",
          color: "#e6edf3",
          background: "#161b22",
          border: `1px solid ${dirty ? "#9e6a03" : "#30363d"}`,
          borderRadius: 6,
        }}
      />
      <button
        style={btn(true, busy || !dirty)}
        disabled={busy || !dirty}
        onClick={() => onSave(name, cur)}
      >
        {busy ? "存中…" : undef ? "建这一行并存值" : "存这个值"}
      </button>
      <button style={btn(false)} onClick={() => onInsert(name)} title="插到正文的光标处">
        插进正文
      </button>
      <span style={small}>
        {dirty ? (
          <span style={{ color: "#ff7b72" }}>改了还没存</span>
        ) : undef ? (
          <span style={{ color: "#e3b341" }}>没建这行时，模型会原样看到这个花括号</span>
        ) : refs > 0 ? (
          `被 ${refs} 处正文引用`
        ) : (
          "建好了，还没有正文用它"
        )}
      </span>
    </div>
  );
}

function Layer({ title, subtitle, badge, onClose, children }) {
  return (
    <div
      onClick={onClose}
      style={{
        position: "fixed",
        inset: 0,
        background: "rgba(1,4,9,0.72)",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        zIndex: 60,
      }}
    >
      <div
        onClick={(e) => e.stopPropagation()}
        style={{
          width: "min(1120px, 96vw)",
          maxHeight: "92vh",
          display: "flex",
          flexDirection: "column",
          background: "#0d1117",
          border: "1px solid #30363d",
          borderRadius: 10,
          padding: 14,
        }}
      >
        <div style={{ display: "flex", alignItems: "center", gap: 8, marginBottom: 8 }}>
          <b style={{ fontSize: 14 }}>{title}</b>
          <span style={{ ...small, ...code }}>{subtitle}</span>
          {badge}
          <button style={{ ...btn(false), marginLeft: "auto" }} onClick={onClose}>
            关闭（ESC）
          </button>
        </div>
        <div style={{ overflowY: "auto", paddingRight: 4 }}>{children}</div>
      </div>
    </div>
  );
}
