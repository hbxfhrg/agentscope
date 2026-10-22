"""示例：验证接口自动发现 —— 新建本文件后重启，/api/demo 自动出现。"""
from fastapi import APIRouter

from common.result import ok_envelope

router = APIRouter()


@router.get("/api/demo")
async def demo() -> dict:
    return ok_envelope({"message": "我是自动注册的接口"}, valuetype="json")
