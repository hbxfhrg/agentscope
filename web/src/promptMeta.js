import { useCallback, useEffect, useState } from "react";
import * as api from "./api.js";

// 一条流程的「段落清单」是提示词这一层所有视图的共同底账：总览层按它列每一步，
// 节点面板按它渲染每一段，模板编辑器按它说哪些槽位脱钩了。以前这份账只有
// PromptPanel 内部一份，总览层要用就得再拉一次、还得同步两份「谁改过」的状态 ——
// 那种「一处刷新了另一处还挂着旧值」正是这一层一直在消的东西，所以收在这里。
//
// 清单里带的是**生效**正文（默认正文只在单独取一段时回传，整份能省几十万字），
// 外加接口现算的三样：档位回落链、换档实测代价、数据自检结果。这三样只有流程自己
// 知道，页面不写死，换一条流程就不会跟着说错话。

const cache = new Map(); // type -> meta；同一流程只拉一次，保存后必须 invalidate

export const metaOf = (d) => ({
  nodes: d.nodes || [],
  overrides: d.overrides || {},
  // 每格「谁在什么时候改的」+ 这条流程最近一次运行：配置屏角落那句生效对照靠这两样，
  // 都由后端现算，页面不写死流程名、也不自己去翻任务列表。
  stamps: d.stamps || {},
  lastRun: d.last_run || {},
  chain: d.runtime_chain || [],
  note: d.runtime_note || "",
  params: d.params || { vars: [], dangling: [] },
  selfCheck: d.self_check || {},
});

export function invalidate(type) {
  cache.delete(type);
}

/** 重拉并替换缓存：保存/回落之后调一次，页面上那行「代码默认」才不会是上一版的。 */
export async function reload(type) {
  const r = await api.configNodes(type);
  if (!r.ok) throw new Error(r.error || "段落清单读不出来");
  const v = metaOf(r.data);
  cache.set(type, v);
  return v;
}

export function usePromptMeta(type) {
  const [meta, setMeta] = useState(() => (type && cache.get(type)) || null);
  const [err, setErr] = useState("");

  useEffect(() => {
    setErr("");
    const hit = type ? cache.get(type) : null;
    if (hit) {
      setMeta(hit);
      return undefined;
    }
    let alive = true;
    setMeta(null);
    api
      .configNodes(type)
      .then((r) => {
        if (!alive) return;
        if (r.ok) {
          const v = metaOf(r.data);
          cache.set(type, v);
          setMeta(v);
        } else {
          setErr(r.error || "这个流程没有可读的段落清单");
        }
      })
      .catch((e) => alive && setErr("读取失败: " + e.message));
    return () => {
      alive = false;
    };
  }, [type]);

  const refresh = useCallback(async () => {
    const v = await reload(type);
    setMeta(v);
    return v;
  }, [type]);

  return { meta, err, refresh };
}

// 来源只有三种，但这一层每个视图都要说它，所以说法收在这里一份。
export const SOURCE_LABEL = {
  default: { text: "代码默认", color: "#57606a" },
  flow: { text: "公共段", color: "#9e6a03" },
  node: { text: "本节点已覆盖", color: "#1a7f37" },
};

export const isRuntime = (p) => p.scope === "runtime";

// 一次模型调用 = 两份整份模板（system + user）。总览层靠这个把「13 步」列出来，
// 公共段（extract.* / summary.*）单独一组，维度节点管的是取值口径不是正文。
export const wholeParts = (entry) => (entry?.parts || []).filter((p) => p.whole);
export const isFlowLevel = (entry) => entry.node.endsWith(".*");
export const isDim = (entry) => entry.kind === "dim";
