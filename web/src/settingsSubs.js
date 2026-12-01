// 「设置」这一级下面的二级菜单清单，以及配置项那一屏的分组判据。
//
// 为什么抽成纯数据模块：外壳拿这份清单画导航条，SettingsPage 拿同一份选要渲染的屏。
// 两边各写一份的话，「条上有个点得开的名字、进去是一屏空白」是迟早的事 ——
// 那种分叉只有浏览器走查能撞见，而这里三条判据 node 就能断言（web/tabs_smoke.mjs）。
//
// 一屏一件事是这份清单的存在理由：以前这五件事（配置项、大模型、租户与密钥、后台口令、
// 配置自检）叠在同一屏，实测 10,660px 高 ≈ 13.8 个视口，「租户的维护界面在哪」在界面上问不出来。

export const SETTINGS_SUBS = [
  {
    key: "config",
    label: "配置项",
    hint: "每一项现在吃的是 DB 覆盖、环境变量还是代码默认；热生效的改完就生效，冷项要重启",
  },
  {
    key: "tenantcfg",
    label: "租户参数",
    hint: "一家一格：模型档位与钥匙、回调地址与验签、判据与事件清单。没填的跟平台那一份，填了只影响这一家",
  },
  {
    key: "models",
    label: "大模型",
    hint: "登记有哪些模型可选、每个认不认思考开关；档位框的候选和「谁正在用」都从这一屏来",
  },
  {
    key: "tenants",
    label: "租户与密钥",
    hint: "登记调用方、发钥匙、看这一家的账：谁调的、调的哪个方法、量多大",
  },
  {
    key: "passcode",
    label: "登录账号",
    hint: "超级管理员有哪几个登录名、各自改密码或停用；「登录中的设备」也在这屏踢人。" +
      "各家租户自己的登录名在「租户与密钥」那一屏",
  },
  {
    key: "check",
    label: "配置自检",
    hint: "当前进程实际读到的配置来源、任务库、运行时 —— 排查「改过了怎么没生效」从这屏开始",
  },
];

/**
 * 二级菜单里当前那一格：地址栏上那一段（可以是不认识的、老的、只写了半截的）落回第一格。
 * 外壳画条和那一屏选内容都走这一条判据 —— 分开写就会有一个「条上点得开、进去是一屏空白」。
 * @param subs 这一级的清单；@param key 地址栏上第二段，空串 = 没写
 */
export function pickSub(subs, key) {
  const list = subs || [];
  return list.find((s) => s.key === key) || list[0] || null;
}


// —— 配置项那一屏的分组 ——
// 组的清单和顺序都来自后端 `by_group`，前端一个字都不写死：加一组配置或改组名，
// 这一屏自己就多一格/换一个名字，不用回来改这里（写死清单的老毛病在提示词那层修过一轮）。

/** @param groups 后端 `by_group`；@param wanted 地址栏上那一段（可以是不认识的名字） */
export function configGroupView(groups, wanted) {
  const keys = Object.keys(groups || {});
  return { keys, active: keys.includes(wanted) ? wanted : keys[0] || "" };
}

/**
 * 分组的深链：第一组不写进 URL，链接才短，也和编排台那一屏同一套写法。
 * @param keep `{base, tenant}`：base = 这一屏的 hash（默认「配置项」那屏），
 *             tenant = 「租户参数」那一屏要一起带住的号 —— 不带的话，切一下分组
 *             地址栏就变成「平台那一份」，人还以为这一家被改过了。
 */
export function buildConfigHash(group, firstKey, keep) {
  const base = (keep && keep.base) || "#/settings/config";
  const q = new URLSearchParams();
  if (keep && keep.tenant) q.set("tenant", keep.tenant);
  if (group && group !== firstKey) q.set("group", group);
  const s = q.toString();
  return s ? `${base}?${s}` : base;
}
