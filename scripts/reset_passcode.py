# -*- coding: utf-8 -*-
"""忘了后台密码时的唯一出口：直接把账号表里的哈希换掉，并把所有登录会话清空。

为什么要有这条命令
------------------
``flow_login_accounts.passcode_hash`` 存的是 PBKDF2 加盐哈希，读不出原文（这是对的，密码
不该能被读出来）。但对侧的代价是：一旦没人记得密码，界面上就没有任何路径能再进去 ——
``POST /api/admin/passcode`` 要「带对原密码」或「已登录」二选一，两者这时候都拿不出来。
以前只能手工 ``UPDATE`` ``flow_settings`` 那一行；11-21 之后真相当量在账号表上，
再照着老路写那一格就是「改了但没改」——登录读的从来不是它。

谁能用这条命令
--------------
能连到这台库的人。凭证是 ``.env`` 里那把数据库钥匙，不是密码 —— 也就是说它把「拿到
数据库」当成重置条件。这台开发库只有 ``.env`` 里一把钥匙，所以实际能跑的人就是拿得到
``.env`` 的人；生产上要么同理，要么由 DBA 执行。

用法
----
::

    python scripts/reset_passcode.py                       # 交互式输入（不进 shell 历史）
    python scripts/reset_passcode.py --set 新密码           # 明确写在命令里（会进历史，慎用）
    python scripts/reset_passcode.py --username ops.zhang --set 新密码
    python scripts/reset_passcode.py --show                # 只看当前账号与在线设备，不写

库里还没有超管账号时（全新库、或超管被删干净了）这一步会**顺手建出**这一个，登录名取
``--username`` > ``ADMIN_USERNAME`` > ``admin``。指定了名字但库里已经有超管、而那个名字
不存在时直接拒绝：打错一个字母就多出一个能进设置中心的账号，那比重置危险得多。

输出里不出现密码本身，只有哈希前缀、修改时间和会话撤销条数。
"""
from __future__ import annotations

import argparse
import asyncio
import getpass
import os
import sys
from pathlib import Path

_APP = Path(__file__).resolve().parents[1] / "app"
for _p in (str(_APP), str(_APP / "common")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from common import admin_accounts, admin_sessions, settings, task_db  # noqa: E402

MIN_LEN = 6  # 和接口侧 PasscodeBody.min_length 同一口径，别让人设出一个接口不收的密码


def _read_env_file() -> None:
    """把仓库根上的 .env 读进环境：库地址、API_KEY 都从那儿来。"""
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    load_dotenv(_APP.parent / ".env")


async def _create_admin(uname: str, plain: str) -> dict:
    return await admin_accounts.create(uname, plain, role=admin_accounts.ROLE_ADMIN,
                                       display_name="超级管理员",
                                       created_by="reset_passcode.py")


async def _show() -> int:
    await task_db.init_db()
    await settings.load(force=True)
    url = task_db.resolve_url()
    print(f"库      : {task_db._masked_url(url)}")
    admins = await admin_accounts.list_admins()
    if not admins:
        print("超管账号: 还没建（跑一次本命令带 --set 就会建出一个，或打开后台首次设置）")
    for a in admins:
        stored = (await admin_accounts.lookup_for_login(a["username"]))["passcode_hash"]
        print(f"  {a['username']:<24}{'在用' if a['enabled'] else '已停用'}"
              f"  哈希 {stored[:20]}…（PBKDF2，不可回读）"
              f"  改动 {a['updated_at'] or '-'} by {a['updated_by'] or '-'}")
    tenant_accounts = [a for a in await admin_accounts.list_all()
                       if a["role"] == admin_accounts.ROLE_TENANT]
    print(f"租户账号: {len(tenant_accounts)} 个（重置某一个请带 --username）")
    recs = await admin_sessions.list_active()
    print(f"登录中  : {len(recs)} 台设备")
    for r in recs:
        print(f"  {r['ref']}  {str(r['created_at'])[:19]}  "
              f"{r.get('username') or '(没记名字)'}  {(r['ua'] or '')[:48] or '(无 UA)'}")
    return 0


async def _reset(plain: str, username: str) -> int:
    if len(plain) < MIN_LEN:
        print(f"密码至少 {MIN_LEN} 位，现在 {len(plain)} 位 —— 没写库。")
        return 2
    await task_db.init_db()
    await settings.load(force=True)

    admins = await admin_accounts.list_admins()
    try:
        uname = admin_accounts.clean_username(username) if username else ""
    except admin_accounts.AccountError as exc:
        print(f"登录名这一格读不出来：{exc}")
        return 2

    if uname:
        target = await admin_accounts.get_by_username(uname)
        if target is not None:
            acct = await admin_accounts.set_password(target["account_id"], plain,
                                                     updated_by="reset_passcode.py")
            print(f"「{acct['username']}」的密码已重置。")
        elif admins:
            # 库里已有超管、这个名字又不存在 = 多半是打错了。这时候建号等于白送一个入口。
            print(f"没有这个登录名：{uname}。这一台上已有 "
                  f"{'、'.join(a['username'] for a in admins)}；先跑 --show 看清名字。")
            return 2
        else:
            acct = await _create_admin(uname, plain)
            print(f"库里还没有超管账号，已建出「{acct['username']}」并设好密码。")
    elif len(admins) > 1:
        print("这一台上有多个超管账号，请用 --username 指认改哪一个："
              f"{'、'.join(a['username'] for a in admins)}")
        return 2
    elif admins:
        acct = await admin_accounts.set_password(admins[0]["account_id"], plain,
                                                 updated_by="reset_passcode.py")
        print(f"「{acct['username']}」的密码已重置。")
    else:
        new_name = admin_accounts.clean_username(
            settings.get_str("ADMIN_USERNAME")) or "admin"
        acct = await _create_admin(new_name, plain)
        print(f"库里没有超管账号，已建出「{acct['username']}」并设好密码。")

    # 这里是「没人进得去」的兜底通道，所以按最保守的做法把在线会话全部撤销：
    # 密码被人忘到不可考的时候，最该担心的不是登不进来，而是别人手里还留着能登进去的那台。
    kicked = await admin_sessions.revoke_all_except("")
    print(f"  会话  : 撤销 {kicked} 台（换密码 = 换钥匙，旧会话一律不再认）")
    print("  下一步: 用登录名 + 新密码在登录页登录；别人只要这两样，不需要本机留任何东西。")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--set", dest="value", default="",
                        help="直接给新密码（会进 shell 历史；不给则交互式输入）")
    parser.add_argument("--username", dest="username", default="",
                        help="改哪一个登录名（多个超管时必填；库里一个都没有时用它定新账号的名字）")
    parser.add_argument("--show", action="store_true",
                        help="只看当前账号与登录中的设备，不写库")
    args = parser.parse_args(argv)
    _read_env_file()
    if args.show:
        return asyncio.run(_show())
    plain = args.value or getpass.getpass("新后台密码（≥6 位，输入不回显）: ")
    if not plain:
        print("没输入密码，什么都没改。")
        return 2
    if not args.value:
        again = getpass.getpass("再输一遍确认: ")
        if again != plain:
            print("两次不一样，什么都没改。")
            return 2
    return asyncio.run(_reset(plain, args.username))


if __name__ == "__main__":
    sys.exit(main())
