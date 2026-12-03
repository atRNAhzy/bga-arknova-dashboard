$ErrorActionPreference = 'Stop'
$ProjectDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$DashboardUrl = 'http://127.0.0.1:8501'
$AppExe = Join-Path $env:LOCALAPPDATA 'bga-arknova-venv\Scripts\bga-arknova.exe'
$LogDir = Join-Path $ProjectDir 'data\launcher-logs'
$StdoutLog = Join-Path $LogDir 'dashboard-stdout.log'
$StderrLog = Join-Path $LogDir 'dashboard-stderr.log'

function Test-DashboardReady {
    try {
        $response = Invoke-WebRequest -Uri $DashboardUrl -UseBasicParsing -TimeoutSec 1
        return $response.StatusCode -ge 200 -and $response.StatusCode -lt 500
    }
    catch {
        return $false
    }
}

if (Test-DashboardReady) {
    Start-Process $DashboardUrl
    exit 0
}

if (-not (Test-Path -LiteralPath $AppExe)) {
    Add-Type -AssemblyName PresentationFramework
    [System.Windows.MessageBox]::Show(
        "The dashboard is not installed. Run setup.ps1 in the project folder first.",
        "Ark Nova Dashboard",
        'OK',
        'Error'
    ) | Out-Null
    exit 1
}

Set-Location -LiteralPath $ProjectDir
$env:STREAMLIT_SERVER_HEADLESS = 'true'
New-Item -ItemType Directory -Path $LogDir -Force | Out-Null
Start-Process -FilePath $AppExe -ArgumentList 'dashboard' -WorkingDirectory $ProjectDir -WindowStyle Hidden -RedirectStandardOutput $StdoutLog -RedirectStandardError $StderrLog

for ($attempt = 0; $attempt -lt 120; $attempt++) {
    if (Test-DashboardReady) {
        Start-Process $DashboardUrl
        exit 0
    }
    Start-Sleep -Milliseconds 250
}

Add-Type -AssemblyName PresentationFramework
[System.Windows.MessageBox]::Show(
    "Dashboard startup timed out. See data\launcher-logs for details.",
    "Ark Nova Dashboard",
    'OK',
    'Error'
) | Out-Null
exit 1
