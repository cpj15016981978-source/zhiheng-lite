# Isolated installer-upgrade acceptance harness.
# Run only with a disposable package, target, and data directory under IsolationRoot.
param(
  [Parameter(Mandatory=$true)][string]$IsolationRoot,
  [string]$InstallerPath,
  [string]$Target,
  [string]$DataDir,
  [switch]$SimulateMissingDataDir,
  [switch]$SimulateInvalidDataDir,
  [switch]$SimulateUnavailableDataDir,
  [switch]$SimulateReparsePointDataDir,
  [switch]$SimulateRealDataOverlap
)
$ErrorActionPreference = 'Stop'

function Get-FullPath([string]$Path) {
  if ([string]::IsNullOrWhiteSpace($Path)) { throw 'A path is required.' }
  $Full = [System.IO.Path]::GetFullPath($Path)
  $PathRoot = [System.IO.Path]::GetPathRoot($Full)
  if ($Full.Length -gt $PathRoot.Length) {
    $Full = $Full.TrimEnd([System.IO.Path]::DirectorySeparatorChar, [System.IO.Path]::AltDirectorySeparatorChar)
  }
  return $Full
}

function Assert-NoReparsePointChain([string]$Path, [string]$Label) {
  $Full = Get-FullPath $Path
  $PathRoot = [System.IO.Path]::GetPathRoot($Full)
  if ([string]::IsNullOrWhiteSpace($PathRoot) -or -not (Test-Path -LiteralPath $PathRoot)) {
    throw "$Label has no accessible filesystem root: $Full"
  }

  $Current = $PathRoot
  $RootItem = Get-Item -LiteralPath $Current -Force
  if (($RootItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
    throw "$Label traverses a reparse-point filesystem root: $Current"
  }

  $Remainder = $Full.Substring($PathRoot.Length)
  $Parts = @($Remainder -split '[\\/]' | Where-Object { -not [string]::IsNullOrEmpty($_) })
  for ($PartIndex = 0; $PartIndex -lt $Parts.Count; $PartIndex++) {
    $Part = $Parts[$PartIndex]
    $Current = Join-Path $Current $Part
    try {
      # Get-Item is intentional here: unlike Test-Path, it can return a dangling
      # link object so its ReparsePoint attribute is still inspected.
      $Item = Get-Item -LiteralPath $Current -Force -ErrorAction Stop
    } catch {
      if ($_.CategoryInfo.Category -eq [System.Management.Automation.ErrorCategory]::ObjectNotFound) {
        # A missing trailing component is acceptable during preflight. Its
        # existing ancestors have already been checked and are rechecked later.
        break
      }
      throw
    }
    if (($Item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
      throw "$Label contains a reparse point; refusing to continue: $Current"
    }
    if ($PartIndex -lt ($Parts.Count - 1) -and -not $Item.PSIsContainer) {
      throw "$Label has a non-directory path component: $Current"
    }
  }
}

function Assert-ChildPath([string]$Path, [string]$Root, [string]$Label) {
  $Full = Get-FullPath $Path
  $RootFull = Get-FullPath $Root
  $Prefix = $RootFull.TrimEnd([System.IO.Path]::DirectorySeparatorChar, [System.IO.Path]::AltDirectorySeparatorChar) + [System.IO.Path]::DirectorySeparatorChar
  if (-not $Full.StartsWith($Prefix, [System.StringComparison]::OrdinalIgnoreCase)) {
    throw "$Label must be a child of the isolated test root: $Full"
  }
  Assert-NoReparsePointChain $Full $Label
  return $Full
}

function Test-PathContains([string]$Parent, [string]$Child) {
  $ParentFull = Get-FullPath $Parent
  $ChildFull = Get-FullPath $Child
  if ($ChildFull.Equals($ParentFull, [System.StringComparison]::OrdinalIgnoreCase)) { return $true }
  $Prefix = $ParentFull
  if (-not $Prefix.EndsWith([string][System.IO.Path]::DirectorySeparatorChar) -and -not $Prefix.EndsWith([string][System.IO.Path]::AltDirectorySeparatorChar)) {
    $Prefix += [System.IO.Path]::DirectorySeparatorChar
  }
  return $ChildFull.StartsWith($Prefix, [System.StringComparison]::OrdinalIgnoreCase)
}

function Get-RealDataPath {
  $LocalAppData = $env:LOCALAPPDATA
  if ([string]::IsNullOrWhiteSpace($LocalAppData)) { $LocalAppData = Join-Path $HOME 'AppData\Local' }
  return Get-FullPath (Join-Path $LocalAppData 'Zhiheng\data')
}

function Assert-NoRealDataOverlap([string]$Candidate, [string]$RealData, [string]$Label) {
  if ((Test-PathContains $Candidate $RealData) -or (Test-PathContains $RealData $Candidate)) {
    throw "$Label overlaps or is contained by the real user data directory; refusing to continue: $Candidate"
  }
}

function Assert-IsolatedDataDir([string]$Root) {
  if ([string]::IsNullOrWhiteSpace($env:PAI_DATA_DIR)) {
    throw 'PAI_DATA_DIR must be set before launching the installer test.'
  }
  $Data = Assert-ChildPath $env:PAI_DATA_DIR $Root 'PAI_DATA_DIR'
  $RealData = Get-RealDataPath
  Assert-NoRealDataOverlap $Data $RealData 'PAI_DATA_DIR'
  if ((Test-Path -LiteralPath $Data) -and -not (Test-Path -LiteralPath $Data -PathType Container)) {
    throw 'PAI_DATA_DIR exists but is not a directory.'
  }
  return $Data
}

function Assert-OneSimulationMode {
  $Count = 0
  if ($SimulateMissingDataDir) { $Count++ }
  if ($SimulateInvalidDataDir) { $Count++ }
  if ($SimulateUnavailableDataDir) { $Count++ }
  if ($SimulateReparsePointDataDir) { $Count++ }
  if ($SimulateRealDataOverlap) { $Count++ }
  if ($Count -gt 1) { throw 'Select only one simulation mode per invocation.' }
}

Assert-OneSimulationMode
$TempRoot = Get-FullPath ([System.IO.Path]::GetTempPath())
$Root = Get-FullPath $IsolationRoot
$TempPrefix = $TempRoot.TrimEnd([System.IO.Path]::DirectorySeparatorChar, [System.IO.Path]::AltDirectorySeparatorChar) + [System.IO.Path]::DirectorySeparatorChar
if (-not $Root.StartsWith($TempPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
  throw "IsolationRoot must be inside the system temporary directory: $Root"
}
if (-not (Test-Path -LiteralPath $Root -PathType Container)) {
  throw "IsolationRoot must already exist as a directory: $Root"
}
$RealDataPath = Get-RealDataPath
Assert-NoRealDataOverlap $TempRoot $RealDataPath 'System temporary directory'
Assert-NoRealDataOverlap $Root $RealDataPath 'IsolationRoot'
Assert-NoReparsePointChain $TempRoot 'System temporary directory'
Assert-NoReparsePointChain $Root 'IsolationRoot'

if ($SimulateRealDataOverlap) {
  # Exercise both containment directions lexically; do not access the real data directory.
  $Probes = @(
    (Join-Path $RealDataPath 'isolation-overlap-probe'),
    (Split-Path -Parent $RealDataPath)
  )
  foreach ($Probe in $Probes) {
    try {
      Assert-NoRealDataOverlap $Probe $RealDataPath 'PAI_DATA_DIR'
      throw 'Expected real-data overlap preflight rejection did not occur.'
    } catch {
      if ($_.Exception.Message -eq 'Expected real-data overlap preflight rejection did not occur.') { throw }
      if ($_.Exception.Message -notlike '*overlaps or is contained by the real user data directory*') { throw }
    }
  }
  Write-Host 'PASS: real-data child and parent overlap rejected without accessing the real data directory.'
  exit 0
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

if ($SimulateInvalidDataDir) {
  $env:PAI_DATA_DIR = Join-Path $TempRoot 'zhiheng-invalid-data-dir-outside-isolation-root'
  try {
    $null = Assert-IsolatedDataDir $Root
    throw 'Expected out-of-root PAI_DATA_DIR preflight rejection did not occur.'
  } catch {
    if ($_.Exception.Message -eq 'Expected out-of-root PAI_DATA_DIR preflight rejection did not occur.') { throw }
    if ($_.Exception.Message -notlike 'PAI_DATA_DIR must be a child*') { throw }
    Write-Host 'PASS: out-of-root PAI_DATA_DIR rejected before installer or backup invocation.'
    exit 0
  }
}

if ($SimulateUnavailableDataDir) {
  $BlockingFile = Join-Path $Root 'not-a-directory'
  if (-not (Test-Path -LiteralPath $BlockingFile)) {
    New-Item -ItemType File -Path $BlockingFile | Out-Null
  }
  if (Test-Path -LiteralPath $BlockingFile -PathType Container) {
    throw "Unavailable-path fixture is not a file: $BlockingFile"
  }
  $env:PAI_DATA_DIR = Join-Path $BlockingFile 'child-data'
  try {
    $null = Assert-IsolatedDataDir $Root
    throw 'Expected unavailable PAI_DATA_DIR preflight rejection did not occur.'
  } catch {
    if ($_.Exception.Message -eq 'Expected unavailable PAI_DATA_DIR preflight rejection did not occur.') { throw }
    if ($_.Exception.Message -notlike '*non-directory path component*') { throw }
    Write-Host 'PASS: unavailable PAI_DATA_DIR rejected before installer or backup invocation.'
    exit 0
  }
}

if ($SimulateReparsePointDataDir) {
  $SafeTarget = Join-Path $Root 'reparse-target'
  $Junction = Join-Path $Root 'reparse-data-dir'
  New-Item -ItemType Directory -Force -Path $SafeTarget | Out-Null
  if (Test-Path -LiteralPath $Junction) { throw "Reparse-point test path already exists: $Junction" }
  $MklinkCommand = 'mklink /J "' + $Junction + '" "' + $SafeTarget + '"'
  $MklinkOutput = & $env:ComSpec /d /c $MklinkCommand
  if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $Junction)) {
    throw "Could not create the temporary junction fixture: $MklinkOutput"
  }
  $env:PAI_DATA_DIR = $Junction
  try {
    $null = Assert-IsolatedDataDir $Root
    throw 'Expected reparse-point PAI_DATA_DIR preflight rejection did not occur.'
  } catch {
    if ($_.Exception.Message -eq 'Expected reparse-point PAI_DATA_DIR preflight rejection did not occur.') { throw }
    if ($_.Exception.Message -notlike '*reparse point*') { throw }
    Write-Host 'PASS: reparse-point PAI_DATA_DIR rejected before installer or backup invocation.'
    exit 0
  }
}

if ([string]::IsNullOrWhiteSpace($InstallerPath)) { throw 'InstallerPath is required for the installer-upgrade test.' }
if ([string]::IsNullOrWhiteSpace($Target)) { throw 'Target is required for the installer-upgrade test.' }
if ([string]::IsNullOrWhiteSpace($DataDir)) { throw 'DataDir is required for the installer-upgrade test.' }

$InstallerFull = Assert-ChildPath $InstallerPath $Root 'InstallerPath'
$TargetFull = Assert-ChildPath $Target $Root 'Target'
$DataDirFull = Assert-ChildPath $DataDir $Root 'DataDir'
if (-not (Test-Path -LiteralPath $InstallerFull -PathType Leaf)) { throw "Installer not found: $InstallerFull" }
if (-not (Test-Path -LiteralPath $TargetFull -PathType Container)) { throw "Isolated upgrade target not found: $TargetFull" }
if (-not (Test-Path -LiteralPath (Join-Path $TargetFull 'python\python.exe') -PathType Leaf)) {
  throw 'Isolated upgrade target must contain python\python.exe; refusing to run an install-only test.'
}

New-Item -ItemType Directory -Force -Path $DataDirFull | Out-Null
# Re-check the complete path after creation, including every existing ancestor.
$DataDirFull = Assert-ChildPath $DataDirFull $Root 'DataDir'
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
Write-Host "PASS: installer log records the isolated PAI_DATA_DIR and a new backup file was found there: $DataDirFull"
