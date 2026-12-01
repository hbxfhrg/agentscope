// 菜单按角色与功能位收窄的判据（外壳拿它画导航，tabs_smoke 拿它逐条断言）。
//
// 为什么抽成纯函数：这一层判的是「哪一格画得出来、点进去有没有东西」，全部输入都在参数里
// （角色、被勾的入口、一级清单），没有一处要 DOM 或接口。留在 Shell 的 render 里就只能靠
// 浏览器走查覆盖，而它最容易错的两种情形恰好都是「界面画了个点了没用的东西」：
// 放开一级却没收二级（租户进「设置」撞 403），以及位被关掉后人还停在那一屏（留一屏空白）。
//
// 收权不在这里。这里只是不画；真正的门在服务端（`api/_auth.require_feature` 与
// `require_superadmin`），直接敲地址或 curl 照样拦得住。

/** 超管专属的那几格：租户要看得见的，只能是功能位明确开放的那几格。 */
export const NAV_ADMIN_ONLY = ["#/run", "#/edit", "#/sim", "#/asr", "#/settings"];

/**
 * 一级清单按角色收窄，每一格的二级清单也跟着收窄。
 *
 * 入口写在哪一级就放开哪一级：
 * - `#/sim`（一级）被勾 → 整格开放；
 * - `#/settings/tenantcfg`（二级）被勾 → 「设置」那一格出现，但 subs 只剩「租户参数」一屏，
 *   配置项 / 大模型 / 租户与密钥 / 登录账号 / 配置自检那五屏既不画也不渲染。
 *
 * @param role "admin"（超管，全放开）或 "tenant"（那家的账号）
 * @param entries 被开放入口的 hash 清单：后端 features 里那份 `entry`，前端不写死 key
 * @param items 一级导航清单（`Shell.jsx` 的 NAV，带 label / hint / subs）
 * @returns 收窄后的同级清单；`subs` 是这一格点得开的那几屏
 */
export function navView(role, entries, items) {
  const granted = new Set(entries || []);
  const tenant = role === "tenant";
  return (items || []).filter((n) => {
    if (!tenant) return true;
    const topGranted = granted.has(n.hash);
    if (!NAV_ADMIN_ONLY.includes(n.hash) || topGranted) return true;
    // 超管专属那一格：只有当某个二级入口被勾中，它才出现
    return (n.subs || []).some((s) => granted.has(`${n.hash}/${s.key}`));
  }).map((n) => {
    const all = n.subs || [];
    if (!tenant || !all.length || granted.has(n.hash)) return { ...n, subs: all };
    return { ...n, subs: all.filter((s) => granted.has(`${n.hash}/${s.key}`)) };
  });
}
