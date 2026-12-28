<#
.SYNOPSIS
    Generic Multi-Vendor Low-Latency Wi-Fi Lockdown ("Tuning Mode") for Wireless Serial Bridge.
    Works across Windows 10/11 laptops (Intel, Realtek, Qualcomm/Atheros, MediaTek, Broadcom).

    Safeguards:
      1. Captures the exact currently connected SSID & WLAN Profile BEFORE making any changes.
         Elevates that profile to Priority #1 (auto-connect) before adapter restart, actively
         disconnects if Windows attempts to roam to a different network (e.g., home router),
         and refuses to lock autoconfig=no unless reconnection to the exact target SSID is verified.
      2. Stores the state, driver registry snapshot, and AC/DC powercfg ASPM indices in
         %LOCALAPPDATA%\WirelessSerialBridgeV6\wifi_tuning_backup.json so the standalone .exe,
         Python script, and crash-recovery on next launch all share one safe file.
      3. Uses locale-independent adapter/powercfg inspection so non-English Windows systems work reliably.

.USAGE (Run PowerShell as Administrator)
    .\wifi_tuning_mode.ps1 -Enable
    .\wifi_tuning_mode.ps1 -Disable
    .\wifi_tuning_mode.ps1 -Status
#>
param(
    [ValidateSet('Apply', 'Revert', 'Enable', 'Disable', 'Status', 'Reconnect', 'UnlockScan', 'LockScan', '')][string]$Mode = '',
    [switch]$Enable,
    [switch]$Disable,
    [switch]$Status,
    [switch]$Reconnect,
    [switch]$UnlockScan,
    [switch]$LockScan,
    [string]$Ssid = '',
    [string]$BackupFile = '',
    [string]$DisabledOptions = '',
    [switch]$SkipHotspotRestart,
    [switch]$HotspotHostMode
)

$ErrorActionPreference = 'Continue'

if ($Enable) { $Mode = 'Apply' }
elseif ($Disable) { $Mode = 'Revert' }
elseif ($Status) { $Mode = 'Status' }
elseif ($Reconnect) { $Mode = 'Reconnect' }
elseif ($UnlockScan) { $Mode = 'UnlockScan' }
elseif ($LockScan) { $Mode = 'LockScan' }
elseif ($Mode -eq 'Enable') { $Mode = 'Apply' }
elseif ($Mode -eq 'Disable') { $Mode = 'Revert' }
elseif (-not $Mode) {
    Write-Host "Usage:" -ForegroundColor Cyan
    Write-Host "  .\wifi_tuning_mode.ps1 -Enable     # Lock current Wi-Fi network for <50ms tuning latency" -ForegroundColor Green
    Write-Host "  .\wifi_tuning_mode.ps1 -Disable    # Restore laptop's original Wi-Fi settings" -ForegroundColor Yellow
    Write-Host "  .\wifi_tuning_mode.ps1 -Status     # Print current Tuning Mode state (ACTIVE / INACTIVE)" -ForegroundColor Cyan
    Write-Host "  .\wifi_tuning_mode.ps1 -Reconnect  # Fast reconnect to locked SSID without restarting adapter" -ForegroundColor Cyan
    Write-Host "  .\wifi_tuning_mode.ps1 -UnlockScan # Temporarily enable Wi-Fi scanning while Low-Latency stays ON" -ForegroundColor Cyan
    Write-Host "  .\wifi_tuning_mode.ps1 -LockScan   # Re-lock Wi-Fi scanning onto current SSID" -ForegroundColor Cyan
    exit 1
}

# Default backup file in %LOCALAPPDATA%\WirelessSerialBridgeV6\wifi_tuning_backup.json
if (-not $BackupFile) {
    $appDataRoot = if ($env:LOCALAPPDATA) { $env:LOCALAPPDATA } elseif ($env:APPDATA) { $env:APPDATA } else { $PSScriptRoot }
    $appDataDir = Join-Path $appDataRoot 'WirelessSerialBridgeV6'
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

$hotspotStateFile = Join-Path (Split-Path $BackupFile -Parent) 'pc_hotspot_state.json'
$hotspotScriptFile = Join-Path $PSScriptRoot 'pc_hotspot_mode.ps1'

# Fast vendor-independent primary Wi-Fi adapter lookup via .NET NetworkInterface (< 40 ms, zero CIM module load)
function Get-PrimaryWifiNicFast() {
    try {
        $nics = [System.Net.NetworkInformation.NetworkInterface]::GetAllNetworkInterfaces() | Where-Object {
            ($_.NetworkInterfaceType -eq [System.Net.NetworkInformation.NetworkInterfaceType]::Wireless80211 -or
             $_.Description -match 'Wi-Fi|Wireless|802\.11|WLAN|Centrino|Killer') -and
            ($_.Description -notmatch 'Virtual|Direct|VPN|VMware|VirtualBox|Hyper-V|Bluetooth|Loopback')
        } | Sort-Object -Property @{Expression = { if ($_.OperationalStatus -eq [System.Net.NetworkInformation.OperationalStatus]::Up) { 0 } else { 1 } }}
        return ($nics | Select-Object -First 1)
    } catch {
        return $null
    }
}

# Helper to parse current Wi-Fi interface info (single netsh call, zero CIM overhead, locale-resilient)
function Get-WlanConnectionInfo([string]$ifaceName, $cachedLines = $null) {
    $lines = if ($cachedLines) { $cachedLines } else { (netsh wlan show interfaces) }
    $state = ''
    $curSsid = ''
    $curProfile = ''
    $curBand = '2.4 GHz'
    $curDesc = ''
    $curName = ''
    foreach ($l in $lines) {
        if (-not $curName -and $l -match '^\s+(Name|Interface name)\s*:\s*(.+)$') { $curName = $matches[2].Trim() }
        elseif (-not $curDesc -and $l -match '^\s+Description\s*:\s*(.+)$') { $curDesc = $matches[1].Trim() }
        elseif (-not $state -and $l -match '^\s+State\s*:\s*(.+)$') { $state = $matches[1].Trim().ToLower() }
        elseif ($l -match '^\s+SSID\s*:\s*(.+)$' -and $l -notmatch 'BSSID') { $curSsid = $matches[1].Trim() }
        elseif ($l -match '^\s+Profile\s*:\s*(.+)$') { $curProfile = $matches[1].Trim() }
        elseif ($l -match '802\.11a\b|802\.11ac\b|5\s*GHz') { $curBand = '5 GHz' }
        elseif ($l -match '^\s+[^:]+:\s*(\d+)\s*$' -and $l -match 'Channel|Kanal|Canal|Canale|Канал') {
            if ([int]$matches[1] -ge 36) { $curBand = '5 GHz' }
        }
    }
    $chkIface = if ($ifaceName) { $ifaceName } else { $curName }
    if (-not $state -and $chkIface) {
        try {
            $n = [System.Net.NetworkInformation.NetworkInterface]::GetAllNetworkInterfaces() | Where-Object { $_.Name -eq $chkIface } | Select-Object -First 1
            if ($n -and $n.OperationalStatus -eq [System.Net.NetworkInformation.OperationalStatus]::Up) { $state = 'connected' }
        } catch {}
    }
    if (-not $curSsid -and $state -eq 'connected' -and $curProfile) { $curSsid = $curProfile }
    if (-not $curProfile -and $curSsid) { $curProfile = $curSsid }
    return @{
        Name        = $curName
        Description = $curDesc
        State       = $state
        Ssid        = $curSsid
        Profile     = $curProfile
        Band        = $curBand
    }
}

# Handle authoritative -Status query BEFORE loading CIM modules or scanning registry (~350 ms vs ~3,100 ms)
if ($Mode -eq 'Status') {
    $wlanLines = (netsh wlan show interfaces)
    $conn = Get-WlanConnectionInfo '' $wlanLines
    $iface = $conn.Name
    $driverDesc = $conn.Description
    if (-not $iface -or -not $driverDesc) {
        $fastNic = Get-PrimaryWifiNicFast
        if ($fastNic) {
            if (-not $iface) { $iface = $fastNic.Name }
            if (-not $driverDesc) { $driverDesc = $fastNic.Description }
        }
    }
    if (-not $iface) {
        $isActiveNoNic = $false
        if (Test-Path $BackupFile) {
            try {
                $b = Get-Content $BackupFile -Raw | ConvertFrom-Json
                if ($b.Active -eq $true) { $isActiveNoNic = $true }
            } catch {}
        }
        if ($isActiveNoNic) {
            Write-Host "STATUS: ACTIVE (No Wi-Fi adapter detected | Backup active)"
        } else {
            Write-Host "STATUS: INACTIVE (No Wi-Fi adapter detected)"
        }
        exit 0
    }
    if (-not $driverDesc) { $driverDesc = 'Generic Wi-Fi Adapter' }

    $isActive = $false
    if (Test-Path $BackupFile) {
        try {
            $b = Get-Content $BackupFile -Raw | ConvertFrom-Json
            if ($b.Active -eq $true) { $isActive = $true }
        } catch {}
    }
    if (-not $isActive) {
        $autoCfgOut = (netsh wlan show settings) -join "`n"
        if ($autoCfgOut -match "Auto configuration logic is disabled on interface `"$([regex]::Escape($iface))`"") {
            $isActive = $true
        }
    }
    $ssidInfo = if ($conn.Ssid) { "SSID=$($conn.Ssid)" } else { "Disconnected" }
    if ($isActive) {
        Write-Host "STATUS: ACTIVE ($iface - $driverDesc | $ssidInfo)"
        exit 0
    } else {
        Write-Host "STATUS: INACTIVE ($iface - $driverDesc | $ssidInfo)"
        exit 0
    }
}

# Locate primary physical 802.11 Wi-Fi adapter via .NET NetworkInterface first (< 40 ms); fallback to Get-NetAdapter only if disabled/missing
$fastNic = Get-PrimaryWifiNicFast
$netAdapter = $null
$iface = if ($fastNic -and $fastNic.Name) { $fastNic.Name } else { $null }
$targetGuid = if ($fastNic -and $fastNic.Id) { $fastNic.Id } else { $null }
$driverDesc = if ($fastNic -and $fastNic.Description) { $fastNic.Description } else { $null }

if (-not $iface -or -not $targetGuid) {
    $netAdapter = Get-NetAdapter -ErrorAction SilentlyContinue | Where-Object {
        ($_.PhysicalMediaType -match '802\.11|Wireless|Native 802\.11' -or $_.InterfaceDescription -match 'Wi-Fi|Wireless|802\.11|WLAN|Centrino|Killer') -and
        ($_.InterfaceDescription -notmatch 'Virtual|Direct|VPN|VMware|VirtualBox|Hyper-V|Bluetooth|Loopback')
    } | Sort-Object -Property @{Expression = { if ($_.Status -eq 'Up') { 0 } else { 1 } }} | Select-Object -First 1
    if ($netAdapter) {
        if (-not $iface) { $iface = $netAdapter.Name }
        if (-not $targetGuid -and $netAdapter.InterfaceGuid) { $targetGuid = $netAdapter.InterfaceGuid.ToString() }
        if (-not $driverDesc) { $driverDesc = $netAdapter.InterfaceDescription }
    }
}
if (-not $iface) {
    $ifLine = (netsh wlan show interfaces) | Where-Object { $_ -match '^\s+(Name|Interface name)\s*:' } | Select-Object -First 1
    if ($ifLine) { $iface = ($ifLine -split ':', 2)[1].Trim() }
}
if (-not $iface) {
    Write-Host '[ERROR] No physical Wi-Fi adapter found on this system.' -ForegroundColor Red
    exit 1
}

# Locate the exact NDIS Class Registry key by matching NetCfgInstanceId (InterfaceGuid) - 100% vendor-independent
$driverRegKey = $null
if ($targetGuid) {
    $driverRegKey = Get-ChildItem "HKLM:\SYSTEM\CurrentControlSet\Control\Class\{4d36e972-e325-11ce-bfc1-08002be10318}" -ErrorAction SilentlyContinue |
        Where-Object {
            $p = Get-ItemProperty $_.PSPath -Name 'NetCfgInstanceId' -ErrorAction SilentlyContinue
            $p -and ($p.NetCfgInstanceId -eq $targetGuid)
        } | Select-Object -First 1
}
if (-not $driverRegKey) {
    $driverRegKey = Get-ChildItem "HKLM:\SYSTEM\CurrentControlSet\Control\Class\{4d36e972-e325-11ce-bfc1-08002be10318}" -ErrorAction SilentlyContinue |
        Where-Object {
            $p = Get-ItemProperty $_.PSPath -Name 'DriverDesc' -ErrorAction SilentlyContinue
            $p -and ($p.DriverDesc -match 'Wireless|Wi-Fi|802\.11|WLAN|Intel|Realtek|Qualcomm|Atheros|MediaTek|Broadcom') -and ($p.DriverDesc -notmatch 'Virtual|Direct')
        } | Select-Object -First 1
}

if ($driverRegKey) {
    $regDesc = (Get-ItemProperty $driverRegKey.PSPath -Name 'DriverDesc','NetCfgInstanceId' -ErrorAction SilentlyContinue)
    if ($regDesc -and $regDesc.DriverDesc) { $driverDesc = $regDesc.DriverDesc }
    if (-not $targetGuid -and $regDesc -and $regDesc.NetCfgInstanceId) { $targetGuid = $regDesc.NetCfgInstanceId }
}
if (-not $driverDesc) { $driverDesc = "Generic Wi-Fi Adapter" }

# Helper to query AC & DC powercfg setting indices by GUID (hex lines are 100% locale-independent)
function Get-PowerCfgIndices([string]$subGuid, [string]$settingGuid, [int]$defaultAc, [int]$defaultDc) {
    try {
        $out = (powercfg /query SCHEME_CURRENT $subGuid $settingGuid) 2>$null
        $hexMatches = @()
        foreach ($line in $out) {
            if ($line -match '0x([0-9a-fA-F]{8})\s*$') {
                $hexMatches += [Convert]::ToInt32($matches[1], 16)
            }
        }
        if ($hexMatches.Count -ge 2) {
            return @{ AC = $hexMatches[$hexMatches.Count - 2]; DC = $hexMatches[$hexMatches.Count - 1] }
        }
    } catch {}
    return @{ AC = $defaultAc; DC = $defaultDc }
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

$disabledSet = @{}
if ($DisabledOptions) {
    foreach ($tok in ($DisabledOptions -split ',')) {
        $k = $tok.Trim().ToLower()
        if ($k) { $disabledSet[$k] = $true }
    }
}
function Test-OptEnabled([string]$key) {
    return -not $disabledSet.ContainsKey($key.ToLower())
}
$optResults = [ordered]@{}
function Set-OptResult([string]$key, [string]$status) {
    $script:optResults[$key] = $status
    Write-Host "OPTION_STATUS:$key=$status"
}
function Merge-OptStatus([string[]]$statuses) {
    if ($statuses -contains 'Applied') { return 'Applied' }
    if ($statuses -contains 'Already set') { return 'Already set' }
    return 'Not supported'
}

# Load precompiled scripts\bridge_win_net.dll (~20 ms) or compile atomically once into %LOCALAPPDATA% cache.
$script:ExpectedHelperVersion = 2
function Ensure-BridgeWinNetHelper() {
    if (([System.Management.Automation.PSTypeName]'WirelessBridgeNet.Bindings').Type) {
        return $true
    }
    $helperCacheDir = Split-Path $BackupFile -Parent
    if (-not $helperCacheDir) { $helperCacheDir = $PSScriptRoot }
    $bundledDll = Join-Path $PSScriptRoot 'bridge_win_net.dll'
    $csPath = Join-Path $PSScriptRoot 'bridge_win_net.cs'

    if (Test-Path $bundledDll) {
        try {
            Add-Type -Path $bundledDll -ErrorAction Stop
            if (([System.Management.Automation.PSTypeName]'WirelessBridgeNet.Bindings').Type) {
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
            $cacheDll = Join-Path $helperCacheDir "bridge_win_net_$hashHex.dll"
            if (Test-Path $cacheDll) {
                try {
                    Add-Type -Path $cacheDll -ErrorAction Stop
                    if (([System.Management.Automation.PSTypeName]'WirelessBridgeNet.Bindings').Type) {
                        return $true
                    }
                } catch {
                    Remove-Item -Path $cacheDll -Force -ErrorAction SilentlyContinue
                }
            }
            $srcText = Get-Content -Path $csPath -Raw -Encoding UTF8
            $tmpDll = Join-Path $helperCacheDir ("bridge_win_net_${hashHex}_$PID.tmp.dll")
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
            if (([System.Management.Automation.PSTypeName]'WirelessBridgeNet.Bindings').Type) {
                return $true
            }
        } catch {}
    }
    return $false
}

function Get-AdapterBindingsFast([string]$guid, [string]$ifaceName, [string[]]$compIds) {
    $map = @{}
    if ($guid -and (Ensure-BridgeWinNetHelper)) {
        try {
            $dict = [WirelessBridgeNet.Bindings]::GetBindings($guid, $compIds)
            foreach ($k in $dict.Keys) { $map[$k] = [bool]$dict[$k] }
            if ($map.Count -gt 0) { return $map }
        } catch {}
    }
    try {
        $objs = Get-NetAdapterBinding -Name $ifaceName -ComponentID $compIds -ErrorAction SilentlyContinue
        foreach ($o in $objs) { $map[$o.ComponentID] = [bool]$o.Enabled }
    } catch {}
    return $map
}

function Set-AdapterBindingsFast([string]$guid, [string]$ifaceName, [string[]]$compIds, [bool[]]$enableStates) {
    if ($compIds.Count -eq 0) { return 0 }
    if ($guid -and (Ensure-BridgeWinNetHelper)) {
        try {
            return [int]([WirelessBridgeNet.Bindings]::SetBindings($guid, $compIds, $enableStates))
        } catch {}
    }
    # Fallback to standard NetAdapterBinding cmdlets (touching only bindings that actually differ)
    $changed = 0
    $cur = Get-AdapterBindingsFast '' $ifaceName $compIds
    for ($i = 0; $i -lt $compIds.Count; $i++) {
        $cid = $compIds[$i]
        $want = $enableStates[$i]
        if ($cur.ContainsKey($cid) -and ($cur[$cid] -eq $want)) { continue }
        if ($want) {
            Enable-NetAdapterBinding -Name $ifaceName -ComponentID $cid -ErrorAction SilentlyContinue | Out-Null
        } else {
            Disable-NetAdapterBinding -Name $ifaceName -ComponentID $cid -ErrorAction SilentlyContinue | Out-Null
        }
        $changed++
    }
    return $changed
}

function Restart-WifiAdapterFast([string]$ifaceName, [string]$desc) {
    if ($desc -and (Ensure-BridgeWinNetHelper)) {
        try {
            $matchedDevs = @([WirelessBridgeNet.DeviceControl]::FindNetDevices('', $desc, $true) | Where-Object {
                $_.DeviceDesc -eq $desc -or $_.FriendlyName -eq $desc
            })
            if ($matchedDevs.Count -eq 1 -and $matchedDevs[0].InstanceId) {
                if ([WirelessBridgeNet.DeviceControl]::RestartDevice($matchedDevs[0].InstanceId)) {
                    return
                }
            }
        } catch {}
    }
    Restart-NetAdapter -Name $ifaceName -Confirm:$false
}

function Set-DriverRegValueSafe([string]$rPath, $rItem, [string]$kName, $val, [string]$hintKind = '') {
    $kind = $hintKind
    if (-not $kind -and $rItem) {
        try { $kind = $rItem.GetValueKind($kName).ToString() } catch {}
    }
    if (-not $kind -and $rPath) {
        try {
            $ndiType = (Get-ItemProperty -Path (Join-Path $rPath "Ndi\params\$kName") -Name 'type' -ErrorAction SilentlyContinue).type
            if ($ndiType -match '^(dword|int|long)$') { $kind = 'DWord' }
            elseif ($ndiType) { $kind = 'String' }
        } catch {}
    }
    if ($kind -eq 'DWord') {
        $intVal = 0
        if ([int]::TryParse([string]$val, [ref]$intVal)) {
            Set-ItemProperty -Path $rPath -Name $kName -Value $intVal -Type DWord -ErrorAction SilentlyContinue
            return
        }
    } elseif ($kind -eq 'String' -or $kind -eq 'ExpandString') {
        Set-ItemProperty -Path $rPath -Name $kName -Value ([string]$val) -Type String -ErrorAction SilentlyContinue
        return
    }
    Set-ItemProperty -Path $rPath -Name $kName -Value $val -ErrorAction SilentlyContinue
}

function Get-AdvPropsCached([string]$ifaceName, [string]$guid, [string]$regPath, $regProps, $regItem, [string]$cacheFile) {
    $cacheKey = ''
    if ($guid -and $regProps) {
        $drvVer = if ($regProps.DriverVersion) { [string]$regProps.DriverVersion } else { '' }
        $drvDate = if ($regProps.DriverDate) { [string]$regProps.DriverDate } else { '' }
        if ($drvVer) { $cacheKey = "v2|$guid|$drvVer|$drvDate" }
    }
    if ($cacheKey -and $cacheFile -and (Test-Path $cacheFile)) {
        try {
            $cached = Get-Content -Path $cacheFile -Raw -Encoding UTF8 | ConvertFrom-Json
            if ($cached -and ($cached.CacheKey -eq $cacheKey) -and $cached.Properties -and $cached.Properties.Count -gt 0) {
                $hydrated = New-Object System.Collections.Generic.List[object]
                foreach ($p in $cached.Properties) {
                    $kw = [string]$p.RegistryKeyword
                    $vDisp = @($p.ValidDisplayValues)
                    $vReg = @($p.ValidRegistryValues)
                    $curReg = if ($regProps -and $kw -and ($null -ne $regProps.$kw)) {
                        [string]$regProps.$kw
                    } elseif ($null -ne $p.DefaultRegValue) {
                        [string]$p.DefaultRegValue
                    } else { '' }
                    $curDisp = ''
                    if ($curReg -ne '' -and $vReg.Count -gt 0 -and $vDisp.Count -eq $vReg.Count) {
                        for ($vi = 0; $vi -lt $vReg.Count; $vi++) {
                            if ([string]$vReg[$vi] -ieq $curReg) {
                                $curDisp = [string]$vDisp[$vi]
                                break
                            }
                        }
                    }
                    $hydrated.Add([PSCustomObject]@{
                        RegistryKeyword     = $kw
                        DisplayName         = [string]$p.DisplayName
                        DisplayValue        = $curDisp
                        RegistryValue       = @($curReg)
                        ValidDisplayValues  = $vDisp
                        ValidRegistryValues = $vReg
                        ValueKind           = if ($p.ValueKind) { [string]$p.ValueKind } else { '' }
                    })
                }
                if ($hydrated.Count -gt 0) {
                    Write-Host "  [CACHE] Loaded $($hydrated.Count) driver properties from cache ($drvVer)" -ForegroundColor DarkCyan
                    return $hydrated.ToArray()
                }
            }
        } catch {}
    }

    $liveProps = @(Get-NetAdapterAdvancedProperty -Name $ifaceName -ErrorAction SilentlyContinue)
    if ($cacheKey -and $cacheFile -and $liveProps.Count -gt 0) {
        try {
            $slim = @($liveProps | ForEach-Object {
                $kw = [string]$_.RegistryKeyword
                $defVal = ''
                $vKind = ''
                if ($regItem -and $kw) {
                    try { $vKind = $regItem.GetValueKind($kw).ToString() } catch {}
                }
                if ($regPath -and $kw) {
                    try {
                        $np = Get-ItemProperty -Path (Join-Path $regPath "Ndi\params\$kw") -Name 'default','type' -ErrorAction SilentlyContinue
                        if ($np -and $null -ne $np.default) { $defVal = [string]$np.default }
                        if (-not $vKind -and $np -and $np.type) {
                            if ($np.type -match '^(dword|int|long)$') { $vKind = 'DWord' } else { $vKind = 'String' }
                        }
                    } catch {}
                }
                @{
                    RegistryKeyword     = $kw
                    DisplayName         = [string]$_.DisplayName
                    ValidDisplayValues  = if ($_.ValidDisplayValues) { @($_.ValidDisplayValues | ForEach-Object { [string]$_ }) } else { @() }
                    ValidRegistryValues = if ($_.ValidRegistryValues) { @($_.ValidRegistryValues | ForEach-Object { [string]$_ }) } else { @() }
                    DefaultRegValue     = $defVal
                    ValueKind           = $vKind
                }
            })
            @{
                CacheKey   = $cacheKey
                SavedAt    = (Get-Date).ToString('o')
                Properties = $slim
            } | ConvertTo-Json -Depth 5 | Set-Content -Path $cacheFile -Encoding UTF8
        } catch {}
    }
    return $liveProps
}

function Set-NetbiosFast([string]$guid, [string]$desc, [int]$targetOpt, [bool]$willRestartAdapter) {
    $changed = $false
    if ($guid) {
        $netbtPath = "HKLM:\SYSTEM\CurrentControlSet\Services\NetBT\Parameters\Interfaces\Tcpip_$guid"
        if (Test-Path $netbtPath) {
            $curProp = Get-ItemProperty -Path $netbtPath -Name 'NetbiosOptions' -ErrorAction SilentlyContinue
            $curVal = if ($curProp -and $null -ne $curProp.NetbiosOptions) { [int]$curProp.NetbiosOptions } else { 0 }
            if ($curVal -ne $targetOpt) {
                $changed = $true
                if ($willRestartAdapter) {
                    # Adapter restart immediately reloads NetbiosOptions from registry (< 5 ms vs ~5,000 ms CIM!)
                    Set-ItemProperty -Path $netbtPath -Name 'NetbiosOptions' -Value $targetOpt -Type DWord -ErrorAction SilentlyContinue
                    return $true
                }
            } else {
                return $false
            }
        }
    }
    # Live no-restart path (or missing registry key): use filtered CIM WMI call
    $w = if ($guid) {
        @(Get-CimInstance Win32_NetworkAdapterConfiguration -Filter "SettingID='$guid'" -ErrorAction SilentlyContinue)
    } else {
        @(Get-CimInstance Win32_NetworkAdapterConfiguration -Filter "IPEnabled=TRUE" -ErrorAction SilentlyContinue |
            Where-Object { $_.Description -eq $desc -or $_.Description -match 'Wireless|Wi-Fi|802\.11|WLAN' })
    }
    if ($w.Count -gt 0) {
        if (@($w | Where-Object { $_.TcpipNetbiosOptions -ne $targetOpt }).Count -gt 0) {
            $changed = $true
            $w | Invoke-CimMethod -MethodName SetTcpipNetbios -Arguments @{TcpipNetbiosOptions = [uint32]$targetOpt} -ErrorAction SilentlyContinue | Out-Null
        }
    }
    return $changed
}

# Wait until the restarted Wi-Fi adapter is genuinely re-initialized in WlanSvc (locale-resilient).
function Wait-WifiAdapterReady([string]$ifaceName, [int]$maxWaitMs = 8000) {
    $sw = [Diagnostics.Stopwatch]::StartNew()
    while ($sw.ElapsedMilliseconds -lt $maxWaitMs) {
        try {
            $lines = (netsh wlan show interfaces) -join "`n"
            if ($lines -match 'State\s*:\s*(disconnected|connected|associating|authenticating|discovering)' -and
                $lines -notmatch 'Software\s+Off|Hardware\s+Off') {
                return $true
            }
            if ($lines -match 'GUID\s*:' -and $lines -notmatch 'Software\s+Off|Hardware\s+Off') {
                $nicNow = [System.Net.NetworkInformation.NetworkInterface]::GetAllNetworkInterfaces() | Where-Object { $_.Name -eq $ifaceName } | Select-Object -First 1
                if ($nicNow) { return $true }
            }
        } catch {}
        Start-Sleep -Milliseconds 200
    }
    return $false
}

# Wait until Windows Radio Management (RmSvc) has re-registered the restarted Wi-Fi radio as On,
# plus a short settle for icssvc/WFD so StartTetheringAsync succeeds on the first try (zero WiFiDeviceOff).
function Wait-WifiRadioReady([int]$maxWaitMs = 10000, [int]$settleMs = 2000) {
    try {
        Add-Type -AssemblyName System.Runtime.WindowsRuntime -ErrorAction SilentlyContinue
        $null = [Windows.Devices.Radios.Radio, Windows.Devices.Radios, ContentType = WindowsRuntime]
        $asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
            $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
        })[0].MakeGenericMethod([System.Collections.Generic.IReadOnlyList[Windows.Devices.Radios.Radio]])
        $sw = [Diagnostics.Stopwatch]::StartNew()
        while ($sw.ElapsedMilliseconds -lt $maxWaitMs) {
            try {
                $t = $asTask.Invoke($null, @([Windows.Devices.Radios.Radio]::GetRadiosAsync()))
                if ($t.Wait(3000)) {
                    $wr = $t.Result | Where-Object { $_.Kind -eq 'WiFi' } | Select-Object -First 1
                    if ($wr -and $wr.State -eq 'On') {
                        if ($settleMs -gt 0) { Start-Sleep -Milliseconds $settleMs }
                        return $true
                    }
                }
            } catch {}
            Start-Sleep -Milliseconds 250
        }
    } catch {
        Start-Sleep -Milliseconds 2500
    }
    return $false
}

# List of all registry keys we may inspect/modify across Intel, Realtek, Qualcomm, MediaTek, Broadcom & NDIS
$trackedRegNames = @(
    '*PacketCoalescing', 'PacketCoalescing',
    '*WdiRscIPv4', '*WdiRscIPv6', '*RscIPv4', '*RscIPv6',
    'ThroughputBoosterEnabled',
    'MIMOPowerSaveMode', 'SMPS',
    'RoamAggressiveness', 'RoamingAggressiveness', 'RoamTendency',
    'ChannelWidth24', 'BW2040',
    'CtsToItself',
    'WirelessMode', 'IEEE11nMode', 'RoamingPreferredBandType', 'PreferredBand',
    'SkipOverDtimEnable', 'LprxEnable', '*MiracastSupported', 'PanEnabled',
    'bLeisurePs', 'bFwCtrlPwrOff', 'IpsLevel', 'LpsLevel',
    'PowerSaveMode', 'psmode',
    'ScanWhenAssociated', 'GlobalBgScanBlocking', 'PnPCapabilities'
)

function Test-HotspotActiveForScan([string]$bFile) {
    $hsPath = Join-Path (Split-Path $bFile -Parent) 'pc_hotspot_state.json'
    if (Test-Path $hsPath) {
        try {
            $hs = Get-Content $hsPath -Raw | ConvertFrom-Json
            if ($hs -and $hs.Active -eq $true) { return $true }
        } catch {}
    }
    return $false
}

if ($Mode -eq 'UnlockScan') {
    $backup = $null
    if (Test-Path $BackupFile) {
        try { $backup = Get-Content $BackupFile -Raw | ConvertFrom-Json } catch {}
    }
    if (-not $backup -or $backup.Active -ne $true) {
        Write-Host "SCAN_LOCK: SKIPPED (Low-Latency Wi-Fi is OFF)" -ForegroundColor DarkGray
        exit 0
    }
    Step "Temporarily unlock Wi-Fi scanning (autoconfig enabled=yes) on '$iface' while keeping Low-Latency driver/power tweaks active" {
        netsh wlan set autoconfig enabled=yes interface="$iface" | Out-Null
    }
    Write-Host "SCAN_LOCK: UNLOCKED ($iface)" -ForegroundColor Yellow
    exit 0
}

if ($Mode -eq 'LockScan') {
    $backup = $null
    if (Test-Path $BackupFile) {
        try { $backup = Get-Content $BackupFile -Raw | ConvertFrom-Json } catch {}
    }
    if (-not $backup -or $backup.Active -ne $true) {
        Write-Host "SCAN_LOCK: SKIPPED (Low-Latency Wi-Fi is OFF)" -ForegroundColor DarkGray
        exit 0
    }
    $isHsActive = Test-HotspotActiveForScan $BackupFile
    $curConn = Get-WlanConnectionInfo $iface
    if (-not $isHsActive -and $curConn.State -ne 'connected') {
        $targetSsid = if ($Ssid) { $Ssid } elseif ($backup.ConnectedSsid) { $backup.ConnectedSsid } else { '' }
        $targetProf = if ($Ssid) { $Ssid } elseif ($backup.ConnectedProfile) { $backup.ConnectedProfile } else { $targetSsid }
        if ($targetProf) {
            Step "Wi-Fi is disconnected; reconnecting '$iface' to '$targetProf' before locking scan" {
                netsh wlan set autoconfig enabled=yes interface="$iface" | Out-Null
                netsh wlan set profileparameter name="$targetProf" connectionmode=auto cost=Fixed | Out-Null
                netsh wlan set profileorder name="$targetProf" interface="$iface" priority=1 | Out-Null
                if ($targetSsid) {
                    netsh wlan connect name="$targetProf" ssid="$targetSsid" interface="$iface" | Out-Null
                } else {
                    netsh wlan connect name="$targetProf" interface="$iface" | Out-Null
                }
            }
            for ($i = 0; $i -lt 16; $i++) {
                Start-Sleep -Milliseconds 500
                $curConn = Get-WlanConnectionInfo $iface
                if ($curConn.State -eq 'connected') { break }
                if ($i -eq 7) {
                    if ($targetSsid) {
                        netsh wlan connect name="$targetProf" ssid="$targetSsid" interface="$iface" | Out-Null
                    } else {
                        netsh wlan connect name="$targetProf" interface="$iface" | Out-Null
                    }
                }
            }
        }
        $curConn = Get-WlanConnectionInfo $iface
        if ($curConn.State -ne 'connected') {
            Step "Keeping Wi-Fi autoconfig enabled=yes on '$iface' because Wi-Fi is still disconnected" {
                netsh wlan set autoconfig enabled=yes interface="$iface" | Out-Null
            }
            Write-Host "SCAN_LOCK: ABORTED ($iface | Wi-Fi not connected; leaving autoconfig=yes)" -ForegroundColor Yellow
            exit 1
        }
    }
    $lockSsid = if ($curConn.Ssid) { $curConn.Ssid } else { $Ssid }
    $lockProf = if ($curConn.Profile) { $curConn.Profile } else { $lockSsid }
    if ($curConn.State -eq 'connected' -and $lockProf) {
        Step "Pin profile '$lockProf' (priority=1, connectionmode=auto) on '$iface'" {
            netsh wlan set profileparameter name="$lockProf" connectionmode=auto cost=Fixed | Out-Null
            netsh wlan set profileorder name="$lockProf" interface="$iface" priority=1 | Out-Null
        }
        try {
            $backup | Add-Member -NotePropertyName 'ConnectedSsid' -NotePropertyValue $lockSsid -Force
            $backup | Add-Member -NotePropertyName 'ConnectedProfile' -NotePropertyValue $lockProf -Force
            $backup | ConvertTo-Json -Depth 6 | Set-Content -Path $BackupFile -Encoding UTF8
        } catch {}
    }
    $skipLock = $false
    if ($backup.DisabledOptions -and ($backup.DisabledOptions -contains 'wlan_autoconfig_lock')) {
        $skipLock = $true
    }
    if (-not $skipLock) {
        Step "Re-lock Wi-Fi scanning (autoconfig enabled=no) on '$iface'" {
            netsh wlan set autoconfig enabled=no interface="$iface" | Out-Null
        }
        $lockLabel = if ($isHsActive -and -not $lockSsid) { 'PC Mobile Hotspot' } else { $lockSsid }
        Write-Host "SCAN_LOCK: LOCKED ($iface | SSID=$lockLabel)" -ForegroundColor Green
    } else {
        Write-Host "SCAN_LOCK: SKIPPED ($iface | wlan_autoconfig_lock disabled)" -ForegroundColor DarkGray
    }
    exit 0
}

if ($Mode -eq 'Reconnect') {
    $backup = $null
    if (Test-Path $BackupFile) {
        try { $backup = Get-Content $BackupFile -Raw | ConvertFrom-Json } catch {}
    }
    if (-not $backup -or $backup.Active -ne $true) {
        Write-Host "RECONNECT_STATUS: SKIPPED (Low-Latency Wi-Fi is OFF)" -ForegroundColor DarkGray
        exit 0
    }
    if (Test-HotspotActiveForScan $BackupFile) {
        Write-Host "RECONNECT_STATUS: SKIPPED (PC Mobile Hotspot is active)" -ForegroundColor Cyan
        exit 0
    }
    $targetSsid = if ($Ssid) { $Ssid } elseif ($backup.ConnectedSsid) { $backup.ConnectedSsid } else { '' }
    $targetProf = if ($Ssid) { $Ssid } elseif ($backup.ConnectedProfile) { $backup.ConnectedProfile } else { $targetSsid }
    if (-not $targetSsid) {
        $curNow = Get-WlanConnectionInfo $iface
        $targetSsid = $curNow.Ssid
        $targetProf = $curNow.Profile
    }
    if (-not $targetSsid) {
        Write-Host "[ERROR] No locked target SSID found to reconnect to. Use 'Unlock Wi-Fi Scan (20s)' to connect manually." -ForegroundColor Red
        Write-Host "RECONNECT_STATUS: FAILED"
        exit 1
    }

    Step "Temporarily enable autoconfig on '$iface' to reconnect to '$targetSsid'" {
        netsh wlan set autoconfig enabled=yes interface="$iface" | Out-Null
    }
    Step "Connect '$iface' to '$targetSsid' (Profile: '$targetProf')" {
        netsh wlan set profileparameter name="$targetProf" connectionmode=auto | Out-Null
        netsh wlan set profileorder name="$targetProf" interface="$iface" priority=1 | Out-Null
        netsh wlan connect name="$targetProf" ssid="$targetSsid" interface="$iface" | Out-Null
    }

    $reconnected = $false
    for ($i = 0; $i -lt 20; $i++) {
        Start-Sleep -Milliseconds 500
        $c = Get-WlanConnectionInfo $iface
        if ($c.State -eq 'connected') {
            if ($c.Ssid -eq $targetSsid -or $c.Profile -eq $targetProf) {
                $reconnected = $true
                break
            } elseif ($c.Ssid) {
                netsh wlan disconnect interface="$iface" | Out-Null
                Start-Sleep -Milliseconds 300
                netsh wlan connect name="$targetProf" ssid="$targetSsid" interface="$iface" | Out-Null
            }
        } elseif ($i -eq 8) {
            netsh wlan connect name="$targetProf" ssid="$targetSsid" interface="$iface" | Out-Null
        }
    }

    $shouldRelock = -not (Test-HotspotActiveForScan $BackupFile)
    if ($backup.DisabledOptions -and ($backup.DisabledOptions -contains 'wlan_autoconfig_lock')) {
        $shouldRelock = $false
    }
    if ($shouldRelock) {
        Step "Re-lock '$iface' background scanning (autoconfig enabled=no)" {
            netsh wlan set autoconfig enabled=no interface="$iface" | Out-Null
        }
    }

    if ($reconnected) {
        Write-Host "RECONNECT_STATUS: CONNECTED ($targetSsid)" -ForegroundColor Green
        exit 0
    } else {
        Write-Host "[WARN] Could not reconnect '$iface' to '$targetSsid' within 10s (scan re-locked). Use 'Unlock Wi-Fi Scan (20s)' to select manually." -ForegroundColor Yellow
        Write-Host "RECONNECT_STATUS: FAILED ($targetSsid)"
        exit 1
    }
}

if ($Mode -eq 'Apply') {
    $pcHotspotActive = [bool]$HotspotHostMode
    if (-not $pcHotspotActive -and (Test-Path $hotspotStateFile)) {
        try {
            $hsState = Get-Content $hotspotStateFile -Raw | ConvertFrom-Json
            if ($hsState -and $hsState.Active -eq $true) { $pcHotspotActive = $true }
        } catch {}
    }
    if (-not $pcHotspotActive) {
        try {
            Add-Type -AssemblyName System.Runtime.WindowsRuntime
            $null = [Windows.Networking.Connectivity.NetworkInformation, Windows.Networking.Connectivity, ContentType = WindowsRuntime]
            $null = [Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager, Windows.Networking.NetworkOperators, ContentType = WindowsRuntime]
            $inetP = [Windows.Networking.Connectivity.NetworkInformation]::GetInternetConnectionProfile()
            if ($inetP) {
                $tmCheck = [Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager]::CreateFromConnectionProfile($inetP)
                if ($tmCheck -and $tmCheck.TetheringOperationalState -eq 'On') { $pcHotspotActive = $true }
            }
        } catch {}
    }

    # 1. Read the current Wi-Fi connection FIRST before touching autoconfig or restarting anything!
    $initialConn = Get-WlanConnectionInfo $iface
    $targetSsid = if ($Ssid) { $Ssid } else { $initialConn.Ssid }
    $targetProfile = if ($initialConn.Profile) { $initialConn.Profile } else { $targetSsid }
    $currentBand = $initialConn.Band
    # When PC Mobile Hotspot is active (unless caller explicitly pinned a client -Ssid),
    # operate in pure Hotspot host mode so a stale client association (e.g. vanished ESP SoftAP
    # right after switching ESP to STA mode) cannot cause a false rollback on adapter reload.
    $hasClientSsid = ($initialConn.State -eq 'connected' -and [bool]$targetSsid)
    if ($pcHotspotActive -and -not $Ssid) {
        if ($hasClientSsid) {
            Write-Host "  [INFO] PC Mobile Hotspot is active; ignoring stale client Wi-Fi SSID '$targetSsid' during Low-Latency apply." -ForegroundColor Cyan
        }
        $hasClientSsid = $false
        $targetSsid = ''
        $targetProfile = ''
    }

    if (-not $hasClientSsid -and -not $pcHotspotActive) {
        Write-Host "[ERROR] Wi-Fi is not currently connected to any network (State: $($initialConn.State))." -ForegroundColor Red
        Write-Host "        Please connect to your ESP Wi-Fi hotspot first, or turn ON PC Hotspot, then enable Low-Latency Wi-Fi." -ForegroundColor Red
        Write-Host "FINAL_STATE: INACTIVE"
        exit 1
    }

    if ($hasClientSsid) {
        Write-Host "Locked Target Wi-Fi SSID: '$targetSsid' (Profile: '$targetProfile', Band: $currentBand)" -ForegroundColor Cyan
    } else {
        $currentBand = '2.4 GHz'
        Write-Host "PC Mobile Hotspot is ACTIVE - applying Low-Latency Wi-Fi profile in Hotspot host mode." -ForegroundColor Cyan
    }

    # Detect original connection mode (auto vs manual) of the target profile so we can restore it later
    $origConnMode = 'auto'
    if ($hasClientSsid -and $targetProfile) {
        $profDump = (netsh wlan show profile name="$targetProfile") -join "`n"
        if ($profDump -match 'Connection mode\s*:\s*Connect manually') {
            $origConnMode = 'manual'
        }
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
            $curBindMap = Get-AdapterBindingsFast $targetGuid $iface @('ms_tcpip6', 'ms_lltdio', 'ms_rspndr')
            foreach ($comp in @('ms_tcpip6', 'ms_lltdio', 'ms_rspndr')) {
                if ($curBindMap.ContainsKey($comp)) { $bindingsSnapshot[$comp] = [bool]$curBindMap[$comp] }
            }
        }

        $svcMap = @{}
        foreach ($sObj in (Get-Service -Name 'lfsvc','wcncsvc','ZeroConfigService','SSDPSRV','upnphost' -ErrorAction SilentlyContinue)) {
            $svcMap[$sObj.Name.ToLower()] = $sObj
        }
        $lfSvcObj = $svcMap['lfsvc']
        $wcnSvcObj = $svcMap['wcncsvc']
        $zeroCfgObj = $svcMap['zeroconfigservice']
        $ssdpSvcObj = $svcMap['ssdpsrv']
        $upnpSvcObj = $svcMap['upnphost']
        $ncsiProps = Get-ItemProperty $ncsiKey -ErrorAction SilentlyContinue
        $mmcssProps = Get-ItemProperty $mmcssKey -ErrorAction SilentlyContinue
        $wlanPwr = Get-PowerCfgIndices '19cbb8fa-5279-450e-9fac-8a3d5fedd0c1' '12bbebe6-58d6-4636-95bb-3217ef867c1a' 0 2
        $aspmPwr = Get-PowerCfgIndices '501a4d13-42af-4429-9fd1-a8218c268e20' 'ee12f906-d277-404b-b6da-e5fa1a576df5' 1 2
        $origPcf = try { (Get-NetOffloadGlobalSetting -ErrorAction SilentlyContinue).PacketCoalescingFilter.ToString() } catch { 'Enabled' }
        $wfdPowerSnap = @{}
        if ($existingBackup -and $existingBackup.Active -and $existingBackup.WfdPowerSnapshot) {
            foreach ($wp in $existingBackup.WfdPowerSnapshot.PSObject.Properties) {
                $wfdPowerSnap[$wp.Name] = $wp.Value
            }
        } else {
            Get-ChildItem 'HKLM:\SYSTEM\CurrentControlSet\Control\Class\{4d36e972-e325-11ce-bfc1-08002be10318}' -ErrorAction SilentlyContinue | ForEach-Object {
                try {
                    $pObj = Get-ItemProperty $_.PSPath -Name 'MatchingDeviceId','DriverDesc','PnPCapabilities' -ErrorAction SilentlyContinue
                    $isWfd = $pObj -and (($pObj.MatchingDeviceId -match 'vwifimp_wfd') -or ($pObj.DriverDesc -match 'Wi-Fi Direct Virtual Adapter'))
                    if ($isWfd) {
                        $hasPnp = ($null -ne $pObj.PnPCapabilities)
                        $wfdPowerSnap[$_.PSPath] = @{ Exists = $hasPnp; Value = $(if ($hasPnp) { [int]$pObj.PnPCapabilities } else { $null }) }
                    }
                } catch {}
            }
        }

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
            PacketCoalescingFilter   = if ($existingBackup -and $existingBackup.Active -and $existingBackup.PacketCoalescingFilter) { [string]$existingBackup.PacketCoalescingFilter } else { $origPcf }
            WfdPowerSnapshot         = $wfdPowerSnap
            LfsvcRunning             = if ($existingBackup -and $existingBackup.Active) { [bool]$existingBackup.LfsvcRunning } elseif ($lfSvcObj) { $lfSvcObj.Status -eq 'Running' } else { $false }
            LfsvcStartType           = if ($existingBackup -and $existingBackup.Active -and $existingBackup.LfsvcStartType) { [string]$existingBackup.LfsvcStartType } elseif ($lfSvcObj) { [string]$lfSvcObj.StartType } else { 'Manual' }
            WcncsvcRunning           = if ($existingBackup -and $existingBackup.Active) { [bool]$existingBackup.WcncsvcRunning } elseif ($wcnSvcObj) { $wcnSvcObj.Status -eq 'Running' } else { $false }
            WcncsvcStartType         = if ($existingBackup -and $existingBackup.Active -and $existingBackup.WcncsvcStartType) { [string]$existingBackup.WcncsvcStartType } elseif ($wcnSvcObj) { [string]$wcnSvcObj.StartType } else { 'Manual' }
            ZeroConfigRunning        = if ($existingBackup -and $existingBackup.Active -and $null -ne $existingBackup.ZeroConfigRunning) { [bool]$existingBackup.ZeroConfigRunning } elseif ($zeroCfgObj) { $zeroCfgObj.Status -eq 'Running' } else { $false }
            ZeroConfigStartType      = if ($existingBackup -and $existingBackup.Active -and $existingBackup.ZeroConfigStartType) { [string]$existingBackup.ZeroConfigStartType } elseif ($zeroCfgObj) { [string]$zeroCfgObj.StartType } else { 'Automatic' }
            SsdpRunning              = if ($existingBackup -and $existingBackup.Active -and $null -ne $existingBackup.SsdpRunning) { [bool]$existingBackup.SsdpRunning } elseif ($ssdpSvcObj) { $ssdpSvcObj.Status -eq 'Running' } else { $false }
            SsdpStartType            = if ($existingBackup -and $existingBackup.Active -and $existingBackup.SsdpStartType) { [string]$existingBackup.SsdpStartType } elseif ($ssdpSvcObj) { [string]$ssdpSvcObj.StartType } else { 'Manual' }
            UpnpRunning              = if ($existingBackup -and $existingBackup.Active -and $null -ne $existingBackup.UpnpRunning) { [bool]$existingBackup.UpnpRunning } elseif ($upnpSvcObj) { $upnpSvcObj.Status -eq 'Running' } else { $false }
            NcsiEnableActiveProbing  = if ($existingBackup -and $existingBackup.Active -and $null -ne $existingBackup.NcsiEnableActiveProbing) { $existingBackup.NcsiEnableActiveProbing } elseif ($ncsiProps -and $null -ne $ncsiProps.EnableActiveProbing) { $ncsiProps.EnableActiveProbing } else { 1 }
            NetworkThrottlingIndex   = if ($existingBackup -and $existingBackup.Active -and $null -ne $existingBackup.NetworkThrottlingIndex) { $existingBackup.NetworkThrottlingIndex } elseif ($mmcssProps -and $null -ne $mmcssProps.NetworkThrottlingIndex) { $mmcssProps.NetworkThrottlingIndex } else { 10 }
            SystemResponsiveness     = if ($existingBackup -and $existingBackup.Active -and $null -ne $existingBackup.SystemResponsiveness) { $existingBackup.SystemResponsiveness } elseif ($mmcssProps -and $null -ne $mmcssProps.SystemResponsiveness) { $mmcssProps.SystemResponsiveness } else { 20 }
            WlanPowerAc              = if ($existingBackup -and $existingBackup.Active -and $null -ne $existingBackup.WlanPowerAc) { [int]$existingBackup.WlanPowerAc } else { [int]$wlanPwr.AC }
            WlanPowerDc              = if ($existingBackup -and $existingBackup.Active -and $null -ne $existingBackup.WlanPowerDc) { [int]$existingBackup.WlanPowerDc } else { [int]$wlanPwr.DC }
            AspmPowerAc              = if ($existingBackup -and $existingBackup.Active -and $null -ne $existingBackup.AspmPowerAc) { [int]$existingBackup.AspmPowerAc } else { [int]$aspmPwr.AC }
            AspmPowerDc              = if ($existingBackup -and $existingBackup.Active -and $null -ne $existingBackup.AspmPowerDc) { [int]$existingBackup.AspmPowerDc } else { [int]$aspmPwr.DC }
        }
        $backupData | ConvertTo-Json -Depth 6 | Set-Content -Path $BackupFile -Encoding UTF8
    }

    Write-Host "`n[Phase 1/5] Wi-Fi Direct Virtual Adapters & Background Scan Services..." -ForegroundColor White
    if ($pcHotspotActive) {
        Write-Host "  [PROTECT] Wi-Fi Direct Virtual Adapters kept active for PC Mobile Hotspot" -ForegroundColor Cyan
        Set-OptResult 'wifi_direct' 'Protected (Hotspot)'
    } elseif (Test-OptEnabled 'wifi_direct') {
        $wfdAll = @()
        $usedFastWfd = $false
        if (Ensure-BridgeWinNetHelper) {
            try {
                $wfdAll = @([WirelessBridgeNet.DeviceControl]::FindNetDevices('vwifimp_wfd', 'Wi-Fi Direct Virtual Adapter', $true))
                $usedFastWfd = $true
            } catch {}
        }
        if (-not $usedFastWfd) {
            $wfdAll = @(Get-PnpDevice -Class Net -ErrorAction SilentlyContinue | Where-Object {
                (($_.HardwareID -join ',') -match 'vwifimp_wfd') -or ($_.FriendlyName -match 'Wi-Fi Direct Virtual Adapter')
            })
        }
        if ($wfdAll.Count -eq 0) {
            Set-OptResult 'wifi_direct' 'Not supported'
        } else {
            $wfdOk = if ($usedFastWfd) { @($wfdAll | Where-Object { $_.IsOk }) } else { @($wfdAll | Where-Object { $_.Status -eq 'OK' }) }
            if ($wfdOk.Count -gt 0) {
                Step "Disable Microsoft Wi-Fi Direct Virtual Adapters (stops 100ms P2P social-channel scans)" {
                    foreach ($wDev in $wfdOk) {
                        if ($usedFastWfd) {
                            [WirelessBridgeNet.DeviceControl]::SetDeviceState($wDev.InstanceId, $false) | Out-Null
                        } else {
                            Disable-PnpDevice -InstanceId $wDev.InstanceId -Confirm:$false -ErrorAction SilentlyContinue | Out-Null
                        }
                    }
                }
                Set-OptResult 'wifi_direct' 'Applied'
            } else {
                Set-OptResult 'wifi_direct' 'Already set'
            }
        }
    } else {
        Write-Host "  [SKIP] Wi-Fi Direct Virtual Adapters (disabled by user)" -ForegroundColor DarkGray
        Set-OptResult 'wifi_direct' 'Skipped (OFF)'
    }

    if (Test-OptEnabled 'bg_services') {
        $lfObj = Get-Service -Name 'lfsvc' -ErrorAction SilentlyContinue
        $wcObj = Get-Service -Name 'wcncsvc' -ErrorAction SilentlyContinue
        $zcObj = Get-Service -Name 'ZeroConfigService' -ErrorAction SilentlyContinue
        $ssdpObj = Get-Service -Name 'SSDPSRV' -ErrorAction SilentlyContinue
        if (-not $lfObj -and -not $wcObj -and -not $zcObj -and -not $ssdpObj) {
            Set-OptResult 'bg_services' 'Not supported'
        } else {
            $needStop = ($lfObj -and ($lfObj.Status -eq 'Running' -or $lfObj.StartType -ne 'Disabled')) -or
                        ($wcObj -and ($wcObj.Status -eq 'Running' -or $wcObj.StartType -ne 'Disabled')) -or
                        ($zcObj -and ($zcObj.Status -eq 'Running' -or $zcObj.StartType -ne 'Disabled')) -or
                        ($ssdpObj -and ($ssdpObj.Status -eq 'Running' -or $ssdpObj.StartType -ne 'Disabled'))
            if ($needStop) {
                if ($lfObj -and ($lfObj.Status -eq 'Running' -or $lfObj.StartType -ne 'Disabled')) {
                    Step "Stop & temporarily disable Windows Geolocation Service 'lfsvc' (prevents Trigger-Start BSSID scans)" {
                        Set-Service -Name 'lfsvc' -StartupType Disabled -ErrorAction SilentlyContinue
                        Stop-Service -Name 'lfsvc' -Force -ErrorAction SilentlyContinue
                    }
                }
                if ($wcObj -and ($wcObj.Status -eq 'Running' -or $wcObj.StartType -ne 'Disabled')) {
                    Step "Stop & temporarily disable Windows Connect Now 'wcncsvc' (stops WCN/WPS discovery scans)" {
                        Set-Service -Name 'wcncsvc' -StartupType Disabled -ErrorAction SilentlyContinue
                        Stop-Service -Name 'wcncsvc' -Force -ErrorAction SilentlyContinue
                    }
                }
                if ($zcObj -and ($zcObj.Status -eq 'Running' -or $zcObj.StartType -ne 'Disabled')) {
                    Step "Stop & temporarily disable Intel PROSet 'ZeroConfigService' (stops private driver scans)" {
                        Set-Service -Name 'ZeroConfigService' -StartupType Disabled -ErrorAction SilentlyContinue
                        Stop-Service -Name 'ZeroConfigService' -Force -ErrorAction SilentlyContinue
                    }
                }
                if ($ssdpObj -and ($ssdpObj.Status -eq 'Running' -or $ssdpObj.StartType -ne 'Disabled')) {
                    Step "Stop & temporarily disable SSDP Discovery 'SSDPSRV' (stops 239.255.255.250 multicast bursts reflected by ESP SoftAP)" {
                        Set-Service -Name 'SSDPSRV' -StartupType Disabled -ErrorAction SilentlyContinue
                        Stop-Service -Name 'SSDPSRV' -Force -ErrorAction SilentlyContinue
                    }
                }
                Set-OptResult 'bg_services' 'Applied'
            } else {
                Set-OptResult 'bg_services' 'Already set'
            }
        }
    } else {
        Write-Host "  [SKIP] Background scan/discovery services 'lfsvc'/'wcncsvc'/'ZeroConfigService'/'SSDPSRV' (disabled by user)" -ForegroundColor DarkGray
        Set-OptResult 'bg_services' 'Skipped (OFF)'
    }

    Write-Host "`n[Phase 2/5] Locking Hardware Driver Properties (Multi-Vendor Low-Latency Profile)..." -ForegroundColor White
    $needsAdapterRestart = $false
    $regPath = if ($driverRegKey) { $driverRegKey.PSPath } else { $null }
    $regItem = if ($regPath) { Get-Item $regPath -ErrorAction SilentlyContinue } else { $null }
    $regProps = if ($regPath) { Get-ItemProperty $regPath -ErrorAction SilentlyContinue } else { $null }
    $driverPropCacheFile = Join-Path (Split-Path $BackupFile -Parent) 'driver_prop_cache.json'
    $advProps = Get-AdvPropsCached $iface $targetGuid $regPath $regProps $regItem $driverPropCacheFile

    function Set-GenericAdvProp([string]$keywordPattern, [string]$displayPattern, [string[]]$preferredDisplayVals, [string[]]$preferredRegVals) {
        # Match exact RegistryKeyword FIRST before falling back to DisplayName so e.g.
        # '^WirelessMode$' never accidentally matches 'IEEE11nMode' ("802.11n/ac Wireless Mode").
        $prop = $null
        if ($keywordPattern) {
            $prop = $advProps | Where-Object { $_.RegistryKeyword -match $keywordPattern } | Select-Object -First 1
        }
        if (-not $prop -and $displayPattern) {
            $prop = $advProps | Where-Object { $_.DisplayName -match $displayPattern } | Select-Object -First 1
        }
        if (-not $prop) { return 'Not supported' }

        $hintKind = if ($prop.PSObject.Properties['ValueKind']) { [string]$prop.ValueKind } else { '' }
        foreach ($dv in $preferredDisplayVals) {
            $matchVal = $prop.ValidDisplayValues | Where-Object { $_ -match $dv } | Select-Object -First 1
            if ($matchVal) {
                $status = 'Already set'
                if ($prop.DisplayValue -ne $matchVal) {
                    $wroteDirect = $false
                    if ($regPath -and $prop.ValidDisplayValues -and $prop.ValidRegistryValues -and ($prop.ValidDisplayValues.Count -eq $prop.ValidRegistryValues.Count)) {
                        $idx = [Array]::IndexOf($prop.ValidDisplayValues, $matchVal)
                        if ($idx -ge 0) {
                            $mappedReg = [string]$prop.ValidRegistryValues[$idx]
                            Set-DriverRegValueSafe $regPath $regItem $prop.RegistryKeyword $mappedReg $hintKind
                            $wroteDirect = $true
                        }
                    }
                    if (-not $wroteDirect) {
                        Set-NetAdapterAdvancedProperty -Name $iface -RegistryKeyword $prop.RegistryKeyword -DisplayValue $matchVal -NoRestart -ErrorAction SilentlyContinue
                    }
                    $script:needsAdapterRestart = $true
                    $status = 'Applied'
                }
                Write-Host "  [OK]   $($prop.DisplayName) ($($prop.RegistryKeyword)) -> $matchVal ($status)" -ForegroundColor Green
                return $status
            }
        }
        foreach ($rv in $preferredRegVals) {
            if ($prop.ValidRegistryValues -contains $rv) {
                $status = 'Already set'
                if (($prop.RegistryValue -join '') -ine $rv) {
                    if ($regPath) {
                        Set-DriverRegValueSafe $regPath $regItem $prop.RegistryKeyword $rv $hintKind
                    } else {
                        Set-NetAdapterAdvancedProperty -Name $iface -RegistryKeyword $prop.RegistryKeyword -RegistryValue $rv -NoRestart -ErrorAction SilentlyContinue
                    }
                    $script:needsAdapterRestart = $true
                    $status = 'Applied'
                }
                Write-Host "  [OK]   $($prop.DisplayName) ($($prop.RegistryKeyword)) -> $rv ($status)" -ForegroundColor Green
                return $status
            }
        }
        return 'Not supported'
    }

    # 1. Packet Coalescing & RSC -> Disabled
    if (Test-OptEnabled 'packet_coalescing') {
        $stList = @()
        $stList += (Set-GenericAdvProp '^\*?PacketCoalescing$' 'Packet Coalescing' @('^Disabled$', '^Off$') @('0'))
        if ($regPath -and $regProps) {
            $coalesceKeys = @{
                '*PacketCoalescing' = '0'
                '*WdiRscIPv4'       = 0
                '*WdiRscIPv6'       = 0
                '*RscIPv4'          = 0
                '*RscIPv6'          = 0
            }
            foreach ($kv in $coalesceKeys.GetEnumerator()) {
                $kName = $kv.Key
                if ($null -ne $regProps.$kName) {
                    if ([string]$regProps.$kName -ne [string]$kv.Value) {
                        Set-ItemProperty -Path $regPath -Name $kName -Value $kv.Value -ErrorAction SilentlyContinue
                        $script:needsAdapterRestart = $true
                        $stList += 'Applied'
                    } else {
                        $stList += 'Already set'
                    }
                }
            }
        }
        try {
            $curPcf = (Get-NetOffloadGlobalSetting -ErrorAction SilentlyContinue).PacketCoalescingFilter.ToString()
            if ($curPcf -ne 'Disabled') {
                Set-NetOffloadGlobalSetting -PacketCoalescingFilter Disabled -ErrorAction SilentlyContinue
                $stList += 'Applied'
            } else {
                $stList += 'Already set'
            }
        } catch {}
        Set-OptResult 'packet_coalescing' (Merge-OptStatus $stList)
    } else {
        Write-Host "  [SKIP] Packet Coalescing & RSC (disabled by user)" -ForegroundColor DarkGray
        Set-OptResult 'packet_coalescing' 'Skipped (OFF)'
    }

    # 2. Throughput Booster -> Disabled
    if (Test-OptEnabled 'throughput_booster') {
        $stList = @()
        $stList += (Set-GenericAdvProp '^ThroughputBoosterEnabled$' 'Throughput Booster|Frame Aggregation' @('^Disabled$', '^Off$') @('0'))
        if ($regPath -and $regProps -and ($null -ne $regProps.ThroughputBoosterEnabled)) {
            if ([string]$regProps.ThroughputBoosterEnabled -ne '0') {
                Set-ItemProperty -Path $regPath -Name 'ThroughputBoosterEnabled' -Value '0' -ErrorAction SilentlyContinue
                $script:needsAdapterRestart = $true
                $stList += 'Applied'
            } else {
                $stList += 'Already set'
            }
        }
        Set-OptResult 'throughput_booster' (Merge-OptStatus $stList)
    } else {
        Write-Host "  [SKIP] Throughput Booster / Frame Aggregation (disabled by user)" -ForegroundColor DarkGray
        Set-OptResult 'throughput_booster' 'Skipped (OFF)'
    }

    # 3. MIMO Power Save Mode -> No SMPS / Disabled
    if (Test-OptEnabled 'mimo_power_save') {
        $st = Set-GenericAdvProp '^MIMOPowerSaveMode$|^SMPS$' 'MIMO Power Save' @('No SMPS', '^Disabled$') @('3', '0')
        Set-OptResult 'mimo_power_save' $st
    } else {
        Write-Host "  [SKIP] MIMO Power Save (disabled by user)" -ForegroundColor DarkGray
        Set-OptResult 'mimo_power_save' 'Skipped (OFF)'
    }

    # 4. Roaming Aggressiveness -> Lowest / Disabled
    if (Test-OptEnabled 'roaming_aggressiveness') {
        $st = Set-GenericAdvProp '^Roam(ing)?Aggressiveness$|^RoamTendency$' 'Roam.*Aggressiveness|Roam.*Sensitivity|Roam.*Tendency' @('Lowest', '^Disabled$', '^1\.') @('0', '1')
        Set-OptResult 'roaming_aggressiveness' $st
    } else {
        Write-Host "  [SKIP] Roaming Aggressiveness (disabled by user)" -ForegroundColor DarkGray
        Set-OptResult 'roaming_aggressiveness' 'Skipped (OFF)'
    }

    # 5. 2.4GHz Channel Width -> 20 MHz Only (stops 802.11n 20/40MHz periodic OBSS scans)
    if (Test-OptEnabled 'channel_width_20mhz') {
        $st = Set-GenericAdvProp '^ChannelWidth24$|^BW2040$' 'Channel Width.*2\.4|20/40.*Coexistence' @('20\s*MHz', '^Disabled$') @('0')
        Set-OptResult 'channel_width_20mhz' $st
    } else {
        Write-Host "  [SKIP] 2.4 GHz Channel Width 20 MHz (disabled by user)" -ForegroundColor DarkGray
        Set-OptResult 'channel_width_20mhz' 'Skipped (OFF)'
    }

    # 6. Lock Dual-Band adapter to 2.4GHz when connected on 2.4GHz
    #    IMPORTANT: Set IEEE11nMode (802.11n) BEFORE WirelessMode (2.4GHz b/g) so Intel drivers
    #    don't reject disabling 5GHz while 802.11ac is active, and reinforce WirelessMode in registry.
    if (Test-OptEnabled 'lock_24ghz_band') {
        if ($currentBand -eq '2.4 GHz') {
            $stList = @()
            $isIntelAdapter = ($driverDesc -match 'Intel')
            $wmRegFallbacks = if ($isIntelAdapter) { @('32') } else { @() }
            $stList += (Set-GenericAdvProp '^IEEE11nMode$' '802\.11n/ac|HT Mode' @('^802\.11n$') @('1'))
            $stList += (Set-GenericAdvProp '^WirelessMode$' '802\.11a/b/g Wireless Mode|Wireless Mode' @('2\.4GHz 802\.11b/g$', '2\.4GHz') $wmRegFallbacks)
            $stList += (Set-GenericAdvProp '^RoamingPreferredBandType$|^PreferredBand$' 'Preferred Band' @('2\.4\s*GHz') @('1'))
            # Direct registry fallback for WirelessMode if WMI/CIM silently kept Dual Band (e.g. Intel AC-8260)
            $wmProp = $advProps | Where-Object { $_.RegistryKeyword -eq 'WirelessMode' } | Select-Object -First 1
            if ($wmProp -and $regPath) {
                $targetWmReg = $null
                if ($wmProp.ValidDisplayValues -and $wmProp.ValidRegistryValues) {
                    $pairCount = [Math]::Min($wmProp.ValidDisplayValues.Count, $wmProp.ValidRegistryValues.Count)
                    for ($wi = 0; $wi -lt $pairCount; $wi++) {
                        if ($wmProp.ValidDisplayValues[$wi] -match '2\.4GHz 802\.11b/g$') {
                            $targetWmReg = [string]$wmProp.ValidRegistryValues[$wi]
                            break
                        }
                    }
                }
                if (-not $targetWmReg -and $isIntelAdapter -and $wmProp.ValidRegistryValues -and ($wmProp.ValidRegistryValues -contains '32')) {
                    $targetWmReg = '32'
                }
                if ($targetWmReg) {
                    $curWmVal = (Get-ItemProperty -Path $regPath -Name 'WirelessMode' -ErrorAction SilentlyContinue).WirelessMode
                    if ([string]$curWmVal -ne $targetWmReg) {
                        Set-ItemProperty -Path $regPath -Name 'WirelessMode' -Value $targetWmReg -ErrorAction SilentlyContinue
                        $script:needsAdapterRestart = $true
                        $stList += 'Applied'
                        Write-Host "  [OK]   WirelessMode registry fallback -> $targetWmReg (2.4GHz b/g)" -ForegroundColor Green
                    }
                }
            }
            Set-OptResult 'lock_24ghz_band' (Merge-OptStatus $stList)
        } else {
            Set-OptResult 'lock_24ghz_band' 'Already set'
        }
    } else {
        Write-Host "  [SKIP] Lock Dual-Band adapter to 2.4 GHz (disabled by user)" -ForegroundColor DarkGray
        Set-OptResult 'lock_24ghz_band' 'Skipped (OFF)'
    }

    # 7. Apply low-level vendor driver uCode anti-sleep/anti-scan registry flags & CTS-to-self protection
    if (Test-OptEnabled 'vendor_driver_reg') {
        if ($regPath -and $regProps) {
            $stList = New-Object System.Collections.Generic.List[string]
            $ctsSt = Set-GenericAdvProp '^CtsToItself$' 'Mixed Mode Protection' @('CTS-to-self') @('1')
            if ($ctsSt) { $stList.Add($ctsSt) }
            Step "Apply low-level NDIS & vendor uCode anti-sleep/anti-scan registry parameters" {
                $vendorLowLatencyKeys = @{
                    'SkipOverDtimEnable'  = 0
                    'LprxEnable'          = 0
                    '*MiracastSupported'  = 0
                    'PanEnabled'          = 0
                    'bLeisurePs'          = 0
                    'bFwCtrlPwrOff'       = 0
                    'IpsLevel'            = 0
                    'LpsLevel'            = 0
                    'PowerSaveMode'       = 0
                    'psmode'              = 0
                }
                foreach ($kv in $vendorLowLatencyKeys.GetEnumerator()) {
                    $kName = $kv.Key
                    if ($null -ne $regProps.$kName) {
                        if ([string]$regProps.$kName -ne [string]$kv.Value) {
                            Set-DriverRegValueSafe $regPath $regItem $kName $kv.Value
                            $script:needsAdapterRestart = $true
                            $stList.Add('Applied')
                        } else {
                            $stList.Add('Already set')
                        }
                    }
                }
                if ($regProps.ScanWhenAssociated -ne 0) {
                    Set-ItemProperty -Path $regPath -Name 'ScanWhenAssociated' -Value 0 -Type DWord -ErrorAction SilentlyContinue
                    $script:needsAdapterRestart = $true
                    $stList.Add('Applied')
                } else {
                    $stList.Add('Already set')
                }
                if ($regProps.GlobalBgScanBlocking -ne 1) {
                    Set-ItemProperty -Path $regPath -Name 'GlobalBgScanBlocking' -Value 1 -Type DWord -ErrorAction SilentlyContinue
                    $script:needsAdapterRestart = $true
                    $stList.Add('Applied')
                } else {
                    $stList.Add('Already set')
                }
            }
            Set-OptResult 'vendor_driver_reg' (Merge-OptStatus $stList.ToArray())
        } else {
            Set-OptResult 'vendor_driver_reg' 'Not supported'
        }
    } else {
        Write-Host "  [SKIP] Vendor uCode anti-sleep/anti-scan registry flags (disabled by user)" -ForegroundColor DarkGray
        Set-OptResult 'vendor_driver_reg' 'Skipped (OFF)'
    }

    Write-Host "`n[Phase 3/5] PCIe ASPM, Windows Wireless Power Saving & MMCSS..." -ForegroundColor White
    if (Test-OptEnabled 'power_plan_aspm') {
        $wlanCur = Get-PowerCfgIndices '19cbb8fa-5279-450e-9fac-8a3d5fedd0c1' '12bbebe6-58d6-4636-95bb-3217ef867c1a' 0 2
        $aspmCur = Get-PowerCfgIndices '501a4d13-42af-4429-9fd1-a8218c268e20' 'ee12f906-d277-404b-b6da-e5fa1a576df5' 1 2
        $pnpChanged = ($regPath -and $regProps -and ($regProps.PnPCapabilities -ne 24))
        $pwrChanged = ($wlanCur.AC -ne 0 -or $wlanCur.DC -ne 0 -or $aspmCur.AC -ne 0 -or $aspmCur.DC -ne 0 -or $pnpChanged)
        Step "Set Power Plan Wireless Mode=Max Performance, PCIe ASPM=Off & PnPCapabilities=24" {
            powercfg /setacvalueindex SCHEME_CURRENT 19cbb8fa-5279-450e-9fac-8a3d5fedd0c1 12bbebe6-58d6-4636-95bb-3217ef867c1a 0
            powercfg /setdcvalueindex SCHEME_CURRENT 19cbb8fa-5279-450e-9fac-8a3d5fedd0c1 12bbebe6-58d6-4636-95bb-3217ef867c1a 0
            powercfg /setacvalueindex SCHEME_CURRENT 501a4d13-42af-4429-9fd1-a8218c268e20 ee12f906-d277-404b-b6da-e5fa1a576df5 0
            powercfg /setdcvalueindex SCHEME_CURRENT 501a4d13-42af-4429-9fd1-a8218c268e20 ee12f906-d277-404b-b6da-e5fa1a576df5 0
            powercfg /setactive SCHEME_CURRENT
            if ($pnpChanged) {
                Set-ItemProperty -Path $regPath -Name 'PnPCapabilities' -Value 24 -Type DWord -ErrorAction SilentlyContinue
                $script:needsAdapterRestart = $true
            }
            # Also disable AllowComputerToTurnOffDevice (PnPCapabilities=24) on Wi-Fi Direct virtual Hotspot adapters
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
        Set-OptResult 'power_plan_aspm' $(if ($pwrChanged) { 'Applied' } else { 'Already set' })
    } else {
        Write-Host "  [SKIP] Power Plan, PCIe ASPM & PnPCapabilities (disabled by user)" -ForegroundColor DarkGray
        Set-OptResult 'power_plan_aspm' 'Skipped (OFF)'
    }

    if (Test-OptEnabled 'network_throttling') {
        $mmCur = Get-ItemProperty $mmcssKey -ErrorAction SilentlyContinue
        $thrUnset = (-not $mmCur) -or ([string]$mmCur.NetworkThrottlingIndex -ne '-1' -and [string]$mmCur.NetworkThrottlingIndex -ne '4294967295') -or ($mmCur.SystemResponsiveness -ne 0)
        Step "Disable NDIS Multimedia Network Throttling (NetworkThrottlingIndex = 0xFFFFFFFF)" {
            Set-ItemProperty -Path $mmcssKey -Name 'NetworkThrottlingIndex' -Value 0xffffffff -Type DWord -ErrorAction SilentlyContinue
            Set-ItemProperty -Path $mmcssKey -Name 'SystemResponsiveness' -Value 0 -Type DWord -ErrorAction SilentlyContinue
        }
        Set-OptResult 'network_throttling' $(if ($thrUnset) { 'Applied' } else { 'Already set' })
    } else {
        Write-Host "  [SKIP] NDIS Multimedia Network Throttling (disabled by user)" -ForegroundColor DarkGray
        Set-OptResult 'network_throttling' 'Skipped (OFF)'
    }

    Write-Host "`n[Phase 4/5] Silencing OS Background Network Chatter on '$iface'..." -ForegroundColor White
    $chatterChanged = $false
    if (Test-OptEnabled 'os_network_chatter') {
        if ($pcHotspotActive) {
            Write-Host "  [PROTECT] Keeping NCSI active probing enabled while PC Mobile Hotspot is active" -ForegroundColor Cyan
        } else {
            $ncsiCur = Get-ItemProperty $ncsiKey -ErrorAction SilentlyContinue
            if (-not $ncsiCur -or $ncsiCur.EnableActiveProbing -ne 0) { $chatterChanged = $true }
            Step "Disable NCSI active internet probing" {
                Set-ItemProperty -Path $ncsiKey -Name 'EnableActiveProbing' -Value 0 -Type DWord -ErrorAction SilentlyContinue
            }
        }
        Step "Disable IPv6, LLTD & Responder bindings on '$iface'" {
            $changedB = Set-AdapterBindingsFast $targetGuid $iface @('ms_tcpip6', 'ms_lltdio', 'ms_rspndr') @($false, $false, $false)
            if ($changedB -gt 0) { $script:chatterChanged = $true }
        }
        # Write NetbiosOptions=2 to registry BEFORE adapter restart (< 5 ms vs ~5,000 ms CIM!)
        Step "Disable NetBIOS over TCP/IP on '$iface'" {
            if (Set-NetbiosFast $targetGuid $driverDesc 2 ([bool]$needsAdapterRestart)) {
                $script:chatterChanged = $true
            }
        }
        Set-OptResult 'os_network_chatter' $(if ($chatterChanged) { 'Applied' } else { 'Already set' })
    } else {
        Write-Host "  [SKIP] OS background network chatter (NCSI/IPv6/LLTD/NetBIOS) (disabled by user)" -ForegroundColor DarkGray
        Set-OptResult 'os_network_chatter' 'Skipped (OFF)'
    }

    Write-Host "`n[Phase 5/5] Ensuring Connection & Locking Channel..." -ForegroundColor White
    if ($hasClientSsid -and $targetProfile) {
        # Before restarting adapter, promote $targetProfile to Priority #1 and auto-connect so Windows
        # does NOT auto-roam to a home router when the adapter restarts!
        Step "Pin '$targetProfile' as Priority #1 profile on '$iface'" {
            netsh wlan set autoconfig enabled=yes interface="$iface" | Out-Null
            netsh wlan set profileparameter name="$targetProfile" connectionmode=auto cost=Fixed | Out-Null
            netsh wlan set profileorder name="$targetProfile" interface="$iface" priority=1 | Out-Null
        }
    }

    if ($needsAdapterRestart) {
        Step "Restarting '$iface' adapter to apply modified hardware driver parameters" {
            Restart-WifiAdapterFast $iface $driverDesc
            Wait-WifiAdapterReady $iface 8000 | Out-Null
            if (-not $pcHotspotActive) { Start-Sleep -Milliseconds 350 }
        }
        if (Test-OptEnabled 'bg_services') {
            $zcPost = Get-Service -Name 'ZeroConfigService' -ErrorAction SilentlyContinue
            if ($zcPost -and $zcPost.Status -eq 'Running') {
                Step "Re-stop Intel PROSet 'ZeroConfigService' after adapter reload" {
                    Stop-Service -Name 'ZeroConfigService' -Force -ErrorAction SilentlyContinue
                }
            }
        }
    }

    if ($hasClientSsid) {
        # Strictly verify connection to $targetSsid (disconnecting immediately if Windows connected to a different SSID!)
        $reconnectedOk = $false
        Step "Verify '$iface' is connected specifically to '$targetSsid'" {
            for ($attempt = 0; $attempt -lt 60; $attempt++) {
                $liveConn = Get-WlanConnectionInfo $iface
                if ($liveConn.State -eq 'connected' -and $liveConn.Ssid -eq $targetSsid) {
                    $script:reconnectedOk = $true
                    break
                }
                if ($liveConn.State -eq 'connected' -and $liveConn.Ssid -ne $targetSsid) {
                    # Windows roamed to a different network (e.g. home router); force disconnect and connect to $targetSsid
                    netsh wlan disconnect interface="$iface" | Out-Null
                    Start-Sleep -Milliseconds 250
                }
                if ($attempt % 2 -eq 0) {
                    netsh wlan connect name="$targetProfile" ssid="$targetSsid" interface="$iface" | Out-Null
                }
                Start-Sleep -Milliseconds 250
            }
        }

        if (-not $reconnectedOk) {
            Write-Host "[ERROR] Could not verify connection to '$targetSsid' after adapter reload. Rolling back tweaks..." -ForegroundColor Red
            netsh wlan set autoconfig enabled=yes interface="$iface" | Out-Null
            try {
                & $PSCommandPath -Disable -BackupFile $BackupFile -SkipHotspotRestart | ForEach-Object {
                    if ($_ -notmatch '^FINAL_STATE:') { Write-Host "  [Rollback] $_" }
                }
            } catch {}
            Write-Host "FINAL_STATE: INACTIVE"
            exit 1
        }
    }

    $adapterModifiedFlag = [bool]$needsAdapterRestart -or ($existingBackup -and $existingBackup.Active -and [bool]$existingBackup.AdapterModified)

    if ($pcHotspotActive) {
        # Persist DisabledOptions & OptionResults BEFORE invoking pc_hotspot_mode.ps1 so Order A
        # respects wlan_autoconfig_lock / power_plan_aspm disabled options immediately.
        if (Test-Path $BackupFile) {
            try {
                $preSaved = Get-Content $BackupFile -Raw | ConvertFrom-Json
                $preSaved | Add-Member -NotePropertyName 'OptionResults' -NotePropertyValue $optResults -Force
                $preSaved | Add-Member -NotePropertyName 'DisabledOptions' -NotePropertyValue @($disabledSet.Keys) -Force
                $preSaved | Add-Member -NotePropertyName 'AdapterModified' -NotePropertyValue $adapterModifiedFlag -Force
                $preSaved | ConvertTo-Json -Depth 6 | Set-Content -Path $BackupFile -Encoding UTF8
            } catch {}
        }

        $hsRestartOk = $true
        if (-not $SkipHotspotRestart -and (Test-Path $hotspotScriptFile)) {
            Write-Host "  [WAIT] Waiting for '$iface' radio and re-enabling PC Mobile Hotspot..." -ForegroundColor Cyan
            Wait-WifiRadioReady 10000 1500 | Out-Null
            & $hotspotScriptFile -Enable -StateFile $hotspotStateFile -WifiBackupFile $BackupFile | ForEach-Object {
                if ($_ -notmatch '^FINAL_STATE:') { Write-Host "  [Hotspot] $_" }
            }
            if ($LASTEXITCODE -ne 0) {
                $hsRestartOk = $false
                Write-Host "[ERROR] Re-enabling PC Mobile Hotspot failed (exit $LASTEXITCODE); leaving autoconfig=yes." -ForegroundColor Red
            }
        } elseif ($HotspotHostMode -and $SkipHotspotRestart -and $needsAdapterRestart) {
            # Single-pass PC Host activation: wait for RmSvc/icssvc/WFD to finish registering the
            # restarted Wi-Fi radio so pc_hotspot_mode.ps1's StartTetheringAsync succeeds on try #1
            # instead of timing out for 25-50 s on an unready adapter.
            Write-Host "  [WAIT] Settling '$iface' radio & Wi-Fi Direct stack before PC Hotspot start..." -ForegroundColor Cyan
            Wait-WifiRadioReady 10000 1500 | Out-Null
        }
        # Now that PC Mobile Hotspot is already UP, lock autoconfig=no on the STA interface
        # to eliminate 60-second Windows WlanSvc background scans (verified safe while Hotspot runs).
        # Note: in single-pass -HotspotHostMode -SkipHotspotRestart, pc_hotspot_mode.ps1 starts Hotspot
        # right after this script and applies the post-Hotspot autoconfig=no lock once StartTetheringAsync succeeds.
        if (-not $hsRestartOk) {
            netsh wlan set autoconfig enabled=yes interface="$iface" | Out-Null
            Set-OptResult 'wlan_autoconfig_lock' 'Skipped (Hotspot failed)'
        } elseif ($HotspotHostMode -and $SkipHotspotRestart) {
            if (Test-OptEnabled 'wlan_autoconfig_lock') {
                Write-Host "  [DEFER] Leaving autoconfig=yes until PC Mobile Hotspot starts (single-pass mode)" -ForegroundColor Cyan
                Set-OptResult 'wlan_autoconfig_lock' 'Pending (Hotspot)'
            } else {
                Set-OptResult 'wlan_autoconfig_lock' 'Skipped (OFF)'
            }
        } elseif (Test-OptEnabled 'wlan_autoconfig_lock') {
            Step "Lock '$iface' background scanning post-Hotspot (netsh wlan set autoconfig enabled=no)" {
                netsh wlan set autoconfig enabled=no interface="$iface" | Out-Null
            }
            Set-OptResult 'wlan_autoconfig_lock' 'Applied'
        } else {
            Write-Host "  [SKIP] Lock WLAN AutoConfig background scans (disabled by user)" -ForegroundColor DarkGray
            Set-OptResult 'wlan_autoconfig_lock' 'Skipped (OFF)'
        }
        if (-not $hsRestartOk) {
            if (Test-Path $BackupFile) {
                try {
                    $savedObj = Get-Content $BackupFile -Raw | ConvertFrom-Json
                    $savedObj | Add-Member -NotePropertyName 'OptionResults' -NotePropertyValue $optResults -Force
                    $savedObj | Add-Member -NotePropertyName 'DisabledOptions' -NotePropertyValue @($disabledSet.Keys) -Force
                    $savedObj | Add-Member -NotePropertyName 'AdapterModified' -NotePropertyValue $adapterModifiedFlag -Force
                    $savedObj | ConvertTo-Json -Depth 6 | Set-Content -Path $BackupFile -Encoding UTF8
                } catch {}
            }
            Write-Host "FINAL_STATE: ACTIVE" -ForegroundColor Yellow
            exit 1
        }
    } elseif (Test-OptEnabled 'wlan_autoconfig_lock') {
        Step "Lock '$iface' onto '$targetSsid' (netsh wlan set autoconfig enabled=no)" {
            netsh wlan set autoconfig enabled=no interface="$iface" | Out-Null
        }
        Set-OptResult 'wlan_autoconfig_lock' 'Applied'
    } else {
        Write-Host "  [SKIP] Lock WLAN AutoConfig background scans (disabled by user)" -ForegroundColor DarkGray
        Set-OptResult 'wlan_autoconfig_lock' 'Skipped (OFF)'
    }

    if (Test-Path $BackupFile) {
        try {
            $savedObj = Get-Content $BackupFile -Raw | ConvertFrom-Json
            $savedObj | Add-Member -NotePropertyName 'OptionResults' -NotePropertyValue $optResults -Force
            $savedObj | Add-Member -NotePropertyName 'DisabledOptions' -NotePropertyValue @($disabledSet.Keys) -Force
            $savedObj | Add-Member -NotePropertyName 'AdapterModified' -NotePropertyValue $adapterModifiedFlag -Force
            $savedObj | ConvertTo-Json -Depth 6 | Set-Content -Path $BackupFile -Encoding UTF8
        } catch {}
    }

    Write-Host "`n==================================================================" -ForegroundColor Green
    Write-Host " LOW-LATENCY WI-FI ACTIVE on '$iface' -> Locked to '$targetSsid'" -ForegroundColor Green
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
                $script:needsRestartOnRevert = $true
            }
        } else {
            Step "Restore standard Dual-Band & Coalescing driver defaults" {
                Set-ItemProperty -Path $regPath -Name '*PacketCoalescing' -Value '1' -ErrorAction SilentlyContinue
                Set-ItemProperty -Path $regPath -Name 'ThroughputBoosterEnabled' -Value '1' -ErrorAction SilentlyContinue
                Set-ItemProperty -Path $regPath -Name 'MIMOPowerSaveMode' -Value '0' -ErrorAction SilentlyContinue
                Set-ItemProperty -Path $regPath -Name 'RoamAggressiveness' -Value '2' -ErrorAction SilentlyContinue
                Set-ItemProperty -Path $regPath -Name 'ChannelWidth24' -Value '1' -ErrorAction SilentlyContinue
                Set-ItemProperty -Path $regPath -Name 'CtsToItself' -Value '0' -ErrorAction SilentlyContinue
                Set-ItemProperty -Path $regPath -Name 'WirelessMode' -Value '34' -ErrorAction SilentlyContinue
                Set-ItemProperty -Path $regPath -Name 'IEEE11nMode' -Value '2' -ErrorAction SilentlyContinue
                Set-ItemProperty -Path $regPath -Name 'RoamingPreferredBandType' -Value '0' -ErrorAction SilentlyContinue
                Set-ItemProperty -Path $regPath -Name 'SkipOverDtimEnable' -Value 1 -ErrorAction SilentlyContinue
                Set-ItemProperty -Path $regPath -Name 'LprxEnable' -Value 1 -ErrorAction SilentlyContinue
                Set-ItemProperty -Path $regPath -Name '*MiracastSupported' -Value 1 -ErrorAction SilentlyContinue
                Set-ItemProperty -Path $regPath -Name 'PanEnabled' -Value 1 -ErrorAction SilentlyContinue
                Set-ItemProperty -Path $regPath -Name '*WdiRscIPv4' -Value 1 -ErrorAction SilentlyContinue
                Set-ItemProperty -Path $regPath -Name '*WdiRscIPv6' -Value 1 -ErrorAction SilentlyContinue
                Set-ItemProperty -Path $regPath -Name 'PnPCapabilities' -Value 0 -Type DWord -ErrorAction SilentlyContinue
                Remove-ItemProperty -Path $regPath -Name 'ScanWhenAssociated' -ErrorAction SilentlyContinue
                Remove-ItemProperty -Path $regPath -Name 'GlobalBgScanBlocking' -ErrorAction SilentlyContinue
                $script:needsRestartOnRevert = $true
            }
        }
        $shouldRestartOnRevert = (-not $backup) -or ($null -eq $backup.AdapterModified) -or ([bool]$backup.AdapterModified)
        $willRestartOnRevert = ($needsRestartOnRevert -and $shouldRestartOnRevert)

        # Restore NetBIOS & protocol bindings BEFORE adapter restart so the single Restart-NetAdapter
        # leaves both NDIS bindings and Wi-Fi Direct cleanly settled (prevents transient WiFiDeviceOff).
        Step "Restore NetBIOS over TCP/IP on '$iface'" {
            Set-NetbiosFast $targetGuid $driverDesc 0 $willRestartOnRevert | Out-Null
        }

        Step "Restore IPv6, LLTD & Responder bindings on '$iface'" {
            $toRestoreIds = New-Object System.Collections.Generic.List[string]
            $toRestoreEn = New-Object System.Collections.Generic.List[bool]
            if ($backup -and $backup.Bindings) {
                foreach ($bProp in $backup.Bindings.PSObject.Properties) {
                    if ($bProp.Value) {
                        $toRestoreIds.Add([string]$bProp.Name)
                        $toRestoreEn.Add($true)
                    }
                }
            } else {
                foreach ($cid in @('ms_tcpip6', 'ms_lltdio', 'ms_rspndr')) {
                    $toRestoreIds.Add($cid)
                    $toRestoreEn.Add($true)
                }
            }
            if ($toRestoreIds.Count -gt 0) {
                Set-AdapterBindingsFast $targetGuid $iface $toRestoreIds.ToArray() $toRestoreEn.ToArray() | Out-Null
            }
        }

        if ($willRestartOnRevert) {
            Step "Restart '$iface' adapter to restore normal Dual-Band operation" {
                Restart-WifiAdapterFast $iface $driverDesc
            }
        }
    } else {
        Step "Restore NetBIOS over TCP/IP on '$iface'" {
            Set-NetbiosFast $targetGuid $driverDesc 0 $false | Out-Null
        }
        Step "Restore IPv6, LLTD & Responder bindings on '$iface'" {
            $toRestoreIds = New-Object System.Collections.Generic.List[string]
            $toRestoreEn = New-Object System.Collections.Generic.List[bool]
            if ($backup -and $backup.Bindings) {
                foreach ($bProp in $backup.Bindings.PSObject.Properties) {
                    if ($bProp.Value) {
                        $toRestoreIds.Add([string]$bProp.Name)
                        $toRestoreEn.Add($true)
                    }
                }
            } else {
                foreach ($cid in @('ms_tcpip6', 'ms_lltdio', 'ms_rspndr')) {
                    $toRestoreIds.Add($cid)
                    $toRestoreEn.Add($true)
                }
            }
            if ($toRestoreIds.Count -gt 0) {
                Set-AdapterBindingsFast $targetGuid $iface $toRestoreIds.ToArray() $toRestoreEn.ToArray() | Out-Null
            }
        }
    }

    $wfdBackupStatus = if ($backup -and $backup.OptionResults -and $backup.OptionResults.PSObject.Properties['wifi_direct']) {
        [string]$backup.OptionResults.wifi_direct
    } else { '' }
    if ($wfdBackupStatus -notin @('Protected (Hotspot)', 'Skipped (OFF)', 'Already set', 'Not supported')) {
        Step "Re-enable Microsoft Wi-Fi Direct Virtual Adapters" {
            if ($willRestartOnRevert) {
                Wait-WifiAdapterReady $iface 5000 | Out-Null
            }
            $reEnabledFast = $false
            if (Ensure-BridgeWinNetHelper) {
                try {
                    $wfdRevDevs = [WirelessBridgeNet.DeviceControl]::FindNetDevices('vwifimp_wfd', 'Wi-Fi Direct Virtual Adapter', $false)
                    foreach ($wDev in $wfdRevDevs) {
                        if (-not $wDev.IsOk) {
                            [WirelessBridgeNet.DeviceControl]::SetDeviceState($wDev.InstanceId, $true) | Out-Null
                        }
                    }
                    $reEnabledFast = $true
                } catch {}
            }
            if (-not $reEnabledFast) {
                Get-PnpDevice -Class Net -ErrorAction SilentlyContinue | Where-Object {
                    (($_.HardwareID -join ',') -match 'vwifimp_wfd' -or $_.FriendlyName -match 'Wi-Fi Direct Virtual Adapter') -and $_.Status -ne 'OK'
                } | ForEach-Object { Enable-PnpDevice -InstanceId $_.InstanceId -Confirm:$false -ErrorAction SilentlyContinue }
            }
        }
    }

    Step "Restore Windows Geolocation ('lfsvc'), Connect Now ('wcncsvc'), Intel PROSet ('ZeroConfigService') & SSDP ('SSDPSRV')" {
        $revSvcMap = @{}
        foreach ($sObj in (Get-Service -Name 'lfsvc','wcncsvc','ZeroConfigService','SSDPSRV','upnphost' -ErrorAction SilentlyContinue)) {
            $revSvcMap[$sObj.Name.ToLower()] = $sObj
        }
        $lfRev = $revSvcMap['lfsvc']
        if ($lfRev) {
            $lfStart = if ($backup -and $backup.LfsvcStartType -and $backup.LfsvcStartType -ne 'Disabled') { [string]$backup.LfsvcStartType } elseif ($lfRev.StartType -eq 'Disabled') { 'Manual' } else { $null }
            if ($lfStart -and $lfRev.StartType -ne $lfStart) { Set-Service -Name 'lfsvc' -StartupType $lfStart -ErrorAction SilentlyContinue }
            if ((-not $backup -or $backup.LfsvcRunning) -and $lfRev.Status -ne 'Running') { Start-Service -Name 'lfsvc' -ErrorAction SilentlyContinue }
        }
        $wcnRev = $revSvcMap['wcncsvc']
        if ($wcnRev) {
            $wcnStart = if ($backup -and $backup.WcncsvcStartType -and $backup.WcncsvcStartType -ne 'Disabled') { [string]$backup.WcncsvcStartType } elseif ($wcnRev.StartType -eq 'Disabled') { 'Manual' } else { $null }
            if ($wcnStart -and $wcnRev.StartType -ne $wcnStart) { Set-Service -Name 'wcncsvc' -StartupType $wcnStart -ErrorAction SilentlyContinue }
            if ($backup -and $backup.WcncsvcRunning -and $wcnRev.Status -ne 'Running') { Start-Service -Name 'wcncsvc' -ErrorAction SilentlyContinue }
        }
        $zcRev = $revSvcMap['zeroconfigservice']
        if ($zcRev) {
            $zcStart = if ($backup -and $backup.ZeroConfigStartType -and $backup.ZeroConfigStartType -ne 'Disabled') { [string]$backup.ZeroConfigStartType } elseif ($zcRev.StartType -eq 'Disabled') { 'Automatic' } else { $null }
            if ($zcStart -and $zcRev.StartType -ne $zcStart) { Set-Service -Name 'ZeroConfigService' -StartupType $zcStart -ErrorAction SilentlyContinue }
            if ((($backup -and $backup.ZeroConfigRunning) -or (-not $backup -and $zcStart -eq 'Automatic')) -and $zcRev.Status -ne 'Running') {
                Start-Service -Name 'ZeroConfigService' -ErrorAction SilentlyContinue
            }
        }
        $ssdpRev = $revSvcMap['ssdpsrv']
        if ($ssdpRev) {
            $ssdpStart = if ($backup -and $backup.SsdpStartType -and $backup.SsdpStartType -ne 'Disabled') { [string]$backup.SsdpStartType } elseif ($ssdpRev.StartType -eq 'Disabled') { 'Manual' } else { $null }
            if ($ssdpStart -and $ssdpRev.StartType -ne $ssdpStart) { Set-Service -Name 'SSDPSRV' -StartupType $ssdpStart -ErrorAction SilentlyContinue }
            if ($backup -and $backup.SsdpRunning -and $ssdpRev.Status -ne 'Running') {
                Start-Service -Name 'SSDPSRV' -ErrorAction SilentlyContinue
            }
        }
        $upnpRev = $revSvcMap['upnphost']
        if ($upnpRev -and $backup -and $backup.UpnpRunning -and $upnpRev.Status -ne 'Running') {
            Start-Service -Name 'upnphost' -ErrorAction SilentlyContinue
        }
    }

    Step "Restore Power Plan Wireless Adapter Mode & PCIe ASPM (AC & DC)" {
        $wlanAc = if ($backup -and $null -ne $backup.WlanPowerAc) { [int]$backup.WlanPowerAc } else { 0 }
        $wlanDc = if ($backup -and $null -ne $backup.WlanPowerDc) { [int]$backup.WlanPowerDc } else { 2 }
        $aspmAc = if ($backup -and $null -ne $backup.AspmPowerAc) { [int]$backup.AspmPowerAc } else { 1 }
        $aspmDc = if ($backup -and $null -ne $backup.AspmPowerDc) { [int]$backup.AspmPowerDc } else { 2 }
        powercfg /setacvalueindex SCHEME_CURRENT 19cbb8fa-5279-450e-9fac-8a3d5fedd0c1 12bbebe6-58d6-4636-95bb-3217ef867c1a $wlanAc
        powercfg /setdcvalueindex SCHEME_CURRENT 19cbb8fa-5279-450e-9fac-8a3d5fedd0c1 12bbebe6-58d6-4636-95bb-3217ef867c1a $wlanDc
        powercfg /setacvalueindex SCHEME_CURRENT 501a4d13-42af-4429-9fd1-a8218c268e20 ee12f906-d277-404b-b6da-e5fa1a576df5 $aspmAc
        powercfg /setdcvalueindex SCHEME_CURRENT 501a4d13-42af-4429-9fd1-a8218c268e20 ee12f906-d277-404b-b6da-e5fa1a576df5 $aspmDc
        powercfg /setactive SCHEME_CURRENT
    }

    Step "Restore NCSI active probing, PacketCoalescingFilter & MMCSS network throttling defaults" {
        $ncsiVal = if ($backup -and $null -ne $backup.NcsiEnableActiveProbing) { [int]$backup.NcsiEnableActiveProbing } else { 1 }
        $thrVal = if ($backup -and $null -ne $backup.NetworkThrottlingIndex) { $backup.NetworkThrottlingIndex } else { 10 }
        $rspVal = if ($backup -and $null -ne $backup.SystemResponsiveness) { [int]$backup.SystemResponsiveness } else { 20 }
        $pcfVal = if ($backup -and $backup.PacketCoalescingFilter) { [string]$backup.PacketCoalescingFilter } else { 'Enabled' }
        Set-ItemProperty -Path $ncsiKey -Name 'EnableActiveProbing' -Value $ncsiVal -Type DWord -ErrorAction SilentlyContinue
        Set-ItemProperty -Path $mmcssKey -Name 'NetworkThrottlingIndex' -Value $thrVal -Type DWord -ErrorAction SilentlyContinue
        Set-ItemProperty -Path $mmcssKey -Name 'SystemResponsiveness' -Value $rspVal -Type DWord -ErrorAction SilentlyContinue
        try { Set-NetOffloadGlobalSetting -PacketCoalescingFilter $pcfVal -ErrorAction SilentlyContinue } catch {}
        if ($backup -and $backup.WfdPowerSnapshot) {
            foreach ($wp in $backup.WfdPowerSnapshot.PSObject.Properties) {
                $wPath = $wp.Name
                $wEntry = $wp.Value
                if (Test-Path $wPath) {
                    if ($wEntry.Exists -and $null -ne $wEntry.Value) {
                        Set-ItemProperty -Path $wPath -Name 'PnPCapabilities' -Value ([int]$wEntry.Value) -Type DWord -ErrorAction SilentlyContinue
                    } else {
                        Remove-ItemProperty -Path $wPath -Name 'PnPCapabilities' -ErrorAction SilentlyContinue
                    }
                }
            }
        }
    }

    $restoreProfile = if ($backup -and $backup.ConnectedProfile) { $backup.ConnectedProfile } elseif ($Ssid) { $Ssid } elseif ($backup -and $backup.ConnectedSsid) { $backup.ConnectedSsid } else { '' }
    $restoreSsid = if ($Ssid) { $Ssid } elseif ($backup -and $backup.ConnectedSsid) { $backup.ConnectedSsid } else { $restoreProfile }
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

    # If PC Hotspot is still supposed to stay ON (user only turned Low-Latency Wi-Fi OFF),
    # re-enable Mobile Hotspot now because Restart-NetAdapter resets Windows Mobile Hotspot to OFF.
    $hsStillActive = $false
    if (-not $SkipHotspotRestart -and (Test-Path $hotspotStateFile)) {
        try {
            $hsSt = Get-Content $hotspotStateFile -Raw | ConvertFrom-Json
            if ($hsSt -and $hsSt.Active -eq $true) { $hsStillActive = $true }
        } catch {}
    }
    if ($hsStillActive -and (Test-Path $hotspotScriptFile)) {
        Step "Re-enabling PC Mobile Hotspot after '$iface' adapter restore" {
            Wait-WifiRadioReady 10000 3000 | Out-Null
            & $hotspotScriptFile -Enable -StateFile $hotspotStateFile -WifiBackupFile $BackupFile | ForEach-Object {
                if ($_ -notmatch '^FINAL_STATE:') { Write-Host "  [Hotspot] $_" }
            }
        }
    } elseif (-not $hsStillActive -and $restoreProfile) {
        Step "Reconnecting '$iface' to '$restoreProfile' after adapter restore" {
            Wait-WifiRadioReady 10000 3000 | Out-Null
            $cDis = Get-WlanConnectionInfo $iface
            if ($cDis.State -ne 'connected') {
                if ($restoreSsid) {
                    netsh wlan connect name="$restoreProfile" ssid="$restoreSsid" interface="$iface" | Out-Null
                } else {
                    netsh wlan connect name="$restoreProfile" interface="$iface" | Out-Null
                }
                for ($i = 0; $i -lt 12; $i++) {
                    Start-Sleep -Milliseconds 500
                    $cDis = Get-WlanConnectionInfo $iface
                    if ($cDis.State -eq 'connected') { break }
                    if ($i -eq 5) {
                        if ($restoreSsid) {
                            netsh wlan connect name="$restoreProfile" ssid="$restoreSsid" interface="$iface" | Out-Null
                        } else {
                            netsh wlan connect name="$restoreProfile" interface="$iface" | Out-Null
                        }
                    }
                }
            }
        }
    }

    Write-Host "`n==================================================================" -ForegroundColor Cyan
    Write-Host " Normal Wi-Fi settings restored on '$iface' ($driverDesc)" -ForegroundColor Cyan
    Write-Host "FINAL_STATE: INACTIVE" -ForegroundColor Cyan
    Write-Host "==================================================================" -ForegroundColor Cyan
    exit 0
}
