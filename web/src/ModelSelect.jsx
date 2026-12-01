// 模型档位那一格：从清单里选，也能自己填一个名字。
//
// 两处调用点共用这一个件 —— 编排台节点面板的 23 个模型框、设置中心那 4 个模型项。
// 以前它们是自由文本框：打错一个字符要等跑一次任务才由网关回「模型不存在」，而报错点
// 离改动点隔着三四个流程。清单把候选摆在眼前，但**不变成闸门**：档位里存的仍是名字
// 字符串，所以「自己填一个名字」那一格永远在，清单读不出来时这一格退回今天的文本框。
//
// 候选判据（当前值不在清单里怎么显示、停用行标不标）收在 modelOptions.js，node 能直接断言。
import { useEffect, useState } from "react";
import * as api from "./api.js";
import { CUSTOM, modelHint, modelOptions } from "./modelOptions.js";
import { C, inputStyle } from "./ui.jsx";

// 整份清单进模块缓存：编排台一屏摊着 15 个模型框，各拉一次就是 15 个请求。
// TTL 和后端那层（5 秒）同一节奏；同一刻的并发由 inflight 收成一次。
// 两份清单分开缓存：超管吃平台整本台账，租户那一屏吃「只回登记过的」那一份（同一个口
// 打过去会是 403），谁刷新都不会把另一份盖掉。
const TTL = 5000;
const CACHE = {
  admin: { at: 0, choices: null, err: "", inflight: null, load: () => api.modelChoices() },
  self: { at: 0, choices: null, err: "", inflight: null, load: () => api.adminSelfModelChoices() },
};

function fetchChoices(source) {
  const c = CACHE[source] || CACHE.admin;
  if (c.inflight) return c.inflight;
  c.inflight = c
    .load()
    .then((r) => {
      if (r.ok) {
        c.choices = r.data.items || [];
        c.err = "";
      } else {
        c.err = r.error || "清单读取失败";
      }
    })
    .catch((e) => {
      // 404 是「后端还没重启」这一种确定情形，说清楚比甩一句英文状态码有用
      c.err = e?.response?.status === 404
        ? "服务还没有这个接口（后端改动要重启才生效）"
        : e?.message || "清单读取失败";
    })
    .finally(() => {
      c.at = Date.now();
      c.inflight = null;
    });
  return c.inflight;
}

/** 清单那一屏写完之后调一次：下一次打开档位框就是新清单，不用等 TTL 走完。 */
export function invalidateModelChoices() {
  for (const c of Object.values(CACHE)) c.at = 0;
}

export function useModelChoices(source = "admin") {
  const c = CACHE[source] || CACHE.admin;
  const [, bump] = useState(0);
  useEffect(() => {
    if (c.at && Date.now() - c.at < TTL) return undefined;
    let alive = true;
    fetchChoices(source).then(() => alive && bump((n) => n + 1));
    return () => {
      alive = false;
    };
  }, []);
  return { choices: c.choices, err: c.err };
}

const link = {
  border: 0,
  background: "transparent",
  padding: 0,
  fontSize: 11,
  color: C.blue,
  cursor: "pointer",
  textDecoration: "underline",
};

/**
 * @param value       这一格现在的值（空 = 跟随回落链）
 * @param onChange    写回字符串；选「留空」给的是 ""
 * @param emptyLabel  留空那一格的说法：两处调用点的回落链不一样，由调用方给
 * @param source      清单从哪来："admin" 是平台整本台账，"self" 是租户那一屏只给登记过的
 * @param unknownHint 清单外的名字怎么说：租户看不到「大模型」那一屏，得换一句他能办的
 * @param style       控件本身的样式（宽度、字号）；外层跟着它的宽度走
 */
export default function ModelSelect({ value, onChange, emptyLabel, source = "admin", unknownHint, style }) {
  const { choices, err } = useModelChoices(source);
  const [custom, setCustom] = useState(false);
  const v = value === undefined || value === null ? "" : String(value);
  const ctl = { ...inputStyle, fontFamily: "Consolas, 'Courier New', monospace", ...style };
  const width = style?.width ?? "100%";
  const hint = modelHint(choices, v, unknownHint);

  const textInput = (
    <input
      type="text"
      value={v}
      spellCheck={false}
      placeholder={emptyLabel || "留空（跟随默认）"}
      onChange={(e) => onChange(e.target.value)}
      style={{ ...ctl, width: "100%", boxSizing: "border-box" }}
    />
  );

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 2, width, boxSizing: "border-box" }}>
      {choices === null || custom ? (
        textInput
      ) : (
        <select
          value={v}
          onChange={(e) => {
            if (e.target.value === CUSTOM) {
              setCustom(true); // 名字留着：人多半是想在现值上改两个字符
              return;
            }
            onChange(e.target.value);
          }}
          style={{ ...ctl, width: "100%", boxSizing: "border-box" }}
        >
          {modelOptions(choices, v, emptyLabel).map((o) => (
            <option key={o.kind + o.value} value={o.value}>
              {o.label}
            </option>
          ))}
        </select>
      )}

      {(hint || err || custom) && (
        <div
          style={{
            fontSize: 11,
            lineHeight: 1.6,
            color: err && !choices ? C.amber : C.mute,
            display: "flex",
            gap: 6,
            alignItems: "baseline",
            flexWrap: "wrap",
          }}
        >
          {custom ? (
            <>
              <span>手填的名字不校验存在性，跑一次任务才知道网关认不认。</span>
              <button type="button" style={link} onClick={() => setCustom(false)}>
                从清单里选
              </button>
            </>
          ) : err && !choices ? (
            <span>{`清单没读到：${err}。这一格仍可手填。`}</span>
          ) : (
            <span>{hint}</span>
          )}
        </div>
      )}
    </div>
  );
}