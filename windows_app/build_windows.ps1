<#
.SYNOPSIS
    Builds the VYNL Windows standalone application (dist\VYNL\VYNL.exe).

.DESCRIPTION
    Creates a fresh, throwaway virtual environment under windows_app\build\venv,
    installs the receiver's runtime requirements plus a pinned PyInstaller, and
    builds VYNL.spec. All paths are relative to this script.

    Environment overrides:
      VYNL_PYTHON          interpreter command (default: "py -3.11", else "python")
      PYINSTALLER_VERSION  PyInstaller version to pin (default below)
      VYNL_KEEP_VENV=1     reuse the existing build venv
#>

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

function Invoke-Checked {
    param([string]$Exe, [string[]]$Arguments)
    & $Exe @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Command failed ($LASTEXITCODE): $Exe $($Arguments -join ' ')" }
}

$ScriptDir   = $PSScriptRoot
$ProjectRoot = Split-Path -Parent $ScriptDir
$Requirements = Join-Path $ProjectRoot "python_receiver\requirements-now-playing.txt"
$Spec        = Join-Path $ScriptDir "VYNL.spec"
$BuildRoot   = Join-Path $ScriptDir "build"
$VenvDir     = Join-Path $BuildRoot "venv"
$WorkDir     = Join-Path $BuildRoot "pyinstaller"
$DistDir     = Join-Path $ScriptDir "dist"
$PyInstallerVersion = if ($env:PYINSTALLER_VERSION) { $env:PYINSTALLER_VERSION } else { "6.22.3" }

# Pick the base interpreter. Python 3.11 is the validated version
# (ShazamIO's native module crashed under 3.14).
if ($env:VYNL_PYTHON) {
    $BasePython = @($env:VYNL_PYTHON)
} elseif (Get-Command py -ErrorAction SilentlyContinue) {
    $BasePython = @("py", "-3.11")
} elseif (Get-Command python -ErrorAction SilentlyContinue) {
    $BasePython = @("python")
} else {
    throw "Python 3.11 not found. Install it from python.org or set VYNL_PYTHON."
}
$BaseExe  = $BasePython[0]
$BaseArgs = @($BasePython | Select-Object -Skip 1)

Write-Host "==> Building VYNL for Windows" -ForegroundColor Cyan
New-Item -ItemType Directory -Force -Path $BuildRoot, $DistDir | Out-Null

$VenvPython = Join-Path $VenvDir "Scripts\python.exe"
if ($env:VYNL_KEEP_VENV -ne "1" -or -not (Test-Path $VenvPython)) {
    if (Test-Path $VenvDir) { Remove-Item -Recurse -Force $VenvDir }
    Write-Host "[*] Creating build venv..." -ForegroundColor Yellow
    Invoke-Checked $BaseExe ($BaseArgs + @("-m", "venv", $VenvDir))
}

Write-Host "[*] Installing requirements..." -ForegroundColor Yellow
Invoke-Checked $VenvPython @("-m", "pip", "install", "--quiet", "--upgrade", "pip")
Invoke-Checked $VenvPython @("-m", "pip", "install", "--quiet", "-r", $Requirements, "pyinstaller==$PyInstallerVersion")

Write-Host "[*] Packaging with PyInstaller..." -ForegroundColor Yellow
Push-Location $ScriptDir
try {
    Invoke-Checked $VenvPython @("-m", "PyInstaller", "--noconfirm", "--clean",
        "--workpath", $WorkDir, "--distpath", $DistDir, $Spec)
} finally {
    Pop-Location
}

$Exe = Join-Path $DistDir "VYNL\VYNL.exe"
if (-not (Test-Path $Exe)) { throw "Build finished but $Exe is missing." }

Write-Host ""
Write-Host "Built: $Exe" -ForegroundColor Green
Write-Host "Distribute the whole dist\VYNL\ folder. Logs: %LOCALAPPDATA%\VYNL\logs\vynl.log" -ForegroundColor Green
