<#
.SYNOPSIS
  本仓库服务的一键重启（Windows / PowerShell）

  为什么要有这个脚本：入口 app/main.py 在 Windows 上刻意不开 reload —— 开了会退化成
  SelectorEventLoop，内置工具起子进程的能力就没了。所以「改了 .py」和「服务在跑新代码」
  是两件事，中间差一次重启。这件事以前靠口头约定，代价是探针报「没有这个节点或段落」，
  看着像代码坏了，实际是进程比代码旧。

  仓库根那个 dev.ps1 管的是上游包（建 venv、Redis、examples/agent_service 的连通校验），
  当不了本服务的重启入口；现在它的 -Start 也只把这条命令说出来，不再自己拉进程。

  停进程前先看命令行：只认命令行里带 main.py 的进程。对不上就停下来问，绝不盲停 :8000
  上的东西 —— 那个端口可能被别的服务占着，杀错一次的成本比多打一行字高。

  用法：
    .\scripts\restart.ps1              # 重启，等接口起来，回显代码指纹
    .\scripts\restart.ps1 -Status      # 只看当前状态（PID / 命令行 / 代码指纹），不动进程
    .\scripts\restart.ps1 -Port 8001   # 换端口
#>
param(
  [int]$Port = 8000,
  [switch]$Status,
  [switch]$KeepProxy
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$App = Join-Path $Root "app"
# 日志落在仓库根的 logs/，不落 app/：app/ 是源码目录，里面躺几十个 .log 会被当成源码
# 一起被搜索、被 review、被打包，「这个文件是干什么的」还得先点开看。
$Logs = Join-Path $Root "logs"
$HealthUrl = "http://127.0.0.1:$Port/api/admin/health"

function Get-ListenerPid([int]$Port) {
  # 不按 State 过滤。占着端口的套接字未必报 Listen：2026-11-09 那次 :8000 的 State 是空的
  # （进程还在、HTTP 还应答），加了 -State Listen 就查成「没人监听」—— 脚本于是跳过停旧
  # 进程直接起新的，新的撞 10048 当场退出，健康检查却由旧进程答了 200，整条链看着像重启
  # 成功，服务里跑的还是两天前那一版。TimeWait 不挡 bind，PID 0 是残留表项，两者都排掉。
  #
  # 只认还活着的进程。Stop-Process 之后套接字表项会在 FinWait/CloseWait 里 linger 一阵，
  # 仍挂在已死的 PID 上；把这种残留当「端口没让出」，等待循环会白等满 10 秒再抛错，服务
  # 停在半路 —— 而它根本不挡 bind。进程死没死才是该等的那件事。
  $owners = @(Get-NetTCPConnection -LocalPort $Port -ErrorAction SilentlyContinue |
      Where-Object { $_.OwningProcess -gt 0 -and $_.State -ne "TimeWait" } |
      Select-Object -ExpandProperty OwningProcess -Unique)
  foreach ($owner in $owners) {
    if (Get-Process -Id $owner -ErrorAction SilentlyContinue) { return $owner }
  }
  return $null
}

function Get-CmdLine([int]$ProcId) {
  if (-not $ProcId) { return "" }
  (Get-CimInstance Win32_Process -Filter "ProcessId=$ProcId" -ErrorAction SilentlyContinue).CommandLine
}

function Invoke-Http($Url, $Headers) {
  # reached 只看「有没有 HTTP 响应」：401 也算服务起来了。ok 才是 2xx。
  # 本仓库的服务没配 API_KEY 时鉴权直通，两个都真；配了又没取到 key 时靠 reached 判存活。
  try {
    $r = if ($Headers) { Invoke-RestMethod -Uri $Url -Headers $Headers -TimeoutSec 5 }
         else { Invoke-RestMethod -Uri $Url -TimeoutSec 5 }
    return @{ reached = $true; ok = $true; data = $r.data }
  } catch {
    if ($_.Exception.Response) { return @{ reached = $true; ok = $false; data = $null } }
    return @{ reached = $false; ok = $false; data = $null }
  }
}

# 后台接口先过 API Key。取 key 的顺序和服务侧一致：进程 env 优先，其次项目根 .env。
# 只取 API_KEY 这一行，其他行（数据库口令、模型 key）一概不读；值也永不打印。
function Get-ApiKey {
  if ($env:API_KEY) { return $env:API_KEY.Trim() }
  $envFile = Join-Path $Root ".env"
  if (-not (Test-Path $envFile)) { return "" }
  foreach ($line in Get-Content $envFile) {
    if ($line -match '^\s*API_KEY\s*=\s*(.+?)\s*$') { return $Matches[1].Trim('"', "'", " ") }
  }
  return ""
}

function Get-Python {
  if (Test-Path (Join-Path $Root ".venv\Scripts\python.exe")) {
    return (Join-Path $Root ".venv\Scripts\python.exe")
  }
  return (Get-Command python.exe -ErrorAction Stop).Source
}

# 兜底那条起进程的路，单独成一个函数：探针可以直接点它验，不必去撞 Start-Process 那个 bug。
function Start-ViaCmd {
  param([string]$Exe, [string[]]$ExeArgs, [string]$WorkDir, [string]$OutLog, [string]$ErrLog)

  # 参数不拼进 cmd 命令行，先落一个 .cmd 包装：命令行里拼路径是脆的，探针里栽过两次 ——
  # "&" 被 cmd 当命令分隔符，-c "a;b" 没引号直接解析断。包装里只有一条命令，cmd 那边
  # 只剩「执行一个加了引号的绝对路径」，参数怎么特殊都影响不到它。
  # 代价是参数按空格原样拼接：自己带双引号的参数（-c "print("x")" 那种）这条路接不住，
  # 本脚本只传 -u main.py，够用；要传更花的参数得改回 -ArgumentList 那条路。
  $wrapper = Join-Path $env:TEMP ("agentscope-restart-{0}.cmd" -f (Get-Date -Format "yyyyMMdd-HHmmss-ff"))
  $body = "@echo off`r`n`"$Exe`" $($ExeArgs -join ' ') 1>> `"$OutLog`" 2>> `"$ErrLog`"`r`n"
  # ASCII：批处理按 OEM 代码页读，UTF-8 的 BOM 会把第一行变成一个看不懂的命令。
  [System.IO.File]::WriteAllText($wrapper, $body, [System.Text.Encoding]::ASCII)

  $psi = [System.Diagnostics.ProcessStartInfo]::new()
  $psi.FileName = $env:ComSpec
  $psi.Arguments = "/d /c `"$wrapper`""
  $psi.WorkingDirectory = $WorkDir
  $psi.UseShellExecute = $false   # true 时环境走 Shell 那套，改成 false 由 CreateProcess 原样继承
  $psi.CreateNoWindow = $true
  [void][System.Diagnostics.Process]::Start($psi)
  return $wrapper
}

function Start-Server {
  # 起服务进程，返回「这次是哪条路起的」。
  #
  # 第一条路 Start-Process 平时都好使，但它给子进程拷环境用的那张表按大小写区分，调用方
  # 环境块里只要同时挂着 'Path' 和 'PATH'（cmd 里 set 过一次另一种大小写就会出现），它就
  # 当场抛「Item has already been added. Key in dictionary: 'Path' Key being added: 'PATH'」
  # —— 2026-10-30 那次服务就是被这个停在半路的：老进程在前面已经被停掉，新进程根本没起，
  # 屏幕上只剩一坨红字，看不出 :8000 现在是空的。
  # 兜底那条不碰 PowerShell 这张表：直接 Process.Start，环境由 CreateProcess 原样继承，
  # 日志重定向交给 cmd 做，所以环境再怎么脏都影响不到它。
  param([string]$Exe, [string[]]$ExeArgs, [string]$WorkDir, [string]$OutLog, [string]$ErrLog)

  $primary = $null
  try {
    Start-Process -FilePath $Exe -ArgumentList $ExeArgs -WorkingDirectory $WorkDir `
      -WindowStyle Hidden -RedirectStandardOutput $OutLog -RedirectStandardError $ErrLog
    return "Start-Process"
  } catch {
    $primary = $_.Exception.Message
  }
  try {
    Start-ViaCmd -Exe $Exe -ExeArgs $ExeArgs -WorkDir $WorkDir -OutLog $OutLog -ErrLog $ErrLog | Out-Null
  } catch {
    throw @"
两条起进程的路都失败：
  Start-Process: $primary
  cmd 兜底     : $($_.Exception.Message)
"@
  }
  Write-Host "  [restart] 起进程：Start-Process 在这个 shell 里用不了（环境块里挂了一对大小写重复的 Path 键），已改走 cmd 兜底" -ForegroundColor DarkGray
  return "cmd 兜底"
}

function Invoke-LocalInfo {
  # 路径用环境变量传，不拼进 python 源码串：D:\agentscope 里的 \a 会被当转义符吃掉。
  $env:AS_APP = $App
  $out = & (Get-Python) -c "import os,sys,json;sys.path.insert(0,os.environ['AS_APP']);from common import code_stamp;print(json.dumps(code_stamp.compute()))" 2>$null
  if ($LASTEXITCODE -ne 0 -or -not $out) { return $null }
  return (($out | Select-Object -Last 1).Trim() | ConvertFrom-Json)
}

$key = Get-ApiKey
$hdr = if ($key) { @{ "X-API-Key" = $key } } else { $null }
$local = Invoke-LocalInfo

function Show-Status {
  $procId = Get-ListenerPid $Port
  if (-not $procId) {
    Write-Host "  :$Port 空着（没有进程占它）" -ForegroundColor DarkGray
    return
  }
  $p = Get-Process -Id $procId -ErrorAction SilentlyContinue
  Write-Host ("  PID {0}  {1}  起于 {2}" -f $procId, $p.ProcessName,
              $p.StartTime.ToString("yyyy-MM-dd HH:mm:ss")) -ForegroundColor DarkGray
  Write-Host ("  命令行: {0}" -f (Get-CmdLine $procId)) -ForegroundColor DarkGray
  $h = Invoke-Http $HealthUrl $hdr
  $code = $h.data.code
  if (-not $code -or -not $code.stamp) {
    Write-Host "  服务没回代码指纹：请求没过鉴权，或那个进程比这套指纹机制还旧" -ForegroundColor Yellow
    if ($local) { Write-Host "  仓库这一版是 $($local.stamp)（$($local.files) 个文件）" -ForegroundColor DarkGray }
    return
  }
  Write-Host ("  代码指纹 {0}（{1} 个文件，加载于 {2}）" -f $code.stamp, $code.files,
              $code.loaded_at) -ForegroundColor DarkGray
  if (-not $local) {
    Write-Host "  本地指纹算不出来（common/code_stamp.py 没读到）" -ForegroundColor Yellow
  } elseif ($local.stamp -eq $code.stamp) {
    Write-Host "  与仓库一致 OK（$($local.stamp)）" -ForegroundColor Green
  } else {
    # 旧在哪一块要说得出：服务回的是加载那一刻的快照，所以只比两边都有的顶层块
    $stale = @()
    foreach ($k in $code.parts.PSObject.Properties.Name) {
      if ("$($code.parts.$k)" -ne "$($local.parts.$k)") { $stale += $k }
    }
    Write-Host ("  仓库是 {0} —— 服务比代码旧，旧在 {1}；跑本脚本重启" -f $local.stamp,
                ($stale -join "、")) -ForegroundColor Yellow
  }
}

if ($Status) { Show-Status; return }

Write-Host "[restart] 目标 http://127.0.0.1:$Port（仓库指纹 $($local.stamp)）" -ForegroundColor Cyan
$procId = Get-ListenerPid $Port
if ($procId) {
  $cmd = Get-CmdLine $procId
  if ($cmd -notmatch "main\.py") {
    throw ":$Port 上是「$cmd」，不像是本仓库的服务；确认后再手工处理，本脚本不盲停。"
  }
  Write-Host "[restart] 停 PID $procId（$cmd）" -ForegroundColor Yellow
  Stop-Process -Id $procId -Force
  for ($i = 0; $i -lt 40; $i++) {
    if (-not (Get-ListenerPid $Port)) { break }
    Start-Sleep -Milliseconds 250
  }
  $still = Get-ListenerPid $Port
  if ($still) {
    throw "PID $procId 已停，但 :$Port 仍被 PID $still（$(Get-CmdLine $still)）占着；确认后再手工处理。"
  }
  Write-Host "[restart] :$Port 已释放" -ForegroundColor DarkGray
} else {
  Write-Host "[restart] :$Port 本来空着，直接起" -ForegroundColor DarkGray
}

# 日志按次留名：上一个进程还握着旧句柄时，同名重定向会让 Start-Process 直接失败。
$ts = Get-Date -Format "yyyyMMdd-HHmmss"
if (-not (Test-Path $Logs)) { New-Item -ItemType Directory -Path $Logs | Out-Null }
# app/ 里那些是这次改目录之前留下的：能搬就搬走，正在写的那一两个搬不动就等下次重启再搬
# （Windows 上文件被进程握着时 Move 会失败，这里不是报错，是「还没搬完」）。
Get-ChildItem $App -Filter "server.*.log" -ErrorAction SilentlyContinue |
  Move-Item -Destination $Logs -Force -ErrorAction SilentlyContinue
$outLog = Join-Path $Logs "server.$ts.out.log"
$errLog = Join-Path $Logs "server.$ts.err.log"
# 解释器要说出来：仓库的 .venv 和机器上的全局 python 装的是两套依赖（这次 bytes 转义
# 一坏一好就是这么来的）。看不见用的是哪一个，「测试全绿」就描述不了这个在跑的服务。
$py = Get-Python
Write-Host "[restart] 解释器：$py" -ForegroundColor DarkGray

# 环境里带方括号的 NO_PROXY 项要摘掉再交给子进程。httpx 0.28.1 构造 client 时把清单里
# 每一项都当 URL 解析，`[::1]` 被切成 host=空 port=`:1]`，当场抛 InvalidURL —— 而这一次
# 是在框架 lifespan 里抛的，uvicorn 直接「Application startup failed. Exiting」，:8000 根本
# 没监听。裸写 `::1` 是好的，所以只摘方括号那几项， localhost / 网段那些原样留着。
# 这个坑只存在于「由 agent 的 shell 起服务」这条路：那份 NO_PROXY 是 IDE 注进它自己环境的，
# 用户级和机器级都没有（2026-11-06 量过），他自己 cmd 里起的那个进程从来没沾到过。
if ($env:NO_PROXY) {
  $kept = @($env:NO_PROXY -split "," | Where-Object { $_ -notmatch "[\[\]]" -and $_.Trim() })
  if ($kept.Count -lt (($env:NO_PROXY -split ",").Count)) {
    Write-Host ("[restart] NO_PROXY 里的方括号项（httpx 解析不了）已摘掉：{0} -> {1}" -f
                $env:NO_PROXY, ($kept -join ",")) -ForegroundColor DarkGray
    $env:NO_PROXY = $kept -join ","
    if ($env:no_proxy) { $env:no_proxy = $env:NO_PROXY }
  }
}

# 同一族的第二个坑（11-26 现场照出来的）：IDE 的 agent 会话会往自己环境里注一条
# HTTP_PROXY/HTTPS_PROXY（指向 127.0.0.1 上一个带会话密钥的本地代理），由这个 shell 起的
# 服务就继承了它 —— 于是每一次模型调用都绕那个代理，而**代理活得比服务短**：会话一关、
# 密钥一换，请求就死在连接阶段，回出来是 MODEL_CALL_FAILED「All connection attempts failed」，
# 看着像阿里云网关坏了，其实是本机 127.0.0.1 上那个端口没了。同一句需求第二次打就好，
# 就是这个特征。服务要直连公网网关；真需要代理的部署请显式加 -KeepProxy 并把代理配到服务自己身上。
if (-not $KeepProxy) {
  $leaked = @("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy") |
    Where-Object { (Get-Item "Env:$_" -ErrorAction SilentlyContinue).Value }
  if ($leaked.Count -gt 0) {
    $shown = ($leaked | ForEach-Object {
      $v = (Get-Item "Env:$_").Value
      # 只报变量名与代理主机，凭证一位都不打印
      try { "{0}→{1}" -f $_, ([System.Uri]$v).Host } catch { $_ }
    }) -join ", "
    Write-Host ("[restart] 这条 shell 带着 IDE 会话的代理，已从服务子进程环境里摘掉：{0}" -f $shown) -ForegroundColor DarkGray
    $leaked | ForEach-Object { Remove-Item "Env:$_" -ErrorAction SilentlyContinue }
  }
} else {
  Write-Host "[restart] -KeepProxy：服务保留这份代理环境（生产上真需要代理时才这么起）" -ForegroundColor Yellow
}

$how = Start-Server -Exe $py -ExeArgs @("-u", "main.py") -WorkDir $App -OutLog $outLog -ErrLog $errLog
if ($how -ne "Start-Process") {
  # 这条不是报错，是「换了一条路起，已经起来了」。下面那行「与仓库一致 OK」才是判成功的依据。
  Write-Host "[restart] 服务这次由 cmd 兜底起的（不是 Start-Process），功能一样，不用管上面那行" -ForegroundColor Green
}

$up = $false
for ($i = 0; $i -lt 60; $i++) {
  if ((Invoke-Http $HealthUrl $hdr).reached) { $up = $true; break }
  Start-Sleep -Seconds 1
}
if (-not $up) {
  # 到这里老进程一定已经被停掉了，说清楚「现在是断的」并把手工命令给出来，别让人去猜端口。
  # 顺手把日志尾巴抄进这段：起不来的原因基本都写在最后几行（上面那次 httpx 报错就是靠它
  # 一次看到的），但要挑非空行抄 —— 空尾巴会让这段读起来像「没查到原因」。
  $tail = @(Get-Content $errLog -Tail 40 -ErrorAction SilentlyContinue |
            Where-Object { $_.Trim() } | Select-Object -Last 4)
  throw @"
:$Port 一分钟内没起来（老进程已被本脚本停掉，服务现在是断的）。看 $errLog / $outLog
  最后几行：
$($tail -join "`n")
  （DB 不通时接口照样能起，所以这里多半是导入错误或环境里某个值把依赖炸了）。手工起并看回显：
      cd /d $App && "$py" -u main.py
"@
}

Show-Status
# 重启成功的判据不是「端口有人应答」，而是「应答的这一版就是仓库这一版」。只看前者的话，
# 旧进程答 200、新进程其实已经撞 10048 退出，这条链照样走完并回显日志路径 —— 那次假成功
# 就是这么来的。取不到指纹（请求没过鉴权）时不判，上面 Show-Status 已经明说「没验过」。
$served = (Invoke-Http $HealthUrl $hdr).data.code.stamp
if ($local -and $served -and $served -ne $local.stamp) {
  throw @"
:$Port 应答的还是旧那一版（服务 $served / 仓库 $($local.stamp)），这次重启没换成。
  多半是端口被另一个 main.py 进程占着、新进程起不来。先看谁占着：
      Get-NetTCPConnection -LocalPort $Port | Select-Object LocalAddress,State,OwningProcess
  再起并看回显：
      cd /d $App && "$py" -u main.py
"@
}
Write-Host "[restart] 日志：$outLog" -ForegroundColor DarkGray

# 顺手把日志收在 20 份以内：本脚本每次留一份，攒一年就是几百个文件。
Get-ChildItem $Logs -Filter "server.*.log" -ErrorAction SilentlyContinue |
  Sort-Object LastWriteTime -Descending | Select-Object -Skip 20 |
  Remove-Item -Force -ErrorAction SilentlyContinue
