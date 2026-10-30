<#
.SYNOPSIS
    Generic Multi-Vendor Low-Latency Wi-Fi Lockdown ("Tuning Mode") for Wireless Serial Bridge v5.
    Works across Windows 10/11 laptops (Intel, Realtek, Qualcomm/Atheros, MediaTek, Broadcom).

    Fixes & Safeguards:
      1. Captures the exact currently connected SSID & WLAN Profile BEFORE making any changes.
         Elevates that profile to Priority #1 (auto-connect) before adapter restart, actively
         disconnects if Windows attempts to roam to a different network (e.g., home router),
         and refuses to lock autoconfig=no unless reconnection to the exact target SSID is verified.
      2. Stores the state and hardware backup snapshot in %LOCALAPPDATA%\WirelessSerialBridgeV5\wifi_tuning_backup.json
         so the standalone .exe, Python script, and crash-recovery on next launch all share one safe file.
      3. Uses authoritative state detection (autoconfig lock + backup Active flag) so the GUI button
         never reverses roles.

.USAGE (Run PowerShell as Administrator)
    .\wifi_tuning_mode.ps1 -Enable
    .\wifi_tuning_mode.ps1 -Disable
    .\wifi_tuning_mode.ps1 -Status
#>
param(
    [ValidateSet('Apply', 'Revert', 'Enable', 'Disable', 'Status', '')][string]$Mode = '',
    [switch]$Enable,
    [switch]$Disable,
    [switch]$Status,
    [string]$Ssid = '',
    [string]$BackupFile = ''
)

$ErrorActionPreference = 'Continue'

if ($Enable) { $Mode = 'Apply' }
elseif ($Disable) { $Mode = 'Revert' }
elseif ($Status) { $Mode = 'Status' }
elseif ($Mode -eq 'Enable') { $Mode = 'Apply' }
elseif ($Mode -eq 'Disable') { $Mode = 'Revert' }
elseif (-not $Mode) {
    Write-Host "Usage:" -ForegroundColor Cyan
    Write-Host "  .\wifi_tuning_mode.ps1 -Enable     # Lock current Wi-Fi network for <50ms tuning latency" -ForegroundColor Green
    Write-Host "  .\wifi_tuning_mode.ps1 -Disable    # Restore laptop's original Wi-Fi settings" -ForegroundColor Yellow
    Write-Host "  .\wifi_tuning_mode.ps1 -Status     # Print current Tuning Mode state (ACTIVE / INACTIVE)" -ForegroundColor Cyan
    exit 1
}

# Default backup file in %LOCALAPPDATA%\WirelessSerialBridgeV5\wifi_tuning_backup.json
if (-not $BackupFile) {
    $appDataRoot = if ($env:LOCALAPPDATA) { $env:LOCALAPPDATA } elseif ($env:APPDATA) { $env:APPDATA } else { $PSScriptRoot }
    $appDataDir = Join-Path $appDataRoot 'WirelessSerialBridgeV5'
    if (-not (Test-Path $appDataDir)) {
        New-Item -ItemType Directory -Path $appDataDir -Force -ErrorAction SilentlyContinue | Out-Null
    }
    $BackupFile = Join-Path $appDataDir 'wifi_tuning_backup.json'
} else {
    $parentDir = Split-Path $BackupFile -Parent
    if ($parentDir -and -not (Test-Path $parentDir)) {
        New-Item -ItemType Directory -Path $parentDir -Force -ErrorAction SilentlyContinue | Out-Null
    }
}

# Locate primary physical 802.11 Wi-Fi adapter (vendor-independent via NDIS PhysicalMediaType / InterfaceDescription)
$netAdapter = Get-NetAdapter | Where-Object {
    ($_.PhysicalMediaType -match '802\.11|Wireless|Native 802\.11' -or $_.InterfaceDescription -match 'Wi-Fi|Wireless|802\.11|WLAN|Centrino|Killer') -and
    ($_.InterfaceDescription -notmatch 'Virtual|Direct|VPN|VMware|VirtualBox|Hyper-V|Bluetooth|Loopback')
} | Sort-Object -Property @{Expression = { if ($_.Status -eq 'Up') { 0 } else { 1 } }} | Select-Object -First 1

$ifLine = (netsh wlan show interfaces) | Where-Object { $_ -match '^\s+Name\s+:' } | Select-Object -First 1
$iface = if ($ifLine) { ($ifLine -split ':', 2)[1].Trim() } elseif ($netAdapter) { $netAdapter.Name } else { $null }

if (-not $iface) {
    Write-Host '[ERROR] No physical Wi-Fi adapter found on this system.' -ForegroundColor Red
    exit 1
}

if (-not $netAdapter) {
    $netAdapter = Get-NetAdapter -Name $iface -ErrorAction SilentlyContinue
}

# Locate the exact NDIS Class Registry key by matching NetCfgInstanceId (InterfaceGuid) - 100% vendor-independent
$driverRegKey = $null
if ($netAdapter -and $netAdapter.InterfaceGuid) {
    $targetGuid = $netAdapter.InterfaceGuid.ToString()
    $driverRegKey = Get-ChildItem "HKLM:\SYSTEM\CurrentControlSet\Control\Class\{4d36e972-e325-11ce-bfc1-08002be10318}" -ErrorAction SilentlyContinue |
        Where-Object {
            $p = Get-ItemProperty $_.PSPath -ErrorAction SilentlyContinue
            $p -and ($p.NetCfgInstanceId -eq $targetGuid)
        } | Select-Object -First 1
}
if (-not $driverRegKey) {
    $driverRegKey = Get-ChildItem "HKLM:\SYSTEM\CurrentControlSet\Control\Class\{4d36e972-e325-11ce-bfc1-08002be10318}" -ErrorAction SilentlyContinue |
        Where-Object {
            $p = Get-ItemProperty $_.PSPath -ErrorAction SilentlyContinue
            $p -and ($p.DriverDesc -match 'Wireless|Wi-Fi|802\.11|WLAN|Intel|Realtek|Qualcomm|Atheros|MediaTek|Broadcom') -and ($p.DriverDesc -notmatch 'Virtual|Direct')
        } | Select-Object -First 1
}

$driverDesc = if ($driverRegKey) { (Get-ItemProperty $driverRegKey.PSPath).DriverDesc } elseif ($netAdapter) { $netAdapter.InterfaceDescription } else { "Generic Wi-Fi Adapter" }

# Helper to parse current Wi-Fi interface state, SSID, Profile, and Band
function Get-WlanConnectionInfo([string]$ifaceName) {
    $lines = (netsh wlan show interfaces)
    $state = ''
    $curSsid = ''
    $curProfile = ''
    $curBand = '2.4 GHz'
    foreach ($l in $lines) {
        if ($l -match '^\s+State\s*:\s*(.+)$') { $state = $matches[1].Trim().ToLower() }
        elseif ($l -match '^\s+SSID\s*:\s*(.+)$' -and $l -notmatch 'BSSID') { $curSsid = $matches[1].Trim() }
        elseif ($l -match '^\s+Profile\s*:\s*(.+)$') { $curProfile = $matches[1].Trim() }
        elseif ($l -match '^\s+(Band|Radio type)\s*:\s*(.+)$') {
            if ($matches[2] -match '5\s*GHz|802\.11a|802\.11ac') { $curBand = '5 GHz' }
        }
    }
    if (-not $curProfile -and $curSsid) { $curProfile = $curSsid }
    return @{
        State   = $state
        Ssid    = $curSsid
        Profile = $curProfile
        Band    = $curBand
    }
}

# Handle authoritative -Status query (does NOT require elevation)
# Tuning Mode is ACTIVE if and only if:
#   1. WlanSvc autoconfig is disabled on the Wi-Fi interface, OR
#   2. The backup file in %LOCALAPPDATA% explicitly has Active == $true
if ($Mode -eq 'Status') {
    $isActive = $false
    $autoCfgOut = (netsh wlan show settings) -join "`n"
    if ($autoCfgOut -match "Auto configuration logic is disabled on interface `"$([regex]::Escape($iface))`"") {
        $isActive = $true
    }
    if (-not $isActive -and (Test-Path $BackupFile)) {
        try {
            $b = Get-Content $BackupFile -Raw | ConvertFrom-Json
            if ($b.Active -eq $true) { $isActive = $true }
        } catch {}
    }
    $conn = Get-WlanConnectionInfo $iface
    $ssidInfo = if ($conn.Ssid) { "SSID=$($conn.Ssid)" } else { "Disconnected" }
    if ($isActive) {
        Write-Host "STATUS: ACTIVE ($iface - $driverDesc | $ssidInfo)"
        exit 0
    } else {
        Write-Host "STATUS: INACTIVE ($iface - $driverDesc | $ssidInfo)"
        exit 0
    }
}

$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Host '[ERROR] Administrator privileges are required to modify Wi-Fi driver and OS settings.' -ForegroundColor Red
    exit 1
}

function Step($text, [scriptblock]$action) {
    try {
        & $action | Out-Null
        Write-Host "  [OK]   $text" -ForegroundColor Green
    }
    catch {
        Write-Host "  [WARN] $text : $($_.Exception.Message)" -ForegroundColor Yellow
    }
}

Write-Host "==================================================================" -ForegroundColor Cyan
Write-Host " Wi-Fi Interface : $iface ($driverDesc)" -ForegroundColor Cyan
Write-Host " Backup File     : $BackupFile" -ForegroundColor Cyan
Write-Host " Target Action   : $Mode" -ForegroundColor Cyan
Write-Host "==================================================================" -ForegroundColor Cyan

$ncsiKey = 'HKLM:\SYSTEM\CurrentControlSet\Services\NlaSvc\Parameters\Internet'
$mmcssKey = 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Multimedia\SystemProfile'

# List of all registry keys we may inspect/modify across Intel, Realtek, Qualcomm, MediaTek, Broadcom & NDIS
$trackedRegNames = @(
    '*PacketCoalescing', 'PacketCoalescing',
    '*WdiRscIPv4', '*WdiRscIPv6', '*RscIPv4', '*RscIPv6',
    'ThroughputBoosterEnabled',
    'MIMOPowerSaveMode',
    'RoamAggressiveness', 'RoamingAggressiveness', 'RoamTendency',
    'ChannelWidth24', 'BW2040',
    'WirelessMode', 'IEEE11nMode', 'RoamingPreferredBandType',
    'SkipOverDtimEnable', 'LprxEnable', '*MiracastSupported', 'PanEnabled',
    'bLeisurePs', 'bFwCtrlPwrOff', 'IpsLevel', 'LpsLevel',
    'PowerSaveMode', 'psmode',
    'ScanWhenAssociated', 'GlobalBgScanBlocking', 'PnPCapabilities'
)

if ($Mode -eq 'Apply') {
    # 1. Read the current Wi-Fi connection FIRST before touching autoconfig or restarting anything!
    $initialConn = Get-WlanConnectionInfo $iface
    $targetSsid = if ($Ssid) { $Ssid } else { $initialConn.Ssid }
    $targetProfile = if ($initialConn.Profile) { $initialConn.Profile } else { $targetSsid }
    $currentBand = $initialConn.Band

    if ($initialConn.State -ne 'connected' -or -not $targetSsid) {
        Write-Host "[ERROR] Wi-Fi is not currently connected to any network (State: $($initialConn.State))." -ForegroundColor Red
        Write-Host "        Please connect to your ESP Wi-Fi hotspot first, then enable Wi-Fi Tuning Mode." -ForegroundColor Red
        Write-Host "FINAL_STATE: INACTIVE"
        exit 1
    }

    Write-Host "Locked Target Wi-Fi SSID: '$targetSsid' (Profile: '$targetProfile', Band: $currentBand)" -ForegroundColor Cyan

    # Detect original connection mode (auto vs manual) of the target profile so we can restore it later
    $origConnMode = 'auto'
    $profDump = (netsh wlan show profile name="$targetProfile") -join "`n"
    if ($profDump -match 'Connection mode\s*:\s*Connect manually') {
        $origConnMode = 'manual'
    }

    # 2. Save snapshot of original laptop settings if not already in active Tuning Mode
    $existingBackup = $null
    if (Test-Path $BackupFile) {
        try { $existingBackup = Get-Content $BackupFile -Raw | ConvertFrom-Json } catch {}
    }

    Step "Save laptop Wi-Fi configuration snapshot to '$BackupFile'" {
        # Preserve original registry snapshot if a previous active backup wasn't cleanly reverted
        $regSnapshot = @{}
        if ($existingBackup -and $existingBackup.Active -and $existingBackup.Registry) {
            foreach ($prop in $existingBackup.Registry.PSObject.Properties) {
                $regSnapshot[$prop.Name] = $prop.Value
            }
        } elseif ($driverRegKey) {
            $regItem = Get-Item $driverRegKey.PSPath
            $regProps = Get-ItemProperty $driverRegKey.PSPath
            foreach ($k in $trackedRegNames) {
                if ($null -ne $regProps.$k) {
                    $valKind = 'String'
                    try { $valKind = $regItem.GetValueKind($k).ToString() } catch {}
                    $regSnapshot[$k] = @{ Exists = $true; Value = $regProps.$k; Kind = $valKind }
                } else {
                    $regSnapshot[$k] = @{ Exists = $false; Value = $null; Kind = 'None' }
                }
            }
        }

        $bindingsSnapshot = @{}
        if ($existingBackup -and $existingBackup.Active -and $existingBackup.Bindings) {
            foreach ($bProp in $existingBackup.Bindings.PSObject.Properties) {
                $bindingsSnapshot[$bProp.Name] = [bool]$bProp.Value
            }
        } else {
            foreach ($comp in @('ms_tcpip6', 'ms_lltdio', 'ms_rspndr')) {
                $bObj = Get-NetAdapterBinding -Name $iface -ComponentID $comp -ErrorAction SilentlyContinue
                if ($bObj) { $bindingsSnapshot[$comp] = [bool]$bObj.Enabled }
            }
        }

        $lfSvcObj = Get-Service -Name 'lfsvc' -ErrorAction SilentlyContinue
        $wcnSvcObj = Get-Service -Name 'wcncsvc' -ErrorAction SilentlyContinue
        $ncsiProps = Get-ItemProperty $ncsiKey -ErrorAction SilentlyContinue
        $mmcssProps = Get-ItemProperty $mmcssKey -ErrorAction SilentlyContinue

        $backupData = @{
            Active                   = $true
            Timestamp                = (Get-Date).ToString('o')
            InterfaceName            = $iface
            DriverDesc               = $driverDesc
            ConnectedSsid            = $targetSsid
            ConnectedProfile         = $targetProfile
            OriginalConnectionMode   = $origConnMode
            Registry                 = $regSnapshot
            Bindings                 = $bindingsSnapshot
            LfsvcRunning             = if ($existingBackup -and $existingBackup.Active) { [bool]$existingBackup.LfsvcRunning } elseif ($lfSvcObj) { $lfSvcObj.Status -eq 'Running' } else { $false }
            WcncsvcRunning           = if ($existingBackup -and $existingBackup.Active) { [bool]$existingBackup.WcncsvcRunning } elseif ($wcnSvcObj) { $wcnSvcObj.Status -eq 'Running' } else { $false }
            NcsiEnableActiveProbing  = if ($existingBackup -and $existingBackup.Active -and $null -ne $existingBackup.NcsiEnableActiveProbing) { $existingBackup.NcsiEnableActiveProbing } elseif ($ncsiProps -and $null -ne $ncsiProps.EnableActiveProbing) { $ncsiProps.EnableActiveProbing } else { 1 }
            NetworkThrottlingIndex   = if ($existingBackup -and $existingBackup.Active -and $null -ne $existingBackup.NetworkThrottlingIndex) { $existingBackup.NetworkThrottlingIndex } elseif ($mmcssProps -and $null -ne $mmcssProps.NetworkThrottlingIndex) { $mmcssProps.NetworkThrottlingIndex } else { 10 }
            SystemResponsiveness     = if ($existingBackup -and $existingBackup.Active -and $null -ne $existingBackup.SystemResponsiveness) { $existingBackup.SystemResponsiveness } elseif ($mmcssProps -and $null -ne $mmcssProps.SystemResponsiveness) { $mmcssProps.SystemResponsiveness } else { 20 }
        }
        $backupData | ConvertTo-Json -Depth 6 | Set-Content -Path $BackupFile -Encoding UTF8
    }

    Write-Host "`n[Phase 1/5] Disabling Wi-Fi Direct Virtual Adapters & Background Scan Services..." -ForegroundColor White
    Step "Disable Microsoft Wi-Fi Direct Virtual Adapters (stops 100ms P2P social-channel scans)" {
        Get-PnpDevice -Class Net | Where-Object { $_.FriendlyName -match 'Wi-Fi Direct Virtual Adapter' -and $_.Status -eq 'OK' } |
            ForEach-Object { Disable-PnpDevice -InstanceId $_.InstanceId -Confirm:$false -ErrorAction SilentlyContinue }
    }
    Step "Stop Windows Geolocation Service 'lfsvc' (stops periodic BSSID location scans)" {
        Stop-Service -Name 'lfsvc' -Force -ErrorAction SilentlyContinue
    }
    Step "Stop Windows Connect Now 'wcncsvc' (stops WCN/WPS discovery scans)" {
        Stop-Service -Name 'wcncsvc' -Force -ErrorAction SilentlyContinue
    }

    Write-Host "`n[Phase 2/5] Locking Hardware Driver Properties (Multi-Vendor Low-Latency Profile)..." -ForegroundColor White
    $needsAdapterRestart = $false
    $advProps = Get-NetAdapterAdvancedProperty -Name $iface -ErrorAction SilentlyContinue

    function Set-GenericAdvProp([string]$keywordPattern, [string]$displayPattern, [string[]]$preferredDisplayVals, [string[]]$preferredRegVals) {
        $prop = $advProps | Where-Object {
            ($keywordPattern -and $_.RegistryKeyword -match $keywordPattern) -or
            ($displayPattern -and $_.DisplayName -match $displayPattern)
        } | Select-Object -First 1
        if (-not $prop) { return $false }

        foreach ($dv in $preferredDisplayVals) {
            $matchVal = $prop.ValidDisplayValues | Where-Object { $_ -match $dv } | Select-Object -First 1
            if ($matchVal) {
                if ($prop.DisplayValue -ne $matchVal) {
                    Set-NetAdapterAdvancedProperty -Name $iface -RegistryKeyword $prop.RegistryKeyword -DisplayValue $matchVal -NoRestart -ErrorAction SilentlyContinue
                    $script:needsAdapterRestart = $true
                }
                Write-Host "  [OK]   $($prop.DisplayName) ($($prop.RegistryKeyword)) -> $matchVal" -ForegroundColor Green
                return $true
            }
        }
        foreach ($rv in $preferredRegVals) {
            if ($prop.ValidRegistryValues -contains $rv) {
                if (($prop.RegistryValue -join '') -ne $rv) {
                    Set-NetAdapterAdvancedProperty -Name $iface -RegistryKeyword $prop.RegistryKeyword -RegistryValue $rv -NoRestart -ErrorAction SilentlyContinue
                    $script:needsAdapterRestart = $true
                }
                Write-Host "  [OK]   $($prop.DisplayName) ($($prop.RegistryKeyword)) -> $rv" -ForegroundColor Green
                return $true
            }
        }
        return $false
    }

    # 1. Packet Coalescing -> Disabled
    Set-GenericAdvProp '^\*?PacketCoalescing$' 'Packet Coalescing' @('^Disabled$', '^Off$') @('0') | Out-Null

    # 2. Throughput Booster -> Disabled
    Set-GenericAdvProp '^ThroughputBoosterEnabled$' 'Throughput Booster|Frame Aggregation' @('^Disabled$', '^Off$') @('0') | Out-Null

    # 3. MIMO Power Save Mode -> No SMPS / Disabled
    Set-GenericAdvProp '^MIMOPowerSaveMode$|^SMPS$' 'MIMO Power Save' @('No SMPS', '^Disabled$') @('3', '0') | Out-Null

    # 4. Roaming Aggressiveness -> Lowest / Disabled
    Set-GenericAdvProp '^Roam(ing)?Aggressiveness$|^RoamTendency$' 'Roam.*Aggressiveness|Roam.*Sensitivity|Roam.*Tendency' @('Lowest', '^Disabled$', '^1\.') @('0', '1') | Out-Null

    # 5. 2.4GHz Channel Width -> 20 MHz Only (stops 802.11n 20/40MHz periodic OBSS scans)
    Set-GenericAdvProp '^ChannelWidth24$|^BW2040$' 'Channel Width.*2\.4|20/40.*Coexistence' @('20\s*MHz', '^Disabled$') @('0') | Out-Null

    # 6. If on 2.4GHz network, lock Dual-Band adapter to 2.4GHz so it never scans 5GHz channels (36-165)
    if ($currentBand -eq '2.4 GHz') {
        Set-GenericAdvProp '^WirelessMode$' '802\.11a/b/g Wireless Mode|Wireless Mode' @('2\.4GHz 802\.11b/g$', '2\.4GHz') @('32') | Out-Null
        Set-GenericAdvProp '^IEEE11nMode$' '802\.11n/ac|HT Mode' @('^802\.11n$') @('1') | Out-Null
        Set-GenericAdvProp '^RoamingPreferredBandType$|^PreferredBand$' 'Preferred Band' @('2\.4\s*GHz') @('1') | Out-Null
    }

    # 7. Apply low-level driver registry flags (only trigger adapter restart if any value actually changed!)
    if ($driverRegKey) {
        $regPath = $driverRegKey.PSPath
        $regProps = Get-ItemProperty $regPath -ErrorAction SilentlyContinue
        Step "Apply low-level NDIS & vendor uCode anti-sleep/anti-scan registry parameters" {
            $vendorLowLatencyKeys = @{
                '*PacketCoalescing'        = '0'
                'ThroughputBoosterEnabled' = '0'
                'SkipOverDtimEnable'       = 0
                'LprxEnable'               = 0
                '*MiracastSupported'       = 0
                'PanEnabled'               = 0
                '*WdiRscIPv4'              = 0
                '*WdiRscIPv6'              = 0
                '*RscIPv4'                 = 0
                '*RscIPv6'                 = 0
                'bLeisurePs'               = 0
                'bFwCtrlPwrOff'            = 0
                'IpsLevel'                 = 0
                'LpsLevel'                 = 0
                'PowerSaveMode'            = 0
                'psmode'                   = 0
            }
            foreach ($kv in $vendorLowLatencyKeys.GetEnumerator()) {
                $kName = $kv.Key
                if ($null -ne $regProps.$kName -and ([string]$regProps.$kName -ne [string]$kv.Value)) {
                    Set-ItemProperty -Path $regPath -Name $kName -Value $kv.Value -ErrorAction SilentlyContinue
                    $script:needsAdapterRestart = $true
                }
            }
            if ($regProps.ScanWhenAssociated -ne 0) {
                Set-ItemProperty -Path $regPath -Name 'ScanWhenAssociated' -Value 0 -Type DWord -ErrorAction SilentlyContinue
                $script:needsAdapterRestart = $true
            }
            if ($regProps.GlobalBgScanBlocking -ne 1) {
                Set-ItemProperty -Path $regPath -Name 'GlobalBgScanBlocking' -Value 1 -Type DWord -ErrorAction SilentlyContinue
                $script:needsAdapterRestart = $true
            }
            if ($regProps.PnPCapabilities -ne 24) {
                Set-ItemProperty -Path $regPath -Name 'PnPCapabilities' -Value 24 -Type DWord -ErrorAction SilentlyContinue
                $script:needsAdapterRestart = $true
            }
        }
    }

    Write-Host "`n[Phase 3/5] Disabling PCIe ASPM & Windows Wireless Power Saving..." -ForegroundColor White
    Step "Set Power Plan Wireless Adapter Mode to Maximum Performance (AC & DC)" {
        powercfg /setacvalueindex SCHEME_CURRENT 19cbb8fa-5279-450e-9fac-8a3d5fedd0c1 12bbebe6-58d6-4636-95bb-3217ef867c1a 0
        powercfg /setdcvalueindex SCHEME_CURRENT 19cbb8fa-5279-450e-9fac-8a3d5fedd0c1 12bbebe6-58d6-4636-95bb-3217ef867c1a 0
    }
    Step "Disable PCI Express Link State Power Management (ASPM = Off)" {
        powercfg /setacvalueindex SCHEME_CURRENT 501a4d13-42af-4429-9fd1-a8218c268e20 ee12f906-d277-404b-b6da-e5fa1a576df5 0
        powercfg /setdcvalueindex SCHEME_CURRENT 501a4d13-42af-4429-9fd1-a8218c268e20 ee12f906-d277-404b-b6da-e5fa1a576df5 0
        powercfg /setactive SCHEME_CURRENT
    }
    Step "Disable NDIS Multimedia Network Throttling (NetworkThrottlingIndex = 0xFFFFFFFF)" {
        Set-ItemProperty -Path $mmcssKey -Name 'NetworkThrottlingIndex' -Value 0xffffffff -Type DWord -ErrorAction SilentlyContinue
        Set-ItemProperty -Path $mmcssKey -Name 'SystemResponsiveness' -Value 0 -Type DWord -ErrorAction SilentlyContinue
    }

    Write-Host "`n[Phase 4/5] Silencing OS Background Network Chatter on '$iface'..." -ForegroundColor White
    Step "Disable NCSI active internet probing" {
        Set-ItemProperty -Path $ncsiKey -Name 'EnableActiveProbing' -Value 0 -Type DWord -ErrorAction SilentlyContinue
    }
    Step "Disable IPv6, LLTD & Responder bindings on '$iface'" {
        Disable-NetAdapterBinding -Name $iface -ComponentID 'ms_tcpip6' -ErrorAction SilentlyContinue
        Disable-NetAdapterBinding -Name $iface -ComponentID 'ms_lltdio' -ErrorAction SilentlyContinue
        Disable-NetAdapterBinding -Name $iface -ComponentID 'ms_rspndr' -ErrorAction SilentlyContinue
    }

    Write-Host "`n[Phase 5/5] Ensuring Connection to '$targetSsid' and Locking Channel..." -ForegroundColor White
    # Before restarting adapter, promote $targetProfile to Priority #1 and auto-connect so Windows
    # does NOT auto-roam to a home router when the adapter restarts!
    Step "Pin '$targetProfile' as Priority #1 profile on '$iface'" {
        netsh wlan set autoconfig enabled=yes interface="$iface" | Out-Null
        netsh wlan set profileparameter name="$targetProfile" connectionmode=auto cost=Fixed | Out-Null
        netsh wlan set profileorder name="$targetProfile" interface="$iface" priority=1 | Out-Null
    }

    if ($needsAdapterRestart) {
        Step "Restarting '$iface' adapter to apply modified hardware driver parameters" {
            Restart-NetAdapter -Name $iface -Confirm:$false
            Start-Sleep -Seconds 2
        }
    }

    # Strictly verify connection to $targetSsid (disconnecting immediately if Windows connected to a different SSID!)
    $reconnectedOk = $false
    Step "Verify '$iface' is connected specifically to '$targetSsid'" {
        for ($attempt = 0; $attempt -lt 30; $attempt++) {
            $liveConn = Get-WlanConnectionInfo $iface
            if ($liveConn.State -eq 'connected' -and $liveConn.Ssid -eq $targetSsid) {
                $script:reconnectedOk = $true
                break
            }
            if ($liveConn.State -eq 'connected' -and $liveConn.Ssid -ne $targetSsid) {
                # Windows roamed to a different network (e.g. home router); force disconnect and connect to $targetSsid
                netsh wlan disconnect interface="$iface" | Out-Null
                Start-Sleep -Milliseconds 300
            }
            netsh wlan connect name="$targetProfile" ssid="$targetSsid" interface="$iface" | Out-Null
            Start-Sleep -Milliseconds 500
        }
    }

    if (-not $reconnectedOk) {
        Write-Host "[ERROR] Could not verify connection to '$targetSsid' after adapter reload." -ForegroundColor Red
        Write-Host "        Leaving background scanning (autoconfig) ENABLED so you are not locked onto the wrong network." -ForegroundColor Yellow
        netsh wlan set autoconfig enabled=yes interface="$iface" | Out-Null
        if (Test-Path $BackupFile) {
            try {
                $b = Get-Content $BackupFile -Raw | ConvertFrom-Json
                $b.Active = $false
                $b | ConvertTo-Json -Depth 6 | Set-Content -Path $BackupFile -Encoding UTF8
            } catch {}
        }
        Write-Host "FINAL_STATE: INACTIVE"
        exit 1
    }

    Step "Disable NetBIOS over TCP/IP on '$iface'" {
        $w = Get-CimInstance Win32_NetworkAdapterConfiguration | Where-Object { $_.IPEnabled -and ($_.Description -eq $driverDesc -or $_.Description -match 'Wireless|Wi-Fi|802\.11|WLAN') }
        if ($w) { Invoke-CimMethod -InputObject $w -MethodName SetTcpipNetbios -Arguments @{TcpipNetbiosOptions = [uint32]2} | Out-Null }
    }

    Step "Lock '$iface' onto '$targetSsid' (netsh wlan set autoconfig enabled=no)" {
        netsh wlan set autoconfig enabled=no interface="$iface" | Out-Null
    }

    Write-Host "`n==================================================================" -ForegroundColor Green
    Write-Host " TUNING MODE ACTIVE on '$iface' -> Locked to '$targetSsid'" -ForegroundColor Green
    Write-Host "FINAL_STATE: ACTIVE" -ForegroundColor Green
    Write-Host "==================================================================" -ForegroundColor Green
    exit 0
}
else {
    Write-Host "`nRestoring Original Laptop Wi-Fi Configuration..." -ForegroundColor White

    $backup = $null
    if (Test-Path $BackupFile) {
        try { $backup = Get-Content $BackupFile -Raw | ConvertFrom-Json } catch {}
    }

    Step "Re-enable WlanSvc background scanning (autoconfig enabled=yes) on '$iface'" {
        netsh wlan set autoconfig enabled=yes interface="$iface" | Out-Null
    }

    $needsRestartOnRevert = $false
    if ($driverRegKey) {
        $regPath = $driverRegKey.PSPath
        if ($backup -and $backup.Registry) {
            Step "Restore original hardware driver registry values from backup snapshot" {
                foreach ($prop in $backup.Registry.PSObject.Properties) {
                    $kName = $prop.Name
                    $entry = $prop.Value
                    if ($entry.Exists -and $null -ne $entry.Value) {
                        if ($entry.Kind -eq 'DWord') {
                            Set-ItemProperty -Path $regPath -Name $kName -Value ([int]$entry.Value) -Type DWord -ErrorAction SilentlyContinue
                        } else {
                            Set-ItemProperty -Path $regPath -Name $kName -Value $entry.Value -ErrorAction SilentlyContinue
                        }
                    } else {
                        Remove-ItemProperty -Path $regPath -Name $kName -ErrorAction SilentlyContinue
                    }
                }
                # Always ensure scan-blocking keys are removed on Revert
                Remove-ItemProperty -Path $regPath -Name 'ScanWhenAssociated' -ErrorAction SilentlyContinue
                Remove-ItemProperty -Path $regPath -Name 'GlobalBgScanBlocking' -ErrorAction SilentlyContinue
                $script:needsRestartOnRevert = $true
            }
        } else {
            Step "Restore standard Dual-Band & Coalescing driver defaults" {
                Set-ItemProperty -Path $regPath -Name '*PacketCoalescing' -Value '1' -ErrorAction SilentlyContinue
                Set-ItemProperty -Path $regPath -Name 'ThroughputBoosterEnabled' -Value '1' -ErrorAction SilentlyContinue
                Set-ItemProperty -Path $regPath -Name 'MIMOPowerSaveMode' -Value '0' -ErrorAction SilentlyContinue
                Set-ItemProperty -Path $regPath -Name 'RoamAggressiveness' -Value '2' -ErrorAction SilentlyContinue
                Set-ItemProperty -Path $regPath -Name 'ChannelWidth24' -Value '1' -ErrorAction SilentlyContinue
                Set-ItemProperty -Path $regPath -Name 'WirelessMode' -Value '34' -ErrorAction SilentlyContinue
                Set-ItemProperty -Path $regPath -Name 'IEEE11nMode' -Value '2' -ErrorAction SilentlyContinue
                Set-ItemProperty -Path $regPath -Name 'RoamingPreferredBandType' -Value '0' -ErrorAction SilentlyContinue
                Set-ItemProperty -Path $regPath -Name 'SkipOverDtimEnable' -Value 1 -ErrorAction SilentlyContinue
                Set-ItemProperty -Path $regPath -Name 'LprxEnable' -Value 1 -ErrorAction SilentlyContinue
                Set-ItemProperty -Path $regPath -Name '*MiracastSupported' -Value 1 -ErrorAction SilentlyContinue
                Set-ItemProperty -Path $regPath -Name 'PanEnabled' -Value 1 -ErrorAction SilentlyContinue
                Set-ItemProperty -Path $regPath -Name '*WdiRscIPv4' -Value 1 -ErrorAction SilentlyContinue
                Set-ItemProperty -Path $regPath -Name '*WdiRscIPv6' -Value 1 -ErrorAction SilentlyContinue
                Remove-ItemProperty -Path $regPath -Name 'ScanWhenAssociated' -ErrorAction SilentlyContinue
                Remove-ItemProperty -Path $regPath -Name 'GlobalBgScanBlocking' -ErrorAction SilentlyContinue
                $script:needsRestartOnRevert = $true
            }
        }
        if ($needsRestartOnRevert) {
            Step "Restart '$iface' adapter to restore normal Dual-Band operation" {
                Restart-NetAdapter -Name $iface -Confirm:$false
                Start-Sleep -Seconds 2
            }
        }
    }

    Step "Re-enable Microsoft Wi-Fi Direct Virtual Adapters" {
        Get-PnpDevice -Class Net | Where-Object { $_.FriendlyName -match 'Wi-Fi Direct Virtual Adapter' -and $_.Status -ne 'OK' } |
            ForEach-Object { Enable-PnpDevice -InstanceId $_.InstanceId -Confirm:$false -ErrorAction SilentlyContinue }
    }

    Step "Restore Windows Geolocation ('lfsvc') & Connect Now ('wcncsvc') services" {
        if (-not $backup -or $backup.LfsvcRunning) {
            Start-Service -Name 'lfsvc' -ErrorAction SilentlyContinue
        }
        if ($backup -and $backup.WcncsvcRunning) {
            Start-Service -Name 'wcncsvc' -ErrorAction SilentlyContinue
        }
    }

    Step "Restore IPv6, LLTD & Responder bindings on '$iface'" {
        if ($backup -and $backup.Bindings) {
            foreach ($bProp in $backup.Bindings.PSObject.Properties) {
                if ($bProp.Value) {
                    Enable-NetAdapterBinding -Name $iface -ComponentID $bProp.Name -ErrorAction SilentlyContinue
                }
            }
        } else {
            Enable-NetAdapterBinding -Name $iface -ComponentID 'ms_tcpip6' -ErrorAction SilentlyContinue
            Enable-NetAdapterBinding -Name $iface -ComponentID 'ms_lltdio' -ErrorAction SilentlyContinue
            Enable-NetAdapterBinding -Name $iface -ComponentID 'ms_rspndr' -ErrorAction SilentlyContinue
        }
    }

    Step "Restore NetBIOS over TCP/IP on '$iface'" {
        $w = Get-CimInstance Win32_NetworkAdapterConfiguration | Where-Object { $_.IPEnabled -and ($_.Description -eq $driverDesc -or $_.Description -match 'Wireless|Wi-Fi|802\.11|WLAN') }
        if ($w) { Invoke-CimMethod -InputObject $w -MethodName SetTcpipNetbios -Arguments @{TcpipNetbiosOptions = [uint32]0} | Out-Null }
    }

    Step "Restore NCSI active probing & MMCSS network throttling defaults" {
        $ncsiVal = if ($backup -and $null -ne $backup.NcsiEnableActiveProbing) { [int]$backup.NcsiEnableActiveProbing } else { 1 }
        $thrVal = if ($backup -and $null -ne $backup.NetworkThrottlingIndex) { $backup.NetworkThrottlingIndex } else { 10 }
        $rspVal = if ($backup -and $null -ne $backup.SystemResponsiveness) { [int]$backup.SystemResponsiveness } else { 20 }
        Set-ItemProperty -Path $ncsiKey -Name 'EnableActiveProbing' -Value $ncsiVal -Type DWord -ErrorAction SilentlyContinue
        Set-ItemProperty -Path $mmcssKey -Name 'NetworkThrottlingIndex' -Value $thrVal -Type DWord -ErrorAction SilentlyContinue
        Set-ItemProperty -Path $mmcssKey -Name 'SystemResponsiveness' -Value $rspVal -Type DWord -ErrorAction SilentlyContinue
    }

    $restoreProfile = if ($backup -and $backup.ConnectedProfile) { $backup.ConnectedProfile } elseif ($Ssid) { $Ssid } elseif ($backup -and $backup.ConnectedSsid) { $backup.ConnectedSsid } else { '' }
    $restoreConnMode = if ($backup -and $backup.OriginalConnectionMode) { $backup.OriginalConnectionMode } else { 'auto' }
    if ($restoreProfile) {
        Step "Restore profile '$restoreProfile' cost=Unrestricted and connectionmode=$restoreConnMode" {
            netsh wlan set profileparameter name="$restoreProfile" connectionmode=$restoreConnMode cost=Unrestricted | Out-Null
        }
    }

    if ($backup) {
        try {
            $backup.Active = $false
            $backup | ConvertTo-Json -Depth 6 | Set-Content -Path $BackupFile -Encoding UTF8
        } catch {}
    }

    Write-Host "`n==================================================================" -ForegroundColor Cyan
    Write-Host " Normal Wi-Fi settings restored on '$iface' ($driverDesc)" -ForegroundColor Cyan
    Write-Host "FINAL_STATE: INACTIVE" -ForegroundColor Cyan
    Write-Host "==================================================================" -ForegroundColor Cyan
    exit 0
}
