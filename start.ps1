param(
    [ValidateRange(1,65535)][int]$Port = 8765,
    [switch]$Rebuild
)
$ErrorActionPreference = 'Stop'
$Python = Join-Path $PSScriptRoot 'backend\.venv\Scripts\python.exe'
Push-Location (Join-Path $PSScriptRoot 'backend')
try {
    if ($Rebuild -or !(Test-Path -LiteralPath $Python)) {
        if (Get-Command uv -ErrorAction SilentlyContinue) {
            uv sync --frozen --no-dev
        } else {
            python -m venv .venv
            if ($LASTEXITCODE) { throw 'Python 3.12 or newer is required.' }
            & $Python -m pip install .
        }
        if ($LASTEXITCODE) { throw 'Backend installation failed.' }
    }
    Push-Location (Join-Path $PSScriptRoot 'frontend')
    try {
        if ($Rebuild -or !(Test-Path -LiteralPath 'dist\index.html')) {
            npm.cmd ci --no-audit --no-fund
            if ($LASTEXITCODE) { throw 'Frontend installation failed.' }
            npm.cmd run build
            if ($LASTEXITCODE) { throw 'Frontend build failed.' }
        }
    } finally { Pop-Location }
    & $Python -m app.launcher --port $Port
    if ($LASTEXITCODE) { throw 'Writer failed to start.' }
} finally { Pop-Location }
