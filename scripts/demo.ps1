# 一键起演示工作台（Windows）
#
#   .\scripts\demo.ps1                 # 建演示库 → 起服务 → 打开浏览器
#   .\scripts\demo.ps1 -Port 8123      # 换端口
#   .\scripts\demo.ps1 -Reset          # 重建演示库
#
# 演示库与开发库分开（medgate/data/demo.db），不会污染 medgate/data/medgate.db。
param(
    [int]$Port = 8000,
    [switch]$Reset,
    [switch]$NoBrowser
)

$ErrorActionPreference = "Stop"
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"
$root = Split-Path -Parent $PSScriptRoot
Push-Location $root

function Get-Python {
    $candidates = @()
    if ($env:MEDGATE_PYTHON) { $candidates += $env:MEDGATE_PYTHON }
    $candidates += @("py -3.12", "py -3.11", "python3.12", "python3.11", "python3", "python")
    foreach ($c in $candidates) {
        $parts = $c -split " "
        $exe = $parts[0]
        $argList = @()
        if ($parts.Count -gt 1) { $argList = $parts[1..($parts.Count - 1)] }
        try {
            $ver = & $exe @argList -c "import sys;print('%d.%d' % sys.version_info[:2])" 2>$null
            if ($LASTEXITCODE -eq 0 -and $ver) {
                $p = $ver.Trim().Split(".")
                if ([int]$p[0] -gt 3 -or ([int]$p[0] -eq 3 -and [int]$p[1] -ge 11)) {
                    return @{ Exe = $exe; Args = $argList }
                }
            }
        } catch { }
    }
    throw "未找到 Python >= 3.11，请设置 MEDGATE_PYTHON 环境变量"
}

$base = Get-Python
$venv = Join-Path $root ".venv"
$venvPy = Join-Path $venv "Scripts\python.exe"
if (-not (Test-Path $venvPy)) {
    Write-Host "[1/4] 创建虚拟环境"
    & $base.Exe @($base.Args + @("-m", "venv", $venv))
}
Write-Host "[2/4] 安装依赖"
& $venvPy -m pip install --quiet --disable-pip-version-check -e "./medgate[dev]"
if ($LASTEXITCODE -ne 0) { Write-Error "依赖安装失败"; Pop-Location; exit 1 }

Write-Host "[3/4] 装载演示种子"
if ($Reset) {
    & $venvPy scripts/demo_seed.py --reset
} else {
    & $venvPy scripts/demo_seed.py
}
if ($LASTEXITCODE -ne 0) { Write-Error "演示种子装载失败"; Pop-Location; exit 1 }

$env:DATABASE_URL = "sqlite:///$($root.Replace('\','/'))/medgate/data/demo.db"
$url = "http://127.0.0.1:$Port/console/"

# 端口占用检查：占用时报清楚是哪一步占了，不要让人对着白屏猜
$busy = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
if ($busy) {
    Write-Error "端口 $Port 已被占用（PID $($busy.OwningProcess -join ',')）。换一个端口：.\scripts\demo.ps1 -Port 8123"
    Pop-Location; exit 1
}

Write-Host "[4/4] 启动演示工作台 → $url"
Write-Host "     演示账户（令牌公开，仅供演示）：李医保 / 张药师 / 王维护"
Write-Host "     停止：Ctrl+C"

# **服务就绪后再开浏览器**：此前是先开浏览器再起服务，
# 页面在服务起来之前就已经加载过一次，用户看到的是"无法连接"。
$proc = Start-Process -FilePath $venvPy -ArgumentList @(
    "-m", "uvicorn", "medgate.api:app", "--host", "127.0.0.1", "--port", "$Port"
) -WorkingDirectory $root -WindowStyle Hidden -PassThru
try {
    $ready = $false
    for ($i = 0; $i -lt 60; $i++) {
        Start-Sleep -Milliseconds 500
        if ($proc.HasExited) { break }
        try {
            $resp = Invoke-WebRequest "http://127.0.0.1:$Port/ready" -UseBasicParsing -TimeoutSec 2
            if ($resp.StatusCode -eq 200) { $ready = $true; break }
        } catch { }
    }
    if (-not $ready) {
        Write-Error "服务未在 30 秒内就绪（可能结构自检未通过，请看 medgate/data/demo.db 旁的日志）"
    } else {
        Write-Host "     服务已就绪"
        if (-not $NoBrowser) { Start-Process $url }
    }
    Wait-Process -Id $proc.Id
} finally {
    if (-not $proc.HasExited) { Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue }
}
Pop-Location
