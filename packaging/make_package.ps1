# -*- coding: utf-8 -*-
param(
  [string]$Out = 'D:\DSH\ZhihengPackage',
  [string]$PythonSrc = $env:PAI_PYTHON
)
$ErrorActionPreference = 'Stop'
$Repo = Split-Path -Parent $PSScriptRoot
if (-not $PythonSrc) {
  $cmd = Get-Command python -ErrorAction SilentlyContinue
  if ($cmd) { $PythonSrc = Split-Path -Parent $cmd.Source }
}
if (-not $PythonSrc -or -not (Test-Path $PythonSrc)) { throw '缺少 Python 源目录：请设置 PAI_PYTHON' }

function Assert-Utf8Bom([string]$Path, [string]$Description) {
  $Bytes = [System.IO.File]::ReadAllBytes($Path)
  if ($Bytes.Length -lt 3 -or $Bytes[0] -ne 0xEF -or $Bytes[1] -ne 0xBB -or $Bytes[2] -ne 0xBF) {
    throw "$Description 缺少 UTF-8 BOM：$Path"
  }
}

$InstallerSource = Join-Path $PSScriptRoot 'install_zhiheng.ps1'
$InstallerPackage = Join-Path $Out 'install_zhiheng.ps1'
Assert-Utf8Bom $InstallerSource '安装器源文件'

New-Item -ItemType Directory -Force -Path $Out | Out-Null
$App = Join-Path $Out 'app'
New-Item -ItemType Directory -Force -Path $App | Out-Null
$Exclude = @('data', '.git', '__pycache__', 'python', 'install.log', 'ZhihengPackage', 'evolution-lab', 'workspace', 'reports')
robocopy $Repo $App /E /XD $Exclude /XF *.bak test_install_isolation.ps1 /NFL /NDL /NJH /NJS /NP | Out-Null
if ($LASTEXITCODE -ge 8) { throw "复制程序失败：$LASTEXITCODE" }
$Py = Join-Path $Out 'python'
if (-not (Test-Path (Join-Path $Py 'python.exe'))) {
  robocopy $PythonSrc $Py /E /NFL /NDL /NJH /NJS /NP | Out-Null
  if ($LASTEXITCODE -ge 8) { throw "复制 Python 失败：$LASTEXITCODE" }
}

# 桌面启动器使用独立打包的 Python；在最终运行时目录安装并验证 UI 依赖，
# 不依赖开发机当前环境或 requirements.txt 的间接传递安装状态。
$PyExe = Join-Path $Py 'python.exe'
& $PyExe -m pip install --disable-pip-version-check "pywebview>=5.4,<7" "pystray>=0.19.5,<1" "Pillow>=10,<13"
if ($LASTEXITCODE -ne 0) { throw "安装桌面运行依赖失败：$LASTEXITCODE" }
& $PyExe -c "import webview, pystray, PIL"
if ($LASTEXITCODE -ne 0) { throw "桌面运行依赖验证失败：$LASTEXITCODE" }

Copy-Item $InstallerSource $InstallerPackage -Force
Assert-Utf8Bom $InstallerPackage '安装包内安装器'
Copy-Item (Join-Path $PSScriptRoot 'uninstall_zhiheng.ps1') (Join-Path $Out 'uninstall_zhiheng.ps1') -Force
@'
@echo off
cd /d "%~dp0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0install_zhiheng.ps1"
pause
'@ | Set-Content -Path (Join-Path $Out 'install.bat') -Encoding ascii
Write-Host "安装包已生成：$Out"
Write-Host "启动：$Out\install.bat"
