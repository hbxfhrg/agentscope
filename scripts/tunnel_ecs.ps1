# 本机到宏视测试 ECS 的常驻端口转发：http://127.0.0.1:18000  ->  机器内网 127.0.0.1:8000
#
# 为什么要它：那台机器的安全组只放行了 22，8000 不对公网开（这是对的），所以看后台
# 只能走隧道。以前隧道跑在助手起的进程里，助手一轮会话结束进程被回收，隧道就没了 ——
# 你看到的「又断了」是这个原因，不是网络不稳（服务器侧 uptime 21 小时没重启）。
#
# 这一份的稳定性来自三处：
#   1. 专用免密钥 `~/.ssh/hongshiai_ecs`（不带口令），所以断线重连不需要人输密码；
#   2. `ServerAliveInterval=15` —— 服务器侧 `ClientAliveInterval 0` 不发保活，
#      中间那道 NAT 会把空闲连接掐掉，客户端必须自己保活；
#   3. 外层 while 循环 + 计划任务（登录时启动），ssh 进程退出后 5 秒再起一条。
#
# 手工用法：
#   powershell -File scripts\tunnel_ecs.ps1              # 前台跑（调试用）
#   powershell -File scripts\tunnel_ecs.ps1 -Check       # 只看现在通不通
# 计划任务（开机自启）：
#   schtasks /Create /F /TN hongshiai-tunnel /SC ONLOGON /TR "powershell -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File D:\agentscope\scripts\tunnel_ecs.ps1"
#   schtasks /Run /TN hongshiai-tunnel
param([switch]$Check)

$Key = Join-Path $env:USERPROFILE ".ssh\hongshiai_ecs"
$Ssh = "C:\Program Files\Git\usr\bin\ssh.exe"
if (-not (Test-Path $Ssh)) { $Ssh = "ssh.exe" }          # Windows 自带那份也能用
$Target = "root@8.136.226.220"
$Local = 18000
$Log = "D:\agentscope\logs\tunnel_ecs.log"

function Test-Tunnel {
    try {
        $r = Invoke-WebRequest -Uri "http://127.0.0.1:$Local/web/" -TimeoutSec 6 -UseBasicParsing
        return $r.StatusCode
    } catch { return 0 }
}

if ($Check) {
    $code = Test-Tunnel
    if ($code -eq 200) { "隧道正常：http://127.0.0.1:$Local/web/ 回 200" }
    else { "隧道不通（HTTP $code）。看 $Log 末尾，或跑 schtasks /Run /TN hongshiai-tunnel" }
    exit 0
}

"[{0}] 隧道循环启动（本机 {1} -> 机器内网 8000）" -f (Get-Date -Format "MM-dd HH:mm:ss"), $Local |
    Add-Content $Log

while ($true) {
    # 已经在听了就不再起第二条，避免计划任务和手工启动互相抢端口
    if ((Test-Tunnel) -eq 200) {
        Start-Sleep -Seconds 30
        continue
    }
    "[{0}] 起 ssh（上一条已退出）" -f (Get-Date -Format "MM-dd HH:mm:ss") | Add-Content $Log
    & $Ssh -i $Key -o BatchMode=yes -o StrictHostKeyChecking=accept-new `
        -o ExitOnForwardFailure=yes -o ServerAliveInterval=15 -o ServerAliveCountMax=4 `
        -o ConnectTimeout=15 -N -L "${Local}:127.0.0.1:8000" $Target
    "[{0}] ssh 退出，5 秒后重连" -f (Get-Date -Format "MM-dd HH:mm:ss") | Add-Content $Log
    Start-Sleep -Seconds 5
}
