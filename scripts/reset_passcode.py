# -*- coding: utf-8 -*-
"""忘了后台口令时的唯一出口：直接把库里的哈希换掉，并把所有人的登录会话清空。

为什么要有这条命令
------------------
``flow_settings.ADMIN_PASSCODE`` 存的是 PBKDF2 加盐哈希，读不出原文（这是对的，口令不
该能被读出来）。但对侧的代价是：一旦没人记得口令，界面上就没有任何路径能再进去 ——
``POST /api/admin/passcode`` 要「带对原口令」或「已登录」二选一，两者这时候都拿不出来。
以前只能手工 ``UPDATE`` 那一行，等于把一次运维变成一次 SQL 赌博（写成明文哈希不匹配、
盐格式写错，下次校验直接 False，还看不出为什么）。

谁能用这条命令
--------------
能连到这台库的人。凭证是 ``.env`` 里那把数据库钥匙，不是口令 —— 也就是说它把「拿到
数据库」当成重置条件。这台开发库只有 ``.env`` 里一把钥匙，所以实际能跑的人就是拿得到
``.env`` 的人；生产上要么同理，要么由 DBA 执行。

用法
----
::

    python scripts/reset_passcode.py                 # 交互式输入（不进 shell 历史）
    python scripts/reset_passcode.py --set 新口令     # 明确写在命令里（会进历史，慎用）
    python scripts/reset_passcode.py --show          # 只看当前状态，不写

输出里不出现口令本身，只有哈希前缀、修改时间和会话撤销条数。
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

from common import admin_sessions, settings, task_db  # noqa: E402

MIN_LEN = 6  # 和接口侧 PasscodeBody 的 min_length 同一口径，别让人设出一个接口不收的口令


def _read_env_file() -> None:
    """把仓库根上的 .env 读进环境：库地址、API_KEY 都从那儿来。"""
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    load_dotenv(_APP.parent / ".env")


async def _show() -> int:
    await task_db.init_db()
    await settings.load(force=True)
    stored = settings.passcode_hash()
    url = task_db.resolve_url()
    print(f"库      : {task_db._masked_url(url)}")
    if not stored:
        print("口令    : 还没设置（第一次登录页上输入的那串就会成为口令）")
        return 0
    print(f"口令哈希: {stored[:24]}…（PBKDF2，不可回读）")
    recs = await admin_sessions.list_active()
    print(f"登录中  : {len(recs)} 台设备")
    for r in recs:
        print(f"  {r['ref']}  {str(r['created_at'])[:19]}  {r['ua'][:60] or '(无 UA)'}")
    return 0


async def _reset(plain: str) -> int:
    if len(plain) < MIN_LEN:
        print(f"口令至少 {MIN_LEN} 位，现在 {len(plain)} 位 —— 没写库。")
        return 2
    await task_db.init_db()
    await settings.load(force=True)
    before = settings.passcode_hash()
    await settings.set_passcode(plain, updated_by="reset_passcode.py")
    kicked = await admin_sessions.revoke_all_except("")
    await settings.load(force=True)
    after = settings.passcode_hash()
    print("口令已重置。")
    print(f"  哈希  : {before[:16] or '(原本没设)'}… -> {after[:16]}…")
    print(f"  会话  : 撤销 {kicked} 台（换口令 = 换钥匙，旧会话一律不再认）")
    print("  下一步: 用新口令在登录页登录；别人只要这串口令，不需要本机留任何东西。")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--set", dest="value", default="",
                        help="直接给新口令（会进 shell 历史；不给则交互式输入）")
    parser.add_argument("--show", action="store_true",
                        help="只看当前口令状态与登录中的设备，不写库")
    args = parser.parse_args(argv)
    _read_env_file()
    if args.show:
        return asyncio.run(_show())
    plain = args.value or getpass.getpass("新后台口令（≥6 位，输入不回显）: ")
    if not plain:
        print("没输入口令，什么都没改。")
        return 2
    if not args.value:
        again = getpass.getpass("再输一遍确认: ")
        if again != plain:
            print("两次不一样，什么都没改。")
            return 2
    return asyncio.run(_reset(plain))


if __name__ == "__main__":
    sys.exit(main())
