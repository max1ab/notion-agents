# Launcher for the Windows scheduled task "notion-agent" (hidden, logs to .state\service.log).
$ErrorActionPreference = "Continue"
$root = Split-Path -Parent $PSScriptRoot
$python = "C:\Users\19904\AppData\Local\Programs\Python\Python312\python.exe"
Set-Location -LiteralPath $root
New-Item -ItemType Directory -Force (Join-Path $root ".state") | Out-Null
# cmd redirection keeps stderr log lines readable; PowerShell wraps native stderr as errors.
& cmd.exe /c "`"$python`" -X utf8 -m notion_agent --config `"$root\config.toml`" run >> `"$root\.state\service.log`" 2>&1"
