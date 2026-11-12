// hash 路由的读写：`#/edit` 之外还能带查询串 `#/edit?type=tag_extract&tab=prompt`。
//
// 为什么要收成一个模块：写侧在编排台（切流程、切大页签都要改地址栏），读侧在外壳
// （算当前路由）和编排台（首屏开哪条流程、停在哪个页签）。以前 `currentRoute()` 是
// 拿整个 hash 和导航项做全等比较的，只要 hash 上挂了 ?type=… 就认不出来、把人踢回
// #/run —— 深链的坑正好埋在那一句上，所以拆分这件事只写一次，两边共用。

/** 把 `#/edit?type=x&tab=prompt` 拆成 `{route:"#/edit", params:{type:"x", tab:"prompt"}}`。 */
export function parseHash(hash) {
  const raw = String(hash || "");
  const qi = raw.indexOf("?");
  const route = (qi < 0 ? raw : raw.slice(0, qi)) || "";
  const params = {};
  if (qi >= 0) {
    for (const [k, v] of new URLSearchParams(raw.slice(qi + 1))) params[k] = v;
  }
  return { route, params };
}

/** 编排台那一屏的地址：流程 + 页签。流程图是默认态，不写进 URL，链接才短。 */
export function buildEditHash(type, tab) {
  const params = new URLSearchParams();
  if (type) params.set("type", type);
  // 只有默认那一格不写进 URL。以前是「等于 prompt 才写」，加页签的人得记得回来改这一行
  // —— 新页签（参数配置 / 接口示例）会静默地开不到同一屏：地址栏还是那张流程图。
  if (tab && tab !== "flow") params.set("tab", tab);
  const q = params.toString();
  return q ? `#/edit?${q}` : "#/edit";
}

/**
 * 外壳那两级导航：一级是模块（`#/settings`），二级是模块里的一屏（`#/settings/tenants`）。
 *
 * 只认路径上的第二段，查询串交给 parseHash 先摘掉，所以 `#/settings/tenants?x=1` 和
 * `#/edit?type=tag_extract&tab=prompt` 走的是同一条拆法：后者只有一段，sub 就是空串。
 * @returns {{top: string, sub: string, params: Object}}
 */
export function parseNav(hash) {
  const { route, params } = parseHash(hash);
  const seg = route.replace(/^#\/?/, "").split("/").filter(Boolean);
  return {
    top: seg.length ? `#/${seg[0]}` : "",
    sub: seg.slice(1).join("/"),
    params,
  };
}

/** 拼一级的链接：没有二级时不带那个斜杠，`#/settings` 这种老地址继续有效。 */
export function buildNav(top, sub) {
  return sub && top ? `${top}/${sub}` : top;
}

