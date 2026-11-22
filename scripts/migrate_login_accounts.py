# -*- coding: utf-8 -*-
"""把 11-21 之前那两份口令真相搬进 flow_login_accounts（一次性，默认只预演）。

为什么在脚本里而不是在启动路径里
--------------------------------
2026-11-22 之前这段挂在 ``runtime.start_runtime()`` 上，每个进程启动都跑一遍。它的价值只在
「老库升级的那一次」，代价是运行期永远认识 ``flow_admin_accounts`` 这张已废弃的表和
``flow_settings.ADMIN_PASSCODE`` 那一格 —— 而那两样就是「两份口令真相」的入口本身。挪到
这里之后：新部署根本不碰它们；还在用老库的部署（比如宏视 ECS 那台独立库）升级时跑一次，
先预演、导出快照，再加 ``--apply``。

跑法::

    python scripts/migrate_login_accounts.py                        # 预演：说清会搬什么，不写库
    python scripts/migrate_login_accounts.py --export logs/mig.json # 预演 + 导一份快照
    python scripts/migrate_login_accounts.py --apply                # 真搬（幂等，跑过再跑是 0）
    python scripts/migrate_login_accounts.py --apply --export logs/mig.json --drop-legacy

``--drop-legacy`` 是不可逆的那一步，所以它要求同一条命令里带 ``--export``：没留快照就不给删。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

_APP = Path(__file__).resolve().parents[1] / "app"
for _p in (str(_APP), str(_APP / "common")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from common import admin_accounts, settings, task_db  # noqa: E402


def _read_env_file() -> None:
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    load_dotenv(_APP.parent / ".env")


async def _drop_legacy_table() -> None:
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    eng = create_async_engine(task_db.resolve_url())
    async with eng.connect() as c:
        await c.execute(text(f"drop table if exists {admin_accounts.LEGACY_TABLE}"))
        await c.commit()
    await eng.dispose()


async def _export(rows: list[dict], hash_: str, path: Path) -> None:
    """导出老表的**原始行**和 ADMIN_PASSCODE 那一格，不是「还要搬的那几行」。

    这里容易写错成导 plan 里的待搬清单：搬过的库待搬清单是空的，快照就成了 0 行，而
    ``--drop-legacy`` 正是拿它当「留了依据才准删」的那道门 —— 门就白设了。
    """
    payload = {
        "库": task_db._masked_url(task_db.resolve_url()),
        "flow_admin_accounts": [
            {k: (str(v) if v is not None else None) for k, v in r.items()} for r in rows],
        "flow_settings.ADMIN_PASSCODE": (hash_[:24] + "…（截断，原值见库里）") if hash_ else None,
        "怎么用来回滚": ("表结构照下面的列名重建，再把 flow_admin_accounts 那一组行 insert 回去："
                         "tenant_id/username/passcode_hash/enabled/updated_by。"
                         "哈希是原样存的，所以旧口令能直接登。"),
        "安全": "内容是 PBKDF2 哈希，能离线爆破：留在 logs/ 就好，别贴进对客稿或群里。",
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"  已导出 {len(payload['flow_admin_accounts'])} 行 -> {path}")


async def _close() -> None:
    """每条退出路径都主动关连接池。

    aiomysql 的连接被 ``__del__`` 兜底关闭时是在解释器退出阶段做的，那时事件循环已经关了，
    于是 stderr 喷出一串 ``RuntimeError: Event loop is closed`` 的 traceback —— 内容一次没写错，
    看上去却像跑挂了。预演那条路尤其容易撞上：它不写库、只读，输出本该是「什么都没动」。
    """
    await task_db.dispose_db()


async def run(apply: bool, export: str, drop_legacy: bool) -> int:
    _read_env_file()
    await task_db.init_db()
    await settings.load(force=True)
    print(f"库: {task_db._masked_url(task_db.resolve_url())}")

    plan = await admin_accounts.plan_legacy_migration()
    raw_rows, _, raw_hash = await admin_accounts._legacy_inputs()
    print(f"\n== 老表 {admin_accounts.LEGACY_TABLE}：现读 {plan['legacy_rows']} 行")
    for item in plan["tenant_accounts"]:
        print(f"  会搬 {item['tenant_id']} -> 登录名 {item['username']}"
              f"（enabled={item['enabled']}）")
    if not plan["tenant_accounts"]:
        print("  没有要搬的租户登录名（要么表不存在/空，要么每家在新表里已经有账号）")

    print(f"\n== 超管账号：{'会建出 ' + plan['admin_account'] if plan['admin_account'] else '不建（已经有了，或没有旧哈希可搬）'}")
    print(f"== flow_settings.ADMIN_PASSCODE：{'搬完删掉那一行' if plan['drop_admin_passcode'] else '没有这一格'}")

    if export:
        await _export(raw_rows, raw_hash, Path(export))
        print(f"  快照里是老表原始的 {len(raw_rows)} 行（不是「还要搬的 {len(plan['tenant_accounts'])} 行」）")

    if not apply:
        print("\n这是预演，什么都没写。要真搬加 --apply。")
        await _close()
        return 0

    moved = await admin_accounts.migrate_legacy()
    print(f"\n搬完：租户登录名 {moved['tenant_accounts']} 个、超管账号 {moved['admin_accounts']} 个、"
          f"删掉旧哈希 {moved['legacy_settings_rows_dropped']} 行。")
    print("现在能登进来的账号:",
          [(a["username"], a["role"], "在用" if a["enabled"] else "已停用")
           for a in await admin_accounts.list_all()])

    if drop_legacy:
        if not export:
            print("--drop-legacy 要配合 --export（先留快照才准删表）。没删。")
            await _close()
            return 2
        await _drop_legacy_table()
        print(f"已 drop table {admin_accounts.LEGACY_TABLE}。这一步不可逆。")
    await _close()
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--apply", action="store_true", help="真搬（默认只预演）")
    p.add_argument("--export", metavar="PATH", default="",
                   help="把要搬的老行导成这个 json 文件")
    p.add_argument("--drop-legacy", action="store_true",
                   help="搬完删掉老表（必须同时给 --export）")
    a = p.parse_args()
    return asyncio.run(run(a.apply, a.export, a.drop_legacy))


if __name__ == "__main__":
    sys.exit(main())
