param(
    [string]$Python = ".venv\Scripts\python.exe",
    [ValidatePattern('^[a-zA-Z0-9_-]+$')]
    [string]$Name = 'gaviEditor'
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

function Invoke-Checked {
    param([string]$Command, [string[]]$CommandArgs)
    & $Command @CommandArgs
    if ($LASTEXITCODE -ne 0) {
        throw "$Command failed with exit code $LASTEXITCODE"
    }
}

if (-not (Get-Command cargo -ErrorAction SilentlyContinue)) {
    throw "Rust Cargo is required to build gavi_core. Install Rust and ensure cargo is on PATH."
}
if (-not (Get-Command $Python -ErrorAction SilentlyContinue) -and -not (Test-Path $Python)) {
    throw "Python not found: $Python"
}
$Python = (Get-Command $Python -ErrorAction Stop).Source
Invoke-Checked $Python @('-c', 'import sys; assert sys.version_info >= (3, 12); assert sys.maxsize > 2**32; import maturin, PyInstaller, PySide6')

$output = Join-Path (Join-Path $root 'dist') $Name
if (Test-Path $output) { throw "Output already exists: $output. Move it aside before building." }

$work = Join-Path $root ("build\portable-" + [guid]::NewGuid().ToString('N'))
$wheels = Join-Path $work 'wheels'
$native = Join-Path $work 'native'
New-Item -ItemType Directory -Force $wheels, $native | Out-Null
Invoke-Checked $Python @('-m', 'maturin', 'build', '--release', '--manifest-path', 'core/Cargo.toml', '--features', 'extension-module', '--interpreter', $Python, '--out', $wheels)
$wheel = @(Get-ChildItem $wheels -Filter 'gavi_core-*.whl')
if ($wheel.Count -ne 1) { throw "Expected exactly one fresh gavi_core wheel; found $($wheel.Count)." }
Invoke-Checked $Python @('-m', 'pip', 'install', '--no-deps', '--target', $native, $wheel[0].FullName)
$oldPythonPath = $env:PYTHONPATH
$env:PYTHONPATH = $native
try {
    Invoke-Checked $Python @('-c', 'import gavi_core; print(gavi_core.__file__)')
    $icon = Join-Path $root 'desktop\src\gavi_desktop\icon.ico'
    Invoke-Checked $Python @('-m', 'PyInstaller', '--clean', '--onedir', '--windowed', '--name', $Name, '--icon', $icon, '--add-data', "$icon;gavi_desktop", '--paths', $native, '--paths', (Join-Path $root 'desktop\src'), '--distpath', (Join-Path $root 'dist'), '--workpath', (Join-Path $work 'pyinstaller'), '--specpath', $work, (Join-Path $root 'packaging\entry.py'))
} finally {
    $env:PYTHONPATH = $oldPythonPath
}
$executable = Join-Path $output ($Name + '.exe')
if (-not (Test-Path $executable)) { throw "Portable executable was not produced: $executable" }
Invoke-Checked $Python @('scripts/collect_licenses.py', $output)
$oldPlatform = $env:QT_QPA_PLATFORM
try {
    $env:QT_QPA_PLATFORM = 'offscreen'
    $process = Start-Process -FilePath $executable -ArgumentList '--packaging-smoke-test' -PassThru -WindowStyle Hidden
    if (-not $process.WaitForExit(30000)) {
        $process.Kill()
        $process.WaitForExit()
        throw 'Packaged smoke test timed out.'
    }
    if ($process.ExitCode -ne 0) { throw "Packaged smoke test failed with exit code $($process.ExitCode)." }
} finally {
    $env:QT_QPA_PLATFORM = $oldPlatform
}
$isolatedInfo = [System.Diagnostics.ProcessStartInfo]::new()
$isolatedInfo.FileName = $executable
$isolatedInfo.Arguments = '--packaging-smoke-test'
$isolatedInfo.WorkingDirectory = $work
$isolatedInfo.UseShellExecute = $false
$isolatedInfo.CreateNoWindow = $true
$isolatedInfo.WindowStyle = [System.Diagnostics.ProcessWindowStyle]::Hidden
$isolatedInfo.EnvironmentVariables.Remove('PYTHONHOME')
$isolatedInfo.EnvironmentVariables.Remove('PYTHONPATH')
$isolatedInfo.EnvironmentVariables.Remove('VIRTUAL_ENV')
$isolatedInfo.EnvironmentVariables.Remove('CONDA_PREFIX')
$isolatedInfo.EnvironmentVariables['PATH'] = Join-Path $env:SystemRoot 'System32'
$isolatedInfo.EnvironmentVariables['QT_QPA_PLATFORM'] = 'offscreen'
$isolated = [System.Diagnostics.Process]::Start($isolatedInfo)
if (-not $isolated.WaitForExit(30000)) {
    $isolated.Kill()
    $isolated.WaitForExit()
    throw 'Isolated packaged smoke test timed out.'
}
if ($isolated.ExitCode -ne 0) { throw "Isolated packaged smoke test failed with exit code $($isolated.ExitCode)." }
Write-Host "Portable build verified: $executable"

