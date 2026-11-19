# -*- coding: utf-8 -*-
"""列出「代码里有、开发库里还没有」的任务库结构，把要人工执行的 DDL 原样打印出来。

为什么要有这个：开发库那个账号（``dl``）只有 ``CREATE``、没有 ``ALTER``。所以每次往映射类
里加一列，重启时都会撞 :class:`common.task_db.SchemaBlocked` —— 缺列是致命的，带那一列的
每条读写都会报错，运维中心、门户、提交任务一起 500。要恢复，得让有 DDL 权限的账号
（RDS 控制台 / DMS）跑那一句；而那句话原本只在启动日志里有一份，翻日志还得先知道翻哪一次。

这一条不执行 DDL、不写任何东西、不碰服务进程：库里有没有这一列，跑一次就知道。

跑法::

    python scripts/schema_ddl.py            # 从仓库根，用项目解释器
    python scripts/schema_ddl.py --quiet    # 只打语句，说明都不打（贴给别人用）

输出分两块：缺的**列**（不补服务起不来）和缺的**索引**（不补只是慢，服务照跑）。

``--full`` 是另一件事：从映射类现算**全部**表的建表语句（MySQL 方言），用于交付「数据结构
说明」。它不连库、不比对现状，所以拿到的是「代码认定的结构长什么样」，而不是「库里现在
少了什么」；两者别混用。--out 直接把结果写成文件，省得从终端复制时丢行。
"""
import argparse
import asyncio
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app"))

from sqlalchemy import inspect as sqlalchemy_inspect  # noqa: E402
from sqlalchemy.dialects.mysql import dialect as mysql_dialect  # noqa: E402
from sqlalchemy.ext.asyncio import create_async_engine  # noqa: E402
from sqlalchemy.schema import CreateIndex, CreateTable  # noqa: E402

from common import task_db  # noqa: E402


async def _collect() -> tuple[list, list, list]:
    """(缺的列, 缺的索引, 还没建的表) —— 全部只读，一条 DDL 都不发。"""
    engine = create_async_engine(task_db.resolve_url())
    try:
        async with engine.connect() as conn:
            items = await conn.run_sync(task_db._pending_ddl)
            tables = await conn.run_sync(
                lambda c: set(sqlalchemy_inspect(c).get_table_names()))
    finally:
        await engine.dispose()
    new_tables = [t.name for t in task_db.Base.metadata.sorted_tables if t.name not in tables]
    return ([(sql, label) for sql, label, kind in items if kind == "column"],
            [(sql, label) for sql, label, kind in items if kind == "index"],
            new_tables)


def full_ddl() -> str:
    """全部表的 MySQL 建表语句 + 独立的 CREATE INDEX，纯从映射类现算，不连库。

    表顺序用 ``sorted_tables``（按外键依赖拓扑排），和启动时 ``create_all`` 建的顺序一致，
    所以这份脚本可以整份按顺序执行。列注释、表注释都在语句里，RDS 控制台能直接看懂。
    """
    d = mysql_dialect()
    # 字符集/排序/引擎逐表写死：建库默认未必是 utf8mb4（中文正文和 emoji 都存这里），
    # 宏视那台 RDS 实测 character_set_server=utf8mb3，不钉住就会建出 utf8mb3 的表。
    # 口径和启动建表共用 :func:`task_db._pin_mysql_charset`，两份事实合成一份 ——
    # 以前只有这份导出脚本钉了、代码建表没钉，同一套模型在两台库上建出两套字符集。
    task_db._pin_mysql_charset()
    out = [
        "-- AI 服务后端 数据结构（任务库）",
        f"-- 由 scripts/schema_ddl.py --full 从 app/common/task_db.py 的映射类现算，生成于 "
        f"{datetime.now():%Y-%m-%d %H:%M}",
        f"-- 共 {len(task_db.Base.metadata.sorted_tables)} 张表，只建表、不删表、不带数据。",
        "-- 全新库按顺序整份执行即可；库里已有同名表时本脚本的语句会报「表已存在」，"
        "补列/补索引请用 python scripts/schema_ddl.py（不带 --full，它只列库里缺的那几句）。",
        "",
    ]
    for t in task_db.Base.metadata.sorted_tables:
        stmt = str(CreateTable(t).compile(dialect=d)).strip()
        out.append(f"{stmt};")
        for idx in sorted(t.indexes, key=lambda i: i.name or ""):
            sql = str(CreateIndex(idx).compile(dialect=d)).strip()
            out.append(f"{sql};")
        out.append("")
    return "\n".join(out)


def main() -> int:
    p = argparse.ArgumentParser(description="只读地列出任务库要人工补的 DDL")
    p.add_argument("--quiet", action="store_true", help="只打 DDL 语句")
    p.add_argument("--full", action="store_true",
                   help="打全部表的建表语句（交付用），不连库、不比对现状")
    p.add_argument("--out", metavar="PATH", help="把 --full 的结果写到该文件")
    a = p.parse_args()
    if a.full:
        text = full_ddl()
        if a.out:
            with open(a.out, "w", encoding="utf-8") as f:
                f.write(text + "\n")
            print(f"已写入 {a.out}（{len(text.splitlines())} 行）")
        else:
            print(text)
        return 0
    if a.out:
        p.error("--out 只对 --full 有意义")
    cols, idx, new_tables = asyncio.run(_collect())
    if not a.quiet:
        print(f"任务库: {task_db._masked_url(task_db.resolve_url())}")
    if not (cols or idx or new_tables):
        print("结构齐全：没有要补的列、索引，也没有要新建的表。" if not a.quiet else "")
        return 0
    if a.quiet:
        for sql, _ in cols + idx:
            print(f"{sql};")
        return 0
    if cols:
        print(f"缺 {len(cols)} 个列 —— 不补，服务起不来（要人工在 RDS 控制台/DMS 执行）：")
        for sql, label in cols:
            print(f"  {sql};   —— {label}")
    if idx:
        print(f"缺 {len(idx)} 个索引 —— 不补只是按这张表查得慢，服务照跑：")
        for sql, label in idx:
            print(f"  {sql};   —— {label}")
    if new_tables:
        print(f"还没有的表（重启时 create_all 自动建，带列/表注释）：{'、'.join(new_tables)}")
    print("\n跑完之后重启：powershell scripts/restart.ps1")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
