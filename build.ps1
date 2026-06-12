$ErrorActionPreference = 'Stop'

$scriptRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $scriptRoot

$python = Get-Command python -ErrorAction Stop
$venv = Join-Path $scriptRoot '.venv-build'
$venvPython = Join-Path $venv 'Scripts\python.exe'

if (-not (Test-Path -LiteralPath $venvPython)) {
    & $python.Source -m venv $venv
}

& $venvPython -m pip install --upgrade pip
& $venvPython -m pip install --upgrade pyinstaller

$dist = Join-Path $scriptRoot 'dist'
$work = Join-Path $scriptRoot 'build'
New-Item -ItemType Directory -Force -Path $dist, $work | Out-Null

& $venvPython -m PyInstaller `
    --noconfirm `
    --clean `
    --onefile `
    --windowed `
    --name StartupAdvisor `
    --distpath $dist `
    --workpath $work `
    --specpath $work `
    (Join-Path $scriptRoot 'startup_advisor.py')

$exe = Join-Path $dist 'StartupAdvisor.exe'
if (-not (Test-Path -LiteralPath $exe)) {
    throw "Build failed: $exe was not created."
}

Write-Host "Built: $exe"
