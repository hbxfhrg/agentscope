/* 模拟后端：产出与 POST /api/ai/intent 同形状的回包，让流程先在没有服务的情况下走通。
   接真接口那天整个文件删掉，app.js 里只换 backend 那一行。判据是简化版，不代表后端行为。 */
(function (global) {
  "use strict";

  var SAID = {
    object: /人|人员|有人|车|猫|狗|宠物|包裹|快递|访客|翻|闯|进|出现/,
    when: /\d+\s*[:：点]\s*\d*|早上|上午|下午|晚上|夜里|半夜|凌晨|全天|随时|任何时间|打烊/,
    area: /门口|院子|庭院|车库|走廊|电梯|仓库|货架|区域|这块|那片|围栏|院墙|厨房/,
    mute: /不要提醒|别报|别吵|勿扰|不用管|屏蔽|不用通知/,
    days: /工作日|周末|周[一二三四五六日天]|星期/
  };
  var NAMES = { object: "重点关注事件", when: "监控时间", area: "检测区域", mute: "勿扰事件" };
  var SETTLED = { object: "重点关注事件", when: "监控时段", area: "检测区域", mute: "勿扰事件" };
  var ORDER = ["object", "when", "area", "mute"];
  var TURNS_MAX = 8;

  var BLOCKS = [
    { name: "院墙围栏区", x: 4, y: 12, w: 40, h: 34, words: /围栏|院墙|围墙/ },
    { name: "大门口", x: 56, y: 10, w: 38, h: 32, words: /门口|大门|门前/ },
    { name: "厨房操作区", x: 6, y: 58, w: 38, h: 30, words: /厨房|灶/ },
    { name: "庭院活动区", x: 54, y: 56, w: 40, h: 32, words: /院子|庭院|院内/ }
  ];
  var OBJS = [
    { word: "狗", label: "狗出现", rx: /狗|犬/ },
    { word: "猫", label: "猫出现", rx: /猫/ },
    { word: "人", label: "人员出现", rx: /有人|人员|人/ },
    { word: "车", label: "车辆出现", rx: /车/ },
    { word: "包裹", label: "包裹出现", rx: /包裹|快递/ }
  ];

  function dedupe(a) { var s = []; a.forEach(function (x) { if (x && s.indexOf(x) < 0) s.push(x); }); return s; }
  function hhmm(n, mm) { return ("0" + n).slice(-2) + ":" + (mm ? ("0" + mm).slice(-2) : "00"); }

  function timeFrom(t) {
    /* 明确钟点先判：说了「9点到11点」就不能再被「早上」那个代称窗盖掉。
       钟点前那个修饰词只管它自己那一个端点。 */
    var m = /(晚上|夜里|半夜|早上|上午|下午|凌晨)?\s*(\d{1,2})\s*[:点]?(\d{0,2})?\s*(?:到|至|-|~)\s*(早上|上午|晚上|夜里|半夜|次日|凌晨|下午)?\s*(\d{1,2})\s*[:点]?(\d{0,2})?/.exec(t);
    if (m) {
      var s = +m[2], e = +m[5];
      if (/晚|夜/.test(m[1] || "") && s < 12) s += 12;
      if (/晚|夜/.test(m[4] || "") && e < 12) e += 12;
      return { start: hhmm(s, m[3]), end: hhmm(e, m[6]) };
    }
    m = /早上|上午/.exec(t);
    if (m) return { start: "06:00", end: "09:00", alias: m[0] };
    m = /工作时间晚上|晚上|夜里|半夜/.exec(t);
    if (m) return { start: "18:00", end: "21:00", alias: m[0] };
    return null;
  }
  /* 一句里几段就抽几段（后端 time_ranges ≤3，超了要说破） */
  function timesFrom(t) {
    var out = [], re = /(\d{1,2})\s*[:点]?(\d{0,2})?\s*(?:到|至|-|~)\s*(\d{1,2})\s*[:点]?(\d{0,2})?/g, m;
    while ((m = re.exec(t))) out.push({ start: hhmm(+m[1], m[2]), end: hhmm(+m[3], m[4]) });
    if (!out.length) { var one = timeFrom(t); if (one) out.push(one); }
    return out.slice(0, 3);
  }
  var WEEK = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"];
  function daysFrom(t) {
    var out = [];
    if (/工作日/.test(t)) out = out.concat(["周一", "周二", "周三", "周四", "周五"]);
    if (/周末/.test(t)) out = out.concat(["周六", "周日"]);
    var m = t.match(/(?:每?周|星期)([一二三四五六日天])/g) || [];
    m.forEach(function (x) { out.push("周" + x.slice(-1).replace("天", "日")); });
    return sortDays(dedupe(out));
  }
  function sortDays(a) {
    return (a || []).slice().sort(function (x, y) { return WEEK.indexOf(x) - WEEK.indexOf(y); });
  }
  function blockOf(t) {
    var hit = BLOCKS.filter(function (b) { return b.words.test(t); });
    return hit.length ? hit[0].name : "";
  }
  function objOf(t) {
    return OBJS.filter(function (o) { return o.rx.test(t); })[0] || null;
  }

  /* ---------- 会话 ---------- */
  var S = null;
  function reset() {
    S = {
      turn: 0, said: "", mode: "ask", slot: "", card: "",
      draft: { focus_events: [], mute_events: [], time_ranges: [], days: [], region: null,
               regions: [], notify: null, count: null, mute_abstract: false },
      confirmed: [], alias: null, done: null, doneReply: "", timeOverflow: 0,
      blocks: BLOCKS.map(function (b) { return Object.assign({}, b, { on: false }); }),
      labels: []
    };
  }
  reset();

  /* 一句多目标 → 逐标签。小句里各带一个对象、一块区域，就是原型那种「狗 @ 大门口、猫 @ 庭院」 */
  function splitLabels(t) {
    var cs = String(t).split(/[，,；;、]|或者|或|另外|还要|以及/).filter(function (x) { return x.trim(); });
    var out = [];
    cs.forEach(function (c) {
      var o = objOf(c);
      if (!o || SAID.mute.test(c)) return;
      var w = timeFrom(c);
      out.push({
        word: o.word, label: o.label, type: "focus",
        regions: [blockOf(c)].filter(Boolean),
        time: w ? w.start + "-" + w.end : "全天",
        alias: w && w.alias ? w.alias : ""
      });
    });
    return out;
  }

  function parse(t) {
    var d = S.draft;
    var cs = String(t).split(/[，,；;、]/);
    var muteC = cs.filter(function (x) { return SAID.mute.test(x); }).join(" ");
    var focusC = cs.filter(function (x) { return !SAID.mute.test(x); }).join(" ");
    if (focusC && SAID.object.test(focusC) && !d.focus_events.length) {
      d.focus_events = [evCandidates(focusC)[0]];
    }
    if (muteC) {
      var mm = muteCandidates(muteC);
      if (mm.length) {
        d.mute_events = dedupe(d.mute_events.concat(mm)).slice(0, 3);
        d.focus_events = d.focus_events.filter(function (x) { return mm.indexOf(x) < 0; });
      }
    }
    var ws = timesFrom(t);
    if (ws.length) { d.time_ranges = ws; S.alias = ws[0].alias || null; }
    else if (/全天|随时|任何时间/.test(t)) { d.time_ranges = []; S.alias = null; }
    var dy = daysFrom(t);
    if (dy.length) d.days = sortDays(dy);
    var ar = BLOCKS.filter(function (b) { return b.words.test(t); }).map(function (b) { return b.name; });
    if (ar.length) {
      d.regions = ar; d.region = ar.join("、");
      S.blocks.forEach(function (b) { if (ar.indexOf(b.name) >= 0) b.on = true; });
    }
    var c = /超过\s*(\d+)|(\d+)\s*(?:个|人|辆)/.exec(t);
    if (c) d.count = { need: +(c[1] || c[2]), base: "个" };
    else if (/多|聚集/.test(t)) d.count = { need: 3, base: "个", vague: true };
  }
  function evCandidates(t) {
    var out = [];
    if (/翻|爬/.test(t)) out.push("人员翻越围栏", "人员闯入");
    if (/闯|进|进来/.test(t)) out.push("人员闯入", "人员进入");
    if (/包裹|快递/.test(t)) out.push("包裹出现");
    if (/车/.test(t)) out.push("车辆出现");
    if (/猫|狗|宠物/.test(t)) out.push("宠物出现");
    if (!out.length) out.push("人员出现", "人员进入");
    return dedupe(out).slice(0, 3);
  }
  function muteCandidates(t) {
    var out = [];
    if (/猫|狗|宠物/.test(t)) out.push("宠物出现");
    if (/车/.test(t)) out.push("车辆出现");
    if (/人/.test(t)) out.push("人员出现");
    return dedupe(out).slice(0, 3);
  }

  function saidSlots(t) {
    var cs = String(t).split(/[，,；;、]/);
    var focusC = cs.filter(function (x) { return !SAID.mute.test(x); }).join(" ");
    var muteC = cs.filter(function (x) { return SAID.mute.test(x); }).join(" ");
    var out = [];
    if (SAID.object.test(focusC)) out.push("object");
    if (SAID.when.test(t)) out.push("when");
    if (SAID.area.test(t)) out.push("area");
    if (SAID.mute.test(muteC)) out.push("mute");
    return out;
  }
  function filled(k) {
    var d = S.draft;
    if (k === "object") return d.focus_events.length > 0;
    if (k === "when") return d.time_ranges.length > 0 || d.days.length > 0;
    if (k === "area") return d.regions.length > 0;
    if (k === "mute") return d.mute_events.length > 0 || d.mute_abstract;
    return false;
  }
  function slotsToConfirm() {
    var said = saidSlots(S.said);
    return ORDER.filter(function (k) { return said.indexOf(k) >= 0 || filled(k); });
  }
  function nextSlot() {
    var need = slotsToConfirm();
    for (var i = 0; i < need.length; i++) if (S.confirmed.indexOf(need[i]) < 0) return need[i];
    return "";
  }
  function slotValue(k) {
    var d = S.draft;
    if (k === "object") {
      var s = d.focus_events.join("、");
      if (s && d.count) s += d.count.vague ? "（按 " + d.count.need + " 个及以上算）" : "（超过 " + d.count.need + " 个）";
      return s;
    }
    if (k === "when") {
      var w = d.time_ranges.length ? d.time_ranges.map(function (x) { return x.start + "-" + x.end; }).join("、") : "全天";
      return w + "（" + (d.days.length ? "每" + d.days.join("、") : "每天") + "）";
    }
    if (k === "area") return d.regions.join("、");
    if (k === "mute") return d.mute_events.join("、");
    return "";
  }
  function fallback(k) { return { when: "全天", area: "整张画面都算", mute: "全都照常提醒" }[k] || ""; }
  function settled() {
    if (S.labels.length > 1) {
      return S.confirmed.indexOf("labels") >= 0 ? [{
        kind: "labels", name: "多标签规则已确定",
        value: S.labels.map(labelLine).join("、") + "（" + ruleTimeText() + "）"
      }] : [];
    }
    return S.confirmed.map(function (k) {
      return { kind: k, name: SETTLED[k] || NAMES[k], value: slotValue(k) || fallback(k) };
    }).filter(function (x) { return x.value; });
  }

  /* ---------- 逐格那一套（单对象） ---------- */
  function askFor(k) {
    var d = S.draft, q, opts = [];
    if (k === "object") {
      var cands = evCandidates(S.said).filter(function (x) { return d.focus_events.indexOf(x) < 0; });
      if (d.focus_events[0]) {
        q = "这条规则我推荐按「" + d.focus_events[0] + "」给您设上，下面还有几条更接近您那句话的说法，"
          + "点一条就换成那条；不改就点「确定」，不用重说整句。";
        opts = cands.slice(0, 3);
      } else {
        q = "你要检测的具体事件是哪一类？（可多选，如「人员翻越围栏 + 人员闯入」）";
        opts = cands.slice(0, 3);
      }
    } else if (k === "when") {
      var multi = d.time_ranges.length > 1 || d.days.length > 0;
      if (multi) {
        q = "我从你的话里识别到时间词「" + (S.alias || "工作日晚上") + "」——包含"
          + (d.time_ranges.length > 1 ? "多个时段" : "时段") + (d.days.length ? "与星期" : "")
          + "，需要拆开确认。";
      } else if (d.time_ranges.length) {
        var w0 = d.time_ranges[0];
        q = "这条按「" + w0.start + "-" + w0.end + " · 每天」给您设上；不对就说一句要改成几点。";
      } else {
        q = "这条规则要限定在几点到几点吗？您说一下时间段就行，比如「晚上10点到早上8点」；"
          + "不想限定就说「全天」，那全天都算。";
      }
      opts = ["全天", "自定义…"];
    } else if (k === "area") {
      q = "请确认检测区域，如认为不符合可以手动重框选或添加新区域。告警只会在这个划定范围内触发。";
      opts = ["全不选（整张画面）", "前往手动画框", "重新识别候选区域"];
    } else if (k === "mute") {
      var mc = muteCandidates(S.said).filter(function (x) { return d.mute_events.indexOf(x) < 0; });
      q = "哪些情况不要提醒？没有要屏蔽的就点「无」。";
      opts = d.mute_events.length ? mc.slice(0, 2) : ["无"].concat(mc.slice(0, 2));
    }
    return { q: q, opts: opts };
  }
  function confirmFor(k) {
    var v = slotValue(k) || fallback(k);
    var q = "请确认：" + NAMES[k] + "是否为【" + v + "】？";
    if (k === "object") q += "「翻越围栏」按画面里能看到的位置变化判，站墙边与翻越可能混。";
    if (k === "area") {
      var rest = S.blocks.filter(function (b) { return !b.on; }).map(function (b) { return b.name; });
      q += v ? "其他区域（" + rest.join("、") + "）不参与本规则。" : "整张画面都算，不按块筛。";
    }
    if (k === "when") q += "也可选「全天」或「自定义」时间段。";
    return { q: q, opts: [] };
  }
  function screen(k, mode) {
    S.card = "slot"; S.slot = k;      /* 就地改的判据要认得「当前是哪一格」 */
    var box = mode === "ask" ? askFor(k) : confirmFor(k);
    var p = {
      status: "clarify", card: "slot", slot: k, mode: mode,
      slot_total: slotsToConfirm().length,
      unconfirmed: ORDER.filter(function (x) { return S.confirmed.indexOf(x) < 0; }),
      settled: settled(), config: S.draft,
      clarify: { question: box.q, options: box.opts }, reply: box.q,
      note: "", note_slots: {}, regions: S.blocks
    };
    if (k === "when") {
      p.time = { ranges: S.draft.time_ranges.slice(), days: S.draft.days.slice(),
                 alias: S.alias || "", overflow: S.timeOverflow || 0 };
    }
    if (k === "when" && S.alias && mode === "ask") {
      p.note = "「" + S.alias + "」不是钟点，这一段是我方按常用作息填的，不对可以说一句。";
      p.note_slots.time = p.note;
    }
    if (k === "object" && S.draft.count && S.draft.count.vague && /多|聚集/.test(S.said)) {
      p.note = "「" + S.said.match(/多|聚集/)[0] + "」这句没给准数，按 " + S.draft.count.need
        + " 个及以上算 —— 要改就直接说一句，比如「超过 5 个就提醒」。";
      p.note_slots.object = p.note;
    }
    return p;
  }

  /* ---------- 多标签那一套（原型 12-11 版）
       每个标签各自绑区域；**时段整条规则共用一份**（客户 12-11 定的，语料里逐对象不同窗 0/263） ---------- */
  function ruleTimeText() {
    var d = S.draft;
    var w = d.time_ranges.length ? d.time_ranges.map(function (x) { return x.start + "-" + x.end; }).join("、") : "全天";
    return (d.days.length ? d.days.join("") + " · " : "每天 · ") + w;
  }
  function labelLine(l) { return l.word + " @ " + (l.regions.join("、") || "整张画面"); }

  function splitScreen() {
    S.card = "split"; S.slot = "";
    var names = S.labels.map(function (l) { return l.word; });
    var places = S.labels.filter(function (l) { return l.regions.length; }).length;
    var q = "这句话里有 " + S.labels.length + " 个检测目标（" + names.join("、") + "）"
      + (places > 1 ? "，区域也不一样" : "") + "。我拆成 " + S.labels.length
      + " 个标签，合并为一条规则统一确认。";
    return {
      status: "clarify", card: "split", slot: "", mode: "ask", slot_total: 2,
      unconfirmed: ["labels"], settled: [], config: S.draft, labels: S.labels,
      clarify: {
        question: q,
        explain: "多标签 = 一条规则含多个「目标 + 区域」，命中任一即推送（OR）。"
               + "每个标签可各自设区域；时间整条规则共用一份，要各配不同时段请另建一条规则。",
        ask: "按【多标签 · 重点事件】继续设置吗？",
        options: ["是，统一设置", "分开设置"]
      },
      reply: q, note: "", note_slots: {}, regions: S.blocks
    };
  }
  function labelsScreen() {
    S.card = "labels"; S.slot = "labels"; S.mode = "ask";
    return {
      status: "clarify", card: "labels", slot: "labels", mode: "ask", slot_total: 2,
      unconfirmed: ["labels"], settled: [], config: S.draft, labels: S.labels,
      clarify: {
        question: "我拆出 " + S.labels.length + " 个标签，区域各不相同，请统一核对：",
        options: ["+ 添加标签"]
      },
      time: ruleTimeText(),
      reply: "以上 " + S.labels.length + " 个标签合并为一条多标签规则，是否统一确认？",
      note: "", note_slots: {}, regions: S.blocks
    };
  }
  function labelsConfirm() {
    S.card = "labels"; S.slot = "labels"; S.mode = "confirm";
    var v = S.labels.map(labelLine).join("、");
    return {
      status: "clarify", card: "labels", slot: "labels", mode: "confirm", slot_total: 2,
      unconfirmed: ["labels"], settled: [], config: S.draft, labels: S.labels,
      clarify: {
        question: "请确认最终规则是否为：【" + v + "】，" + ruleTimeText() + "生效，命中任一即推送？",
        hint: "可继续说「把狗改成后院」。确认后 " + S.labels.length + " 个标签同时生效。",
        options: ["改时间"]
      },
      time: ruleTimeText(),
      reply: "", note: "", note_slots: {}, regions: S.blocks
    };
  }

  function finalScreen() {
    var d = S.draft;
    S.card = "final"; S.slot = "";
    var rows;
    if (S.labels.length > 1) {
      rows = [["规则类型", "重点事件"], ["标签数量", S.labels.length + " 个（"
        + S.labels.map(function (l) { return l.word; }).join("、") + "）"]];
      S.labels.forEach(function (l, i) {
        rows.push(["标签" + "①②③④"[i], l.word + " @ " + (l.regions.join("、") || "整张画面")]);
      });
      rows.push(["监控时段", ruleTimeText()]);
      rows.push(["匹配逻辑", "命中任一标签即告警（OR）"]);
    } else {
      rows = [
        ["规则类型", d.mute_events.length && !d.focus_events.length ? "勿扰为主" : "重点事件"],
        ["重点关注", d.focus_events.join("、") || "未设置"],
        ["监控时段", (d.time_ranges.length ? d.time_ranges.map(function (x) { return x.start + "-" + x.end; }).join("、") : "全天")
          + " · " + (d.days.length ? d.days.join("") : "每天")],
        ["检测区域", d.regions.length ? d.regions.join("、") : "整张画面"],
        ["勿扰事件", d.mute_events.join("、") || "无"]
      ];
    }
    var parts = [];
    if (d.count && d.count.vague && d.focus_events.length) {
      parts.push("「" + d.focus_events.join("、") + "」这条原话没给准数，按 " + d.count.need
        + " 个及以上算 —— 要改就直接说一句，比如「超过 5 个就提醒」。");
    }
    if (!d.focus_events.length && d.mute_events.length) {
      parts.push("这一条只压提醒、不单独触发推送：命中勿扰以外的画面不会报警。要它单独生效，再说一句要盯什么。");
    } else if (saidSlots(S.said).indexOf("area") >= 0 && !d.regions.length && S.labels.length < 2) {
      parts.push("这句提到了位置，但没对上画面里任何一块，这条按整张画面算。要只管那一块，在画面上圈一下或点「其他」说个名。");
    }
    return {
      status: "pending_confirm", card: "final", slot: "", slot_total: S.labels.length > 1 ? 2 : slotsToConfirm().length,
      unconfirmed: [], settled: settled(), config: d, rows: rows,
      reply: S.labels.length > 1 ? "多标签规则汇总" : "四项都已确定。请核对告警规则：",
      clarify: { question: "如果这不是您要的，点下面几条或直接说一句要改哪里；是要的，点「确认并保存」就存上。",
                 options: ["改事件", "改时间", "改区域", "改勿扰", "改通知方式"] },
      notify: d.notify || { channels: [], target: "", snapshots: null },
      note: parts.join(""), note_slots: {}, regions: S.blocks
    };
  }
  function stopScreen() {
    S.done = "stopped";
    S.doneReply = "问到第 " + S.turn + " 句还没定下来，这次先不保存。";
    return { status: "stopped", card: "stop", reply: S.doneReply
      + "要设的话一句话说全，比如「晚上10点到早上8点，有人进院子就提醒我」。",
      settled: settled(), config: S.draft, unconfirmed: [], slot: "", slot_total: 0, rows: [] };
  }

  function touchSlots(t) { return ORDER.filter(function (k) { return SAID[k] && SAID[k].test(t); }); }

  /* 客户在标签卡上说「把狗改成后院」这类：只动那一个标签 */
  function editLabel(t) {
    var hit = S.labels.filter(function (l) { return t.indexOf(l.word) >= 0; })[0];
    if (!hit) return false;
    var b = blockOf(t);
    if (b) hit.regions = [b];
    var w = timeFrom(t);
    if (w) hit.time = w.start + "-" + w.end;
    return true;
  }

  function syncDraft() {
    var d = S.draft;
    d.focus_events = S.labels.map(function (l) { return l.label; });
    d.regions = dedupe(S.labels.map(function (l) { return l.regions; }).reduce(function (a, b) { return a.concat(b); }, []));
    d.region = d.regions.join("、") || null;
    /* 时段是整条规则共用那一份，标签卡上改的就是它，这里不能按标签回写 */
  }

  function send(text, opt) {
    opt = opt || {};
    var act = opt.action || "say";

    if (act === "reset") { reset(); return ok("已重新开始，刚才那份没有保存（之前存好的规则不受影响）。"); }
    if (S.done) return { status: S.done, card: "stop", reply: S.doneReply, settled: [], config: S.draft,
                         unconfirmed: [], slot: "", slot_total: 0, rows: [] };

    if (act === "confirm") {
      if (S.labels.length > 1) syncDraft();
      var sv = { status: "saved", card: "saved", reply: "已保存你的告警配置。", config: S.draft,
                 settled: settled(), unconfirmed: [], slot: "", slot_total: 0, rows: [] };
      S.done = "saved"; S.doneReply = sv.reply;
      return sv;
    }

    /* 多标签：拆分屏那颗 */
    if (act === "split") {
      if (opt.value === "分开设置") {
        S.labels = S.labels.slice(0, 1);
        S.said = S.labels[0].word + " " + (S.labels[0].regions[0] || "");
        parse(S.said);
        return screen("object", "ask");
      }
      S.turn += 1;
      return labelsScreen();
    }
    if (act === "label") {
      var i = +opt.index;
      if (opt.field === "regions") S.labels[i].regions = opt.value === "整张画面" ? [] : [opt.value];
      if (opt.field === "time") S.labels[i].time = opt.value;
      if (opt.field === "type") S.labels[i].type = opt.value;
      return labelsScreen();
    }
    if (act === "addlabel") {
      S.labels.push({ word: "新对象", label: "新对象出现", type: "focus", regions: [], time: "全天", alias: "" });
      return labelsScreen();
    }
    if (act === "unifytime") {
      /* 时段整条规则共用一份：改的是草稿，不是某个标签 */
      var v = String(opt.value || "");
      var ws = timesFrom(v);
      if (ws.length) S.draft.time_ranges = ws;
      else if (/全天|随时|任何时间/.test(v)) S.draft.time_ranges = [];
      var dy = daysFrom(v);
      if (dy.length) S.draft.days = dy;
      S.alias = null;
      return S.mode === "confirm" ? labelsConfirm() : labelsScreen();
    }
    if (act === "confirm_labels") {
      S.turn += 1;
      return labelsConfirm();
    }
    if (act === "confirm_slot" && S.slot === "labels") {
      if (S.confirmed.indexOf("labels") < 0) S.confirmed.push("labels");
      syncDraft();
      return finalScreen();
    }
    if (act === "back_labels") { return labelsScreen(); }

    if (act === "pick") {
      var k = opt.slot;
      applyPick(k, opt.value);
      S.mode = "confirm";
      return screen(k, "confirm");
    }
    if (act === "confirm_slot") {
      var kk = opt.slot;
      if (S.mode === "ask") { S.turn += 1; if (S.turn > TURNS_MAX) return stopScreen(); }
      if (S.confirmed.indexOf(kk) < 0) S.confirmed.push(kk);
      var nxt = nextSlot();
      if (!nxt) return finalScreen();
      S.mode = "ask";
      return screen(nxt, "ask");
    }
    if (act === "back") { S.mode = "ask"; return screen(opt.slot, "ask"); }
    if (act === "notify") { S.draft.notify = opt.notify; return finalScreen(); }
    if (act === "time") {
      var d0 = S.draft;
      if (opt.allDay) { d0.time_ranges = []; d0.days = []; S.alias = null; }
      if (opt.del != null) d0.time_ranges.splice(opt.del, 1);
      if (opt.add) {
        var nw = timeFrom(opt.add)
          || (/[:：\-~]/.test(opt.add) ? { start: opt.add.slice(0, 5), end: opt.add.slice(-5) } : null);
        if (nw) {
          var dup = d0.time_ranges.filter(function (x) { return x.start === nw.start && x.end === nw.end; }).length;
          if (dup) S.timeOverflow = 2;
          else if (d0.time_ranges.length >= 3) S.timeOverflow = 1;
          else d0.time_ranges.push(nw);
        }
      }
      if (opt.day) {
        var i0 = d0.days.indexOf(opt.day);
        if (i0 >= 0) d0.days.splice(i0, 1); else d0.days.push(opt.day);
        d0.days = sortDays(d0.days);
      }
      S.mode = "ask";
      return screen("when", "ask");
    }
    if (act === "regions") {
      S.blocks = opt.blocks;
      if (opt.rerecognize) S.labels.forEach(function (l) { l.regions = []; });
      S.draft.regions = S.blocks.filter(function (b) { return b.on; }).map(function (b) { return b.name; });
      S.draft.region = S.draft.regions.join("、") || null;
      S.mode = "ask";
      return screen("area", "ask");
    }

    var hits = touchSlots(text);
    if (S.labels.length > 1 && S.mode === "confirm" && editLabel(text)) return labelsConfirm();
    if (S.slot && S.slot !== "labels" && S.mode === "confirm" && hits.length === 1 && hits[0] === S.slot) {
      parse(text);
      return screen(S.slot, "confirm");
    }

    S.turn += 1;
    if (S.turn > TURNS_MAX) return stopScreen();
    if (!S.said || hits.length >= 2) S.said = text;
    var ls = splitLabels(text);
    if (ls.length >= 2) { S.labels = ls; return splitScreen(); }
    parse(text);
    var nx = nextSlot();
    if (!nx) return finalScreen();
    S.mode = "ask";
    return screen(nx, "ask");
  }

  function applyPick(k, v) {
    var d = S.draft;
    if (k === "object") { if (v !== "其他" && d.focus_events.indexOf(v) < 0) d.focus_events.push(v); }
    else if (k === "mute") {
      if (v === "无") { d.mute_events = []; return; }
      if (d.mute_events.indexOf(v) < 0) d.mute_events.push(v);
    } else if (k === "when") { if (v === "全天") { d.time_ranges = []; S.alias = null; } }
    else if (k === "area") {
      if (v === "全不选（整张画面）") {
        S.blocks.forEach(function (b) { b.on = false; });
        d.regions = []; d.region = null;
      }
    }
  }
  function ok(reply) {
    return { status: "clarify", card: "slot", reply: reply, slot: "", slot_total: 0, unconfirmed: [],
             settled: [], config: S.draft, clarify: { question: reply, options: [] }, regions: S.blocks };
  }

  global.MockBackend = { name: "mock", send: function (t, o) { return Promise.resolve(send(t, o)); }, reset: reset };
})(window);
