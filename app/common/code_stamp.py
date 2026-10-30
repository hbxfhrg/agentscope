# -*- coding: utf-8 -*-
"""服务加载的是哪一版代码：进程起来时算一次源码指纹，随 ``/api/admin/health`` 回出去。

为什么要这一层。入口在 Windows 上刻意不开 reload（开了会退化成 SelectorEventLoop，内置
工具起子进程的能力没了），所以「改了 .py」和「服务在跑新代码」是两件事，中间差一次重启。
以前只有等某个接口 404 才发现对不上，而那条红看着像代码坏了，排查方向整个带偏 —— 这次
整份模板段就是这样：单测 343 项全绿，活服务回「没有这个节点或段落」。

指纹取文件内容而不是 mtime：``git checkout``、复制、编辑器原地保存同一份内容都会碰
mtime，那种「变了」不该报成旧了一版。清单只收真会进这个进程的那些 ``.py``（入口 +
``api/`` + ``common/`` + ``flows/``）；``tests/`` 和 ``tmp/`` 改了不用重启服务，把它们
算进来就成了天天假警报。分目录留一份子指纹，是为了报 stale 时能说清旧在哪一块，而不
是只丢一句「不一致」。
"""
from __future__ import annotations

import hashlib
import time
from pathlib import Path

_APP = Path(__file__).resolve().parents[1]
_ENTRY = ("main.py",)
_DIRS = ("api", "common", "flows")
_SKIP = {"__pycache__", "tests", "tmp"}

HEX = 12


def tracked_files(app_dir: Path | str | None = None) -> list[Path]:
    """会被这个进程加载的源码文件，按仓库内相对路径排序（顺序必须稳定）。"""
    root = Path(app_dir) if app_dir else _APP
    out: list[Path] = [root / n for n in _ENTRY if (root / n).is_file()]
    for d in _DIRS:
        base = root / d
        if base.is_dir():
            out.extend(base.rglob("*.py"))
    keep = []
    for p in out:
        rel = p.relative_to(root)
        if _SKIP & set(rel.parts[:-1]):
            continue
        keep.append(p)
    return sorted(keep, key=lambda p: p.relative_to(root).as_posix())


def compute(app_dir: Path | str | None = None) -> dict:
    """``{stamp, files, parts}``：整仓指纹 + 每个顶层一块的子指纹。"""
    root = Path(app_dir) if app_dir else _APP
    whole = hashlib.sha1()
    parts: dict[str, str] = {}
    files = 0
    for p in tracked_files(root):
        rel = p.relative_to(root).as_posix()
        digest = hashlib.sha1(p.read_bytes()).hexdigest()[:HEX]
        whole.update(f"{rel}\n{digest}\n".encode("utf-8"))
        top = rel.split("/", 1)[0]
        parts[top] = hashlib.sha1(
            f"{parts.get(top, '')}\n{top}={digest}".encode("utf-8")).hexdigest()[:HEX]
        files += 1
    return {"stamp": whole.hexdigest()[:HEX], "files": files,
            "parts": {k: parts[k] for k in sorted(parts)}}


try:
    _LOADED = compute()
except OSError as exc:            # 读不到源码不该挡住服务启动：那就说「不知道」
    _LOADED = {"stamp": "", "files": 0, "parts": {}, "error": f"{type(exc).__name__}: {exc}"}

LOADED_AT = time.time()


def loaded() -> dict:
    """本进程加载那一刻的指纹。``stamp`` 为空串表示这个版本算不出来，别当成「一致」。"""
    return {**_LOADED, "loaded_at": time.strftime("%Y-%m-%d %H:%M:%S",
                                                  time.localtime(LOADED_AT))}
