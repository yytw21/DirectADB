# Regenerates THIRD_PARTY_NOTICES.txt in the repo root. Run after pc\build-exe.ps1 (it reads the
# license files of the exact Python / Pillow / qrcode in pc\.venv-build).
#   - DirectADB.exe: Python runtime + Pillow + qrcode (from the build venv), PyInstaller note
#   - bin\wfd-host.exe: Rust crates via cargo-about (licenses/about.toml, licenses/about.hbs)
#   - bin\scrcpy, bin\gnirehtet: licenses/bundled-tools.txt (hand-maintained; update when you
#     upgrade scrcpy or gnirehtet), plus the full Apache-2.0 and LGPL-2.1 texts
# Needs: cargo install cargo-about --locked --features cli
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$lic = $PSScriptRoot
$venv = Join-Path $root "pc\.venv-build"
if (-not (Test-Path $venv)) { throw "Build venv missing: run pc\build-exe.ps1 first" }

function Read-Text($path) { (Get-Content $path -Raw -Encoding UTF8) -replace "`r`n", "`n" }
function Section($title) { "`n################################################################################`n# $title`n################################################################################`n`n" }
function Sub($title) { "`n--------------------------------------------------------------------------------`n$title`n--------------------------------------------------------------------------------`n" }

$pyHome = ((Get-Content (Join-Path $venv "pyvenv.cfg")) | Where-Object { $_ -match '^home\s*=' }) -replace '^home\s*=\s*', ''
$pyVer = (& (Join-Path $venv "Scripts\python.exe") -c "import platform;print(platform.python_version())").Trim()
$site = Join-Path $venv "Lib\site-packages"
$pillow = Get-ChildItem $site -Directory -Filter "pillow-*.dist-info" | Select-Object -First 1
$qrcode = Get-ChildItem $site -Directory -Filter "qrcode-*.dist-info" | Select-Object -First 1
$pyi = Get-ChildItem $site -Directory -Filter "pyinstaller-*.dist-info" | Select-Object -First 1

$rust = Join-Path $env:TEMP "directadb-wfd-notices.txt"
Push-Location $root
try {
    cargo about generate --locked --fail --manifest-path pc/wfd-host/Cargo.toml -c licenses/about.toml licenses/about.hbs -o $rust
    if ($LASTEXITCODE -ne 0) { throw "cargo about failed ($LASTEXITCODE)" }
} finally { Pop-Location }

$sb = New-Object System.Text.StringBuilder
[void]$sb.Append(@"
DirectADB - Third-Party Notices
===============================

DirectADB itself is licensed under the MIT License (see LICENSE).

The DirectADB installer also ships third-party open-source software. Their
copyright notices and license texts are reproduced below, as those licenses
require. The components in bin\scrcpy and bin\gnirehtet are separate programs
that DirectADB runs; they are redistributed unmodified.

Contents
  1. DirectADB.exe   - Python $pyVer runtime, Pillow, qrcode (packaged with PyInstaller)
  2. bin\wfd-host.exe - Rust crates
  3. bin\scrcpy       - scrcpy, adb, SDL3, FFmpeg (LGPL), libusb (LGPL)
  4. bin\gnirehtet    - gnirehtet
  5. Full license texts: Apache License 2.0, GNU LGPL 2.1

"@)
[void]$sb.Append((Section "1. DirectADB.exe"))
[void]$sb.Append("DirectADB.exe is a PyInstaller bundle containing the Python runtime and the packages below.`n")
[void]$sb.Append((Sub "Python $pyVer (python.org Windows build, incl. OpenSSL, libffi, Tcl/Tk, zlib)"))
[void]$sb.Append((Read-Text (Join-Path $pyHome "LICENSE.txt")))
[void]$sb.Append((Sub "Pillow ($($pillow.Name -replace '\.dist-info$','')) and the libraries bundled in its wheel"))
[void]$sb.Append((Read-Text (Join-Path $pillow.FullName "licenses\LICENSE")))
[void]$sb.Append((Sub "qrcode ($($qrcode.Name -replace '\.dist-info$',''))"))
[void]$sb.Append((Read-Text (Join-Path $qrcode.FullName "LICENSE")))
[void]$sb.Append((Sub "PyInstaller bootloader ($($pyi.Name -replace '\.dist-info$',''))"))
[void]$sb.Append(@"
The executable's startup code is the PyInstaller bootloader, licensed under the GNU GPL v2 or
later WITH the PyInstaller bootloader exception, which permits distributing the resulting
executable under any license. https://github.com/pyinstaller/pyinstaller/blob/develop/COPYING.txt

"@)
[void]$sb.Append((Section "2. bin\wfd-host.exe (Rust crates)"))
[void]$sb.Append("Where a crate offers a choice of licenses, it is listed under the one it is used under.`n`nLicense summary:`n")
[void]$sb.Append((Read-Text $rust))
[void]$sb.Append("`n")
[void]$sb.Append((Read-Text (Join-Path $lic "bundled-tools.txt")))
[void]$sb.Append((Section "5a. Apache License 2.0"))
[void]$sb.Append((Read-Text (Join-Path $lic "Apache-2.0.txt")))
[void]$sb.Append((Section "5b. GNU LGPL 2.1"))
[void]$sb.Append((Read-Text (Join-Path $lic "LGPL-2.1.txt")))

[System.IO.File]::WriteAllText((Join-Path $root "THIRD_PARTY_NOTICES.txt"), $sb.ToString(), (New-Object System.Text.UTF8Encoding $false))
Write-Host "Wrote THIRD_PARTY_NOTICES.txt"
