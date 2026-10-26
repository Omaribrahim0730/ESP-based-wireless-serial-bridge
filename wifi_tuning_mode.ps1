<#
.SYNOPSIS
    Puts the laptop Wi-Fi into a quiet, low-latency "tuning mode" for the ESP bridge,
    and restores normal behaviour afterwards.

.USAGE (run PowerShell as Administrator, while connected to the ESP hotspot)
    .\wifi_tuning_mode.ps1 -Mode Apply
    .\wifi_tuning_mode.ps1 -Mode Revert

What "Apply" does (all reversible with -Mode Revert):
    1. Marks the ESP Wi-Fi profile as metered      -> Windows Update / OneDrive / Store stop background traffic.
    2. Disables NCSI active internet probing       -> no repeated msftconnecttest.com checks.
    3. Disables IPv6 on the Wi-Fi adapter          -> no IPv6 router solicitations / DHCPv6 / multicast chatter.
    4. Clears DNS servers on the Wi-Fi adapter     -> no DNS queries (bing, google, msft) sent over Wi-Fi.
    5. Disables Wi-Fi background scanning          -> no 100-300 ms off-channel scans (main cause of latency spikes).
       NOTE: while scanning is off Windows will not auto-connect to any network. Run -Mode Revert when done.
#>
param(
    [Parameter(Mandatory = $true)][ValidateSet('Apply', 'Revert')][string]$Mode,
    [string]$Ssid = 'ESP-01S_Bridge'
)

$ErrorActionPreference = 'Stop'

$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Host 'Please run this script as Administrator.' -ForegroundColor Red
    exit 1
}

# Find the Wi-Fi interface name (e.g. "Wi-Fi")
$ifLine = (netsh wlan show interfaces) | Where-Object { $_ -match '^\s+Name\s+:' } | Select-Object -First 1
if (-not $ifLine) { Write-Host 'No Wi-Fi interface found.' -ForegroundColor Red; exit 1 }
$iface = ($ifLine -split ':', 2)[1].Trim()
Write-Host "Wi-Fi interface: $iface"

$ncsiKey = 'HKLM:\SYSTEM\CurrentControlSet\Services\NlaSvc\Parameters\Internet'

function Step($text, [scriptblock]$action) {
    try { & $action | Out-Null; Write-Host "  [OK]   $text" -ForegroundColor Green }
    catch { Write-Host "  [FAIL] $text : $($_.Exception.Message)" -ForegroundColor Yellow }
}

if ($Mode -eq 'Apply') {
    $connected = (netsh wlan show interfaces) -match "^\s+SSID\s+:\s+$([regex]::Escape($Ssid))\s*$"
    if (-not $connected) {
        Write-Host "Connect to '$Ssid' first, then run this again." -ForegroundColor Red
        exit 1
    }

    Step "Mark '$Ssid' profile as metered" { netsh wlan set profileparameter name="$Ssid" cost=Fixed }
    Step 'Disable NCSI active internet probing' { Set-ItemProperty -Path $ncsiKey -Name EnableActiveProbing -Value 0 -Type DWord }
    Step "Disable IPv6 on '$iface'" { Disable-NetAdapterBinding -Name $iface -ComponentID ms_tcpip6 }
    Step "Clear DNS servers on '$iface'" { netsh interface ipv4 set dnsservers name="$iface" static address=none validate=no }
    Step "Disable NetBIOS over TCP/IP on '$iface'" {
        $w = Get-CimInstance Win32_NetworkAdapterConfiguration | Where-Object { $_.IPEnabled -and ($_.Description -match 'Wireless|Wi-Fi|8260' -or $_.ServiceName -match 'netwtw') }
        if ($w) { Invoke-CimMethod -InputObject $w -MethodName SetTcpipNetbios -Arguments @{TcpipNetbiosOptions = [uint32]2} }
    }
    Step "Disable background scanning on '$iface'" { netsh wlan set autoconfig enabled=no interface="$iface" }

    Write-Host "`nTuning mode ACTIVE. Run '.\wifi_tuning_mode.ps1 -Mode Revert' when finished." -ForegroundColor Cyan
}
else {
    Step "Re-enable background scanning on '$iface'" { netsh wlan set autoconfig enabled=yes interface="$iface" }
    Step "Restore DHCP DNS on '$iface'" { netsh interface ipv4 set dnsservers name="$iface" source=dhcp }
    Step "Restore NetBIOS over TCP/IP on '$iface'" {
        $w = Get-CimInstance Win32_NetworkAdapterConfiguration | Where-Object { $_.IPEnabled -and ($_.Description -match 'Wireless|Wi-Fi|8260' -or $_.ServiceName -match 'netwtw') }
        if ($w) { Invoke-CimMethod -InputObject $w -MethodName SetTcpipNetbios -Arguments @{TcpipNetbiosOptions = [uint32]0} }
    }
    Step "Re-enable IPv6 on '$iface'" { Enable-NetAdapterBinding -Name $iface -ComponentID ms_tcpip6 }
    Step 'Re-enable NCSI active internet probing' { Set-ItemProperty -Path $ncsiKey -Name EnableActiveProbing -Value 1 -Type DWord }
    Step "Mark '$Ssid' profile as unmetered" { netsh wlan set profileparameter name="$Ssid" cost=Unrestricted }

    Write-Host "`nNormal Wi-Fi behaviour restored." -ForegroundColor Cyan
}
