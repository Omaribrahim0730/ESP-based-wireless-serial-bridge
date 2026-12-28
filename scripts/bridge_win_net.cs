// Shared Win32 / COM / SetupAPI helper for Wireless Serial Bridge (Windows 10 & 11).
// Compiled at build time into scripts\bridge_win_net.dll by build.bat (using built-in .NET csc.exe),
// with automatic hash-cached runtime compilation fallback when running from source.
//
// Exposes:
//   - WirelessBridgeNet.Bindings              : Single-transaction INetCfg protocol binding controller
//   - WirelessBridgeNet.DeviceControl         : Fast SetupAPI / CfgMgr32 Net PnP query, enable/disable/restart & *MSLOOP installer
//   - WirelessBridgeNet.OfflineNcsiResponderV2: Standalone DNS:53 + HTTP:80 NCSI responder (CLI fallback)

using System;
using System.Collections.Generic;
using System.Net;
using System.Net.Sockets;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;

namespace WirelessBridgeNet {
    // =========================================================================
    // 1. INetCfg COM Protocol Bindings (ms_tcpip6, ms_lltdio, ms_rspndr)
    // =========================================================================
    [ComImport, Guid("C0E8AE9F-306E-11D1-AACF-00805FC1270E"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface INetCfgLock {
        [PreserveSig] int AcquireWriteLock(uint cmsTimeout, [MarshalAs(UnmanagedType.LPWStr)] string pszwClientDescription, out IntPtr ppszwClientDescription);
        [PreserveSig] int ReleaseWriteLock();
        [PreserveSig] int IsWriteLocked(out IntPtr ppszwClientDescription);
    }

    [ComImport, Guid("C0E8AE96-306E-11D1-AACF-00805FC1270E"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface INetCfgBindingPath {
        [PreserveSig] int IsSamePathAs(INetCfgBindingPath pPath);
        [PreserveSig] int IsSubPathOf(INetCfgBindingPath pPath);
        [PreserveSig] int IsEnabled();
        [PreserveSig] int Enable([MarshalAs(UnmanagedType.Bool)] bool fEnable);
        [PreserveSig] int GetPathToken([MarshalAs(UnmanagedType.LPWStr)] out string ppszwPathToken);
        [PreserveSig] int GetOwner(out INetCfgComponent ppComponent);
        [PreserveSig] int GetDepth(out uint pcInterfaces);
        [PreserveSig] int EnumBindingInterfaces(out IntPtr ppenumInterface);
    }

    [ComImport, Guid("C0E8AE91-306E-11D1-AACF-00805FC1270E"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IEnumNetCfgBindingPath {
        [PreserveSig] int Next(uint celt, [MarshalAs(UnmanagedType.LPArray, SizeParamIndex = 0), Out] INetCfgBindingPath[] rgelt, out uint pceltFetched);
        [PreserveSig] int Skip(uint celt);
        [PreserveSig] int Reset();
        [PreserveSig] int Clone(out IEnumNetCfgBindingPath ppenum);
    }

    [ComImport, Guid("C0E8AE9E-306E-11D1-AACF-00805FC1270E"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface INetCfgComponentBindings {
        [PreserveSig] int BindTo(INetCfgComponent pnccItem);
        [PreserveSig] int UnbindFrom(INetCfgComponent pnccItem);
        [PreserveSig] int SupportsBindingInterface(uint dwFlags, [MarshalAs(UnmanagedType.LPWStr)] string pszwInterfaceName);
        [PreserveSig] int IsBoundTo(INetCfgComponent pnccItem);
        [PreserveSig] int IsBindableTo(INetCfgComponent pnccItem);
        [PreserveSig] int EnumBindingPaths(uint dwFlags, out IEnumNetCfgBindingPath ppIEnum);
        [PreserveSig] int MoveBefore(INetCfgBindingPath pncbItemSrc, INetCfgBindingPath pncbItemDest);
        [PreserveSig] int MoveAfter(INetCfgBindingPath pncbItemSrc, INetCfgBindingPath pncbItemDest);
    }

    [ComImport, Guid("C0E8AE99-306E-11D1-AACF-00805FC1270E"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface INetCfgComponent {
        [PreserveSig] int GetDisplayName([MarshalAs(UnmanagedType.LPWStr)] out string ppszwDisplayName);
        [PreserveSig] int SetDisplayName([MarshalAs(UnmanagedType.LPWStr)] string pszwDisplayName);
        [PreserveSig] int GetHelpText([MarshalAs(UnmanagedType.LPWStr)] out string ppszwHelpText);
        [PreserveSig] int GetId([MarshalAs(UnmanagedType.LPWStr)] out string ppszwId);
        [PreserveSig] int GetCharacteristics(out uint pdwCharacteristics);
        [PreserveSig] int GetInstanceGuid(out Guid pGuid);
        [PreserveSig] int GetPnpDevNodeId([MarshalAs(UnmanagedType.LPWStr)] out string ppszwId);
        [PreserveSig] int GetClassGuid(out Guid pGuid);
        [PreserveSig] int GetBindName([MarshalAs(UnmanagedType.LPWStr)] out string ppszwBindName);
        [PreserveSig] int GetDeviceStatus(out uint pulStatus);
        [PreserveSig] int OpenParamKey(out IntPtr phkey);
        [PreserveSig] int RaisePropertyUi(IntPtr hwndParent, uint dwFlags, IntPtr punkContext);
    }

    [ComImport, Guid("C0E8AE92-306E-11D1-AACF-00805FC1270E"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IEnumNetCfgComponent {
        [PreserveSig] int Next(uint celt, [MarshalAs(UnmanagedType.LPArray, SizeParamIndex = 0), Out] INetCfgComponent[] rgelt, out uint pceltFetched);
        [PreserveSig] int Skip(uint celt);
        [PreserveSig] int Reset();
        [PreserveSig] int Clone(out IEnumNetCfgComponent ppenum);
    }

    [ComImport, Guid("C0E8AE93-306E-11D1-AACF-00805FC1270E"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface INetCfg {
        [PreserveSig] int Initialize(IntPtr pvReserved);
        [PreserveSig] int Uninitialize();
        [PreserveSig] int Apply();
        [PreserveSig] int Cancel();
        [PreserveSig] int EnumComponents(ref Guid pguidClass, out IEnumNetCfgComponent ppenumComponent);
        [PreserveSig] int FindComponent([MarshalAs(UnmanagedType.LPWStr)] string pszwInfId, out INetCfgComponent pComponent);
        [PreserveSig] int QueryNetCfgClass(ref Guid pguidClass, ref Guid riid, out IntPtr ppvObject);
    }

    [ComImport, Guid("5B035261-40F9-11D1-AAEC-00805FC1270E")]
    class CNetCfg {}

    public static class Bindings {
        private static void SafeRelease(object comObj) {
            if (comObj != null && Marshal.IsComObject(comObj)) {
                try { Marshal.ReleaseComObject(comObj); } catch {}
            }
        }

        private static INetCfgComponent FindAdapter(INetCfg netCfg, Guid targetGuid) {
            Guid guidNet = new Guid("4d36e972-e325-11ce-bfc1-08002be10318");
            IEnumNetCfgComponent enumComp = null;
            try {
                if (netCfg.EnumComponents(ref guidNet, out enumComp) != 0 || enumComp == null) return null;
                var arr = new INetCfgComponent[1];
                uint fetched;
                while (enumComp.Next(1, arr, out fetched) == 0 && fetched == 1) {
                    INetCfgComponent comp = arr[0];
                    arr[0] = null;
                    Guid g;
                    if (comp != null && comp.GetInstanceGuid(out g) == 0 && g == targetGuid) {
                        return comp;
                    }
                    SafeRelease(comp);
                }
            } finally {
                SafeRelease(enumComp);
            }
            return null;
        }

        public static Dictionary<string, bool> GetBindings(string adapterGuidStr, string[] componentIds) {
            var res = new Dictionary<string, bool>(StringComparer.OrdinalIgnoreCase);
            if (componentIds == null || componentIds.Length == 0) return res;
            Guid targetGuid = new Guid(adapterGuidStr);
            INetCfg netCfg = (INetCfg)new CNetCfg();
            bool initialized = false;
            try {
                if (netCfg.Initialize(IntPtr.Zero) != 0) throw new Exception("INetCfg.Initialize failed");
                initialized = true;
                INetCfgComponent adapterComp = null;
                IEnumNetCfgBindingPath ep = null;
                try {
                    adapterComp = FindAdapter(netCfg, targetGuid);
                    if (adapterComp == null) throw new Exception("Adapter GUID not found in INetCfg");
                    INetCfgComponentBindings ab = (INetCfgComponentBindings)adapterComp;
                    if (ab.EnumBindingPaths(1 /* EBP_ABOVE */, out ep) == 0 && ep != null) {
                        var pArr = new INetCfgBindingPath[1];
                        uint fetched;
                        while (ep.Next(1, pArr, out fetched) == 0 && fetched == 1) {
                            INetCfgBindingPath path = pArr[0];
                            pArr[0] = null;
                            INetCfgComponent owner = null;
                            try {
                                string ownerId;
                                if (path != null && path.GetOwner(out owner) == 0 && owner != null && owner.GetId(out ownerId) == 0 && ownerId != null) {
                                    for (int i = 0; i < componentIds.Length; i++) {
                                        if (string.Equals(ownerId, componentIds[i], StringComparison.OrdinalIgnoreCase)) {
                                            bool en = (path.IsEnabled() == 0);
                                            if (!res.ContainsKey(componentIds[i]) || en) res[componentIds[i]] = en;
                                            break;
                                        }
                                    }
                                }
                            } finally {
                                SafeRelease(owner);
                                SafeRelease(path);
                            }
                        }
                    }
                } finally {
                    SafeRelease(ep);
                    SafeRelease(adapterComp);
                }
            } finally {
                if (initialized) {
                    try { netCfg.Uninitialize(); } catch {}
                }
                SafeRelease(netCfg);
            }
            return res;
        }

        public static int SetBindings(string adapterGuidStr, string[] componentIds, bool[] enableStates) {
            if (componentIds == null || enableStates == null || componentIds.Length != enableStates.Length) {
                throw new ArgumentException("componentIds and enableStates must be non-null and equal length.");
            }
            if (componentIds.Length == 0) return 0;

            Guid targetGuid = new Guid(adapterGuidStr);
            INetCfg netCfg = (INetCfg)new CNetCfg();
            INetCfgLock cfgLock = (INetCfgLock)netCfg;
            bool locked = false;
            bool initialized = false;
            int changed = 0;
            try {
                IntPtr lockedBy = IntPtr.Zero;
                int hr = cfgLock.AcquireWriteLock(5000, "WirelessSerialBridge", out lockedBy);
                if (lockedBy != IntPtr.Zero) Marshal.FreeCoTaskMem(lockedBy);
                if (hr != 0) throw new Exception("AcquireWriteLock failed: 0x" + hr.ToString("X"));
                locked = true;

                hr = netCfg.Initialize(IntPtr.Zero);
                if (hr != 0) throw new Exception("Initialize failed: 0x" + hr.ToString("X"));
                initialized = true;

                INetCfgComponent adapterComp = null;
                IEnumNetCfgBindingPath ep = null;
                try {
                    adapterComp = FindAdapter(netCfg, targetGuid);
                    if (adapterComp == null) throw new Exception("Adapter GUID not found in INetCfg");
                    INetCfgComponentBindings ab = (INetCfgComponentBindings)adapterComp;
                    if (ab.EnumBindingPaths(1 /* EBP_ABOVE */, out ep) == 0 && ep != null) {
                        var pArr = new INetCfgBindingPath[1];
                        uint fetched;
                        while (ep.Next(1, pArr, out fetched) == 0 && fetched == 1) {
                            INetCfgBindingPath path = pArr[0];
                            pArr[0] = null;
                            INetCfgComponent owner = null;
                            try {
                                string ownerId;
                                if (path != null && path.GetOwner(out owner) == 0 && owner != null && owner.GetId(out ownerId) == 0 && ownerId != null) {
                                    for (int i = 0; i < componentIds.Length; i++) {
                                        if (string.Equals(ownerId, componentIds[i], StringComparison.OrdinalIgnoreCase)) {
                                            bool cur = (path.IsEnabled() == 0);
                                            if (cur != enableStates[i]) {
                                                int enHr = path.Enable(enableStates[i]);
                                                if (enHr == 0) {
                                                    changed++;
                                                }
                                            }
                                            break;
                                        }
                                    }
                                }
                            } finally {
                                SafeRelease(owner);
                                SafeRelease(path);
                            }
                        }
                    }
                    if (changed > 0) {
                        hr = netCfg.Apply();
                        if (hr < 0) {
                            try { netCfg.Cancel(); } catch {}
                            throw new Exception("INetCfg.Apply failed: 0x" + hr.ToString("X"));
                        }
                    }
                } catch {
                    try { netCfg.Cancel(); } catch {}
                    throw;
                } finally {
                    SafeRelease(ep);
                    SafeRelease(adapterComp);
                }
            } finally {
                if (initialized) {
                    try { netCfg.Uninitialize(); } catch {}
                }
                if (locked) {
                    try { cfgLock.ReleaseWriteLock(); } catch {}
                }
                SafeRelease(netCfg);
            }
            return changed;
        }
    }

    // =========================================================================
    // 2. Fast SetupAPI / CfgMgr32 PnP Device Control & *MSLOOP Installer
    // =========================================================================
    public sealed class NetDeviceInfo {
        public string InstanceId { get; set; }
        public string FriendlyName { get; set; }
        public string DeviceDesc { get; set; }
        public string[] HardwareIds { get; set; }
        public bool IsOk { get; set; }
        public bool IsDisabled { get; set; }
        public uint StatusCode { get; set; }
        public uint ProblemCode { get; set; }
    }

    public static class DeviceControl {
        public const int HelperVersion = 2;

        private static readonly Guid GUID_DEVCLASS_NET = new Guid("4d36e972-e325-11ce-bfc1-08002be10318");
        private static readonly IntPtr INVALID_HANDLE_VALUE = new IntPtr(-1);

        private const int ERROR_INSUFFICIENT_BUFFER = 122;

        private const uint DIGCF_PRESENT = 0x00000002;
        private const uint SPDRP_DEVICEDESC = 0x00000000;
        private const uint SPDRP_HARDWAREID = 0x00000001;
        private const uint SPDRP_FRIENDLYNAME = 0x0000000C;

        private const uint DIF_REMOVE = 0x00000005;
        private const uint DIF_PROPERTYCHANGE = 0x00000012;
        private const uint DIF_REGISTERDEVICE = 0x00000019;
        private const uint DICS_ENABLE = 0x00000001;
        private const uint DICS_DISABLE = 0x00000002;
        private const uint DICS_PROPCHANGE = 0x00000003;
        private const uint DICS_FLAG_GLOBAL = 0x00000001;
        private const uint DICS_FLAG_CONFIGSPECIFIC = 0x00000002;

        private const uint DI_NEEDRESTART = 0x00000080;
        private const uint DI_NEEDREBOOT = 0x00000100;

        private const uint DN_STARTED = 0x00000008;
        private const uint DN_HAS_PROBLEM = 0x00000400;
        private const uint CM_PROB_DISABLED = 0x00000016; // 22

        [StructLayout(LayoutKind.Sequential)]
        public struct SP_DEVINFO_DATA {
            public int cbSize;
            public Guid ClassGuid;
            public uint DevInst;
            public IntPtr Reserved;
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct SP_CLASSINSTALL_HEADER {
            public int cbSize;
            public uint InstallFunction;
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct SP_PROPCHANGE_PARAMS {
            public SP_CLASSINSTALL_HEADER ClassInstallHeader;
            public uint StateChange;
            public uint Scope;
            public uint HwProfile;
        }

        [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
        public struct SP_DEVINSTALL_PARAMS_W {
            public int cbSize;
            public uint Flags;
            public uint FlagsEx;
            public IntPtr hwndParent;
            public IntPtr InstallMsgHandler;
            public IntPtr InstallMsgHandlerContext;
            public IntPtr FileQueue;
            public UIntPtr ClassInstallReserved;
            public uint Reserved;
            [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 260)]
            public string DriverPath;
        }

        [DllImport("setupapi.dll", SetLastError = true)]
        static extern IntPtr SetupDiCreateDeviceInfoList(ref Guid ClassGuid, IntPtr hwndParent);

        [DllImport("setupapi.dll", SetLastError = true)]
        static extern IntPtr SetupDiCreateDeviceInfoList(IntPtr ClassGuid, IntPtr hwndParent);

        [DllImport("setupapi.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        static extern IntPtr SetupDiGetClassDevsW(ref Guid ClassGuid, string Enumerator, IntPtr hwndParent, uint Flags);

        [DllImport("setupapi.dll", SetLastError = true)]
        static extern bool SetupDiEnumDeviceInfo(IntPtr DeviceInfoSet, uint MemberIndex, ref SP_DEVINFO_DATA DeviceInfoData);

        [DllImport("setupapi.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        static extern bool SetupDiOpenDeviceInfoW(
            IntPtr DeviceInfoSet, string DeviceInstanceId, IntPtr hwndParent, uint OpenFlags, ref SP_DEVINFO_DATA DeviceInfoData);

        [DllImport("setupapi.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        static extern bool SetupDiGetDeviceInstanceIdW(
            IntPtr DeviceInfoSet, ref SP_DEVINFO_DATA DeviceInfoData,
            StringBuilder DeviceInstanceId, uint DeviceInstanceIdSize, out uint RequiredSize);

        [DllImport("setupapi.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        static extern bool SetupDiGetDeviceRegistryPropertyW(
            IntPtr DeviceInfoSet, ref SP_DEVINFO_DATA DeviceInfoData, uint Property,
            out uint PropertyRegDataType, byte[] PropertyBuffer, uint PropertyBufferSize, out uint RequiredSize);

        [DllImport("setupapi.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        static extern bool SetupDiGetDeviceInstallParamsW(
            IntPtr DeviceInfoSet, ref SP_DEVINFO_DATA DeviceInfoData, ref SP_DEVINSTALL_PARAMS_W DeviceInstallParams);

        [DllImport("setupapi.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        static extern bool SetupDiCreateDeviceInfoW(
            IntPtr DeviceInfoSet, string DeviceName, ref Guid ClassGuid,
            IntPtr DeviceDescription, IntPtr hwndParent, uint CreationFlags, ref SP_DEVINFO_DATA DeviceInfoData);

        [DllImport("setupapi.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        static extern bool SetupDiSetDeviceRegistryPropertyW(
            IntPtr DeviceInfoSet, ref SP_DEVINFO_DATA DeviceInfoData, uint Property,
            byte[] PropertyBuffer, uint PropertyBufferSize);

        [DllImport("setupapi.dll", SetLastError = true)]
        static extern bool SetupDiSetClassInstallParamsW(
            IntPtr DeviceInfoSet, ref SP_DEVINFO_DATA DeviceInfoData,
            ref SP_PROPCHANGE_PARAMS ClassInstallParams, int ClassInstallParamsSize);

        [DllImport("setupapi.dll", SetLastError = true)]
        static extern bool SetupDiCallClassInstaller(uint InstallFunction, IntPtr DeviceInfoSet, ref SP_DEVINFO_DATA DeviceInfoData);

        [DllImport("setupapi.dll", SetLastError = true)]
        static extern bool SetupDiDestroyDeviceInfoList(IntPtr DeviceInfoSet);

        [DllImport("cfgmgr32.dll", SetLastError = false)]
        static extern uint CM_Get_DevNode_Status(out uint pulStatus, out uint pulProblemNumber, uint dnDevInst, uint ulFlags);

        [DllImport("newdev.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        static extern bool UpdateDriverForPlugAndPlayDevicesW(
            IntPtr hwndParent, string HardwareId, string FullInfPath, uint InstallFlags, out bool bRebootRequired);

        private static string GetStringProp(IntPtr devInfo, ref SP_DEVINFO_DATA devData, uint prop) {
            uint regType;
            uint reqSize;
            byte[] buf = new byte[512];
            if (!SetupDiGetDeviceRegistryPropertyW(devInfo, ref devData, prop, out regType, buf, (uint)buf.Length, out reqSize)) {
                int err = Marshal.GetLastWin32Error();
                if (err == ERROR_INSUFFICIENT_BUFFER && reqSize > (uint)buf.Length && reqSize < 65536) {
                    buf = new byte[reqSize];
                    if (!SetupDiGetDeviceRegistryPropertyW(devInfo, ref devData, prop, out regType, buf, (uint)buf.Length, out reqSize)) {
                        return "";
                    }
                } else {
                    return "";
                }
            }
            int byteLen = Math.Min((int)reqSize, buf.Length);
            if (byteLen < 2) return "";
            return Encoding.Unicode.GetString(buf, 0, byteLen).TrimEnd('\0');
        }

        private static string[] GetMultiStringProp(IntPtr devInfo, ref SP_DEVINFO_DATA devData, uint prop) {
            uint regType;
            uint reqSize;
            byte[] buf = new byte[1024];
            if (!SetupDiGetDeviceRegistryPropertyW(devInfo, ref devData, prop, out regType, buf, (uint)buf.Length, out reqSize)) {
                int err = Marshal.GetLastWin32Error();
                if (err == ERROR_INSUFFICIENT_BUFFER && reqSize > (uint)buf.Length && reqSize < 65536) {
                    buf = new byte[reqSize];
                    if (!SetupDiGetDeviceRegistryPropertyW(devInfo, ref devData, prop, out regType, buf, (uint)buf.Length, out reqSize)) {
                        return new string[0];
                    }
                } else {
                    return new string[0];
                }
            }
            int byteLen = Math.Min((int)reqSize, buf.Length);
            if (byteLen < 2) return new string[0];
            string raw = Encoding.Unicode.GetString(buf, 0, byteLen);
            return raw.Split(new char[] { '\0' }, StringSplitOptions.RemoveEmptyEntries);
        }

        // Matches HardwareIDs case-insensitively (exact or substring, e.g. "*MSLOOP" or "vwifimp_wfd")
        // OR FriendlyName/DeviceDesc substring (fallback). Locale-independent when hardwareIdMatch is used.
        public static NetDeviceInfo[] FindNetDevices(string hardwareIdMatch, string nameSubstring, bool presentOnly) {
            var results = new List<NetDeviceInfo>();
            Guid netGuid = GUID_DEVCLASS_NET;
            uint flags = presentOnly ? DIGCF_PRESENT : 0;
            IntPtr devInfo = SetupDiGetClassDevsW(ref netGuid, null, IntPtr.Zero, flags);
            if (devInfo == INVALID_HANDLE_VALUE) return results.ToArray();
            try {
                SP_DEVINFO_DATA devData = new SP_DEVINFO_DATA();
                devData.cbSize = Marshal.SizeOf(typeof(SP_DEVINFO_DATA));
                for (uint idx = 0; SetupDiEnumDeviceInfo(devInfo, idx, ref devData); idx++) {
                    string friendly = GetStringProp(devInfo, ref devData, SPDRP_FRIENDLYNAME);
                    string desc = GetStringProp(devInfo, ref devData, SPDRP_DEVICEDESC);
                    string[] hwIds = GetMultiStringProp(devInfo, ref devData, SPDRP_HARDWAREID);

                    bool matched = false;
                    if (string.IsNullOrEmpty(hardwareIdMatch) && string.IsNullOrEmpty(nameSubstring)) {
                        matched = true;
                    } else {
                        if (!string.IsNullOrEmpty(hardwareIdMatch)) {
                            for (int h = 0; h < hwIds.Length; h++) {
                                if (hwIds[h].IndexOf(hardwareIdMatch, StringComparison.OrdinalIgnoreCase) >= 0) {
                                    matched = true;
                                    break;
                                }
                            }
                        }
                        if (!matched && !string.IsNullOrEmpty(nameSubstring)) {
                            if ((!string.IsNullOrEmpty(friendly) && friendly.IndexOf(nameSubstring, StringComparison.OrdinalIgnoreCase) >= 0) ||
                                (!string.IsNullOrEmpty(desc) && desc.IndexOf(nameSubstring, StringComparison.OrdinalIgnoreCase) >= 0)) {
                                matched = true;
                            }
                        }
                    }
                    if (!matched) continue;

                    StringBuilder idSb = new StringBuilder(512);
                    uint req = 0;
                    string instId = "";
                    if (SetupDiGetDeviceInstanceIdW(devInfo, ref devData, idSb, (uint)idSb.Capacity, out req)) {
                        instId = idSb.ToString();
                    }

                    uint st = 0, prob = 0;
                    uint cmRc = CM_Get_DevNode_Status(out st, out prob, devData.DevInst, 0);
                    bool isDisabled = (cmRc == 0) && (prob == CM_PROB_DISABLED);
                    bool isOk = (cmRc == 0) && (prob == 0) && ((st & DN_HAS_PROBLEM) == 0) && ((st & DN_STARTED) != 0);

                    results.Add(new NetDeviceInfo {
                        InstanceId = instId,
                        FriendlyName = string.IsNullOrEmpty(friendly) ? desc : friendly,
                        DeviceDesc = desc,
                        HardwareIds = hwIds,
                        IsOk = isOk,
                        IsDisabled = isDisabled,
                        StatusCode = st,
                        ProblemCode = prob
                    });
                }
            } finally {
                SetupDiDestroyDeviceInfoList(devInfo);
            }
            return results.ToArray();
        }

        private static bool ApplyPropChange(IntPtr devInfo, ref SP_DEVINFO_DATA devData, uint stateChange, uint scope) {
            SP_PROPCHANGE_PARAMS pcp = new SP_PROPCHANGE_PARAMS();
            pcp.ClassInstallHeader = new SP_CLASSINSTALL_HEADER {
                cbSize = Marshal.SizeOf(typeof(SP_CLASSINSTALL_HEADER)),
                InstallFunction = DIF_PROPERTYCHANGE
            };
            pcp.StateChange = stateChange;
            pcp.Scope = scope;
            pcp.HwProfile = 0;
            if (!SetupDiSetClassInstallParamsW(devInfo, ref devData, ref pcp, Marshal.SizeOf(typeof(SP_PROPCHANGE_PARAMS)))) {
                return false;
            }
            return SetupDiCallClassInstaller(DIF_PROPERTYCHANGE, devInfo, ref devData);
        }

        public static bool SetDeviceState(string instanceId, bool enable) {
            if (string.IsNullOrEmpty(instanceId)) return false;
            IntPtr devInfo = SetupDiCreateDeviceInfoList(IntPtr.Zero, IntPtr.Zero);
            if (devInfo == INVALID_HANDLE_VALUE) return false;
            try {
                SP_DEVINFO_DATA devData = new SP_DEVINFO_DATA();
                devData.cbSize = Marshal.SizeOf(typeof(SP_DEVINFO_DATA));
                if (!SetupDiOpenDeviceInfoW(devInfo, instanceId, IntPtr.Zero, 0, ref devData)) {
                    return false;
                }
                if (enable) {
                    // Match Microsoft devcon: apply DICS_FLAG_GLOBAL then DICS_FLAG_CONFIGSPECIFIC
                    bool okGlobal = ApplyPropChange(devInfo, ref devData, DICS_ENABLE, DICS_FLAG_GLOBAL);
                    bool okCfg = ApplyPropChange(devInfo, ref devData, DICS_ENABLE, DICS_FLAG_CONFIGSPECIFIC);
                    return okGlobal || okCfg;
                }
                return ApplyPropChange(devInfo, ref devData, DICS_DISABLE, DICS_FLAG_GLOBAL);
            } finally {
                SetupDiDestroyDeviceInfoList(devInfo);
            }
        }

        public static bool RestartDevice(string instanceId) {
            if (string.IsNullOrEmpty(instanceId)) return false;
            IntPtr devInfo = SetupDiCreateDeviceInfoList(IntPtr.Zero, IntPtr.Zero);
            if (devInfo == INVALID_HANDLE_VALUE) return false;
            try {
                SP_DEVINFO_DATA devData = new SP_DEVINFO_DATA();
                devData.cbSize = Marshal.SizeOf(typeof(SP_DEVINFO_DATA));
                if (!SetupDiOpenDeviceInfoW(devInfo, instanceId, IntPtr.Zero, 0, ref devData)) {
                    return false;
                }
                if (!ApplyPropChange(devInfo, ref devData, DICS_PROPCHANGE, DICS_FLAG_GLOBAL)) {
                    return false;
                }
                SP_DEVINSTALL_PARAMS_W dip = new SP_DEVINSTALL_PARAMS_W();
                dip.cbSize = Marshal.SizeOf(typeof(SP_DEVINSTALL_PARAMS_W));
                if (SetupDiGetDeviceInstallParamsW(devInfo, ref devData, ref dip)) {
                    if ((dip.Flags & (DI_NEEDREBOOT | DI_NEEDRESTART)) != 0) {
                        return false;
                    }
                }
                return true;
            } finally {
                SetupDiDestroyDeviceInfoList(devInfo);
            }
        }

        public static void InstallLoopback(string infPath) {
            Guid netGuid = GUID_DEVCLASS_NET;
            IntPtr devInfo = SetupDiCreateDeviceInfoList(ref netGuid, IntPtr.Zero);
            if (devInfo == INVALID_HANDLE_VALUE)
                throw new InvalidOperationException("SetupDiCreateDeviceInfoList failed: " + Marshal.GetLastWin32Error());
            try {
                SP_DEVINFO_DATA devData = new SP_DEVINFO_DATA();
                devData.cbSize = Marshal.SizeOf(typeof(SP_DEVINFO_DATA));
                if (!SetupDiCreateDeviceInfoW(devInfo, "Net", ref netGuid, IntPtr.Zero, IntPtr.Zero, 1, ref devData))
                    throw new InvalidOperationException("SetupDiCreateDeviceInfoW failed: " + Marshal.GetLastWin32Error());

                byte[] hwBytes = Encoding.Unicode.GetBytes("*MSLOOP\0\0");
                if (!SetupDiSetDeviceRegistryPropertyW(devInfo, ref devData, SPDRP_HARDWAREID, hwBytes, (uint)hwBytes.Length))
                    throw new InvalidOperationException("SetupDiSetDeviceRegistryPropertyW failed: " + Marshal.GetLastWin32Error());

                if (!SetupDiCallClassInstaller(DIF_REGISTERDEVICE, devInfo, ref devData))
                    throw new InvalidOperationException("SetupDiCallClassInstaller(DIF_REGISTERDEVICE) failed: " + Marshal.GetLastWin32Error());

                bool reboot = false;
                if (!UpdateDriverForPlugAndPlayDevicesW(IntPtr.Zero, "*MSLOOP", infPath, 1, out reboot)) {
                    int err = Marshal.GetLastWin32Error();
                    // Clean up the registered devnode so a failed driver install never leaves a ghost *MSLOOP
                    try { SetupDiCallClassInstaller(DIF_REMOVE, devInfo, ref devData); } catch {}
                    throw new InvalidOperationException("UpdateDriverForPlugAndPlayDevicesW failed: " + err);
                }
            } finally {
                SetupDiDestroyDeviceInfoList(devInfo);
            }
        }
    }

    // =========================================================================
    // 3. Offline NCSI DNS:53 + HTTP:80 Responder (Standalone CLI Fallback)
    // =========================================================================
    public sealed class OfflineNcsiResponderV2 : IDisposable {
        private readonly IPAddress _bindIp;
        private UdpClient _dns;
        private TcpListener _http;
        private volatile bool _running;
        private Thread _dnsThread;
        private Thread _httpThread;
        private int _dnsHits;
        private int _httpHits;

        public bool DnsBound { get; private set; }
        public bool HttpBound { get; private set; }
        public int DnsHits { get { return Volatile.Read(ref _dnsHits); } }
        public int HttpHits { get { return Volatile.Read(ref _httpHits); } }
        public string LastBindError { get; private set; }

        public OfflineNcsiResponderV2(string bindIp) {
            _bindIp = IPAddress.Parse(bindIp);
            LastBindError = "";
        }

        public void Start() {
            _running = true;
            string dnsErr = "";
            for (int attempt = 0; attempt < 5 && !DnsBound; attempt++) {
                try {
                    _dns = new UdpClient();
                    _dns.Client.SetSocketOption(SocketOptionLevel.Socket, SocketOptionName.ReuseAddress, true);
                    _dns.Client.Bind(new IPEndPoint(_bindIp, 53));
                    DnsBound = true;
                    dnsErr = "";
                    _dnsThread = new Thread(DnsLoop) { IsBackground = true };
                    _dnsThread.Start();
                } catch (Exception ex) {
                    dnsErr = "DNS:53 " + ex.Message;
                    try { if (_dns != null) _dns.Close(); } catch {}
                    _dns = null;
                    Thread.Sleep(200);
                }
            }
            string httpErr = "";
            for (int attempt = 0; attempt < 5 && !HttpBound; attempt++) {
                try {
                    _http = new TcpListener(_bindIp, 80);
                    _http.Server.SetSocketOption(SocketOptionLevel.Socket, SocketOptionName.ReuseAddress, true);
                    _http.Start();
                    HttpBound = true;
                    httpErr = "";
                    _httpThread = new Thread(HttpLoop) { IsBackground = true };
                    _httpThread.Start();
                } catch (Exception ex) {
                    httpErr = "HTTP:80 " + ex.Message;
                    try { if (_http != null) _http.Stop(); } catch {}
                    _http = null;
                    Thread.Sleep(200);
                }
            }
            LastBindError = (dnsErr.Length > 0 && httpErr.Length > 0) ? (dnsErr + "; " + httpErr) : (dnsErr + httpErr);
        }

        private void DnsLoop() {
            while (_running && _dns != null) {
                try {
                    IPEndPoint remote = new IPEndPoint(IPAddress.Any, 0);
                    byte[] req = _dns.Receive(ref remote);
                    Interlocked.Increment(ref _dnsHits);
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
                        Interlocked.Increment(ref _httpHits);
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
