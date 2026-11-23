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
    time_range: c.time_range || null,
    region: c.region || null,
    // 几何区域：模拟页今天没有画框的地方，所以是 null；键必须带 —— 后端加了一格而前端
    // 忘了带，用户那一项设置就在页面里静默消失了（这条测线 test_sim_page_sends_every_config_field
    // 钉的就是这个）。
    regions: c.regions || null,
  };
}

export function timeText(tr) {
  // 与后端 common/alarm_core.py 的 tr_text 同一口径：跨天写「次日」，不写「08:00~22:00」的反面窗。
  if (!tr) return "全天";
  return tr.start > tr.end ? `当天 ${tr.start} 至次日 ${tr.end}` : `${tr.start}~${tr.end}`;
}

export function configSummary(config) {
  const c = alarmConfigPayload(config);
  const list = (a) => (a.length ? a.join("、") : "（空）");
  return `带出去的配置：重点关注 ${list(c.focus_events)}；勿扰 ${list(c.mute_events)}；`
    + `环境类干扰 ${c.mute_abstract ? "无有效目标时不提醒" : "不额外压"}；`
    + `时间段 ${timeText(c.time_range)}；`
    + `区域 ${c.region || "（不限）"}`
    + (c.regions && c.regions.length
      // 带几何区域时要把「不过滤」说一句：这一格只报目标落在哪块区域里，推不推由宏视判
      ? `；几何区域 ${c.regions.length} 块（只报位置，不过滤）`
      : "")
    + "。";
}