# Build standalone Windows binary (dist\omnigpt.exe)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "  OmniGPT VPS - Windows Standalone Binary Builder" -ForegroundColor Cyan
Write-Host "============================================================" -ForegroundColor Cyan

python -m pip install --quiet pyinstaller
if (Test-Path build) { Remove-Item -Recurse -Force build }
if (Test-Path dist) { Remove-Item -Recurse -Force dist }

python -m PyInstaller --clean --noconfirm omnigpt.spec

Write-Host ""
Write-Host "SUCCESS! Standalone binary built at: $PSScriptRoot\dist\omnigpt.exe" -ForegroundColor Green
& "$PSScriptRoot\dist\omnigpt.exe" version
