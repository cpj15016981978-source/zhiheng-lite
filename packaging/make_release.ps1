# -*- coding: utf-8 -*-
param(
  [string]$Repo = (Split-Path -Parent $PSScriptRoot),
  [string]$Out = 'D:\DSH\release\zhiheng-1.2.0-dev'
)

$ErrorActionPreference = 'Stop'
$Repo = (Resolve-Path $Repo).Path
$Out = [System.IO.Path]::GetFullPath($Out)
if (Test-Path $Out) { Remove-Item $Out -Recurse -Force }
New-Item -ItemType Directory -Force -Path $Out | Out-Null
$App = Join-Path $Out 'app'
New-Item -ItemType Directory -Force -Path $App | Out-Null

$ExcludeDirs = @('.git', 'evolution-lab', 'data', 'workspace', '__pycache__',
                  '.pytest_cache', 'reports', 'evals', '.github')
$ExcludeFiles = @('*.bak', '00_协作规程与接口契约.txt', 'CONTRACT_MASTER.json')

robocopy $Repo $App /E /XD $ExcludeDirs /XF $ExcludeFiles /NFL /NDL /NJH /NJS /NP | Out-Null
if ($LASTEXITCODE -ge 8) { throw "release copy failed: $LASTEXITCODE" }

$Version = (Get-Content (Join-Path $Repo 'version.json') -Raw -Encoding UTF8 | ConvertFrom-Json).version
$Commit = 'unknown'
try { $Commit = (git -C $Repo rev-parse HEAD).Trim() } catch {}
$Built = (Get-Date).ToString('yyyy-MM-ddTHH:mm:ssK')

$Manifest = [ordered]@{
  product = '知衡 / Local AI Work Agent'
  version = $Version
  commit = $Commit
  built_at = $Built
  channel = 'dev-rc'
  stable = $false
  note = 'Release candidate for current-environment acceptance; G4400/8GB and Office are not yet accepted.'
  excluded = @($ExcludeDirs + $ExcludeFiles)
  files = @()
}
Get-ChildItem $App -Recurse -File | Sort-Object FullName | ForEach-Object {
  $rel = $_.FullName.Substring($App.Length + 1).Replace('\', '/')
  $Manifest.files += [ordered]@{
    path = $rel
    sha256 = (Get-FileHash $_.FullName -Algorithm SHA256).Hash.ToLower()
    bytes = $_.Length
  }
}
$jsonText = $Manifest | ConvertTo-Json -Depth 5
[System.IO.File]::WriteAllText((Join-Path $Out 'RELEASE.json'), $jsonText, (New-Object System.Text.UTF8Encoding($false)))

$Zip = Join-Path $Out ("zhiheng-$Version.zip")
Compress-Archive -Path (Join-Path $App '*') -DestinationPath $Zip -Force
$Sha = (Get-FileHash $Zip -Algorithm SHA256).Hash.ToLower()
@"
$Sha  $(Split-Path $Zip -Leaf)
"@ | Set-Content (Join-Path $Out 'SHA256SUMS.txt') -Encoding ascii

Copy-Item (Join-Path $PSScriptRoot 'install_zhiheng.ps1') $Out -Force
Copy-Item (Join-Path $PSScriptRoot 'uninstall_zhiheng.ps1') $Out -Force
@"
@echo off
cd /d "%~dp0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0install_zhiheng.ps1"
pause
"@ | Set-Content (Join-Path $Out 'install.bat') -Encoding ascii

Write-Host "release: $Out"
Write-Host "version: $Version"
Write-Host "commit: $Commit"
Write-Host "zip: $Zip"
Write-Host "sha256: $Sha"
