# Builds the standalone, read-only LMU native probe for offline MAPC field tests (NAR-002).
# Output: dist/native-probe/ (gitignored). No configuration, no network, no installer.
param([string]$Python = "python")
$ErrorActionPreference = "Stop"
$PSNativeCommandUseErrorActionPreference = $false
# Native tools write progress to stderr; that must not become a terminating error in Windows PowerShell 5.1.
# Exit codes are checked explicitly instead.
function Invoke-Native {
    param([string]$Command, [string[]]$Arguments)
    $previous = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try { & $Command @Arguments 2>&1 | ForEach-Object { "$_" } } finally { $ErrorActionPreference = $previous }
}
if ($env:OS -ne "Windows_NT") { throw "Build this executable on Windows." }
$repoRoot = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$distRoot = Join-Path $repoRoot "dist/native-probe"
$buildRoot = Join-Path $repoRoot "build/native-probe"
New-Item -ItemType Directory -Force -Path $buildRoot | Out-Null
Invoke-Native $Python @("-c", "import struct,sys; sys.exit(0 if struct.calcsize('P') == 8 else 1)")
if ($LASTEXITCODE -ne 0) { throw "A 64-bit Python is required (the layout is x64/LLP64)." }
Invoke-Native $Python @("-m", "PyInstaller", "--noconfirm", "--clean", "--onefile", "--console", "--noupx",
    "--name", "StintaraLmuNativeProbe", "--distpath", $distRoot, "--workpath", $buildRoot, "--specpath", $buildRoot,
    "--paths", $repoRoot, (Join-Path $PSScriptRoot "pyinstaller_entry.py"))
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed." }
$exe = Join-Path $distRoot "StintaraLmuNativeProbe.exe"
Invoke-Native $exe @("selftest")
if ($LASTEXITCODE -ne 0) { throw "Layout self-test of the built executable failed." }
Push-Location $repoRoot
try {
    Invoke-Native $Python @("-m", "tools.lmu_native_probe.package", "--dist", $distRoot)
    if ($LASTEXITCODE -ne 0) { throw "Packaging failed." }
} finally { Pop-Location }
Write-Output "Built dist/native-probe/StintaraLmuNativeProbe.exe and the test package ZIP."
