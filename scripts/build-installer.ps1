param(
    [string]$AppVersion = "0.1.0",
    [string]$SourceDir = "",
    [string]$OutputDir = "",
    [string]$OutputBaseFilename = "gaviEditor-win64-setup"
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

if (-not $SourceDir) {
    $SourceDir = Join-Path (Join-Path $root "dist") "gaviEditor"
}
if (-not $OutputDir) {
    $OutputDir = Join-Path $root "dist"
}

$sourceExe = Join-Path $SourceDir "gaviEditor.exe"
if (-not (Test-Path $sourceExe)) {
    throw "Portable build not found: $sourceExe. Run scripts/build-portable.ps1 first."
}

$isccCandidates = @(
    (Get-Command iscc -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source),
    (Join-Path $env:LOCALAPPDATA "Programs\Inno Setup 6\ISCC.exe"),
    (Join-Path ${env:ProgramFiles(x86)} "Inno Setup 6\ISCC.exe"),
    (Join-Path $env:ProgramFiles "Inno Setup 6\ISCC.exe")
) | Where-Object { $_ -and (Test-Path $_) }

$iscc = @($isccCandidates)[0]
if (-not $iscc) {
    throw "Inno Setup 6 (ISCC.exe) not found."
}

$numericVersion = if ($AppVersion -match '^(\d+\.\d+\.\d+)') { "$($Matches[1]).0" } else { "0.1.0.0" }
$issPath = Join-Path (Join-Path $root "packaging") "gaviEditor.iss"
$licensePath = Join-Path $root "LICENSE"
$iconPath = Join-Path $root "desktop\src\gavi_desktop\icon.ico"

$isccArgs = @(
    "/DAppVersion=$AppVersion",
    "/DNumericVersion=$numericVersion",
    "/DSourceDir=$SourceDir",
    "/DOutputDir=$OutputDir",
    "/DOutputBaseFilename=$OutputBaseFilename",
    "/DLicenseFile=$licensePath",
    "/DIconFile=$iconPath"
)
$koreanIsl = Join-Path (Split-Path $iscc) "Languages\Korean.isl"
if (Test-Path $koreanIsl) {
    $isccArgs += "/DHasKorean=1"
}
$isccArgs += $issPath

& $iscc @isccArgs
if ($LASTEXITCODE -ne 0) {
    throw "ISCC.exe failed with exit code $LASTEXITCODE"
}

$setupPath = Join-Path $OutputDir ($OutputBaseFilename + ".exe")
if (-not (Test-Path $setupPath)) {
    throw "Installer was not produced: $setupPath"
}

$info = Get-Item $setupPath
$hash = (Get-FileHash -Path $setupPath -Algorithm SHA256).Hash
Write-Host "Installer created: $($info.FullName) ($($info.Length) bytes)"
Write-Host "SHA256: $hash"
