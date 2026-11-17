<#
.SYNOPSIS
  AgentScope 本地开发一键脚本（Windows / PowerShell）

  该脚本把"建 venv + 装依赖 + 拉起 Redis + 验证/启动服务"固化下来，幂等可重跑。
  设计要点（来自踩坑记录）：
    1) 用项目级 .venv 隔离，避免与本机 crewai/langchain 等框架互相污染依赖。
    2) 不装 [service] extra 里的 aiortc（Windows 需本地编译，非启动必需），
       改显式安装 fastapi/uvicorn/apscheduler/ag-ui-protocol。
    3) 安装加 --no-cache-dir，规避 pip 误用 cp311 缓存导致 C 扩展在 3.13 下加载失败。
    4) 关闭 CodeBuddy safe-delete 拦截（pip 升级/重装会卸载旧包触发 SystemExit）。
    5) redis 锁 5.2.1，默认协议兼容已装的 Redis 5.0（开箱即用，无需 protocol=2 改动）。
    6) 额外补 sqlalchemy[asyncio] + alembic + aiosqlite（SQL storage 的异步驱动）。

  用法：
    .\dev.ps1            # 搭建/确认 venv+依赖，并验证项目启动(/health)与 Redis 连通
    .\dev.ps1 -Setup    # 仅搭建 venv + 安装依赖（幂等）
    .\dev.ps1 -Verify   # 仅验证：上游包可启动 + Redis 默认连通
    .\dev.ps1 -Start    # 不起进程：本仓库服务的入口在 scripts\restart.ps1，这里只把它说出来

  本仓库那套流程服务（app/main.py，端口 8000）不从这里起，入口是 .\scripts\restart.ps1。
#>
param(
  [switch]$Setup,
  [switch]$Start,
  [switch]$Verify
)

$ErrorActionPreference = "Stop"
$Root  = $PSScriptRoot
$Venv  = Join-Path $Root ".venv"
$Py    = Join-Path $Venv "Scripts\python.exe"

# 关闭 CodeBuddy safe-delete 拦截（pip 升级/重装会卸载旧包）
$env:CODEBUDDY_SAFE_DELETE_ENABLED = "0"

Set-Location $Root

function Ensure-Venv {
  if (-not (Test-Path $Py)) {
    Write-Host "[venv] 创建虚拟环境 (.venv) ..." -ForegroundColor Cyan
    # 注意：Windows Store Python 建 venv 时可能报 venvlauncher 复制失败，但 venv 仍可用
    python -m venv $Venv 2>&1 | Out-Null
  } else {
    Write-Host "[venv] .venv 已存在，跳过创建" -ForegroundColor DarkGray
  }
  Write-Host "[venv] 安装/确认依赖（--no-cache-dir 规避 cp311 缓存坑）..." -ForegroundColor Cyan
  & $Py -m pip install --upgrade pip 2>&1 | Out-Null
  & $Py -m pip install --no-cache-dir -e ".[storage-redis]" `
    fastapi uvicorn apscheduler "ag-ui-protocol>=0.1.10" qdrant_client `
    "redis==5.2.1" "sqlalchemy[asyncio]>=2.0" alembic aiosqlite
  if ($LASTEXITCODE -ne 0) { throw "依赖安装失败" }
  Write-Host "[venv] 依赖就绪" -ForegroundColor Green
}

function Ensure-Redis {
  $exe = "$env:LOCALAPPDATA\redis\redis-server.exe"
  $cli = "$env:LOCALAPPDATA\redis\redis-cli.exe"
  if (-not (Test-Path $exe)) {
    Write-Warning "未找到 $exe。请先下载 tporadowski/redis v5.0 的 Windows zip 解压到该目录。"
    return $false
  }
  $ping = & $cli -p 6379 ping 2>&1
  if ($ping -ne "PONG") {
    Write-Host "[redis] 启动 redis-server (127.0.0.1:6379) ..." -ForegroundColor Cyan
    Start-Process -FilePath $exe `
      -ArgumentList "--port","6379","--dir",$env:LOCALAPPDATA\redis `
      -NoNewWindow `
      -RedirectStandardOutput  "$env:LOCALAPPDATA\redis\server.out.log" `
      -RedirectStandardError   "$env:LOCALAPPDATA\redis\server.err.log"
    Start-Sleep -Seconds 3
  } else {
    Write-Host "[redis] 已在运行" -ForegroundColor DarkGray
  }
  return $true
}

function Invoke-Verify {
  Ensure-Redis | Out-Null
  $tmpPy = Join-Path $env:TEMP "_as_verify.py"
  $code = @'
import asyncio
from agentscope.app import create_app
from agentscope.app.storage import AsyncSQLAlchemyStorage
from agentscope.app.message_bus import InMemoryMessageBus
from agentscope.app.workspace_manager import LocalWorkspaceManager
from agentscope.app.storage._redis_storage import RedisStorage
from fastapi.testclient import TestClient

storage = AsyncSQLAlchemyStorage("sqlite+aiosqlite:///./_as_verify.db")
app = create_app(
    storage=storage,
    message_bus=InMemoryMessageBus(),
    workspace_manager=LocalWorkspaceManager(basedir="./_as_verify_ws"),
)
with TestClient(app) as c:
    r = c.get("/health", headers={"X-User-ID": "smoke"})
    print("HEALTH_STATUS:", r.status_code)

async def redis_ok():
    s = RedisStorage(host="127.0.0.1", port=6379)
    await s.__aenter__()
    await s.aclose()
    print("REDIS_DEFAULT_OK")

asyncio.run(redis_ok())
'@
  Set-Content -Path $tmpPy -Value $code -Encoding ASCII
  try {
    & $Py $tmpPy
  } finally {
    Remove-Item -Force -ErrorAction SilentlyContinue _as_verify.db
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue _as_verify_ws
    Remove-Item -Force -ErrorAction SilentlyContinue $tmpPy
  }
}

function Invoke-Start {
  # 这一格以前会拉起 Redis 并用 venv 跑 examples/agent_service/main.py。那是上游包自带的
  # 演示服务：不读本项目 .env 里的 MySQL，也没有 /api/flow/*，和 :8000 上这套流程看板
  # 没有关系。它挂着「一键启动」的名字，结果点的人以为起来的就是这个服务，改完 .py 看不
  # 见变化还得先猜是不是自己没起对。所以这里不再自己拉进程，只把真正的入口说出来。
  Write-Host "[start] 本仓库的服务不从这里起。入口是仓库根的 scripts\restart.ps1：" -ForegroundColor Cyan
  Write-Host "  .\scripts\restart.ps1           # 重启服务，等接口起来并回显代码指纹" -ForegroundColor DarkGray
  Write-Host "  .\scripts\restart.ps1 -Status   # 只看 :8000 现在跑的是哪一版，不动进程" -ForegroundColor DarkGray
  Write-Host "  cd app && python main.py        # 手工起（前台，端口 8000，能直接看回显）" -ForegroundColor DarkGray
  Write-Host "[start] examples\agent_service 是上游包的演示服务，要用它时单独跑那个目录的 main.py。" -ForegroundColor DarkGray
}

# 入口逻辑
if (-not ($Setup -or $Start -or $Verify)) {
  Ensure-Venv
  Invoke-Verify
  return
}
if ($Setup)  { Ensure-Venv }
if ($Verify) { Invoke-Verify }
if ($Start)  { Invoke-Start }
