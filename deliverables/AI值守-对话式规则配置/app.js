/* 对话式规则配置页：渲染 + 交互。数据全部来自 backend，页面不存第二份事实。
   CSP：这一页不吃内联例外，所以不写 style="…"，动态位置走 CSSOM。 */
(function () {
  "use strict";

  var ORDER = ["object", "when", "area", "mute"];
  var NAMES = { object: "重点关注事件", when: "监控时间", area: "检测区域", mute: "勿扰事件" };
  var MARK = { object: "①", when: "②", area: "③", mute: "④" };
  var WEEK = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"];

  /* 接真接口那天：把这一行换成 newReal()，mock.js 整文件删掉。 */
  var backend = window.MockBackend;

  var $ = function (id) { return document.getElementById(id); };
  var chat = $("chat"), input = $("input"), btnSend = $("btnSend");
  var last = null, busy = false, drawn = false;

  function el(tag, cls, txt) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (txt != null) n.textContent = txt;
    return n;
  }

  /* ---------- 气泡 ---------- */
  function me(text) {
    var w = el("div", "msg me"), b = el("div", "bub", text);
    w.appendChild(b); chat.appendChild(w); scroll();
  }
  function step(text) { chat.appendChild(el("div", "step", text)); scroll(); }
  function trace(line) {
    var w = el("div", "trace");
    w.appendChild(document.createTextNode("✓ "));
    var b = el("b", null, line.name + "已确定");
    w.appendChild(b);
    w.appendChild(document.createTextNode("：" + line.value));
    chat.appendChild(w); scroll();
  }

  function aiCard(p) {
    var w = el("div", "msg ai");
    w.appendChild(el("div", "ava", "AI"));
    var bub = el("div", "bub");
    w.appendChild(bub); chat.appendChild(w);

    if (p.status === "saved") { renderSaved(p, bub); scroll(); return; }
    if (p.status === "stopped") { bub.appendChild(el("div", "card-q", p.reply)); scroll(); return; }
    if (p.status === "pending_confirm") { renderFinal(p, bub); scroll(); return; }
    if (p.card === "split") { renderSplit(p, bub); scroll(); return; }
    if (p.card === "labels") { renderLabels(p, bub); scroll(); return; }

    var k = p.slot;
    var hd = el("div", "card-hd");
    if (k) hd.appendChild(el("div", "card-no", String(ORDER.indexOf(k) + 1)));
    hd.appendChild(el("div", "card-tt", NAMES[k] || "规则"));
    hd.appendChild(el("div", "card-tag" + (p.mode === "confirm" ? "" : ""),
                      p.mode === "confirm" ? "请确认" : "待确认"));
    bub.appendChild(hd);

    if (p.note) bub.appendChild(el("div", "note", p.note));
    if (k === "area") { bub.appendChild(el("div", "card-q", p.clarify.question)); renderShot(p, bub); }
    else bub.appendChild(el("div", "card-q", p.clarify.question));

    if (p.mode === "confirm") renderConfirm(p, bub);
    else renderAsk(p, bub);
    scroll();
  }

  /* ---------- 前置：多标签识别 ---------- */
  function renderSplit(p, host) {
    var hd = el("div", "card-hd");
    hd.appendChild(el("div", "card-tt", "多标签识别"));
    hd.appendChild(el("div", "card-tag done", "已识别"));
    host.appendChild(hd);
    host.appendChild(el("div", "card-q", p.clarify.question));
    if (p.clarify.explain) host.appendChild(el("div", "ref", p.clarify.explain));
    host.appendChild(el("div", "card-q", p.clarify.ask));
    var row = el("div", "row");
    p.clarify.options.forEach(function (v, i) {
      row.appendChild(btn(v, "chip" + (i ? "" : " on"), function () { act(v, { action: "split", value: v }); }));
    });
    host.appendChild(row);
  }

  /* ---------- 逐标签卡：每标签各绑区域，时段整条规则共用一份 ---------- */
  function renderLabels(p, host) {
    var hd = el("div", "card-hd");
    hd.appendChild(el("div", "card-no", "1"));
    hd.appendChild(el("div", "card-tt", p.mode === "confirm" ? "多标签 · 二次确认" : "多标签统一确认"));
    hd.appendChild(el("div", "card-tag", p.mode === "confirm" ? "请确认" : "待确认"));
    host.appendChild(hd);
    host.appendChild(el("div", "card-q", p.clarify.question));

    p.labels.forEach(function (l, i) {
      var c = el("div", "lcard");
      var t = el("div", "lhd");
      t.appendChild(el("span", "ltag", "标签" + "①②③④"[i]));
      t.appendChild(el("b", "lname", l.word));
      t.appendChild(el("span", "lbadge", l.type === "mute" ? "勿扰事件" : "重点事件"));
      c.appendChild(t);
      c.appendChild(regionPicker(l, i, p));
      host.appendChild(c);
    });

    var sc = el("div", "lcard");
    var sr = el("div", "lrow");
    sr.appendChild(el("span", "lkey", "监控时段"));
    sr.appendChild(el("span", "lval", p.time || "全天"));
    sr.appendChild(timeEditor(p));
    sc.appendChild(sr);
    host.appendChild(sc);

    var row = el("div", "row");
    if (p.mode === "confirm") {
      row.appendChild(btn("是，确认", "chip on", function () { act("是，确认", { action: "confirm_slot", slot: "labels" }); }));
      row.appendChild(btn("返回修改", "chip", function () { act("返回修改", { action: "back_labels" }); }));
    } else {
      row.appendChild(btn("统一确认", "chip on", function () { act("统一确认", { action: "confirm_labels" }); }));
      row.appendChild(btn("+ 添加标签", "chip", function () { act("添加标签", { action: "addlabel" }); }));
    }
    host.appendChild(row);
    if (p.clarify.hint) host.appendChild(el("div", "ref", p.clarify.hint));
    else host.appendChild(el("div", "hint", "以上 " + p.labels.length + " 个标签合并为一条规则；点区域名换那一块，不选就是整张画面。"));
  }

  function regionPicker(l, i, p) {
    var r = el("div", "lrow");
    r.appendChild(el("span", "lkey", "检测区域"));
    var chips = el("div", "row");
    p.regions.forEach(function (b) {
      var on = l.regions.indexOf(b.name) >= 0;
      var c = el("button", "chip sm" + (on ? " on" : ""), b.name + (on ? " ×" : ""));
      c.type = "button";
      c.addEventListener("click", function () {
        act(b.name, { action: "label", index: i, field: "regions", value: on ? "整张画面" : b.name });
      });
      chips.appendChild(c);
    });
    r.appendChild(chips);
    return r;
  }

  function timeEditor(p) {
    var wrap = el("span", "editor");
    var open = btn("改", "chip sm ghost", function () {
      var box = el("span", "otherin inline");
      var inp = el("input"); inp.type = "text"; inp.placeholder = "比如 18点到21点，或 全天";
      var okb = el("button", "chip sm", "确定"); okb.type = "button";
      okb.addEventListener("click", function () {
        if (!inp.value.trim()) return;
        act(inp.value.trim(), { action: "unifytime", value: inp.value.trim() });
      });
      box.append(inp, okb);
      wrap.replaceChild(box, open);
      inp.focus();
    });
    wrap.appendChild(open);
    return wrap;
  }

  /* ---------- 监控时间那一屏：两段一组，逐段可删 ---------- */
  function renderWhenGroup(p, host) {
    var t = p.time || { ranges: [], days: [] };
    host.appendChild(el("div", "optlab", "① 监控时段（可多段，逐段生效）"));
    var r1 = el("div", "row");
    t.ranges.forEach(function (w, i) {
      var c = el("button", "chip on", (i + 1) + " " + w.start + "-" + w.end + " ×");
      c.type = "button";
      c.addEventListener("click", function () { act("去掉 " + w.start + "-" + w.end, { action: "time", del: i }); });
      r1.appendChild(c);
    });
    var add = el("span", "editor");
    var addb = btn("+ 添加时间段", "chip", function () {
      var box = el("span", "otherin inline");
      var inp = el("input"); inp.type = "text"; inp.placeholder = "比如 22点到23点30";
      var okb = el("button", "chip sm", "确定"); okb.type = "button";
      okb.addEventListener("click", function () {
        if (!inp.value.trim()) return;
        act(inp.value.trim(), { action: "time", add: inp.value.trim() });
      });
      box.append(inp, okb);
      add.replaceChild(box, addb);
      inp.focus();
    });
    add.appendChild(addb);
    r1.appendChild(add);
    host.appendChild(r1);
    if (t.overflow) host.appendChild(el("div", "note", "一条规则最多三段，多出来的那段没存下来。要更多段请另建一条规则。"));

    host.appendChild(el("div", "optlab", "② 重复周期（可多选，不选 = 每天）"));
    var r2 = el("div", "row");
    WEEK.forEach(function (d, i) {
      var on = t.days.indexOf(d) >= 0;
      var c = el("button", "chip sm" + (on ? " on" : ""), "一二三四五六日"[i]);
      c.type = "button";
      c.title = d;
      c.addEventListener("click", function () { act(d, { action: "time", day: d }); });
      r2.appendChild(c);
    });
    host.appendChild(r2);
  }

  /* ---------- 候选那一屏 ---------- */
  function renderAsk(p, host) {
    var k = p.slot;
    if (k === "object" && p.config.count) host.appendChild(countRow(p, k));
    var row = el("div", "row");
    if (k === "when" && p.time) renderWhenGroup(p, host);
    /* 现值先亮成已选那颗（原型上「人员翻越围栏 ✓推荐」就是它），备选跟在后面 */
    var cur = k === "object" ? p.config.focus_events : (k === "mute" ? p.config.mute_events : []);
    cur.forEach(function (v) {
      var c = el("button", "chip on rec", v); c.type = "button";
      c.addEventListener("click", function () { act("「" + v + "」", { action: "pick", slot: k, value: v }); });
      row.appendChild(c);
    });
    (k === "area" ? [] : (p.clarify.options || [])).forEach(function (v, i) {
      var on = cur.indexOf(v) >= 0;
      var c = el("button", "chip" + (on ? " on" : "") + (!cur.length && i === 0 && k === "object" ? " rec" : ""), v);
      c.type = "button";
      c.addEventListener("click", function () { act("「" + v + "」", { action: "pick", slot: k, value: v }); });
      row.appendChild(c);
    });
    row.appendChild(otherChip(k));
    host.appendChild(row);

    var foot = el("div", "row");
    foot.appendChild(btn("确定", "chip", function () {
      act("确定", { action: "confirm_slot", slot: k });
    }));
    host.appendChild(foot);
    host.appendChild(el("div", "hint", "点候选只改这一格；不改就点「确定」，不用重说整句。"));
  }

  function countRow(p) {
    var wrap = el("div");
    wrap.appendChild(el("div", "optlab", "这一条按几个算（原话没给准数时先按默认）"));
    var row = el("div", "row");
    [3, 5, 8].forEach(function (n) {
      var c = el("button", "chip sm" + (p.config.count && p.config.count.need === n ? " on" : ""), n + " 个及以上");
      c.type = "button";
      c.addEventListener("click", function () { act("超过 " + n + " 个", { action: "say" }); });
      row.appendChild(c);
    });
    wrap.appendChild(row);
    return wrap;
  }

  function otherChip(k) {
    var c = el("button", "chip", "其他");
    c.type = "button";
    c.addEventListener("click", function () {
      var box = el("div", "otherin");
      var i = el("input"); i.type = "text";
      i.placeholder = { object: "直接说要盯什么，比如「有人靠近电瓶车」", when: "直接说几点到几点",
                        area: "直接说管哪一处，比如「车库」", mute: "直接说哪些不要提醒" }[k] || "";
      var okb = el("button", "chip sm", "确定"); okb.type = "button";
      var cb = el("button", "chip sm ghost", "取消"); cb.type = "button";
      okb.addEventListener("click", function () { if (i.value.trim()) act(i.value.trim(), { action: "say" }); });
      cb.addEventListener("click", function () { box.remove(); });
      i.addEventListener("keydown", function (e) { if (e.key === "Enter" && i.value.trim()) act(i.value.trim(), { action: "say" }); });
      box.append(i, okb, cb);
      c.parentNode.replaceChild(box, c);
      i.focus();
    });
    return c;
  }

  /* ---------- 二次确认那一屏 ---------- */
  function renderConfirm(p, host) {
    var k = p.slot;
    var row = el("div", "row");
    row.appendChild(btn("是，确定", "chip on", function () {
      act("是，确定", { action: "confirm_slot", slot: k });
    }));
    row.appendChild(btn("返回修改", "chip", function () {
      act("返回修改", { action: "back", slot: k });
    }));
    if (k === "when") row.appendChild(btn("全天", "chip", function () {
      act("全天", { action: "pick", slot: k, value: "全天" });
    }));
    if (k === "area") row.appendChild(btn("回画面改", "chip", function () {
      act("返回修改", { action: "back", slot: k });
    }));
    host.appendChild(row);
    host.appendChild(el("div", "hint", "这一屏打一句字：只说这一格的，就地改；牵到别的格，整轮重跑。"));
  }

  /* ---------- 区域画面 ---------- */
  function renderShot(p, host) {
    var shot = el("div", "shot");
    shot.appendChild(el("div", "stamp", "模拟画面 · 接真接口后放门户样张或你上传的图"));
    (p.regions || []).forEach(function (b) {
      var box = el("div", "rbox" + (b.on ? " on" : ""));
      box.style.left = b.x + "%"; box.style.top = b.y + "%";
      box.style.width = b.w + "%"; box.style.height = b.h + "%";
      box.appendChild(el("span", "tag", b.name + (b.on ? " ✓" : " 候选")));
      box.addEventListener("click", function (e) {
        e.stopPropagation();
        b.on = !b.on;
        act(b.name + (b.on ? " 要盯" : " 不盯"), { action: "regions", blocks: p.regions });
      });
      shot.appendChild(box);
    });
    host.appendChild(shot);

    var lg = el("div", "legend");
    lg.appendChild(document.createTextNode("图例"));
    var i1 = el("i", "sel"), i2 = el("i", "cand");
    lg.append(i1, document.createTextNode("已选"), i2, document.createTextNode("候选"));
    host.appendChild(lg);

    var row = el("div", "row");
    row.appendChild(btn("全不选（整张画面）", "chip sm", function () {
      p.regions.forEach(function (b) { b.on = false; });
      act("全不选（整张画面）", { action: "regions", blocks: p.regions });
    }));
    row.appendChild(btn("重新识别候选区域", "chip sm", function () {
      if (!window.confirm("这一颗要重认一次，约 5 秒；已绑的 "
        + p.regions.filter(function (b) { return b.on; }).length + " 块会被换掉。继续？")) return;
      p.regions.forEach(function (b) { b.on = false; });
      act("重新识别候选区域", { action: "regions", blocks: p.regions, rerecognize: true });
    }));
    row.appendChild(btn("前往手动画框", "chip sm", function () { enableDraw(shot, p); }));
    host.appendChild(row);
    host.appendChild(el("div", "hint", drawn ? "在画面上按住拉一个框，松手就并进这一条。"
                                             : "点框 = 选/不选；拉框要先点「前往手动画框」。"));
  }

  function enableDraw(shot, p) {
    drawn = true;
    var start = null, ghost = null;
    shot.addEventListener("pointerdown", function (e) {
      var r = shot.getBoundingClientRect();
      start = { x: (e.clientX - r.left) / r.width * 100, y: (e.clientY - r.top) / r.height * 100 };
      ghost = el("div", "rbox on");
      ghost.style.left = start.x + "%"; ghost.style.top = start.y + "%";
      ghost.style.width = "0%"; ghost.style.height = "0%";
      shot.appendChild(ghost);
    });
    shot.addEventListener("pointermove", function (e) {
      if (!start || !ghost) return;
      var r = shot.getBoundingClientRect();
      var cx = (e.clientX - r.left) / r.width * 100, cy = (e.clientY - r.top) / r.height * 100;
      ghost.style.left = Math.min(start.x, cx) + "%"; ghost.style.top = Math.min(start.y, cy) + "%";
      ghost.style.width = Math.abs(cx - start.x) + "%"; ghost.style.height = Math.abs(cy - start.y) + "%";
    });
    shot.addEventListener("pointerup", function (e) {
      if (!start || !ghost) return;
      var w = parseFloat(ghost.style.width), h = parseFloat(ghost.style.height);
      var x = parseFloat(ghost.style.left), y = parseFloat(ghost.style.top);
      ghost.remove(); start = null; ghost = null;
      if (w < 4 || h < 4) return;
      p.regions.push({ name: "自定义区域" + (p.regions.length - 3), x: x, y: y, w: w, h: h, on: true });
      act("我圈了一块新的", { action: "regions", blocks: p.regions });
    });
  }

  /* ---------- 末屏 ---------- */
  function renderFinal(p, host) {
    var hd = el("div", "card-hd");
    hd.appendChild(el("div", "card-tt", "规则汇总确认"));
    hd.appendChild(el("div", "card-tag final", "最终确认"));
    host.appendChild(hd);
    host.appendChild(el("div", "card-q", p.reply));
    if (p.note) host.appendChild(el("div", "note", p.note));

    var tbl = el("div", "tbl");
    p.rows.forEach(function (r) {
      var tr = el("div", "tr" + (r[1] === "未设置" || r[1] === "无" || r[1] === "整张画面" ? " dim" : ""));
      tr.appendChild(el("th", null, r[0]));
      tr.appendChild(el("td", null, r[1]));
      tbl.appendChild(tr);
    });
    var nf = p.notify || {};
    tbl.appendChild(row2("通知方式", (nf.channels || []).join("、") || "未设置"));
    tbl.appendChild(row2("推送对象", nf.target === "self" ? "我（App 推送）" : (nf.target || "未设置")));
    tbl.appendChild(row2("抓图张数", nf.snapshots ? nf.snapshots + " 张" : "未设置"));
    host.appendChild(tbl);

    host.appendChild(el("div", "optlab", "通知方式可改（我方只存标识，实际发不发由贵方）"));
    var nrow = el("div", "row");
    [["app_push", "App 推送"], ["sms", "推送 + 短信"], ["phone", "推送 + 电话提醒"], ["inbox", "仅站内消息"]]
      .forEach(function (c) {
        var on = (nf.channels || []).indexOf(c[0]) >= 0;
        var b = el("button", "chip sm" + (on ? " on" : ""), c[1]); b.type = "button";
        b.addEventListener("click", function () {
          var got = (nf.channels || []).slice();
          if (got.indexOf(c[0]) >= 0) got = got.filter(function (x) { return x !== c[0]; });
          else got.push(c[0]);
          act(c[1], { action: "notify", notify: Object.assign({}, nf, { channels: got, target: "self" }) });
        });
        nrow.appendChild(b);
      });
    host.appendChild(nrow);

    var foot = el("div", "row");
    foot.appendChild(btn("返回修改", "chip", function () {
      act("我要改事件", { action: "back", slot: "object" });
    }));
    foot.appendChild(btn("确认并保存", "chip on", function () {
      act("确认并保存", { action: "confirm" });
    }));
    host.appendChild(foot);
    host.appendChild(el("div", "hint", "保存只落我方草稿：宏视那个写库接口 §7.1 还没拿到。"));
  }
  function row2(k, v) {
    var tr = el("div", "tr" + (v === "未设置" ? " dim" : ""));
    tr.appendChild(el("th", null, k)); tr.appendChild(el("td", null, v));
    return tr;
  }

  function renderSaved(p, host) {
    var hd = el("div", "card-hd");
    hd.appendChild(el("div", "card-tt", "已保存"));
    hd.appendChild(el("div", "card-tag done", "完成"));
    host.appendChild(hd);
    host.appendChild(el("div", "card-q", p.reply));
    var row = el("div", "row");
    row.appendChild(btn("再设一条", "chip", function () { restart(); }));
    host.appendChild(row);
  }

  function btn(text, cls, fn) {
    var b = el("button", cls, text); b.type = "button";
    b.addEventListener("click", fn);
    return b;
  }
  function scroll() { chat.scrollTop = chat.scrollHeight; }

  /* 上一屏的按钮要当场作废：留着的话往上翻一下就能把状态点乱（旧「确定」再发一次，
     后端会把它当成对当前那一格的确认）。 */
  function retire() {
    chat.querySelectorAll(".bub .chip:not(.ghost)").forEach(function (b) { b.disabled = true; });
    chat.querySelectorAll(".bub .otherin").forEach(function (n) { n.remove(); });
  }

  /* ---------- 送一句出去 ---------- */
  var turns = 0, seenTrace = {};
  function act(shown, opt) {
    if (busy) return;
    busy = true; btnSend.disabled = true;
    var prev = last;
    me(shown);
    Promise.resolve(backend.send(opt.action === "say" ? shown : "", opt)).then(function (p) {
      retire();
      /* 轮次页面自己数：后端对客报文里不带我方进度记号。同一格那两屏（候选屏 → 二次确认屏）
         算一轮，就地改也不算 —— 计的是「说过几句」，不是「点了几下」。 */
      var counted = prev ? (p.slot && p.slot !== prev.slot) : true;
      if (p.status === "pending_confirm" || p.status === "saved") counted = false;
      if (counted) turns += 1;
      var changed = p.slot && (!last || last.slot !== p.slot || p.mode !== last.mode);
      if (changed && p.status === "clarify") {
        step("步骤 " + (ORDER.indexOf(p.slot) + 1) + "/" + (p.slot_total || ORDER.length)
             + " · " + NAMES[p.slot] + (p.mode === "confirm" ? "（二次确认）" : "（多回合）"));
      }
      (p.settled || []).forEach(function (line) {
        if (seenTrace[line.kind]) return;
        seenTrace[line.kind] = true;
        trace(line);
      });
      last = p;
      aiCard(p);
      $("turns").textContent = "轮次 " + turns + "/8";
    }).catch(function (e) {
      var w = el("div", "msg ai"), b = el("div", "bub");
      b.appendChild(el("div", "err", "这一屏没出来：" + (e && e.message || e)));
      w.appendChild(el("div", "ava", "AI")); w.appendChild(b); chat.appendChild(w); scroll();
    }).then(function () { busy = false; btnSend.disabled = false; input.focus(); });
  }

  function restart() {
    backend.reset && backend.reset();
    chat.innerHTML = ""; last = null; turns = 0; seenTrace = {}; drawn = false;
    $("turns").textContent = "轮次 0/8";
    greet();
  }
  function greet() {
    var w = el("div", "msg ai"), b = el("div", "bub");
    b.appendChild(el("div", "card-q", "说一句你要的告警规则就行，比如「早上门口有人翻围栏就通知我」。"
      + "这一版是模拟流程，逐格屏、二次确认、留痕、区域框、末屏都在；接真接口只换 backend 那一行。"));
    w.appendChild(el("div", "ava", "AI")); w.appendChild(b); chat.appendChild(w);
  }

  btnSend.addEventListener("click", function () {
    var t = input.value.trim(); if (!t) return;
    input.value = ""; act(t, { action: "say" });
  });
  input.addEventListener("keydown", function (e) {
    if (e.key === "Enter") { var t = input.value.trim(); if (t) { input.value = ""; act(t, { action: "say" }); } }
  });
  $("btnRestart").addEventListener("click", restart);

  greet();
})();
