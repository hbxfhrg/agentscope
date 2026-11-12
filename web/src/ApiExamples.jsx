import { useEffect, useState } from "react";
import * as api from "./api.js";
import { OKISH, FAILEDISH, debugActions, followTarget, isRealContent, isTerminal, writeContent } from "./debugRun.js";
import ConfigScreen, { small } from "./ConfigScreen.jsx";

// 接口示例：一条流程对外怎么调 —— 直接调用接口，和登记进任务列表。
//
// 这一屏要说的那句话是「接口只收业务文本，其它都有默认值」，而这句话的真值分散在三处：
// 路由的请求体声明、参数页上配了预设值的入参字段、流程代码真读得到的 ctx 键。三样都由
// /api/flow/config/api 现读现算回给这里，页面一个字段名都不写死 —— 接口加一个可选字段，
// 例子不会过时；接口改必填，这一屏当场跟着变。
//
// 两种调法各给一份能直接粘的例子：直调那条适合「我就要这一次的结果」，任务那条适合
// 「批量塞进来、跑完回调我」。标签提取这类动辄一两分钟的流程，默认姿态是后者。
//
// 每份例子下面挂着「调试」：请求体可改、原样发一次、回 task_id 就自己跟到终态，把调用方
// 真拿到的成品摊在同一屏上。这一屏从此不再只是「照着粘」的说明 —— 它把话说到「现在就试」，
// 所以发送按钮的文案直说真调用要花钱，而跟任务用的是 /result（对外成品），不是任务档案，
// 免得人在这里看到一堆中间步骤、又以为那就是客户收得到的东西。

const box = {
  border: "1px solid #d0d7de",
  borderRadius: 8,
  padding: "10px 12px",
  margin: "10px 0",
};
const mono = { fontFamily: "Consolas, 'Courier New', monospace" };
const btn = {
  padding: "2px 9px",
  border: "1px solid #d0d7de",
  borderRadius: 6,
  background: "transparent",
  color: "#57606a",
  cursor: "pointer",
  fontSize: 11,
};
// 「调试」这一枚不能用 btn 那套 11 号灰字：同一屏上「复制」也是它，两种分量的东西长得
// 一样，结果主入口被读成正文（截图里就是「没看到按钮」）。描绿边、加粗、13 号，
// 字色还是深灰 —— 底色保持透明，免得和展开态那个绿底配白字在同一块里交叉配对。
const debugBtn = {
  padding: "5px 14px",
  border: "1.5px solid #1a7f37",
  borderRadius: 6,
  background: "transparent",
  color: "#1f2328",
  cursor: "pointer",
  fontSize: 13,
  fontWeight: 700,
};
const TYPE_LABEL = {
  string: "文本",
  number: "数字",
  integer: "整数",
  boolean: "是/否",
  object: "对象",
  array: "数组",
  any: "任意",
};

function Snippet({ label, text, maxHeight, copyLabel = "复制" }) {
  const [copied, setCopied] = useState("");
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text);
      setCopied("已复制");
    } catch (e) {
      // 非安全上下文（http 打开的页面）里 clipboard 会直接拒，这时候让人自己选走
      setCopied("复制没成，手动选走吧");
    }
  };
  return (
    <div style={{ marginTop: 8 }}>
      <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
        <span style={{ ...small, marginTop: 0 }}>{label}</span>
        <button style={{ ...btn, marginLeft: "auto" }} onClick={copy}>
          {copied || copyLabel}
        </button>
      </div>
      <pre
        style={{
          ...mono,
          margin: "4px 0 0",
          padding: "8px 10px",
          border: "1px solid #d0d7de",
          borderRadius: 6,
          background: "#f6f8fa",
          color: "#1f2328",
          fontSize: 12,
          lineHeight: 1.65,
          whiteSpace: "pre-wrap",
          wordBreak: "break-all",
          // 一份标签结果是七千字，不框住高度这一屏就拉不到底；框住了要能滚，
          // 不然等于把结果藏起来。
          ...(maxHeight ? { maxHeight, overflowY: "auto" } : null),
        }}
      >
        {text}
      </pre>
    </div>
  );
}

function Fields({ fields }) {
  if (!fields.length) {
    return <div style={small}>这条接口没声明请求体字段。</div>;
  }
  return (
    <table style={{ width: "100%", borderCollapse: "collapse", marginTop: 8 }}>
      <thead>
        <tr style={{ textAlign: "left", fontSize: 11, color: "#57606a" }}>
          <th style={{ padding: "3px 6px", fontWeight: 400 }}>字段</th>
          <th style={{ padding: "3px 6px", fontWeight: 400 }}>类型</th>
          <th style={{ padding: "3px 6px", fontWeight: 400 }}>必填</th>
          <th style={{ padding: "3px 6px", fontWeight: 400 }}>不传会怎样</th>
          <th style={{ padding: "3px 6px", fontWeight: 400 }}>接口自己这句说明</th>
        </tr>
      </thead>
      <tbody>
        {fields.map((f) => (
          <tr key={f.name} style={{ borderTop: "1px solid #eaeef2", fontSize: 12 }}>
            <td style={{ padding: "4px 6px", ...mono }}>{f.name}</td>
            <td style={{ padding: "4px 6px", color: "#57606a" }}>
              {TYPE_LABEL[f.type] || f.type}
            </td>
            <td style={{ padding: "4px 6px" }}>
              {f.required ? (
                <b style={{ color: "#1a7f37" }}>必填</b>
              ) : (
                <span style={{ color: "#57606a" }}>可省</span>
              )}
            </td>
            <td style={{ padding: "4px 6px", color: "#57606a" }}>
              {f.required ? "—" : f.default === null || f.default === undefined
                ? "当没给这个字段"
                : `用默认值 ${JSON.stringify(f.default)}`}
            </td>
            <td style={{ padding: "4px 6px", color: "#57606a", lineHeight: 1.6 }}>{f.desc}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function curlOf(path, body) {
  return [
    `curl -X POST "${window.location.origin}${path}" \\`,
    `  -H "Content-Type: application/json" \\`,
    `  -d '${JSON.stringify(body)}'`,
  ].join("\n");
}

// 「调试」：把这一屏上的例子真发一次，看回来的东西。
//
// 这三个按钮要说清一件事 —— 发出去的是真调用。它起一条任务、真打模型、按量花钱，
// 标签提取这类还要跑一两分钟，所以文案不写「试运行」这种听着不要钱的字。
//
// 什么时候该跟、跟哪个任务，内容该塞进哪个字段，判据在 debugRun.js（那边有断言），这里只负责渲染。
// 跟任务用 GET /api/ai/tasks/{id}/result（和回调体同一份算法），不用 /api/ai/tasks/{id}：
// 后者是任务档案，带每步预览，排障看它；这一屏要的是「调用方最后拿到的成品长什么样」。
const STATUS_LABEL = {
  pending: "排队中",
  queued: "已登记",
  running: "在跑",
  done: "跑完了",
  succeeded: "跑完了",
  failed: "失败了",
  canceled: "已取消",
  canceling: "在取消",
  awaiting: "挂起等人工决策",
};
// 终态里只有这两种真给得出成品；failed / canceled 给原因，awaiting 给「等人点头」那句提示
// —— 两个集合连同按钮的出现判据都在 debugRun.js，那里有断言。
const inputStyle = {
  ...mono,
  width: "100%",
  boxSizing: "border-box",
  minHeight: 110,
  maxHeight: 240,
  padding: "8px 10px",
  border: "1px solid #d0d7de",
  borderRadius: 6,
  background: "#f6f8fa",
  color: "#1f2328",
  fontSize: 12,
  lineHeight: 1.65,
  resize: "vertical",
};

function Debug({ entry, type, inputKey, inputKind }) {
  const [open, setOpen] = useState(false);
  const [bodyText, setBodyText] = useState(() => JSON.stringify(entry.example, null, 2));
  const [badJson, setBadJson] = useState("");
  const [sending, setSending] = useState(false);
  const [resp, setResp] = useState(null);
  const [taskId, setTaskId] = useState("");
  const [watching, setWatching] = useState(false);
  const [follow, setFollow] = useState(null);
  const [waited, setWaited] = useState(0);
  const [filling, setFilling] = useState(false);
  const [note, setNote] = useState("");

  // 换一条流程 = 换一份例子，上面那些状态得跟着清干净，不然发送按钮发的是上一条流程的正文。
  useEffect(() => {
    setBodyText(JSON.stringify(entry.example, null, 2));
    setBadJson("");
    setResp(null);
    setTaskId("");
    setWatching(false);
    setFollow(null);
    setNote("");
  }, [entry]);

  useEffect(() => {
    // 收起调试就停手：人不在这屏看了，后台继续每两秒打一次接口是没道理的。
    // 重新展开时 watching 还是真的，跟随自动接上，任务不会丢。
    if (!open || !watching) return undefined;
    const t = setInterval(() => setWaited((v) => v + 1), 1000);
    return () => clearInterval(t);
  }, [open, watching]);

  useEffect(() => {
    if (!open || !watching || !taskId) return undefined;
    let alive = true;
    const tick = async () => {
      const r = await api.postRaw("GET", `/api/ai/tasks/${taskId}/result`, undefined, { timeoutMs: 20000 });
      if (!alive) return;
      setFollow(r);
      const status = (r.data?.data || {}).status;
      // 终态就停：跟着只会白打接口，还会把「已跟 N 秒」那个数一直涨下去
      if (r.ok && isTerminal(status)) setWatching(false);
    };
    tick();
    const t = setInterval(tick, 2000);
    return () => {
      alive = false;
      clearInterval(t);
    };
  }, [open, watching, taskId]);

  const send = async () => {
    let body;
    try {
      body = JSON.parse(bodyText);
    } catch (e) {
      setBadJson(`请求体不是合法 JSON：${e.message}`);
      return;
    }
    setBadJson("");
    setSending(true);
    setResp(null);
    setFollow(null);
    setTaskId("");
    setWatching(false);
    setWaited(0);
    const r = await api.postRaw(entry.method, entry.path, body);
    setSending(false);
    setResp(r);
    // 喂给判据的是响应信封（{ok, data:{status, task_id}}），不是 postRaw 那层壳：
    // 少剥一层就是「任务号在、跟随没起来」，浏览器里真点一次才暴露出来。
    const target = followTarget(r.ok ? r.data : null);
    if (target.taskId) {
      setTaskId(target.taskId);
      setWatching(target.watching);
    }
  };

  // 例子内那句占位发出去是「跑得通但没意义」，所以要一个「把上一条真提交的内容搬过来」的口子。
  // 搬的是任务行里的 input，不是让人再粘一遍两万字对话。
  const fillFromLatest = async () => {
    setFilling(true);
    setNote("");
    try {
      // 这里全程用 postRaw 而不是 api.taskDetail：那条 helper 是看板共用的、不带超时，
      // 而回填只要 input 一个字段。开发库上「按主键 SELECT 都能挂住」真发生过一次
      // （WinError 1236 断连），那种时候不该让这一屏的按钮转成无限分钟。
      const list = await api.postRaw("GET", "/api/ai/tasks", { type, limit: 10 }, { timeoutMs: 30000 });
      if (!list.ok) {
        setNote(`找最近任务没成：${list.error || `HTTP ${list.httpStatus}`}`);
        return;
      }
      const items = ((list.data || {}).data || {}).items || [];
      if (!items.length) {
        setNote(`这条流程（${type}）还没有过任务，先提交一条才有内容可搬。`);
        return;
      }
      for (const it of items) {
        const d = await api.postRaw("GET", `/api/ai/tasks/${it.task_id}`, undefined, { timeoutMs: 30000 });
        if (!d.ok) {
          // 读不动就停在这儿说清是哪一条，不去连着敲十条超时
          setNote(`最新那条（${it.task_id}，${STATUS_LABEL[it.status] || it.status}）读不动：` +
                  `${d.error || `HTTP ${d.httpStatus}`}。等库缓过来再点一次。`);
          return;
        }
        const value = (((d.data || {}).data || {}).input || {})[inputKey];
        if (isRealContent(value)) {
          let body;
          try {
            body = JSON.parse(bodyText);
          } catch (e) {
            setNote("请求体已经改坏了（不是合法 JSON），先修好再回填。");
            return;
          }
          const next = writeContent(body, inputKey, value);
          setBodyText(JSON.stringify(next, null, 2));
          setBadJson("");
          setNote(
            `填的是任务 ${it.task_id} 的 ${inputKey}（${value.length} 字，` +
              `${STATUS_LABEL[it.status] || it.status}，${(it.created_at || "时间未知").replace("T", " ")}）。`,
          );
          return;
        }
      }
      setNote(`翻了最近 ${items.length} 条任务，input.${inputKey} 都是空的，没内容可搬。`);
    } catch (e) {
      setNote(`找最近任务失败：${e.message}`);
    } finally {
      setFilling(false);
    }
  };

  const cancel = async () => {
    setNote("");
    try {
      const r = await api.cancelTask(taskId);
      const status = (r.data || {}).status;
      setNote(`已请求取消 ${taskId}${status ? `，现在状态：${STATUS_LABEL[status] || status}` : ""}。`);
      // 取消之后把跟随打开一次：poll 里那句 tick() 会立刻读一遍真状态，读到终态自己就停。
      // 不这么做的话，挂在人工确认上那条取消完，屏上还写着「挂起等人工决策」、
      // 底下一条说「现在状态：已取消」，两个意思摆在一起让人以为按钮按坏了。
      setWatching(true);
    } catch (e) {
      setNote(`取消没成：${e.message}（这条多半已经进终态了）`);
    }
  };

  const status = (follow?.data?.data || {}).status || "";
  const result = (follow?.data?.data || {}).result;
  const actions = debugActions(status);
  const respText = resp ? JSON.stringify(resp.data ?? { error: resp.error }, null, 2) : "";
  // 这条流程吃的是文本还是文件，回填按钮上那两个字要跟着变 —— 工牌质检写成「正文」，
  // 人就会以为填进去的是一段文字，其实填的是 file_id。
  const what = inputKind === "file" ? "文件" : "正文";

  return (
    <div style={{ marginTop: 10 }}>
      <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
        <button
          style={{ ...debugBtn, ...(open ? { background: "#1a7f37", color: "#fff", borderColor: "#1a7f37" } : null) }}
          onClick={() => setOpen((v) => !v)}
        >
          {open ? "收起调试" : "调试这条接口"}
        </button>
        <span style={{ ...small, marginTop: 0 }}>
          {open ? "发出去是真调用：起一条任务、真打模型、按量花钱。" : "把这一屏的例子原样发一次，看回来的东西。"}
        </span>
        {watching && (
          <button style={{ ...btn, marginLeft: "auto" }} onClick={() => setWatching(false)}>
            停止跟随
          </button>
        )}
      </div>

      {open ? (
        <div style={{ border: "1px dashed #d0d7de", borderRadius: 8, padding: "10px 12px", marginTop: 8 }}>
          <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
            <span style={{ ...small, marginTop: 0 }}>请求体（可改）· {bodyText.length} 字</span>
            {inputKey && (
              <button style={{ ...btn, marginLeft: "auto" }} onClick={fillFromLatest} disabled={filling}>
                {filling ? "找最近的任务…" : `填入最近一次真提交的${what}`}
              </button>
            )}
            <button
              style={{
                ...btn,
                marginLeft: inputKey ? undefined : "auto",
                background: "#1a7f37",
                color: "#fff",
                borderColor: "#1a7f37",
              }}
              onClick={send}
              disabled={sending}
            >
              {sending ? "发送中…" : `发送 ${entry.method} ${entry.path}`}
            </button>
          </div>
          <textarea
            style={{ ...inputStyle, marginTop: 6, borderColor: badJson ? "#cf222e" : "#d0d7de" }}
            value={bodyText}
            spellCheck={false}
            onChange={(e) => setBodyText(e.target.value)}
          />
          {/* 这句得跟着流程吃什么变：不吃内容的流程（客流单那种）例子里一个占位都没有，
              照发就是最便宜的试跑；吃内容的流程照发才是白交一次模型钱。 */}
          <div style={{ ...small, marginTop: 4 }}>
            {inputKey ? (
              <>
                例子里 <code>&lt;尖括号&gt;</code> 是占位串：接口不会拦它（字段齐的），照样登记一条任务、
                照样打模型、照样花钱，只是没有业务内容可提，成品大概率全是兜底值 ——
                白交一次钱。要看到真成品，先点上面那个回填。
              </>
            ) : (
              <>
                这条流程不吃调用方内容（<code>FLOW_META.input = none</code>），例子里没有占位串要换 ——
                直接发就是最便宜的一次试跑。
              </>
            )}
          </div>
          {badJson && <div style={{ ...small, color: "#cf222e", marginTop: 4 }}>{badJson}</div>}
          {note && <div style={{ ...small, marginTop: 4 }}>{note}</div>}

          {resp && (
            <div style={{ fontSize: 12, marginTop: 10 }}>
              <span style={{ color: resp.ok ? "#1a7f37" : "#cf222e", ...mono }}>
                HTTP {resp.httpStatus}
              </span>
              <span style={{ color: "#57606a" }}>
                {" "}· 耗时 {(resp.ms / 1000).toFixed(1)} 秒 ·{" "}
                {resp.ok ? "接口收了" : "接口拒了，下面的响应体就是它给的理由"}
              </span>
            </div>
          )}
          {resp && <Snippet label="响应" text={respText} maxHeight={260} />}

          {taskId && (
            <div style={{ fontSize: 12, marginTop: 10, lineHeight: 1.8 }}>
              <div>
                <span style={{ ...mono, color: "#1a7f37" }}>{taskId}</span>{" "}
                <span style={{ color: "#57606a" }}>
                  {" "}·{" "}
                  {watching
                    ? `跟到第 ${waited} 秒，每 2 秒取一次结果`
                    : isTerminal(status)
                      ? `${STATUS_LABEL[status] || status} —— 跟到这儿就停了`
                      : `已停止跟随，当时是「${STATUS_LABEL[status] || status || "没读到状态"}」`}
                </span>
                {!watching && actions.follow && (
                  <button style={{ ...btn, marginLeft: 8 }} onClick={() => setWatching(true)}>
                    继续跟随
                  </button>
                )}
                {actions.cancel && (
                  <button style={{ ...btn, marginLeft: 8 }} onClick={cancel}>
                    取消这条任务
                  </button>
                )}
              </div>
              {follow && !follow.ok && (
                <div style={{ color: "#cf222e" }}>
                  取结果没成：{follow.error || `HTTP ${follow.httpStatus} —— ` +
                    JSON.stringify(follow.data?.detail ?? follow.data ?? "")}
                  （跟随继续，下一次照问）
                </div>
              )}
              {follow?.data?.data?.note && (
                <div style={{ color: "#57606a" }}>{follow.data.data.note}</div>
              )}
              {/* 成品只在「真跑完了」出现。跑动中、失败了、挂在人工确认上，都渲染不出成品，
                  那种时候摆一个 业务结果（空的） {} 是让人读成「结果就是空」—— 三个意思差很远。 */}
              {follow && isTerminal(status) &&
                (OKISH.has(status) ? (
                  <Snippet
                    label={`业务结果（${Object.keys(result || {}).join("、") || "空的"}）`}
                    text={JSON.stringify(result || {}, null, 2)}
                    maxHeight={320}
                    copyLabel="复制结果"
                  />
                ) : (
                  <div style={{ ...small, marginTop: 6 }}>
                    {status === "canceled"
                      ? "这条被取消了 —— 不会有成品。要再跑一次，重新点发送。"
                      : FAILEDISH.has(status)
                        ? "这一条没跑出成品 —— 原因在顶上「任务列表」那一屏的详情里。"
                        : "这条停在人工确认上 —— 到「任务列表」那一屏点「续跑」给了决策，成品才会出来。"}
                  </div>
                ))}
            </div>
          )}
        </div>
      ) : (
        // 收起时这里还是那份只读例子；展开后它就是可改的那一份 —— 同一份 JSON 摆两遍
        // 是重复，而「调试」和「例子」要占的本来就是同一个位置。
        <Snippet label="请求体（只带必填字段，其余走默认值）" text={bodyText} />
      )}
    </div>
  );
}

function Entry({ index, title, lead, entry, kindLabel, type, inputKey, inputKind, children }) {
  if (!entry) {
    return (
      <div style={box}>
        <b style={{ fontSize: 14 }}>
          {index}、{title}
        </b>
        <div style={{ ...small, marginTop: 6 }}>
          {kindLabel}：这条流程没声明专用入口（流程自己的 <code>FLOW_META</code> 里 <code>api</code>{" "}
          是空的），所以只有「登记进任务列表」那一条路。
        </div>
      </div>
    );
  }
  const bodyText = JSON.stringify(entry.example, null, 2);
  return (
    <div style={box}>
      <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
        <b style={{ fontSize: 14 }}>
          {index}、{title}
        </b>
        <span style={{ ...mono, fontSize: 12, color: "#1a7f37" }}>
          {entry.method} {entry.path}
        </span>
      </div>
      <div style={{ ...small, marginTop: 4 }}>{lead}</div>
      {!entry.resolved && (
        <div style={{ ...small, color: "#cf222e", marginTop: 6 }}>
          接口声明写的是 <code>{entry.method} {entry.path}</code>，但路由表里没有这条 ——
          下面的例子照声明写出来，真调会 404。这是入口和实现脱节，不是例子写错。
        </div>
      )}
      {/* 「调试」占掉原来那份只读例子的位置（盒子顶上），不放字段表后面：那张表十几行，
          按钮落在 y≈938 而视口只有 772 高 —— 首屏看不见，等于没做这个入口。
          没落在路由表上的接口不给按钮，上面那行红字已经把原因说完了。 */}
      {entry.resolved ? (
        <Debug entry={entry} type={type} inputKey={inputKey} inputKind={inputKind} />
      ) : (
        <Snippet label="请求体（只带必填字段，其余走默认值）" text={bodyText} />
      )}
      <Snippet label="curl" text={curlOf(entry.path, entry.example)} />
      <Fields fields={entry.fields} />
      {children}
    </div>
  );
}

export default function ApiExamples({ type, flowName, msg }) {
  const [data, setData] = useState(null);
  const [err, setErr] = useState("");

  useEffect(() => {
    setData(null);
    setErr("");
    let alive = true;
    api
      .configApi(type)
      .then((r) => {
        if (!alive) return;
        if (!r.ok) setErr(r.error || "读不到接口信息");
        else setData(r.data);
      })
      .catch((e) => alive && setErr("读接口信息失败：" + e.message));
    return () => {
      alive = false;
    };
  }, [type]);

  if (err) {
    return (
      <ConfigScreen title="接口示例" flowName={flowName} type={type} msg={msg}>
        <div style={{ fontSize: 13, color: "#cf222e" }}>{err}</div>
      </ConfigScreen>
    );
  }
  if (!data) {
    return (
      <ConfigScreen title="接口示例" flowName={flowName} type={type} msg={msg}>
        <div style={{ fontSize: 13, color: "#57606a" }}>接口信息读取中…</div>
      </ConfigScreen>
    );
  }

  const required = (data.direct || data.task).fields
    .filter((f) => f.required)
    .map((f) => f.name);
  // 内容字段是不是必填，两条路不一样：直调那条接口把它标成必填，任务那条只标 type。
  // 这句得跟着变 —— 对着「必填的只有 type」补一句「也就是把文件交进来」是自相矛盾。
  const inputRequired = required.includes(data.input_key);
  const presets = Object.entries(data.preset_input || {});
  const vars = data.prompt_vars || [];

  return (
    <ConfigScreen title="接口示例" flowName={flowName} type={data.type} msg={msg}>
      <div style={{ fontSize: 13, lineHeight: 1.8, marginTop: 2 }}>
        调 <b>{data.flow_name}</b>（<code>{data.type}</code>）有两种方式：
        <b>直接调用接口</b>拿这一次的结果，或<b>登记进任务列表</b>由 worker 排队跑、跑完回调。
        这条流程必填的只有 {required.length ? <code>{required.join("、")}</code> : "没有字段"}
        {!data.input_key ? (
          <>
            {" "}
            —— 这条流程不吃调用方内容（<code>FLOW_META.input = none</code>），
            登记任务时给个 <code>type</code> 就能跑。
          </>
        ) : inputRequired ? (
          <>
            {" "}
            —— 也就是把业务{data.input_kind === "file" ? "文件" : "文本"}交进来，
            模型档位、提示词变量、条数上限这些都不从接口传，在「参数配置」那一屏预设。
          </>
        ) : (
          <>
            {" "}
            —— 内容走 <code>{data.input_key}</code>：接口没把它标成必填，但不带它这一单没东西可跑。
            模型档位、提示词变量、条数上限这些都不从接口传，在「参数配置」那一屏预设。
          </>
        )}
      </div>

      <Entry
        index="一"
        title="直接调用接口"
        kindLabel="直调"
        entry={data.direct}
        type={data.type}
        inputKey={data.input_key}
        inputKind={data.input_kind}
        lead={
          data.direct
            ? "一次 HTTP 请求对应这一次调用。标签提取这类流程动辄一两分钟，" +
              "默认姿态仍是「提交即返回」（" +
              (data.direct.fields.find((f) => f.name === "wait_secs")
                ? `wait_secs=${data.direct.fields.find((f) => f.name === "wait_secs").default}`
                : "不等待") +
              "），拿 task_id 去查或等回调；确实要同步，把等待秒数调大，超时也不报错、照样回 task_id。"
            : ""
        }
      />

      <Entry
        index="二"
        title="登记进任务列表"
        kindLabel="任务"
        entry={data.task}
        type={data.type}
        inputKey={data.input_key}
        inputKind={data.input_kind}
        lead="批量塞任务、要排队和重试、要回调的走这一条：登记一行立刻返回 task_id，worker 池按并发上限抢租约执行，进度写事件表，断线重连按游标补。"
      >
        <div style={{ ...small, marginTop: 10 }}>
          登记之后怎么把结果拿回来（把 <code>{"{task_id}"}</code> 换成回执里那个）：
        </div>
        {(data.read_back || []).map((r) => (
          <div key={r.path} style={{ fontSize: 12, marginTop: 3, lineHeight: 1.7 }}>
            <span style={{ ...mono, color: "#1a7f37" }}>
              {r.method} {r.path}
            </span>
            {r.summary && <span style={{ color: "#57606a" }}> —— {r.summary}</span>}
          </div>
        ))}
        <div style={{ ...small, marginTop: 8 }}>
          跑完想被推一次：提交时传 <code>callback_url</code>，投递走 outbox，带 HMAC 签名、
          失败按退避重试；不传就不发。
        </div>
      </Entry>

      <div style={box}>
        <b style={{ fontSize: 14 }}>三、哪些不用传，去哪儿改</b>
        <div style={{ ...small, marginTop: 4 }}>
          这一栏是「接口只收业务文本」这句话的凭据：下面这些值不从请求体进来。
        </div>
        {presets.length > 0 ? (
          <div style={{ fontSize: 12, marginTop: 8, lineHeight: 1.8 }}>
            提交时不带这些字段，就用参数页配的预设值：
            {presets.map(([name, value]) => (
              <div key={name} style={{ marginTop: 2 }}>
                <code style={mono}>{name}</code>
                <span style={{ color: "#57606a" }}> = </span>
                <span style={{ whiteSpace: "pre-wrap" }}>{value || "（预设值是空的）"}</span>
              </div>
            ))}
          </div>
        ) : (
          <div style={{ ...small, marginTop: 8 }}>
            参数页现在没给这条流程配「入参默认值」：请求体里不带的字段，走的是流程代码里的默认。
            想把某个值改成业务常用值，去顶上「参数配置」那一页建一行。
          </div>
        )}
        {vars.length > 0 ? (
          <div style={{ ...small, marginTop: 8 }}>
            提示词变量 {vars.length} 个（{vars.slice(0, 8).join("、")}
            {vars.length > 8 ? "……" : ""}）：它们进的是正文，不占请求体；本次想临时换值，
            直调传 <code>params</code>，走任务那条路把 <code>params</code> 放进{" "}
            <code>input</code> 里。
          </div>
        ) : (
          <div style={{ ...small, marginTop: 8 }}>
            提示词变量参数页上一个都没配，正文里的 <code>{"{花括号}"}</code> 读的是流程代码里的默认值。
            这一次想临时给个值：直调传 <code>params</code>，走任务那条路把 <code>params</code> 放进{" "}
            <code>input</code> 里；想固定下来，去「参数配置」建一行。
          </div>
        )}
        <div style={{ ...small, marginTop: 8 }}>
          这条流程的步骤真读得到的键：
          <code style={{ ...mono, color: "#1f2328" }}>
            {" "}
            {(data.input_fields || []).join(" / ") || "（没解析出来）"}
          </code>
          —— 往 <code>input</code> 里塞名单之外的键不会报错，但也没人接。
        </div>
      </div>
    </ConfigScreen>
  );
}
