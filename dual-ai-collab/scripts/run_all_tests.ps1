#requires -Version 7.0
<#
双智能体协同：一键全量回归脚本（技能版）
用法（任意目录）：
  pwsh -NoProfile -File "<技能目录>\scripts\run_all_tests.ps1"          # 离线全量（默认，不碰真实窗口）
  pwsh -NoProfile -File "<技能目录>\scripts\run_all_tests.ps1" -Quick   # 只跑 py_compile + gate3
  pwsh -NoProfile -File "<技能目录>\scripts\run_all_tests.ps1" -Live    # 真机回归（tests\live\，需独占时间窗）
#>
param(
    [switch]$Quick,
    [switch]$Live,
    [string]$Python = "C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe"
)
$ErrorActionPreference = "Continue"
$Root = $PSScriptRoot
if (-not (Test-Path -LiteralPath $Python)) { $Python = "python" }
# 技能目录层级深，把 pyc 缓存指到短临时目录，避免 Windows 路径超长
$env:PYTHONPYCACHEPREFIX = Join-Path $env:TEMP "dab_pycache"
Set-Location -LiteralPath $Root

if ($Live) {
    Write-Host "== [1/2] py_compile（含 tests\live\live_run.py） ==" -ForegroundColor Cyan
    & $Python -X utf8 -m py_compile dab.py bridge.py msgbox.py wb_chat.py wait_file.py watch_reply.py version.py tests\live\live_run.py
    $compileRc = $LASTEXITCODE
    if ($compileRc -eq 0) { Write-Host "  [OK] py_compile" -ForegroundColor Green }
    else { Write-Host "  [FAIL] py_compile rc=$compileRc" -ForegroundColor Red }
    Write-Host "== [2/2] 真机回归（tests\live\，独占时间窗 + 专用会话；结果写 logs\live_<date>.json） ==" -ForegroundColor Cyan
    & $Python -X utf8 "tests\live\live_run.py"
    $liveRc = $LASTEXITCODE
    if ($compileRc -eq 0 -and $liveRc -eq 0) {
        Write-Host "真机回归全部通过（结果见 logs\live_<date>.json）" -ForegroundColor Green
        exit 0
    } else {
        Write-Host "真机回归有失败：py_compile rc=$compileRc，live rc=$liveRc" -ForegroundColor Red
        exit 1
    }
}

Write-Host "== [1/2] py_compile ==" -ForegroundColor Cyan
& $Python -X utf8 -m py_compile dab.py bridge.py msgbox.py wb_chat.py wait_file.py watch_reply.py version.py
$compileRc = $LASTEXITCODE
if ($compileRc -eq 0) { Write-Host "  [OK] py_compile" -ForegroundColor Green }
else { Write-Host "  [FAIL] py_compile rc=$compileRc" -ForegroundColor Red }

$suites = if ($Quick) {
    @("test_gate3.py")
} else {
    @("test_v4_1_offline.py", "test_v4_offline.py", "test_v3_offline.py", "test_revise_offline.py",
      "test_bridge_v2.py", "test_edge.py", "test_gate3.py", "test_wait_file.py",
      "test_watch_reply.py", "test_wb_chat_offline.py", "test_guard_fix.py",
      "test_atomic_gate.py", "test_dab_chat_model.py", "test_model_switch.py",
      "test_version_report.py", "test_v6_batch2.py", "test_v6_1_offline.py", "run_demo.py")
}
Write-Host "== [2/2] 测试套件（$($suites.Count) 个） ==" -ForegroundColor Cyan
$failed = 0
foreach ($t in $suites) {
    $out = & $Python -X utf8 "tests\$t" 2>&1
    $rc = $LASTEXITCODE
    $tail = ($out | Select-Object -Last 1)
    if ($rc -eq 0) { Write-Host "  [OK]   $t :: $tail" -ForegroundColor Green }
    else {
        $failed++
        Write-Host "  [FAIL] $t (rc=$rc) :: $tail" -ForegroundColor Red
        $out | Select-Object -Last 15 | ForEach-Object { Write-Host "         $_" -ForegroundColor DarkYellow }
    }
}
Write-Host ""
if ($compileRc -eq 0 -and $failed -eq 0) {
    Write-Host "全部通过（py_compile + $($suites.Count) 个套件）" -ForegroundColor Green
    exit 0
} else {
    Write-Host "有失败：py_compile rc=$compileRc，套件失败 $failed 个" -ForegroundColor Red
    exit 1
}
