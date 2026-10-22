"""Custom business API routes — auto-discovery (plug-and-play).

约定：在本目录下新建 xxx.py，暴露 ``router = APIRouter()`` 即可，
重启服务自动挂载，本文件和 main.py 都不用改。

规则：
    - 扫描本包下所有模块，收集模块级 ``router``（APIRouter 实例）；
    - 文件名以 ``_`` 开头的（如 _client.py）是内部工具，跳过；
    - 没有 ``router`` 的模块也会被跳过（不报错）。
"""
import importlib
import pkgutil

from fastapi import APIRouter

routers: list[APIRouter] = []

for _m in pkgutil.iter_modules(__path__):
    if _m.name.startswith("_"):
        continue  # 内部工具模块不注册
    _mod = importlib.import_module(f".{_m.name}", __name__)
    _r = getattr(_mod, "router", None)
    if isinstance(_r, APIRouter):
        routers.append(_r)
