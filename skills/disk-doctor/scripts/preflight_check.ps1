# preflight_check.ps1
# Read-only pre-flight check before moving a folder + creating a junction.
# Does NOT move or delete anything. Prints GO / NO-GO.
#
# Usage:
#   powershell -ExecutionPolicy Bypass -File preflight_check.ps1 -Source "C:\Users\me\.codex" -Target "D:\AgentData\.codex"
#
# 2026-11-23 加了文件系统检查。
#   起因：本机 D 盘是 exFAT，而旧版脚本一句都没提 —— 搬过去会丢 ACL、
#   硬链接会被展开成多份（体积可能翻倍）、FAT32 还会在单文件 >4 GB 时直接失败。
#   junction 只能建在 NTFS 卷上，所以源盘不是 NTFS 一律 NO-GO。

param(
  [Parameter(Mandatory=$true)][string]$Source,
  [Parameter(Mandatory=$true)][string]$Target,
  [switch]$AllowNonNTFS          # 明确知道后果时才能加
)

$ErrorActionPreference = 'SilentlyContinue'
$script:ok = $true

function Fail($m) { Write-Host "[FAIL] $m" -ForegroundColor Red;    $script:ok = $false }
function Warn($m) { Write-Host "[WARN] $m" -ForegroundColor Yellow }
function Pass($m) { Write-Host "[ OK ] $m" -ForegroundColor Green }

function Get-FsType([string]$Qualifier) {
  # $Qualifier 形如 "D:"；返回 NTFS / exFAT / FAT32 / ReFS / $null
  $letter = $Qualifier.TrimEnd(':')
  $q = "DeviceID='{0}:'" -f $letter
  $d = Get-CimInstance -ClassName Win32_LogicalDisk -Filter $q
  if ($d) { return $d.FileSystem }
  return $null
}

Write-Host "Source : $Source"
Write-Host "Target : $Target"
Write-Host ""

# 1) source exists and is a real folder
if (-not (Test-Path -LiteralPath $Source -PathType Container)) {
  Fail "Source is missing or not a folder."
} else {
  $si = Get-Item -LiteralPath $Source -Force
  if ($si.LinkType) { Fail "Source is already a link ($($si.LinkType)). Nothing to do." }
  else { Pass "Source is a real folder." }
}

# 2) target drive exists
$tQual = Split-Path -Qualifier $Target
$tDriveName = $tQual.TrimEnd(':')
$tDrive = Get-PSDrive $tDriveName -ErrorAction SilentlyContinue
if (-not $tDrive) { Fail "Target drive does not exist: $tQual" }
else { Pass "Target drive $tQual exists." }

# 3) target must not already contain data
if (Test-Path -LiteralPath $Target) {
  $cnt = (Get-ChildItem -LiteralPath $Target -Force -ErrorAction SilentlyContinue | Measure-Object).Count
  if ($cnt -gt 0) { Fail "Target already exists and is not empty." }
  else { Warn "Target exists but is empty; it will be reused." }
}

# 4) source and target on different drives (otherwise pointless)
if ($si -and $si.PSDrive -and ($si.PSDrive.Name -eq $tDriveName)) {
  Warn "Source and target are on the same drive; this will not free space."
}

# 5) target free space >= source size * 1.1
$srcSize = 0
$srcCount = 0
if (Test-Path -LiteralPath $Source -PathType Container) {
  $files = Get-ChildItem -LiteralPath $Source -Recurse -File -Force -ErrorAction SilentlyContinue
  $srcSize = ($files | Measure-Object -Property Length -Sum).Sum
  $srcCount = ($files | Measure-Object).Count
  if ($null -eq $srcSize) { $srcSize = 0 }
}
if ($tDrive -and $tDrive.Free) {
  $need = $srcSize * 1.1
  if ($tDrive.Free -lt $need) {
    Fail ("Target free {0:N1} GB < needed {1:N1} GB" -f ($tDrive.Free/1GB), ($need/1GB))
  } else {
    Pass ("Target free {0:N1} GB, needed {1:N1} GB" -f ($tDrive.Free/1GB), ($srcSize/1GB))
  }
}

# 6) filesystem — junction 只能建在 NTFS 卷上
$sQual = Split-Path -Qualifier $Source
$srcFs = Get-FsType $sQual
$tgtFs = Get-FsType $tQual
Write-Host ""
Write-Host ("Filesystem: source {0} = {1} ; target {2} = {3}" -f $sQual, $srcFs, $tQual, $tgtFs)

if ($null -eq $srcFs) {
  Warn "Cannot read source filesystem type; assuming NTFS. Verify with: fsutil fsinfo volumeinfo $sQual"
} elseif ($srcFs -ne "NTFS") {
  Fail "Source volume is $srcFs. A junction can only be created on NTFS - move the folder to NTFS first, or use a different method."
}

if ($null -ne $tgtFs -and $tgtFs -ne "NTFS") {
  $detail = switch ($tgtFs) {
    "FAT32"  { "FAT32 cannot hold a single file larger than 4 GB; any big cache or model will fail mid-copy." }
    "exFAT"  { "exFAT has no ACLs, no file compression, no hardlinks. Permission-dependent apps may break, and hardlinked data expands into separate copies (size can double)." }
    default  { "$tgtFs does not support NTFS permissions or compression." }
  }
  if ($AllowNonNTFS) {
    Warn ("Target is {0}. {1}  (proceeding because -AllowNonNTFS was given)" -f $tgtFs, $detail)
  } else {
    Fail ("Target volume is {0}. {1}  Add -AllowNonNTFS only if you accept that." -f $tgtFs, $detail)
  }
} elseif ($tgtFs -eq "NTFS") {
  Pass "Target volume is NTFS."
}

Write-Host ""
Write-Host ("Source size : {0:N1} MB ({1} files)" -f ($srcSize/1MB), $srcCount)
if ($script:ok) { Write-Host "RESULT: GO" -ForegroundColor Green; exit 0 }
else           { Write-Host "RESULT: NO-GO" -ForegroundColor Red;  exit 1 }
