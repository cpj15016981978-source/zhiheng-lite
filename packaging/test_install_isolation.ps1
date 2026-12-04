# Isolated installer-upgrade acceptance harness.
# Run only with a disposable package, target, and data directory under IsolationRoot.
param(
  [Parameter(Mandatory=$true)][string]$IsolationRoot,
  [Parameter(Mandatory=$true)][string]$InstallerPath,
  [Parameter(Mandatory=$true)][string]$Target,
  [Parameter(Mandatory=$true)][string]$DataDir,
  [switch]$SimulateMissingDataDir
)
$ErrorActionPreference = 'Stop'

function Get-FullPath([string]$Path) {
  return [System.IO.Path]::GetFullPath($Path).TrimEnd([System.IO.Path]::DirectorySeparatorChar, [System.IO.Path]::AltDirectorySeparatorChar)
}

function Assert-ChildPath([string]$Path, [string]$Root, [string]$Label) {
  $Full = Get-FullPath $Path
  $Prefix = $Root + [System.IO.Path]::DirectorySeparatorChar
  if (-not $Full.StartsWith($Prefix, [System.StringComparison]::OrdinalIgnoreCase)) {
    throw "$Label must be a child of the isolated test root: $Full"
  }
  return $Full
}

function Assert-IsolatedDataDir([string]$Root) {
  if ([string]::IsNullOrWhiteSpace($env:PAI_DATA_DIR)) {
    throw 'PAI_DATA_DIR must be set before launching the installer test.'
  }
  $Data = Assert-ChildPath $env:PAI_DATA_DIR $Root 'PAI_DATA_DIR'
  $RealData = Get-FullPath (Join-Path $env:LOCALAPPDATA 'Zhiheng\data')
  if ($Data.Equals($RealData, [System.StringComparison]::OrdinalIgnoreCase)) {
    throw 'PAI_DATA_DIR resolves to the real user data directory; refusing to continue.'
  }
  return $Data
}

$TempRoot = Get-FullPath ([System.IO.Path]::GetTempPath())
$Root = Get-FullPath $IsolationRoot
$TempPrefix = $TempRoot + [System.IO.Path]::DirectorySeparatorChar
if (-not $Root.StartsWith($TempPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
  throw "IsolationRoot must be inside the system temporary directory: $Root"
}

if ($SimulateMissingDataDir) {
  Remove-Item Env:PAI_DATA_DIR -ErrorAction SilentlyContinue
  try {
    $null = Assert-IsolatedDataDir $Root
    throw 'Expected missing-PAI_DATA_DIR preflight rejection did not occur.'
  } catch {
    if ($_.Exception.Message -eq 'Expected missing-PAI_DATA_DIR preflight rejection did not occur.') { throw }
    if ($_.Exception.Message -notlike 'PAI_DATA_DIR must be set*') { throw }
    Write-Host 'PASS: missing PAI_DATA_DIR rejected before installer or backup invocation.'
    exit 0
  }
}

$InstallerFull = Assert-ChildPath $InstallerPath $Root 'InstallerPath'
$TargetFull = Assert-ChildPath $Target $Root 'Target'
$DataDirFull = Assert-ChildPath $DataDir $Root 'DataDir'
if (-not (Test-Path -LiteralPath $InstallerFull -PathType Leaf)) { throw "Installer not found: $InstallerFull" }
if (-not (Test-Path -LiteralPath $TargetFull -PathType Container)) { throw "Isolated upgrade target not found: $TargetFull" }
if (-not (Test-Path -LiteralPath (Join-Path $TargetFull 'python\python.exe') -PathType Leaf)) {
  throw 'Isolated upgrade target must contain python\python.exe; refusing to run an install-only test.'
}

New-Item -ItemType Directory -Force -Path $DataDirFull | Out-Null
$env:PAI_DATA_DIR = $DataDirFull
$null = Assert-IsolatedDataDir $Root
$StartedAt = Get-Date
$PowerShellCommand = Get-Command powershell.exe -ErrorAction Stop
$PowerShellExe = $PowerShellCommand.Source
& $PowerShellExe -NoProfile -ExecutionPolicy Bypass -File $InstallerFull -Target $TargetFull -NoShortcut
if ($LASTEXITCODE -ne 0) { throw "Isolated installer process failed with exit code $LASTEXITCODE" }

$LogPath = Join-Path (Split-Path -Parent $InstallerFull) 'install.log'
if (-not (Test-Path -LiteralPath $LogPath -PathType Leaf)) { throw "Installer log not found: $LogPath" }
$LogText = Get-Content -LiteralPath $LogPath -Raw
if ($LogText.IndexOf($DataDirFull, [System.StringComparison]::OrdinalIgnoreCase) -lt 0) {
  throw 'Installer log does not prove that the child backup process used the isolated PAI_DATA_DIR.'
}
$BackupDir = Join-Path $DataDirFull 'backups'
$NewBackups = @(Get-ChildItem -LiteralPath $BackupDir -Filter 'qingniao-backup-*.zip' -File -ErrorAction SilentlyContinue | Where-Object { $_.LastWriteTime -ge $StartedAt })
if ($NewBackups.Count -lt 1) { throw 'No new backup was created under the isolated data directory.' }
foreach ($Backup in $NewBackups) {
  $null = Assert-ChildPath $Backup.FullName $DataDirFull 'Backup file'
}
Write-Host "PASS: child backup inherited PAI_DATA_DIR and wrote only under $DataDirFull"
