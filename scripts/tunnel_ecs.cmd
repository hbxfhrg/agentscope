@echo off
rem 隧道循环的启动壳：给 cmd start 和「每用户启动项」用的都是它。
rem 为什么多这一层 .cmd：这台机器的 cmd 环境块里同时有 Path 和 PATH，
rem PowerShell 的 Start-Process 会抛「Key in dictionary: 'Path'」，
rem 所以起进程一律走 .cmd 壳（和 scripts\restart.ps1 里 Start-ViaCmd 同一个道理）。
powershell -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File "%~dp0tunnel_ecs.ps1"
