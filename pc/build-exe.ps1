# Builds pc\dist\DirectADB.exe in a clean virtual environment.
# Uses a python.org Python (not Anaconda): an Anaconda base makes PyInstaller bundle unrelated
# DLLs (Intel MKL, MS-MPI, TBB, ...) into the exe.
#   .\build-exe.ps1                 # uses `py -3.13`
#   .\build-exe.ps1 -Python C:\path\to\python.exe
param([string]$Python = "")
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$venv = Join-Path $PSScriptRoot ".venv-build"
if (-not (Test-Path (Join-Path $venv "Scripts\python.exe"))) {
    if ($Python) { & $Python -m venv $venv } else { & py -3.13 -m venv $venv }
    if ($LASTEXITCODE -ne 0) { throw "venv creation failed" }
}
$vpy = Join-Path $venv "Scripts\python.exe"
& $vpy -m pip install --disable-pip-version-check -q -r requirements-build.txt
if ($LASTEXITCODE -ne 0) { throw "pip install failed" }

& $vpy -m PyInstaller --noconfirm --clean --onefile --windowed --uac-admin --name DirectADB `
    --icon "assets\wireless-adb.ico" `
    --add-data "scripts;scripts" --add-data "assets;assets" run_gui.py
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed" }
Write-Host "Built: $PSScriptRoot\dist\DirectADB.exe"
