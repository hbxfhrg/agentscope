// 一步的正文：预览 + 「看全文」开一整屏 + 那一屏里可复制。
//
// 从运行台（App.jsx 的「流程详细」/「最终结果」）抽出来，是因为运维中心的任务弹层要读
// 的是同一批步骤行（同一张 flow_task_steps、同一个 /steps/{step} 全文接口）：抄一份的话
// 「前 4096 字预览」这种口径、以及「全文那屏要能滚一万六千字还能复制」这件事，就会在两处
// 各自漂移。两处共用同一个壳（Layer.jsx）：宽 1180px / 高 92vh、只有显式关闭，点空白不关。
//
// 浅底页面上的一枚小 chip。预览行上的「看全文」和全文那一屏里的「复制全文」共用同一份，
// 免得两处各写一遍、改配色时漏一处（漏掉的那处之前干脆写成了没声明的名字，一点就白屏）。
import { useEffect, useState } from "react";
import * as api from "./api.js";
import Layer from "./Layer.jsx";
import { KB } from "./ui.jsx";

const chipBtn = {
  padding: "2px 8px",
  fontSize: 11,
  border: "1px solid #d0d7de",
  borderRadius: 5,
  background: "#fff",
  color: "#0969da",
  cursor: "pointer",
};

// 接口给的是「前 4096 字预览」（超了才截断，见 common/step_view.py），全文一直躺在步骤表
// 里，只是这一屏从来没说「你看到的是截断的」，也没给取全文的入口 —— 于是满屏 \"ok\": true
// 那种转义 JSON 看着就像坏了。字符串正文不再被 JSON.stringify 再包一层、标明这是预览并写
// 出全文多大；「看全文」不在这一格里撑开（那一列只有 320px，撑开了也还是读不完），而是开
// 一整屏，读得下、也复制得走。
export default function StepValue({ step, item, taskId, maxHeight = 260 }) {
  const [full, setFull] = useState(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");
  const [copied, setCopied] = useState("");
  // 取回来的到底是文字还是结构：预览那一格被截断后一定是字符串，认不得类型，
  // 只能说这一屏实际拿到的东西。
  const [plain, setPlain] = useState(false);
  // 换了步骤或换了任务，上一格取来的全文就作废：这一列是按行复用的，不清会串台。
  useEffect(() => {
    setFull(null);
    setErr("");
    setCopied("");
  }, [step, taskId]);

  const asText = (v) => (typeof v === "string" ? v : JSON.stringify(v, null, 2));
  const truncated = !!item?.data_truncated;
  const load = async () => {
    if (!taskId) {
      setErr("接口没回 task_id，取不了全文（刷新这一屏或去「任务运维中心」按任务看）");
      return;
    }
    setBusy(true);
    setErr("");
    const r = await api
      .taskStepFull(taskId, step)
      .catch((e) => ({ ok: false, error: e.message }));
    setBusy(false);
    if (!r.ok) {
      setErr("取全文失败：" + (r.error || "未知错误"));
      return;
    }
    setCopied("");
    setPlain(typeof r.data?.data === "string");
    setFull(asText(r.data?.data));
  };
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(full);
    } catch {
      const ta = document.createElement("textarea");
      ta.value = full;
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      ta.remove();
    }
    setCopied(`已复制 ${full.length} 字`);
  };

  return (
    <div>
      {truncated && (
        <div
          style={{
            display: "flex",
            gap: 8,
            alignItems: "center",
            flexWrap: "wrap",
            fontSize: 11,
            color: "#57606a",
            marginBottom: 4,
          }}
        >
          <span>
            {`前 4096 字预览${item?.data_bytes != null ? ` · 全文 ${KB(item.data_bytes)}` : ""}`}
          </span>
          <button
            onClick={load}
            disabled={busy}
            style={{ ...chipBtn, cursor: busy ? "wait" : "pointer" }}
          >
            {busy ? "取全文中…" : "看全文"}
          </button>
          {err && <span style={{ color: "#cf222e" }}>{err}</span>}
        </div>
      )}
      <pre
        style={{
          background: "#f6f8fa",
          padding: 8,
          borderRadius: 6,
          fontSize: 12,
          whiteSpace: "pre-wrap",
          wordBreak: "break-all",
          margin: 0,
          maxHeight,
          overflow: "auto",
        }}
      >
        {asText(item?.data)}
      </pre>
      {full !== null && (
        <Layer
          title={`步骤全文 · ${step}`}
          msg={
            item?.data_bytes != null
              ? `${full.length} 字 / ${KB(item.data_bytes)}，取的是步骤表里这一行的原文`
              : `${full.length} 字，取的是步骤表里这一行的原文`
          }
          onClose={() => setFull(null)}
        >
          <div
            style={{
              display: "flex",
              gap: 8,
              alignItems: "center",
              marginBottom: 8,
              // 一万六千字要滚很久，复制这条得一直够得着；层壳是白底，跟着粘一层白底
              position: "sticky",
              top: -10,
              background: "#fff",
              paddingTop: 2,
              zIndex: 1,
            }}
          >
            <button onClick={copy} style={chipBtn}>
              复制全文
            </button>
            {copied && <span style={{ fontSize: 11, color: "#1a7f37" }}>{copied}</span>}
            <span style={{ fontSize: 11, color: "#57606a" }}>
              {plain
                ? "这一步的正文就是一段文字，没做别的处理"
                : "这一步是结构化结果，按 JSON 缩进展开（步骤表里存的是压缩的一行）"}
            </span>
          </div>
          <pre
            style={{
              background: "#f6f8fa",
              color: "#1f2328",
              padding: 12,
              borderRadius: 8,
              border: "1px solid #d0d7de",
              fontSize: 12.5,
              lineHeight: 1.65,
              whiteSpace: "pre-wrap",
              wordBreak: "break-word",
              margin: 0,
            }}
          >
            {full}
          </pre>
        </Layer>
      )}
    </div>
  );
}
