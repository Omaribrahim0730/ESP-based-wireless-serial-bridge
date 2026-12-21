<#
.SYNOPSIS
    Offline 2.4 GHz PC Mobile Hotspot Controller (WinRT NetworkOperatorTetheringManager + Auto-*MSLOOP).
    Starts Windows 10/11's native 2.4 GHz WPA2 Mobile Hotspot (192.168.137.1 + DHCP) even when
    there is zero Internet, no active router connection, or Wi-Fi radio is initially OFF.

.USAGE
    .\pc_hotspot_mode.ps1 -Enable [-Ssid "MyAP"] [-Password "Password123"]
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
    [string]$WifiBackupFile = ''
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
$null = [Windows.Networking.NetworkOperators.TetheringWiFiBand, Windows.Networking.NetworkOperators, ContentType = WindowsRuntime]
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

function Get-WifiRadio() {
    try {
        $radios = Await-WinRTOp ([Windows.Devices.Radios.Radio]::GetRadiosAsync()) ([System.Collections.Generic.IReadOnlyList[Windows.Devices.Radios.Radio]])
        return ($radios | Where-Object { $_.Kind -eq 'WiFi' } | Select-Object -First 1)
    } catch {
        return $null
    }
}

function Get-LoopbackPnpDevices() {
    return @(Get-PnpDevice -Class Net -ErrorAction SilentlyContinue | Where-Object {
        ($_.HardwareID -contains '*MSLOOP') -or ($_.FriendlyName -match 'KM-TEST Loopback')
    })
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
        $nics = [System.Net.NetworkInformation.NetworkInterface]::GetAllNetworkInterfaces()
        foreach ($n in $nics) {
            $isLoc = ($n.Name -match 'Local Area Connection\*')
            foreach ($u in $n.GetIPProperties().UnicastAddresses) {
                if ($u.Address.AddressFamily -eq [System.Net.Sockets.AddressFamily]::InterNetwork) {
                    $ipStr = $u.Address.ToString()
                    if ($ipStr -like '192.168.137.*') { return $ipStr }
                    if ($isLoc -and $ipStr -notlike '169.254.*' -and $ipStr -ne '127.0.0.1') { return $ipStr }
                }
            }
        }
    } catch {}
    return $null
}

function Test-LoopbackActiveFast() {
    try {
        $nics = [System.Net.NetworkInformation.NetworkInterface]::GetAllNetworkInterfaces()
        foreach ($n in $nics) {
            if ($n.Description -match 'KM-TEST Loopback' -and $n.OperationalStatus -eq [System.Net.NetworkInformation.OperationalStatus]::Up) {
                return $true
            }
        }
        return $false
    } catch {}
    return (@(Get-LoopbackPnpDevices | Where-Object { $_.Status -eq 'OK' }).Count -gt 0)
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

function Test-OfflineNcsiFirewallRulesExist() {
    try {
        $fwPath = 'HKLM:\SYSTEM\CurrentControlSet\Services\SharedAccess\Parameters\FirewallPolicy\FirewallRules'
        $p = Get-ItemProperty -Path $fwPath -ErrorAction SilentlyContinue
        if ($p) {
            foreach ($prop in $p.PSObject.Properties) {
                if ($prop.Value -is [string] -and $prop.Value.IndexOf('WirelessSerialBridge Offline NCSI', [System.StringComparison]::OrdinalIgnoreCase) -ge 0) {
                    return $true
                }
            }
            return $false
        }
    } catch {}
    return $true
}

function Ensure-OfflineNcsiFirewallRules([string]$bindIp = '10.254.254.1') {
    try {
        Remove-OfflineNcsiFirewallRules
        netsh advfirewall firewall add rule name="$ncsiFwDnsName" dir=in action=allow protocol=UDP localport=53 localip=$bindIp remoteip=$bindIp profile=any | Out-Null
        netsh advfirewall firewall add rule name="$ncsiFwHttpName" dir=in action=allow protocol=TCP localport=80 localip=$bindIp remoteip=$bindIp profile=any | Out-Null
    } catch {}
}

function Remove-OfflineNcsiFirewallRules() {
    try {
        if (-not (Test-OfflineNcsiFirewallRulesExist)) { return }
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

function Ensure-OfflineNcsiType() {
    if (([System.Management.Automation.PSTypeName]'Win32Loopback.OfflineNcsiResponderV2').Type) {
        return
    }
    $ncsiCsharp = @'
using System;
using System.Collections.Generic;
using System.Net;
using System.Net.Sockets;
using System.Text;
using System.Threading;

namespace Win32Loopback {
    public sealed class OfflineNcsiResponderV2 : IDisposable {
        private readonly IPAddress _bindIp;
        private UdpClient _dns;
        private TcpListener _http;
        private volatile bool _running;
        private Thread _dnsThread;
        private Thread _httpThread;

        public bool DnsBound { get; private set; }
        public bool HttpBound { get; private set; }
        public int DnsHits { get; private set; }
        public int HttpHits { get; private set; }
        public string LastBindError { get; private set; }

        public OfflineNcsiResponderV2(string bindIp) {
            _bindIp = IPAddress.Parse(bindIp);
            LastBindError = "";
        }

        public void Start() {
            _running = true;
            for (int attempt = 0; attempt < 5 && !DnsBound; attempt++) {
                try {
                    _dns = new UdpClient();
                    _dns.Client.SetSocketOption(SocketOptionLevel.Socket, SocketOptionName.ReuseAddress, true);
                    _dns.Client.Bind(new IPEndPoint(_bindIp, 53));
                    DnsBound = true;
                    _dnsThread = new Thread(DnsLoop) { IsBackground = true };
                    _dnsThread.Start();
                } catch (Exception ex) {
                    LastBindError = "DNS:53 " + ex.Message;
                    try { if (_dns != null) _dns.Close(); } catch {}
                    _dns = null;
                    Thread.Sleep(200);
                }
            }
            for (int attempt = 0; attempt < 5 && !HttpBound; attempt++) {
                try {
                    _http = new TcpListener(_bindIp, 80);
                    _http.Server.SetSocketOption(SocketOptionLevel.Socket, SocketOptionName.ReuseAddress, true);
                    _http.Start();
                    HttpBound = true;
                    _httpThread = new Thread(HttpLoop) { IsBackground = true };
                    _httpThread.Start();
                } catch (Exception ex) {
                    LastBindError = (LastBindError.Length > 0 ? LastBindError + "; " : "") + "HTTP:80 " + ex.Message;
                    try { if (_http != null) _http.Stop(); } catch {}
                    _http = null;
                    Thread.Sleep(200);
                }
            }
        }

        private void DnsLoop() {
            while (_running && _dns != null) {
                try {
                    IPEndPoint remote = new IPEndPoint(IPAddress.Any, 0);
                    byte[] req = _dns.Receive(ref remote);
                    DnsHits++;
                    byte[] resp = BuildDnsResponse(req);
                    if (resp != null) {
                        _dns.Send(resp, resp.Length, remote);
                    }
                } catch {
                    if (!_running) break;
                }
            }
        }

        private byte[] BuildDnsResponse(byte[] req) {
            if (req == null || req.Length < 12) return null;
            int idx = 12;
            var labels = new List<string>();
            while (idx < req.Length && req[idx] != 0) {
                int len = req[idx++];
                if (len == 0 || idx + len > req.Length) return null;
                labels.Add(Encoding.ASCII.GetString(req, idx, len));
                idx += len;
            }
            if (idx >= req.Length) return null;
            idx++; // skip null terminator
            if (idx + 4 > req.Length) return null;
            int qEnd = idx + 4;
            int qType = (req[idx] << 8) | req[idx + 1];
            string host = string.Join(".", labels).ToLowerInvariant();

            bool isKnownNcsiHost = (
                host == "dns.msftncsi.com" ||
                host == "www.msftconnecttest.com" ||
                host == "www.msftncsi.com" ||
                host == "msftconnecttest.com" ||
                host == "msftncsi.com" ||
                host == "ipv6.msftconnecttest.com" ||
                host == "ipv6.msftncsi.com"
            );

            byte[] answerIp = null;
            if (qType == 1) { // A record
                if (host == "dns.msftncsi.com") {
                    answerIp = new byte[] { 131, 107, 255, 255 };
                } else if (host == "www.msftconnecttest.com" || host == "www.msftncsi.com" || host == "msftconnecttest.com" || host == "msftncsi.com") {
                    answerIp = _bindIp.GetAddressBytes();
                }
            }

            // RFC 4074: Known NCSI hostnames MUST return NOERROR (0x80) with ANCOUNT=0 for AAAA/other
            // record types; returning NXDOMAIN poisons Windows 10 DnsCache for the IPv4 A record too.
            byte flags2 = (answerIp != null || isKnownNcsiHost) ? (byte)0x80 : (byte)0x83;
            byte ancount = answerIp != null ? (byte)0x01 : (byte)0x00;

            var buf = new List<byte>(qEnd + 16);
            buf.Add(req[0]); buf.Add(req[1]); // Transaction ID
            buf.Add(0x81);                    // Standard response, Recursion Desired
            buf.Add(flags2);
            buf.Add(0x00); buf.Add(0x01);     // QDCOUNT = 1
            buf.Add(0x00); buf.Add(ancount);  // ANCOUNT
            buf.Add(0x00); buf.Add(0x00);     // NSCOUNT
            buf.Add(0x00); buf.Add(0x00);     // ARCOUNT
            for (int i = 12; i < qEnd; i++) buf.Add(req[i]);

            if (answerIp != null) {
                buf.Add(0xC0); buf.Add(0x0C); // Name pointer to offset 12
                buf.Add(0x00); buf.Add(0x01); // TYPE A
                buf.Add(0x00); buf.Add(0x01); // CLASS IN
                buf.Add(0x00); buf.Add(0x00); buf.Add(0x00); buf.Add(0x1E); // TTL 30s
                buf.Add(0x00); buf.Add(0x04); // RDLENGTH = 4
                buf.AddRange(answerIp);
            }
            return buf.ToArray();
        }

        private void HttpLoop() {
            while (_running && _http != null) {
                try {
                    using (var client = _http.AcceptTcpClient()) {
                        HttpHits++;
                        client.ReceiveTimeout = 1500;
                        client.SendTimeout = 1500;
                        using (var ns = client.GetStream()) {
                            byte[] reqBuf = new byte[1024];
                            int n = ns.Read(reqBuf, 0, reqBuf.Length);
                            string reqStr = n > 0 ? Encoding.ASCII.GetString(reqBuf, 0, n) : "";
                            string body = reqStr.IndexOf("ncsi.txt", StringComparison.OrdinalIgnoreCase) >= 0
                                ? "Microsoft NCSI"
                                : "Microsoft Connect Test";
                            string resp = "HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: "
                                + body.Length + "\r\nConnection: close\r\n\r\n" + body;
                            byte[] outBytes = Encoding.ASCII.GetBytes(resp);
                            ns.Write(outBytes, 0, outBytes.Length);
                            ns.Flush();
                        }
                    }
                } catch {
                    if (!_running) break;
                }
            }
        }

        public void Dispose() {
            _running = false;
            try { if (_dns != null) _dns.Close(); } catch {}
            try { if (_http != null) _http.Stop(); } catch {}
        }
    }
}
'@
    Add-Type -TypeDefinition $ncsiCsharp -Language CSharp
}

function Start-OfflineNcsiResponder([string]$bindIp = '10.254.254.1') {
    Stop-OfflineNcsiResponder
    try {
        Ensure-OfflineNcsiType
        $script:NcsiServer = New-Object Win32Loopback.OfflineNcsiResponderV2($bindIp)
        $script:NcsiServer.Start()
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
        Disable-LoopbackDevices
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
    $csharp = @"
using System;
using System.Runtime.InteropServices;
using System.Text;

namespace Win32Loopback {
    public static class Installer {
        [StructLayout(LayoutKind.Sequential)]
        public struct SP_DEVINFO_DATA {
            public int cbSize;
            public Guid ClassGuid;
            public uint DevInst;
            public IntPtr Reserved;
        }

        [DllImport("setupapi.dll", SetLastError = true)]
        static extern IntPtr SetupDiCreateDeviceInfoList(ref Guid ClassGuid, IntPtr hwndParent);

        [DllImport("setupapi.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        static extern bool SetupDiCreateDeviceInfoW(
            IntPtr DeviceInfoSet, string DeviceName, ref Guid ClassGuid,
            IntPtr DeviceDescription, IntPtr hwndParent, uint CreationFlags, ref SP_DEVINFO_DATA DeviceInfoData);

        [DllImport("setupapi.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        static extern bool SetupDiSetDeviceRegistryPropertyW(
            IntPtr DeviceInfoSet, ref SP_DEVINFO_DATA DeviceInfoData, uint Property,
            byte[] PropertyBuffer, uint PropertyBufferSize);

        [DllImport("setupapi.dll", SetLastError = true)]
        static extern bool SetupDiCallClassInstaller(uint InstallFunction, IntPtr DeviceInfoSet, ref SP_DEVINFO_DATA DeviceInfoData);

        [DllImport("setupapi.dll", SetLastError = true)]
        static extern bool SetupDiDestroyDeviceInfoList(IntPtr DeviceInfoSet);

        [DllImport("newdev.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        static extern bool UpdateDriverForPlugAndPlayDevicesW(
            IntPtr hwndParent, string HardwareId, string FullInfPath, uint InstallFlags, out bool bRebootRequired);

        public static void InstallLoopback(string infPath) {
            Guid netGuid = new Guid("4d36e972-e325-11ce-bfc1-08002be10318");
            IntPtr devInfo = SetupDiCreateDeviceInfoList(ref netGuid, IntPtr.Zero);
            if (devInfo == new IntPtr(-1))
                throw new InvalidOperationException("SetupDiCreateDeviceInfoList failed: " + Marshal.GetLastWin32Error());
            try {
                SP_DEVINFO_DATA devData = new SP_DEVINFO_DATA();
                devData.cbSize = Marshal.SizeOf(typeof(SP_DEVINFO_DATA));
                if (!SetupDiCreateDeviceInfoW(devInfo, "Net", ref netGuid, IntPtr.Zero, IntPtr.Zero, 1, ref devData))
                    throw new InvalidOperationException("SetupDiCreateDeviceInfoW failed: " + Marshal.GetLastWin32Error());

                byte[] hwBytes = Encoding.Unicode.GetBytes("*MSLOOP\0\0");
                if (!SetupDiSetDeviceRegistryPropertyW(devInfo, ref devData, 1, hwBytes, (uint)hwBytes.Length))
                    throw new InvalidOperationException("SetupDiSetDeviceRegistryPropertyW failed: " + Marshal.GetLastWin32Error());

                if (!SetupDiCallClassInstaller(0x19, devInfo, ref devData))
                    throw new InvalidOperationException("SetupDiCallClassInstaller(DIF_REGISTERDEVICE) failed: " + Marshal.GetLastWin32Error());

                bool reboot = false;
                if (!UpdateDriverForPlugAndPlayDevicesW(IntPtr.Zero, "*MSLOOP", infPath, 1, out reboot))
                    throw new InvalidOperationException("UpdateDriverForPlugAndPlayDevicesW failed: " + Marshal.GetLastWin32Error());
            } finally {
                SetupDiDestroyDeviceInfoList(devInfo);
            }
        }
    }
}
"@
    if (-not ([System.Management.Automation.PSTypeName]'Win32Loopback.Installer').Type) {
        Add-Type -TypeDefinition $csharp -Language CSharp
    }
    [Win32Loopback.Installer]::InstallLoopback($infPath)
}

function Disable-LoopbackDevices([bool]$forceScan = $true) {
    if (-not $forceScan -and -not (Test-LoopbackActiveFast)) {
        return
    }
    $devs = Get-LoopbackPnpDevices
    foreach ($d in $devs) {
        if ($d.Status -eq 'OK') {
            Disable-PnpDevice -InstanceId $d.InstanceId -Confirm:$false -ErrorAction SilentlyContinue | Out-Null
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

function Ensure-HotspotWifiPrereqs() {
    $wifiIface = Get-PrimaryWifiIface
    if ($wifiIface) {
        netsh wlan set autoconfig enabled=yes interface="$wifiIface" | Out-Null
    }
    Get-PnpDevice -Class Net -FriendlyName '*Wi-Fi Direct Virtual Adapter*' -PresentOnly -ErrorAction SilentlyContinue | Where-Object {
        $_.Status -ne 'OK'
    } | ForEach-Object {
        Enable-PnpDevice -InstanceId $_.InstanceId -Confirm:$false -ErrorAction SilentlyContinue | Out-Null
    }
}

if ($Mode -eq 'Enable') {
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

    $stateObj = @{
        Active                = $true
        Timestamp             = (Get-Date).ToString('o')
        LoopbackTouched       = if ($existingState -and $existingState.Active) { [bool]$existingState.LoopbackTouched } else { $false }
        OrigPeerlessExists    = $origPeerlessExists
        OrigPeerlessValue     = $origPeerlessVal
        OrigNcsiProbingExists = $origNcsiProbingExists
        OrigNcsiProbingValue  = $origNcsiProbingVal
        Ssid                  = $Ssid
        HotspotIp             = '192.168.137.1'
        LastError             = ''
    }
    Save-HotspotState $stateObj

    # Order B coexistence: ensure Wi-Fi Direct virtual adapters & WlanSvc autoconfig are enabled
    # Fast path: only touch autoconfig/PnP WFD when Low-Latency Wi-Fi is active (or disabled them);
    # StartTetheringAsync also retries once with full Ensure-HotspotWifiPrereqs if it ever fails.
    $prereqsRan = $false
    if ($wbActive) {
        $wfdVal = if ($wb.OptionResults -and $wb.OptionResults.PSObject.Properties['wifi_direct']) { [string]$wb.OptionResults.wifi_direct } else { '' }
        # Windows requires autoconfig=yes in order to START Mobile Hotspot; temporarily unlock now,
        # then re-lock autoconfig=no right after StartTetheringAsync succeeds to stop 60s scans.
        $wifiIface = Get-PrimaryWifiIface
        if ($wifiIface) {
            netsh wlan set autoconfig enabled=yes interface="$wifiIface" | Out-Null
        }
        if ($wfdVal -ne 'Protected (Hotspot)' -and $wfdVal -ne 'Skipped (OFF)' -and $wfdVal -ne 'Not supported') {
            Get-PnpDevice -Class Net -FriendlyName '*Wi-Fi Direct Virtual Adapter*' -PresentOnly -ErrorAction SilentlyContinue | Where-Object {
                $_.Status -ne 'OK'
            } | ForEach-Object {
                Enable-PnpDevice -InstanceId $_.InstanceId -Confirm:$false -ErrorAction SilentlyContinue | Out-Null
            }
            $prereqsRan = $true
        }
        if ($wb.OptionResults -and $wfdVal -ne 'Protected (Hotspot)') {
            try {
                $wb.OptionResults | Add-Member -NotePropertyName 'wifi_direct' -NotePropertyValue 'Protected (Hotspot)' -Force
                $wb | ConvertTo-Json -Depth 6 | Set-Content -Path $WifiBackupFile -Encoding UTF8
            } catch {}
        }
    }

    # 1. Wait briefly for Wi-Fi radio registration (in case adapter just restarted) and turn ON if OFF
    $wifiRadio = Get-WifiRadio
    if (-not $wifiRadio) {
        for ($rw = 0; $rw -lt 24; $rw++) {
            Start-Sleep -Milliseconds 250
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
        Start-Sleep -Milliseconds 1500
        $wifiRadio = Get-WifiRadio
        if (-not $wifiRadio -or $wifiRadio.State -ne 'On') {
            Fail-HotspotEnable $stateObj "Could not switch Wi-Fi radio ON (Status=$rStatus). Check Airplane Mode or hardware Wi-Fi switch." $false
        }
    }

    # 2. Disable Windows 5-minute idle Mobile Hotspot shutoff timer
    if (-not (Test-Path $icssvcSettingsKey)) {
        New-Item -Path $icssvcSettingsKey -Force -ErrorAction SilentlyContinue | Out-Null
    }
    Set-ItemProperty -Path $icssvcSettingsKey -Name 'PeerlessTimeoutEnabled' -Value 0 -Type DWord -ErrorAction SilentlyContinue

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

        $loopDevs = Get-LoopbackPnpDevices
        if ($loopDevs.Count -eq 0) {
            Write-Host "[Hotspot] Installing built-in Windows Loopback adapter (*MSLOOP from netloop.inf)..." -ForegroundColor Cyan
            try {
                Ensure-MsLoopbackInstalled
            } catch {
                Fail-HotspotEnable $stateObj "Failed to create offline Loopback adapter: $($_.Exception.Message)" $false
            }
            for ($w = 0; $w -lt 10; $w++) {
                Start-Sleep -Milliseconds 500
                $loopDevs = Get-LoopbackPnpDevices
                if ($loopDevs.Count -gt 0) { break }
            }
        }

        $loopDev = $loopDevs | Select-Object -First 1
        if (-not $loopDev) {
            Fail-HotspotEnable $stateObj "Loopback device (*MSLOOP) could not be found after installation." $false
        }

        if ($loopDev.Status -ne 'OK') {
            Enable-PnpDevice -InstanceId $loopDev.InstanceId -Confirm:$false -ErrorAction SilentlyContinue | Out-Null
            Start-Sleep -Milliseconds 800
        }

        $loopAdapter = $null
        for ($w = 0; $w -lt 10; $w++) {
            $loopAdapter = Get-NetAdapter -IncludeHidden -ErrorAction SilentlyContinue | Where-Object {
                ($_.PnPDeviceID -eq $loopDev.InstanceId) -or ($_.InterfaceDescription -match 'KM-TEST Loopback')
            } | Select-Object -First 1
            if ($loopAdapter -and $loopAdapter.Status -eq 'Up') { break }
            if ($loopAdapter -and $loopAdapter.Status -eq 'Disabled') {
                Enable-NetAdapter -Name $loopAdapter.Name -Confirm:$false -ErrorAction SilentlyContinue
            }
            Start-Sleep -Milliseconds 400
        }

        if ($loopAdapter) {
            $ifIdx = $loopAdapter.ifIndex
            # 1. Ensure Windows NCSI active probing is enabled while we probe offline *MSLOOP
            #    (otherwise Windows 10 leaves *MSLOOP stuck in "No Internet" forever).
            if (-not $ncsiCur -or $ncsiCur.EnableActiveProbing -ne 1) {
                Set-ItemProperty -Path $ncsiInternetKey -Name 'EnableActiveProbing' -Value 1 -Type DWord -ErrorAction SilentlyContinue
            }

            # 2. Configure 10.254.254.1/30 WITHOUT default gateway first so Windows 10 NlaSvc
            #    does not fire a premature probe before OfflineNcsiResponder is bound on :53/:80.
            Get-NetRoute -InterfaceIndex $ifIdx -DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue |
                Remove-NetRoute -Confirm:$false -ErrorAction SilentlyContinue
            $hasIp = Get-NetIPAddress -InterfaceIndex $ifIdx -AddressFamily IPv4 -ErrorAction SilentlyContinue |
                Where-Object { $_.IPAddress -eq '10.254.254.1' }
            if (-not $hasIp) {
                Get-NetIPAddress -InterfaceIndex $ifIdx -AddressFamily IPv4 -ErrorAction SilentlyContinue |
                    Remove-NetIPAddress -Confirm:$false -ErrorAction SilentlyContinue
                New-NetIPAddress -InterfaceIndex $ifIdx -IPAddress '10.254.254.1' -PrefixLength 30 -ErrorAction SilentlyContinue | Out-Null
            }
            Set-NetIPInterface -InterfaceIndex $ifIdx -InterfaceMetric 9999 -ErrorAction SilentlyContinue
            Set-DnsClientServerAddress -InterfaceIndex $ifIdx -ServerAddresses '10.254.254.1' -ErrorAction SilentlyContinue
            Disable-NetAdapterBinding -Name $loopAdapter.Name -ComponentID 'ms_tcpip6' -ErrorAction SilentlyContinue
            Set-NetConnectionProfile -InterfaceIndex $ifIdx -NetworkCategory Private -ErrorAction SilentlyContinue

            # 3. Allow strictly local 10.254.254.1 <-> 10.254.254.1 UDP:53 & TCP:80 through Windows 10 Firewall
            Ensure-OfflineNcsiFirewallRules '10.254.254.1'

            # 4. Bind OfflineNcsiResponder BEFORE adding the 0.0.0.0/0 gateway route!
            Start-OfflineNcsiResponder '10.254.254.1'
            if ($script:NcsiServer) {
                Write-Host "[Hotspot] Local NCSI responder bound: DNS:53=$($script:NcsiServer.DnsBound) HTTP:80=$($script:NcsiServer.HttpBound) $($script:NcsiServer.LastBindError)" -ForegroundColor Cyan
            }

            # 5. Add permanent ARP + 0.0.0.0/0 fallback gateway NOW to trigger a fresh Windows 10/11 NCSI probe
            Remove-NetNeighbor -InterfaceIndex $ifIdx -IPAddress '10.254.254.2' -Confirm:$false -ErrorAction SilentlyContinue
            New-NetNeighbor -InterfaceIndex $ifIdx -IPAddress '10.254.254.2' -LinkLayerAddress '02-00-5E-00-00-02' -State Permanent -ErrorAction SilentlyContinue | Out-Null
            New-NetRoute -InterfaceIndex $ifIdx -DestinationPrefix '0.0.0.0/0' -NextHop '10.254.254.2' -RouteMetric 9999 -ErrorAction SilentlyContinue | Out-Null
            Clear-DnsClientCache -ErrorAction SilentlyContinue

            $targetGuid = [Guid]$loopAdapter.InterfaceGuid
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
                    # Force a genuine Windows 10 NlaSvc re-probe by toggling the default gateway route while responder stays bound
                    Clear-DnsClientCache -ErrorAction SilentlyContinue
                    Get-NetRoute -InterfaceIndex $ifIdx -DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue |
                        Remove-NetRoute -Confirm:$false -ErrorAction SilentlyContinue
                    Start-Sleep -Milliseconds 150
                    New-NetRoute -InterfaceIndex $ifIdx -DestinationPrefix '0.0.0.0/0' -NextHop '10.254.254.2' -RouteMetric 9999 -ErrorAction SilentlyContinue | Out-Null
                }
                Start-Sleep -Milliseconds 150
            }
            if ($script:NcsiServer -and $targetProf -and ($targetProf.GetNetworkConnectivityLevel() -ne 'InternetAccess')) {
                Write-Host "[Hotspot] NCSI probe status: Level=$($targetProf.GetNetworkConnectivityLevel()) DNSBound=$($script:NcsiServer.DnsBound) HTTPBound=$($script:NcsiServer.HttpBound) DNSHits=$($script:NcsiServer.DnsHits) HTTPHits=$($script:NcsiServer.HttpHits) $($script:NcsiServer.LastBindError)" -ForegroundColor Yellow
            }
        }
    }

    if (-not $targetProf) {
        Fail-HotspotEnable $stateObj "Could not obtain a WinRT ConnectionProfile for Mobile Hotspot." $true
    }

    # 4. Configure SSID, Password & Force 2.4 GHz band, then start Mobile Hotspot
    $tm = $null
    try {
        $tm = [Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager]::CreateFromConnectionProfile($targetProf)
        if (-not $tm) {
            Fail-HotspotEnable $stateObj "NetworkOperatorTetheringManager unavailable on this system." $true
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
                Start-Sleep -Milliseconds 400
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
            for ($startTry = 0; $startTry -lt 5; $startTry++) {
                $opRes = Await-WinRTOp ($tm.StartTetheringAsync()) ([Windows.Networking.NetworkOperators.NetworkOperatorTetheringOperationResult]) 25000
                if ($opRes -and ($opRes.Status -eq 'Success' -or $tm.TetheringOperationalState -eq 'On')) {
                    break
                }
                if ($startTry -ge 4) { break }
                # Safety fallback: if Wi-Fi radio/uCode is still waking up after an adapter reload (WiFiDeviceOff)
                # or autoconfig/WFD was disabled externally, settle + ensure prerequisites + refresh manager and retry.
                if (-not $prereqsRan) {
                    Ensure-HotspotWifiPrereqs
                    $prereqsRan = $true
                }
                $settleMs = if ($opRes -and $opRes.Status -eq 'WiFiDeviceOff') { 2500 } else { 1000 }
                if ($opRes -and $opRes.Status -eq 'WiFiDeviceOff') {
                    for ($rw = 0; $rw -lt 15; $rw++) {
                        $rNow = Get-WifiRadio
                        if ($rNow -and $rNow.State -eq 'On') { break }
                        Start-Sleep -Milliseconds 250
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
                Fail-HotspotEnable $stateObj "Failed to start Mobile Hotspot: $errDetail" $true
            }
        }
    } catch {
        Fail-HotspotEnable $stateObj "Mobile Hotspot setup failed: $($_.Exception.Message)" $true
    }

    Stop-OfflineNcsiResponder

    $finalCfg = $tm.GetCurrentAccessPointConfiguration()
    $hsIp = '192.168.137.1'
    for ($i = 0; $i -lt 16; $i++) {
        $ipCand = Get-HotspotIPv4
        if ($ipCand) { $hsIp = $ipCand; break }
        Start-Sleep -Milliseconds 150
    }

    $stateObj.Active = $true
    $stateObj.Ssid = if ($finalCfg) { $finalCfg.Ssid } else { $Ssid }
    $stateObj.HotspotIp = $hsIp
    $stateObj.LastError = ''
    Save-HotspotState $stateObj

    # Order B post-Hotspot lock: if Low-Latency Wi-Fi Mode is active, lock autoconfig=no now
    # that Hotspot is running (stops 60s WlanSvc scans) and disable WFD virtual adapter sleep.
    if ($wbActive) {
        $wbPost = $wb
        try {
            if (Test-Path $WifiBackupFile) { $wbPost = Get-Content $WifiBackupFile -Raw | ConvertFrom-Json }
        } catch {}
        $disabledOpts = @()
        if ($wbPost -and $wbPost.DisabledOptions) { $disabledOpts = @($wbPost.DisabledOptions) }
        if ($disabledOpts -notcontains 'wlan_autoconfig_lock') {
            $wifiIfacePost = Get-PrimaryWifiIface
            if ($wifiIfacePost) {
                netsh wlan set autoconfig enabled=no interface="$wifiIfacePost" | Out-Null
            }
            try {
                if ($wbPost -and $wbPost.OptionResults) {
                    $wbPost.OptionResults | Add-Member -NotePropertyName 'wlan_autoconfig_lock' -NotePropertyValue 'Applied' -Force
                    $wbPost | ConvertTo-Json -Depth 6 | Set-Content -Path $WifiBackupFile -Encoding UTF8
                }
            } catch {}
        }
        if ($disabledOpts -notcontains 'power_plan_aspm') {
            try {
                $wfdAds = @(Get-NetAdapter -IncludeHidden -ErrorAction SilentlyContinue | Where-Object { $_.InterfaceDescription -match 'Wi-Fi Direct Virtual Adapter' })
                if ($wfdAds.Count -gt 0) {
                    $wfdGuids = @($wfdAds | ForEach-Object { $_.InterfaceGuid })
                    Get-ChildItem 'HKLM:\SYSTEM\CurrentControlSet\Control\Class\{4d36e972-e325-11ce-bfc1-08002be10318}' -ErrorAction SilentlyContinue | ForEach-Object {
                        try {
                            $pObj = Get-ItemProperty $_.PSPath -ErrorAction SilentlyContinue
                            if ($pObj -and ($wfdGuids -contains $pObj.NetCfgInstanceId) -and ($pObj.PnPCapabilities -ne 24)) {
                                Set-ItemProperty -Path $_.PSPath -Name 'PnPCapabilities' -Value 24 -Type DWord -ErrorAction SilentlyContinue
                            }
                        } catch {}
                    }
                }
            } catch {}
        }
    }

    Write-Host "HOTSPOT_IP: $hsIp"
    Write-Host "HOTSPOT_SSID: $($stateObj.Ssid)"
    Write-Host "FINAL_STATE: ACTIVE" -ForegroundColor Green
    exit 0
}
else {
    # Disable Mode: stop Mobile Hotspot, disable *MSLOOP adapter, remove NCSI firewall rules, restore settings
    $prevState = Load-HotspotState
    # Never leave a disconnected Wi-Fi STA interface stuck with autoconfig=no after Hotspot shuts down
    try {
        $wifiIfaceDis = Get-PrimaryWifiIface
        if ($wifiIfaceDis) {
            $wbDis = $null
            if (Test-Path $WifiBackupFile) {
                try { $wbDis = Get-Content $WifiBackupFile -Raw | ConvertFrom-Json } catch {}
            }
            $staConnected = ((netsh wlan show interfaces) -join "`n") -match 'State\s*:\s*connected'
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
    Disable-LoopbackDevices $forceLoopScan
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
        Save-HotspotState @{ Active = $false; LoopbackTouched = $false }
    }

    Write-Host "FINAL_STATE: INACTIVE" -ForegroundColor Cyan
    exit 0
}
