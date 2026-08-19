[CmdletBinding()]
param()

$ErrorActionPreference = "Stop"

$sourceRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..")).Path
$dataRoot = Join-Path $env:LOCALAPPDATA "upc-reconnectd"
$appRoot = Join-Path $dataRoot "app"
$settingsPath = Join-Path $dataRoot "settings.json"
$credentialPath = Join-Path $dataRoot "account.dat"
$taskName = "UPC Reconnectd"

foreach ($requiredFile in @($settingsPath, $credentialPath)) {
    if (-not (Test-Path -LiteralPath $requiredFile -PathType Leaf)) {
        throw "Required installed data is missing: $requiredFile"
    }
}
if (-not (Test-Path -LiteralPath $appRoot -PathType Container)) {
    throw "Installed application is missing: $appRoot"
}
if (-not (Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue)) {
    throw "Scheduled task is missing: $taskName"
}

$python = (Get-Command python -ErrorAction Stop).Source
$suffix = [guid]::NewGuid().ToString("N")
$stageRoot = Join-Path $dataRoot (".app.stage." + $suffix)
$backupRoot = Join-Path $dataRoot (".app.backup." + $suffix)
$failedRoot = Join-Path $dataRoot (".app.failed." + $suffix)
$swapped = $false
$updated = $false
$expectedVersion = $null

try {
    New-Item -ItemType Directory -Path $stageRoot | Out-Null
    foreach ($directory in @("src", "deploy", "tests")) {
        Copy-Item -LiteralPath (Join-Path $sourceRoot $directory) `
            -Destination $stageRoot -Recurse
    }
    foreach ($file in @(
        "LICENSE",
        "pyproject.toml",
        "README.md"
    )) {
        Copy-Item -LiteralPath (Join-Path $sourceRoot $file) `
            -Destination $stageRoot
    }

    Get-ChildItem -LiteralPath $stageRoot -Directory -Filter "__pycache__" `
        -Recurse | Remove-Item -Recurse -Force

    $previousPythonPath = $env:PYTHONPATH
    try {
        $env:PYTHONPATH = Join-Path $stageRoot "src"
        & $python -m unittest discover -s (Join-Path $stageRoot "tests") -q
        if ($LASTEXITCODE -ne 0) {
            throw "Staged Windows test suite failed"
        }
        & $python -m upc_reconnectd.windows_cli status
        if ($LASTEXITCODE -ne 0) {
            throw "Staged physical-interface status check failed"
        }
        $expectedVersion = (& $python -m upc_reconnectd --version).Trim()
        if (-not $expectedVersion) {
            throw "Staged version check returned no value"
        }
    }
    finally {
        $env:PYTHONPATH = $previousPythonPath
    }

    Stop-ScheduledTask -TaskName $taskName
    for ($attempt = 0; $attempt -lt 20; $attempt++) {
        if ((Get-ScheduledTask -TaskName $taskName).State -ne "Running") {
            break
        }
        Start-Sleep -Milliseconds 250
    }
    if ((Get-ScheduledTask -TaskName $taskName).State -eq "Running") {
        throw "Scheduled task did not stop"
    }

    Move-Item -LiteralPath $appRoot -Destination $backupRoot
    Move-Item -LiteralPath $stageRoot -Destination $appRoot
    $swapped = $true

    Start-ScheduledTask -TaskName $taskName
    Start-Sleep -Seconds 2
    if ((Get-ScheduledTask -TaskName $taskName).State -ne "Running") {
        throw "Updated scheduled task did not remain running"
    }

    $previousPythonPath = $env:PYTHONPATH
    try {
        $env:PYTHONPATH = Join-Path $appRoot "src"
        $version = (& $python -m upc_reconnectd --version).Trim()
        if ($version -ne $expectedVersion) {
            throw "Unexpected installed version: $version"
        }
        & $python -m upc_reconnectd.windows_cli status
        if ($LASTEXITCODE -ne 0) {
            throw "Installed physical-interface status check failed"
        }
    }
    finally {
        $env:PYTHONPATH = $previousPythonPath
    }

    $updated = $true
}
catch {
    if ($swapped -and (Test-Path -LiteralPath $backupRoot -PathType Container)) {
        Stop-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
        if (Test-Path -LiteralPath $appRoot -PathType Container) {
            Move-Item -LiteralPath $appRoot -Destination $failedRoot
        }
        Move-Item -LiteralPath $backupRoot -Destination $appRoot
        Start-ScheduledTask -TaskName $taskName
    }
    throw
}
finally {
    if (Test-Path -LiteralPath $stageRoot) {
        Remove-Item -LiteralPath $stageRoot -Recurse -Force
    }
    if ($updated -and (Test-Path -LiteralPath $backupRoot)) {
        Remove-Item -LiteralPath $backupRoot -Recurse -Force
    }
    if (Test-Path -LiteralPath $failedRoot) {
        Remove-Item -LiteralPath $failedRoot -Recurse -Force
    }
}

Write-Output "updated=$appRoot"
Write-Output "version=$expectedVersion"
Write-Output "task=$taskName"
Write-Output "credentials=preserved"
