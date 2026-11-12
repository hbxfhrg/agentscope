// ASR 验证台：上传一段录音 → 选厂商跑转写 → 看角色分离和热词替换这两步各做成了什么。
//
// 这一屏是给「流程能不能跑」准备的，不是给「厂商准不准」准备的：左边给料、中间选路、
// 右边三段输出，跑完还能点开运算过程看每一步的正文。厂商的真实效果要拿真录音去听，
// 但在此之前，四步链的输入闸门、留步骤形状和回调字段得先在浏览器里点得动。
//
// 三处刻意和别处不一样，都是被现实逼的：
//
// * 默认选「替身转写」。真打厂商是花钱的，和 AI 值守模拟页同一把尺子：默认不花钱，
//   明确勾了才打。选中的是阿里那两家时，顶上会写明这次要真打。
// * 厂商那一排芯片读 /api/flow/asr/providers，前端一个厂商名都不写死 —— 「缺凭证」
//   和「默认档」是环境当下的事实，写死就会出现「配好了但页面上还挂着缺凭证」。
// * Paraformer（任务式）在选「本地上传件」时是灰的：厂商要自己下载这段录音，而我们
//   的 uploads 目录不对外网开放。这条限制由后端 providers_view 的 inline 列现算，
//   不是前端猜的 —— 灰掉的理由和后端拒绝时的文案说的是同一件事。
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import * as api from "../api.js";
import TaskRunLayer from "../TaskRunLayer.jsx";
import { Badge, Btn, C, KB, KV, Panel, STATUS_META, inputStyle } from "../ui.jsx";

const sub = { fontSize: 11, color: C.mute };
const hint = { fontSize: 11, color: C.dim, lineHeight: 1.7 };

const TERMINAL = ["succeeded", "failed", "canceled"];

function Choice({ label, on, tone, onClick, title, disabled, why }) {
  return (
    <span
      title={title || why || ""}
      onClick={disabled ? undefined : onClick}
      style={{
        cursor: disabled ? "not-allowed" : "pointer",
        padding: "3px 9px",
        borderRadius: 12,
        fontSize: 12,
        marginRight: 6,
        marginBottom: 4,
        display: "inline-block",
        border: `1px solid ${on ? tone : C.line}`,
        background: on ? `${tone}1a` : disabled ? "#f7f7f8" : "#fff",
        color: disabled ? C.dim : on ? tone : C.mute,
        opacity: disabled ? 0.7 : 1,
      }}
    >
      {label}
      {disabled && why ? ` · ${why}` : ""}
    </span>
  );
}

// ---------------------------------------------------------------------------
// ① 给一段录音
// ---------------------------------------------------------------------------
function AudioPane({ mode, setMode, file, setFile, uploaded, uploading, onUpload, url, setUrl }) {
  return (
    <Panel title="① 给一段录音">
      <div style={{ marginBottom: 8 }}>
        <Choice
          label="本地上传件"
          on={mode === "upload"}
          tone={C.blue}
          onClick={() => setMode("upload")}
        />
        <Choice
          label="公网 URL"
          on={mode === "url"}
          tone={C.blue}
          onClick={() => setMode("url")}
          title="厂商自己下载得到的一段地址：任务式厂商（Paraformer）只认这一种"
        />
      </div>

      {mode === "upload" ? (
        <>
          <input
            type="file"
            accept="audio/*,video/*,.wav,.mp3,.m4a,.aac,.flac,.ogg,.amr"
            onChange={(e) => setFile(e.target.files && e.target.files[0])}
            style={{ ...inputStyle, width: "100%", marginBottom: 8 }}
          />
          <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
            <Btn tone="primary" onClick={onUpload} disabled={!file || uploading}>
              {uploading ? "上传中…" : "传到服务器"}
            </Btn>
            <span style={sub}>最大 50 MB 是上传接口那条线；内联那一路厂商另有「内联录音上限」一道闸。</span>
          </div>
          {uploaded && (
            <div style={{ marginTop: 10 }}>
              <KV k="文件名" v={uploaded.filename} />
              <KV k="大小" v={KB(uploaded.size)} />
              <KV k="file_id" v={uploaded.file_id} mono />
              <div style={{ ...hint, marginTop: 2 }}>
                落盘在 app/uploads/，流程按这个 id 找到它 —— 服务重启前清过这个目录就得重传。
              </div>
            </div>
          )}
        </>
      ) : (
        <>
          <input
            value={url}
            onChange={(e) => setUrl(e.target.value)}
            placeholder="https://…/recording.wav"
            style={{ ...inputStyle, width: "100%" }}
          />
          <div style={{ ...hint, marginTop: 6 }}>
            要厂商那边下载得到的地址。不以 http(s):// 开头的这一屏就拦下（流程里
            receive_audio 也按同一条判）；格式对但厂商下不到，会等厂商回
            FILE_DOWNLOAD_FAILED —— 那一步写成「拿不到这段录音」。
          </div>
        </>
      )}
    </Panel>
  );
}

// ---------------------------------------------------------------------------
// ② 选厂商 + 两步后处理的开关
// ---------------------------------------------------------------------------
function VendorPane({ providers, provider, setProvider, mode, speakerCount, setSpeakerCount,
  rows, setRows }) {
  const spec = useMemo(
    () => (providers || []).find((p) => p.key === provider) || null,
    [providers, provider],
  );

  // 能不能选，全按后端那一列现算：inline / available / supports_diarization
  const gate = useCallback((p) => {
    if (p.key === "stand_in") return "";
    if (!p.available) return p.credential === "TENCENT_SECRET_ID" ? "缺凭证" : "缺 DASHSCOPE_API_KEY";
    if (!p.inline && mode === "upload") return "只收公网 URL";
    return "";
  }, [mode]);

  return (
    <Panel title="② 选厂商，配两步后处理">
      <div style={{ marginBottom: 4 }}>
        {(providers || []).map((p) => {
          const why = gate(p);
          return (
            <Choice
              key={p.key}
              label={p.label}
              on={provider === p.key}
              tone={p.key === "stand_in" ? C.dim : C.amber}
              disabled={!!why}
              why={why}
              title={`${p.note}${p.default ? "（设置项 ASR_PROVIDER 的默认档）" : ""}`}
              onClick={() => setProvider(p.key)}
            />
          );
        })}
        {!providers && <span style={sub}>厂商清单加载中…</span>}
      </div>

      {spec && (
        <div style={{ ...hint, margin: "6px 0 10px" }}>
          {spec.key === "stand_in"
            ? "替身：不打厂商、不花钱，给一段带说话人标记的假转写，把四步链和字段形状跑通。"
            : `这一家会真打厂商（按录音时长计费）。回参${
                spec.supports_diarization ? "带每句的说话人 → 角色分离是真做的"
                  : "只有全文、没有说话人 → 角色分离会留步骤，并写明为什么分不出来"}`}
            {spec.inline ? "；录音字节直接进请求体，厂商不需要下载它。" : "；只收厂商自己下载得到的 URL。"}
        </div>
      )}

      {provider !== "stand_in" && (
        <div style={{ margin: "8px 0" }}>
          <Badge color={C.amber}>{`这次会真打厂商 ${provider} · 按录音时长计费`}</Badge>
        </div>
      )}

      <div style={{ marginTop: 10 }}>
        <label style={{ fontSize: 12 }}>
          {"期望说话人数（留空 = 让厂商自己判）"}
          <input
            type="number"
            min="1"
            max="10"
            value={speakerCount}
            onChange={(e) => setSpeakerCount(e.target.value)}
            style={{ ...inputStyle, width: 72, marginLeft: 8 }}
          />
        </label>
        <div style={{ ...hint, marginTop: 4 }}>
          只是给厂商一个提示。分出来的人数和这个数不一样时，结果里会多一行「你说 N 人，厂商分出 M 人」
          —— 那是个要给人看见的事实，不当错误处理。
        </div>
      </div>

      <div style={{ marginTop: 12 }}>
        <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
          <b style={{ fontSize: 12 }}>热词替换表</b>
          <Btn onClick={() => setRows([...rows, { wrong: "", right: "" }])}>加一行</Btn>
        </div>
        <div style={{ ...hint, margin: "4px 0 6px" }}>
          把转写错的那几个字换成对的字。两条热词有包含关系时按字数长的先换，
          而且替换过的地方不会再被短的那条改第二遍。
        </div>
        {rows.length === 0 && <div style={sub}>没填 = 这一格原样往下传，但仍是「跑过」而不是「没跑」。</div>}
        {rows.map((r, i) => (
          <div key={i} style={{ display: "flex", gap: 6, alignItems: "center", marginBottom: 6 }}>
            <input
              value={r.wrong}
              onChange={(e) => setRows(rows.map((x, j) => (i === j ? { ...x, wrong: e.target.value } : x)))}
              placeholder="转错的"
              style={{ ...inputStyle, flex: 1, minWidth: 0 }}
            />
            <span style={sub}>→</span>
            <input
              value={r.right}
              onChange={(e) => setRows(rows.map((x, j) => (i === j ? { ...x, right: e.target.value } : x)))}
              placeholder="要换成"
              style={{ ...inputStyle, flex: 1, minWidth: 0 }}
            />
            <Btn onClick={() => setRows(rows.filter((_, j) => j !== i))}>删</Btn>
          </div>
        ))}
      </div>
    </Panel>
  );
}

// ---------------------------------------------------------------------------
// ③ 三段输出
// ---------------------------------------------------------------------------
function Section({ title, badge, children }) {
  return (
    <div style={{ marginBottom: 12 }}>
      <div style={{ display: "flex", alignItems: "center", gap: 8, marginBottom: 4 }}>
        <b style={{ fontSize: 13 }}>{title}</b>
        {badge}
      </div>
      {children}
    </div>
  );
}

function StandInNote({ env }) {
  if (!env?.stand_in) return null;
  return (
    <div style={{ ...hint, color: C.blue }}>
      这一屏的结果来自替身，不是厂商：转写正文是仓库里那段假对话。
    </div>
  );
}

function ResultPane({ run, err, onOpenRun }) {
  if (err && !run) {
    return (
      <Panel title="③ 跑成什么样">
        <div style={{ fontSize: 12, color: C.red, whiteSpace: "pre-wrap" }}>{err}</div>
      </Panel>
    );
  }
  if (!run) {
    return (
      <Panel title="③ 跑成什么样">
        <div style={sub}>还没跑。上面给料、选厂商，然后点「跑一次」。</div>
      </Panel>
    );
  }
  const { task_id, status, env, secs, waiting, error } = run;
  return (
    <Panel
      title="③ 跑成什么样"
      right={task_id
        ? <Btn onClick={onOpenRun} disabled={!!waiting}>看运算过程</Btn>
        : null}
    >
      <KV k="task_id" v={task_id || "-"} mono />
      <KV k="状态" v={`${STATUS_META[status] || status || "-"}${
        waiting ? `（已等 ${secs} 秒）` : ""}`} />
      {error && (
        <div style={{ fontSize: 12, color: C.red, margin: "4px 0", whiteSpace: "pre-wrap" }}>
          {error}
        </div>
      )}
      {!env && !waiting && (
        <div style={sub}>这条没跑到有结果的那一步，三段正文都不存在 —— 点「看运算过程」看它停在哪一步。</div>
      )}
      {env && (
        <>
          <Section
            title="转写"
            badge={<Badge color={env.stand_in ? C.blue : C.green}>{`${env.provider} · ${env.model}`}</Badge>}
          >
            <StandInNote env={env} />
            <KV k="时长" v={env.duration_ms != null ? `${env.duration_ms} ms` : "（厂商没回）"} />
            <KV k="段落" v={`${(env.segments || []).length} 段 · ${env.text?.length || 0} 字`} />
            <div
              style={{
                marginTop: 6, padding: 8, background: "#fafafa", border: `1px solid ${C.line}`,
                borderRadius: 6, fontSize: 12, lineHeight: 1.8, maxHeight: 180, overflow: "auto",
                whiteSpace: "pre-wrap",
              }}
            >
              {env.text || "（厂商回了空正文）"}
            </div>
            {(env.segments || []).length > 1 && (
              <details style={{ marginTop: 6 }}>
                <summary style={{ ...sub, cursor: "pointer" }}>逐段（起止 · 说话人 · 正文）</summary>
                <div style={{ marginTop: 4, fontSize: 11, lineHeight: 1.8 }}>
                  {env.segments.map((s, i) => (
                    <div key={i} style={{ display: "flex", gap: 8 }}>
                      <span style={{ ...sub, width: 96, flexShrink: 0 }}>
                        {`${s.begin_ms ?? "-"}~${s.end_ms ?? "-"}`}
                      </span>
                      <span style={{ ...sub, width: 44, flexShrink: 0 }}>
                        {`说话人 ${s.speaker_id ?? "?"}`}
                      </span>
                      <span style={{ flex: 1 }}>{s.text}</span>
                    </div>
                  ))}
                </div>
              </details>
            )}
          </Section>

          <Section
            title="角色分离"
            badge={env.diarization?.implemented
              ? <Badge color={C.green}>{`${env.diarization.speaker_count} 人`}</Badge>
              : <Badge color={C.amber}>留步骤</Badge>}
          >
            {env.diarization?.implemented ? (
              <>
                {env.diarization.count_mismatch && (
                  <div style={{ ...hint, color: C.amber }}>{env.diarization.count_mismatch}</div>
                )}
                {env.diarization.speakers.map((s) => (
                  <div key={s.speaker_id} style={{ marginBottom: 6 }}>
                    <KV
                      k={`说话人 ${s.speaker_id}`}
                      v={`${s.sentences.length} 句 · ${s.chars} 字 · ${s.duration_ms || 0} ms`}
                    />
                    <div style={{ fontSize: 12, lineHeight: 1.7, paddingLeft: 4 }}>{s.text}</div>
                  </div>
                ))}
              </>
            ) : (
              <div style={{ ...hint, color: C.amber }}>
                {`这一步跑过了，但没做成：${env.diarization?.reason || "没拿到说话人标记"}。` +
                  "段落照样往下传，回调里这一格也在 —— 只是 speakers 是空的。"}
              </div>
            )}
          </Section>

          <Section
            title="热词替换"
            badge={env.hot_words?.hits
              ? <Badge color={C.green}>{`${env.hot_words.hits} 处`}</Badge>
              : <Badge color={C.dim}>没改动</Badge>}
          >
            {env.hot_words && env.hot_words.rules.length > 0 ? (
              <table style={{ width: "100%", fontSize: 12, borderCollapse: "collapse" }}>
                <tbody>
                  {env.hot_words.rules.map((r) => (
                    <tr key={r.wrong} style={{ borderTop: `1px solid ${C.line}` }}>
                      <td style={{ padding: "3px 6px", color: C.red }}>{r.wrong}</td>
                      <td style={{ padding: "3px 6px" }}>→</td>
                      <td style={{ padding: "3px 6px", color: C.green }}>{r.right}</td>
                      <td style={{ padding: "3px 6px", ...sub, textAlign: "right" }}>
                        {`命中 ${r.hits}`}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            ) : (
              <div style={sub}>没配热词表。</div>
            )}
            {env.hot_words?.changed && (
              <div style={{ ...hint, marginTop: 6 }}>
                {`改了 ${env.hot_words.changed_segments} 段。`}
                <div>{`改前：${env.hot_words.before_snippet}`}</div>
                <div>{`改后：${env.hot_words.after_snippet}`}</div>
              </div>
            )}
          </Section>
        </>
      )}
    </Panel>
  );
}

// ---------------------------------------------------------------------------
export default function AsrWorkbench() {
  const [providers, setProviders] = useState(null);
  const [mode, setMode] = useState("upload");
  const [file, setFile] = useState(null);
  const [uploaded, setUploaded] = useState(null);
  const [uploading, setUploading] = useState(false);
  const [url, setUrl] = useState("");
  const [provider, setProvider] = useState("stand_in");
  const [speakerCount, setSpeakerCount] = useState("");
  const [rows, setRows] = useState([{ wrong: "", right: "" }]);
  const [busy, setBusy] = useState(false);
  const [run, setRun] = useState(null);
  const [err, setErr] = useState("");
  const [detail, setDetail] = useState(null);
  const secsRef = useRef(null);

  useEffect(() => {
    (async () => {
      try {
        const r = await api.asrProviders();
        if (r.ok) setProviders(r.data || []);
        else setErr(`厂商清单没读回来：${r.error || "后端拒了这个请求"}`);
      } catch (e) {
        // 404 是有信息量的：这个接口和新流程同一次重启才进来，页面该说「服务还没重启」
        // 而不是把芯片那一排留成空白让人以为没有厂商可选。
        const code = e?.response?.status;
        setErr(code
          ? `厂商清单读不回来（HTTP ${code}）—— 服务是不是还没重启到 ASR 那份代码？`
          : `连不上后端：${e.message}`);
      }
    })();
    return () => clearInterval(secsRef.current);
  }, []);

  const upload = useCallback(async () => {
    if (!file) return;
    setUploading(true);
    setErr("");
    try {
      const d = await api.uploadFile(file);
      setUploaded(d);
    } catch (e) {
      setErr(`上传失败：${e?.response?.data?.detail || e?.response?.data?.error || e.message}`);
    } finally {
      setUploading(false);
    }
  }, [file]);

  const submit = useCallback(async () => {
    setErr("");
    if (mode === "upload" && !uploaded) { setErr("先选文件并传到服务器 —— 流程按 file_id 找它。"); return; }
    if (mode === "url" && !url.trim()) { setErr("还没填录音地址。"); return; }
    if (mode === "url" && !/^https?:\/\//.test(url.trim())) {
      setErr("地址要以 http(s):// 开头。填本地路径没有意义：那是我们这侧的磁盘，厂商看不见。");
      return;
    }
    const hot = rows.filter((r) => r.wrong.trim() && r.right.trim())
      .map((r) => ({ wrong: r.wrong.trim(), right: r.right.trim() }));
    if (rows.some((r) => !!r.wrong.trim() !== !!r.right.trim())) {
      setErr("热词表里有半条：两个格都要填，才知道要把什么换成什么。");
      return;
    }

    const input = {
      provider,
      ...(mode === "upload" ? { file_id: uploaded.file_id } : { audio_url: url.trim() }),
      ...(hot.length ? { hot_words: hot } : {}),
    };
    if (speakerCount) input.speaker_count = Number(speakerCount);

    setBusy(true);
    setDetail(null);
    setRun({ task_id: "", status: "queued", env: null, secs: 0, waiting: true });
    let secs = 0;
    secsRef.current = setInterval(() => {
      secs += 1;
      setRun((r) => (r ? { ...r, secs } : r));
    }, 1000);
    try {
      const r = await api.postRaw("POST", "/api/ai/tasks", {
        type: "asr_transcribe", input, max_attempts: 1, wait_secs: 0,
      });
      if (!r.ok) {
        const b = r.data || {};
        setErr(b.error || b.detail?.toString?.() || `HTTP ${r.httpStatus}`);
        setRun(null);
        return;
      }
      let d = r.data.data;
      setRun((x) => ({ ...x, task_id: d.task_id, status: d.status }));
      // 任务式厂商要等厂商排队（默认总等待 300 秒），所以这里等满 6 分钟再放弃跟随
      for (let i = 0; i < 360 && !TERMINAL.includes(d.status); i += 1) {
        await new Promise((res) => setTimeout(res, 1000));
        const again = await api.postRaw("GET", `/api/ai/tasks/${d.task_id}`, null, { timeoutMs: 8000 });
        if (!again.ok) break;
        d = again.data.data;
        setRun((x) => ({ ...x, status: d.status }));
      }
      const res = await api.taskResult(d.task_id);
      // 失败的任务回的是一个空对象 —— 它不是「转写正文为空」，而是「根本没有正文」。
      // 把 {} 当成结果渲染，就会出现「undefined · undefined」「0 段」这种看着像跑完的假面。
      const raw = res.ok ? res.data.result : null;
      const env = raw && Object.keys(raw).length ? raw : null;
      setRun({
        task_id: d.task_id, status: d.status, secs, env,
        error: d.status === "succeeded" ? "" : (d.error || res.error || ""),
      });
    } finally {
      clearInterval(secsRef.current);
      setRun((x) => (x ? { ...x, waiting: false } : x));
      setBusy(false);
    }
  }, [mode, uploaded, url, provider, speakerCount, rows]);

  const openRun = useCallback(async () => {
    if (!run?.task_id) return;
    const r = await api.taskDetail(run.task_id);
    if (r.ok) setDetail(r.data);
    else setErr(`任务详情没读回来：${r.error || ""}`);
  }, [run]);

  return (
    <div style={{ height: "100%", display: "flex", flexDirection: "column", background: C.bg }}>
      <div
        style={{
          flexShrink: 0, display: "flex", gap: 10, alignItems: "center", flexWrap: "wrap",
          padding: "8px 12px", background: "#fff", borderBottom: `1px solid ${C.line}`, fontSize: 12,
        }}
      >
        <b style={{ fontSize: 13 }}>ASR 验证台</b>
        <span style={sub}>上传录音（或给公网地址）→ 选厂商跑转写 → 角色分离与热词替换各做成什么样</span>
        <span style={{ ...sub, marginLeft: "auto" }}>
          {`四步链 receive_audio → transcribe → diarize → replace_hotwords · 结果按回调契约发那 9 个字段`}
        </span>
      </div>

      <div style={{ flex: 1, minHeight: 0, display: "flex", gap: 10, padding: 10, overflow: "auto" }}>
        <div style={{ flex: "1 1 30%", minWidth: 300, display: "flex", flexDirection: "column", gap: 10 }}>
          <AudioPane
            mode={mode} setMode={setMode} file={file} setFile={setFile}
            uploaded={uploaded} uploading={uploading} onUpload={upload}
            url={url} setUrl={setUrl}
          />
          <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
            <Btn tone="primary" onClick={submit} disabled={busy}>
              {busy ? "跑着…" : "跑一次"}
            </Btn>
            <span style={sub}>
              {provider === "stand_in" ? "这一次不打厂商、不花钱" : "这一次会真打厂商"}
            </span>
          </div>
          {err && <div style={{ fontSize: 12, color: C.red, whiteSpace: "pre-wrap" }}>{err}</div>}
        </div>

        <div style={{ flex: "1 1 32%", minWidth: 320 }}>
          <VendorPane
            providers={providers} provider={provider} setProvider={setProvider} mode={mode}
            speakerCount={speakerCount} setSpeakerCount={setSpeakerCount}
            rows={rows} setRows={setRows}
          />
        </div>

        <div style={{ flex: "1 1 34%", minWidth: 320 }}>
          <ResultPane run={run} err={err} onOpenRun={openRun} />
        </div>
      </div>

      {detail && (
        <TaskRunLayer detail={detail} err="" onClose={() => setDetail(null)} />
      )}
    </div>
  );
}
