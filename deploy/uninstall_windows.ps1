[CmdletBinding()]
param(
    [switch]$RemoveCredentials
)

$ErrorActionPreference = "Stop"

$dataRoot = Join-Path $env:LOCALAPPDATA "upc-reconnectd"
$appRoot = Join-Path $dataRoot "app"
$taskName = "UPC Reconnectd"
$resolvedDataRoot = [System.IO.Path]::GetFullPath($dataRoot)
$resolvedAppRoot = [System.IO.Path]::GetFullPath($appRoot)

if (-not $resolvedAppRoot.StartsWith(
    $resolvedDataRoot + [System.IO.Path]::DirectorySeparatorChar,
    [System.StringComparison]::OrdinalIgnoreCase
)) {
    throw "Refusing an application path outside the application data root"
}

$task = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
if ($task) {
    Stop-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
    for ($attempt = 0; $attempt -lt 20; $attempt++) {
        if ((Get-ScheduledTask -TaskName $taskName).State -ne "Running") {
            break
        }
        Start-Sleep -Milliseconds 250
    }
    Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
}

if (Test-Path -LiteralPath $appRoot) {
    Remove-Item -LiteralPath $appRoot -Recurse -Force
}

$logPath = Join-Path $dataRoot "upc-reconnectd.log"
if (Test-Path -LiteralPath $logPath) {
    Remove-Item -LiteralPath $logPath -Force
}

if ($RemoveCredentials) {
    foreach ($path in @(
        (Join-Path $dataRoot "account.dat"),
        (Join-Path $dataRoot "mail.dat"),
        (Join-Path $dataRoot "settings.json")
    )) {
        if (Test-Path -LiteralPath $path) {
            Remove-Item -LiteralPath $path -Force
        }
    }
}

if ((Test-Path -LiteralPath $dataRoot) -and
    -not (Get-ChildItem -Force -LiteralPath $dataRoot)) {
    Remove-Item -LiteralPath $dataRoot -Force
}

Write-Output "scheduled task removed"
if ($RemoveCredentials) {
    Write-Output "DPAPI credential and settings removed"
}
else {
    Write-Output "DPAPI credential and settings preserved"
}
