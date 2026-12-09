"""宏视测试语料页的导出与汇总。

只有超管能导：这张表里是**测试人姓名 + 他们说的每一句**，租户管理员拿一把钥匙就能
把别家的语料拖走，验收还没结束就先漏了料。``reject_tenant_admin`` 那一档也不行
（它放行的正是"没登录、只带全局密钥"的请求）。

导出走 ``StreamingResponse`` 而不是先落一个 CSV 文件：生成的文件不许落进源码目录
（这条已经定过一次），而且几百行语料直接吐回去更快。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response

from common import test_corpus
from ._auth import require_superadmin

router = APIRouter()


def _when(raw: str, field: str) -> datetime | None:
    """``?since=2026-12-10`` / ``2026-12-10T08:30`` 两种都收，别的写法当场说清。"""
    text = (raw or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        raise HTTPException(status_code=400,
                            detail=f"{field} 要的是 2026-12-10 或 2026-12-10T08:30 这种时间") from None


@router.get("/api/hstest/export", dependencies=[Depends(require_superadmin)])
async def export(fmt: str = Query("csv"), tenant: str = Query(""),
                 tester: str = Query(""), key_hint: str = Query(""),
                 since: str = Query(""), until: str = Query(""),
                 limit: int = Query(20000)) -> Response:
    """导语料。默认 CSV（带 BOM，Excel/WPS 双击就是中文）。"""
    items = await test_corpus.rows(tenant_id=tenant.strip() or None,
                                   tester=tester.strip() or None,
                                   key_hint=key_hint.strip() or None,
                                   since=_when(since, "since"), until=_when(until, "until"),
                                   limit=limit)
    kind = (fmt or "csv").strip().lower()
    if kind == "json":
        from fastapi.responses import JSONResponse

        return JSONResponse({"ok": True, "count": len(items), "rows": _plain(items)})
    body = test_corpus.to_csv(_plain(items)).encode("utf-8-sig")
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    return Response(content=body, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="hstest-{stamp}.csv"'})


@router.get("/api/hstest/stats", dependencies=[Depends(require_superadmin)])
async def stats(tenant: str = Query("")) -> dict:
    """谁说了多少句、其中几句已经存成规则。导之前先看一眼，免得漏收某个人。"""
    rows = await test_corpus.stats(tenant_id=tenant.strip() or None)
    return {"ok": True, "count": len(rows), "testers": rows}


def _plain(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """datetime 先转成字符串：JSON 与 CSV 两条路都要能直接序列化，判据只写一遍。"""
    out = []
    for one in items:
        row = dict(one)
        when = row.get("created_at")
        if isinstance(when, datetime):
            row["created_at"] = when.strftime("%Y-%m-%d %H:%M:%S")
        out.append(row)
    return out
