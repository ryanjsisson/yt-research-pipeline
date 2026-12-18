param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$CliArgs
)
$ErrorActionPreference = 'Stop'
$repoRoot = Split-Path -Parent $PSScriptRoot
try {
    $venvDir = Join-Path $repoRoot '.venv'
    $localPython = Join-Path $venvDir 'Scripts\python.exe'
    $requirements = Join-Path $repoRoot 'requirements.txt'
    $dependencyStamp = Join-Path $venvDir 'installed-requirements.txt'

    if (-not (Test-Path -LiteralPath $localPython)) {
        Write-Host 'Creating private Python virtual environment (.venv)...'
        & python -m venv $venvDir
        if ($LASTEXITCODE -ne 0) {
            throw 'Python venv setup failed. Install Python 3.10+ and ensure python is on PATH.'
        }
    }

    $wanted = Get-Content -LiteralPath $requirements -Raw
    if (-not (Test-Path -LiteralPath $dependencyStamp) -or (Get-Content -LiteralPath $dependencyStamp -Raw) -ne $wanted) {
        Write-Host 'Installing/updating dependencies...'
        & $localPython -m pip install --disable-pip-version-check -e $repoRoot
        if ($LASTEXITCODE -ne 0) {
            throw 'Dependency installation failed. Check your network connection and try again.'
        }
        Set-Content -LiteralPath $dependencyStamp -Value $wanted -NoNewline
    }

    Push-Location $repoRoot
    try {
        if ($CliArgs -and $CliArgs.Count -gt 0) {
            & $localPython -m yt_research.cli @CliArgs
        } else {
            & $localPython -m yt_research.cli interactive
        }
        $exitCode = $LASTEXITCODE
    } finally {
        Pop-Location
    }
} catch {
    Write-Host "Could not run: $_" -ForegroundColor Red
    $exitCode = 1
    Read-Host 'Press Enter to close' | Out-Null
}
exit $exitCode
