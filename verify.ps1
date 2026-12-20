[CmdletBinding()]
param(
    [switch]$Step0Only
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8

$Root = Split-Path -Parent $MyInvocation.MyCommand.Path

function Resolve-LivepairPython {
    $candidates = @()
    if ($env:LIVEPAIR_PYTHON) { $candidates += $env:LIVEPAIR_PYTHON }
    $candidates += (Join-Path $Root "01_项目源码\.venv\Scripts\python.exe")
    $candidates += (Join-Path $Root ".venv\Scripts\python.exe")
    foreach ($p in $candidates) {
        if ($p -and (Test-Path $p)) { return $p }
    }
    return "python"
}

$PyExe = Resolve-LivepairPython

Push-Location $Root
try {
    Write-Host "=== [0/3] 工程红线与视觉反模式门禁 (qa-kit) ==="
    $qaRedlines = [System.IO.Path]::GetFullPath((Join-Path $Root "..\..\tool\qa-kit\redlines.ps1"))
    if (Test-Path -LiteralPath $qaRedlines) {
        & $qaRedlines -ProjectRoot $Root
        if ($LASTEXITCODE -ne 0) { throw "红线/视觉门禁未通过 ($LASTEXITCODE)" }
    } else {
        Write-Host "[SKIP] 未检测到外部 qa-kit 脚本，跳过本地扩展红线检查" -ForegroundColor DarkGray
    }
    if ($Step0Only) { Write-Host "`n[PASS] livepair 第 0 步通过" -ForegroundColor Green; exit 0 }

    Write-Host "`n=== [1/3] 前端 JS 语法检查与 Python 编译检查 ==="
    & node "scripts\check_js.mjs"
    if ($LASTEXITCODE -ne 0) { throw "JS 语法检查失败" }
    & $PyExe -m compileall -q "01_项目源码\app"
    if ($LASTEXITCODE -ne 0) { throw "Python 编译检查失败" }

    Write-Host "`n=== [2/3] 核心 Web 接口与性能门禁单元测试 ==="
    Push-Location (Join-Path $Root "01_项目源码")
    try {
        & $PyExe -m unittest tests.test_web_api tests.test_perf_and_facets tests.test_studio_v2_and_perf tests.test_v4_categories_and_providers tests.test_undo_and_cross_match tests.test_executor -q
        if ($LASTEXITCODE -ne 0) { throw "核心单元测试失败" }
    } finally {
        Pop-Location
    }

    Write-Host "`n=== [3/3] 真实界面启动、自动点击与截屏验收 ==="
    & node "scripts\smoke_ui.mjs"
    if ($LASTEXITCODE -ne 0) { throw "界面冒烟验收失败" }

    Write-Host "`n[PASS] livepair 全部验收项通过" -ForegroundColor Green
} finally {
    Pop-Location
}
