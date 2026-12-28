<#
.SYNOPSIS
    Offline 2.4 GHz PC Mobile Hotspot Controller (WinRT NetworkOperatorTetheringManager + Auto-*MSLOOP).
    Starts Windows 10/11's native 2.4 GHz WPA2 Mobile Hotspot (192.168.137.1 + DHCP) even when
    there is zero Internet, no active router connection, or Wi-Fi radio is initially OFF.

.USAGE
    .\pc_hotspot_mode.ps1 -Enable [-Ssid "MyAP"] [-Password "Password123"] [-DisconnectClientWifi] [-ExternalNcsi]
    .\pc_hotspot_mode.ps1 -Disable
    .\pc_hotspot_mode.ps1 -Status
#>
param(
    [ValidateSet('Enable', 'Disable', 'Status', '')][string]$Mode = '',
    [switch]$Enable,
    [switch]$Disable,
    [switch]$Status,
    [string]$Ssid = '',
    [string]$Password = '',
    [string]$StateFile = '',
    [string]$WifiBackupFile = '',
    [switch]$ExternalNcsi,
    [switch]$DisconnectClientWifi
)

$ErrorActionPreference = 'Continue'

if ($Enable) { $Mode = 'Enable' }
elseif ($Disable) { $Mode = 'Disable' }
elseif ($Status) { $Mode = 'Status' }

if (-not $Mode) {
    Write-Host "Usage: .\pc_hotspot_mode.ps1 -Enable | -Disable | -Status [-Ssid ... -Password ...]"
    exit 1
}

$appDataRoot = if ($env:LOCALAPPDATA) { $env:LOCALAPPDATA } elseif ($env:APPDATA) { $env:APPDATA } else { $PSScriptRoot }
$appDataDir = Join-Path $appDataRoot 'WirelessSerialBridgeV6'
if (-not (Test-Path $appDataDir)) {
    New-Item -ItemType Directory -Path $appDataDir -Force -ErrorAction SilentlyContinue | Out-Null
}
if (-not $StateFile) {
    $StateFile = Join-Path $appDataDir 'pc_hotspot_state.json'
} else {
    $pDir = Split-Path $StateFile -Parent
    if ($pDir -and -not (Test-Path $pDir)) {
        New-Item -ItemType Directory -Path $pDir -Force -ErrorAction SilentlyContinue | Out-Null
    }
}
if (-not $WifiBackupFile) {
    $WifiBackupFile = Join-Path $appDataDir 'wifi_tuning_backup.json'
}

Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Networking.Connectivity.NetworkInformation, Windows.Networking.Connectivity, ContentType = WindowsRuntime]
$null = [Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager, Windows.Networking.NetworkOperators, ContentType = WindowsRuntime]
$null = [Windows.Networking.NetworkOperators.NetworkOperatorTetheringOperationResult, Windows.Networking.NetworkOperators, ContentType = WindowsRuntime]
try { $null = [Windows.Networking.NetworkOperators.TetheringWiFiBand, Windows.Networking.NetworkOperators, ContentType = WindowsRuntime] } catch {}
$null = [Windows.Devices.Radios.Radio, Windows.Devices.Radios, ContentType = WindowsRuntime]
$null = [Windows.Devices.Radios.RadioState, Windows.Devices.Radios, ContentType = WindowsRuntime]

$script:AsTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]
$script:AsTaskAction = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncAction'
})[0]

function Await-WinRTOp($WinRtTask, [Type]$ResultType, [int]$TimeoutMs = 15000) {
    $asTask = $script:AsTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    if (-not $netTask.Wait($TimeoutMs)) {
        return $null
    }
    return $netTask.Result
}

function Await-WinRTAction($WinRtAction, [int]$TimeoutMs = 15000) {
    $netTask = $script:AsTaskAction.Invoke($null, @($WinRtAction))
    if (-not $netTask.Wait($TimeoutMs)) {
        throw "WinRT action timed out after ${TimeoutMs}ms."
    }
}

# Load precompiled scripts\bridge_win_net.dll (~20 ms) or compile atomically once into %LOCALAPPDATA% cache.
$script:ExpectedHelperVersion = 2
function Ensure-BridgeWinNetHelper() {
    if (([System.Management.Automation.PSTypeName]'WirelessBridgeNet.DeviceControl').Type) {
        return $true
    }
    $bundledDll = Join-Path $PSScriptRoot 'bridge_win_net.dll'
    $csPath = Join-Path $PSScriptRoot 'bridge_win_net.cs'

    if (Test-Path $bundledDll) {
        try {
            Add-Type -Path $bundledDll -ErrorAction Stop
            if (([System.Management.Automation.PSTypeName]'WirelessBridgeNet.DeviceControl').Type) {
                $ver = 0
                try { $ver = [int][WirelessBridgeNet.DeviceControl]::HelperVersion } catch {}
                if ($ver -ge $script:ExpectedHelperVersion) {
                    return $true
                }
            }
        } catch {}
    }

    if (Test-Path $csPath) {
        try {
            $sha = [System.Security.Cryptography.SHA256]::Create()
            $hashHex = ([BitConverter]::ToString($sha.ComputeHash([System.IO.File]::ReadAllBytes($csPath))) -replace '-', '').Substring(0, 8).ToLowerInvariant()
            $sha.Dispose()
            $cacheDll = Join-Path $appDataDir "bridge_win_net_$hashHex.dll"
            if (Test-Path $cacheDll) {
                try {
                    Add-Type -Path $cacheDll -ErrorAction Stop
                    if (([System.Management.Automation.PSTypeName]'WirelessBridgeNet.DeviceControl').Type) {
                        return $true
                    }
                } catch {
                    # Auto-heal corrupt or truncated cached assembly
                    Remove-Item -Path $cacheDll -Force -ErrorAction SilentlyContinue
                }
            }
            $srcText = Get-Content -Path $csPath -Raw -Encoding UTF8
            $tmpDll = Join-Path $appDataDir ("bridge_win_net_${hashHex}_$PID.tmp.dll")
            try {
                Remove-Item -Path $tmpDll -Force -ErrorAction SilentlyContinue
                Add-Type -TypeDefinition $srcText -Language CSharp -OutputAssembly $tmpDll -OutputType Library -ErrorAction Stop
                try {
                    [System.IO.File]::Move($tmpDll, $cacheDll)
                } catch {
                    Remove-Item -Path $tmpDll -Force -ErrorAction SilentlyContinue
                }
                if (Test-Path $cacheDll) {
                    Add-Type -Path $cacheDll -ErrorAction Stop
                } else {
                    Add-Type -TypeDefinition $srcText -Language CSharp -ErrorAction Stop
                }
            } catch {
                Remove-Item -Path $tmpDll -Force -ErrorAction SilentlyContinue
                Add-Type -TypeDefinition $srcText -Language CSharp -ErrorAction Stop
            }
            if (([System.Management.Automation.PSTypeName]'WirelessBridgeNet.DeviceControl').Type) {
                return $true
            }
        } catch {}
    }
    return $false
}

function Get-WifiRadio() {
    try {
        $radios = Await-WinRTOp ([Windows.Devices.Radios.Radio]::GetRadiosAsync()) ([System.Collections.Generic.IReadOnlyList[Windows.Devices.Radios.Radio]])
        return ($radios | Where-Object { $_.Kind -eq 'WiFi' } | Select-Object -First 1)
    } catch {
        return $null
    }
}

function Get-LoopbackPnpDevices() {
    if (Ensure-BridgeWinNetHelper) {
        try {
            $found = [WirelessBridgeNet.DeviceControl]::FindNetDevices('*MSLOOP', 'KM-TEST Loopback', $false)
            return @($found | ForEach-Object {
                [PSCustomObject]@{
                    InstanceId   = $_.InstanceId
                    FriendlyName = $_.FriendlyName
                    Status       = if ($_.IsOk) { 'OK' } else { 'Error' }
                    IsOk         = [bool]$_.IsOk
                    IsDisabled   = [bool]$_.IsDisabled
                }
            })
        } catch {}
    }
    return @(Get-PnpDevice -Class Net -ErrorAction SilentlyContinue | Where-Object {
        ($_.HardwareID -contains '*MSLOOP') -or ($_.FriendlyName -match 'KM-TEST Loopback')
    })
}

function Set-PnpDeviceStateFast([string]$instanceId, [bool]$enableState) {
    if (-not $instanceId) { return $false }
    if (Ensure-BridgeWinNetHelper) {
        try {
            if ([WirelessBridgeNet.DeviceControl]::SetDeviceState($instanceId, $enableState)) {
                return $true
            }
        } catch {}
    }
    try {
        if ($enableState) {
            Enable-PnpDevice -InstanceId $instanceId -Confirm:$false -ErrorAction Stop | Out-Null
        } else {
            Disable-PnpDevice -InstanceId $instanceId -Confirm:$false -ErrorAction Stop | Out-Null
        }
        return $true
    } catch {
        return $false
    }
}

# Locale-independent *MSLOOP NetCfgInstanceId lookup via Class Registry MatchingDeviceId='*msloop'
function Get-LoopbackRegistryGuids() {
    $guids = @()
    try {
        Get-ChildItem 'HKLM:\SYSTEM\CurrentControlSet\Control\Class\{4d36e972-e325-11ce-bfc1-08002be10318}' -ErrorAction SilentlyContinue | ForEach-Object {
            try {
                $p = Get-ItemProperty $_.PSPath -Name 'MatchingDeviceId','NetCfgInstanceId' -ErrorAction SilentlyContinue
                if ($p -and $p.NetCfgInstanceId -and ($p.MatchingDeviceId -ieq '*msloop')) {
                    $guids += [string]$p.NetCfgInstanceId
                }
            } catch {}
        }
    } catch {}
    return $guids
}

function Get-LoopbackNicFast() {
    try {
        $loopGuids = @(Get-LoopbackRegistryGuids)
        $nics = [System.Net.NetworkInformation.NetworkInterface]::GetAllNetworkInterfaces()
        foreach ($n in $nics) {
            $isLoop = ($loopGuids.Count -gt 0 -and ($loopGuids -contains $n.Id)) -or ($n.Description -match 'KM-TEST')
            if ($isLoop) {
                $ipProps = $n.GetIPProperties()
                $ifIdx = 0
                try { $ifIdx = [int]$ipProps.GetIPv4Properties().Index } catch {}
                $hasIp = $false
                foreach ($u in $ipProps.UnicastAddresses) {
                    if ($u.Address.AddressFamily -eq [System.Net.Sockets.AddressFamily]::InterNetwork -and $u.Address.ToString() -eq '10.254.254.1') {
                        $hasIp = $true
                        break
                    }
                }
                $hasDns = $false
                foreach ($d in $ipProps.DnsAddresses) {
                    if ($d.AddressFamily -eq [System.Net.Sockets.AddressFamily]::InterNetwork -and $d.ToString() -eq '10.254.254.1') {
                        $hasDns = $true
                        break
                    }
                }
                return [PSCustomObject]@{
                    Name          = $n.Name
                    Description   = $n.Description
                    InterfaceGuid = $n.Id
                    IfIndex       = $ifIdx
                    IsUp          = ($n.OperationalStatus -eq [System.Net.NetworkInformation.OperationalStatus]::Up)
                    HasStaticIp   = $hasIp
                    HasStaticDns  = $hasDns
                }
            }
        }
    } catch {}
    return $null
}

function Get-AnyTetheringManager() {
    $inet = $null
    try { $inet = [Windows.Networking.Connectivity.NetworkInformation]::GetInternetConnectionProfile() } catch {}
    if ($inet) {
        try {
            $tm = [Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager]::CreateFromConnectionProfile($inet)
            if ($tm) { return $tm }
        } catch {}
    }
    try {
        $profiles = [Windows.Networking.Connectivity.NetworkInformation]::GetConnectionProfiles()
        foreach ($p in $profiles) {
            try {
                $tm = [Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager]::CreateFromConnectionProfile($p)
                if ($tm) { return $tm }
            } catch {}
        }
    } catch {}
    return $null
}

function Get-HotspotIPv4() {
    try {
        $wfdGuids = @()
        Get-ChildItem 'HKLM:\SYSTEM\CurrentControlSet\Control\Class\{4d36e972-e325-11ce-bfc1-08002be10318}' -ErrorAction SilentlyContinue | ForEach-Object {
            try {
                $p = Get-ItemProperty $_.PSPath -Name 'MatchingDeviceId','NetCfgInstanceId' -ErrorAction SilentlyContinue
                if ($p -and $p.NetCfgInstanceId -and ($p.MatchingDeviceId -match 'vwifimp_wfd')) {
                    $wfdGuids += [string]$p.NetCfgInstanceId
                }
            } catch {}
        }
        $nics = [System.Net.NetworkInformation.NetworkInterface]::GetAllNetworkInterfaces()
        foreach ($n in $nics) {
            $isWfd = ($wfdGuids -contains $n.Id) -or ($n.Name -match 'Local Area Connection\*')
            foreach ($u in $n.GetIPProperties().UnicastAddresses) {
                if ($u.Address.AddressFamily -eq [System.Net.Sockets.AddressFamily]::InterNetwork) {
                    $ipStr = $u.Address.ToString()
                    if ($ipStr -like '192.168.137.*') { return $ipStr }
                    if ($isWfd -and $ipStr -notlike '169.254.*' -and $ipStr -ne '127.0.0.1') { return $ipStr }
                }
            }
        }
    } catch {}
    return $null
}

function Test-LoopbackActiveFast() {
    $nic = Get-LoopbackNicFast
    if ($nic) { return [bool]$nic.IsUp }
    return $false
}

if ($Mode -eq 'Status') {
    $radio = Get-WifiRadio
    $radioState = if ($radio) { $radio.State.ToString() } else { 'Unknown' }
    $tm = Get-AnyTetheringManager
    $isOn = $false
    $curSsid = ''
    $curPass = ''
    $curBand = ''
    if ($tm) {
        $isOn = ($tm.TetheringOperationalState -eq 'On')
        try {
            $cfg = $tm.GetCurrentAccessPointConfiguration()
            if ($cfg) {
                $curSsid = $cfg.Ssid
                $curPass = $cfg.Passphrase
                $curBand = $cfg.Band.ToString()
            }
        } catch {}
    }
    $loopActive = Test-LoopbackActiveFast
    $hsIp = Get-HotspotIPv4
    if (-not $hsIp) { $hsIp = '192.168.137.1' }

    if ($isOn) {
        Write-Host "HOTSPOT_STATUS: ACTIVE"
    } else {
        Write-Host "HOTSPOT_STATUS: INACTIVE"
    }
    Write-Host "WIFI_RADIO: $radioState"
    Write-Host "HOTSPOT_IP: $hsIp"
    Write-Host "HOTSPOT_BAND: $curBand"
    Write-Host "HOTSPOT_SSID: $curSsid"
    Write-Host "HOTSPOT_PASS: $curPass"
    Write-Host "LOOPBACK_ACTIVE: $loopActive"
    exit 0
}

$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Host '[ERROR] Administrator privileges are required to control Windows Mobile Hotspot.' -ForegroundColor Red
    Write-Host 'FINAL_STATE: INACTIVE'
    exit 1
}

$icssvcSettingsKey = 'HKLM:\SYSTEM\CurrentControlSet\Services\icssvc\Settings'
$ncsiInternetKey = 'HKLM:\SYSTEM\CurrentControlSet\Services\NlaSvc\Parameters\Internet'
$ncsiFwDnsName = 'WirelessSerialBridge Offline NCSI DNS'
$ncsiFwHttpName = 'WirelessSerialBridge Offline NCSI HTTP'

function Get-OfflineNcsiFirewallRuleState() {
    $hasDns = $false
    $hasHttp = $false
    try {
        $fwPath = 'HKLM:\SYSTEM\CurrentControlSet\Services\SharedAccess\Parameters\FirewallPolicy\FirewallRules'
        $p = Get-ItemProperty -Path $fwPath -ErrorAction SilentlyContinue
        if ($p) {
            foreach ($prop in $p.PSObject.Properties) {
                if ($prop.Value -is [string]) {
                    if ($prop.Value.IndexOf($ncsiFwDnsName, [System.StringComparison]::OrdinalIgnoreCase) -ge 0) { $hasDns = $true }
                    if ($prop.Value.IndexOf($ncsiFwHttpName, [System.StringComparison]::OrdinalIgnoreCase) -ge 0) { $hasHttp = $true }
                    if ($hasDns -and $hasHttp) { break }
                }
            }
        }
    } catch {
        return @{ Any = $true; Both = $false }
    }
    return @{ Any = ($hasDns -or $hasHttp); Both = ($hasDns -and $hasHttp) }
}

function Ensure-OfflineNcsiFirewallRules([string]$bindIp = '10.254.254.1') {
    try {
        $st = Get-OfflineNcsiFirewallRuleState
        if ($st.Both) { return }
        if ($st.Any) {
            netsh advfirewall firewall delete rule name="$ncsiFwDnsName" 2>&1 | Out-Null
            netsh advfirewall firewall delete rule name="$ncsiFwHttpName" 2>&1 | Out-Null
        }
        netsh advfirewall firewall add rule name="$ncsiFwDnsName" dir=in action=allow protocol=UDP localport=53 localip=$bindIp remoteip=$bindIp profile=any | Out-Null
        netsh advfirewall firewall add rule name="$ncsiFwHttpName" dir=in action=allow protocol=TCP localport=80 localip=$bindIp remoteip=$bindIp profile=any | Out-Null
    } catch {}
}

function Remove-OfflineNcsiFirewallRules() {
    try {
        $st = Get-OfflineNcsiFirewallRuleState
        if (-not $st.Any) { return }
        netsh advfirewall firewall delete rule name="$ncsiFwDnsName" 2>&1 | Out-Null
        netsh advfirewall firewall delete rule name="$ncsiFwHttpName" 2>&1 | Out-Null
    } catch {}
}

function Restore-NcsiActiveProbing($stateObj) {
    if ($stateObj -and ($null -ne $stateObj.OrigNcsiProbingExists)) {
        if ($stateObj.OrigNcsiProbingExists) {
            Set-ItemProperty -Path $ncsiInternetKey -Name 'EnableActiveProbing' -Value ([int]$stateObj.OrigNcsiProbingValue) -Type DWord -ErrorAction SilentlyContinue
        } else {
            Remove-ItemProperty -Path $ncsiInternetKey -Name 'EnableActiveProbing' -ErrorAction SilentlyContinue
        }
    }
}

function Save-HotspotState($dataObj) {
    $dataObj | ConvertTo-Json -Depth 5 | Set-Content -Path $StateFile -Encoding UTF8
}

function Load-HotspotState() {
    if (Test-Path $StateFile) {
        try { return (Get-Content $StateFile -Raw | ConvertFrom-Json) } catch {}
    }
    return $null
}

$script:NcsiServer = $null

function Start-OfflineNcsiResponder([string]$bindIp = '10.254.254.1') {
    if ($ExternalNcsi) { return }
    Stop-OfflineNcsiResponder
    try {
        if (Ensure-BridgeWinNetHelper) {
            $script:NcsiServer = New-Object WirelessBridgeNet.OfflineNcsiResponderV2($bindIp)
            $script:NcsiServer.Start()
        }
    } catch {}
}

function Stop-OfflineNcsiResponder() {
    if ($script:NcsiServer) {
        try { $script:NcsiServer.Dispose() } catch {}
        $script:NcsiServer = $null
    }
}

function Restore-PeerlessTimeout($stateObj) {
    if ($stateObj -and ($null -ne $stateObj.OrigPeerlessExists)) {
        if ($stateObj.OrigPeerlessExists) {
            Set-ItemProperty -Path $icssvcSettingsKey -Name 'PeerlessTimeoutEnabled' -Value ([int]$stateObj.OrigPeerlessValue) -Type DWord -ErrorAction SilentlyContinue
        } else {
            Remove-ItemProperty -Path $icssvcSettingsKey -Name 'PeerlessTimeoutEnabled' -ErrorAction SilentlyContinue
        }
    } else {
        Remove-ItemProperty -Path $icssvcSettingsKey -Name 'PeerlessTimeoutEnabled' -ErrorAction SilentlyContinue
    }
}

function Fail-HotspotEnable($stateObj, [string]$errorMsg, [bool]$disableLoopback = $false) {
    Write-Host "[ERROR] $errorMsg" -ForegroundColor Red
    Stop-OfflineNcsiResponder
    Remove-OfflineNcsiFirewallRules
    Restore-NcsiActiveProbing $stateObj
    Restore-PeerlessTimeout $stateObj
    if ($disableLoopback) {
        Disable-LoopbackDevices $true $stateObj.LoopbackInstanceId
    }
    $stateObj.Active = $false
    $stateObj.LoopbackTouched = $false
    $stateObj.LastError = $errorMsg
    Save-HotspotState $stateObj
    Write-Host "FINAL_STATE: INACTIVE"
    exit 1
}

function Ensure-MsLoopbackInstalled() {
    $infPath = Join-Path $env:SystemRoot 'Inf\netloop.inf'
    if (-not (Test-Path $infPath)) {
        throw "Windows netloop.inf not found at '$infPath'."
    }
    if (-not (Ensure-BridgeWinNetHelper)) {
        throw "Could not load scripts\bridge_win_net.cs helper to install *MSLOOP."
    }
    [WirelessBridgeNet.DeviceControl]::InstallLoopback($infPath)
}

function Disable-LoopbackDevices([bool]$forceScan = $true, [string]$cachedInstanceId = '') {
    if (-not $forceScan -and -not (Test-LoopbackActiveFast)) {
        return
    }
    if ($cachedInstanceId -and (Set-PnpDeviceStateFast $cachedInstanceId $false)) {
        Start-Sleep -Milliseconds 120
        if (-not (Test-LoopbackActiveFast)) { return }
    }
    $devs = Get-LoopbackPnpDevices
    foreach ($d in $devs) {
        if ($d.Status -eq 'OK' -or $d.IsOk) {
            Set-PnpDeviceStateFast $d.InstanceId $false | Out-Null
        }
    }
}

function Get-PrimaryWifiIface() {
    try {
        $nics = [System.Net.NetworkInformation.NetworkInterface]::GetAllNetworkInterfaces() | Where-Object {
            ($_.NetworkInterfaceType -eq [System.Net.NetworkInformation.NetworkInterfaceType]::Wireless80211 -or
             $_.Description -match 'Wi-Fi|Wireless|802\.11|WLAN|Centrino|Killer') -and
            ($_.Description -notmatch 'Virtual|Direct|VPN|VMware|VirtualBox|Hyper-V|Bluetooth|Loopback')
        } | Sort-Object -Property @{Expression = { if ($_.OperationalStatus -eq [System.Net.NetworkInformation.OperationalStatus]::Up) { 0 } else { 1 } }}
        $first = $nics | Select-Object -First 1
        if ($first -and $first.Name) { return $first.Name }
    } catch {}
    $ifLine = (netsh wlan show interfaces) | Where-Object { $_ -match '^\s+(Name|Interface name)\s*:' } | Select-Object -First 1
    if ($ifLine) { return ($ifLine -split ':', 2)[1].Trim() }
    return $null
}

function Enable-WfdVirtualAdaptersFast() {
    if (Ensure-BridgeWinNetHelper) {
        try {
            $wfdDevs = [WirelessBridgeNet.DeviceControl]::FindNetDevices('vwifimp_wfd', 'Wi-Fi Direct Virtual Adapter', $true)
            $toggledAny = $false
            foreach ($d in $wfdDevs) {
                if (-not $d.IsOk) {
                    if ([WirelessBridgeNet.DeviceControl]::SetDeviceState($d.InstanceId, $true)) {
                        $toggledAny = $true
                    }
                }
            }
            if ($toggledAny) { Start-Sleep -Milliseconds 300 }
            return
        } catch {}
    }
    Get-PnpDevice -Class Net -PresentOnly -ErrorAction SilentlyContinue | Where-Object {
        (($_.HardwareID -join ',') -match 'vwifimp_wfd' -or $_.FriendlyName -match 'Wi-Fi Direct Virtual Adapter') -and $_.Status -ne 'OK'
    } | ForEach-Object {
        Enable-PnpDevice -InstanceId $_.InstanceId -Confirm:$false -ErrorAction SilentlyContinue | Out-Null
    }
}

function Ensure-HotspotWifiPrereqs() {
    $wifiIface = Get-PrimaryWifiIface
    if ($wifiIface) {
        netsh wlan set autoconfig enabled=yes interface="$wifiIface" | Out-Null
    }
    Enable-WfdVirtualAdaptersFast
}

function Disconnect-ClientWifiIfNeeded([string]$wifiIface, [bool]$forceDisconnect) {
    if (-not $wifiIface) { return }
    try {
        $isConnected = $false
        try {
            $nic = [System.Net.NetworkInformation.NetworkInterface]::GetAllNetworkInterfaces() | Where-Object { $_.Name -eq $wifiIface } | Select-Object -First 1
            if ($nic -and $nic.OperationalStatus -eq [System.Net.NetworkInformation.OperationalStatus]::Up) { $isConnected = $true }
        } catch {}

        $lines = (netsh wlan show interfaces)
        $is5Ghz = $false
        $isAssociating = $false
        $curSsid = ''
        foreach ($l in $lines) {
            if ($l -match '^\s+State\s*:\s*connected\b') { $isConnected = $true }
            elseif ($l -match '^\s+State\s*:\s*(associating|authenticating|discovering)\b') { $isAssociating = $true }
            elseif ($l -match '^\s+SSID\s*:\s*(.+)$' -and $l -notmatch 'BSSID') { $curSsid = $matches[1].Trim() }
            elseif ($l -match '802\.11a\b|802\.11ac\b|5\s*GHz') { $is5Ghz = $true }
            elseif ($l -match '^\s+[^:]+:\s*(\d+)\s*$' -and $l -match 'Channel|Kanal|Canal|Canale|Канал') {
                if ([int]$matches[1] -ge 36) { $is5Ghz = $true }
            }
        }
        if (($isConnected -or ($forceDisconnect -and ($isAssociating -or $curSsid))) -and ($forceDisconnect -or $is5Ghz)) {
            $reason = if ($forceDisconnect) { '1-click Hotspot switch' } else { '5 GHz client link would hijack 2.4 GHz Hotspot' }
            $ssidDisp = if ($curSsid) { $curSsid } else { 'client Wi-Fi' }
            Write-Host "[Hotspot] Disconnecting client Wi-Fi '$ssidDisp' ($reason)..." -ForegroundColor Cyan
            netsh wlan disconnect interface="$wifiIface" | Out-Null
            Start-Sleep -Milliseconds 250
        }
    } catch {}
}

function Set-WfdPnpCapabilitiesNoSleep() {
    try {
        Get-ChildItem 'HKLM:\SYSTEM\CurrentControlSet\Control\Class\{4d36e972-e325-11ce-bfc1-08002be10318}' -ErrorAction SilentlyContinue | ForEach-Object {
            try {
                $pObj = Get-ItemProperty $_.PSPath -Name 'MatchingDeviceId','DriverDesc','PnPCapabilities' -ErrorAction SilentlyContinue
                $isWfd = $pObj -and (($pObj.MatchingDeviceId -match 'vwifimp_wfd') -or ($pObj.DriverDesc -match 'Wi-Fi Direct Virtual Adapter'))
                if ($isWfd -and ($pObj.PnPCapabilities -ne 24)) {
                    Set-ItemProperty -Path $_.PSPath -Name 'PnPCapabilities' -Value 24 -Type DWord -ErrorAction SilentlyContinue
                }
            } catch {}
        }
    } catch {}
}

if ($Mode -eq 'Enable') {
    $null = Ensure-BridgeWinNetHelper
    $existingState = Load-HotspotState
    $wb = $null
    $wbActive = $false
    if (Test-Path $WifiBackupFile) {
        try {
            $wb = Get-Content $WifiBackupFile -Raw | ConvertFrom-Json
            if ($wb -and $wb.Active -eq $true) { $wbActive = $true }
        } catch {}
    }
    $icssvcCur = Get-ItemProperty $icssvcSettingsKey -ErrorAction SilentlyContinue
    $ncsiCur = Get-ItemProperty $ncsiInternetKey -ErrorAction SilentlyContinue
    $origPeerlessExists = if ($existingState -and $existingState.Active -and ($null -ne $existingState.OrigPeerlessExists)) {
        [bool]$existingState.OrigPeerlessExists
    } else {
        ($null -ne $icssvcCur -and $null -ne $icssvcCur.PeerlessTimeoutEnabled)
    }
    $origPeerlessVal = if ($existingState -and $existingState.Active -and ($null -ne $existingState.OrigPeerlessValue)) {
        [int]$existingState.OrigPeerlessValue
    } elseif ($origPeerlessExists) {
        [int]$icssvcCur.PeerlessTimeoutEnabled
    } else {
        1
    }
    # Order B safety: if Low-Latency Wi-Fi is already active, inherit its pre-tuning NCSI backup value
    # so offline *MSLOOP cleanup never snapshots Low-Latency's temporary 0 as the original Windows default.
    $origNcsiProbingExists = if ($existingState -and $existingState.Active -and ($null -ne $existingState.OrigNcsiProbingExists)) {
        [bool]$existingState.OrigNcsiProbingExists
    } elseif ($wbActive -and ($null -ne $wb.NcsiEnableActiveProbing)) {
        $true
    } else {
        ($null -ne $ncsiCur -and $null -ne $ncsiCur.EnableActiveProbing)
    }
    $origNcsiProbingVal = if ($existingState -and $existingState.Active -and ($null -ne $existingState.OrigNcsiProbingValue)) {
        [int]$existingState.OrigNcsiProbingValue
    } elseif ($wbActive -and ($null -ne $wb.NcsiEnableActiveProbing)) {
        [int]$wb.NcsiEnableActiveProbing
    } elseif ($origNcsiProbingExists) {
        [int]$ncsiCur.EnableActiveProbing
    } else {
        1
    }
    $cachedLoopId = if ($existingState -and $existingState.LoopbackInstanceId) { [string]$existingState.LoopbackInstanceId } else { '' }

    $stateObj = @{
        Active                = $true
        Timestamp             = (Get-Date).ToString('o')
        LoopbackTouched       = if ($existingState -and $existingState.Active) { [bool]$existingState.LoopbackTouched } else { $false }
        LoopbackInstanceId    = $cachedLoopId
        OrigPeerlessExists    = $origPeerlessExists
        OrigPeerlessValue     = $origPeerlessVal
        OrigNcsiProbingExists = $origNcsiProbingExists
        OrigNcsiProbingValue  = $origNcsiProbingVal
        Ssid                  = $Ssid
        HotspotIp             = '192.168.137.1'
        LastError             = ''
    }
    Save-HotspotState $stateObj

    $wifiIfacePrimary = Get-PrimaryWifiIface

    # Order B coexistence: ensure Wi-Fi Direct virtual adapters & WlanSvc autoconfig are enabled
    # BEFORE disconnecting client Wi-Fi so enabling autoconfig never races to auto-rejoin a
    # pinned SoftAP profile (e.g. ESP-01S_Bridge during a delayed RESTART 8 switch).
    $prereqsRan = $false
    $wfdNeedsProtectedMark = $false
    if ($wbActive) {
        $wfdVal = if ($wb.OptionResults -and $wb.OptionResults.PSObject.Properties['wifi_direct']) { [string]$wb.OptionResults.wifi_direct } else { '' }
        if ($DisconnectClientWifi -and $wb.ConnectedProfile) {
            # Temporarily stop Windows from auto-rejoining the pinned SoftAP profile while Hotspot starts;
            # wifi_tuning_mode.ps1 -Disable restores OriginalConnectionMode cleanly from backup.
            netsh wlan set profileparameter name="$($wb.ConnectedProfile)" connectionmode=manual 2>&1 | Out-Null
        }
        # Windows requires autoconfig=yes in order to START Mobile Hotspot; temporarily unlock now,
        # then re-lock autoconfig=no right after StartTetheringAsync succeeds to stop 60s scans.
        if ($wifiIfacePrimary) {
            netsh wlan set autoconfig enabled=yes interface="$wifiIfacePrimary" | Out-Null
        }
        if ($wfdVal -ne 'Protected (Hotspot)' -and $wfdVal -ne 'Skipped (OFF)' -and $wfdVal -ne 'Not supported') {
            Enable-WfdVirtualAdaptersFast
            $prereqsRan = $true
        }
        if ($wb.OptionResults -and $wfdVal -ne 'Protected (Hotspot)') {
            $wfdNeedsProtectedMark = $true
        }
    }

    # Prevent 5 GHz client Wi-Fi hijack (or stale client link on 1-click Hotspot switch)
    Disconnect-ClientWifiIfNeeded $wifiIfacePrimary ([bool]$DisconnectClientWifi)

    # 1. Wait briefly for Wi-Fi radio registration (in case adapter just restarted) and turn ON if OFF
    $wifiRadio = Get-WifiRadio
    if (-not $wifiRadio) {
        for ($rw = 0; $rw -lt 24; $rw++) {
            Start-Sleep -Milliseconds 200
            $wifiRadio = Get-WifiRadio
            if ($wifiRadio) { break }
        }
    }
    if (-not $wifiRadio) {
        Fail-HotspotEnable $stateObj "No Windows Wi-Fi radio found on this device." $false
    }
    if ($wifiRadio.State -ne 'On') {
        Write-Host "[Hotspot] Wi-Fi radio is OFF; switching radio ON..." -ForegroundColor Yellow
        $rStatus = Await-WinRTOp ($wifiRadio.SetStateAsync([Windows.Devices.Radios.RadioState]::On)) ([Windows.Devices.Radios.RadioAccessStatus])
        Start-Sleep -Milliseconds 1200
        $wifiRadio = Get-WifiRadio
        if (-not $wifiRadio -or $wifiRadio.State -ne 'On') {
            Fail-HotspotEnable $stateObj "Could not switch Wi-Fi radio ON (Status=$rStatus). Check Airplane Mode or hardware Wi-Fi switch." $false
        }
    }

    # 2. Disable Windows 5-minute idle Mobile Hotspot shutoff timer
    if (-not (Test-Path $icssvcSettingsKey)) {
        New-Item -Path $icssvcSettingsKey -Force -ErrorAction SilentlyContinue | Out-Null
    }
    if (-not $icssvcCur -or $icssvcCur.PeerlessTimeoutEnabled -ne 0) {
        Set-ItemProperty -Path $icssvcSettingsKey -Name 'PeerlessTimeoutEnabled' -Value 0 -Type DWord -ErrorAction SilentlyContinue
    }

    # 3. Resolve an active WinRT ConnectionProfile with InternetAccess (online profile, or offline *MSLOOP + local NCSI)
    $targetProf = $null
    try {
        $inetProf = [Windows.Networking.Connectivity.NetworkInformation]::GetInternetConnectionProfile()
        if ($inetProf -and $inetProf.GetNetworkConnectivityLevel() -eq 'InternetAccess') {
            $targetProf = $inetProf
        }
    } catch {}

    if (-not $targetProf) {
        Write-Host "[Hotspot] No Internet-connected profile detected; preparing offline Microsoft KM-TEST Loopback + local NCSI..." -ForegroundColor Cyan
        $stateObj.LoopbackTouched = $true
        Save-HotspotState $stateObj

        # Fast path: try cached InstanceId first (< 150 ms, zero full PnP scan!)
        $loopNic = Get-LoopbackNicFast
        if (-not $loopNic -or -not $loopNic.IsUp) {
            $enabledViaCache = $false
            if ($cachedLoopId) {
                $enabledViaCache = Set-PnpDeviceStateFast $cachedLoopId $true
            }
            if (-not $enabledViaCache) {
                $loopDevs = Get-LoopbackPnpDevices
                if ($loopDevs.Count -eq 0) {
                    Write-Host "[Hotspot] Installing built-in Windows Loopback adapter (*MSLOOP from netloop.inf)..." -ForegroundColor Cyan
                    try {
                        Ensure-MsLoopbackInstalled
                    } catch {
                        Fail-HotspotEnable $stateObj "Failed to create offline Loopback adapter: $($_.Exception.Message)" $false
                    }
                    for ($w = 0; $w -lt 12; $w++) {
                        Start-Sleep -Milliseconds 300
                        $loopDevs = Get-LoopbackPnpDevices
                        if ($loopDevs.Count -gt 0) { break }
                    }
                }
                $loopDev = $loopDevs | Select-Object -First 1
                if (-not $loopDev) {
                    Fail-HotspotEnable $stateObj "Loopback device (*MSLOOP) could not be found after installation." $false
                }
                $stateObj.LoopbackInstanceId = [string]$loopDev.InstanceId
                $cachedLoopId = [string]$loopDev.InstanceId
                if ($loopDev.Status -ne 'OK' -and -not $loopDev.IsOk) {
                    Set-PnpDeviceStateFast $loopDev.InstanceId $true | Out-Null
                }
            }

            # Poll fast .NET NetworkInterface until *MSLOOP is Up (~200-500 ms)
            for ($w = 0; $w -lt 25; $w++) {
                $loopNic = Get-LoopbackNicFast
                if ($loopNic -and $loopNic.IsUp -and $loopNic.IfIndex -gt 0) { break }
                Start-Sleep -Milliseconds 120
            }
            if (-not $loopNic -and $cachedLoopId) {
                # Cached InstanceId may be stale; re-discover and enable
                $loopDevs = Get-LoopbackPnpDevices
                $loopDev = $loopDevs | Select-Object -First 1
                if ($loopDev) {
                    $stateObj.LoopbackInstanceId = [string]$loopDev.InstanceId
                    Set-PnpDeviceStateFast $loopDev.InstanceId $true | Out-Null
                    for ($w = 0; $w -lt 20; $w++) {
                        $loopNic = Get-LoopbackNicFast
                        if ($loopNic -and $loopNic.IsUp -and $loopNic.IfIndex -gt 0) { break }
                        Start-Sleep -Milliseconds 150
                    }
                }
            }
        } elseif (-not $cachedLoopId) {
            $loopDevs = Get-LoopbackPnpDevices
            $loopDev = $loopDevs | Select-Object -First 1
            if ($loopDev) { $stateObj.LoopbackInstanceId = [string]$loopDev.InstanceId }
        }

        if ($loopNic -and $loopNic.IfIndex -gt 0) {
            $ifIdx = $loopNic.IfIndex
            $loopName = $loopNic.Name
            $loopGuid = $loopNic.InterfaceGuid

            # 1. Ensure Windows NCSI active probing is enabled while we probe offline *MSLOOP
            if (-not $ncsiCur -or $ncsiCur.EnableActiveProbing -ne 1) {
                Set-ItemProperty -Path $ncsiInternetKey -Name 'EnableActiveProbing' -Value 1 -Type DWord -ErrorAction SilentlyContinue
            }

            # 2. Remove any stale default route first so NlaSvc does not probe before responder binds :53/:80
            route delete 0.0.0.0 mask 0.0.0.0 10.254.254.2 2>&1 | Out-Null

            # 3. Configure static 10.254.254.1/30, DNS & IPv6-off ONLY if missing (self-heals after reboot/reset)
            if (-not $loopNic.HasStaticIp) {
                netsh interface ipv4 set address name="$ifIdx" static 10.254.254.1 255.255.255.252 2>&1 | Out-Null
                netsh interface ipv4 set interface "$ifIdx" metric=9999 2>&1 | Out-Null
            }
            if (-not $loopNic.HasStaticDns) {
                netsh interface ipv4 set dnsservers name="$ifIdx" static 10.254.254.1 primary validate=no 2>&1 | Out-Null
            }
            $ipv6Disabled = $false
            if ($loopGuid -and (Ensure-BridgeWinNetHelper)) {
                try {
                    $bMap = [WirelessBridgeNet.Bindings]::GetBindings($loopGuid, @('ms_tcpip6'))
                    if ($bMap.ContainsKey('ms_tcpip6')) {
                        if ($bMap['ms_tcpip6']) {
                            [WirelessBridgeNet.Bindings]::SetBindings($loopGuid, @('ms_tcpip6'), @($false)) | Out-Null
                        }
                        $ipv6Disabled = $true
                    }
                } catch {}
            }
            if (-not $ipv6Disabled -and $loopName) {
                Disable-NetAdapterBinding -Name $loopName -ComponentID 'ms_tcpip6' -ErrorAction SilentlyContinue | Out-Null
            }

            # 4. Ensure strictly local 10.254.254.1 <-> 10.254.254.1 UDP:53 & TCP:80 firewall rules exist
            Ensure-OfflineNcsiFirewallRules '10.254.254.1'

            # 5. Bind precompiled OfflineNcsiResponderV2 (< 5 ms!) BEFORE adding 0.0.0.0/0 route
            Start-OfflineNcsiResponder '10.254.254.1'
            if ($script:NcsiServer) {
                Write-Host "[Hotspot] Local NCSI responder bound: DNS:53=$($script:NcsiServer.DnsBound) HTTP:80=$($script:NcsiServer.HttpBound) $($script:NcsiServer.LastBindError)" -ForegroundColor Cyan
            }

            # 6. Set permanent ARP + active 0.0.0.0/0 fallback gateway route to trigger fresh NCSI probe
            netsh interface ipv4 set neighbors "$ifIdx" "10.254.254.2" "02-00-5e-00-00-02" store=active 2>&1 | Out-Null
            route add 0.0.0.0 mask 0.0.0.0 10.254.254.2 metric 9999 if $ifIdx 2>&1 | Out-Null
            ipconfig /flushdns 2>&1 | Out-Null

            $targetGuid = [Guid]$loopGuid
            for ($attempt = 0; $attempt -lt 65; $attempt++) {
                $profs = [Windows.Networking.Connectivity.NetworkInformation]::GetConnectionProfiles()
                $cand = $profs | Where-Object {
                    $_.NetworkAdapter -and ([Guid]$_.NetworkAdapter.NetworkAdapterId -eq $targetGuid)
                } | Select-Object -First 1
                if ($cand) {
                    $targetProf = $cand
                    if ($cand.GetNetworkConnectivityLevel() -eq 'InternetAccess') {
                        Write-Host "[Hotspot] Offline Loopback profile reached InternetAccess via local NCSI." -ForegroundColor Green
                        break
                    }
                }
                if ($attempt -eq 15 -or $attempt -eq 35) {
                    ipconfig /flushdns 2>&1 | Out-Null
                    route delete 0.0.0.0 mask 0.0.0.0 10.254.254.2 2>&1 | Out-Null
                    Start-Sleep -Milliseconds 120
                    route add 0.0.0.0 mask 0.0.0.0 10.254.254.2 metric 9999 if $ifIdx 2>&1 | Out-Null
                }
                Start-Sleep -Milliseconds 100
            }
            if ($script:NcsiServer -and $targetProf -and ($targetProf.GetNetworkConnectivityLevel() -ne 'InternetAccess')) {
                Write-Host "[Hotspot] NCSI probe status: Level=$($targetProf.GetNetworkConnectivityLevel()) DNSBound=$($script:NcsiServer.DnsBound) HTTPBound=$($script:NcsiServer.HttpBound) DNSHits=$($script:NcsiServer.DnsHits) HTTPHits=$($script:NcsiServer.HttpHits) $($script:NcsiServer.LastBindError)" -ForegroundColor Yellow
            }
        }
    }

    if (-not $targetProf) {
        Fail-HotspotEnable $stateObj "Could not obtain a WinRT ConnectionProfile for Mobile Hotspot." ([bool]$stateObj.LoopbackTouched)
    }

    # 4. Configure SSID, Password & Force 2.4 GHz band, then start Mobile Hotspot
    $tm = $null
    try {
        $tm = [Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager]::CreateFromConnectionProfile($targetProf)
        if (-not $tm) {
            Fail-HotspotEnable $stateObj "NetworkOperatorTetheringManager unavailable on this system." ([bool]$stateObj.LoopbackTouched)
        }
        try {
            $tm.DisableNoConnectionsTimeout()
        } catch {}

        $apCfg = $tm.GetCurrentAccessPointConfiguration()
        $needReconfig = $false
        if ($Ssid -and $Ssid.Trim()) {
            $cleanSsid = $Ssid.Trim()
            if ($apCfg.Ssid -ne $cleanSsid) {
                $apCfg.Ssid = $cleanSsid
                $needReconfig = $true
            }
        }
        if ($Password -and $Password.Length -ge 8) {
            if ($apCfg.Passphrase -ne $Password) {
                $apCfg.Passphrase = $Password
                $needReconfig = $true
            }
        }
        try {
            if ($apCfg.Band -ne [Windows.Networking.NetworkOperators.TetheringWiFiBand]::TwoPointFourGigahertz) {
                $apCfg.Band = [Windows.Networking.NetworkOperators.TetheringWiFiBand]::TwoPointFourGigahertz
                $needReconfig = $true
            }
        } catch {}

        if ($needReconfig) {
            if ($tm.TetheringOperationalState -eq 'On') {
                $null = Await-WinRTOp ($tm.StopTetheringAsync()) ([Windows.Networking.NetworkOperators.NetworkOperatorTetheringOperationResult])
                for ($swOff = 0; $swOff -lt 20; $swOff++) {
                    if ($tm.TetheringOperationalState -eq 'Off') { break }
                    Start-Sleep -Milliseconds 100
                }
            }
            try {
                Await-WinRTAction ($tm.ConfigureAccessPointAsync($apCfg))
            } catch {
                # Fallback in case driver rejects explicit Band change on single-band adapters
                $apCfg2 = $tm.GetCurrentAccessPointConfiguration()
                if ($Ssid -and $Ssid.Trim()) { $apCfg2.Ssid = $Ssid.Trim() }
                if ($Password -and $Password.Length -ge 8) { $apCfg2.Passphrase = $Password }
                Await-WinRTAction ($tm.ConfigureAccessPointAsync($apCfg2))
            }
        }

        if ($tm.TetheringOperationalState -ne 'On') {
            $opRes = $null
            for ($startTry = 0; $startTry -lt 4; $startTry++) {
                $opRes = Await-WinRTOp ($tm.StartTetheringAsync()) ([Windows.Networking.NetworkOperators.NetworkOperatorTetheringOperationResult]) 12000
                if ($opRes -and ($opRes.Status -eq 'Success' -or $tm.TetheringOperationalState -eq 'On')) {
                    break
                }
                if ($startTry -ge 3) { break }
                if (-not $prereqsRan) {
                    Ensure-HotspotWifiPrereqs
                    $prereqsRan = $true
                }
                if ($DisconnectClientWifi -and $wifiIfacePrimary) {
                    Disconnect-ClientWifiIfNeeded $wifiIfacePrimary $true
                }
                $settleMs = if ($opRes -and $opRes.Status -eq 'WiFiDeviceOff') { 1800 } else { 800 }
                if ($opRes -and $opRes.Status -eq 'WiFiDeviceOff') {
                    for ($rw = 0; $rw -lt 15; $rw++) {
                        $rNow = Get-WifiRadio
                        if ($rNow -and $rNow.State -eq 'On') { break }
                        Start-Sleep -Milliseconds 200
                    }
                }
                Start-Sleep -Milliseconds $settleMs
                try {
                    $tmFresh = [Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager]::CreateFromConnectionProfile($targetProf)
                    if ($tmFresh) { $tm = $tmFresh }
                } catch {}
            }
            if (-not $opRes -or ($opRes.Status -ne 'Success' -and $tm.TetheringOperationalState -ne 'On')) {
                $errDetail = if ($opRes) { "$($opRes.Status) $($opRes.AdditionalErrorMessage)".Trim() } else { "Timed out waiting for Mobile Hotspot to start" }
                if ($script:NcsiServer) {
                    $errDetail = "$errDetail (NCSI DNS=$($script:NcsiServer.DnsBound)/$($script:NcsiServer.DnsHits) HTTP=$($script:NcsiServer.HttpBound)/$($script:NcsiServer.HttpHits) $($script:NcsiServer.LastBindError))".Trim()
                }
                Fail-HotspotEnable $stateObj "Failed to start Mobile Hotspot: $errDetail" ([bool]$stateObj.LoopbackTouched)
            }
        }
    } catch {
        Fail-HotspotEnable $stateObj "Mobile Hotspot setup failed: $($_.Exception.Message)" ([bool]$stateObj.LoopbackTouched)
    }

    Stop-OfflineNcsiResponder

    $finalCfg = $tm.GetCurrentAccessPointConfiguration()
    $hsIp = '192.168.137.1'
    for ($i = 0; $i -lt 18; $i++) {
        $ipCand = Get-HotspotIPv4
        if ($ipCand) { $hsIp = $ipCand; break }
        Start-Sleep -Milliseconds 100
    }

    $stateObj.Active = $true
    $stateObj.Ssid = if ($finalCfg) { $finalCfg.Ssid } else { $Ssid }
    $stateObj.HotspotIp = $hsIp
    $stateObj.LastError = ''
    Save-HotspotState $stateObj

    # Order B / single-pass post-Hotspot lock: if Low-Latency Wi-Fi Mode is active, lock autoconfig=no now
    # that Hotspot is running (stops 60s WlanSvc scans) and disable WFD virtual adapter sleep.
    if ($wbActive) {
        $wbPost = $wb
        try {
            if (Test-Path $WifiBackupFile) { $wbPost = Get-Content $WifiBackupFile -Raw | ConvertFrom-Json }
        } catch {}
        $wbDirty = $false
        if ($wfdNeedsProtectedMark -and $wbPost -and $wbPost.OptionResults) {
            $wbPost.OptionResults | Add-Member -NotePropertyName 'wifi_direct' -NotePropertyValue 'Protected (Hotspot)' -Force
            $wbDirty = $true
        }
        $disabledOpts = @()
        if ($wbPost -and $wbPost.DisabledOptions) { $disabledOpts = @($wbPost.DisabledOptions) }
        if ($DisconnectClientWifi -and $wifiIfacePrimary) {
            # If WlanSvc sneaked an auto-connect to a home router during StartTetheringAsync,
            # drop it cleanly before locking autoconfig=no so the radio stays dedicated to Hotspot.
            Disconnect-ClientWifiIfNeeded $wifiIfacePrimary $true
        }
        if ($disabledOpts -notcontains 'wlan_autoconfig_lock') {
            $wifiIfacePost = if ($wifiIfacePrimary) { $wifiIfacePrimary } else { Get-PrimaryWifiIface }
            if ($wifiIfacePost) {
                netsh wlan set autoconfig enabled=no interface="$wifiIfacePost" | Out-Null
            }
            if ($wbPost -and $wbPost.OptionResults) {
                $wbPost.OptionResults | Add-Member -NotePropertyName 'wlan_autoconfig_lock' -NotePropertyValue 'Applied' -Force
                $wbDirty = $true
            }
        }
        if ($wbDirty) {
            try { $wbPost | ConvertTo-Json -Depth 6 | Set-Content -Path $WifiBackupFile -Encoding UTF8 } catch {}
        }
        if ($disabledOpts -notcontains 'power_plan_aspm') {
            Set-WfdPnpCapabilitiesNoSleep
        }
    }

    Write-Host "HOTSPOT_IP: $hsIp"
    Write-Host "HOTSPOT_SSID: $($stateObj.Ssid)"
    Write-Host "FINAL_STATE: ACTIVE" -ForegroundColor Green
    exit 0
}
else {
    # Disable Mode: stop Mobile Hotspot, disable *MSLOOP adapter, remove NCSI firewall rules, restore settings
    $null = Ensure-BridgeWinNetHelper
    $prevState = Load-HotspotState
    # Never leave a disconnected Wi-Fi STA interface stuck with autoconfig=no after Hotspot shuts down
    try {
        $wifiIfaceDis = Get-PrimaryWifiIface
        if ($wifiIfaceDis) {
            $wbDis = $null
            if (Test-Path $WifiBackupFile) {
                try { $wbDis = Get-Content $WifiBackupFile -Raw | ConvertFrom-Json } catch {}
            }
            $staConnected = $false
            try {
                $nicDis = [System.Net.NetworkInformation.NetworkInterface]::GetAllNetworkInterfaces() | Where-Object { $_.Name -eq $wifiIfaceDis } | Select-Object -First 1
                if ($nicDis -and $nicDis.OperationalStatus -eq [System.Net.NetworkInformation.OperationalStatus]::Up) { $staConnected = $true }
            } catch {}
            if (-not $staConnected) {
                $staConnected = ((netsh wlan show interfaces) -join "`n") -match 'State\s*:\s*connected'
            }
            if (-not ($wbDis -and $wbDis.Active -eq $true) -or -not $staConnected) {
                netsh wlan set autoconfig enabled=yes interface="$wifiIfaceDis" | Out-Null
            }
        }
    } catch {}
    $tm = Get-AnyTetheringManager
    if ($tm -and $tm.TetheringOperationalState -eq 'InTransition') {
        for ($tw = 0; $tw -lt 14; $tw++) {
            Start-Sleep -Milliseconds 150
            if ($tm.TetheringOperationalState -ne 'InTransition') { break }
        }
    }
    if ($tm -and $tm.TetheringOperationalState -ne 'Off') {
        try {
            $null = Await-WinRTOp ($tm.StopTetheringAsync()) ([Windows.Networking.NetworkOperators.NetworkOperatorTetheringOperationResult]) 15000
        } catch {}
    }

    $forceLoopScan = [bool]($prevState -and $prevState.LoopbackTouched -eq $true)
    $cachedLoopId = if ($prevState -and $prevState.LoopbackInstanceId) { [string]$prevState.LoopbackInstanceId } else { '' }
    Disable-LoopbackDevices $forceLoopScan $cachedLoopId
    Remove-OfflineNcsiFirewallRules
    if ($forceLoopScan) {
        Restore-NcsiActiveProbing $prevState
    }
    Restore-PeerlessTimeout $prevState

    if ($prevState) {
        $prevState.Active = $false
        $prevState.LoopbackTouched = $false
        Save-HotspotState $prevState
    } else {
        Save-HotspotState @{ Active = $false; LoopbackTouched = $false; LoopbackInstanceId = $cachedLoopId }
    }

    Write-Host "FINAL_STATE: INACTIVE" -ForegroundColor Cyan
    exit 0
}
