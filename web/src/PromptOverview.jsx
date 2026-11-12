import { useEffect, useMemo, useState } from "react";
import PromptPanel from "./PromptPanel.jsx";
import PromptParse from "./PromptParse.jsx";
import TemplateEditor from "./TemplateEditor.jsx";
import { small } from "./Layer.jsx";
import { effectNote } from "./mainTabs.js";
import { SOURCE_LABEL, isRuntime, usePromptMeta, wholeParts } from "./promptMeta.js";

// 一条流程的提示词总览：进来看第一眼就知道「模型每一步读到的是哪份文字、现在是谁说了算」。
//
// 为什么要有这一层：以前改提示词要先在流程图上选中一个结点，再去右栏切「提示词」页签，
// 再在段清单里认出哪两行标了「整份」——五步里有一步是要先知道该选哪个结点，而这个名字
// （extract_base 这种）是代码里的，业务人员没有理由知道。这一层把顺序反过来：先给全部
// 步骤按跑的先后排开，每行直接说它有几份正文、多少字、代码默认还是已被改过，点进去就是
// 那一整屏的模板编辑器。右栏那个页签没删，它管「我正在看这个结点，顺手改它」这条路。
//
// 挂的位置：编排台图上方大页签「提示词」的主区，不再是一整屏盖上去的弹层 —— 看流程、
// 看配置是同一层的两种看法，切换不该连左边的流程清单一起盖掉；换一条流程不用先退出再进。
// 里面的模板编辑器和解析层还是整屏壳（Layer）：单份正文、拆解确认要的是不被打扰的一屏。
//
// 三段的分法不是前端猜的：公共段是 node 以 .* 结尾那两行（流程自己声明的），模型调用步
// 是有整份模板的那些，维度行管的是取值口径（值域/上限/同义词），它们不进正文、但被上面
// 那些步引用。换一条流程如果没有维度，第三段就整段不出现。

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
const row = {
  border: "1px solid #d0d7de",
  borderRadius: 8,
  padding: "8px 10px",
  margin: "6px 0",
  background: "#fff",
};
// 嵌在编排台中间那列的壳：配色和旁边那几屏、和系统其余页面是同一套浅色 —— 业务在页签和弹层之间跳，
// 不该觉得自己换了工具。高度吃满父容器，滚动只发生在正文里，页签条永远露在头顶。
const wrap = {
  height: "100%",
  display: "flex",
  flexDirection: "column",
  background: "#f6f8fa",
  color: "#1f2328",
  overflow: "hidden",
};
const headBtn = {
  marginLeft: "auto",
  padding: "2px 10px",
  fontSize: 13,
  border: "1px solid #d0d7de",
  borderRadius: 6,
  background: "transparent",
  color: "#57606a",
  cursor: "pointer",
};

function SourceTag({ source }) {
  const s = SOURCE_LABEL[source] || SOURCE_LABEL.default;
  return <span style={{ fontSize: 11, color: s.color }}>{s.text}</span>;
}

// 整份模板那一行要说三件事：多少字、谁说了算、有没有把公共块换成自己写的文字。
// 字数是模板骨架的字数（槽位里的内容运行时才填），所以旁边补一句「拼出来多少字要点预览」，
// 不拿它冒充模型实际读到的长度。
function TemplateChip({ part, stamp, onEdit }) {
  const detached = part.detached || [];
  return (
    <span
      style={{
        display: "inline-flex",
        alignItems: "center",
        gap: 6,
        border: `1px solid ${detached.length ? "#9e6a03" : "#d0d7de"}`,
        borderRadius: 6,
        padding: "2px 6px",
        margin: "2px 6px 2px 0",
        fontSize: 11,
      }}
    >
      <code style={{ color: "#1a7f37" }}>{part.scope === "system" ? "system" : "user"}</code>
      <span style={{ color: "#1f2328" }}>{part.label}</span>
      <span style={small}>{part.effective?.length ?? 0} 字</span>
      <SourceTag source={part.source} />
      {stamp?.at && (
        <span style={small} title="这一份正文是谁、什么时候改的">
          {stamp.by || "没记账"} {stamp.at}
        </span>
      )}
      {detached.length > 0 && (
        <span style={{ color: "#9e6a03" }} title="这几块已按写进模板的文字固定，改公共段不再管到它">
          已固定：{detached.map((s) => `{${s}}`).join(" ")}
        </span>
      )}
      <button style={{ ...btn(true), fontSize: 11, padding: "2px 8px" }} onClick={onEdit}>
        改这份正文
      </button>
    </span>
  );
}

export default function PromptOverview({ type, flowName, cfg, msg, onMsg, onChanged, onClose }) {
  const { meta, err, refresh } = usePromptMeta(type);
  const [editor, setEditor] = useState(null); // {entry, part}
  const [expanded, setExpanded] = useState(""); // 展开「全部项」的节点名
  const [showDims, setShowDims] = useState(false);
  const [parseOpen, setParseOpen] = useState(false);
  // 筛选：一条流程三十几格平铺，「品牌名那条红线在哪」要靠肉眼一行行找。
  // 搜索管「我大概知道名字」，「只看改过的」管「我想知道这屏被人动过没有」。
  const [q, setQ] = useState("");
  const [onlyChanged, setOnlyChanged] = useState(false);

  useEffect(() => {
    const onKey = (e) => {
      if (e.key !== "Escape") return;
      // 一层套一层，ESC 只退最里面那层：解析层自己装了监听器，这里必须让开，
      // 否则一次按键把两层都关掉，业务会以为「按错了什么」。
      if (parseOpen) return;
      if (editor) setEditor(null); // 模板层开着时 ESC 只退一层
      else onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [editor, onClose, parseOpen]);

  const groups = useMemo(() => {
    const nodes = meta?.nodes || [];
    const flowLevel = nodes.filter((n) => n.node.endsWith(".*"));
    // 有整份模板的那些 = 一次模型调用对应一行；只有档位的那些（正文还在代码里的流程）
    // 也算调用步，只是这一层改不到它的文字，所以排在后面同一节里，不另开一节。
    const steps = nodes.filter((n) => !n.node.endsWith(".*") && n.kind !== "dim");
    const dims = nodes.filter((n) => n.kind === "dim");
    return { flowLevel, steps, dims };
  }, [meta]);

  const changed = useMemo(() => {
    const o = meta?.overrides || {};
    const rows = Object.values(o).reduce((a, v) => a + Object.keys(v || {}).length, 0);
    return { nodes: Object.keys(o).length, rows };
  }, [meta]);

  // 生效对照：最近一次改动 vs 最近一次运行 —— 「我改完到底跑过没有」得有地方对得上。
  const eff = effectNote(meta?.stamps, meta?.lastRun);

  // 筛掉不匹配的行：搜索认节点名/中文名/说明/段名，「只看改过的」认覆盖表。
  // 名字用后端现给的清单，不在这层写死，换一条流程不会说错话。
  const matches = (n) => {
    if (!n) return false;
    if (onlyChanged && !Object.keys(meta?.overrides?.[n.node] || {}).length) return false;
    const key = q.trim().toLowerCase();
    if (!key) return true;
    return [n.label, n.node, n.desc]
      .concat((n.parts || []).flatMap((p) => [p.label, p.key]))
      .some((s) => String(s || "").toLowerCase().includes(key));
  };
  const vis = {
    flowLevel: groups.flowLevel.filter(matches),
    steps: groups.steps.filter(matches),
    dims: groups.dims.filter(matches),
  };
  const filtering = q.trim() !== "" || onlyChanged;
  const shown = vis.flowLevel.length + vis.steps.length + vis.dims.length;

  if (err) {
    return (
      <div style={{ ...wrap, padding: 16 }}>
        <div style={{ fontSize: 13, color: "#cf222e" }}>{err}</div>
      </div>
    );
  }
  if (!meta) {
    return (
      <div style={{ ...wrap, padding: 16 }}>
        <div style={small}>段落清单加载中…</div>
      </div>
    );
  }

  const reloadMeta = () =>
    refresh()
      .then((v) => {
        // 段清单是这一屏的账，图上方那枚「已改 N 段」是后端另算的一份：写完得一起更新，
        // 不然屏上已经写着「本节点已覆盖」，页签上还挂「全部默认」。
        onChanged?.();
        return v;
      })
      .catch((e) =>
        onMsg("清单没刷新：" + e.message + "（正文已存，关掉重开就是新的）")
      );

  // 这一行「被谁在什么时候动过」：覆盖表本来就有 updated_by / updated_at 两列，
  // 以前界面上只说得出「已改过」，出事得挨个问是谁改的。取这一格上最晚的那一次。
  const stampLine = (node) => {
    const s = meta?.stamps?.[node] || {};
    const keys = Object.keys(s);
    if (!keys.length) return null;
    let last = null;
    for (const k of keys) {
      const v = s[k];
      if (v?.at && (!last || v.at > last.at)) last = v;
    }
    return { count: keys.length, by: (last && last.by) || "没记账", at: (last && last.at) || "" };
  };

  const nodeRow = (n, idx) => {
    const wholes = wholeParts(n);
    const runtime = (n.parts || []).filter(isRuntime);
    const open = expanded === n.node;
    const st = stampLine(n.node);
    return (
      <div key={n.node} style={row}>
        <div style={{ display: "flex", alignItems: "baseline", gap: 8, flexWrap: "wrap" }}>
          {idx != null && (
            <span style={{ ...small, color: "#1f2328", fontFamily: "Consolas, monospace" }}>
              {String(idx + 1).padStart(2, "0")}
            </span>
          )}
          <b style={{ fontSize: 13 }}>{n.label}</b>
          <code style={{ ...small, color: "#57606a" }}>{n.node}</code>
          {n.dims?.length > 0 && <span style={small}>涉及 {n.dims.length} 个维度</span>}
          {runtime.length > 0 && (
            <span style={small}>
              这一档：{runtime.map((p) => `${p.label} ${p.effective || "跟随"}`).join(" · ")}
            </span>
          )}
          {st && (
            <span style={{ ...small, color: "#1a7f37" }} title="这一节点里被改过的段，取最晚的那一次">
              改了 {st.count} 段 · 最近 {st.by}
              {st.at ? ` ${st.at}` : ""}
            </span>
          )}
          <button
            style={{ ...btn(false), marginLeft: "auto", fontSize: 11 }}
            onClick={() => setExpanded(open ? "" : n.node)}
          >
            {open ? "收起这一行" : "展开这一行的全部项"}
          </button>
        </div>
        {n.desc && <div style={small}>{n.desc}</div>}
        <div style={{ marginTop: 4 }}>
          {wholes.length > 0 ? (
            wholes.map((p) => (
              <TemplateChip
                key={p.key}
                part={p}
                stamp={meta?.stamps?.[n.node]?.[p.key]}
                onEdit={() => setEditor({ entry: n, part: p })}
              />
            ))
          ) : (
            <span style={small}>
              这一步的正文写在流程代码里、没有可改的整份模板；能改的是模型档位（展开看）。
            </span>
          )}
        </div>
        {open && (
          <div style={{ marginTop: 8, borderTop: "1px solid #eaeef2", paddingTop: 8 }}>
          {/* 展开那一行里存了字，父层的清单也要跟着重拉：PromptPanel 自己刷新只更新它
              那一份 state，上面那排「多少字 / 代码默认还是已覆盖」会挂在旧值上。 */}
          <PromptPanel type={type} node={n.node} onMsg={onMsg} onChanged={reloadMeta} />
          </div>
        )}
      </div>
    );
  };

  const sc = meta.selfCheck || {};
  const hasTextParts = (n) => (n.parts || []).some((p) => !isRuntime(p));
  // 入口那句话说「能改到正文」，这一屏的标题就得跟着变：文本质检这类流程只有档位，
  // 顶着「提示词模板」的标题进去，第一屏读到的是「这一步的正文写在流程代码里」，
  // 像是入口出了问题。
  const canEditText = cfg ? cfg.editable_text !== false : groups.steps.some(hasTextParts) || groups.flowLevel.some(hasTextParts);
  return (
    <div style={wrap}>
      <div
        style={{
          display: "flex",
          alignItems: "center",
          gap: 10,
          padding: "8px 16px",
          borderBottom: "1px solid #d0d7de",
          background: "#fff",
          flexShrink: 0,
        }}
      >
        <b style={{ fontSize: 15 }}>{canEditText ? "提示词模板" : "模型档位"}</b>
        <span style={{ fontSize: 12, color: "#57606a" }}>
          {flowName || type} · <code>{type}</code>
        </span>
        {msg && <span style={{ fontSize: 12, color: "#1a7f37", maxWidth: 460 }}>{msg}</span>}
        <button style={headBtn} onClick={onClose}>
          返回流程
        </button>
      </div>
      <div style={{ overflowY: "auto", padding: "10px 16px 16px" }}>
      {/* 生效对照放在最上面：进这一屏第一个问题不是「怎么改」，是「上次改的那版跑过没有」。 */}
      <div
        style={{
          ...small,
          padding: "6px 8px",
          borderRadius: 6,
          border: `1px solid ${eff.pending ? "#9e6a03" : "#d0d7de"}`,
          color: eff.pending ? "#9e6a03" : "#57606a",
        }}
      >
        {eff.text}
      </div>

      <div style={{ ...small, marginTop: 8 }}>
        {canEditText ? (
          <>
            这一层管<b style={{ color: "#1f2328" }}>模型每一步读到什么文字</b>：改的是数据，落库后下一次运行就按这一版拼，
            「恢复默认」= 删掉那一行覆盖（这一格被谁改成什么样，「改这份正文」那一屏的改动记录里能翻回来）。
            校验在写入之前 —— 模板丢了占位符、值域漏了「未提及」、
            维度编号被删掉，都存不进去。正文里 <code>{"{品牌名}"}</code> 这类花括号的值，
            在改正文那一屏里就能直接改，不必再去别处找。
          </>
        ) : (
          <>
            这条流程的正文还写在流程代码里，这一屏能改的是<b style={{ color: "#1f2328" }}>每一次调用打给哪个模型、开不开思考</b>：
            改的是数据，落库后下一次运行就按这一档走，「恢复默认」= 删掉那一行覆盖。
            要改文字本身，走右栏「节点方法」那一页（那才是写回 .py 的路）。
          </>
        )}
      </div>

      {/* 筛选条：三十几格平铺时「品牌名那条红线在哪」要靠肉眼找；搜索认节点名、中文名、
          段名和说明，「只看改过的」直接落到覆盖表。 */}
      <div style={{ display: "flex", gap: 8, alignItems: "center", marginTop: 8, flexWrap: "wrap" }}>
        <input
          value={q}
          onChange={(e) => setQ(e.target.value)}
          placeholder="搜节点名 / 段名 / 说明，比如 红线、品牌、cap"
          style={{
            flex: "1 1 240px",
            minWidth: 180,
            fontSize: 12,
            padding: "4px 8px",
            color: "#1f2328",
            background: "#fff",
            border: "1px solid #d0d7de",
            borderRadius: 6,
          }}
        />
        {/* 一段都没改过时这个勾没东西可筛，留着只会读成「筛出来是 0，是不是坏了」 */}
        {changed.rows > 0 && (
          <label style={{ ...small, display: "flex", alignItems: "center", gap: 4, cursor: "pointer" }}>
            <input
              type="checkbox"
              checked={onlyChanged}
              onChange={(e) => setOnlyChanged(e.target.checked)}
            />
            只看改过的 {changed.rows} 段
          </label>
        )}
        {filtering && (
          <span style={small}>
            筛出 {shown} / {groups.flowLevel.length + groups.steps.length + groups.dims.length} 行
            <button style={{ ...btn(false), fontSize: 11, padding: "2px 8px", marginLeft: 6 }} onClick={() => { setQ(""); setOnlyChanged(false); }}>
              清掉筛选
            </button>
          </span>
        )}
      </div>

      {canEditText && (
        <div style={{ ...row, marginTop: 8, display: "flex", gap: 10, alignItems: "center", flexWrap: "wrap" }}>
          <button style={btn(true)} onClick={() => setParseOpen(true)}>
            贴一份提示词，让模型拆成上面这些格子
          </button>
          <span style={small}>
            需求通常就是几句话（「预算判严一点」「品牌名统一叫 X」），不必一格一格找。
            拆出来的是草稿，逐条看过、点生效才落库；翻译得不合口径可以就地重打那一格再落；
            要改流程代码的那部分只列出来，不自动生效。
          </span>
        </div>
      )}

      {(sc.errors?.length > 0 || sc.warnings?.length > 0) && (
        <div
          style={{
            ...small,
            marginTop: 8,
            padding: 8,
            borderRadius: 6,
            border: `1px solid ${sc.errors?.length ? "#cf222e" : "#9e6a03"}`,
            color: sc.errors?.length ? "#cf222e" : "#9e6a03",
          }}
        >
          <b>这份数据清单自己报的问题：</b>
          {[...(sc.errors || []), ...(sc.warnings || [])].map((w, i) => (
            <div key={i}>· {w}</div>
          ))}
        </div>
      )}

      {shown === 0 && filtering && (
        <div style={{ ...row, marginTop: 10 }}>
          <div style={small}>
            没有匹配的行：{onlyChanged && changed.rows === 0
              ? "这条流程一段都没改过，「只看改过的」自然是空的 —— 取消勾选就看得到全部格子。"
              : "换个词试试（搜的是节点名、中文名、段名和说明），或清掉筛选。"}
          </div>
        </div>
      )}

      {vis.flowLevel.length > 0 && (
        <>
          <SectionTitle
            title="一、公共段"
            note={
              groups.flowLevel.some(hasTextParts)
                ? "改一次同时管到下面那些步；某一步自己写过覆盖时以那一步为准。"
                : "这一层管的是模型档位（这次调用打给哪个模型、开不开思考），不是正文。"
            }
          />
          {vis.flowLevel.map((n) => nodeRow(n))}
        </>
      )}

      {vis.steps.length > 0 && (
        <>
          <SectionTitle
            title={`二、模型调用步 · ${vis.steps.length}${filtering ? ` / ${groups.steps.length}` : ""} 步`}
            note="按跑的先后排。有整份模板的那些，每行两份正文（进 system 的那份 + 进 user 的那份），点「改这份正文」就是一整屏。"
          />
          {vis.steps.map((n) => nodeRow(n, groups.steps.indexOf(n)))}
        </>
      )}

      {vis.dims.length > 0 && (
        <>
          <SectionTitle
            title={`三、${vis.dims.length}${filtering ? ` / ${groups.dims.length}` : ""} 个维度的取值口径`}
            note="值域、条数上限、同义词：改这里，拼给模型的取值范围和程序判合法的取值范围一起变。"
          />
          <button style={btn(false)} onClick={() => setShowDims(!showDims)}>
            {showDims ? "收起" : `展开这 ${vis.dims.length} 行`}
          </button>
          {showDims && vis.dims.map((n) => nodeRow(n))}
        </>
      )}

      <div style={{ ...small, marginTop: 10 }}>
        当前这条流程改了 {changed.rows} 段（分布在 {changed.nodes} 个节点上）；
        没改的段用的都是代码里的默认正文，字数和指纹以服务端现算的为准。
        行首那行「改了 N 段 · 最近 谁 什么时候」来自覆盖表的记账，「改这份正文」那一屏里的
        改动记录能翻到更早那几版。
      </div>

      {editor && (
        <TemplateEditor
          type={type}
          owner={editor.entry}
          part={editor.part}
          vars={meta.params?.vars || []}
          dangling={meta.params?.dangling || []}
          onMsg={onMsg}
          onSaved={reloadMeta}
          onClose={() => setEditor(null)}
        />
      )}

      {parseOpen && (
        <PromptParse
          type={type}
          flowName={flowName}
          msg={msg}
          onMsg={onMsg}
          onChanged={reloadMeta}
          onClose={() => setParseOpen(false)}
        />
      )}
      </div>
    </div>
  );
}

function SectionTitle({ title, note }) {
  return (
    <div style={{ marginTop: 14 }}>
      <div style={{ fontSize: 13, fontWeight: 600 }}>{title}</div>
      <div style={small}>{note}</div>
    </div>
  );
}

// 里面的解析层、模板编辑器那两块整屏壳（盖满整屏 + 顶部就地回话 + ESC 关闭）收在
// Layer.jsx：它们必须长得一样，业务在两层之间来回跳时不该以为自己换了工具。
