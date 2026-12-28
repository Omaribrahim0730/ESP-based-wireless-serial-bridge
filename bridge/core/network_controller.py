"""Unified PC Wi-Fi, Offline Mobile Hotspot, and 1-Click Mode Switcher Orchestrator.

Owns single-pass mode transitions between:
  - PC Mobile Hotspot Mode (ESP in STA + 11N/MCS1/82 + Low-Latency Wi-Fi + 2.4 GHz PC Hotspot)
  - ESP SoftAP Mode (ESP in AP + 11G/12M/82 + laptop Wi-Fi connected to ESP SoftAP)
plus reliable multi-method ESP discovery on Hotspot subnets (UDP 2424 + ARP/TCP-24 fallback).
"""

from dataclasses import dataclass, field
import base64
import ctypes
import json
import os
import re
import subprocess
import tempfile
import threading
import time

from .esp_control import discover_esp, send_esp_control_command

DEFAULT_STA_PRESET = {
    "phy": "11N",
    "rate": "MCS1",
    "power": "82",
}

DEFAULT_AP_PRESET = {
    "phy": "11G",
    "rate": "12M",
    "power": "82",
}

VALID_STA_PRESET_RATES = {
    "11N": ("MCS0", "MCS1", "MCS2", "MCS3", "MCS4", "MCS5", "MCS6", "MCS7", "MCS7S", "AUTO"),
    "11G": ("6M", "9M", "12M", "18M", "24M", "36M", "48M", "54M", "AUTO"),
    "11B": ("1M", "2M", "5.5M", "11M", "AUTO"),
}

VALID_AP_PRESET_RATES = {
    "11G": ("6M", "9M", "12M", "18M", "24M", "36M", "48M", "54M", "AUTO"),
    "11B": ("1M", "2M", "5.5M", "11M", "AUTO"),
}

VALID_POWER_CODES = ("82", "68", "52", "40")


def sanitize_rf_preset(preset: dict, for_mode: str = "STA") -> dict:
    """Validate and normalize an RF preset dictionary ({phy, rate, power})."""
    is_sta = str(for_mode or "STA").upper() == "STA"
    defaults = DEFAULT_STA_PRESET if is_sta else DEFAULT_AP_PRESET
    valid_map = VALID_STA_PRESET_RATES if is_sta else VALID_AP_PRESET_RATES

    raw = preset if isinstance(preset, dict) else {}
    phy = str(raw.get("phy", defaults["phy"]) or defaults["phy"]).strip().upper()
    if phy not in valid_map:
        phy = defaults["phy"]

    rate = str(raw.get("rate", defaults["rate"]) or defaults["rate"]).strip().upper()
    if rate not in valid_map[phy]:
        rate = defaults["rate"] if defaults["rate"] in valid_map[phy] else valid_map[phy][0]

    power = str(raw.get("power", defaults["power"]) or defaults["power"]).strip()
    if power not in VALID_POWER_CODES:
        try:
            p_int = int(power)
            power = str(max(0, min(82, p_int)))
        except (ValueError, TypeError):
            power = defaults["power"]

    return {"phy": phy, "rate": rate, "power": power}


def validate_wifi_credential(value: str, label: str, min_len: int, max_len: int, allow_empty: bool = False):
    """Validate SSID or WPA2 password against length and forbidden control/quote chars."""
    s = str(value or "").strip()
    if not s:
        if allow_empty:
            return None
        return f"{label} cannot be empty."
    if any(ch in s for ch in ('"', "\r", "\n")):
        return f"{label} cannot contain double-quotes or newline characters."
    if len(s) < min_len or len(s) > max_len:
        return f"{label} must be between {min_len} and {max_len} characters."
    return None


def ps_quote(s: str) -> str:
    """Safely single-quote a string literal for PowerShell."""
    return "'" + str(s).replace("'", "''") + "'"


def parse_arp_subnet_ips(arp_output: str, subnet_prefix: str = "192.168.137.") -> list:
    """Extract unique host IPv4 addresses on `subnet_prefix` from `arp -a` output.

    Excludes gateway (`.1`), network (`.0`), and broadcast (`.255`) addresses.
    """
    if not arp_output:
        return []
    found = []
    seen = set()
    escaped = re.escape(subnet_prefix)
    for m in re.finditer(rf"\b({escaped}(\d{{1,3}}))\b", arp_output):
        ip = m.group(1)
        last_octet = int(m.group(2))
        if last_octet in (0, 1, 255) or last_octet > 254:
            continue
        if ip not in seen:
            seen.add(ip)
            found.append(ip)
    return found


def parse_esp_status_kv(raw_line: str) -> dict:
    """Parse KEY=VALUE / KEY=\"VALUE\" tokens from an ESP +STATUS or +QUERY response."""
    cfg = {}
    if not raw_line:
        return cfg
    for m in re.finditer(r'([A-Z_]+)=(?:"([^"]*)"|([^,\r\n]+))', raw_line):
        cfg[m.group(1)] = m.group(2) if m.group(2) is not None else m.group(3)
    return cfg


def is_process_admin() -> bool:
    """Return True if the current Windows process has Administrator privileges."""
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def query_windows_wifi_info() -> dict:
    """Query current Windows Wi-Fi interface state via `netsh wlan show interfaces` (locale-resilient)."""
    info = {"connected": False, "ssid": "", "band": "2.4 GHz", "iface": ""}
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        res = subprocess.run(
            ["netsh", "wlan", "show", "interfaces"],
            capture_output=True,
            text=True,
            timeout=3,
            creationflags=flags,
        )
        has_bssid = False
        for line in (res.stdout or "").splitlines():
            m_name = re.match(r"^\s+(?:Name|Interface name)\s*:\s*(.+)$", line, re.IGNORECASE)
            if m_name and not info["iface"]:
                info["iface"] = m_name.group(1).strip()
            elif re.match(r"^\s+State\s*:\s*connected\b", line, re.IGNORECASE):
                info["connected"] = True
            elif re.match(r"^\s+(?:AP\s+)?BSSID\s*:\s*([0-9a-f]{2}(?::[0-9a-f]{2}){5})", line, re.IGNORECASE):
                has_bssid = True
            elif re.match(r"^\s+SSID\s*:\s*(.+)$", line, re.IGNORECASE) and not re.match(
                r"^\s+(?:AP\s+)?BSSID", line, re.IGNORECASE
            ):
                info["ssid"] = line.split(":", 1)[1].strip()
            elif re.search(r"802\.11a\b|802\.11ac\b|5\s*GHz", line, re.IGNORECASE):
                info["band"] = "5 GHz"
            else:
                m_ch = re.match(r"^\s+[^:]+:\s*(\d+)\s*$", line)
                if m_ch and re.search(r"Channel|Kanal|Canal|Canale|Канал", line, re.IGNORECASE):
                    if int(m_ch.group(1)) >= 36:
                        info["band"] = "5 GHz"
        # Locale-independent connected fallback: SSID + BSSID MAC are only present when associated
        if not info["connected"] and info["ssid"] and has_bssid:
            info["connected"] = True
    except Exception:
        pass
    return info


@dataclass
class ModeSwitchResult:
    """Structured outcome returned by 1-click mode switches and ESP Hotspot lookup."""

    ok: bool
    mode: str
    esp_ip: str = ""
    message: str = ""
    warnings: list = field(default_factory=list)
    step_failed: str = ""
    esp_configured: bool = False
    hotspot_active: bool = False
    low_latency_active: bool = False
    hotspot_ip: str = "192.168.137.1"
    loopback_touched: bool = False


class NetworkController:
    """Coordinates ESP config, Low-Latency Wi-Fi, PC Mobile Hotspot, and discovery in a single pass."""

    def __init__(
        self,
        wifi_script_path: str,
        hotspot_script_path: str,
        wifi_backup_path: str,
        hotspot_state_path: str,
        logger=None,
        command_runner=None,
        esp_cmd_sender=None,
        esp_discoverer=None,
        arp_reader=None,
        wifi_info_reader=None,
        admin_checker=None,
    ):
        self.wifi_script_path = wifi_script_path
        self.hotspot_script_path = hotspot_script_path
        self.wifi_backup_path = wifi_backup_path
        self.hotspot_state_path = hotspot_state_path
        self.logger = logger

        self._run_ps_override = command_runner
        self._esp_cmd_sender = esp_cmd_sender or send_esp_control_command
        self._esp_discoverer = esp_discoverer or discover_esp
        self._arp_reader = arp_reader or self._default_read_arp
        self._wifi_info_reader = wifi_info_reader or query_windows_wifi_info
        self._admin_checker = admin_checker or is_process_admin
        self._op_lock = threading.Lock()

    def _log(self, level: str, msg: str):
        if not self.logger:
            return
        fn = getattr(self.logger, level, None) or self.logger.info
        try:
            fn(msg)
        except Exception:
            pass

    @staticmethod
    def _default_read_arp() -> str:
        try:
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            res = subprocess.run(
                ["arp", "-a"],
                capture_output=True,
                text=True,
                timeout=3,
                creationflags=flags,
            )
            return res.stdout or ""
        except Exception:
            return ""

    def _run_ps_command(self, ps_body: str, timeout_s: int = 45, elevate_if_needed: bool = True):
        """Execute a PowerShell body (capturing output even when UAC-elevated) and return (rc, output)."""
        if self._run_ps_override is not None:
            return self._run_ps_override(ps_body, timeout_s)

        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        if self._admin_checker() or not elevate_if_needed:
            res = subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-Command",
                    ps_body,
                ],
                capture_output=True,
                text=True,
                timeout=timeout_s,
                creationflags=flags,
            )
            return res.returncode, ((res.stdout or "") + "\n" + (res.stderr or "")).strip()

        # Non-Admin UAC path: Start-Process -Verb RunAs cannot pipe stdout to the parent, so redirect
        # all streams inside the elevated child to a private temp file and read/delete it after Wait.
        tmp_fd, tmp_out = tempfile.mkstemp(prefix="wsb_uac_", suffix=".log")
        os.close(tmp_fd)
        try:
            wrapped_body = (
                f"$__wsbOut = {ps_quote(tmp_out)}; "
                f"$__wsbRc = 0; "
                f"try {{ & {{ {ps_body} }} *>&1 | Out-File -FilePath $__wsbOut -Encoding utf8; "
                f"$__wsbRc = if ($null -ne $LASTEXITCODE) {{ [int]$LASTEXITCODE }} else {{ 0 }} }} "
                f"catch {{ $_.Exception.Message | Out-File -FilePath $__wsbOut -Encoding utf8 -Append; $__wsbRc = 1 }}; "
                f"exit $__wsbRc"
            )
            b64 = base64.b64encode(wrapped_body.encode("utf-16le")).decode("ascii")
            wrapper = (
                "try { "
                f"$p = Start-Process powershell.exe -ArgumentList '-NoProfile -ExecutionPolicy Bypass -EncodedCommand {b64}' "
                "-Verb RunAs -WindowStyle Hidden -Wait -PassThru -ErrorAction Stop; "
                "if ($null -eq $p) { exit 1 }; exit $p.ExitCode "
                "} catch { exit 1 }"
            )
            res = subprocess.run(
                ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", wrapper],
                capture_output=True,
                text=True,
                timeout=timeout_s + 15,
                creationflags=flags,
            )
            captured = ""
            if os.path.isfile(tmp_out):
                try:
                    with open(tmp_out, "r", encoding="utf-8-sig", errors="replace") as f:
                        captured = f.read().strip()
                except Exception:
                    pass
            if not captured:
                captured = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()
            return res.returncode, captured
        finally:
            try:
                if os.path.isfile(tmp_out):
                    os.remove(tmp_out)
            except Exception:
                pass

    def _read_json_file(self, path: str) -> dict:
        if not path or not os.path.isfile(path):
            return {}
        try:
            with open(path, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _send_esp_cmd(self, host: str, cmd: str, timeout: float = 2.5, engine=None) -> str:
        try:
            if (
                engine is not None
                and hasattr(engine, "is_connected")
                and engine.is_connected()
                and getattr(engine, "esp_host", host) == host
            ):
                return engine.send_control_command(cmd, expect_prefix=None, timeout=timeout) or ""
            return self._esp_cmd_sender(host, cmd, timeout=timeout) or ""
        except Exception as e:
            return f"ERR {e}"

    def probe_esp_status(self, host: str, timeout: float = 1.2, engine=None):
        """Return parsed ESP status dict if reachable on TCP Port 24, else None."""
        if not host:
            return None
        reply = self._send_esp_cmd(host, "QUERY", timeout=timeout, engine=engine)
        if reply and ("+STATUS:" in reply or "+QUERY:" in reply or "MODE=" in reply):
            return parse_esp_status_kv(reply)
        return None

    def configure_esp_for_hotspot(
        self,
        esp_host: str,
        hotspot_ssid: str,
        hotspot_pass: str,
        sta_preset: dict,
        restart_delay_s: int = 8,
        engine=None,
    ):
        """Configure a reachable ESP for STA mode + saved STA RF preset + delayed RESTART.

        Returns `(configured: bool, delayed_restart_host: str | None, detail: str)`.
        """
        preset = sanitize_rf_preset(sta_preset, for_mode="STA")
        ssid_clean = (hotspot_ssid or "").strip()
        pass_clean = (hotspot_pass or "").strip()
        delay_s = max(0, min(30, int(restart_delay_s)))

        for err in (
            validate_wifi_credential(ssid_clean, "Hotspot SSID", 1, 32),
            validate_wifi_credential(pass_clean, "Hotspot password", 8, 63),
        ):
            if err:
                return False, None, err

        eff_host = (esp_host or "192.168.4.1").strip()
        status = self.probe_esp_status(eff_host, timeout=1.5, engine=engine)
        if status is None and eff_host != "192.168.4.1":
            status = self.probe_esp_status("192.168.4.1", timeout=1.2, engine=None)
            if status is not None:
                eff_host = "192.168.4.1"
                engine = None
        if status is None and eff_host == "192.168.4.1":
            # Brief DHCP settle retry in case Windows just associated to ESP SoftAP
            status = self.wait_for_esp_reachable("192.168.4.1", timeout_s=2.0)
        if status is None:
            return False, None, f"ESP not reachable at {eff_host}:24 (continuing with PC Hotspot startup)"

        # Always apply STA credentials + DHCP + preset (because ESP +STATUS intentionally omits STA_PASS,
        # so password changes on the same SSID must still be written cleanly).
        steps = [
            ("SET_STA_CFG", f'SET_STA_CFG "{ssid_clean}" "{pass_clean}" "DHCP"'),
            ("SET_WIFI_MODE", "SET_WIFI_MODE STA"),
            ("SET_PHY", f"SET_PHY {preset['phy']} {preset['power']} {preset['rate']}"),
            ("SAVE_CONFIG", "SAVE_CONFIG"),
        ]
        for label, cmd in steps:
            reply = self._send_esp_cmd(eff_host, cmd, timeout=2.5, engine=engine)
            if not reply or reply.upper().startswith("ERR"):
                return False, None, f"ESP {label} failed: {reply or 'no response'}"

        # Try delayed restart first so PC has clean headroom to start Hotspot before ESP boots STA;
        # gracefully fall back to immediate RESTART on older ESP firmware.
        if delay_s > 0:
            rst_reply = self._send_esp_cmd(eff_host, f"RESTART {delay_s}", timeout=2.5, engine=engine)
            if rst_reply and rst_reply.upper().startswith("OK"):
                return True, eff_host, (
                    f"ESP configured for STA '{ssid_clean}' ({preset['phy']}/{preset['rate']}/PWR={preset['power']}); "
                    f"restarting in {delay_s}s"
                )
        rst_fallback = self._send_esp_cmd(eff_host, "RESTART", timeout=2.5, engine=engine)
        if not rst_fallback or rst_fallback.upper().startswith("ERR"):
            return False, None, f"ESP RESTART failed: {rst_fallback or 'no response'}"
        return True, None, (
            f"ESP configured for STA '{ssid_clean}' ({preset['phy']}/{preset['rate']}/PWR={preset['power']}); "
            "restarting now"
        )

    def configure_esp_for_softap(
        self,
        esp_host: str,
        ap_ssid: str,
        ap_pass: str,
        ap_channel: str,
        ap_preset: dict,
        engine=None,
    ):
        """Configure a reachable ESP back into SoftAP mode + saved SoftAP RF preset + RESTART."""
        preset = sanitize_rf_preset(ap_preset, for_mode="AP")
        ssid_clean = (ap_ssid or "ESP-01S_Bridge").strip()
        raw_pass = (ap_pass or "").strip()
        is_open = (raw_pass == "" or raw_pass.upper() == "NONE")
        pass_token = "NONE" if is_open else raw_pass

        ssid_err = validate_wifi_credential(ssid_clean, "SoftAP SSID", 1, 32)
        if ssid_err:
            return False, ssid_err
        if not is_open:
            pass_err = validate_wifi_credential(pass_token, "SoftAP password", 8, 63)
            if pass_err:
                return False, pass_err

        ch_clean = str(ap_channel or "11").strip()
        if not ch_clean.isdigit() or not (1 <= int(ch_clean) <= 13):
            ch_clean = "11"

        status = self.probe_esp_status(esp_host, timeout=1.5, engine=engine)
        if status is None:
            return False, f"ESP not reachable at {esp_host}:24"

        cur_ap_pass = status.get("AP_PASS", "")
        pass_matches = (cur_ap_pass in ("", "NONE")) if is_open else (cur_ap_pass == pass_token)
        if (
            status.get("MODE", "").upper() == "AP"
            and status.get("AP_SSID", "") == ssid_clean
            and pass_matches
            and str(status.get("AP_CH", status.get("CH", ""))) == ch_clean
            and status.get("PHY", "").upper() == preset["phy"]
            and status.get("RATE", "").upper() == preset["rate"]
            and str(status.get("POWER", "")) == preset["power"]
        ):
            return True, f"ESP already in SoftAP '{ssid_clean}' ({preset['phy']}/{preset['rate']})"

        steps = [
            ("SET_AP_CFG", f'SET_AP_CFG "{ssid_clean}" "{pass_token}" {ch_clean}'),
            ("SET_WIFI_MODE", "SET_WIFI_MODE AP"),
            ("SET_PHY", f"SET_PHY {preset['phy']} {preset['power']} {preset['rate']}"),
            ("SAVE_CONFIG", "SAVE_CONFIG"),
            ("RESTART", "RESTART"),
        ]
        for label, cmd in steps:
            reply = self._send_esp_cmd(esp_host, cmd, timeout=2.5, engine=engine)
            if not reply or reply.upper().startswith("ERR"):
                return False, f"ESP {label} failed: {reply or 'no response'}"
        return True, (
            f"ESP switched to SoftAP '{ssid_clean}' Ch {ch_clean} "
            f"({preset['phy']}/{preset['rate']}/PWR={preset['power']}) and rebooting"
        )

    def find_esp_on_hotspot(
        self,
        timeout_s: float = 28.0,
        subnet_prefix: str = "192.168.137.",
        progress_cb=None,
        cancel_event=None,
    ):
        """Locate the ESP on the PC Mobile Hotspot subnet using UDP 2424 discovery + ARP/TCP-24 fallback.

        Returns `(ip_or_none, detail_message)`.
        """
        deadline = time.monotonic() + max(1.0, float(timeout_s))
        last_arp_t = 0.0

        while time.monotonic() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                return None, "Cancelled"
            if progress_cb:
                rem = max(0, int(deadline - time.monotonic()))
                progress_cb(f"Searching for ESP on PC Hotspot ({subnet_prefix}x)... {rem}s left")

            # 1. Fast UDP Port 2424 broadcast discovery
            try:
                bridges = self._esp_discoverer(timeout=1.1) or []
            except Exception:
                bridges = []

            for b in bridges:
                b_ip = str(b.get("ip", "") or "").strip()
                b_mode = str(b.get("mode", "") or "").upper()
                if b_ip.startswith(subnet_prefix):
                    return b_ip, f"Found ESP via UDP discovery at {b_ip} (Mode={b_mode or 'STA'})"
            if bridges:
                for b in bridges:
                    b_ip = str(b.get("ip", "") or "").strip()
                    if b_ip and str(b.get("mode", "")).upper() == "STA":
                        return b_ip, f"Found ESP via UDP discovery at {b_ip} (Mode=STA)"

            # 2. ARP table fallback every ~2.0s (survives Windows Firewall dropping UDP 2424 broadcasts)
            now_t = time.monotonic()
            if (now_t - last_arp_t) >= 2.0:
                last_arp_t = now_t
                arp_txt = self._arp_reader() or ""
                for cand_ip in parse_arp_subnet_ips(arp_txt, subnet_prefix=subnet_prefix):
                    if cancel_event is not None and cancel_event.is_set():
                        return None, "Cancelled"
                    st = self.probe_esp_status(cand_ip, timeout=0.7)
                    if st is not None:
                        return cand_ip, f"Found ESP via ARP + TCP:24 probe at {cand_ip} (Mode={st.get('MODE', 'STA')})"

            time.sleep(0.35)

        return None, (
            f"ESP did not appear on {subnet_prefix}x within {int(timeout_s)}s. "
            "Verify ESP power & STA credentials, or wait ~15s for ESP FALLBACK_AP auto-scan and click 'Find ESP'."
        )

    def connect_windows_wifi_to_ssid(self, ssid: str, timeout_s: float = 14.0, progress_cb=None) -> bool:
        """Connect the Windows primary Wi-Fi interface to `ssid` via netsh (locale-resilient)."""
        target = (ssid or "").strip()
        if not target:
            return False
        info = self._wifi_info_reader()
        if info.get("connected") and info.get("ssid") == target:
            return True

        iface = (info.get("iface") or "").strip()
        if progress_cb:
            progress_cb(f"Connecting laptop Wi-Fi to '{target}'...")
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

        def _kick():
            cmd = ["netsh", "wlan", "connect", f"name={target}", f"ssid={target}"]
            if iface:
                cmd.append(f"interface={iface}")
            try:
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=4, creationflags=flags)
                out = ((res.stdout or "") + " " + (res.stderr or "")).lower()
                # Abort early ONLY when the saved WLAN profile genuinely does not exist on Windows;
                # "The network specified by profile '...' is not available to connect" means the profile
                # DOES exist and the ESP is still rebooting, so we MUST keep retrying!
                if res.returncode != 0 and (
                    "there is no profile" in out
                    or "no profile" in out
                    or "profile is not found" in out
                ):
                    return False
                return True
            except Exception:
                return True

        if not _kick():
            # Saved Windows profile for this SSID doesn't exist yet; avoid burning 14s
            return False

        deadline = time.monotonic() + max(2.0, float(timeout_s))
        next_kick = time.monotonic() + 4.5
        while time.monotonic() < deadline:
            cur = self._wifi_info_reader()
            if cur.get("connected") and cur.get("ssid") == target:
                return True
            if time.monotonic() >= next_kick:
                if not _kick():
                    return False
                next_kick = time.monotonic() + 4.5
            time.sleep(0.4)
        return False

    def wait_for_esp_reachable(self, host: str, timeout_s: float = 4.0):
        """Poll TCP:24 QUERY until DHCP/ARP settles after Wi-Fi association (returns status dict or None)."""
        deadline = time.monotonic() + max(0.5, float(timeout_s))
        while time.monotonic() < deadline:
            st = self.probe_esp_status(host, timeout=0.8)
            if st is not None:
                return st
            time.sleep(0.25)
        return None

    def _cancel_delayed_restart_best_effort(self, host: str):
        if not host:
            return
        try:
            self._send_esp_cmd(host, "CANCEL_RESTART", timeout=1.0)
        except Exception:
            pass

    def switch_to_hotspot_mode(
        self,
        hotspot_ssid: str,
        hotspot_pass: str,
        esp_host: str = "192.168.4.1",
        sta_preset: dict = None,
        auto_switch_esp: bool = True,
        enable_low_latency: bool = True,
        low_latency_already_active: bool = False,
        disabled_wifi_options_csv: str = "",
        strict_mode_running: bool = False,
        discover_timeout_s: float = 28.0,
        engine=None,
        on_after_esp_config=None,
        progress_cb=None,
        cancel_event=None,
    ) -> ModeSwitchResult:
        """1-Click single-pass switch to PC Mobile Hotspot Mode.

        Order:
          [1/4] Pre-flight validation + optional ESP STA config & delayed RESTART (8s)
          [2/4] Apply Low-Latency Wi-Fi in -HotspotHostMode -SkipHotspotRestart (single adapter reload)
          [3/4] Start 2.4 GHz PC Mobile Hotspot (-DisconnectClientWifi, locks autoconfig=no after Up)
          [4/4] Discover ESP on 192.168.137.x (UDP 2424 + ARP fallback)
        """
        if strict_mode_running:
            return ModeSwitchResult(
                ok=False,
                mode="hotspot",
                step_failed="strict_mode_guard",
                message=(
                    "Strict Lossless Mode is actively running on the bridge. "
                    "Stop the bridge before switching Wi-Fi / Hotspot mode."
                ),
            )

        ssid = (hotspot_ssid or "").strip() or "UART_Bridge_PC"
        pw = (hotspot_pass or "").strip() or "12345678"
        for err in (
            validate_wifi_credential(ssid, "Hotspot SSID", 1, 32),
            validate_wifi_credential(pw, "Hotspot WPA2 password", 8, 63),
        ):
            if err:
                return ModeSwitchResult(ok=False, mode="hotspot", step_failed="validation", message=err)
        if not self.hotspot_script_path:
            return ModeSwitchResult(ok=False, mode="hotspot", step_failed="preflight", message="Could not locate scripts/pc_hotspot_mode.ps1.")
        if enable_low_latency and not self.wifi_script_path:
            return ModeSwitchResult(ok=False, mode="hotspot", step_failed="preflight", message="Could not locate scripts/wifi_tuning_mode.ps1.")

        if not self._op_lock.acquire(blocking=False):
            return ModeSwitchResult(ok=False, mode="hotspot", step_failed="busy", message="Another network operation is already in progress.")

        warnings = []
        esp_configured = False
        delayed_restart_host = None
        ll_active = bool(low_latency_already_active)
        hs_ip = "192.168.137.1"
        loopback_touched = False

        try:
            run_ll = bool(enable_low_latency and not low_latency_already_active)
            # Step 1/4: Configure ESP into STA + saved preset with aligned delayed RESTART:
            # 10 s when Low-Latency will also restart & settle the Wi-Fi adapter (~9 s PC bring-up),
            # 7 s when Low-Latency is already active (~4-5 s PC bring-up).
            if auto_switch_esp:
                if progress_cb:
                    progress_cb("[1/4] Configuring ESP for PC Hotspot STA mode...")
                esp_ok, delayed_host, esp_msg = self.configure_esp_for_hotspot(
                    esp_host=esp_host or "192.168.4.1",
                    hotspot_ssid=ssid,
                    hotspot_pass=pw,
                    sta_preset=sta_preset or DEFAULT_STA_PRESET,
                    restart_delay_s=(10 if run_ll else 7),
                    engine=engine,
                )
                esp_configured = esp_ok
                delayed_restart_host = delayed_host
                if esp_ok:
                    self._log("info", f"[Mode Switch 1/4] {esp_msg}")
                else:
                    warnings.append(esp_msg)
                    self._log("warning", f"[Mode Switch 1/4] {esp_msg}")
            else:
                if progress_cb:
                    progress_cb("[1/4] Skipping ESP auto-config (disabled in settings)...")

            if on_after_esp_config is not None:
                try:
                    on_after_esp_config()
                except Exception:
                    pass

            # Step 2/4 + 3/4: Run Low-Latency (-HotspotHostMode -SkipHotspotRestart) and PC Hotspot (-Enable -DisconnectClientWifi)
            # in ONE PowerShell invocation (single UAC prompt if non-admin, single PS startup, zero double adapter restarts!).
            ps_parts = []
            if run_ll:
                if progress_cb:
                    progress_cb("[2/4] Applying Low-Latency Wi-Fi + starting 2.4 GHz PC Hotspot...")
                dis_arg = f" -DisabledOptions {ps_quote(disabled_wifi_options_csv)}" if disabled_wifi_options_csv else ""
                ps_parts.append(
                    f"& {ps_quote(self.wifi_script_path)} -Enable -HotspotHostMode -SkipHotspotRestart "
                    f"-BackupFile {ps_quote(self.wifi_backup_path)}{dis_arg}; "
                    f"$wtRc = $LASTEXITCODE; Write-Host \"MC_WT_RC=$wtRc\"; "
                    f"if ($wtRc -ne 0) {{ exit $wtRc }}"
                )
            else:
                if progress_cb:
                    progress_cb("[3/4] Starting 2.4 GHz PC Mobile Hotspot...")
                ps_parts.append("$wtRc = 0; Write-Host 'MC_WT_RC=0'")

            ps_parts.append(
                f"& {ps_quote(self.hotspot_script_path)} -Enable -DisconnectClientWifi "
                f"-Ssid {ps_quote(ssid)} -Password {ps_quote(pw)} "
                f"-StateFile {ps_quote(self.hotspot_state_path)} -WifiBackupFile {ps_quote(self.wifi_backup_path)}; "
                f"$hsRc = $LASTEXITCODE; Write-Host \"MC_HS_RC=$hsRc\"; exit $hsRc"
            )
            combined_ps = "; ".join(ps_parts)

            try:
                rc, out = self._run_ps_command(combined_ps, timeout_s=65, elevate_if_needed=True)
            except Exception as e:
                self._cancel_delayed_restart_best_effort(delayed_restart_host)
                wb_err = self._read_json_file(self.wifi_backup_path)
                hs_err = self._read_json_file(self.hotspot_state_path)
                return ModeSwitchResult(
                    ok=False,
                    mode="hotspot",
                    step_failed="ps_execution",
                    message=f"PC Hotspot command timed out or failed: {e}",
                    warnings=warnings,
                    esp_configured=esp_configured,
                    hotspot_active=bool(hs_err.get("Active") is True),
                    low_latency_active=bool(wb_err.get("Active") is True) if wb_err else ll_active,
                    hotspot_ip=str(hs_err.get("HotspotIp") or hs_ip),
                    loopback_touched=bool(hs_err.get("LoopbackTouched")),
                )

            wt_rc = None
            hs_rc = None
            for line in (out or "").splitlines():
                s = line.strip()
                if s.startswith("MC_WT_RC="):
                    try:
                        wt_rc = int(s.split("=", 1)[1].strip())
                    except ValueError:
                        pass
                elif s.startswith("MC_HS_RC="):
                    try:
                        hs_rc = int(s.split("=", 1)[1].strip())
                    except ValueError:
                        pass
                elif s.startswith("HOTSPOT_IP:"):
                    val = s.split(":", 1)[1].strip()
                    if val:
                        hs_ip = val

            # Reconcile authoritative state from ground-truth JSON files (safe even if stdout was truncated)
            wb_state = self._read_json_file(self.wifi_backup_path)
            hs_state = self._read_json_file(self.hotspot_state_path)
            if wb_state:
                ll_active = bool(wb_state.get("Active") is True)
            elif run_ll and wt_rc == 0:
                ll_active = True
            if hs_state.get("HotspotIp"):
                hs_ip = str(hs_state["HotspotIp"])
            loopback_touched = bool(hs_state.get("LoopbackTouched"))

            if wt_rc is None:
                wt_rc = 0 if (not run_ll or ll_active) else rc
            if hs_rc is None:
                hs_rc = rc

            if rc != 0 or hs_rc != 0:
                self._cancel_delayed_restart_best_effort(delayed_restart_host)
                step_name = "low_latency" if (run_ll and wt_rc != 0) else "hotspot_start"

                # If we just enabled Low-Latency in single-pass mode and Hotspot failed, roll back
                # Low-Latency cleanly so the laptop is never left stuck in 'Pending (Hotspot)'.
                if run_ll and wt_rc == 0 and hs_rc != 0 and self.wifi_script_path:
                    try:
                        rb_cmd = (
                            f"& {ps_quote(self.wifi_script_path)} -Disable -SkipHotspotRestart "
                            f"-BackupFile {ps_quote(self.wifi_backup_path)}; exit $LASTEXITCODE"
                        )
                        rb_rc, _ = self._run_ps_command(rb_cmd, timeout_s=45, elevate_if_needed=True)
                        if rb_rc == 0:
                            ll_active = False
                    except Exception:
                        pass

                err_detail = ""
                if step_name == "hotspot_start":
                    err_detail = str(hs_state.get("LastError", "") or "").strip()
                if not err_detail:
                    err_lines = [ln.strip() for ln in (out or "").splitlines() if "[ERROR]" in ln]
                    err_detail = err_lines[-1] if err_lines else f"Script exited with code {rc}"
                return ModeSwitchResult(
                    ok=False,
                    mode="hotspot",
                    step_failed=step_name,
                    message=f"PC Hotspot switch failed during {step_name}: {err_detail}",
                    warnings=warnings,
                    esp_configured=esp_configured,
                    hotspot_active=bool(hs_state.get("Active") is True),
                    low_latency_active=ll_active,
                    hotspot_ip=hs_ip,
                    loopback_touched=loopback_touched,
                )

            # Step 4/4: Discover ESP on 192.168.137.x
            if progress_cb:
                progress_cb("[4/4] Waiting for ESP to join PC Hotspot (192.168.137.x)...")
            found_ip, disc_msg = self.find_esp_on_hotspot(
                timeout_s=discover_timeout_s,
                subnet_prefix="192.168.137.",
                progress_cb=progress_cb,
                cancel_event=cancel_event,
            )
            if found_ip:
                self._log("info", f"[Mode Switch 4/4] {disc_msg}")
                return ModeSwitchResult(
                    ok=True,
                    mode="hotspot",
                    esp_ip=found_ip,
                    message=f"PC Hotspot Mode ready! ESP connected at {found_ip} (SSID: '{ssid}', 2.4 GHz).",
                    warnings=warnings,
                    esp_configured=esp_configured,
                    hotspot_active=True,
                    low_latency_active=ll_active,
                    hotspot_ip=hs_ip,
                    loopback_touched=loopback_touched,
                )

            warnings.append(disc_msg)
            return ModeSwitchResult(
                ok=True,
                mode="hotspot",
                esp_ip="",
                message=f"PC Hotspot is ACTIVE (SSID: '{ssid}', {hs_ip}), but ESP was not found yet: {disc_msg}",
                warnings=warnings,
                esp_configured=esp_configured,
                hotspot_active=True,
                low_latency_active=ll_active,
                hotspot_ip=hs_ip,
                loopback_touched=loopback_touched,
            )
        finally:
            self._op_lock.release()

    def switch_to_softap_mode(
        self,
        ap_ssid: str = "ESP-01S_Bridge",
        ap_pass: str = "12345678",
        ap_channel: str = "11",
        esp_host: str = "192.168.4.1",
        ap_preset: dict = None,
        auto_switch_esp: bool = True,
        disable_hotspot: bool = True,
        disable_low_latency: bool = True,
        re_enable_low_latency_on_softap: bool = False,
        disabled_wifi_options_csv: str = "",
        strict_mode_running: bool = False,
        engine=None,
        on_after_esp_config=None,
        progress_cb=None,
    ) -> ModeSwitchResult:
        """1-Click single-pass switch back to ESP SoftAP Mode.

        Order:
          [1/4] Switch reachable ESP back to AP + saved SoftAP preset (11G/12M/82) + RESTART
          [2/4] Tear down Low-Latency Wi-Fi + PC Mobile Hotspot in ONE PowerShell invocation
          [3/4] Connect laptop Wi-Fi to ESP SoftAP SSID
          [4/4] Optionally lock Low-Latency Wi-Fi onto ESP SoftAP SSID
        """
        if strict_mode_running:
            return ModeSwitchResult(
                ok=False,
                mode="softap",
                step_failed="strict_mode_guard",
                message=(
                    "Strict Lossless Mode is actively running on the bridge. "
                    "Stop the bridge before switching Wi-Fi / Hotspot mode."
                ),
            )

        target_ap_ssid = (ap_ssid or "ESP-01S_Bridge").strip()
        ssid_err = validate_wifi_credential(target_ap_ssid, "SoftAP SSID", 1, 32)
        if ssid_err:
            return ModeSwitchResult(ok=False, mode="softap", step_failed="validation", message=ssid_err)
        raw_pass = (ap_pass or "").strip()
        if raw_pass and raw_pass.upper() != "NONE":
            pass_err = validate_wifi_credential(raw_pass, "SoftAP password", 8, 63)
            if pass_err:
                return ModeSwitchResult(ok=False, mode="softap", step_failed="validation", message=pass_err)

        if not self._op_lock.acquire(blocking=False):
            return ModeSwitchResult(ok=False, mode="softap", step_failed="busy", message="Another network operation is already in progress.")

        warnings = []
        esp_configured = False
        hs_active = bool(disable_hotspot)
        ll_active = bool(disable_low_latency)
        loopback_touched = False

        try:
            # Step 1/4: Switch ESP to SoftAP if reachable
            if auto_switch_esp:
                if progress_cb:
                    progress_cb("[1/4] Switching ESP to SoftAP mode...")
                target_host = (esp_host or "").strip()
                if not target_host or target_host == "192.168.4.1":
                    if not self.probe_esp_status("192.168.4.1", timeout=1.0, engine=engine):
                        found, _ = self.find_esp_on_hotspot(timeout_s=2.5)
                        if found:
                            target_host = found
                            engine = None
                esp_ok, esp_msg = self.configure_esp_for_softap(
                    esp_host=target_host or "192.168.4.1",
                    ap_ssid=target_ap_ssid,
                    ap_pass=raw_pass,
                    ap_channel=ap_channel,
                    ap_preset=ap_preset or DEFAULT_AP_PRESET,
                    engine=engine,
                )
                esp_configured = esp_ok
                if esp_ok:
                    self._log("info", f"[Mode Switch 1/4] {esp_msg}")
                else:
                    warnings.append(esp_msg)
                    self._log("warning", f"[Mode Switch 1/4] {esp_msg} (continuing with PC teardown)")

            if on_after_esp_config is not None:
                try:
                    on_after_esp_config()
                except Exception:
                    pass

            # Step 2/4: Single-pass teardown (Low-Latency -Disable -SkipHotspotRestart then Hotspot -Disable)
            if disable_hotspot or disable_low_latency:
                if progress_cb:
                    progress_cb("[2/4] Turning OFF PC Hotspot & restoring normal Wi-Fi...")
                cmds = []
                if disable_low_latency and self.wifi_script_path:
                    skip_arg = " -SkipHotspotRestart" if disable_hotspot else ""
                    cmds.append(
                        f"& {ps_quote(self.wifi_script_path)} -Disable{skip_arg} -BackupFile {ps_quote(self.wifi_backup_path)}; "
                        f"$wtRc = $LASTEXITCODE; Write-Host \"TD_WT_RC=$wtRc\""
                    )
                else:
                    cmds.append("$wtRc = 0; Write-Host 'TD_WT_RC=0'")
                if disable_hotspot and self.hotspot_script_path:
                    cmds.append(
                        f"& {ps_quote(self.hotspot_script_path)} -Disable -StateFile {ps_quote(self.hotspot_state_path)} "
                        f"-WifiBackupFile {ps_quote(self.wifi_backup_path)}; "
                        f"$hsRc = $LASTEXITCODE; Write-Host \"TD_HS_RC=$hsRc\""
                    )
                else:
                    cmds.append("$hsRc = 0; Write-Host 'TD_HS_RC=0'")
                cmds.append("if ($wtRc -ne 0) { exit $wtRc } else { exit $hsRc }")
                rc_td, out_td = self._run_ps_command("; ".join(cmds), timeout_s=50, elevate_if_needed=True)

                wt_rc = None
                hs_rc = None
                for line in (out_td or "").splitlines():
                    s = line.strip()
                    if s.startswith("TD_WT_RC="):
                        try:
                            wt_rc = int(s.split("=", 1)[1].strip())
                        except ValueError:
                            pass
                    elif s.startswith("TD_HS_RC="):
                        try:
                            hs_rc = int(s.split("=", 1)[1].strip())
                        except ValueError:
                            pass

                hs_state = self._read_json_file(self.hotspot_state_path)
                wb_state = self._read_json_file(self.wifi_backup_path)
                hs_active = bool(hs_state.get("Active") is True) if hs_state else (rc_td != 0 and hs_rc != 0 and disable_hotspot)
                ll_active = bool(wb_state.get("Active") is True) if wb_state else (rc_td != 0 and wt_rc != 0 and disable_low_latency)
                loopback_touched = bool(hs_state.get("LoopbackTouched"))

                if rc_td != 0:
                    err_lines = [ln.strip() for ln in (out_td or "").splitlines() if "[ERROR]" in ln]
                    err_detail = err_lines[-1] if err_lines else f"Teardown exited with code {rc_td} (UAC cancelled or script error)"
                    return ModeSwitchResult(
                        ok=False,
                        mode="softap",
                        step_failed="teardown",
                        message=f"Could not disable PC Hotspot / restore Wi-Fi: {err_detail}",
                        warnings=warnings,
                        esp_configured=esp_configured,
                        hotspot_active=hs_active,
                        low_latency_active=ll_active,
                        loopback_touched=loopback_touched,
                    )
            else:
                hs_active = False
                ll_active = False

            # Step 3/4: Connect laptop Wi-Fi to ESP SoftAP SSID
            if progress_cb:
                progress_cb(f"[3/4] Connecting laptop Wi-Fi to '{target_ap_ssid}'...")
            if esp_configured:
                time.sleep(1.5)
            wifi_ok = self.connect_windows_wifi_to_ssid(target_ap_ssid, timeout_s=14.0, progress_cb=progress_cb)
            if not wifi_ok:
                warnings.append(f"Windows did not auto-connect to '{target_ap_ssid}'. Connect manually from the Windows Wi-Fi tray.")
            elif auto_switch_esp and not esp_configured:
                # Self-heal if ESP had already fallen back to FALLBACK_AP before Step 1:
                # wait briefly for Windows DHCP (192.168.4.2) after 802.11 assoc, then promote
                # FALLBACK_AP to permanent SoftAP + saved AP preset.
                if self.wait_for_esp_reachable("192.168.4.1", timeout_s=4.0) is not None:
                    esp_ok2, esp_msg2 = self.configure_esp_for_softap(
                        esp_host="192.168.4.1",
                        ap_ssid=target_ap_ssid,
                        ap_pass=raw_pass,
                        ap_channel=ap_channel,
                        ap_preset=ap_preset or DEFAULT_AP_PRESET,
                        engine=None,
                    )
                    if esp_ok2:
                        esp_configured = True
                        self._log("info", f"[Mode Switch 3/4] {esp_msg2}")
                        if "rebooting" in esp_msg2.lower():
                            time.sleep(2.2)
                            wifi_ok = self.connect_windows_wifi_to_ssid(target_ap_ssid, timeout_s=12.0, progress_cb=progress_cb)

            # Step 4/4: Optional Low-Latency Wi-Fi re-lock onto SoftAP SSID
            if re_enable_low_latency_on_softap and wifi_ok and self.wifi_script_path:
                if progress_cb:
                    progress_cb(f"[4/4] Locking Low-Latency Wi-Fi onto '{target_ap_ssid}'...")
                dis_arg = f" -DisabledOptions {ps_quote(disabled_wifi_options_csv)}" if disabled_wifi_options_csv else ""
                ll_cmd = (
                    f"& {ps_quote(self.wifi_script_path)} -Enable -Ssid {ps_quote(target_ap_ssid)} "
                    f"-BackupFile {ps_quote(self.wifi_backup_path)}{dis_arg}; exit $LASTEXITCODE"
                )
                rc_ll, _ = self._run_ps_command(ll_cmd, timeout_s=45, elevate_if_needed=True)
                if rc_ll == 0:
                    ll_active = True
                else:
                    warnings.append(f"Low-Latency Wi-Fi lock on SoftAP returned rc={rc_ll}")

            # Wait briefly for Windows DHCP (192.168.4.2) so 192.168.4.1:24/23 is immediately reachable
            # when the user clicks START BRIDGE or switches modes right after SoftAP connect.
            if wifi_ok:
                self.wait_for_esp_reachable("192.168.4.1", timeout_s=4.0)

            return ModeSwitchResult(
                ok=True,
                mode="softap",
                esp_ip="192.168.4.1",
                message=(
                    f"ESP SoftAP Mode ready! Connected to '{target_ap_ssid}' (192.168.4.1)."
                    if wifi_ok
                    else f"PC Hotspot stopped & normal Wi-Fi restored. Connect to '{target_ap_ssid}' to reach 192.168.4.1."
                ),
                warnings=warnings,
                esp_configured=esp_configured,
                hotspot_active=hs_active,
                low_latency_active=ll_active,
                loopback_touched=loopback_touched,
            )
        finally:
            self._op_lock.release()

    def activate_wifi_softap_mode(
        self,
        ap_ssid: str = "ESP-01S_Bridge",
        ap_pass: str = "12345678",
        ap_channel: str = "11",
        esp_host: str = "192.168.4.1",
        ap_preset: dict = None,
        auto_switch_esp: bool = True,
        hotspot_currently_active: bool = False,
        low_latency_currently_active: bool = False,
        disabled_wifi_options_csv: str = "",
        strict_mode_running: bool = False,
        engine=None,
        on_after_esp_config=None,
        progress_cb=None,
    ) -> ModeSwitchResult:
        """1-Click activation of Low-Latency Wi-Fi (ESP SoftAP) Mode.

        - If PC Hotspot is currently active, seamlessly switches ESP to SoftAP + saved AP preset,
          tears down Hotspot + old Low-Latency, connects laptop to ESP SoftAP, and locks Low-Latency Wi-Fi.
        - If starting from normal Wi-Fi, ensures ESP is in SoftAP + saved AP preset (when auto_switch_esp=True),
          connects laptop to ESP SoftAP, and locks Low-Latency Wi-Fi onto it.
        """
        if hotspot_currently_active:
            return self.switch_to_softap_mode(
                ap_ssid=ap_ssid,
                ap_pass=ap_pass,
                ap_channel=ap_channel,
                esp_host=esp_host,
                ap_preset=ap_preset,
                auto_switch_esp=auto_switch_esp,
                disable_hotspot=True,
                disable_low_latency=bool(low_latency_currently_active),
                re_enable_low_latency_on_softap=True,
                disabled_wifi_options_csv=disabled_wifi_options_csv,
                strict_mode_running=strict_mode_running,
                engine=engine,
                on_after_esp_config=on_after_esp_config,
                progress_cb=progress_cb,
            )

        if strict_mode_running:
            return ModeSwitchResult(
                ok=False,
                mode="softap",
                step_failed="strict_mode_guard",
                message=(
                    "Strict Lossless Mode is actively running on the bridge. "
                    "Stop the bridge before activating Low-Latency Wi-Fi Mode."
                ),
            )

        target_ap_ssid = (ap_ssid or "ESP-01S_Bridge").strip()
        ssid_err = validate_wifi_credential(target_ap_ssid, "SoftAP SSID", 1, 32)
        if ssid_err:
            return ModeSwitchResult(ok=False, mode="softap", step_failed="validation", message=ssid_err)
        raw_pass = (ap_pass or "").strip()
        if raw_pass and raw_pass.upper() != "NONE":
            pass_err = validate_wifi_credential(raw_pass, "SoftAP password", 8, 63)
            if pass_err:
                return ModeSwitchResult(ok=False, mode="softap", step_failed="validation", message=pass_err)
        if not self.wifi_script_path:
            return ModeSwitchResult(ok=False, mode="softap", step_failed="preflight", message="Could not locate scripts/wifi_tuning_mode.ps1.")

        if not self._op_lock.acquire(blocking=False):
            return ModeSwitchResult(ok=False, mode="softap", step_failed="busy", message="Another network operation is already in progress.")

        warnings = []
        esp_configured = False
        ll_active = bool(low_latency_currently_active)
        pin_ssid = ""

        try:
            # Step 1/3: Ensure ESP is in SoftAP + saved preset & laptop is connected to ESP SoftAP
            if auto_switch_esp:
                if progress_cb:
                    progress_cb(f"[1/3] Checking ESP & connecting to '{target_ap_ssid}'...")
                cur_wifi = self._wifi_info_reader()
                on_ap = bool(cur_wifi.get("connected") and cur_wifi.get("ssid") == target_ap_ssid)

                if not on_ap:
                    # If ESP is currently reachable on esp_host (e.g., STA on LAN), switch it to SoftAP first
                    cur_host = (esp_host or "").strip()
                    if cur_host and cur_host != "192.168.4.1" and self.probe_esp_status(cur_host, timeout=1.0, engine=engine):
                        esp_ok, esp_msg = self.configure_esp_for_softap(
                            esp_host=cur_host,
                            ap_ssid=target_ap_ssid,
                            ap_pass=raw_pass,
                            ap_channel=ap_channel,
                            ap_preset=ap_preset or DEFAULT_AP_PRESET,
                            engine=engine,
                        )
                        esp_configured = esp_ok
                        if esp_ok:
                            self._log("info", f"[Wi-Fi Mode 1/3] {esp_msg}")
                            time.sleep(2.0)
                        else:
                            warnings.append(esp_msg)

                    # Connect laptop Wi-Fi to ESP SoftAP SSID
                    on_ap = self.connect_windows_wifi_to_ssid(target_ap_ssid, timeout_s=12.0, progress_cb=progress_cb)

                if on_ap:
                    pin_ssid = target_ap_ssid
                    if not esp_configured:
                        # Wait briefly for Windows DHCP (192.168.4.2) after 802.11 assoc before probing 192.168.4.1
                        self.wait_for_esp_reachable("192.168.4.1", timeout_s=4.0)
                        # Check 192.168.4.1; if ESP is in FALLBACK_AP or wrong preset, switch cleanly to SoftAP preset
                        esp_ok, esp_msg = self.configure_esp_for_softap(
                            esp_host="192.168.4.1",
                            ap_ssid=target_ap_ssid,
                            ap_pass=raw_pass,
                            ap_channel=ap_channel,
                            ap_preset=ap_preset or DEFAULT_AP_PRESET,
                            engine=engine if (esp_host or "192.168.4.1") == "192.168.4.1" else None,
                        )
                        esp_configured = esp_ok
                        if esp_ok and "rebooting" in esp_msg.lower():
                            self._log("info", f"[Wi-Fi Mode 1/3] {esp_msg}")
                            time.sleep(2.2)
                            self.connect_windows_wifi_to_ssid(target_ap_ssid, timeout_s=12.0, progress_cb=progress_cb)
                        elif esp_ok:
                            self._log("info", f"[Wi-Fi Mode 1/3] {esp_msg}")
                        else:
                            warnings.append(esp_msg)
                else:
                    warnings.append(f"Could not auto-connect to '{target_ap_ssid}'.")

            if on_after_esp_config is not None:
                try:
                    on_after_esp_config()
                except Exception:
                    pass

            # Step 2/3: Apply Low-Latency Wi-Fi Mode locked onto current / ESP SoftAP SSID
            if progress_cb:
                progress_cb("[2/3] Locking Low-Latency Wi-Fi Mode...")
            dis_arg = f" -DisabledOptions {ps_quote(disabled_wifi_options_csv)}" if disabled_wifi_options_csv else ""
            ssid_arg = f" -Ssid {ps_quote(pin_ssid)}" if pin_ssid else ""
            ll_cmd = (
                f"& {ps_quote(self.wifi_script_path)} -Enable{ssid_arg} "
                f"-BackupFile {ps_quote(self.wifi_backup_path)}{dis_arg}; exit $LASTEXITCODE"
            )
            rc_ll, out_ll = self._run_ps_command(ll_cmd, timeout_s=50, elevate_if_needed=True)
            wb_state = self._read_json_file(self.wifi_backup_path)
            ll_active = bool(wb_state.get("Active") is True) if wb_state else (rc_ll == 0)

            if rc_ll != 0 or not ll_active:
                err_lines = [ln.strip() for ln in (out_ll or "").splitlines() if "[ERROR]" in ln]
                err_detail = err_lines[-1] if err_lines else f"wifi_tuning_mode.ps1 exited with code {rc_ll}"
                return ModeSwitchResult(
                    ok=False,
                    mode="softap",
                    step_failed="low_latency",
                    message=f"Could not activate Low-Latency Wi-Fi Mode: {err_detail}",
                    warnings=warnings,
                    esp_configured=esp_configured,
                    hotspot_active=False,
                    low_latency_active=ll_active,
                )

            if progress_cb:
                progress_cb("[3/3] Low-Latency Wi-Fi Mode ready!")

            target_ip = "192.168.4.1" if (auto_switch_esp and pin_ssid) else (esp_host or "192.168.4.1")
            ssid_label = pin_ssid or (self._wifi_info_reader().get("ssid") or target_ap_ssid)
            return ModeSwitchResult(
                ok=True,
                mode="softap",
                esp_ip=target_ip,
                message=f"Low-Latency Wi-Fi Mode ACTIVE on '{ssid_label}' ({target_ip}).",
                warnings=warnings,
                esp_configured=esp_configured,
                hotspot_active=False,
                low_latency_active=True,
            )
        finally:
            self._op_lock.release()

    def deactivate_network_mode(
        self,
        disable_hotspot: bool = True,
        disable_low_latency: bool = True,
        strict_mode_running: bool = False,
        progress_cb=None,
    ) -> ModeSwitchResult:
        """Single-pass deactivation of active PC Hotspot and/or Low-Latency Wi-Fi (restores normal Wi-Fi)."""
        if strict_mode_running:
            return ModeSwitchResult(
                ok=False,
                mode="off",
                step_failed="strict_mode_guard",
                message=(
                    "Strict Lossless Mode is actively running on the bridge. "
                    "Stop the bridge before deactivating Hotspot / Low-Latency Wi-Fi."
                ),
            )

        if not disable_hotspot and not disable_low_latency:
            return ModeSwitchResult(
                ok=True,
                mode="off",
                message="Normal Wi-Fi is already active.",
                hotspot_active=False,
                low_latency_active=False,
            )

        if not self._op_lock.acquire(blocking=False):
            return ModeSwitchResult(ok=False, mode="off", step_failed="busy", message="Another network operation is already in progress.")

        try:
            if progress_cb:
                progress_cb("Deactivating & restoring normal Windows Wi-Fi...")
            cmds = []
            if disable_low_latency and self.wifi_script_path:
                skip_arg = " -SkipHotspotRestart" if disable_hotspot else ""
                cmds.append(
                    f"& {ps_quote(self.wifi_script_path)} -Disable{skip_arg} -BackupFile {ps_quote(self.wifi_backup_path)}; "
                    f"$wtRc = $LASTEXITCODE; Write-Host \"TD_WT_RC=$wtRc\""
                )
            else:
                cmds.append("$wtRc = 0; Write-Host 'TD_WT_RC=0'")
            if disable_hotspot and self.hotspot_script_path:
                cmds.append(
                    f"& {ps_quote(self.hotspot_script_path)} -Disable -StateFile {ps_quote(self.hotspot_state_path)} "
                    f"-WifiBackupFile {ps_quote(self.wifi_backup_path)}; "
                    f"$hsRc = $LASTEXITCODE; Write-Host \"TD_HS_RC=$hsRc\""
                )
            else:
                cmds.append("$hsRc = 0; Write-Host 'TD_HS_RC=0'")
            cmds.append("if ($wtRc -ne 0) { exit $wtRc } else { exit $hsRc }")

            rc_td, out_td = self._run_ps_command("; ".join(cmds), timeout_s=50, elevate_if_needed=True)
            hs_state = self._read_json_file(self.hotspot_state_path)
            wb_state = self._read_json_file(self.wifi_backup_path)
            hs_active = bool(hs_state.get("Active") is True) if hs_state else (rc_td != 0 and disable_hotspot)
            ll_active = bool(wb_state.get("Active") is True) if wb_state else (rc_td != 0 and disable_low_latency)
            loopback_touched = bool(hs_state.get("LoopbackTouched"))

            if rc_td != 0:
                err_lines = [ln.strip() for ln in (out_td or "").splitlines() if "[ERROR]" in ln]
                err_detail = err_lines[-1] if err_lines else f"Deactivate exited with code {rc_td}"
                return ModeSwitchResult(
                    ok=False,
                    mode="off",
                    step_failed="deactivate",
                    message=f"Failed to restore normal Wi-Fi: {err_detail}",
                    hotspot_active=hs_active,
                    low_latency_active=ll_active,
                    loopback_touched=loopback_touched,
                )

            return ModeSwitchResult(
                ok=True,
                mode="off",
                message="Deactivated — PC Hotspot OFF, loopback disabled & normal Wi-Fi restored.",
                hotspot_active=False,
                low_latency_active=False,
                loopback_touched=False,
            )
        finally:
            self._op_lock.release()
