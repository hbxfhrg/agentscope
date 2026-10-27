"""Custom business API routes — auto-discovery (plug-and-play).

约定：在本目录下新建 xxx.py，暴露 ``router = APIRouter()`` 即可，
重启服务自动挂载，本文件和 main.py 都不用改。

规则：
    - 扫描本包下所有模块，收集模块级 ``router``（APIRouter 实例）；
    - 文件名以 ``_`` 开头的（如 _client.py、_auth.py）是内部工具，跳过；
    - 没有 ``router`` 的模块也会被跳过（不报错）。

鉴权：所有收集到的业务路由统一包进一层带 ``verify_api_key`` 依赖的
父路由后再挂载 —— 新增接口自动受 API Key 保护，无需各自声明。
"""
import importlib
import pkgutil

from fastapi import APIRouter, Depends

from ._auth import verify_api_key

_routers: list[APIRouter] = []

for _m in pkgutil.iter_modules(__path__):
    if _m.name.startswith("_"):
        continue  # 内部工具模块不注册
    _mod = importlib.import_module(f".{_m.name}", __name__)
    _r = getattr(_mod, "router", None)
    if isinstance(_r, APIRouter):
        _routers.append(_r)

# 统一包一层 API Key 鉴权（新模块自动纳入保护）
router = APIRouter(dependencies=[Depends(verify_api_key)])
for _r in _routers:
    router.include_router(_r)

# main.py 约定消费 routers 列表；这里给出唯一一个已带鉴权的总路由
routers: list[APIRouter] = [router]
