// 运维中心点任务那一行之后的一整屏：这条任务的运算过程（每一步的状态、类型、耗时、
// 尝试次数、错误）和中间输出（落进步骤表的正文）按它真实跑过的次序排在一起读。
//
// 为什么开一层，而不是留在列表下面那块面板里：一次任务 9~19 步，每步预览 4,096 字、
// 全文能到一万六千字；那半屏既要装任务档案又要装步骤正文，两头都读不完。壳（Layer.jsx）
// 和「看全文」的读法（StepValue.jsx）都复用运行台那两套 —— 同一件事只写一遍，业务在
// 运行台和运维中心之间跳时看到的也是同一个壳、同一种关闭方式（只有显式关闭，点空白不关）。
//
// 一屏之内的顺序和接口对齐：档案来自 GET /api/ai/tasks/{task_id} 的 _brief，步骤元信息
// 是它的 trace（common/step_view.py 只补了字节数和「是否截断」，预览正文在 result 那一份
// 里，两者按步骤名对上），正文全文另打 /steps/{step}。
import { useState } from "react";
import StepValue from "./StepValue.jsx";
import Layer from "./Layer.jsx";
import {
  Badge,
  C,
  CALLBACK_META,
  KB,
  KV,
  STATUS_COLOR,
  STATUS_META,
  ago,
  stepColor,
  stepMeta,
  tokensText,
  when,
} from "./ui.jsx";

const hint = { fontSize: 11, color: C.dim, marginTop: 4, lineHeight: 1.7 };

// 一步的输出：详情里 result 有这一步的预览就用它，没有再退回 trace 上那一格 ——
// 步骤行被保留策略清掉时，trace 上只剩一个带 unavailable 的引用，得单独说清楚。
function viewOf(name, t, result) {
  const data = result[name] !== undefined ? result[name] : t?.data;
  const bytes = t?.data_bytes ??
    (data && typeof data.bytes === "number" ? data.bytes : null);
  return {
    data,
    gone: !!(data && typeof data === "object" && data.unavailable),
    data_truncated: !!t?.data_truncated,
    data_bytes: bytes,
  };
}

function StepBody({ v, step, taskId }) {
  if (v.gone) {
    return (
      <div style={{ ...hint, color: C.amber }}>
        {`这一步的正文已不在步骤表里（多半被保留策略清掉了）${v.data_bytes ? `，当初存了 ${KB(v.data_bytes)}` : ""}。要读它只能重新提交一条任务。`}
      </div>
    );
  }
  // 详情里既没有这一步的预览、trace 上也没有字节数，就是这一步压根没落步骤表：挂起在等人
  // 工确认的那一步、以及取消/失败前没跑到的那一步都是这样。这种情况要说明「没有正文」，
  // 而不是把 null 印成一格灰底的「null」—— 那一格看着像坏了。
  if (v.data == null && v.data_bytes == null) {
    return <div style={hint}>这一步没有落步骤表的正文（挂起在人工确认、或没跑到就结束的步骤都是这样）。</div>;
  }
  return <StepValue step={step} item={v} taskId={taskId} maxHeight={200} />;
}

// 一步（或并行组里的子步骤）：先一行元信息，再它的正文。并行组本身是一格容器，正文在
// 下面那几个子步骤里，所以容器那行不画正文。
function StepRow({ t, result, taskId, index, suspendStep, child = false }) {
  const v = viewOf(t.step, t, result);
  const wait = suspendStep && t.step === suspendStep;
  return (
    <div
      style={{
        border: `1px solid ${C.line}`,
        borderRadius: 6,
        padding: child ? "6px 8px" : "8px 10px",
        marginLeft: child ? 16 : 0,
        borderLeft: child ? `3px solid ${stepColor(t.status)}` : undefined,
        marginTop: child ? 6 : 0,
      }}
    >
      <div
        style={{
          display: "flex",
          gap: 8,
          alignItems: "baseline",
          flexWrap: "wrap",
          fontSize: 12,
        }}
      >
        {index != null && (
          <span style={{ color: C.mute, fontVariantNumeric: "tabular-nums" }}>
            {index}
          </span>
        )}
        <b style={{ fontFamily: "Consolas, monospace", fontSize: 12.5 }}>{t.step}</b>
        <span style={{ color: stepColor(t.status) }}>{stepMeta(t.status)}</span>
        {t.valuetype && <span style={hint}>类型 {t.valuetype}</span>}
        {t.duration_ms != null && (
          <span style={hint}>{`耗时 ${t.duration_ms} ms`}</span>
        )}
        {t.attempts != null && <span style={hint}>{`调用 ${t.attempts} 次`}</span>}
        {t.attempt != null && t.status === "retry" && (
          <span style={hint}>{`第 ${t.attempt} 次尝试`}</span>
        )}
        {v.data_bytes != null && !v.gone && (
          <span style={hint}>{`正文 ${KB(v.data_bytes)}`}</span>
        )}
        {wait && <Badge color={C.blue}>⏸ 人工确认停在这一步</Badge>}
      </div>
      {t.error && (
        <div
          style={{
            marginTop: 4,
            fontSize: 12,
            color: C.red,
            whiteSpace: "pre-wrap",
            wordBreak: "break-word",
          }}
        >
          {String(t.error)}
        </div>
      )}
      {!t.group && <div style={{ marginTop: 6 }}><StepBody v={v} step={t.step} taskId={taskId} /></div>}
      {(t.group || []).map((g) => (
        <StepRow
          key={`${t.step}/${g.step}`}
          t={g}
          result={result}
          taskId={taskId}
          suspendStep={suspendStep}
          child
        />
      ))}
      {t.group && (
        <div style={hint}>
          {`这一格是并行组容器（${t.group.length} 个分支），正文在上面各分支自己的行里。`}
        </div>
      )}
    </div>
  );
}

// 任务提交时那份入参。标签提取这类任务的入参就是整通对话（能到十万字级），默认折起来
// 只报每个字段多大，点开才把原文铺出来 —— 一屏里先看「跑的是哪份材料」，不至于被正文淹没。
function InputBlock({ input }) {
  const [open, setOpen] = useState(false);
  const entries = Object.entries(input || {});
  const sizeOf = (v) =>
    (typeof v === "string" ? v.length : JSON.stringify(v).length);
  if (!entries.length) return <div style={hint}>这条任务没有入参。</div>;
  return (
    <div>
      <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
        {entries.map(([k, v]) => (
          <span key={k} style={{ ...hint, color: C.dim }}>
            {`${k} ${sizeOf(v)} 字`}
          </span>
        ))}
        <button
          onClick={() => setOpen((o) => !o)}
          style={{
            padding: "2px 8px",
            fontSize: 11,
            border: `1px solid ${C.line}`,
            borderRadius: 5,
            background: C.panel,
            color: C.blue,
            cursor: "pointer",
          }}
        >
          {open ? "收起入参" : "展开看入参原文"}
        </button>
      </div>
      {open &&
        entries.map(([k, v]) => (
          <div key={k} style={{ marginTop: 6 }}>
            <div style={{ fontSize: 11, color: C.mute }}>{k}</div>
            <pre
              style={{
                margin: "2px 0 0",
                padding: 8,
                background: "#f6f8fa",
                color: C.text,
                border: `1px solid ${C.line}`,
                borderRadius: 6,
                fontSize: 12,
                lineHeight: 1.6,
                whiteSpace: "pre-wrap",
                wordBreak: "break-all",
                maxHeight: 260,
                overflow: "auto",
              }}
            >
              {typeof v === "string" ? v : JSON.stringify(v, null, 2)}
            </pre>
          </div>
        ))}
    </div>
  );
}

export default function TaskRunLayer({ detail, err, onClose, who }) {
  // 点开行到详情读回来之间有一小段；读失败时层不能是空的 —— 那一屏已经是他点开的位置，
  // 空着等于告诉他「这里没有东西」，而真正的原因（接口报错）写在列表那条 note 上、正被层盖着。
  if (!detail) {
    return (
      <Layer title="任务运行详情" onClose={onClose}>
        <div style={{ fontSize: 12, color: err ? C.red : C.mute, lineHeight: 1.8 }}>
          {err || "详情读取中…（这条任务还排在队列里时，第一次读也可能什么都还没写）"}
        </div>
      </Layer>
    );
  }
  const trace = detail.trace || [];
  const result = detail.result || {};
  const cb = CALLBACK_META[detail.callback_status] || detail.callback_status || "-";
  const cbLine = detail.callback_code ? `${cb} · HTTP ${detail.callback_code}` : cb;
  const tk = tokensText(detail.usage);
  // 归属：详情接口只有 tenant_id，名字由列表那一行带进来（名字整批从租户缓存取，
  // 这里不为一屏档案再打一次租户接口）。没带进来就退成把 ID 摊开，至少能拿去筛。
  const whoLine = detail.tenant_id ? who || detail.tenant_id : "后台/未登记";

  // trace 覆盖到的步骤名（含并行分支）：下面那些没被覆盖的正文要有地方说话，
  // 不能因为那次跑的 trace 没写它，就在这一屏里凭空少一块中间输出。
  const covered = new Set();
  trace.forEach((t) => {
    covered.add(t.step);
    (t.group || []).forEach((g) => covered.add(g.step));
  });
  const extra = Object.keys(result).filter(
    (k) => !k.endsWith("__truncated") && !covered.has(k),
  );

  return (
    <Layer title="任务运行详情" onClose={onClose}>
      <div style={{ display: "flex", gap: 18, flexWrap: "wrap" }}>
        <div style={{ flex: "1 1 300px" }}>
          <KV k="task_id" v={detail.task_id} mono />
          <KV k="流程" v={detail.flow_type} />
          <KV k="业务键" v={detail.biz_key || "-"} mono />
          <KV k="调用方" v={whoLine} mono={String(whoLine).startsWith("tn_")} />
          <KV
            k="状态"
            v={`${STATUS_META[detail.status] || detail.status}（第 ${detail.attempt}/${detail.max_attempts} 次执行）`}
          />
          <KV k="回调" v={cbLine} />
        </div>
        <div style={{ flex: "1 1 260px" }}>
          <KV k="创建" v={`${ago(detail.created_at)} · ${when(detail.created_at)}`} />
          <KV k="开始" v={detail.started_at ? `${ago(detail.started_at)} · ${when(detail.started_at)}` : "还没开始"} />
          <KV k="结束" v={detail.finished_at ? `${ago(detail.finished_at)} · ${when(detail.finished_at)}` : "进行中"} />
          <KV k="耗时" v={detail.elapsed_ms != null ? `${detail.elapsed_ms} ms` : "-"} />
          {/* 这一条任务真打上来的模型账（flow_tasks 上那四列）。上面租户账的每一格就是
              这些单行数字按家加出来的，所以两边能一条条对回去。 */}
          <KV k="模型用量" v={tk.empty ? tk.head : `${tk.head} · ${tk.detail}`} />
          <KV k="会话" v={detail.session_id || "-"} mono />
        </div>
      </div>

      {detail.error && (
        <div
          style={{
            marginTop: 8,
            padding: "8px 10px",
            border: `1px solid ${C.red}50`,
            borderLeft: `3px solid ${C.red}`,
            background: "#fff8f8",
            borderRadius: 6,
            fontSize: 12,
            color: C.red,
            whiteSpace: "pre-wrap",
            wordBreak: "break-word",
          }}
        >
          <b>整条任务报的错：</b>
          {String(detail.error)}
        </div>
      )}

      {err && (
        <div style={{ ...hint, color: C.amber, marginTop: 8 }}>
          {`最近一次刷新没读回来：${err}（屏上是上一轮读到的内容，自动刷新还会再试）`}
        </div>
      )}

      <div style={{ display: "flex", gap: 10, alignItems: "baseline", marginTop: 12, flexWrap: "wrap" }}>
        <Badge color={STATUS_COLOR[detail.status] || C.mute}>
          {STATUS_META[detail.status] || detail.status}
        </Badge>
        <span style={{ fontSize: 12, color: C.dim }}>
          {`trace 里 ${trace.length} 步${extra.length ? ` · 另有 ${extra.length} 步的正文没在 trace 里` : ""}${
            detail.payload_keys && detail.payload_keys.length ? ` · 步骤表存了 ${detail.payload_keys.length} 格正文` : ""
          }`}
        </span>
      </div>

      <div style={{ marginTop: 10 }}>
        <div style={{ fontSize: 13, fontWeight: 600 }}>入参</div>
        <div style={{ marginTop: 4 }}>
          <InputBlock input={detail.input} />
        </div>
      </div>

      <div style={{ marginTop: 14, fontSize: 13, fontWeight: 600 }}>
        运算过程与中间输出
      </div>
      <div style={{ ...hint, margin: "2px 0 8px" }}>
        按这条任务真实跑过的顺序排；每一步的正文是步骤表里那一行（预览 4,096 字，「看全文」另打一次接口）。
      </div>

      {!trace.length && !extra.length && (
        <div style={{ fontSize: 12, color: C.mute }}>
          这一步都还没有记录：任务可能仍在排队（还没抢到 worker），也可能那次跑之后步骤行已被保留策略清掉。
        </div>
      )}

      <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
        {trace.map((t, i) => (
          <StepRow
            key={`${t.step}-${i}`}
            t={t}
            result={result}
            taskId={detail.task_id}
            index={i + 1}
            suspendStep={detail.status === "awaiting" ? detail.suspend_step : null}
          />
        ))}
        {extra.map((name) => (
          <StepRow
            key={`extra-${name}`}
            // result 里那格是预览：result_view 被截断时才另写一个 ``名字__truncated``，
            // 这一格没进 trace，读不到 trace 上的 data_truncated，只能从那儿把它补回来，
            // 否则「前 4096 字预览 / 看全文」这条提示对 extras 就哑了。
            t={{ step: name, data_truncated: !!result[`${name}__truncated`] }}
            result={result}
            taskId={detail.task_id}
            suspendStep={null}
          />
        ))}
      </div>

      {extra.length > 0 && (
        <div style={hint}>
          上面这几步没出现在 trace 里（那次运行的 trace 没记到它，或步骤名和 trace 对不上），正文照样在步骤表里，所以仍然列出来。
        </div>
      )}
    </Layer>
  );
}
