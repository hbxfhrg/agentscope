// 编排台图上方那一排大页签：哪条流程给几个页签、页签上那句副标题说什么。
//
// 为什么从 JSX 里抽出来：这段判据是四条规则叠起来的（有没有段落清单、清单里有没有
// 能改的正文、改过几段、当前这个页签在这条流程上点不点得开），以前它散在 App.jsx 的
// 三处三元表达式里，改一条规则只能靠浏览器走查去确认没把另一条碰坏。抽成纯函数之后
// 同一条判据可以用 node 直接断言（web/tabs_smoke.mjs），页面渲染仍归走查。
//
// 判据的数据来源是后端 `GET /api/flow/config/flows` 那一行：configurable（有没有段落
// 清单）、editable_text（清单里有没有能改的正文，光有档位不算）、overridden（现在改过
// 几段）。前端不写死流程名，也不按「有没有节点数」猜 —— 换一条新流程就不用再改一次这里。

// 页签上的那个数字要说「要操心的量」，不是「一共有多少格」：36 项里 35 项没人动过，
// 写「36 项」等于什么都没说，还让人以为要点开核对 36 次。
export function promptTabLabel(flow) {
  if (!flow?.editable_text) {
    return `模型档位 · ${flow?.nodes || 0} 项`;
  }
  const n = flow.overridden || 0;
  return n > 0 ? `提示词 · 已改 ${n} 段` : "提示词 · 全部默认";
}

/**
 * @param flow    configFlows 里这条流程那一行；清单还没回来时传 null
 * @param mainTab 界面上想去的页签
 * @returns {tabs, active, note, whyNoTabs}
 */
export function tabView(flow, mainTab) {
  // 四个页签里只有「提示词」要看流程开没开段落清单，另外三个对任何一条流程都成立：
  // 默认值和调用方式是每条流程都有的两件事，不该因为这条流程改不到正文就整屏消失。
  const tabs = [{ key: "flow", label: "流程" }];
  if (flow?.configurable) {
    tabs.push({ key: "prompt", label: promptTabLabel(flow) });
  }
  tabs.push({ key: "params", label: "参数配置" }, { key: "api", label: "接口示例" });
  // 状态可以停在 prompt（换了一条不可配的流程、或清单还没回来），但那一屏渲染不出来：
  // 这里就地落回流程图，不留一屏空白，也不让页签条里出现一个点不开的名字。
  const active = tabs.some((t) => t.key === mainTab) ? mainTab : "flow";
  return {
    tabs,
    active,
    note: noteFor(flow, active),
    whyNoTabs:
      flow && !flow.configurable
        ? "这条流程的正文写在流程代码里，这里没有可配的提示词段；默认值和调用方式在顶上「参数配置」「接口示例」两页。"
        : "",
  };
}

// 页签条右边那句话是给「刚点进来的人」看的：这一屏到底改得到什么。
// 只有档位的那些流程（文本质检这类）必须当场说清改不到正文，否则点进来第一屏
// 会读到一句「这一步的正文写在流程代码里」，像是入口出了错。
function noteFor(flow, active) {
  if (active === "params") {
    return "看默认值：整条流程共用的那些数都在这 —— 正文里的 {花括号} 填什么、提交时没带的字段用什么；改一次，下一批任务就按这一版。";
  }
  if (active === "api") {
    return "怎么调：接口只收业务文本，其它字段都有默认值；两种调法各一份能直接粘的例子，字段是接口自己那份声明里现读的。";
  }
  if (!flow || active !== "prompt") return "";
  if (!flow.editable_text) {
    return "看配置：这一屏改的是每一步打给哪个模型、开不开思考；正文还写在流程代码里。";
  }
  return "看配置：这条流程每一步读到什么文字、现在是谁说了算；改完落库，下一次运行就按这一版拼。";
}

// 「最近一次改动 vs 最近一次运行」：配置屏角落那句生效对照的算法。
// 时间串都是后端现算的 `YYYY-MM-DD HH:MM:SS`（可直接字典序比），空串当没有。
const RUN_LABEL = {
  pending: "排队中",
  running: "运行中",
  succeeded: "完成",
  failed: "失败",
  cancelled: "已取消",
};

export function effectNote(stamps, lastRun) {
  const ran = lastRun || {};
  const ranLabel = `${ran.created_at || ""}${
    ran.status ? `，${RUN_LABEL[ran.status] || ran.status}` : ""
  }`;
  const times = [];
  for (const parts of Object.values(stamps || {})) {
    for (const s of Object.values(parts || {})) if (s?.at) times.push(s.at);
  }
  if (!times.length) {
    return { text: "这条流程现在全是代码里的默认正文，一段都没改过。", pending: false };
  }
  const lastChange = times.sort().at(-1);
  const ranAt = ran.created_at || "";
  if (!ranAt) {
    return {
      text: `最近一次改动 ${lastChange}，这条流程还没有过运行记录 —— 改完跑一次才知道合不合口径。`,
      pending: true,
    };
  }
  if (lastChange > ranAt) {
    return {
      text: `最近一次改动 ${lastChange}，晚于最后一次运行（${ranLabel}）：这一版还没跑过，下一次运行才按它拼。`,
      pending: true,
    };
  }
  return {
    text: `最近一次改动 ${lastChange}，最后一次运行 ${ranLabel} 已经用过这一版。`,
    pending: false,
  };
}
