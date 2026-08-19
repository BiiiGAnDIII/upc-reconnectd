[CmdletBinding()]
param()

$ErrorActionPreference = "Stop"

$sourceRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..")).Path
$dataRoot = Join-Path $env:LOCALAPPDATA "upc-reconnectd"
$appRoot = Join-Path $dataRoot "app"
$settingsPath = Join-Path $dataRoot "settings.json"
$credentialPath = Join-Path $dataRoot "account.dat"
$mailCredentialPath = Join-Path $dataRoot "mail.dat"
$taskName = "UPC Reconnectd"

if (-not (Test-Path -LiteralPath $settingsPath -PathType Leaf)) {
    throw "Windows settings are missing: $settingsPath"
}
if (-not (Test-Path -LiteralPath $credentialPath -PathType Leaf)) {
    throw "DPAPI credential is missing: $credentialPath"
}
if (Test-Path -LiteralPath $appRoot) {
    throw "Installation already exists: $appRoot"
}
if (Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue) {
    throw "Scheduled task already exists: $taskName"
}

$python = (Get-Command python -ErrorAction Stop).Source
$pythonw = Join-Path (Split-Path -Parent $python) "pythonw.exe"
if (-not (Test-Path -LiteralPath $pythonw -PathType Leaf)) {
    throw "pythonw.exe was not found beside: $python"
}

$currentIdentity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
$credentialAcl = New-Object System.Security.AccessControl.FileSecurity
$credentialAcl.SetOwner($currentIdentity.User)
$credentialAcl.SetAccessRuleProtection($true, $false)
$credentialRule = New-Object System.Security.AccessControl.FileSystemAccessRule(
    $currentIdentity.User,
    [System.Security.AccessControl.FileSystemRights]::FullControl,
    [System.Security.AccessControl.AccessControlType]::Allow
)
$credentialAcl.AddAccessRule($credentialRule)
foreach ($protectedPath in @($credentialPath, $mailCredentialPath)) {
    if (Test-Path -LiteralPath $protectedPath -PathType Leaf) {
        Set-Acl -LiteralPath $protectedPath -AclObject $credentialAcl
    }
}

New-Item -ItemType Directory -Path $dataRoot -Force | Out-Null
$stageRoot = Join-Path $dataRoot (".app.stage." + [guid]::NewGuid().ToString("N"))
$resolvedDataRoot = [System.IO.Path]::GetFullPath($dataRoot)
$resolvedStageRoot = [System.IO.Path]::GetFullPath($stageRoot)
if (-not $resolvedStageRoot.StartsWith(
    $resolvedDataRoot + [System.IO.Path]::DirectorySeparatorChar,
    [System.StringComparison]::OrdinalIgnoreCase
)) {
    throw "Refusing a staging path outside the application data root"
}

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

    $previousPythonPath = $env:PYTHONPATH
    try {
        $env:PYTHONPATH = Join-Path $stageRoot "src"
        & $python -m unittest discover -s (Join-Path $stageRoot "tests") -q
        if ($LASTEXITCODE -ne 0) {
            throw "Staged Windows test suite failed"
        }
        & $python -m upc_reconnectd.windows_cli status
        if ($LASTEXITCODE -ne 0) {
            throw "Physical-interface status check failed"
        }
    }
    finally {
        $env:PYTHONPATH = $previousPythonPath
    }

    Move-Item -LiteralPath $stageRoot -Destination $appRoot

    $runner = Join-Path $appRoot "deploy\run_windows_daemon.py"
    $action = New-ScheduledTaskAction `
        -Execute $pythonw `
        -Argument ('"{0}"' -f $runner) `
        -WorkingDirectory $appRoot
    $userId = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $userId
    $principal = New-ScheduledTaskPrincipal `
        -UserId $userId `
        -LogonType Interactive `
        -RunLevel Limited
    $taskSettings = New-ScheduledTaskSettingsSet `
        -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries `
        -StartWhenAvailable `
        -ExecutionTimeLimit ([TimeSpan]::Zero) `
        -MultipleInstances IgnoreNew `
        -RestartCount 3 `
        -RestartInterval (New-TimeSpan -Minutes 1)

    Register-ScheduledTask `
        -TaskName $taskName `
        -Action $action `
        -Trigger $trigger `
        -Principal $principal `
        -Settings $taskSettings | Out-Null
    Start-ScheduledTask -TaskName $taskName
}
finally {
    if (Test-Path -LiteralPath $stageRoot) {
        Remove-Item -LiteralPath $stageRoot -Recurse -Force
    }
}

Write-Output "installed=$appRoot"
Write-Output "task=$taskName"
Write-Output "credentials=DPAPI current-user scope"
