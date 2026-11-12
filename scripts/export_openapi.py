# -*- coding: utf-8 -*-
"""把 OpenAPI 文档导成交付用的 ``openapi.json``（文档 §7.2.3「API 接口文档」那一项）。

为什么从代码现算，而不是去 curl 正在跑的服务：那份 JSON 描述的是**磁盘上的代码**，
活进程可能停在旧提交上；交付物要能对上源码，就得从源码自己算。

导出不启服务、不连库、不发请求 —— ``app.openapi()`` 只是把路由签名和 Pydantic 模型
走一遍内省。副作用只有一处：导入 :mod:`main` 会执行模块级代码（建 app、挂 MCP、注册
路由），所以 ``.env`` 里缺 ``DASHSCOPE_API_KEY`` 之类的也不会报错，那些是运行时才读的。

跑法::

    python scripts/export_openapi.py                       # 写 deliverables/openapi.json
    python scripts/export_openapi.py --out 路径.json        # 写到别处
    python scripts/export_openapi.py --pretty              # 缩进，给人读（默认也缩进）
"""
import argparse
import json
import os
import sys
from datetime import datetime

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_ROOT, "app"))


def build() -> dict:
    from main import app  # noqa: PLC0415  # 只有导 openapi 时才需要整个 app 起来
    spec = app.openapi()
    spec.setdefault("info", {})
    spec["info"]["x-generated-at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    spec["info"]["x-generated-by"] = "scripts/export_openapi.py（从磁盘代码现算，非运行中服务）"
    return spec


def main() -> int:
    p = argparse.ArgumentParser(description="导出 OpenAPI 文档")
    p.add_argument("--out", default=os.path.join(_ROOT, "deliverables", "openapi.json"))
    p.add_argument("--pretty", action="store_true", default=True)
    a = p.parse_args()
    spec = build()
    os.makedirs(os.path.dirname(a.out), exist_ok=True)
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(spec, f, ensure_ascii=False, indent=2 if a.pretty else None)
        f.write("\n")
    paths = spec.get("paths", {})
    ops = sum(1 for v in paths.values() for k in v if k in
              ("get", "post", "put", "patch", "delete"))
    print(f"已写入 {a.out}")
    print(f"{len(paths)} 个路径 / {ops} 个操作 / "
          f"{len(spec.get('components', {}).get('schemas', {}))} 个模型定义")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
