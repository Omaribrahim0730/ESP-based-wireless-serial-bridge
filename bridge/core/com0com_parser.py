"""InBandParser: extracts com0com RFC 2217 in-band escape sequences from serial data."""

import struct
import logging
import log_helpers
from .protocol import ESP_BAUD_MIN, ESP_BAUD_MAX, ESP_BYTESIZES, ESP_PARITIES, ESP_STOPBITS

logger = logging.getLogger(__name__)


class InBandParser:
    """Parses com0com in-band escape sequences from serial data,
    extracts COM setting change events, and forwards clean data to the ESP."""

    PARITY_MAP = {0: 'N', 1: 'O', 2: 'E', 3: 'M', 4: 'S'}
    STOPBITS_MAP = {0: 1, 1: 1.5, 2: 2}

    EVENT_LENGTHS = {0x01: 2, 0x02: 1, 0x03: 1, 0x10: 4, 0x11: 3, 0x12: 6, 0x13: 16}
    NON_DATA_EVENTS = (0x02, 0x03, 0x10, 0x11, 0x12, 0x13)

    def __init__(self, engine, log_func=None, logger=None, com_setting_policy='force',
                 parity_policy='N', bytesize_policy=8, stopbits_policy=1,
                 baud_range=(ESP_BAUD_MIN, ESP_BAUD_MAX), force_settings=None, whitelist_settings=None):
        self.engine = engine
        self.logger = logger or logging.getLogger('tuning_bridge')
        self.state = 'NORMAL'
        self.event_type = None
        self.expected_length = 0
        self.buffer = bytearray()
        self.com_setting_policy = com_setting_policy
        self.parity_policy = parity_policy if parity_policy in ESP_PARITIES else 'N'
        self.bytesize_policy = bytesize_policy if bytesize_policy in ESP_BYTESIZES else 8
        self.stopbits_policy = stopbits_policy if stopbits_policy in ESP_STOPBITS else 1
        self.baud_range = baud_range
        self.force_settings = force_settings or {}
        self.whitelist_settings = whitelist_settings or {}
        self._prev_dsr = None
        self._last_app_baud = None

        self.current_settings = {'baudrate': 9600, 'bytesize': 8, 'parity': 'N', 'stopbits': 1}
        if self.com_setting_policy == 'force':
            raw_baud = self.force_settings.get('baud', 9600)
            raw_parity = str(self.force_settings.get('parity', self.parity_policy)).upper()
            raw_bits = self.force_settings.get('bytesize', self.bytesize_policy)
            raw_stops = self.force_settings.get('stopbits', self.stopbits_policy)
            self.current_settings['baudrate'] = raw_baud if (ESP_BAUD_MIN <= raw_baud <= ESP_BAUD_MAX) else 9600
            self.current_settings['parity'] = raw_parity if raw_parity in ESP_PARITIES else 'N'
            self.current_settings['bytesize'] = raw_bits if raw_bits in ESP_BYTESIZES else 8
            self.current_settings['stopbits'] = raw_stops if raw_stops in ESP_STOPBITS else 1
        elif self.com_setting_policy == 'whitelist':
            default_baud = self.whitelist_settings.get('default_baud', 9600)
            if not (ESP_BAUD_MIN <= default_baud <= ESP_BAUD_MAX):
                default_baud = 9600
            min_b, max_b = self.whitelist_settings.get('baud_range') or self.baud_range or (ESP_BAUD_MIN, ESP_BAUD_MAX)
            self.current_settings['baudrate'] = (
                default_baud if (min_b <= default_baud <= max_b) else max(min_b, min(default_baud, max_b))
            )
            allowed_parity = set(self.whitelist_settings.get('parity') or ESP_PARITIES) & set(ESP_PARITIES)
            if allowed_parity and self.current_settings['parity'] not in allowed_parity:
                self.current_settings['parity'] = self.parity_policy if self.parity_policy in allowed_parity else sorted(allowed_parity)[0]
            allowed_bits = {int(b) for b in (self.whitelist_settings.get('bytesize') or ESP_BYTESIZES) if int(b) in ESP_BYTESIZES}
            if allowed_bits and self.current_settings['bytesize'] not in allowed_bits:
                self.current_settings['bytesize'] = self.bytesize_policy if self.bytesize_policy in allowed_bits else max(allowed_bits)
            allowed_stops = {int(s) for s in (self.whitelist_settings.get('stopbits') or ESP_STOPBITS) if int(s) in ESP_STOPBITS}
            if allowed_stops and self.current_settings['stopbits'] not in allowed_stops:
                self.current_settings['stopbits'] = self.stopbits_policy if self.stopbits_policy in allowed_stops else min(allowed_stops)

    def update_policy(self, com_setting_policy=None, force_settings=None, whitelist_settings=None,
                      parity_policy=None, bytesize_policy=None, stopbits_policy=None, baud_range=None):
        """Update parser policy and settings dynamically at runtime."""
        prev_policy = self.com_setting_policy
        if com_setting_policy is not None:
            self.com_setting_policy = com_setting_policy
        if force_settings is not None:
            self.force_settings = force_settings
        if whitelist_settings is not None:
            self.whitelist_settings = whitelist_settings
        if parity_policy is not None:
            self.parity_policy = parity_policy if parity_policy in ESP_PARITIES else 'N'
        if bytesize_policy is not None:
            self.bytesize_policy = bytesize_policy if bytesize_policy in ESP_BYTESIZES else 8
        if stopbits_policy is not None:
            self.stopbits_policy = stopbits_policy if stopbits_policy in ESP_STOPBITS else 1
        if baud_range is not None:
            self.baud_range = baud_range

        changed = set()
        if self.com_setting_policy == 'force':
            raw_baud = self.force_settings.get('baud', 9600)
            raw_parity = str(self.force_settings.get('parity', self.parity_policy)).upper()
            raw_bits = self.force_settings.get('bytesize', self.bytesize_policy)
            raw_stops = self.force_settings.get('stopbits', self.stopbits_policy)
            target_baud = raw_baud if (ESP_BAUD_MIN <= raw_baud <= ESP_BAUD_MAX) else 9600
            target_parity = raw_parity if raw_parity in ESP_PARITIES else 'N'
            target_bits = raw_bits if raw_bits in ESP_BYTESIZES else 8
            target_stops = raw_stops if raw_stops in ESP_STOPBITS else 1
            if self.current_settings['baudrate'] != target_baud:
                self.current_settings['baudrate'] = target_baud
                changed.add('baudrate')
            if self.current_settings['parity'] != target_parity:
                self.current_settings['parity'] = target_parity
                changed.add('parity')
            if self.current_settings['bytesize'] != target_bits:
                self.current_settings['bytesize'] = target_bits
                changed.add('bytesize')
            if self.current_settings['stopbits'] != target_stops:
                self.current_settings['stopbits'] = target_stops
                changed.add('stopbits')
        elif self.com_setting_policy == 'whitelist':
            default_baud = self.whitelist_settings.get('default_baud', 9600)
            if not (ESP_BAUD_MIN <= default_baud <= ESP_BAUD_MAX):
                default_baud = 9600
            min_b, max_b = self.whitelist_settings.get('baud_range') or self.baud_range or (ESP_BAUD_MIN, ESP_BAUD_MAX)
            clamped_default = (
                default_baud if (min_b <= default_baud <= max_b) else max(min_b, min(default_baud, max_b))
            )
            cur_baud = self.current_settings['baudrate']
            if prev_policy != 'whitelist' and self._last_app_baud is None:
                if cur_baud != clamped_default:
                    self.current_settings['baudrate'] = clamped_default
                    changed.add('baudrate')
            elif not (min_b <= cur_baud <= max_b):
                target_b = default_baud if (min_b <= default_baud <= max_b) else max(min_b, min(cur_baud, max_b))
                if cur_baud != target_b:
                    self.current_settings['baudrate'] = target_b
                    changed.add('baudrate')

            allowed_parity = set(self.whitelist_settings.get('parity') or ESP_PARITIES) & set(ESP_PARITIES)
            if allowed_parity and self.current_settings['parity'] not in allowed_parity:
                fallback_p = self.parity_policy if self.parity_policy in allowed_parity else sorted(allowed_parity)[0]
                self.current_settings['parity'] = fallback_p
                changed.add('parity')

            allowed_bits = {int(b) for b in (self.whitelist_settings.get('bytesize') or ESP_BYTESIZES) if int(b) in ESP_BYTESIZES}
            if allowed_bits and self.current_settings['bytesize'] not in allowed_bits:
                fallback_b = self.bytesize_policy if self.bytesize_policy in allowed_bits else max(allowed_bits)
                self.current_settings['bytesize'] = fallback_b
                changed.add('bytesize')

            allowed_stops = {int(s) for s in (self.whitelist_settings.get('stopbits') or ESP_STOPBITS) if int(s) in ESP_STOPBITS}
            if allowed_stops and self.current_settings['stopbits'] not in allowed_stops:
                fallback_s = self.stopbits_policy if self.stopbits_policy in allowed_stops else min(allowed_stops)
                self.current_settings['stopbits'] = fallback_s
                changed.add('stopbits')
        return changed

    def parse_and_forward(self, data, suppress_setting_send=False, forward_data=True):
        """Parse raw serial data, strip in-band events, and forward clean bytes to the ESP.
        Ordering is strictly preserved: data preceding a baud/framing change is queued
        before the in-sequence PKT_UART_SET packet.
        """
        if not data:
            return

        if self.state == 'NORMAL' and 0xFF not in data:
            if forward_data:
                self._send_data(data)
            return

        net_payload = bytearray()
        accumulated_changed = set()
        pos = 0
        n = len(data)

        while pos < n:
            if self.state == 'NORMAL':
                ff_idx = data.find(0xFF, pos)
                if ff_idx == -1:
                    if forward_data:
                        net_payload.extend(data[pos:])
                    break
                if ff_idx > pos and forward_data:
                    net_payload.extend(data[pos:ff_idx])
                self.state = 'ESC'
                pos = ff_idx + 1

            elif self.state == 'ESC':
                b = data[pos]
                pos += 1
                if b == 0x00 or b == 0xFF:
                    if forward_data:
                        net_payload.append(0xFF)
                    self.state = 'NORMAL'
                elif b in self.EVENT_LENGTHS:
                    self.state = 'EVENT'
                    self.event_type = b
                    self.expected_length = self.EVENT_LENGTHS[b]
                    self.buffer.clear()
                else:
                    self.logger.warning(f"Ignored unrecognized com0com in-band escape byte 0x{b:02X}",
                                        extra={"category": log_helpers.WARN})
                    self.state = 'NORMAL'

            elif self.state == 'EVENT':
                needed = self.expected_length - len(self.buffer)
                chunk = data[pos:pos + needed]
                self.buffer.extend(chunk)
                pos += len(chunk)

                if len(self.buffer) == self.expected_length:
                    if self.event_type == 0x01 and len(self.buffer) >= 2 and forward_data:
                        net_payload.append(self.buffer[1])
                    elif self.event_type in self.NON_DATA_EVENTS and forward_data and net_payload:
                        self._send_data(bytes(net_payload))
                        net_payload.clear()

                    changed_fields = self._handle_event(suppress_setting_send=suppress_setting_send)
                    self.state = 'NORMAL'

                    if changed_fields:
                        if forward_data and net_payload:
                            self._send_data(bytes(net_payload))
                            net_payload.clear()
                        accumulated_changed.update(changed_fields)

                    has_next_event = (
                        pos + 1 < n
                        and data[pos] == 0xFF
                        and data[pos + 1] in self.NON_DATA_EVENTS
                    )
                    if accumulated_changed and not has_next_event:
                        if not suppress_setting_send:
                            self.engine.apply_uart_config(self.current_settings, accumulated_changed)
                        accumulated_changed.clear()

        if accumulated_changed and not suppress_setting_send:
            self.engine.apply_uart_config(self.current_settings, accumulated_changed)
            accumulated_changed.clear()

        if forward_data and net_payload:
            self._send_data(bytes(net_payload))

    def _send_data(self, payload):
        if not payload:
            return
        self.engine.send_data(bytes(payload))

    def _handle_event(self, suppress_setting_send=False):
        if self.event_type == 0x10:
            return self._handle_baud_event(suppress_setting_send=suppress_setting_send)
        elif self.event_type == 0x11:
            return self._handle_line_event(suppress_setting_send=suppress_setting_send)
        elif self.event_type == 0x03:
            return self._handle_modem_status_event()
        elif self.event_type in (0x01, 0x02):
            return set()
        return set()

    def _handle_modem_status_event(self):
        mst = self.buffer[0]
        dsr = bool(mst & 0x20)
        if self._prev_dsr is None or dsr != self._prev_dsr:
            self._prev_dsr = dsr
            if dsr:
                self.logger.info("ECU software opened COM port",
                                 extra={"category": log_helpers.PORT_CFG})
                self.engine.on_app_connected()
            else:
                self.logger.debug("Application disconnected from virtual port (DSR dropped)",
                                  extra={"category": log_helpers.PORT_CFG})
                self.engine.on_app_disconnected()
        return set()

    def _handle_baud_event(self, suppress_setting_send=False):
        changed = set()
        new_baud = struct.unpack('<I', self.buffer)[0]

        if not suppress_setting_send and hasattr(self.engine, '_app_open') and self.engine._app_open is False:
            if hasattr(self.engine, 'on_app_connected'):
                self.engine.on_app_connected()

        if new_baud != self._last_app_baud:
            self._last_app_baud = new_baud
            if hasattr(self.engine, 'on_app_baud_probe'):
                self.engine.on_app_baud_probe(new_baud)

        if self.com_setting_policy == 'force':
            self.logger.debug(f"Force mode active; ignoring COM port baud change to {new_baud}",
                              extra={"category": log_helpers.PORT_CFG})
            return changed

        if self.com_setting_policy == 'whitelist':
            low, high = self.whitelist_settings.get('baud_range') or self.baud_range or (ESP_BAUD_MIN, ESP_BAUD_MAX)
            if not (low <= new_baud <= high):
                self.logger.debug(f"Baud {new_baud} rejected by whitelist range {low}-{high}; ignoring",
                                  extra={"category": log_helpers.PORT_CFG})
                return changed

        if not (ESP_BAUD_MIN <= new_baud <= ESP_BAUD_MAX):
            self.logger.warning(f"Baud {new_baud} unsupported by ESP ({ESP_BAUD_MIN}-{ESP_BAUD_MAX}); ignoring",
                                extra={"category": log_helpers.WARN})
            return changed

        if new_baud != self.current_settings['baudrate']:
            self.logger.debug(f"COM Port Baud Changed from {self.current_settings['baudrate']} to {new_baud}",
                              extra={"category": log_helpers.PORT_CFG})
            self.current_settings['baudrate'] = new_baud
            changed.add('baudrate')
            # Discard stale unread RX bytes sampled at the previous baud rate from virtual COM port and queue
            if hasattr(self.engine, '_purge_app_bound_data'):
                self.engine._purge_app_bound_data()

        return changed

    def _handle_line_event(self, suppress_setting_send=False):
        if not suppress_setting_send and hasattr(self.engine, '_app_open') and self.engine._app_open is False:
            if hasattr(self.engine, 'on_app_connected'):
                self.engine.on_app_connected()
        changed = set()
        databits, parity, stop = struct.unpack('<BBB', self.buffer)
        new_parity = self.PARITY_MAP.get(parity, 'N')
        new_stop = self.STOPBITS_MAP.get(stop, 1)

        if self.com_setting_policy == 'force':
            self.logger.debug("Force mode active; ignoring COM port line change",
                              extra={"category": log_helpers.PORT_CFG})
            return changed

        if self.com_setting_policy == 'whitelist':
            self._apply_whitelist_changes(changed, databits, new_parity, new_stop)
        else:
            self._apply_unrestricted_changes(changed, databits, new_parity, new_stop)

        return changed

    def _apply_whitelist_changes(self, changed, databits, new_parity, new_stop):
        allowed_bytesize = self.whitelist_settings.get('bytesize') or {self.bytesize_policy}
        allowed_parity = self.whitelist_settings.get('parity') or {self.parity_policy}
        allowed_stopbits = self.whitelist_settings.get('stopbits') or {self.stopbits_policy}

        self._apply_if_allowed('bytesize', databits, allowed_bytesize, changed)
        self._apply_if_allowed('parity', new_parity, allowed_parity, changed)
        self._apply_if_allowed('stopbits', new_stop, allowed_stopbits, changed)

    def _apply_unrestricted_changes(self, changed, databits, new_parity, new_stop):
        self._apply_setting_change('bytesize', databits, changed)
        self._apply_setting_change('parity', new_parity, changed)
        self._apply_setting_change('stopbits', new_stop, changed)

    def _apply_if_allowed(self, field, new_val, allowed_set, changed):
        if new_val not in allowed_set:
            self.logger.debug(f"{field.capitalize()} {new_val} rejected by whitelist; ignoring",
                              extra={"category": log_helpers.PORT_CFG})
        else:
            self._apply_setting_change(field, new_val, changed)

    def _apply_setting_change(self, field, new_val, changed):
        supported = {
            'bytesize': ESP_BYTESIZES,
            'parity': ESP_PARITIES,
            'stopbits': ESP_STOPBITS,
        }.get(field)
        if supported is not None and new_val not in supported:
            self.logger.warning(f"{field.capitalize()} {new_val} unsupported by ESP; ignoring",
                                extra={"category": log_helpers.WARN})
            return
        if new_val != self.current_settings[field]:
            self.logger.debug(f"COM Port {field.capitalize()} Changed from {self.current_settings[field]} to {new_val}",
                              extra={"category": log_helpers.PORT_CFG})
            self.current_settings[field] = new_val
            changed.add(field)

