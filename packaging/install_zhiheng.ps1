# -*- coding: utf-8 -*-
param(
  [string]$Target = (Join-Path $env:LOCALAPPDATA 'Programs\Zhiheng'),
  [switch]$NoShortcut
)
$ErrorActionPreference = 'Stop'
$Root = $PSScriptRoot
$AppSrc = Join-Path $Root 'app'
if (-not (Test-Path $AppSrc)) { $AppSrc = $Root }
$PySrc = Join-Path $Root 'python'
if (-not (Test-Path $PySrc)) {
  if ($env:PAI_PYTHON -and (Test-Path $env:PAI_PYTHON)) {
    $PySrc = $env:PAI_PYTHON
  } else {
    throw "缺少内置 Python：请使用完整安装包，或设置 PAI_PYTHON 指向 python 目录"
  }
}
$Log = Join-Path $Root 'install.log'
function Log($m) { Add-Content -Path $Log -Value ("{0} {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $m) }
$VersionFile = Join-Path $AppSrc 'version.json'
$Version = if (Test-Path $VersionFile) { (Get-Content $VersionFile -Raw -Encoding UTF8 | ConvertFrom-Json).version } else { 'unknown' }
Log "install/upgrade -> $Target (version=$Version)"

# Validate the incoming interpreter before invoking backup or modifying the
# install target. A partially broken old Python must not prevent a repair.
$PackagePy = Join-Path $PySrc 'python.exe'
if (-not (Test-Path -LiteralPath $PackagePy -PathType Leaf)) {
  throw "安装包缺少 Python：$PackagePy"
}
$SourceFull = [System.IO.Path]::GetFullPath($PySrc).TrimEnd([char]92, [char]47)
$TargetFull = [System.IO.Path]::GetFullPath($Target).TrimEnd([char]92, [char]47)
$Separator = [string][System.IO.Path]::DirectorySeparatorChar
if ($SourceFull.Equals($TargetFull, [System.StringComparison]::OrdinalIgnoreCase) -or
    $SourceFull.StartsWith(($TargetFull + $Separator), [System.StringComparison]::OrdinalIgnoreCase) -or
    $TargetFull.StartsWith(($SourceFull + $Separator), [System.StringComparison]::OrdinalIgnoreCase)) {
  throw '安装包 Python 与目标目录重叠；请使用独立完整安装包'
}
& $PackagePy -I -B -c "import webview, pystray, PIL"
$PreflightExit = $LASTEXITCODE
if ($PreflightExit -ne 0) { throw "安装包桌面运行依赖校验失败：$PreflightExit" }

$Exists = Test-Path -LiteralPath $Target
if ($Exists) {
  if (-not (Test-Path -LiteralPath $Target -PathType Container)) {
    throw "安装目标不是目录：$Target"
  }
  if (-not (Test-Path -LiteralPath (Join-Path $AppSrc 'pai\backup.py') -PathType Leaf)) {
    throw "安装包缺少备份模块；未覆盖旧安装"
  }
  # The clean package excludes app/data. Its pai.paths must not see a
  # package-side legacy data tree during upgrade backup (it auto-migrates).
  if (Test-Path -LiteralPath (Join-Path $AppSrc 'data')) {
    throw '安装包内含 data 目录；拒绝以它执行升级备份'
  }
  Log 'backup before upgrade (package runtime)'
  # Preserve the caller's PAI_DATA_DIR; otherwise pai.paths uses its usual
  # Windows LocalAppData default. Never import from the previous installation.
  $BackupCode = 'import sys; sys.path.insert(0, sys.argv[1]); from pai import backup; print(backup.create())'
  $out = & $PackagePy -I -B -c $BackupCode $AppSrc 2>&1
  $BackupExit = $LASTEXITCODE
  Log ($out -join "`n")
  if ($BackupExit -ne 0) { throw "升级备份失败；未覆盖旧安装：$out" }
}

New-Item -ItemType Directory -Force -Path $Target | Out-Null
$TargetPythonDir = Join-Path $Target 'python'
New-Item -ItemType Directory -Force -Path $TargetPythonDir | Out-Null
# 升级时也同步打包好的运行时及其桌面依赖，避免旧 Python 环境缺少 pywebview。
robocopy $PySrc $TargetPythonDir /E /NFL /NDL /NJH /NJS /NP | Out-Null
if ($LASTEXITCODE -ge 8) { throw "复制 Python 失败：$LASTEXITCODE" }
$Py = Join-Path $TargetPythonDir 'python.exe'
& $Py -c "import webview, pystray, PIL"
if ($LASTEXITCODE -ne 0) { throw "安装环境缺少桌面运行依赖，请重新生成完整安装包" }


$Exclude = @('data', '.git', '__pycache__', 'python', 'install.log')
robocopy $AppSrc $Target /E /XD $Exclude /XF *.bak /NFL /NDL /NJH /NJS /NP | Out-Null
if ($LASTEXITCODE -ge 8) { throw "复制程序失败：$LASTEXITCODE" }

$Launch = @'
@echo off
cd /d "%~dp0"
if exist "%~dp0python\pythonw.exe" (
  start "" "%~dp0python\pythonw.exe" "%~dp0desktop_shell.py" --theme dark
) else (
  start "" "%~dp0python\python.exe" "%~dp0desktop_shell.py" --theme dark
)
'@
Set-Content -Path (Join-Path $Target 'start-zhiheng.bat') -Value $Launch -Encoding ascii

if (-not $NoShortcut) {
  $desktop = [Environment]::GetFolderPath('Desktop')
  $lnk = Join-Path $desktop '知衡.lnk'
  $w = New-Object -ComObject WScript.Shell
  $s = $w.CreateShortcut($lnk)
  $s.TargetPath = Join-Path $Target 'start-zhiheng.bat'
  $s.WorkingDirectory = $Target
  $s.Description = '知衡 · 本机 AI'
  $icon = Join-Path $Target 'web\zhiheng.ico'
  if (Test-Path $icon) { $s.IconLocation = "$icon,0" }
  $s.Save()
  Log "shortcut $lnk"
}

Log 'done'
Write-Host "已安装/升级到：$Target"
Write-Host "启动：$Target\start-zhiheng.bat"
