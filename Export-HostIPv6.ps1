param(
    [ValidateRange(0, 2147483647)]
    [int]$InterfaceIndex = 0,
    [ValidateSet('Dhcp', 'Link')]
    [string]$SuffixOrigin = 'Dhcp',
    [string]$DashboardConfigPath = ''
)
$ErrorActionPreference = 'Stop'
$stateDirectory = Join-Path $PSScriptRoot 'state'
[void][IO.Directory]::CreateDirectory($stateDirectory)
try {
    # The dashboard owns these preferences after initial configuration.
    if ([string]::IsNullOrWhiteSpace($DashboardConfigPath)) {
        $DashboardConfigPath = Join-Path $PSScriptRoot 'dashboard-data/state.json'
    }
    if (Test-Path -LiteralPath $DashboardConfigPath) {
        $dashboard = [IO.File]::ReadAllText($DashboardConfigPath) | ConvertFrom-Json
        if ($null -ne $dashboard.config.hostInterfaceIndex) {
            $configuredIndex = $dashboard.config.hostInterfaceIndex
            if ($configuredIndex -isnot [ValueType] -or $configuredIndex -lt 0 -or
                $configuredIndex -gt [int]::MaxValue -or $configuredIndex -ne [Math]::Floor($configuredIndex)) {
                throw 'Invalid interface index in dashboard configuration.'
            }
            $InterfaceIndex = [int]$configuredIndex
        }
        if ($null -ne $dashboard.config.hostSuffixOrigin) {
            if ($dashboard.config.hostSuffixOrigin -notin @('Dhcp', 'Link')) {
                throw 'Invalid suffix origin in dashboard configuration.'
            }
            $SuffixOrigin = $dashboard.config.hostSuffixOrigin
        }
    }
    if ($InterfaceIndex -eq 0) {
        $route = Get-NetRoute -AddressFamily IPv6 -DestinationPrefix '::/0' |
            Sort-Object RouteMetric | Select-Object -First 1
        if ($null -eq $route) { throw 'No default IPv6 route found.' }
        $InterfaceIndex = $route.InterfaceIndex
    }
    $addresses = @(Get-NetIPAddress -AddressFamily IPv6 -InterfaceIndex $InterfaceIndex |
        Where-Object {
            $_.IPAddress -match '^[23]' -and
            $_.AddressState -eq 'Preferred' -and
            -not $_.SkipAsSource -and
            $_.SuffixOrigin.ToString() -eq $SuffixOrigin
        })
    if ($addresses.Count -ne 1) {
        throw "Expected one public $SuffixOrigin IPv6 on interface $InterfaceIndex; found $($addresses.Count)."
    }
    $address = [Net.IPAddress]::Parse($addresses[0].IPAddress)
    if ($address.AddressFamily -ne [Net.Sockets.AddressFamily]::InterNetworkV6) {
        throw 'The selected address is not IPv6.'
    }
    $state = [ordered]@{
        ip = $address.ToString()
        updatedAt = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
        interfaceIndex = $InterfaceIndex
        suffixOrigin = $SuffixOrigin
    }
    $json = $state | ConvertTo-Json -Compress
    $target = Join-Path $stateDirectory 'ipv6.json'
    $temporary = Join-Path $stateDirectory ('ipv6.' + [guid]::NewGuid().ToString('N') + '.tmp')
    [IO.File]::WriteAllText($temporary, $json, [Text.UTF8Encoding]::new($false))
    if ([IO.File]::Exists($target)) {
        # A concrete backup path avoids PowerShell 5.1 converting null to ''.
        $backup = Join-Path $stateDirectory 'ipv6.previous.json'
        [IO.File]::Replace($temporary, $target, $backup)
    } else {
        [IO.File]::Move($temporary, $target)
    }
    Remove-Item -LiteralPath (Join-Path $stateDirectory 'last-error.txt') -ErrorAction SilentlyContinue
    Write-Output $json
} catch {
    [IO.File]::WriteAllText((Join-Path $stateDirectory 'last-error.txt'), $_.Exception.Message)
    throw
}
