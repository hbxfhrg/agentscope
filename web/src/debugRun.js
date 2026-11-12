// 「调试」那三个按钮背后的判断，抽成纯函数好断言。
//
// 为什么单拎出来：这一屏上最容易悄悄失效的是两件事。一是「什么算跑完了」—— 直调那条
// 回的是 done/failed，任务那条回的是 succeeded/failed/canceled，认漏一个界面就永远在那儿
// 每两秒打一次接口；二是「回填的内容塞进哪个字段」—— 任务那条路要求塞在 input 里，
// 塞到顶层不会报错，只会「传了没人接」，正是这一屏第三栏专门在警告的那种形态。
// 组件里那套 setState 不适合离线空跑（ssr_smoke 只跑 render 函数体），所以判据放这儿。

// 到这几个状态就别再跟了：继续跟只会白打接口。awaiting 也算停 —— 那是挂起等人工决策，
// 不在这里点「续跑」它自己永远不动。
const STOP = new Set(["done", "succeeded", "failed", "canceled", "awaiting"]);

export function isTerminal(status) {
  return STOP.has(String(status || ""));
}

// 发一次之后要不要开始跟、跟哪个任务。看的是信封里的 data，不是 HTTP 码：
// 200 但没回 task_id（同步跑完的直调）不该跟；404 那种根本没有 data 也不该跟。
export function followTarget(envelope) {
  const data = (envelope && envelope.data) || {};
  if (!data.task_id || isTerminal(data.status)) return { taskId: "", watching: false };
  return { taskId: data.task_id, watching: true };
}

// 把一段真内容写进请求体：body 里有 input 对象（登记任务那条路）就写进 input，
// 否则写顶层（直调那条路的字段摊平在请求体上）。返回改过的那份，不改原对象。
export function writeContent(body, inputKey, value) {
  const out = { ...body };
  if (out.input && typeof out.input === "object" && !Array.isArray(out.input)) {
    out.input = { ...out.input, [inputKey]: value };
  } else {
    out[inputKey] = value;
  }
  return out;
}

// 什么才算「一条真提交过的内容」：空串、只有空白、非字符串（比如把 file_id 传成了数字）
// 都不算 —— 挑中这种等于没填，发出去还是没有业务内容的那一条，白交一次钱。
export function isRealContent(value) {
  return typeof value === "string" && value.trim().length > 0;
}

// 跑完了 / 黄了。成品只在 OKISH 出现，FAILEDISH 那句「没跑出成品」也跟着它 —— 两份判定
// 留在组件里各写一遍，将来加一个状态就会有一边漏掉，界面就变成「失败了还摆 {}」。
export const OKISH = new Set(["done", "succeeded"]);
export const FAILEDISH = new Set(["failed", "canceled"]);

// 任务号下面那两枚按钮该不该出现。分开的理由是 awaiting：
//   继续跟随 —— 只对「还在动」的任务有意义。awaiting 自己永远不会变（得有人点续跑），
//     failed/canceled 更是已经落定，跟着只会白打接口。
//   取消 —— 后端对 awaiting 是直接落 canceled 的（只有终态才拒），所以挂在人工确认上
//     那种「业务永远不会再决策」的任务，这里就该能取消掉；反过来 succeeded/failed/canceled
//     没什么可取消。上一版把取消绑在「正在跟随」上，awaiting 那条既不能取消、又给了个
//     没用的「继续跟随」，两枚按钮的意思正好反了。
export function debugActions(status) {
  const s = String(status || "");
  return {
    follow: !isTerminal(s),
    cancel: !OKISH.has(s) && !FAILEDISH.has(s),
  };
}
