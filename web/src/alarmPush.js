// 「推这条报警」真正带出去的那份配置，以及界面上那句「带出去的配置」。
//
// 抽出来的原因是一条真出过的洞：勾选框写的是 config.mute_abstract，而推送时手写的
// config 只列了四个键，那一条勾从来没离开过页面 —— 用户勾了「起雾不提醒」，推真报警
// 时等于没勾。判据留在这里逐条断言（tabs_smoke.mjs），渲染本身仍归浏览器走查。
//
// 键集必须与后端 AlarmConfig 一致：少一个键就是静默丢掉用户的一项设置。

// scene 不在这里：它只影响替身剧本的场景，识别接口那份配置没有这一格。
export function alarmConfigPayload(config) {
  const c = config || {};
  return {
    focus_events: c.focus_events || [],
    mute_events: c.mute_events || [],
    mute_abstract: !!c.mute_abstract,
    time_ranges: winsOf(c),
    region: c.region || null,
    // 几何区域：模拟页今天没有画框的地方，所以是 null；键必须带 —— 后端加了一格而前端
    // 忘了带，用户那一项设置就在页面里静默消失了（这条测线 test_sim_page_sends_every_config_field
    // 钉的就是这个）。
    regions: c.regions || null,
    // 点名要坐标：同样「键必须带」，否则后端多出来的这一格在页面上静默消失。
    watch_objects: c.watch_objects || null,
    // 生效日（12-06 加的那格）：空表 = 每天，照样带键 —— 不带就是「后端加了一格、
    // 推送这一路静默丢掉」，正是本文件开头写的那条洞的第二次。
    days: c.days || [],
  };
}

export function timeText(tr) {
  // 与后端 common/alarm_core.py 的 tr_text 同一口径：跨天写「次日」，不写「08:00~22:00」的反面窗。
  if (!tr) return "全天";
  return tr.start > tr.end ? `当天 ${tr.start} 至次日 ${tr.end}` : `${tr.start}~${tr.end}`;
}

/** 配置里的时段只有一份读法：新字段 time_ranges，老字段 time_range 折成一段。
 *  两处各读各的就会出现「界面上有一段、后端算的是另一段」。 */
export function winsOf(config) {
  const c = config || {};
  const list = Array.isArray(c.time_ranges) ? c.time_ranges
    : (c.time_range ? [c.time_range] : []);
  return list.filter((w) => w && w.start && w.end).map((w) => ({ start: w.start, end: w.end }));
}

/** 几段时间念成一句（与后端 windows_text 同一顿号）。 */
export function winsText(config) {
  const ws = winsOf(config);
  return ws.length ? ws.map(timeText).join("、") : "全天";
}

/**
 * 时间段输入框改了一格之后，屏幕上的草稿与配置各该变成什么。
 *
 * 抽出来是因为原地写过一条会自己吃值的 bug：只填一边时判据是「不齐就写 null」，
 * 于是配置变成没设时段、重绘把刚填的那一格抹回 --:-- —— 用户看到的是「时间框点不动」。
 * 规则本身没错（半条规则不能发给后端），错在**把「不发」当成了「抹掉」**：
 * 填过的那一格必须留在屏幕上，还得告诉他差哪一边。
 *
 * `shown` 必须是**屏幕上正在显示的那一份**（配置或草稿），不能从 config 读：
 * 第一格是留在草稿里的，第二格若从 config 取上一格，用户填的第一格就丢了 ——
 * 这个坑是抽成纯函数之后由断言抓出来的。
 *
 * 返回 `{ draft, config }`：draft 是这一屏的临时草稿（null = 已提交进配置），
 * config 是回写给上层的那份。
 */
export function mergeTimeRange(config, shown, which, value) {
  const prev = shown || { start: "", end: "" };
  const draft = { start: prev.start || "", end: prev.end || "", [which]: value };
  if (draft.start && draft.end) {
    // ② 这一栏的输入框只有一对，改完就是「这一段」——其余几段会被替掉，
    // 所以界面上配过多段时那一栏要当场说出来（AlarmSim 里挂那句提示），不能让它静默少一段
    return { draft: null, config: { ...config, time_ranges: [draft] } };
  }
  // 只有一边：配置回到「没设时段」，但草稿保住用户填的那些值
  return { draft, config: winsOf(config).length ? { ...config, time_ranges: [] } : config };
}

export function shownTimeRange(config, draft) {
  return winsOf(config)[0] || draft || { start: "", end: "" };
}

export function clearTimeRange(config) {
  return { ...config, time_ranges: [] };
}

/** 一条规则的显示写法。
 *
 * 规则有两种形状：字符串，和 11-30 起的对象写法 ``{label, regions:[块名]}``。
 * 以前这里直接 ``join``，对象那一份拼进模板字符串就是 ``[object Object]`` ——
 * 用户在自己屏幕上看到的不是他配的规则，而是一个类型名。漏掉的原因很实在：
 * ``tabs_smoke`` 当时只喂了字符串写法。
 */
export function ruleText(item) {
  if (item && typeof item === "object") {
    const label = String(item.label || "").trim();
    if (!label) return "";          // 没有写法就不编一个，别只显示「（仅 门口）」
    const scope = (item.regions || []).filter(Boolean);
    return `${label}${scope.length ? `（仅 ${scope.join("、")}）` : ""}`;
  }
  return String(item || "");
}

export function configSummary(config) {
  const c = alarmConfigPayload(config);
  const list = (a) => (a.length ? a.map(ruleText).join("、") : "（空）");
  return `带出去的配置：重点关注 ${list(c.focus_events)}；勿扰 ${list(c.mute_events)}；`
    + `环境类干扰 ${c.mute_abstract ? "无有效目标时不提醒" : "不额外压"}；`
    + `时间段 ${winsText(c)}；`
    + `区域 ${c.region || "（不限）"}`
    + (c.regions && c.regions.length
      // 带几何区域时要把「不过滤」说一句：这一格只报目标落在哪块区域里，推不推由宏视判
      ? `；几何区域 ${c.regions.length} 块（只报位置，不过滤）`
      : "")
    // 生效日：没配就不加这一段（「每天」是默认值，天天念一遍等于没念）
    + (c.days && c.days.length ? `；生效日 ${c.days.join("、")}` : "")
    + "。";
}

// ① 那一屏（交付物那份 H5）发上来的消息 → 这一栏要做的事。
// 抽成纯函数只为了能被离线断言钉住：跨窗口这条链没有别的判据可看，
// 「非同源不认、只认 session/saved 这两种、缺值就整条丢掉」这三条必须这样验。
export function hostEvent(data, sameOrigin) {
  if (!sameOrigin || !data || typeof data !== "object") return null;
  if (data.zhiliuH5 === "session") {
    const s = String(data.session || "").trim();
    return s ? { session: s } : null;
  }
  if (data.zhiliuH5 === "saved") {
    const c = data.config;
    return c && typeof c === "object" && !Array.isArray(c) ? { saved: c } : null;
  }
  return null;
}
