#requires -Version 5.1
<#
wb-lead-collab 一键全量回归
用法（任意目录）：
  pwsh -NoProfile -File "<技能目录>\scripts\run_all_tests.ps1"            # 离线全量（默认，不碰真实窗口）
  pwsh -NoProfile -File "<技能目录>\scripts\run_all_tests.ps1" -Quick     # 仅 py_compile + 版本/自检冒烟
  pwsh -NoProfile -File "<技能目录>\scripts\run_all_tests.ps1" -Live -LiveChatJson "<专用会话 chat.json 路径>"
        # 真机回归（需显式指定专用会话；不配直接失败退出，绝不落到用户协作会话）
#>
param(
    [switch]$Quick,
    [switch]$Live,
    [string]$LiveChatJson = "",
    [string]$Python = ""
)
$ErrorActionPreference = "Continue"
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}
$Root = $PSScriptRoot
if (-not $Python) {
    $cand = "C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe"
    $Python = if (Test-Path -LiteralPath $cand) { $cand } else { "python" }
}
$env:PYTHONPYCACHEPREFIX = Join-Path $env:TEMP "wlb_pycache"
Set-Location -LiteralPath $Root

$compileFiles = @("wlb.py", "knock.py", "sub.py", "msgbox.py", "version.py",
                  "tests\test_wlb_offline.py", "tests\live\live_run.py")

if ($Live) {
    if (-not $LiveChatJson -or -not (Test-Path -LiteralPath $LiveChatJson)) {
        Write-Host "[FAIL] -Live 必须显式指定 -LiveChatJson <专用会话 chat.json>（文件须存在）；绝不默认落到用户协作会话" -ForegroundColor Red
        exit 2
    }
    Write-Host "== [1/2] py_compile ==" -ForegroundColor Cyan
    & $Python -X utf8 -m py_compile @compileFiles
    $compileRc = $LASTEXITCODE
    if ($compileRc -eq 0) { Write-Host "  [OK] py_compile" -ForegroundColor Green }
    else { Write-Host "  [FAIL] py_compile rc=$compileRc" -ForegroundColor Red; exit 1 }
    Write-Host "== [2/2] 真机回归（专用会话：$LiveChatJson；结果写 logs\live_<date>.json） ==" -ForegroundColor Cyan
    & $Python -X utf8 "tests\live\live_run.py" --live-chat-json $LiveChatJson
    $liveRc = $LASTEXITCODE
    if ($liveRc -eq 0) { Write-Host "真机回归全部通过" -ForegroundColor Green; exit 0 }
    Write-Host "真机回归有失败：rc=$liveRc" -ForegroundColor Red
    exit 1
}

Write-Host "== [1/2] py_compile ==" -ForegroundColor Cyan
& $Python -X utf8 -m py_compile @compileFiles
$compileRc = $LASTEXITCODE
if ($compileRc -eq 0) { Write-Host "  [OK] py_compile" -ForegroundColor Green }
else { Write-Host "  [FAIL] py_compile rc=$compileRc" -ForegroundColor Red; exit 1 }

if ($Quick) {
    Write-Host "== [2/2] 冒烟（version / doctor） ==" -ForegroundColor Cyan
    & $Python -X utf8 "wlb.py" --version
    & $Python -X utf8 "wlb.py" doctor
    $rc = $LASTEXITCODE
    if ($rc -eq 0) { Write-Host "  [OK] 冒烟" -ForegroundColor Green; exit 0 }
    Write-Host "  [FAIL] 冒烟 rc=$rc" -ForegroundColor Red; exit 1
}

Write-Host "== [2/2] 离线全量回归（test_wlb_offline.py，不碰真实窗口） ==" -ForegroundColor Cyan
& $Python -X utf8 "tests\test_wlb_offline.py"
$testRc = $LASTEXITCODE
if ($testRc -eq 0) { Write-Host "离线全量通过" -ForegroundColor Green; exit 0 }
Write-Host "离线全量有失败：rc=$testRc" -ForegroundColor Red
exit 1
