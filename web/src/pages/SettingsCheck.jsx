import { useCallback, useEffect, useState } from "react";
import * as api from "../api.js";
import { Badge, Btn, C, MsgBar, Panel } from "../ui.jsx";

const mono = { background: "#f6f8fa", padding: "1px 5px", borderRadius: 4 };

// 「配置自检」单独一屏：这一屏不参与修改，只回答一句 —— 当前这个进程读到的到底是哪一份。
// 以前它压在九张配置表 + 租户表 + 口令框底下，排查「我明明改过了」得先滚十几屏。
export default function SettingsCheck() {
  const [health, setHealth] = useState(null);
  const [msg, setMsg] = useState(null);
  const [busy, setBusy] = useState(false);

  const reload = useCallback(async () => {
    setBusy(true);
    setMsg(null);
    try {
      const r = await api.adminHealth();
      if (r.ok) setHealth(r.data);
      else setMsg({ tone: "err", text: r.error || "读不到自检信息" });
    } catch (e) {
      setMsg({ tone: "err", text: `读不到自检信息：${e.message}` });
    } finally {
      setBusy(false);
    }
  }, []);

  useEffect(() => {
    reload();
  }, [reload]);

  const src = (health && health.settings_source) || {};
  const counts = {};
  Object.values(src).forEach((s) => {
    counts[s] = (counts[s] || 0) + 1;
  });

  return (
    <div>
      {msg && <MsgBar msg={msg} />}
      <Panel
        title="自检：当前每一项吃的是哪份配置"
        style={{ marginBottom: 12 }}
        right={<Btn onClick={reload} disabled={busy}>{busy ? "读取中…" : "刷新"}</Btn>}
      >
        {health ? (
          <div style={{ fontSize: 12, color: C.dim, lineHeight: 1.9 }}>
            <div>
              任务库：<code style={mono}>{health.db}</code>
              （密码已掩码）· 方言 {health.dialect} · DB 覆盖 {health.override_rows} 行 · 回调最大尝试{" "}
              {health.callback_max_attempts} 次
            </div>
            <div style={{ marginTop: 6, color: C.mute }}>
              {`下面这些是当前进程逐项读到的来源：共 ${Object.keys(src).length} 项，默认 ${
                counts.default || 0
              } · 环境变量 ${counts.env || 0} · DB 覆盖 ${counts.db || 0}。`}
            </div>
            <div style={{ marginTop: 6, display: "flex", flexWrap: "wrap", gap: 6 }}>
              {Object.entries(src).map(([k, s]) => (
                <Badge key={k} color={s === "db" ? C.blue : s === "env" ? C.amber : C.mute} title={k}>
                  {k}:{s}
                </Badge>
              ))}
            </div>
            <div style={{ marginTop: 6, color: C.mute }}>
              运行时：{health.runtime ? JSON.stringify(health.runtime) : "未启动（FLOW_RUNTIME=off，只走接口执行；保留窗的清理仍在这一台跑）"}
            </div>
            <div style={{ marginTop: 6 }}>
              <span style={{ color: C.mute }}>区域约束这一帧核上了没有：</span>
              {(() => {
                const ra = health.region_attribution || {};
                if (ra.error) return <span style={{ color: C.amber }}>{ra.error}</span>;
                if (!ra.bound_rules) {
                  return <span style={mono}>窗口内没有带区域绑定的识别结果（最近 {ra.window || 0} 条）</span>;
                }
                return (
                  <>
                    <span style={mono}>
                      {`最近 ${ra.rows_read} 条里 ${ra.bound_rules} 条绑定：核上 ${ra.inside}、` +
                        `在块外 ${ra.outside}、判不了 ${ra.unknown}（${ra.unknown_pct}%，线 ${ra.threshold_pct}%）`}
                    </span>
                    {ra.warn && (
                      <Badge color={C.red} title="unknown 不压命中是既定口径，但攒成一片就等于这段时间约束没生效">
                        这段时间区域约束大多没核上
                      </Badge>
                    )}
                    {!ra.meaningful && !ra.warn && (
                      <span style={{ color: C.dim }}>（样本少于 10 条，比例先别当结论）</span>
                    )}
                  </>
                );
              })()}
            </div>
            <div style={{ marginTop: 6 }}>
              <span style={{ color: C.mute }}>回调到底投出去了没有：</span>
              {(() => {
                const cb = health.callback_delivery || {};
                if (cb.error) return <span style={{ color: C.amber }}>{cb.error}</span>;
                if (!cb.settled && !cb.in_flight) {
                  return <span style={mono}>窗口内没有带回调地址的任务（最近 {cb.window || 0} 条）</span>;
                }
                return (
                  <>
                    <span style={mono}>
                      {`最近 ${cb.rows_read} 条里落定 ${cb.settled} 条：投达 ${cb.delivered}、` +
                        `投不出去 ${cb.failed}（${cb.failed_pct}%，线 ${cb.threshold_pct}%）` +
                        (cb.in_flight ? `；另有 ${cb.in_flight} 条还在排队或在投` : "")}
                    </span>
                    {cb.warn && (
                      <Badge color={C.red} title="单条失败是正常业务，攒成一片就是对方一条没收到">
                        这段时间回调大多没投出去
                      </Badge>
                    )}
                    {!cb.meaningful && !cb.warn && (
                      <span style={{ color: C.dim }}>（落定的少于 10 条，比例先别当结论）</span>
                    )}
                  </>
                );
              })()}
            </div>
          </div>
        ) : (
          <div style={{ fontSize: 12, color: C.mute }}>
            {busy ? "读取中…" : "没读到 —— 点右上角「刷新」，或看上面那行报错。"}
          </div>
        )}
      </Panel>
      <div style={{ fontSize: 12, color: C.mute, lineHeight: 1.8 }}>
        这些值是<b>当前进程</b>现读的：写进库但标着「需重启」的那几项，在这儿看到的还是启动时那一套。
        要改它们去「配置项」那一屏，改完按提示重启服务，再回这一屏核对来源有没有变成 DB 覆盖。
      </div>
    </div>
  );
}
