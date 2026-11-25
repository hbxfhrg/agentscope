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
    python scripts/reset_passcode.py --set-from 密码文件     # 从文件读：不进历史、也不需要终端
    python scripts/reset_passcode.py --username ops.zhang --set 新密码
    python scripts/reset_passcode.py --show                # 只看当前账号与在线设备，不写

**在 PowerShell 里跑要加一个 & 号**（11-25 有人照 bash 写法粘进去，报的是
「表达式或语句中包含意外的标记」，看着像脚本坏了）：

::

    & "D:/agentscope/.venv/Scripts/python.exe" scripts/reset_passcode.py --show

没有终端可用时（远程会话、CI、脚本里调）走 ``--set-from``：把新密码写进一个临时文件，
跑完删掉。交互式那条在 stdin 被重定向时**会一直等**——Git Bash 给的是伪终端，
``isatty()`` 仍为真，守卫拦不住，所以别在管道里跑它。

库里还没有超管账号时（全新库、或超管被删干净了）这一步会**顺手建出**这一个，登录名取
``--username`` > ``ADMIN_USERNAME`` 环境变量 > ``admin``。指定了名字但库里已经有超管、而那个名字
不存在时直接拒绝：打错一个字母就多出一个能进设置中心的账号，那比重置危险得多。

输出里不出现密码本身，只有哈希前缀、修改时间和会话撤销条数。

另一条不用密码的路（**只在两边哈希格式一致时成立**）：把已经知道口令的那台部署上的
``flow_login_accounts.passcode_hash`` 原样搬到这台。格式是 ``pbkdf2$轮数$盐$哈希`` 自描述的，
跨库、跨轮数都能验。这样口令一个字都不经过对话、命令行或 shell 历史。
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


async def _wrap(coro) -> int:
    """跑完正事再把连接池收掉：不这么做，``asyncio.run`` 先关循环，aiomysql 的连接析构
    会在退出时甩一句 ``RuntimeError: Event loop is closed`` —— 密码明明改好了，
    屏幕上却是一段 traceback，读的人只能再跑一遍确认。"""
    try:
        return await coro
    finally:
        await task_db.dispose_db()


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
        new_name = admin_accounts.bootstrap_admin_name()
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
    parser.add_argument("--set-from", dest="from_file", default="",
                        help="从这个文件读新密码（不进 shell 历史，也不用终端；文件用完即删）")
    parser.add_argument("--show", action="store_true",
                        help="只看当前账号与登录中的设备，不写库")
    args = parser.parse_args(argv)
    _read_env_file()
    # 两条路都要在同一个事件循环里收尾：aiomysql 的连接是在循环里建的，循环先关就会留下
    # 一句「Exception ignored ... Event loop is closed」—— 明明改成功了，看着却像失败。
    if args.show:
        return asyncio.run(_wrap(_show()))
    if args.from_file:
        # 从文件读：给的是「没有终端也要能改」那条路（远程会话、CI、脚本里调都算）。
        # 读不到就直说，不退回交互式 —— 那样在没终端的场合会一直挂着，什么也不输出。
        try:
            with open(args.from_file, encoding="utf-8") as f:
                plain = f.read().strip()
        except OSError as e:
            print(f"读不到那个文件：{e}")
            return 2
        if not plain:
            print("文件里是空的，什么都没改。")
            return 2
        print(f"（从 {args.from_file} 读到 {len(plain)} 位密码；改完记得把这个文件删掉）")
        return asyncio.run(_wrap(_reset(plain, args.username)))
    if args.value:
        return asyncio.run(_wrap(_reset(args.value, args.username)))
    if not sys.stdin.isatty():
        # 这就是「脚本没执行成功」那个现场：getpass 在没有终端的地方不是报错，是**一直等**，
        # 一行输出都没有，看着像卡死。宁可在这里说清怎么走。
        print("当前输入不是终端（被管道或重定向了），交互式读密码会一直等下去。\n"
              "三种走法，挑一种：\n"
              "  1) 在真终端里跑本命令，什么都不加 —— 会提示输入两次、不回显；\n"
              "     PowerShell 里整条带引号的命令前面要加一个 & 号，否则解析不过去。\n"
              "  2) 把新密码写进一个临时文件：python scripts/reset_passcode.py --set-from 文件名\n"
              "     （文件用完即删；密码不进命令行、也不进 shell 历史）\n"
              "  3) 先看现状不写库：python scripts/reset_passcode.py --show")
        return 2
    plain = getpass.getpass("新后台密码（≥6 位，输入不回显）: ")
    if not plain:
        print("没输入密码，什么都没改。")
        return 2
    again = getpass.getpass("再输一遍确认: ")
    if again != plain:
        print("两次不一样，什么都没改。")
        return 2
    return asyncio.run(_wrap(_reset(plain, args.username)))


if __name__ == "__main__":
    sys.exit(main())
