import SettingsCheck from "./SettingsCheck.jsx";
import SettingsConfig from "./SettingsConfig.jsx";
import SettingsPasscode from "./SettingsPasscode.jsx";
import TenantConfig from "./TenantConfig.jsx";
import ModelsPanel from "../ModelsPanel.jsx";
import TenantsPanel from "../TenantsPanel.jsx";
import { C } from "../ui.jsx";
import { SETTINGS_SUBS, pickSub } from "../settingsSubs.js";

// 「设置」这一级只管一件事：按二级菜单选中那一格，把对应的屏摆出来，外面套统一的滚动容器。
// 每屏各自一个文件，一屏一件事；清单和文案在 web/src/settingsSubs.js —— 导航条由外壳画、
// 选屏在这里，两边读同一份、走同一条 pickSub 判据，不会出现「条上有个点得开的名字，进去是一屏空白」。
export default function SettingsPage({ sub }) {
  const key = (pickSub(SETTINGS_SUBS, sub) || {}).key;
  return (
    <div style={{ padding: 16, overflow: "auto", height: "100%", background: C.bg }}>
      {key === "config" && <SettingsConfig />}
      {key === "tenantcfg" && <TenantConfig />}
      {key === "models" && <ModelsPanel />}
      {key === "tenants" && <TenantsPanel />}
      {key === "passcode" && <SettingsPasscode />}
      {key === "check" && <SettingsCheck />}
    </div>
  );
}
