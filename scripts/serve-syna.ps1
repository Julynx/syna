param(
    [switch]$NoPause
)

$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $repoRoot
$Host.UI.RawUI.WindowTitle = "Serve Syna to my private network"

function Read-EnvValue {
    param(
        [Parameter(Mandatory = $true)][string]$Key,
        [Parameter(Mandatory = $true)][string]$Path
    )
    if (-not (Test-Path -LiteralPath $Path)) {
        return $null
    }
    $line = Get-Content -LiteralPath $Path |
        Where-Object { $_ -match "^\s*$([regex]::Escape($Key))\s*=" } |
        Select-Object -First 1
    if (-not $line) {
        return $null
    }
    return (($line -split "=", 2)[1]).Trim().Trim('"')
}

function Test-LocalPort {
    param([Parameter(Mandatory = $true)][int]$Port)
    $client = [System.Net.Sockets.TcpClient]::new()
    try {
        $client.Connect("127.0.0.1", $Port)
        return $true
    } catch {
        return $false
    } finally {
        $client.Dispose()
    }
}

function Test-SynaHealth {
    param([Parameter(Mandatory = $true)][string]$Url)
    try {
        $response = Invoke-WebRequest -Uri "$Url/health" -UseBasicParsing -TimeoutSec 2
        return $response.StatusCode -eq 200
    } catch {
        return $false
    }
}

function Find-Tailscale {
    $command = Get-Command tailscale -ErrorAction SilentlyContinue
    if ($command) {
        return $command.Source
    }
    $candidates = @(
        "$env:ProgramFiles\Tailscale\tailscale.exe",
        "${env:ProgramFiles(x86)}\Tailscale\tailscale.exe"
    )
    foreach ($candidate in $candidates) {
        if ($candidate -and (Test-Path -LiteralPath $candidate)) {
            return $candidate
        }
    }
    return $null
}

function Write-Ok {
    param([string]$Message)
    Write-Host "  [ok] $Message" -ForegroundColor Green
}

function Write-Fail {
    param([string]$Message)
    Write-Host "  [error] $Message" -ForegroundColor Red
}

function Exit-WithPause {
    param([int]$Code = 0)
    Write-Host ""
    if (-not $NoPause) {
        Read-Host "Press Enter to close" | Out-Null
    }
    exit $Code
}

Write-Host "Serve Syna to my private network" -ForegroundColor Cyan
Write-Host "  Repo: $repoRoot"

try {
    $envPath = Join-Path $repoRoot ".env"
    if (-not (Test-Path -LiteralPath $envPath)) {
        Write-Fail "No .env found. Run scripts\setup_remote_access.py first."
        Exit-WithPause 1
    }

    $remoteUrl = Read-EnvValue "SYNA_REMOTE_URL" $envPath
    if (-not $remoteUrl) {
        Write-Fail "Remote access is not configured. Run scripts\setup_remote_access.py first."
        Exit-WithPause 1
    }

    $git = Get-Command git -ErrorAction SilentlyContinue
    if ($git) {
        $branch = (& $git.Source -C $repoRoot rev-parse --abbrev-ref HEAD 2>$null).Trim()
    } else {
        $branch = ""
    }
    if ($branch -ne "feature/remote-phone-access") {
        Write-Fail "Remote-phone-access branch is not checked out (current: $branch)."
        Exit-WithPause 1
    }
    Write-Ok "Syna located and remote-phone-access is checked out ($branch)"

    $tlsCert = Read-EnvValue "SYNA_REMOTE_TLS_CERT" $envPath
    $tlsKey = Read-EnvValue "SYNA_REMOTE_TLS_KEY" $envPath
    if (
        -not $tlsCert -or
        -not (Test-Path -LiteralPath $tlsCert) -or
        -not $tlsKey -or
        -not (Test-Path -LiteralPath $tlsKey)
    ) {
        Write-Fail "Remote TLS certificate files are missing. Run scripts\setup_remote_access.py."
        Exit-WithPause 1
    }
    Write-Ok "Remote HTTPS certificate files found"

    $tailscale = Find-Tailscale
    if (-not $tailscale) {
        Write-Fail "Tailscale is not installed. Install it first."
        Exit-WithPause 1
    }

    $tailscaleStatus = $null
    for ($attempt = 0; $attempt -lt 15; $attempt++) {
        try {
            $tailscaleStatus = & $tailscale status --json 2>$null | ConvertFrom-Json
        } catch {
            $tailscaleStatus = $null
        }
        if ($tailscaleStatus -and $tailscaleStatus.BackendState -eq "Running") {
            break
        }
        if ($attempt -eq 0) {
            Write-Host "  Waiting for Tailscale to connect..."
        }
        Start-Sleep -Seconds 1
    }
    if (-not $tailscaleStatus -or $tailscaleStatus.BackendState -ne "Running") {
        Write-Fail "Tailscale is not connected. Open Tailscale and connect, then retry."
        Exit-WithPause 1
    }
    Write-Ok "Tailscale is up"

    $serveOutput = & $tailscale serve --bg --tcp=443 --proxy-protocol=2 tcp://127.0.0.1:8443 2>&1
    if ($LASTEXITCODE -ne 0) {
        Write-Fail "Could not configure Tailscale Serve: $serveOutput"
        Exit-WithPause 1
    }
    Write-Ok "Tailscale Serve route is active"

    $localUrl = "http://127.0.0.1:8000"
    if (Test-LocalPort 8000) {
        if (Test-SynaHealth $localUrl) {
            Write-Ok "Syna is already running"
            Write-Host "  Local: $localUrl"
            Write-Host "  Phone: $remoteUrl"
            Exit-WithPause 0
        }
        Write-Fail "Port 8000 is already in use by another process."
        Exit-WithPause 1
    }

    $synaExe = Join-Path $repoRoot ".venv\Scripts\syna.exe"
    if (Test-Path -LiteralPath $synaExe) {
        Write-Ok "Syna executable found"
        $startSyna = { & $synaExe }
    } else {
        $uv = Get-Command uv -ErrorAction SilentlyContinue
        if (-not $uv) {
            Write-Fail "Syna is not built and uv was not found. Run uv sync first."
            Exit-WithPause 1
        }
        Write-Ok "Syna will start through uv"
        $startSyna = { & $uv.Source run syna }
    }

    Write-Host ""
    Write-Host "Starting Syna server..." -ForegroundColor Cyan
    Write-Host "  Local: $localUrl"
    Write-Host "  Phone: $remoteUrl"
    Write-Host ""
    Write-Host "Press Ctrl+C to stop Syna."
    Write-Host ""

    & $startSyna
    $exitCode = $LASTEXITCODE
    if ($exitCode -ne 0) {
        Write-Fail "Syna exited with code $exitCode."
    }
    Exit-WithPause $exitCode
} catch {
    Write-Fail "Could not start Syna: $($_.Exception.Message)"
    Exit-WithPause 1
}
