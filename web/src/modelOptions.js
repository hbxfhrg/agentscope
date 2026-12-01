// 模型档位那两处下拉的候选判据。从 JSX 里抽出来是为了能用 node 直接断言
// （web/tabs_smoke.mjs）：「当前值不在清单里」「停用的行」「清单还没回来」这三种情形
// 各自该显示什么，靠浏览器一条条点太贵，而它们正是最容易写错成「看着像没配」的地方。
//
// 数据来自后端 GET /api/flow/config/models：前端不写死任何模型名，也不写死 key→中文
// 的映射（purpose_label / thinking_label 由后端随每一行给），清单加减一次页面就跟上。

/** 下拉里那一格「自己填一个名字」的值。清单是候选不是闸门，所以这一格永远在。 */
export const CUSTOM = "__custom__";

export function optionLabel(c) {
  const bits = [
    c.label,
    c.purpose_label,
    c.status === "disabled" ? "已停用" : "",
    c.registered ? "" : "未登记",
  ].filter(Boolean);
  return bits.length ? `${c.name}（${bits.join(" · ")}）` : c.name;
}

/**
 * @param choices    后端候选清单；还没回来时传 null
 * @param current    这一格现在的值（可能是清单里没有的名字）
 * @param emptyLabel 留空那一格的说法：两处调用点的回落链不一样，由调用方给
 */
export function modelOptions(choices, current, emptyLabel) {
  const opts = [{ value: "", label: emptyLabel || "留空（跟随默认）", kind: "empty" }];
  const seen = new Set();
  for (const c of choices || []) {
    if (!c || !c.name || seen.has(c.name)) continue;
    seen.add(c.name);
    opts.push({
      value: c.name,
      label: optionLabel(c),
      kind: c.registered ? "registered" : "inuse",
      meta: c,
    });
  }
  const cur = (current || "").trim();
  // 当前值不在清单里时补一格，否则 select 会显示成第一格（留空）—— 看起来像没配，
  // 实际是配了一个清单外的名字。这一格必须留着，人才看得见自己现在吃的是哪一档。
  if (cur && !seen.has(cur)) {
    opts.push({ value: cur, label: `${cur}（不在清单里，当前正用着）`, kind: "current" });
  }
  opts.push({ value: CUSTOM, label: "自己填一个名字…", kind: "custom" });
  return opts;
}

export function metaOf(choices, name) {
  const cur = (name || "").trim();
  return (choices || []).find((c) => c.name === cur) || null;
}

/** 选中之后那一行小字：这一档的用途、认不认思考、停没停用。 */
export function modelHint(choices, current, unknownHint) {
  // 清单还没回来时别说话：那时说「不在清单里」是拿未知当事实。
  if (!choices) return "";
  const cur = (current || "").trim();
  if (!cur) return "";
  const m = metaOf(choices, cur);
  if (!m) {
    return (
      unknownHint ||
      "这个名字还没登记：认不认思考开关由代码按模型族判。去「设置 → 大模型」登记一次就能写明。"
    );
  }
  return [
    m.purpose_label,
    m.thinking_label,
    m.status === "disabled" ? "已停用（仍会照发，只是不在推荐位）" : "",
    // 租户那一屏（调用方给了 unknownHint）不写这句：他们那份清单本来就只含候选，
    // 「去登记一行」既不是他们能办的事，也和清单里这一行自相矛盾。
    m.registered || unknownHint ? "" : "还没登记，点「设置 → 大模型」补一行",
  ].filter(Boolean).join(" · ");
}