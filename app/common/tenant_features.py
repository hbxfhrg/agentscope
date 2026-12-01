# -*- coding: utf-8 -*-
"""租户功能位：哪一家能用控制台的哪一格。

为什么要有这一层
----------------
后台的菜单原先只分两种人：超管（全部）和租户管理员（只有任务运维中心）。这条线是硬编码在
``web/src/Shell.jsx`` 的 ``NAV_ADMIN_ONLY`` 里的，于是「让宏视自己看一眼模拟页」这种要求
只能变成一个全局开关（所有家一起放开）或者改代码发版。功能位把它变成**一列数据 + 一格勾**：
加一格功能只在这份注册表里添一条，不动表结构、不动菜单代码。

存的形状
--------
落在 ``flow_tenants.capabilities`` 一列上，逗号分隔（``"sim"``、``"sim,upload"``），空串 =
一格都没开。刻意不用 JSON：这一列唯一的读法是「某个位在不在里面」，一次 ``split`` 就够，
而 JSON 会让「这一家开了哪些」在库里一眼看不穿。

收权在哪儿
----------
**在服务端**（``api/_auth.require_feature``），不在这里 —— 这里只是判据与给界面看的那份清单。
只在前端藏菜单不算收权：直接敲 ``#/sim`` 或 curl 那五个口照样打得到，那是上一轮跨家读
同一个毛病（菜单是给人看的，门得自己会关）。
"""
from __future__ import annotations

from typing import Any

#: 功能位注册表。``paths`` 是这一格要用的接口前缀 —— 收权按它判，不靠猜页面。
#: 加一位的规矩：这里添一条 + 那几个口挂 ``Depends(require_feature("<key>"))`` + 前端那一格
#: 菜单从 ``NAV_FEATURES`` 里读，不写死路径。
FEATURES: dict[str, dict[str, Any]] = {
    "sim": {
        "label": "AI 值守模拟",
        "hint": ("在浏览器里说需求 → 确认配置 → 推一条设备报警，整条链真跑一遍。"
                 "这一格**真打大模型与视觉模型**，起的任务按这家归属、计入这家的用量"),
        "entry": "#/sim",
        "paths": ("/api/ai/sim", "/api/ai/intent", "/api/ai/recognize", "/api/upload"),
    },
    "tenantcfg": {
        "label": "租户参数",
        "hint": ("这一家自己能改的那 24 格：模型档位与模型侧钥匙、回调地址与验签密钥、"
                 "判据阈值与事件清单。只影响这一家，没填的跟平台那一份；"
                 "改错了也只会把自己那一家改坏，碰不到别家"),
        # 二级入口：勾了这一位，「设置」那一格里只多出「租户参数」这一屏，
        # 配置项 / 大模型 / 租户与密钥 / 登录账号 / 配置自检那四屏照旧不画、点进去也不渲染。
        "entry": "#/settings/tenantcfg",
        "paths": ("/api/admin/tenant/self",),
    },
}


def clean(value: Any) -> str:
    """把界面传来的位串规范成注册表认识的形状：去空白、去重、按注册表顺序排、未知位丢掉。

    未知位**静默丢掉而不是报错**这一条是想清楚的：位是从界面勾出来的，勾错一格不该让整次
    保存失败；但也不能留着 —— 留着就等于库里躺着一行「代码根本不认识的权限」，哪天这个 key
    被复用成别的意思，那一行就自己活了。
    """
    raw = {p.strip().lower() for p in str(value or "").split(",")}
    return ",".join(k for k in FEATURES if k in raw)


def enabled(caps: str) -> frozenset[str]:
    return frozenset(k for k in FEATURES if k in {p.strip().lower() for p in
                                                  str(caps or "").split(",")})


def has(caps: str, key: str) -> bool:
    return key in enabled(caps)


def views(caps: str = "") -> list[dict[str, Any]]:
    """给界面画的那份清单（含每家已开状态）—— 前端不再抄一份 key 表。"""
    on = enabled(caps)
    return [{"key": k, "label": v["label"], "hint": v["hint"], "entry": v["entry"],
             "enabled": k in on} for k, v in FEATURES.items()]


def paths_for(key: str) -> tuple[str, ...]:
    return tuple((FEATURES.get(key) or {}).get("paths") or ())


def path_key(path: str) -> str:
    """这个接口属于哪一格功能位；不属于任何一格就回空串。

    一条路径只认一位：注册表里两位抢同一个前缀时按声明顺序取第一个，并且这种重叠
    ``test_no_two_features_share_a_path`` 会当场判红 —— 抢同一个口等于两格的收权互相打架，
    那种错只在有人绕过菜单点进来那天才露头。
    """
    for key, spec in FEATURES.items():
        for prefix in spec["paths"]:
            if path == prefix or path.startswith(prefix + "/"):
                return key
    return ""
