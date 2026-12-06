param(
    [ValidateRange(0, 2147483647)]
    [int]$InterfaceIndex = 0,
    [ValidateSet('Dhcp', 'Link')]
    [string]$SuffixOrigin = 'Dhcp',
    [switch]$SkipBuild,
    [string]$TaskName = 'DNSHE-HostIPv6'
)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
if ([string]::IsNullOrWhiteSpace($TaskName)) { throw 'TaskName must not be empty.' }

# An unavailable IPv6 must not prevent opening the dashboard to choose another source.
try {
    & (Join-Path $PSScriptRoot 'Export-HostIPv6.ps1') -InterfaceIndex $InterfaceIndex -SuffixOrigin $SuffixOrigin
} catch {
    Write-Warning 'No usable host IPv6 yet. The dashboard can still be configured for public or manual IP.'
}
docker compose config --quiet
if ($LASTEXITCODE -ne 0) { throw 'Compose validation failed.' }
if (-not $SkipBuild) {
    docker compose build
    if ($LASTEXITCODE -ne 0) { throw 'Image build failed; the scheduled task was not installed.' }
}

# S4U runs the local-only exporter on a non-interactive desktop, avoiding console flashes.
# No account password is stored or requested; Docker stays in its existing user session.
$scheduler = New-Object -ComObject 'Schedule.Service'
$scheduler.Connect()
$folder = $scheduler.GetFolder('\')
$task = $scheduler.NewTask(0)
$task.RegistrationInfo.Description = 'Export the Windows host IPv6 for the NUX DNSHE DDNS dashboard.'
$taskUser = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$task.Principal.UserId = $taskUser
$task.Principal.LogonType = 2
$task.Settings.Enabled = $true
$task.Settings.StartWhenAvailable = $true
$task.Settings.DisallowStartIfOnBatteries = $false
$task.Settings.StopIfGoingOnBatteries = $false
$task.Settings.MultipleInstances = 2
$task.Settings.ExecutionTimeLimit = 'PT30S'
$trigger = $task.Triggers.Create(1)
$trigger.StartBoundary = (Get-Date).AddMinutes(1).ToString('s')
$trigger.Repetition.Interval = 'PT1M'
$trigger.Enabled = $true
$logon = $task.Triggers.Create(9)
$logon.UserId = $task.Principal.UserId
$action = $task.Actions.Create(0)
$action.Path = Join-Path $env:SystemRoot 'System32/WindowsPowerShell/v1.0/powershell.exe'
$exportScript = Join-Path $PSScriptRoot 'Export-HostIPv6.ps1'
$action.Arguments = '-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "{0}" -InterfaceIndex {1} -SuffixOrigin {2}' -f $exportScript, $InterfaceIndex, $SuffixOrigin
$action.WorkingDirectory = $PSScriptRoot
$registered = $folder.RegisterTaskDefinition($TaskName, $task, 6, $taskUser, $null, 2)
[void]$registered.Run($null)

docker compose up -d --no-build
if ($LASTEXITCODE -ne 0) { throw 'Container start failed; inspect docker compose logs.' }
Write-Output 'DNSHE IPv6 dashboard started: http://127.0.0.1:6789 (docker compose logs --tail=30).'
