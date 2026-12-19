$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root
python packaging/make_icons.py
python -m PyInstaller --noconfirm --clean packaging/spruce.spec
$Stage = Join-Path $Root "dist\Spruce-windows-x64"
if (Test-Path $Stage) { Remove-Item -Recurse -Force $Stage }
New-Item -ItemType Directory -Path $Stage | Out-Null
Copy-Item -Recurse (Join-Path $Root "dist\Spruce\*") $Stage
Compress-Archive -Path (Join-Path $Stage "*") -DestinationPath (Join-Path $Root "dist\Spruce-windows-x64.zip") -Force
Write-Output (Join-Path $Root "dist\Spruce-windows-x64.zip")
