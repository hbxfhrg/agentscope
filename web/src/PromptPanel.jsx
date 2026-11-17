import { useEffect, useMemo, useState } from "react";
import * as api from "./api.js";
import ModelSelect from "./ModelSelect.jsx";
import TemplateEditor from "./TemplateEditor.jsx";
import { SOURCE_LABEL, isRuntime, usePromptMeta } from "./promptMeta.js";

// 编排台节点面板里的「提示词」页签。
//
// 它改的是数据（flow_prompt_overrides 表里一行），不是代码：保存之后下一次任务就按
// 这一版拼 prompt，回滚就是删那一行。跟隔壁「节点相关方法」（改 .py + 热重载）是两条
// 风险完全不同的路，所以分成两个页签而不是混在一个清单里。
//
// 段是流程自己声明的（app/flows/<type>/prompt_parts.py），页面只按接口给的清单渲染，
// 新增一个流程的可配段不用改这里。
//
// 段有两种，编辑的地方也就两种：
//   整份模板（whole）—— 一框 = 模型收到的一条消息全文，要调的是节与节的顺序和小标题，
//     窄栏里改不动，点开是一整屏的 TemplateEditor；
//   其余小段 / 结构化字段 —— 值域、上限、同义词、档位，本来就是一行一行的事，留在原地。

// 段落清单这份底账（含来源说法、isRuntime）收在 promptMeta.js，与流程级总览层共用一份。

const box = { border: "1px solid #d0d7de", borderRadius: 6, padding: 8, margin: "6px 0" };
const small = { fontSize: 11, color: "#57606a", lineHeight: 1.7 };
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

// isRuntime / SOURCE_LABEL 由 promptMeta.js 给：总览层判「这一行是不是运行参数」
// 必须和这里用同一个判据，两份写法迟早会说出不一样的一句话。

// 档位是哪一层给的。段级没配就往下落设置中心：先流程专属的那一档，再「默认大模型」，
// 都没写过才落到 .env / 代码兜底。四层都得报得出名字，不然页面上看着像「没生效」。
const FROM_LABEL = {
  node: "本节点",
  flow: "公共段",
  request: "本次请求点的档",
  settings: "设置中心 · 本流程专属档",
  global: "设置中心 · 默认大模型",
  env: ".env",
  default: "代码兜底",
};

// 「设置中心」「.env」这两层还要说出是哪个键：标签提取在这层有两个（TAG_LLM_MODEL /
// TAG_LLM_THINKING），只写「设置中心 · 标签提取模型」，思考那一档就会被显示成模型的。
// 键名由后端随档位一起回（*_from_key），所以这句话对所有流程都是准的。
// 请求级档位也说键名：客户传 high 时真正决定发谁的是设置中心 TIER_HIGH_MODEL 那一格，
// 只写「本次请求点的档」会让人以为页面上改「视觉理解模型」能压住它（那一格在它下面）。
// 代码兜底那一层带模型名：识别流程兜的是 qwen3.8-flash，写死 qwen-max 会和前面那格
// 「模型 qwen3.8-flash」自己打自己。思考那一档没有模型名可带（它的兜底是「这个键别
// 发」），所以没传模型名时不能说成兜底某个模型，否则「思考 关 · 来自 代码兜底
// qwen-max」会被读成「这个模型给的」。
const fromLabel = (tag, key, model) =>
  (tag === "settings" && key ? `设置中心 · ${key}`
    : tag === "env" && key ? `.env 的 ${key}`
    : tag === "request" && key ? `本次请求点的档 · ${key}`
    : tag === "default" && model ? `代码兜底 ${model}`
    : tag === "default" ? "这一层没人表态"
    : FROM_LABEL[tag] || tag);

// 枚举候选值在页面上说人话：接口存的是英文短码，别改存储也别改校验器
const CHOICE_LABEL = {
  follow: "跟随设置中心",
  off: "关思考",
  on: "开思考（慢 8~20 倍、贵 3.5 倍）",
  single: "single（单值，只留 1 个对象）",
  multi: "multi（多值，闭集可多选）",
  open: "open（开放式，不校验值域）",
};

function Badge({ source }) {
  const s = SOURCE_LABEL[source] || SOURCE_LABEL.default;
  return (
    <span style={{ fontSize: 11, color: s.color, marginLeft: "auto", flex: "0 0 auto" }}>
      {s.text}
    </span>
  );
}

// 没声明 runtime_chain() 的老流程兜底：按公共层的实际顺序说，不再引用具体设置项名。
const DEFAULT_CHAIN = [
  "本节点",
  "公共段",
  "设置中心 DASHSCOPE_MODEL（默认大模型）",
  ".env",
  "代码兜底 qwen-max",
];

// 回落链上的设置项名、模型族名要等宽显示，中文说明保持正文。用带捕获组的 split，
// 分隔符（也就是技术词本身）会一起进数组，逐段判样式即可。
const TECH = /^([A-Za-z][A-Za-z0-9._-]*|\.env)$/;
function Tech({ text }) {
  return (
    <>
      {String(text)
        .split(/([A-Za-z][A-Za-z0-9._-]*|\.env)/g)
        .map((seg, i) =>
          TECH.test(seg) ? (
            <code key={i} style={{ color: "#1f2328" }}>
              {seg}
            </code>
          ) : (
            <span key={i}>{seg}</span>
          )
        )}
    </>
  );
}

// 运行参数在清单里必须把「现在生效的是哪个值」写出来：它不像提示词段那样能从字数
// 看出来（模型名不进正文、不进指纹），只显示「代码默认」时业务会以为没存上 ——
// 实际是存上了，但那一行留空本来就是「跟随设置中心」的意思。
// 跟随到哪一层由接口逐段告诉（follow_label）：每条流程的专属设置项不一样，写死
// TAG_LLM_MODEL 会在别的流程上说错话。
const FOLLOW_FALLBACK = "跟随设置中心 · 默认大模型";

const runtimeText = (p) => {
  const v = p.effective ?? "";
  if (p.kind === "model") return v || p.follow_label || FOLLOW_FALLBACK;
  if (p.kind === "enum") return v ? CHOICE_LABEL[v] || v : CHOICE_LABEL.follow;
  return v;
};

export default function PromptPanel({ type, node, onMsg, onChanged }) {
  const { meta, err: loadErr, refresh } = usePromptMeta(type);
  const [open, setOpen] = useState(null); // {node, part}
  const [detail, setDetail] = useState(null);
  const [draft, setDraft] = useState("");
  const [busy, setBusy] = useState(false);
  const [preview, setPreview] = useState(null);
  const [expanded, setExpanded] = useState(""); // 展开的维度节点名

  // 换流程 = 换一个节点的编辑现场：上一个节点没保存的草稿不该跟着走。
  // 段落清单本身的读取与缓存在 promptMeta.js，总览层和这里共用一份。
  useEffect(() => {
    setOpen(null);
    setDetail(null);
    setPreview(null);
  }, [type]);

  // 切段就重新拉一次：清单里只有生效正文，默认正文/写法提示要单独取。
  // 整份模板那两框自己会拉（TemplateEditor），这里不重复请求一次。
  useEffect(() => {
    if (!open || open.whole) return undefined;
    let alive = true;
    setDetail(null);
    api
      .configPrompt(type, open.node, open.part)
      .then((r) => {
        if (!alive) return;
        if (r.ok) {
          setDetail(r.data);
          setDraft(r.data.effective ?? "");
        } else {
          onMsg("这一段读不出来：" + (r.error || "未知错误"));
        }
      })
      .catch((e) => alive && onMsg("读取失败: " + e.message));
    return () => {
      alive = false;
    };
  }, [type, open, onMsg]);

  const entry = useMemo(
    () => (meta?.nodes || []).find((n) => n.node === node) || null,
    [meta, node]
  );
  const dimEntries = useMemo(() => {
    if (!entry || entry.kind === "dim") return [];
    return (entry.dims || [])
      .map((did) => (meta?.nodes || []).find((n) => n.node === `dim:${did}`))
      .filter(Boolean);
  }, [entry, meta]);
  const flowLevel = useMemo(
    () => (meta?.nodes || []).find((n) => n.node === `${entry?.kind || "extract"}.*`) || null,
    [meta, entry]
  );

  if (loadErr) return <div style={{ fontSize: 13, color: "#cf222e" }}>{loadErr}</div>;
  if (!meta) return <div style={{ fontSize: 12, color: "#57606a" }}>段落清单加载中…</div>;
  if (!entry) {
    // 「试试点哪个节点」这句提示得按当前流程的清单说：只有标签提取有 extract_base /
    // summary_rival，文本质检的可配节点叫 extract / sensitive_check。
    const hints = (meta.nodes || [])
      .map((n) => n.node)
      .filter((x) => !x.endsWith(".*") && !x.startsWith("dim:"))
      .slice(0, 3);
    return (
      <div style={{ fontSize: 12, color: "#57606a", lineHeight: 1.8 }}>
        这个节点没有可配的分段（汇合 / 并行组这类节点不直接对一次模型调用）。
        {hints.length > 0 && (
          <>
            {" "}点{" "}
            {hints.map((h, i) => (
              <span key={h}>
                {i > 0 && "、"}
                <b style={{ color: "#1f2328" }}>{h}</b>
              </span>
            ))}{" "}
            那种步骤节点试试。
          </>
        )}
      </div>
    );
  }

  const save = async () => {
    setBusy(true);
    const r = await api
      .savePrompt({ type, node: open.node, part: open.part, content: draft, updated_by: "编排台" })
      .catch((e) => ({ ok: false, error: e.message }));
    setBusy(false);
    if (!r.ok) {
      // 校验在写入之前：值域漏了「未提及」、模板少了占位符，都在这儿挡下来
      onMsg("保存失败：" + (r.error || "未知错误"));
      return;
    }
    await reloadMeta();
    setDetail((d) => ({ ...d, effective: r.data.effective, source: r.data.source, overridden: true }));
    onMsg(`已保存 ${open.node} / ${open.part}（生效指纹 ${r.data.effective_sha1}）`);
    setOpen(null);
  };

  const reset = async () => {
    setBusy(true);
    const r = await api
      .resetPrompt(type, open.node, open.part)
      .catch((e) => ({ ok: false, error: e.message }));
    setBusy(false);
    if (!r.ok) {
      onMsg("回落失败：" + (r.error || "未知错误"));
      return;
    }
    await reloadMeta();
    setDetail(null);
    setOpen(null);
    onMsg(`已回落 ${open.node} / ${open.part}（删掉 ${r.data.deleted} 行覆盖）`);
  };

  // 段清单里带着「这段有没有被覆盖 / 多少字 / 哪些槽位脱钩了」，写完必须重拉一次，
  // 否则页面上那行还挂着旧状态 —— 整份模板编辑器保存后走的也是这一条。
  // onChanged 是往上一层报「改过段落了」：图上大页签那枚「已改 N 段」数的是全流程的
  // 覆盖行数，只有后端知道，所以这里只负责提醒它去重新问一次。
  const reloadMeta = () => refresh().then((v) => {
    onChanged?.();
    return v;
  }).catch((e) => {
    onMsg("段落清单没刷新：" + e.message + "（正文已存，刷新页面再看这一行）");
    return null;
  });

  const doPreview = async () => {
    setBusy(true);
    const r = await api.previewPrompt(type, node, "").catch((e) => ({ ok: false, error: e.message }));
    setBusy(false);
    if (!r.ok) {
      onMsg("预览失败：" + (r.error || "未知错误"));
      return;
    }
    setPreview(r.data);
  };

  // 这个节点有没有开放「正文」分段：只开放档位的流程（文本质检 / 工牌质检 / AI 值守）
  // 下半句要说「正文在代码里」，不然业务会在这里找一段根本不存在的 prompt。
  const onlyRuntime = !(entry.parts || []).some((p) => !isRuntime(p));

  const partRow = (p, entry) => {
    const owner = entry.node;
    const active = open && open.node === owner && open.part === p.key;
    const rt = isRuntime(p);
    return (
      <div key={`${owner}:${p.key}`} style={box}>
        <div style={{ display: "flex", alignItems: "center", gap: 6, fontSize: 12 }}>
          <span style={{ color: "#1f2328" }}>{p.label}</span>
          <span style={{ color: "#57606a", fontSize: 11 }}>
            {p.scope === "system" ? "system" : p.scope === "user" ? "user"
              : p.scope === "runtime" ? "运行参数" : "字段"}
            {!rt && <>{" · "}{p.default_chars ?? 0} 字</>}
            {p.whole && !rt && " · 整份"}
          </span>
          {p.detached?.length > 0 && (
            <span style={{ color: "#9e6a03", fontSize: 11 }}
                  title="这份正文里没有这些槽位了：改公共段、改维度值域都不再管到这一块">
              已按文字固定：{p.detached.map((s) => `{${s}}`).join(" ")}
            </span>
          )}
          {rt && (
            <span style={{ color: "#1a7f37", fontSize: 11 }}>
              现在生效：{runtimeText(p)}
            </span>
          )}
          <Badge source={p.source} />
          <button
            style={btn(false, active)}
            disabled={!!active}
            onClick={() => setOpen({ node: owner, part: p.key, whole: !!p.whole })}
          >
            {active ? "编辑中" : p.whole ? "编辑整份模板" : "编辑"}
          </button>
        </div>

        {active && p.whole && (
          <TemplateEditor
            type={type}
            owner={entry}
            part={p}
            vars={meta.params?.vars || []}
            dangling={meta.params?.dangling || []}
            onMsg={onMsg}
            onSaved={reloadMeta}
            onClose={() => setOpen(null)}
          />
        )}

        {active && !p.whole && detail && (
          <div style={{ marginTop: 8 }}>
            <div style={small}>
              {detail.hint}
              {detail.placeholders?.length > 0 && (
                <>
                  <br />
                  占位符必须保留：
                  {detail.placeholders.map((x) => `{${x}}`).join(" ")}
                  {detail.optional?.length > 0 && (
                    <>
                      ；可选：{detail.optional.map((x) => `{${x}}`).join(" ")}
                      （删掉就是不给模型看这段 —— 比如总结不带原文）
                    </>
                  )}
                </>
              )}
              {meta.params.vars?.length > 0 && (
                <>
                  <br />
                  这条流程还能用预设变量：
                  {meta.params.vars.map((v) => `{${v.name}}`).join(" ")}
                  （值在左侧流程卡片上的「参数」里配，一次配好六组共用；写成别的花括号不会被填，模型看到的就是那两个字符）
                </>
              )}
              <br />
              上限 {detail.max_chars} 字，当前 {draft.length} 字
              {draft.length > detail.max_chars && (
                <span style={{ color: "#cf222e" }}> · 超了，保存会被拒</span>
              )}
            </div>

            {detail.default && detail.default !== detail.effective && (
              <div style={{ marginTop: 6 }}>
                <button style={btn(false)} onClick={() => setExpanded(expanded === "def" ? "" : "def")}>
                  {expanded === "def" ? "收起默认正文" : "看代码里的默认正文"}
                </button>
                {expanded === "def" && (
                  <pre
                    style={{
                      ...small,
                      whiteSpace: "pre-wrap",
                      background: "#f6f8fa",
                      border: "1px solid #d0d7de",
                      borderRadius: 6,
                      padding: 8,
                      maxHeight: 160,
                      overflow: "auto",
                    }}
                  >
                    {detail.default}
                  </pre>
                )}
              </div>
            )}

            {detail.kind === "int" ? (
              <input
                type="number"
                value={draft}
                onChange={(e) => setDraft(e.target.value)}
                style={{ ...box, width: 90, color: "#1f2328", background: "#fff", fontSize: 13 }}
              />
            ) : detail.kind === "model" ? (
              <ModelSelect
                value={draft}
                onChange={setDraft}
                emptyLabel={`留空 = ${detail.follow_label || FOLLOW_FALLBACK}`}
                style={{ width: "100%", fontSize: 12.5 }}
              />
            ) : detail.kind === "enum" ? (
              <select
                value={draft}
                onChange={(e) => setDraft(e.target.value)}
                style={{ ...box, color: "#1f2328", background: "#fff", fontSize: 13 }}
              >
                {(detail.choices || []).map((c) => (
                  <option key={c} value={c}>
                    {CHOICE_LABEL[c] || c}
                  </option>
                ))}
              </select>
            ) : (
              <textarea
                value={draft}
                onChange={(e) => setDraft(e.target.value)}
                spellCheck={false}
                style={{
                  width: "100%",
                  minHeight: detail.kind === "text" || detail.kind === "template" ? 150 : 90,
                  resize: "vertical",
                  fontSize: 12.5,
                  lineHeight: 1.6,
                  fontFamily: "Consolas, 'Courier New', monospace",
                  color: "#1f2328",
                  background: "#fff",
                  border: "1px solid #d0d7de",
                  borderRadius: 6,
                  padding: 8,
                  boxSizing: "border-box",
                }}
              />
            )}
            {(detail.kind === "lines" || detail.kind === "pairs") && (
              <div style={small}>
                {detail.kind === "pairs"
                  ? "一行一对，写成「客户说法=>规范值」"
                  : "一行一个取值"}
              </div>
            )}

            <div style={{ display: "flex", gap: 6, marginTop: 6, alignItems: "center" }}>
              <button style={btn(true, busy || draft === detail.effective)}
                      disabled={busy || draft === detail.effective} onClick={save}>
                {busy ? "保存中…" : "保存并生效"}
              </button>
              <button style={btn(false, busy || !detail.overridden)}
                      disabled={busy || !detail.overridden} onClick={reset}>
                恢复默认
              </button>
              <button style={btn(false)} onClick={() => setOpen(null)}>
                取消
              </button>
              {detail.source === "flow" && (
                <span style={{ color: "#9e6a03", fontSize: 11 }}>
                  现在生效的是「{flowLevel?.label || "公共段"}」那一份
                </span>
              )}
              {/* 打了字没点保存时，上面那行的「代码默认」是对的：库里那行还不存在。
                  不写清楚就会有「我设了怎么没效果」这一问。 */}
              {draft !== detail.effective && (
                <span style={{ color: "#cf222e", fontSize: 11 }}>
                  改了还没保存 —— 现在库里生效的还是「{detail.effective || "（空）"}」
                </span>
              )}
            </div>
          </div>
        )}
      </div>
    );
  };

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 4, overflowY: "auto" }}>
      <div style={{ fontSize: 12, color: "#57606a", lineHeight: 1.7 }}>
        {onlyRuntime ? (
          <>
            这个节点开放的是<b style={{ color: "#1f2328" }}>模型档位</b>（这次调用打给哪个模型、开不开思考），
            改的是数据、不写回 .py：保存即落库，下一次运行就按这一档走；「恢复默认」= 删掉那行覆盖。
            提示词正文留在流程代码里，要改正文去「节点相关方法」那一页（改 .py + 重载）。
          </>
        ) : (
          <>
            改的是提示词，不写回 .py：保存即落库，下一次运行按这一版拼；「恢复默认」= 删掉那行覆盖。
            校验在写入之前 —— 值域漏了「未提及」、模板丢了占位符、维度编号被删掉，这里就存不进去。
            标了{" "}
            <b style={{ color: "#1f2328" }}>整份</b>{" "}
            的那两框是这条消息的全部正文：加一节、调顺序、把某一块换成自己写的文字，都在点开的那一整屏里做；
            其余小框管的是单块内容（角色、红线、值域、档位），改一次跟着公共段一起管到多个结点。
          </>
        )}
      </div>

      <div style={{ fontSize: 12, fontWeight: 600, color: "#1f2328", marginTop: 6 }}>
        {entry.label}
      </div>
      {entry.desc && <div style={small}>{entry.desc}</div>}
      {entry.parts?.filter((p) => !isRuntime(p)).map((p) => partRow(p, entry))}
      {entry.parts?.some(isRuntime) && (
        <>
          <div style={{ fontSize: 12, fontWeight: 600, color: "#1f2328", marginTop: 10 }}>
            运行参数（不进 prompt 正文）
          </div>
          <div style={small}>
            这两段管「这次调用打给哪个模型、开不开思考」。<b style={{ color: "#1f2328" }}>留空 / 跟随不是「不生效」</b>：
            留空就是往下落一层 —— {(meta.chain?.length ? meta.chain : DEFAULT_CHAIN).map((s, i) => (
              <span key={i}>
                {i > 0 && " → "}
                <Tech text={s} />
              </span>
            ))}
            ，最下面那行「现在生效」写的是落完之后的结果。
            {onlyRuntime
              ? "这个节点的正文写在流程代码里、没有可改的分段，所以换档不会动发给模型的文字。"
              : "改它们不改变发给模型的文字，所以既不算进预览里那份「已覆盖的段」，也不会动正文指纹（下面预览里单独一行报当前档位）。"}
            {meta.note && (
              <>
                {" "}
                <b style={{ color: "#1f2328" }}>换档的实测代价：</b>
                {meta.note}
              </>
            )}
          </div>
          {entry.parts.filter(isRuntime).map((p) => partRow(p, entry))}
        </>
      )}

      {flowLevel && (
        <>
          <div style={{ fontSize: 12, fontWeight: 600, color: "#1f2328", marginTop: 10 }}>
            公共段（{flowLevel.node}）
          </div>
          <div style={small}>
            改这里一次影响到{flowLevel.applies_label || "本流程所有模型调用"}；
            上面本节点写过覆盖时以本节点为准。
          </div>
          {flowLevel.parts?.filter((p) => !isRuntime(p)).map((p) => partRow(p, flowLevel))}
          {flowLevel.parts?.some(isRuntime) && (
            <>
              <div style={{ ...small, color: "#1f2328", marginTop: 8 }}>
                {flowLevel.parts?.some((p) => !isRuntime(p))
                  ? "—— 以上是提示词正文，以下是运行参数（"
                  : "—— 运行参数（"}
                一次管{flowLevel.applies_label || "本流程所有模型调用"}）——
              </div>
              {flowLevel.parts.filter(isRuntime).map((p) => partRow(p, flowLevel))}
            </>
          )}
        </>
      )}

      {dimEntries.length > 0 && (
        <>
          <div style={{ fontSize: 12, fontWeight: 600, color: "#1f2328", marginTop: 10 }}>
            这一节点涉及的维度（值域 / 条数上限 / 同义词）
          </div>
          <div style={small}>
            值域和上限是同一份数据：改了这里，拼给模型的取值范围与程序判合法的取值范围一起变。
          </div>
          {dimEntries.map((d) => {
            const openDim = expanded === d.node;
            const nOver = Object.keys(meta.overrides[d.node] || {}).length;
            return (
              <div key={d.node} style={{ borderTop: "1px solid #eaeef2", padding: "4px 0" }}>
                <div
                  onClick={() => setExpanded(openDim ? "" : d.node)}
                  style={{ cursor: "pointer", fontSize: 12, display: "flex", gap: 6 }}
                >
                  <span style={{ color: openDim ? "#1a7f37" : "#57606a" }}>{openDim ? "▾" : "▸"}</span>
                  <span style={{ color: "#1f2328" }}>{d.label}</span>
                  {nOver > 0 && <span style={{ color: "#1a7f37", fontSize: 11 }}>{nOver} 段已覆盖</span>}
                </div>
                {openDim && (
                  <div style={{ paddingLeft: 10 }}>
                    {d.desc && <div style={small}>{d.desc}</div>}
                    {d.parts?.map((p) => partRow(p, d))}
                  </div>
                )}
              </div>
            );
          })}
        </>
      )}

      <div style={{ display: "flex", gap: 6, marginTop: 10, alignItems: "center" }}>
        <button style={btn(true, busy)} disabled={busy} onClick={doPreview}>
          {onlyRuntime ? "预览当前档位（不打模型）" : "预览拼好的 prompt（不打模型）"}
        </button>
        {preview && (preview.system_chars || preview.user_chars) > 0 && (
          <span style={small}>
            system {preview.system_chars} 字 · user {preview.user_chars} 字 · 其中对话{" "}
            {preview.dialogue_chars} 字 · 维度定义 {preview.dim_defs_chars} 字
          </span>
        )}
      </div>
      {preview && (
        <div style={box}>
          <div style={small}>
            节点 <code>{preview.node}</code>
            {preview.sha1 && <>{" · 指纹 "}{preview.sha1}</>} ·{" "}
            {preview.note
              ? preview.note
              : preview.overridden?.length
                ? `正文已覆盖：${preview.overridden.map((o) => `${o.part}←${o.from}`).join("、")}`
                : "提示词正文全部用代码默认值"}
          </div>
          {preview.runtime && (
            <div style={small}>
              这一档（运行参数，不进上面那个指纹）：模型{" "}
              <code style={{ color: "#1a7f37" }}>{preview.runtime.model}</code>
              {" 来自"} {fromLabel(preview.runtime.model_from, preview.runtime.model_from_key,
                                   preview.runtime.model)}
              {" · 思考 "}
              {preview.runtime.thinking === null
                ? "这个模型族不认这个参数"
                : preview.runtime.thinking
                  ? "开（慢 8~20 倍）"
                  : "关"}
              {preview.runtime.thinking !== null &&
                ` · 来自 ${fromLabel(preview.runtime.thinking_from,
                                     preview.runtime.thinking_from_key)}`}
            </div>
          )}
          {[["system", preview.system], ["user", preview.user]]
            .filter(([, text]) => text)
            .map(([k, text]) => (
              <div key={k} style={{ marginTop: 6 }}>
                <div style={{ fontSize: 11, color: "#1a7f37" }}>{k}</div>
                <pre
                  style={{
                    ...small,
                    whiteSpace: "pre-wrap",
                    background: "#f6f8fa",
                    borderRadius: 6,
                    padding: 8,
                    maxHeight: expanded === "pv" ? "none" : 150,
                    overflow: "auto",
                  }}
                >
                  {text}
                </pre>
              </div>
            ))}
          {(preview.system || preview.user) && (
            <button style={btn(false)} onClick={() => setExpanded(expanded === "pv" ? "" : "pv")}>
              {expanded === "pv" ? "收起预览" : "展开完整预览"}
            </button>
          )}
        </div>
      )}
    </div>
  );
}
