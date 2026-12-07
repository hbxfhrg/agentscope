<#
.SYNOPSIS
  宏视 ECS 一键发布的入口（真正的逻辑在 scripts/deploy_ecs.sh）

  为什么拆两层：发布要在远端跑带引号、带 $(...)、还带中文目录名的 shell。PowerShell
  把这种字符串当参数交给 ssh.exe 时会吞掉内层双引号（远端报
  `syntax error near unexpected token '('`），中文还会按 ANSI 码页转成问号。
  Git bash 本身是 UTF-8 的，所以 shell 逻辑写在 .sh 里，这一层只做参数转发。

  用法：
    powershell -File scripts\deploy_ecs.ps1              # 快照 → 打包 → 覆盖 → 重启 → 逐样回读
    powershell -File scripts\deploy_ecs.ps1 -Status      # 只比对三样，不动任何东西
    powershell -File scripts\deploy_ecs.ps1 -DryRun      # 说要做什么，不真做
    powershell -File scripts\deploy_ecs.ps1 -AllowDirty  # 明知要带未提交改动上台时才用
#>
param(
  [switch]$Status,
  [switch]$DryRun,
  [switch]$AllowDirty,
  [int]$Keep = 2
)

$Bash = "C:\Program Files\Git\bin\bash.exe"
if (-not (Test-Path $Bash)) { $Bash = "bash.exe" }
$Args2 = @()
if ($Status) { $Args2 += "--status" }
if ($DryRun) { $Args2 += "--dry-run" }
if ($AllowDirty) { $Args2 += "--allow-dirty" }
$Args2 += @("--keep", "$Keep")

$Script = (Join-Path $PSScriptRoot "deploy_ecs.sh") -replace "\\", "/"
& $Bash $Script @Args2
exit $LASTEXITCODE
