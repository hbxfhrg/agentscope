import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import * as api from "./api.js";
import Layer, { small } from "./Layer.jsx";
import { ago } from "./ui.jsx";
import { invalidate } from "./promptMeta.js";

// 「贴一份提示词 → 模型拆成格子 → 人点确认才生效」这一屏。
//
// 为什么是这一屏：一条流程有 221 个能改的正文格子，业务的需求通常是「预算那一维判严
// 一点、品牌名统一叫 X、红线里别提竞品」这么几句话。以前他要先在总览层认出「预算区间」
// 对应哪个格子、点开编辑器、在两千字模板里找到那一句、改完保存、再去下一个格子 ——
// 五六步里每一步都要先懂代码里的名字。这一屏把方向反过来：他写「想要什么」，模型去找
// 该动哪几格，人只负责在落库前点头。
//
// 三条不许越过的线，界面照后端的能力画：
// 1. **解析只产草稿**：模型答完先落一行 pending，生效表一个字没动；勾了、点了生效才算；
// 2. **每条都要出处**：引不出业务原文的改动单独一堆，默认不勾上（一次误解析能把整条
//    流程的判定口径改掉，而人看不见是模型自己加的）；
// 3. **不碰 .py**：落不进可配格子的要求只显示、不生效，界面不假装能改。
//
// 模型拆出来的解本不合口径时，勾中的那一行可以就地重打（overrides 交给生效那一步）：
// 换掉的只是喂给校验的那段文字，流程自己的 validate() 一模一样照过，改坏了进「落库时
// 没过校验」那一堆，不会因为「这句是人打的」就存进去。
//
// 拆解本身是一条长任务，不是一跳请求：实测一次要 18 轮模型、一分多钟。所以接口只登记
// 一条任务并立刻回 task_id，进度一行一行写进任务事件表，这一屏按游标增量拉回来逐行摆
// （RunPanel）；跑完之后草稿才落库，界面按 doc_id 把草稿读回来。用「拉」而不是 SSE：
// 这一屏随时可能关掉，长连接跟着关不掉，而开发库上挂着的 watcher 是有上限的；一分钟
// 的任务晚一秒看到下一行没有影响。关掉、刷新、换浏览器都不影响它跑完 —— 回来按
// biz_key（目标流程:原文指纹）认领那条还在跑的，接着看。
//
// 「给人看的是最后一次输出给你的模板」= 生效那一版按格子标题机械回填出来的整份文档，
// 和运行时拼给模型的那些正文同出一源，不会出现「页面上写 A、模型读到 B」。

const btn = (primary, disabled) => ({
  padding: "5px 12px",
  border: primary ? "0" : "1px solid #d0d7de",
  borderRadius: 6,
  background: primary ? (disabled ? "#eaeef2" : "#1f6feb") : "transparent",
  // 白字只配蓝底；置灰以后底变浅，字必须跟着换成浅底上的深灰字
  color: primary ? (disabled ? "#57606a" : "#fff") : "#1f2328",
  cursor: disabled ? "not-allowed" : "pointer",
  fontSize: 12,
});
const box = {
  border: "1px solid #d0d7de",
  borderRadius: 8,
  padding: "8px 10px",
  margin: "6px 0",
  background: "#fff",
};
const pre = {
  margin: "6px 0 0",
  padding: 8,
  border: "1px solid #eaeef2",
  borderRadius: 6,
  background: "#f6f8fa",
  color: "#57606a",
  fontFamily: "Consolas, monospace",
  fontSize: 12,
  lineHeight: 1.65,
  whiteSpace: "pre-wrap",
  wordBreak: "break-word",
  maxHeight: 260,
  overflowY: "auto",
};
const MAX_RAW = 20000;
// 拆解那条工具流程与它那一步的名字（后端 flows/prompt_parse）
const PARSE_FLOW = "prompt_parse";
const DECOMPOSE_STEP = "decompose";
const TERMINAL = ["succeeded", "failed", "canceled"];
// 进度行的种类 → 颜色：reject/warn/error 是「这次没记上」和「走到哪儿断的」，
// 得比正常行抢眼，不然业务扫一眼日志以为一切正常，勾了一条根本没落的改动。
const KIND_COLOR = {
  accept: "#1a7f37",
  finish: "#1a7f37",
  saved: "#1a7f37",
  reject: "#cf222e",
  error: "#cf222e",
  warn: "#9e6a03",
  note: "#9e6a03",
  model: "#0969da",
  tool: "#57606a",
  list: "#57606a",
  read: "#57606a",
};
// 就地重打解本用的那一栏：和看正文用的 <pre> 同字号，改的时候不会跳版
const ta = {
  width: "100%",
  minHeight: 140,
  marginTop: 6,
  padding: 8,
  border: "1px solid #1f6feb",
  borderRadius: 6,
  background: "#f6f8fa",
  color: "#1f2328",
  fontFamily: "Consolas, monospace",
  fontSize: 12,
  lineHeight: 1.65,
  outline: "none",
  boxSizing: "border-box",
  resize: "vertical",
};
const STATE_LABEL = {
  pending: { text: "等你确认", color: "#9e6a03" },
  applied: { text: "已生效", color: "#1a7f37" },
  reverted: { text: "已退回", color: "#57606a" },
  discarded: { text: "已作废", color: "#57606a" },
};

// 模型这次打了几遍、吃了多少 token，折算成人看得懂的一句「花了多少」。
// 单价按 flash 档（解析默认吃设置中心那一档）粗算，只为有个量级感觉，不当账单。
function cost(usage) {
  if (!usage || !usage.prompt) return "没记到 token 账";
  const yuan = ((usage.prompt || 0) * 0.8 + (usage.completion || 0) * 2.7) / 1e6;
  return `${usage.prompt} 入 / ${usage.completion || 0} 出，约 ${yuan.toFixed(3)} 元（打了 ${usage.calls || 1} 遍）`;
}

// 墙上时钟：任务在库里登记的那一刻到现在。这一屏每 1.2 秒重画一次，所以这个数会自己走。
function sinceText(iso) {
  if (!iso) return "-";
  const t = new Date(iso.endsWith("Z") ? iso : `${iso}Z`).getTime();
  const s = Math.max(0, Math.round((Date.now() - t) / 1000));
  return s < 60 ? `${s} 秒` : `${Math.floor(s / 60)} 分 ${s % 60} 秒`;
}

// 单价与 cost() 同一套口径（入 0.8 / 出 2.7 元每百万 token），跑一半和跑完两个数才能对着看。
const spentText = (u) =>
  !u || !u.in ? ""
    : `${u.in} 入 / ${u.out || 0} 出，约 ${(((u.in * 0.8) + ((u.out || 0) * 2.7)) / 1e6).toFixed(3)} 元`;

const scopeText = (s) =>
  !s || s === "field" ? "写进这一格" : s === "system" ? "进 system" : "进 user";

const defaultCheck = (edits = [], params = []) => {
  const o = {};
  // 有出处的默认勾上（人要的是「照我说的做」，逐条打勾是负担）；引不出原文的、
  // 要把公共块写成自己文字的，默认不勾 —— 这两类必须看一眼才能勾。
  for (const e of edits) o[e.ref] = !e.unsourced && !e.needs_materialize;
  for (const p of params) o[`param:${p.name}`] = !p.unsourced;
  return o;
};

export default function PromptParse({ type, flowName, msg, onMsg, onClose, onChanged }) {
  const [raw, setRaw] = useState("");
  const [draft, setDraft] = useState(null);
  const [checked, setChecked] = useState({});
  const [mat, setMat] = useState({});
  const [busy, setBusy] = useState("");
  const [err, setErr] = useState("");
  const [receipt, setReceipt] = useState(null); // 生效/退回的回执
  const [docs, setDocs] = useState([]);
  const [applied, setApplied] = useState(null); // 最后一次生效的那一版（默认展示那份模板）
  const [tab, setTab] = useState("changes"); // changes | doc | raw
  const [open, setOpen] = useState({}); // ref -> 展开正文/改前
  const [ov, setOv] = useState({}); // ref -> 人重打的那版正文（没改的键不在里面）
  const [edit, setEdit] = useState({}); // ref -> 这一行正在打字
  // 拆解那条长任务：{taskId, status, lines:[{kind,text,secs}], err}
  const [run, setRun] = useState(null);
  // 服务端量的那一段拆解耗时（秒，字符串）。成功路径上进度块只活一次网络往返就被草稿顶掉，
  // 所以这个数跟着草稿走，写在「这一版」那一行开头；从「解析记录」翻旧草稿时它是空的。
  const [ranSecs, setRanSecs] = useState(null);
  const cursor = useRef(0);

  const refresh = useCallback(() => {
    api
      .promptDocs(type, 20)
      .then((r) => r.ok && setDocs(r.data.docs || []))
      .catch((e) => setErr("解析记录读不出来：" + e.message));
    api
      .promptDocLatest(type, "applied")
      .then((r) => r.ok && setApplied(r.data.doc))
      .catch(() => {}); // 这一条读不到只是少一份「最后模板」，不该挡住整屏
  }, [type]);

  useEffect(refresh, [refresh]);

  const picked = useMemo(
    () => Object.keys(checked).filter((k) => checked[k] && k.startsWith("param:")),
    [checked]
  );
  const pickedRows = useMemo(() => {
    const refs = new Set(picked);
    return {
      edits: (draft?.edits || []).filter((e) => checked[e.ref]),
      params: (draft?.params || []).filter((p) => refs.has(`param:${p.name}`)),
    };
  }, [draft, checked, picked]);

  const matNeeded = (draft?.edits || []).filter(
    (e) => e.needs_materialize && checked[e.ref]
  );
  const matMissing = matNeeded.filter((e) => !mat[e.ref]);

  // 只把「勾中了、且文字确实和模型给的那版不一样」的那几条交给生效那一步：没勾的行本来
  // 就不落库，改回去和原文一致的更不该算「人改过」—— 界面上那句「N 条是你重打的」要说得出口。
  const overrides = useMemo(() => {
    const orig = new Map();
    for (const e of draft?.edits || []) orig.set(e.ref, e.content);
    for (const p of draft?.params || []) orig.set(`param:${p.name}`, p.value);
    const out = {};
    for (const [k, v] of Object.entries(ov)) {
      if (checked[k] && v !== orig.get(k)) out[k] = v;
    }
    return out;
  }, [ov, checked, draft]);
  const overrideCount = Object.keys(overrides).length;

  const setValue = (ref, v) => {
    const next = { ...ov };
    if (v === null) delete next[ref];
    else next[ref] = v;
    setOv(next);
  };
  const toggleEdit = (ref) => setEdit({ ...edit, [ref]: !edit[ref] });

  // 草稿落成之后这一屏才换脸：进度那块让位给确认区，勾选项、改解本都从草稿那一行读。
  const showDraft = useCallback((d, secs = null) => {
    setDraft(d);
    setRanSecs(secs);
    setChecked(defaultCheck(d.edits, d.params));
    setMat({});
    setOv({});
    setEdit({});
    setOpen({});
    setTab("changes");
    onMsg(
      `拆出 ${(d.edits || []).length} 条能生效的改动、拦下 ${(d.blocked || []).length} 条、` +
        `落不进格子的要求 ${(d.notes || []).length} 条；钱：${cost(d.usage)}。` +
        "没点「生效」之前，生效表一个字都没动。"
    );
    refresh();
  }, [refresh]); // eslint-disable-line react-hooks/exhaustive-deps

  // 任务跑完了去取那一步的产物，再按 doc_id 把草稿读回来。
  // 账分两处：轮数/token 在任务那一步（跑完就不变了），能生效的正文只在草稿那一行。
  async function collectDraft(taskId, elapsedMs) {
    const st = await api
      .taskStepFull(taskId, DECOMPOSE_STEP)
      .catch(() => null);
    const out = st && st.ok ? st.data.data || {} : {};
    const docId = out.doc_id || "";
    if (!docId) {
      setRun((r) => r && { ...r, err: "拆解说跑完了，但没报出草稿编号（这一步的产物读不到）" });
      return;
    }
    const r = await api.promptDoc(type, docId).catch((e) => ({ error: e.message }));
    if (!r.ok) {
      setRun((r2) => r2 && { ...r2, err: `草稿读不出来（doc_id=${docId}）：${r.error || "服务端没回原因"}` });
      return;
    }
    setRun(null);
    // 正在看另一版的时候新草稿跑完了：不抢这一屏（那几条勾是花时间勾的），只把它放进
    // 「解析记录」里，让业务自己决定什么时候切过去。
    if (draft?.doc_id) {
      onMsg(
        `那一份拆解跑完了，草稿落库了（doc_id=${docId}），在下面「解析记录」第一条；` +
          "你现在看的这一版没被换掉。"
      );
      refresh();
      return;
    }
    showDraft(
      r.data,
      // 服务端算好的这一段：进度块那一屏只活一次往返，所以把它交给草稿这行继续说。
      elapsedMs == null ? null : (elapsedMs / 1000).toFixed(1)
    );
  }

  const adopt = useCallback((taskId, createdAt) => {
    cursor.current = 0;
    setRun({
      taskId, status: "pending", lines: [], err: "",
      createdAt: createdAt || null, runMs: null,
    });
  }, []);

  useEffect(() => {
    if (!run || TERMINAL.includes(run.status)) return undefined;
    let stopped = false;
    let misses = 0; // 连着几轮两头都没读到东西：不是慢，是这条任务已经不在了
    const tick = async () => {
      if (stopped) return;
      try {
        const [ev, det] = await Promise.all([
          api.taskEvents(run.taskId, cursor.current),
          api.taskDetail(run.taskId),
        ]);
        if (stopped) return;
        misses = 0;
        if (ev.ok) {
          cursor.current = ev.data.cursor;
          const added = (ev.data.events || [])
            .filter((e) => e.status === "line" && e.data)
            .map((e) => ({
              kind: e.data.mark || "",
              text: e.data.line || "",
              secs: e.data.secs,
              used: e.data.used_in == null
                ? null
                : { in: e.data.used_in, out: e.data.used_out, cached: e.data.used_cached },
            }));
          if (added.length) setRun((r) => r && { ...r, lines: [...r.lines, ...added] });
        }
        if (!det.ok) {
          setRun((r) => r && { ...r, err: det.error || "这条任务在库里读不到了" });
          return;
        }
        const detail = det.data;
        setRun((r) =>
          r && { ...r, status: detail.status, createdAt: detail.created_at, runMs: detail.elapsed_ms }
        );
        if (!TERMINAL.includes(detail.status)) return;
        if (detail.status === "succeeded") await collectDraft(run.taskId, detail.elapsed_ms);
        else
          setRun((r) =>
            r && { ...r, err: detail.error || "拆解没跑到头（状态：" + detail.status + "）" }
          );
      } catch {
        // 抖一下不算任务失败：它还在库里跑，下一轮再拉。但一直拉不到得自己收，
        // 不然这一屏会守着一行早被清掉的任务，转圈转到人以为还在跑。
        misses += 1;
        if (misses >= 5)
          setRun((r) => r && { ...r, err: "连着五次没读到这条任务（可能已被清理）" });
      }
    };
    tick();
    const timer = setInterval(tick, 1200);
    return () => {
      stopped = true;
      clearInterval(timer);
    };
    // draft?.doc_id 也在依赖里：草稿落回来那一步要看「此刻开的是哪一版」，
    // 不把它写进来，闭包里那份 draft 会停在开始拆解那一刻。
  }, [run?.taskId, run?.status, draft?.doc_id]); // eslint-disable-line react-hooks/exhaustive-deps

  // 刷新、换浏览器、关屏重开：只要那条拆解还在跑，回来就接着看它的进度。
  // 认领按 biz_key 的前缀（后端把「目标流程:原文指纹」写在那儿），别的流程的在跑任务不算。
  useEffect(() => {
    api
      .listTasks(PARSE_FLOW, 5)
      .then((r) => {
        if (!r.ok) return;
        const t = (r.data.items || []).find(
          (x) => (x.biz_key || "").startsWith(`${type}:`) && !TERMINAL.includes(x.status)
        );
        // 认领时把登记时间一起带上：这条可能已经跑了一半，「已等」要从它登记那一刻算起。
        if (t) adopt(t.task_id, t.created_at);
      })
      .catch(() => {}); // 这一条读不到只是少看一次进度，不该挡住整屏
  }, [type, adopt]);

  async function doParse() {
    setBusy("parsing");
    setErr("");
    setReceipt(null);
    try {
      const r = await api.parsePrompt(type, raw);
      if (!r.ok) {
        setErr(r.error || "拆解没开始");
        return;
      }
      if (r.data.reused) {
        onMsg("这份原文刚才已经贴过一次，接上那一条在跑的任务看（不再付一遍钱）。");
      }
      adopt(r.data.task_id);
    } catch (e) {
      setErr("拆解请求没送到服务端：" + e.message);
    } finally {
      setBusy("");
    }
  }

  async function doApply() {
    setBusy("applying");
    setErr("");
    try {
      const include = [...pickedRows.edits.map((e) => e.ref), ...picked];
      const r = await api.applyPromptDoc({
        type,
        doc_id: draft.doc_id,
        include,
        materialize: Object.keys(mat).filter((k) => mat[k]),
        overrides: overrideCount ? overrides : undefined,
      });
      if (!r.ok) {
        setErr(r.error || "生效没成");
        return;
      }
      setReceipt({ kind: "apply", data: r.data });
      // 本地这份草稿立刻换成「库里现在的那版」：状态推成已生效、edits 收窄成真正落的
      // 那几条。不推的话，按钮还挂着「生效这 N 条」，再点一次只能收到服务端那句
      // 「同一版不能生效两次」—— 那是界面自己挖的坑，不是业务做错了什么。
      setDraft({
        ...draft,
        state: r.data.applied.length + r.data.applied_params.length ? "applied" : "discarded",
        edits: r.data.applied,
        params: r.data.applied_params,
        rollback: r.data.rollback,
      });
      setChecked({});
      setMat({});
      // 落库用的是「人改过的那版」，服务端回来的行里带的就是那版正文：本地的改写账
      // 到这儿没用了，清掉才不会让下一版草稿继承上一版打过的字。
      setOv({});
      setEdit({});
      // 生效改了覆盖表，总览层那份「段落清单 + 字数 + 来源」就是旧账了：缓存丢掉、
      // 让外层重拉，不然业务点回总览看到的还是「代码默认」，等于这一屏白做。
      invalidate(type);
      onChanged?.();
      const human =
        r.data.applied.filter((e) => e.human_edited).length +
        r.data.applied_params.filter((p) => p.human_edited).length;
      onMsg(
        `生效 ${r.data.applied.length} 段 + ${r.data.applied_params.length} 个变量` +
          (human ? `（其中 ${human} 条是你重打的正文，不是模型给的那版）` : "") +
          "；旧值已记账，可以「退回这一版」。"
      );
      refresh();
      loadLatest();
    } catch (e) {
      setErr("生效请求没送到服务端：" + e.message);
    } finally {
      setBusy("");
    }
  }

  async function doRevert(docId) {
    setBusy("reverting");
    setErr("");
    try {
      const r = await api.revertPromptDoc(type, docId);
      if (!r.ok) {
        setErr(r.error || "退回没成");
        return;
      }
      setReceipt({ kind: "revert", data: r.data });
      if (draft?.doc_id === docId) setDraft({ ...draft, state: "reverted" });
      invalidate(type);
      onChanged?.();
      onMsg(`退回完成：还原了 ${r.data.restored.length} 项。`);
      refresh();
      loadLatest();
    } catch (e) {
      setErr("退回请求没送到服务端：" + e.message);
    } finally {
      setBusy("");
    }
  }

  const loadLatest = () =>
    api
      .promptDocLatest(type, "applied")
      .then((r) => r.ok && setApplied(r.data.doc))
      .catch(() => {});

  async function openDoc(docId) {
    setBusy("loading");
    setErr("");
    try {
      const r = await api.promptDoc(type, docId);
      if (!r.ok) {
        setErr(r.error || "这一版读不出来");
        return;
      }
      setDraft(r.data);
      setChecked(defaultCheck(r.data.edits, r.data.params));
      setMat({});
      setOv({});
      setEdit({});
      setReceipt(null);
      setTab("changes");
    } catch (e) {
      setErr("这一版读不出来：" + e.message);
    } finally {
      setBusy("");
    }
  }

  async function dropDoc(docId) {
    const r = await api.discardPromptDoc(type, docId).catch((e) => ({ error: e.message }));
    if (!r.ok) return setErr(r.error || "这一版没丢掉");
    if (draft?.doc_id === docId) setDraft(null);
    onMsg("这一版草稿删掉了（只删得掉没生效过的：生效过的是凭据）。");
    refresh();
  }

  const startOver = () => {
    setDraft(null);
    setReceipt(null);
    setErr("");
    setOv({});
    setEdit({});
    setRaw("");
  };

  const editable = draft?.state === "pending";

  return (
    <Layer
      title="贴一份提示词 → 模型拆成格子"
      flowName={flowName}
      type={type}
      onClose={onClose}
      msg={msg}
    >
      <div style={small}>
        把业务自己写的那份提示词（或一段需求）原样贴进来，模型会把它翻译成「这条流程的哪几个格子
        改成什么」。它<b style={{ color: "#1f2328" }}>只产草稿</b>：逐条看过、勾中、点生效，
        才写进覆盖表；没勾的一条不落；落不进可配格子的要求只会列出来提醒你要改流程代码。
        翻译得不合口径时，勾中的那一行可以<b style={{ color: "#1f2328" }}>就地重打</b>
        —— 你打的文字就是最终生效的那版，服务端拿它照样过一次流程自己的校验。
        拆解要在服务器上跑一分多钟：点了之后<b style={{ color: "#1f2328" }}>关掉这一屏也不会停</b>
        ，进度和跑完的草稿都记在这条任务上，回来接着看。
      </div>

      {!draft && (
        <>
          <div style={{ marginTop: 10 }}>
            <textarea
              value={raw}
              onChange={(e) => setRaw(e.target.value)}
              placeholder={"例：\n预算这一维判严一点：只认客户自己说出口的数。\n取值就留这三档：10万内、10-15万、未提及。\n把品牌名统一叫「海底捞」。"}
              style={{
                width: "100%",
                minHeight: 180,
                padding: 10,
                border: "1px solid #d0d7de",
                borderRadius: 8,
                background: "#f6f8fa",
                color: "#1f2328",
                fontFamily: "Consolas, monospace",
                fontSize: 13,
                lineHeight: 1.7,
                outline: "none",
                boxSizing: "border-box",
              }}
            />
            <div style={{ ...small, marginTop: 4 }}>
              {raw.length.toLocaleString()} 字（上限 {MAX_RAW.toLocaleString()} 字，超了请拆成两次贴）
            </div>
          </div>
          <div style={{ display: "flex", gap: 8, alignItems: "center", marginTop: 6 }}>
            <button
              style={btn(true, !raw.trim() || busy || !!run)}
              disabled={!raw.trim() || !!busy || !!run}
              onClick={doParse}
            >
              {run
                ? "拆解已在服务器上跑…"
                : busy === "parsing"
                  ? "登记中…"
                  : "开始拆解（约一分钟 · 一次约五分钱）"}
            </button>
            <span style={small}>
              这一步不改库；改哪几格要在这屏里点出来才算。{run ? " 关屏、刷新都不会停掉它。" : ""}
            </span>
          </div>
        </>
      )}

      {err && (
        <div style={{ ...box, borderColor: "#cf222e", color: "#cf222e", fontSize: 12 }}>
          {err}
          <button style={{ ...btn(false), marginLeft: 10 }} onClick={() => setErr("")}>
            知道了
          </button>
        </div>
      )}

      {run && !draft && <RunPanel run={run} onCollapse={() => setRun(null)} />}

      {draft && (
        <div style={{ marginTop: 10 }}>
          <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
            <b style={{ fontSize: 14 }}>这一版</b>
            <StateChip state={draft.state} />
            <span style={small}>
              {ranSecs && <>这一份拆了 {ranSecs} 秒 · </>}
              模型 <code>{draft.model || "-"}</code> · 拆出 {draft.edits?.length || 0} 条 ·
              拦下 {draft.blocked?.length || 0} 条 · 变量 {draft.params?.length || 0} 条 ·
              落不进格子 {draft.notes?.length || 0} 条
            </span>
            <button style={{ ...btn(false), marginLeft: "auto" }} onClick={startOver}>
              重新贴一份
            </button>
          </div>
          <div style={{ display: "flex", gap: 6, margin: "8px 0" }}>
            {[
              ["changes", "逐条改动（勾中的才生效）"],
              ["doc", "这份拆出来的整档模板"],
              ["raw", "业务贴的原文"],
            ].map(([k, label]) => (
              <button
                key={k}
                style={btn(tab === k) }
                onClick={() => setTab(k)}
              >
                {label}
              </button>
            ))}
          </div>

          {tab === "changes" && (
            <DraftBody
              draft={draft}
              editable={editable}
              checked={checked}
              setChecked={setChecked}
              mat={mat}
              setMat={setMat}
              open={open}
              setOpen={setOpen}
              ov={ov}
              setValue={setValue}
              edit={edit}
              toggleEdit={toggleEdit}
            />
          )}
          {tab === "doc" && (
            <>
              <div style={small}>
                这份文档是把上面勾中的那些行按格子标题排出来的，<b style={{ color: "#1f2328" }}>不是</b>
                让模型再写一篇 —— 内容和运行时拼给模型的那份同源。已生效的那一版就是业务平时该看的那一份。
              </div>
              {overrideCount > 0 && (
                <div style={{ ...small, color: "#9e6a03", marginTop: 4 }}>
                  下面这 {overrideCount} 条的正文你在上面重打过：这一栏还是模型最初拆出来的那份，
                  落库和生效后的模板用的是你改过的那版（「逐条改动」那一栏才是最终文字）。
                </div>
              )}
              <pre style={{ ...pre, maxHeight: 460 }}>{draft.rendered || "（这一版没回填出文档）"}</pre>
            </>
          )}
          {tab === "raw" && <pre style={{ ...pre, maxHeight: 460 }}>{draft.raw || "（这一版没存原文）"}</pre>}

          {editable ? (
            <div style={{ ...box, display: "flex", gap: 10, alignItems: "center", flexWrap: "wrap" }}>
              <button
                style={btn(true, !pickedRows.edits.length && !pickedRows.params.length)}
                disabled={(!pickedRows.edits.length && !pickedRows.params.length) || !!busy}
                onClick={doApply}
              >
                {busy === "applying"
                  ? "正在落库…"
                  : `生效这 ${pickedRows.edits.length + pickedRows.params.length} 条`}
              </button>
              <span style={small}>
                每条落库前还要过一次流程自己的校验（和段清单里手打保存同一个函数），
                过不了的原样退回给你。
              </span>
              {matNeeded.length > 0 && (
                <span style={{ fontSize: 12, color: matMissing.length ? "#cf222e" : "#9e6a03" }}>
                  {matNeeded.length} 条要把公共块写成自己的文字：
                  {matMissing.length
                    ? `还没勾「确认字面化」的那 ${matMissing.length} 条不会生效`
                    : "已单独确认，可以生效"}
                </span>
              )}
              {overrideCount > 0 && (
                <span style={{ fontSize: 12, color: "#1a7f37" }}>
                  {overrideCount} 条你重打过：落库的是你打的这一版，不是模型给的那版
                </span>
              )}
            </div>
          ) : (
            <div style={{ ...box, display: "flex", gap: 10, alignItems: "center", flexWrap: "wrap" }}>
              <span style={small}>
                这一版是「{STATE_LABEL[draft.state]?.text || draft.state}」，同一版不能生效第二次
                {draft.state === "applied" ? "（要重来请重新解析；要撤销请退回）" : ""}。
              </span>
              {draft.state === "applied" && (
                <button
                  style={{ ...btn(false), marginLeft: "auto" }}
                  disabled={!!busy}
                  onClick={() => doRevert(draft.doc_id)}
                >
                  {busy === "reverting" ? "正在还原…" : "退回这一版"}
                </button>
              )}
            </div>
          )}
        </div>
      )}

      {/* 回执放在草稿那一块外面：从「解析记录」里直接退回某一版时，草稿区可能根本没打开，
          那时候这一条「还原了 N 项 / 这几格被人工改过」是唯一的落点。 */}
      {receipt && <Receipt kind={receipt.kind} data={receipt.data} />}

      {!draft && applied && (
        <div style={{ marginTop: 12 }}>
          <div style={{ fontSize: 13, fontWeight: 600 }}>最后一次输出给你的模板</div>
          <div style={small}>
            这一份是人平时看的（业务口径都在上面），运行时模型读的就是它里面那些正文。
          </div>
          <div style={{ display: "flex", gap: 6, margin: "6px 0" }}>
            <button style={btn(true)} onClick={() => openDoc(applied.doc_id)}>
              打开这一版（含逐条改动与退回）
            </button>
            <span style={small}>
              生效于 {ago(applied.applied_at)} · {applied.edit_count} 条 · <code>{applied.model}</code>
            </span>
          </div>
          <pre style={{ ...pre, maxHeight: 320 }}>{applied.rendered}</pre>
        </div>
      )}

      <div style={{ marginTop: 14 }}>
        <div style={{ fontSize: 13, fontWeight: 600 }}>解析记录</div>
        <div style={small}>
          每次解析留一行凭据：谁点的、哪档模型、拆出几条、生效没有。列表只带元信息，
          原文和正文按行单独取（一份草稿几万字，清单不该背着它）。
        </div>
        {docs.length === 0 && <div style={small}>还没有解析记录。</div>}
        {docs.map((d) => (
          <div key={d.doc_id} style={{ ...box, display: "flex", gap: 10, alignItems: "center", flexWrap: "wrap" }}>
            <StateChip state={d.state} />
            <span style={small}>
              {ago(d.applied_at || d.created_at)} · 拆出 {d.edit_count} 条 · 拦下 {d.blocked_count} 条 ·{" "}
              <code>{d.model || "-"}</code> · {d.updated_by || "-"}
            </span>
            {d.error && <span style={{ fontSize: 12, color: "#cf222e" }}>{d.error}</span>}
            <span style={{ marginLeft: "auto", display: "flex", gap: 6 }}>
              <button style={btn(false)} disabled={!!busy} onClick={() => openDoc(d.doc_id)}>
                看这一版
              </button>
              {d.state === "pending" && (
                <button style={btn(false)} onClick={() => dropDoc(d.doc_id)}>
                  丢掉
                </button>
              )}
              {d.state === "applied" && (
                <button style={btn(false)} disabled={!!busy} onClick={() => doRevert(d.doc_id)}>
                  退回这一版
                </button>
              )}
            </span>
          </div>
        ))}
      </div>
    </Layer>
  );
}

function StateChip({ state }) {
  const s = STATE_LABEL[state] || { text: state || "-", color: "#57606a" };
  return (
    <span style={{ fontSize: 11, color: s.color, border: `1px solid ${s.color}55`, borderRadius: 10, padding: "1px 8px" }}>
      {s.text}
    </span>
  );
}

// 拆解进度那一块：后端每走一格往事件表追加一行，这里按游标增量拉回来逐行摆。
// 秒数取后端那份账（它自己进程里的单调时钟），不用浏览器时间：从点了「开始拆解」到
// 回第一行之间那几秒也是钱花掉的一段，用本地时间算会被读成「刚才是 0 秒」。
function RunPanel({ run, onCollapse }) {
  const done = TERMINAL.includes(run.status);
  // 「收起」只折这一屏里那串行，不丢这条任务：轮询照旧，跑完照样换成草稿。
  // 早先这里直接把任务从界面上摘掉，人以为拆完了没产出，其实草稿已经在库里。
  const [folded, setFolded] = useState(false);
  // 累计只到「最近一行报过数的」：模型那一行才带 token，其余行沿用上一次的数。
  const withUsage = run.lines.filter((l) => l.used);
  const spent = withUsage.length ? withUsage[withUsage.length - 1].used : null;
  // 跑完的用服务端算好的耗时（终点时刻由 worker 写，不受人关机影响）；没有耗时读数
  // （失败任务、老数据）就退回墙上时钟，宁可报「已经等了多久」也不报一个猜的数。
  const ran = run.runMs == null ? null : (run.runMs / 1000).toFixed(1);
  const waited = ran == null ? `已等 ${sinceText(run.createdAt)}` : `跑了 ${ran} 秒`;
  return (
    <div style={{ ...box, marginTop: 10 }}>
      <div style={{ display: "flex", gap: 10, alignItems: "center", flexWrap: "wrap" }}>
        <b style={{ fontSize: 13 }}>
          {done ? (run.status === "succeeded" ? "拆解跑完了" : "拆解停在这一步") : "模型正在拆"}
        </b>
        <span style={small}>
          {waited} · 进度 {run.lines.length} 行 · 状态 <code>{run.status}</code>
        </span>
        <span style={{ ...small, color: spent ? "#0969da" : "#afb8c1" }}>
          {spent ? `已花 ${spentText(spent)}` : "还没回第一笔 token 账"}
        </span>
      </div>
      {!folded && (
        <>
          <div style={{ ...small, marginTop: 4 }}>
            这是一条长任务：登记完接口就返回，跑在服务器上的 worker 里。关掉这一屏、刷新页面都不影响它跑完，
            跑完的草稿会落在「解析记录」里，重开这一屏会接上还在跑的那一条。
            表头那个「已等」是这条任务登记到现在（墙上时钟）；服务端量的那一段耗时，跑完之后写在下面那一版草稿的开头。
            每行左边那一列是拆解内部的计时（从模型开始转算起）——
            两个数不一样是正常的：前面那段可能在排队等 worker。
          </div>
          <div
            style={{
              marginTop: 8,
              maxHeight: 300,
              overflowY: "auto",
              border: "1px solid #eaeef2",
              borderRadius: 6,
              background: "#f6f8fa",
              padding: 8,
              fontFamily: "Consolas, monospace",
              fontSize: 12,
              lineHeight: 1.7,
            }}
          >
            {run.lines.map((l, i) => (
              <div key={i} style={{ display: "flex", gap: 8, alignItems: "baseline" }}>
                <span style={{ color: "#afb8c1", flex: "0 0 52px", textAlign: "right" }}>
                  {l.secs == null ? "" : `${l.secs}s`}
                </span>
                <span style={{ color: KIND_COLOR[l.kind] || "#57606a", wordBreak: "break-word" }}>
                  {l.text}
                </span>
              </div>
            ))}
            {!run.lines.length && (
              <div style={small}>（还没回第一行：它先把这条流程能改的格子清单读一遍，这一下要等几秒）</div>
            )}
          </div>
        </>
      )}
      {run.err && (
        <div style={{ marginTop: 8, color: "#cf222e", fontSize: 12 }}>
          这一条没走到草稿：{run.err}
        </div>
      )}
      <div style={{ display: "flex", gap: 8, marginTop: 8 }}>
        {done ? (
          <button style={btn(false)} onClick={onCollapse}>
            收起来，我重新贴一份
          </button>
        ) : (
          <button style={btn(false)} onClick={() => setFolded((f) => !f)}>
            {folded
              ? `展开进度（已经进了 ${run.lines.length} 行）`
              : "收起这些进度行（这一屏还守着，跑完自己换成草稿）"}
          </button>
        )}
      </div>
    </div>
  );
}

function DraftBody({ draft, editable, checked, setChecked, mat, setMat, open, setOpen,
                     ov, setValue, edit, toggleEdit }) {
  const edits = draft.edits || [];
  const params = draft.params || [];
  const blocked = draft.blocked || [];
  const notes = draft.notes || [];
  const sourced = edits.filter((e) => !e.unsourced);
  const loose = edits.filter((e) => e.unsourced);
  const toggle = (k) => setChecked({ ...checked, [k]: !checked[k] });
  // 只有在这屏重打过的行才进 ov；没打过的给 undefined，行上显示的还是模型给的那版
  const valOf = (ref) => (ref in ov ? ov[ref] : undefined);
  const rowProps = (e) => ({
    e,
    editable,
    checked: !!checked[e.ref],
    onCheck: () => toggle(e.ref),
    mat: !!mat[e.ref],
    onMat: () => setMat({ ...mat, [e.ref]: !mat[e.ref] }),
    open: !!open[e.ref],
    onOpen: () => setOpen({ ...open, [e.ref]: !open[e.ref] }),
    value: valOf(e.ref),
    onValue: (v) => setValue(e.ref, v),
    editing: !!edit[e.ref],
    onToggleEdit: () => toggleEdit(e.ref),
  });

  return (
    <>
      {sourced.length + loose.length + params.length === 0 && (
        <div style={{ ...box, fontSize: 12 }}>
          这一版没落到任何格子上 —— 那份原文里大概没有可配的东西，或者要求都写成了「要改流程代码」。
        </div>
      )}
      {sourced.length > 0 && (
        <Group title={`一、有出处的改动 · ${sourced.length} 条`} note="这句在业务原文里逐字找得到，默认已勾上。">
          {sourced.map((e) => (
            <EditRow key={e.ref} {...rowProps(e)} />
          ))}
        </Group>
      )}
      {loose.length > 0 && (
        <Group
          title={`二、引不出原文的改动 · ${loose.length} 条`}
          note="模型自己加的（业务没说这句话）。默认不勾 —— 一次误解析能把整条流程的判定口径改掉，而看不出是模型加的。"
          tone="#9e6a03"
        >
          {loose.map((e) => (
            <EditRow key={e.ref} {...rowProps(e)} />
          ))}
        </Group>
      )}
      {params.length > 0 && (
        <Group title={`三、预设变量 · ${params.length} 条`} note="正文里 {名字} 那种具名值的新值或新变量。">
          {params.map((p) => {
            const k = `param:${p.name}`;
            const v = valOf(k);
            const text = v === undefined ? p.value : v;
            const rewritten = v !== undefined && v !== p.value;
            return (
              <div key={k} style={box}>
                <div style={{ display: "flex", gap: 8, alignItems: "baseline", flexWrap: "wrap" }}>
                  {editable && (
                    <input type="checkbox" checked={!!checked[k]} onChange={() => toggle(k)} />
                  )}
                  <code style={{ color: "#1a7f37" }}>{p.name}</code>
                  <span style={small}>{p.creates ? "新建这一行" : "改已有值"}</span>
                  <span style={small}>{(p.before || "").length} → {text.length} 字</span>
                  {rewritten && <span style={{ fontSize: 11, color: "#1a7f37" }}>你重打过</span>}
                  {p.human_edited && (
                    <span style={{ fontSize: 11, color: "#1a7f37" }}>生效前你改过这一版</span>
                  )}
                  {p.unsourced && (
                    <span style={{ fontSize: 11, color: "#9e6a03" }}>原文里引不出这句</span>
                  )}
                  {editable && checked[k] && !edit[k] && (
                    <button style={{ ...btn(false), marginLeft: "auto", fontSize: 11 }}
                            onClick={() => toggleEdit(k)}>
                      改这个值
                    </button>
                  )}
                </div>
                {edit[k] ? (
                  <>
                    <textarea style={ta} value={text}
                              onChange={(ev) => setValue(k, ev.target.value)} />
                    <div style={{ ...small, marginTop: 4 }}>
                      {text.length.toLocaleString()} 字 · 点生效落的就是这一栏里的值（服务端照旧过一次变量校验）
                      {rewritten && (
                        <button style={{ ...btn(false), marginLeft: 8, fontSize: 11 }}
                                onClick={() => setValue(k, null)}>
                          恢复模型给的那版
                        </button>
                      )}
                    </div>
                  </>
                ) : (
                  <pre style={pre}>{text}</pre>
                )}
                {p.before && (
                  <>
                    <div style={{ ...small, marginTop: 4 }}>现在的值：</div>
                    <pre style={{ ...pre, maxHeight: 100 }}>{p.before}</pre>
                  </>
                )}
                {p.quote && <div style={small}>出处：{p.quote}</div>}
              </div>
            );
          })}
        </Group>
      )}
      {blocked.length > 0 && (
        <Group
          title={`四、被拦下的 · ${blocked.length} 条`}
          note="清单里没这个格子、模型档位、或过不了流程自己的校验。这些不会生效，也不用管。"
          tone="#57606a"
        >
          {blocked.map((b, i) => (
            <div key={`${b.ref || "x"}-${i}`} style={{ ...box, borderColor: "#d0d7de" }}>
              <div style={{ fontSize: 12 }}>
                <code style={{ color: "#57606a" }}>{b.ref || b.name || "?"}</code>
                {b.label && <span style={small}> · {b.label}</span>}
              </div>
              <div style={{ fontSize: 12, color: "#cf222e" }}>{b.error}</div>
            </div>
          ))}
        </Group>
      )}
      {notes.length > 0 && (
        <Group
          title={`五、落不进可配格子的要求 · ${notes.length} 条`}
          note="这些要改流程代码（.py），本工具不动 .py。列出来是为了让人知道「需求收到了，但这里办不了」。"
          tone="#9e6a03"
        >
          {notes.map((n, i) => (
            <div key={i} style={box}>
              <div style={{ fontSize: 12, color: "#9e6a03" }}>{n.need}</div>
              {n.quote && <div style={small}>出处：{n.quote}</div>}
            </div>
          ))}
        </Group>
      )}
    </>
  );
}

function Group({ title, note, children, tone }) {
  return (
    <div style={{ marginTop: 12 }}>
      <div style={{ fontSize: 13, fontWeight: 600, color: tone || "#1f2328" }}>{title}</div>
      <div style={small}>{note}</div>
      {children}
    </div>
  );
}

function EditRow({ e, editable, checked, onCheck, mat, onMat, open, onOpen,
                   value, onValue, editing, onToggleEdit }) {
  const rewritten = value !== undefined && value !== e.content;
  const text = rewritten ? value : e.content;
  return (
    <div style={{ ...box, borderColor: checked ? "#1f6feb" : "#d0d7de" }}>
      <div style={{ display: "flex", gap: 8, alignItems: "baseline", flexWrap: "wrap" }}>
        {editable && <input type="checkbox" checked={checked} onChange={onCheck} />}
        <b style={{ fontSize: 13 }}>{e.label}</b>
        <span style={small}>{scopeText(e.scope)}</span>
        <span style={small}>
          {e.before?.length ?? 0} 字 → {(text || "").length} 字
        </span>
        {e.whole && <span style={small}>整份模板</span>}
        {rewritten && <span style={{ fontSize: 11, color: "#1a7f37" }}>你重打过</span>}
        {e.human_edited && (
          <span style={{ fontSize: 11, color: "#1a7f37" }}>生效前你改过这一版</span>
        )}
        {e.unsourced && (
          <span style={{ fontSize: 11, color: "#9e6a03" }}>原文里引不出这句</span>
        )}
        {e.needs_materialize && (
          <span style={{ fontSize: 11, color: "#9e6a03" }}>要把公共块写成自己的文字</span>
        )}
        {e.materialized && (
          <span style={{ fontSize: 11, color: "#9e6a03" }}>这块已写成自己的文字</span>
        )}
        <span style={{ marginLeft: "auto", display: "flex", gap: 6 }}>
          {editable && checked && (
            <button style={{ ...btn(false), fontSize: 11 }} onClick={onToggleEdit}>
              {editing ? "收起编辑框" : rewritten ? "继续改这一格" : "改这一格的正文"}
            </button>
          )}
          <button style={{ ...btn(false), fontSize: 11 }} onClick={onOpen}>
            {open ? "收起正文" : "看这一格新正文"}
          </button>
        </span>
      </div>
      {e.quote && <div style={small}>出处：{e.quote}</div>}
      {e.why && <div style={small}>模型的说法：{e.why}</div>}
      {e.needs_materialize && editable && (
        <label style={{ ...small, marginTop: 4, display: "block", color: mat ? "#9e6a03" : "#cf222e" }}>
          <input type="checkbox" checked={mat} onChange={onMat} /> 确认字面化：改公共段以后这一格不再跟过来，
          这几块的内容由我负责（不勾这一条不会生效）
        </label>
      )}
      {editing && (
        <>
          <textarea style={ta} value={text} onChange={(ev) => onValue(ev.target.value)} />
          <div style={{ ...small, marginTop: 4 }}>
            {(text || "").length.toLocaleString()} 字 · 点「生效」落的就是这一栏，
            服务端还要用同一个校验函数再过一遍（值域漏「未提及」、模板丢了花括号都会被打回来）
            {rewritten && (
              <button style={{ ...btn(false), marginLeft: 8, fontSize: 11 }} onClick={() => onValue(null)}>
                恢复模型给的那版
              </button>
            )}
          </div>
        </>
      )}
      {open && (
        <>
          <div style={{ ...small, marginTop: 6 }}>
            {editing ? "最终生效的那版（和你上面打的同一份，只等你去落库）：" : "新正文："}
          </div>
          <pre style={pre}>{text}</pre>
          <div style={{ ...small, marginTop: 6 }}>
            现在生效的（{(e.before || "").length || 0} 字，
            {e.source_before === "default" ? "代码默认" : e.source_before === "flow" ? "公共段" : "本节点已覆盖"}）：
          </div>
          <pre style={{ ...pre, maxHeight: 180 }}>{e.before || "（空）"}</pre>
        </>
      )}
    </div>
  );
}

function Receipt({ kind, data }) {
  if (kind === "revert") {
    return (
      <div style={{ ...box, borderColor: "#9e6a03" }}>
        <div style={{ fontSize: 13, fontWeight: 600, color: "#9e6a03" }}>
          退回：还原了 {(data.restored || []).length} 项
        </div>
        {(data.overwritten || []).length > 0 && (
          <div style={{ ...small, color: "#cf222e" }}>
            这几格在生效之后又被人工改过，那一次改动被这次退回覆盖了（要恢复请去段清单重打）：
            {(data.overwritten || []).map((o, i) => (
              <div key={i}>· {o.ref} —— {o.note}</div>
            ))}
          </div>
        )}
      </div>
    );
  }
  const fp = (data.fingerprints || []).filter((f) => f.changed);
  return (
    <div style={{ ...box, borderColor: "#1a7f37" }}>
      <div style={{ fontSize: 13, fontWeight: 600, color: "#1a7f37" }}>
        生效：落了 {data.applied.length + data.applied_params.length} 条
        {data.skipped?.length > 0 && ` · 没勾 ${data.skipped.length} 条`}
        {data.failed?.length > 0 && ` · 落库时没过校验 ${data.failed.length} 条`}
      </div>
      {data.failed?.length > 0 && (
        <div style={{ ...small, color: "#cf222e" }}>
          {data.failed.map((f, i) => (
            <div key={i}>· {f.label || f.ref}：{f.error}</div>
          ))}
        </div>
      )}
      <div style={{ ...small, marginTop: 6 }}>
        这一步比的是「本地拼出来的 prompt 指纹」（不打模型、不花钱）：{fp.length} 个步骤拼出来的文字变了。
      </div>
      {fp.map((f) => (
        <div key={f.node} style={small}>
          · <code>{f.node}</code> <code>{f.before}</code> → <code>{f.after}</code>
        </div>
      ))}
    </div>
  );
}
