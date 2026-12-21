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

function Exit-WithPause {
    param([int]$Code = 0)
    Write-Host ""
    if (-not $NoPause) {
        Read-Host "Press Enter to close" | Out-Null
    }
    exit $Code
}

$envPath = Join-Path $repoRoot ".env"
$remoteUrl = Read-EnvValue "SYNA_REMOTE_URL" $envPath
if (-not $remoteUrl) {
    Write-Host "Remote access is not configured." -ForegroundColor Red
    Write-Host "Run: uv run python scripts\setup_remote_access.py"
    Exit-WithPause 1
}
$localUrl = "http://127.0.0.1:8000"

try {
    if (Test-LocalPort 8000) {
        Write-Host "Syna is already running." -ForegroundColor Yellow
        Write-Host "  Local: $localUrl"
        Write-Host "  Phone: $remoteUrl"
        Exit-WithPause 0
    }

    $tailscale = Find-Tailscale
    if (-not $tailscale) {
        Write-Host "Tailscale is not installed. Install it first." -ForegroundColor Red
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
        Start-Sleep -Seconds 1
    }
    if (-not $tailscaleStatus -or $tailscaleStatus.BackendState -ne "Running") {
        Write-Host "Tailscale is not connected. Open Tailscale and connect, then retry." -ForegroundColor Red
        Exit-WithPause 1
    }

    $serveOutput = & $tailscale serve --bg --tcp=443 --proxy-protocol=2 tcp://127.0.0.1:8443 2>&1
    if ($LASTEXITCODE -ne 0) {
        Write-Host "Could not configure Tailscale Serve:" -ForegroundColor Red
        Write-Host $serveOutput
        Exit-WithPause 1
    }

    Write-Host ""
    Write-Host "Serving Syna to your private network" -ForegroundColor Green
    Write-Host "  Local: $localUrl"
    Write-Host "  Phone: $remoteUrl"
    Write-Host ""
    Write-Host "Press Ctrl+C to stop Syna."
    Write-Host ""

    $synaExe = Join-Path $repoRoot ".venv\Scripts\syna.exe"
    if (Test-Path -LiteralPath $synaExe) {
        & $synaExe
    } else {
        & uv run syna
    }
    $exitCode = $LASTEXITCODE
    if ($exitCode -ne 0) {
        Write-Host "Syna exited with code $exitCode." -ForegroundColor Red
    }
    Exit-WithPause $exitCode
} catch {
    Write-Host "Could not start Syna: $($_.Exception.Message)" -ForegroundColor Red
    Exit-WithPause 1
}
