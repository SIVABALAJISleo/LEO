# leo-in-c/build.ps1 - Builds standalone <200 KB leo.exe in ~2-5 seconds
param(
    [string]$Out = "$PSScriptRoot\leo.exe"
)

$ErrorActionPreference = "Stop"
$embeddedBin = Join-Path $PSScriptRoot "..\backend\hardware\.compiler\w64devkit\bin"
$gccExe = $null

if (Test-Path (Join-Path $embeddedBin "gcc.exe")) {
    $env:PATH = "$((Resolve-Path $embeddedBin).Path);$env:PATH"
    $gccExe = Join-Path (Resolve-Path $embeddedBin).Path "gcc.exe"
} else {
    $cmd = Get-Command gcc.exe -ErrorAction SilentlyContinue
    if ($cmd) { $gccExe = $cmd.Source }
}

if (-not $gccExe) {
    throw "GCC compiler not found in backend/hardware/.compiler/w64devkit/bin or PATH."
}

$t0 = Get-Date
& $gccExe -std=c99 -O3 -s -Wall -Wextra -Werror -ffp-contract=off -fno-associative-math `
    -mavx2 -mf16c -mfma -fopenmp "$PSScriptRoot\leo.c" -o $Out -lm
if ($LASTEXITCODE -ne 0) {
    exit $LASTEXITCODE
}

$dt = ((Get-Date) - $t0).TotalSeconds
$bytes = (Get-Item $Out).Length
$kb = [math]::Round($bytes / 1024.0, 2)
Write-Host "Built $Out ($bytes bytes / $kb KB) in $([math]::Round($dt, 2))s"
if ($bytes -ge 204800) {
    throw "Binary size $bytes bytes exceeds 200 KB cap!"
}
