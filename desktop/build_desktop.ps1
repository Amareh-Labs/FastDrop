$ErrorActionPreference = "Stop"
$DesktopDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RootDir = Split-Path -Parent $DesktopDir
$DistDir = Join-Path $RootDir "dist"
$BuildTmp = Join-Path $DesktopDir "build_tmp"
$PayloadDir = Join-Path $DesktopDir "dist_payload"

New-Item -ItemType Directory -Force -Path $DistDir, $BuildTmp, $PayloadDir | Out-Null

Write-Host "1/2 Building FastDrop.exe (Desktop App)..."
python -m PyInstaller `
    --noconfirm `
    --clean `
    --onefile `
    --windowed `
    --name "FastDrop" `
    --icon "$DesktopDir\assets\icon.ico" `
    --add-data "$DesktopDir\assets;assets" `
    --distpath "$PayloadDir" `
    --workpath "$BuildTmp\app" `
    --specpath "$BuildTmp" `
    "$DesktopDir\hamersal_app.py"

if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed for FastDrop.exe" }

Copy-Item "$PayloadDir\FastDrop.exe" "$DistDir\FastDrop_Portable_Windows.exe" -Force
Copy-Item "$DesktopDir\assets\icon.ico" "$PayloadDir\icon.ico" -Force

Write-Host "2/2 Building FastDrop_Setup_Windows.exe (Installer)..."
python -m PyInstaller `
    --noconfirm `
    --clean `
    --onefile `
    --windowed `
    --name "FastDrop_Setup_Windows" `
    --icon "$DesktopDir\assets\icon.ico" `
    --add-data "$PayloadDir\FastDrop.exe;." `
    --add-data "$PayloadDir\icon.ico;." `
    --add-data "$DesktopDir\assets\fonts;fonts" `
    --distpath "$DistDir" `
    --workpath "$BuildTmp\setup" `
    --specpath "$BuildTmp" `
    "$DesktopDir\installer.py"

if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed for FastDrop_Setup_Windows.exe" }

Write-Host "Desktop build complete:"
Get-ChildItem "$DistDir\FastDrop*.exe" | Select-Object Name, Length
