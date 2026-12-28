#include "../../esp_firmware/src/main.cpp"

uint32_t mock_gpf_reg[16] = {0};
uint32_t mock_usc0_reg[4] = {0};
unsigned long mock_millis_val = 1000;
unsigned long mock_micros_val = 1000000;
unsigned long mock_last_delay_us = 0;
unsigned long mock_total_delay_us = 0;

HardwareSerialMock Serial;
EEPROMClass EEPROM;
ESP8266WiFiClass WiFi;
EspClass ESP;
UpdaterClass Update;
static struct udp_pcb mock_data_pcb = {DATA_PORT, 0xFF, nullptr};
struct udp_pcb* udp_pcbs = &mock_data_pcb;
phy_mode_t mock_phy_mode = PHY_MODE_11N;
sleep_type_t mock_sleep_type = NONE_SLEEP_T;
uint8_t mock_phy_powerup_option = 0;
uint8_t mock_phy_rfoption = 0;
bool mock_phy_freq_trace_enabled = false;
uint16_t mock_phy_tpw_vdd33 = 0;
uint8_t mock_phy_max_tpw = 0;
uint32_t mock_phy_tpw_vdd33_calls = 0;
uint8_t mock_fixed_rate_mask = 0;
uint8_t mock_fixed_rate_val = 0;
uint8_t mock_rate_limit_mode = 0xFF;
uint8_t mock_limit_rate_mask = 0;
uint32_t mock_set_phy_mode_calls = 0;
uint8_t mock_sup_rate_min = 0;
uint8_t mock_sup_rate_max = 0;
bool mock_force_ack6m = false;
uint8_t mock_mac_retry_limit = 0;
uint8_t mock_ac_id = 0;
uint8_t mock_ac_aifs = 0;
uint8_t mock_ac_cwmin = 0;
uint8_t mock_ac_cwmax = 0;
uint16_t mock_ac_txop = 0;
static station_info mock_default_sta = {{nullptr}, {0xBE, 0x9D, 0x5A, 0x49, 0x7A, 0x10}, {0x0204A8C0u}};
station_info *mock_softap_station_list = &mock_default_sta;
int8_t mock_softap_peer_rssi = -54;
int16_t mock_noisefloor_qdb = -376; // -94.0 dBm
extern "C" {
volatile int16_t phy_freq_offset = 0;
volatile int16_t TestStaFreqCalValFilter = 0;
volatile int16_t avg_freqoffset_sta_freqcal = 0;
volatile int16_t AvgFreqOffsetInOneChk = 0;
}

static void simulate_boot_rf_pre_init() {
    mock_phy_mode = PHY_MODE_11N;
    mock_phy_powerup_option = 0;
    mock_phy_rfoption = 0;
    mock_phy_freq_trace_enabled = false;
    mock_phy_tpw_vdd33 = 0;
    mock_phy_max_tpw = 0;
    mock_phy_tpw_vdd33_calls = 0;
    mock_fixed_rate_mask = 0;
    mock_fixed_rate_val = 0;
    mock_rate_limit_mode = 0xFF;
    mock_limit_rate_mask = 0;
    mock_set_phy_mode_calls = 0;
    mock_sup_rate_min = 0;
    mock_sup_rate_max = 0;
    mock_force_ack6m = false;
    mock_mac_retry_limit = 0;
    mock_ac_id = 0;
    mock_ac_aifs = 0;
    mock_ac_cwmin = 0;
    mock_ac_cwmax = 0;
    mock_ac_txop = 0;
    int rf_m = __get_rf_mode();
    if (rf_m >= 0) {
        system_phy_set_rfoption((uint8_t)rf_m);
    }
    __run_user_rf_pre_init();
}

extern "C" {

__declspec(dllexport) void fw_init() {
    mock_millis_val = 1000;
    mock_micros_val = 1000000;
    mock_last_delay_us = 0;
    mock_total_delay_us = 0;
    Serial.rx_fifo.clear();
    Serial.tx_fifo.clear();
    Serial.wire_tx_history.clear();
    Serial.hw_tx_fifo_cap = 128;
    Serial.baud_rate = DEFAULT_BAUDRATE;
    Serial.rx_overrun = false;
    Serial.flush_calls = 0;
    dataUDP.rx_queue.clear();
    dataUDP.tx_queue.clear();
    discoveryUDP.rx_queue.clear();
    discoveryUDP.tx_queue.clear();
    controlClient.is_connected = false;
    controlClient.rx_buf.clear();
    controlClient.tx_buf.clear();
    ctrlBufIndex = 0;
    ctrlLineOverflow = false;
    ctrlScanPending = false;
    fallbackScanActive = false;
    fallbackScanStartMs = 0;
    WiFi.pending_scan_ticks = 0;
    WiFi.mock_scan_count = 1;
    WiFi.scan_start_count = 0;
    WiFi.mock_scan_ssid = "TestAP";
    ESP.was_reset = false;
    WiFi.configured_ip = IPAddress(0, 0, 0, 0);
    WiFi.configured_gw = IPAddress(0, 0, 0, 0);
    WiFi.configured_sn = IPAddress(0, 0, 0, 0);
    WiFi.configured_dns1 = IPAddress(0, 0, 0, 0);
    WiFi.last_softap_beacon_ms = 0;
    mock_data_pcb.local_port = DATA_PORT;
    mock_data_pcb.tos = 0xFF;
    mock_data_pcb.next = nullptr;
    udp_pcbs = &mock_data_pcb;
    activeUdpTos = 0x00;
    activeForceAck6M = true;
    activeMacRetryLimit = 15;
    activeAcAifs = 1;
    activeAcCwMin = 2;
    activeAcCwMax = 6;
    activeCoalesceMode = 1;
    activeBeaconIntMs = 100;
    ESP.mock_vcc_mv = 3384;
    ESP.mock_free_heap = 40000;
    ESP.mock_max_free_block = 36000;
    vccMonitorEnabled = false;
    vccBootMv = 0;
    vccNowMv = 0;
    vccMinMv = 0xFFFF;
    vccMaxMv = 0;
    lastTpwCalMv = 0;
    lastVccSampleMs = 0;
    heapMinBytes = 0xFFFFFFFFUL;
    lastHeapSampleMs = 0;
    phy_freq_offset = 0;
    TestStaFreqCalValFilter = 0;
    avg_freqoffset_sta_freqcal = 0;
    AvgFreqOffsetInOneChk = 0;
    mock_softap_station_list = &mock_default_sta;
    mock_softap_peer_rssi = -54;
    mock_noisefloor_qdb = -376;
    espMacTxSuccess = 0;
    espMacAckTimeouts = 0;
    espMacTxErrors = 0;
    espMacCollisions = 0;
    invalidatePeerMacCache();
    udpSessionActive = false;
    strictModeActive = false;
    lastStrictAbortReason = 0;
    espUartRxOverruns = 0;
    udpRemotePort = 0;
    serialInitialized = false;
    currentBaudRate = DEFAULT_BAUDRATE;
    currentDataBits = DEFAULT_DATABITS;
    currentParity = DEFAULT_PARITY;
    currentStopBits = DEFAULT_STOPBITS;
    restartScheduled = false;
    restartDelayMs = 100;
    lastFallbackActivityMs = 0;
    isOtaMode = false;
    otaWipeEeprom = false;
    resetUdpSessionState();
    simulate_boot_rf_pre_init();
    setup();
}

static uint64_t mock_us_Remainder = 0;

__declspec(dllexport) void fw_set_time_us(unsigned long us) {
    mock_micros_val = us;
    mock_millis_val = us / 1000UL;
    mock_us_Remainder = us % 1000UL;
}

__declspec(dllexport) void fw_set_clocks(unsigned long ms, unsigned long us) {
    mock_millis_val = ms;
    mock_micros_val = us;
    mock_us_Remainder = us % 1000UL;
}

__declspec(dllexport) void fw_advance_time_us(unsigned long delta_us) {
    mock_micros_val = (unsigned long)((uint32_t)mock_micros_val + (uint32_t)delta_us);
    uint64_t total_rem = mock_us_Remainder + delta_us;
    mock_millis_val = (unsigned long)((uint32_t)mock_millis_val + (uint32_t)(total_rem / 1000ULL));
    mock_us_Remainder = total_rem % 1000ULL;
}

__declspec(dllexport) unsigned long fw_get_micros() { return mock_micros_val; }
__declspec(dllexport) unsigned long fw_get_millis() { return mock_millis_val; }
__declspec(dllexport) unsigned long fw_get_last_delay_us() { return mock_last_delay_us; }
__declspec(dllexport) unsigned long fw_get_total_delay_us() { return mock_total_delay_us; }

__declspec(dllexport) void fw_step() {
    handleUdpData();
    handleControlClient();
}

__declspec(dllexport) void fw_push_udp_rx(uint32_t ip_le, uint16_t port, const uint8_t* data, int len) {
    MockUdpPacket pkt;
    pkt.ip = IPAddress(ip_le);
    pkt.port = port;
    pkt.data.assign(data, data + len);
    dataUDP.rx_queue.push_back(pkt);
}

__declspec(dllexport) int fw_pop_udp_tx(uint32_t* out_ip_le, uint16_t* out_port, uint8_t* out_buf, int max_len) {
    if (dataUDP.tx_queue.empty()) return -1;
    MockUdpPacket pkt = dataUDP.tx_queue.front();
    dataUDP.tx_queue.pop_front();
    if (out_ip_le) *out_ip_le = (uint32_t)pkt.ip;
    if (out_port) *out_port = pkt.port;
    int copy_len = std::min((int)pkt.data.size(), max_len);
    if (copy_len > 0 && out_buf) {
        memcpy(out_buf, pkt.data.data(), copy_len);
    }
    return copy_len;
}

__declspec(dllexport) void fw_push_uart_rx(const uint8_t* data, int len) {
    if (len <= 0) return;
    if (prevAvail == 0 && Serial.rx_fifo.empty()) {
        rxFirstByteUs = mock_micros_val;
    }
    for (int i = 0; i < len; ++i) {
        Serial.rx_fifo.push_back(data[i]);
    }
    rxLastNewByteUs = mock_micros_val;
    prevAvail = (int)Serial.rx_fifo.size();
}

__declspec(dllexport) int fw_get_uart_rx_avail() {
    return (int)Serial.rx_fifo.size();
}

__declspec(dllexport) int fw_pop_uart_wire_tx(uint8_t* out_buf, int max_len) {
    if (Serial.wire_tx_history.empty()) return 0;
    int copy_len = std::min((int)Serial.wire_tx_history.size(), max_len);
    if (copy_len > 0 && out_buf) {
        memcpy(out_buf, Serial.wire_tx_history.data(), copy_len);
    }
    Serial.wire_tx_history.erase(Serial.wire_tx_history.begin(), Serial.wire_tx_history.begin() + copy_len);
    return copy_len;
}

__declspec(dllexport) void fw_drain_hw_tx_fifo(int bytes_to_drain) {
    int remaining = bytes_to_drain;
    while (remaining > 0) {
        serviceUartTxRing();
        if (Serial.tx_fifo.empty()) break;
        int n = std::min(remaining, (int)Serial.tx_fifo.size());
        Serial.tx_fifo.erase(Serial.tx_fifo.begin(), Serial.tx_fifo.begin() + n);
        remaining -= n;
    }
    serviceUartTxRing();
}

__declspec(dllexport) void fw_set_hw_tx_fifo_cap(int cap) {
    Serial.hw_tx_fifo_cap = (size_t)std::max(0, cap);
}

__declspec(dllexport) int fw_get_uart_tx_ring_count() { return (int)uartTxCount; }
__declspec(dllexport) int fw_get_hw_tx_fifo_count() { return (int)Serial.tx_fifo.size(); }
__declspec(dllexport) int fw_get_uart_tx_space() { return (int)uartTxSpace(); }
__declspec(dllexport) uint32_t fw_get_baud_rate() { return currentBaudRate; }
__declspec(dllexport) uint8_t fw_get_data_bits() { return currentDataBits; }
__declspec(dllexport) uint8_t fw_get_parity() { return (uint8_t)currentParity; }
__declspec(dllexport) uint8_t fw_get_stop_bits() { return currentStopBits; }
__declspec(dllexport) uint16_t fw_get_tx_next_seq() { return txNextSeq; }
__declspec(dllexport) uint16_t fw_get_rx_expected_seq() { return rxExpectedSeq; }
__declspec(dllexport) void fw_set_seqs(uint16_t tx_seq, uint16_t rx_exp) {
    txNextSeq = tx_seq;
    rxExpectedSeq = rx_exp;
}
__declspec(dllexport) int fw_is_session_active() { return udpSessionActive ? 1 : 0; }

__declspec(dllexport) int fw_get_active_tx_window_count() {
    int c = 0;
    for (int i = 0; i < TX_WINDOW_SIZE; ++i) {
        if (txWindow[i].active) c++;
    }
    return c;
}

__declspec(dllexport) void fw_send_ctrl_command(const char* cmd, char* out_reply, int max_len) {
    controlClient.is_connected = true;
    controlClient.tx_buf.clear();
    processControlCommand(cmd);
    if (ctrlScanPending && WiFi.pending_scan_ticks == 0) {
        handleControlClient();
    }
    int copy_len = std::min((int)controlClient.tx_buf.size(), max_len - 1);
    if (copy_len > 0 && out_reply) {
        memcpy(out_reply, controlClient.tx_buf.data(), copy_len);
    }
    if (out_reply && max_len > 0) out_reply[copy_len] = '\0';
}

__declspec(dllexport) void fw_set_scan_delay_ticks(int ticks) {
    WiFi.pending_scan_ticks = std::max(0, ticks);
}

__declspec(dllexport) int fw_is_ctrl_scan_pending() {
    return ctrlScanPending ? 1 : 0;
}

__declspec(dllexport) void fw_push_ctrl_rx(const uint8_t* data, int len) {
    controlClient.is_connected = true;
    for (int i = 0; i < len; ++i) {
        controlClient.rx_buf.push_back(data[i]);
    }
}

__declspec(dllexport) int fw_pop_ctrl_tx(char* out_reply, int max_len) {
    int copy_len = std::min((int)controlClient.tx_buf.size(), max_len - 1);
    if (copy_len > 0 && out_reply) {
        memcpy(out_reply, controlClient.tx_buf.data(), copy_len);
    }
    if (out_reply && max_len > 0) out_reply[copy_len] = '\0';
    controlClient.tx_buf.erase(0, copy_len);
    return copy_len;
}

__declspec(dllexport) uint32_t fw_get_configured_sta_gw() {
    return (uint32_t)WiFi.configured_gw;
}

__declspec(dllexport) uint32_t fw_get_saved_sta_gw() {
    return bridgeCfg.sta_gateway;
}

__declspec(dllexport) void fw_reinit_from_eeprom() {
    ESP.was_reset = false;
    restartScheduled = false;
    restartDelayMs = 100;
    lastFallbackActivityMs = 0;
    isOtaMode = false;
    otaWipeEeprom = false;
    vccBootMv = 0;
    vccNowMv = 0;
    vccMinMv = 0xFFFF;
    vccMaxMv = 0;
    lastTpwCalMv = 0;
    simulate_boot_rf_pre_init();
    loadConfig();
    initWiFi();
    sampleVccRail(true);
    lastVccSampleMs = millis();
}

__declspec(dllexport) uint8_t fw_get_phy_powerup_option() {
    return mock_phy_powerup_option;
}

__declspec(dllexport) uint8_t fw_get_phy_rfoption() {
    return mock_phy_rfoption;
}

__declspec(dllexport) int fw_get_phy_freq_trace_enabled() {
    return mock_phy_freq_trace_enabled ? 1 : 0;
}

__declspec(dllexport) uint16_t fw_get_phy_tpw_vdd33() {
    return mock_phy_tpw_vdd33;
}

__declspec(dllexport) uint8_t fw_get_phy_max_tpw() {
    return mock_phy_max_tpw;
}

__declspec(dllexport) uint32_t fw_get_phy_tpw_vdd33_calls() {
    return mock_phy_tpw_vdd33_calls;
}

__declspec(dllexport) uint8_t fw_get_fixed_rate_mask() {
    return mock_fixed_rate_mask;
}

__declspec(dllexport) uint8_t fw_get_fixed_rate_val() {
    return mock_fixed_rate_val;
}

__declspec(dllexport) uint8_t fw_get_rate_limit_mode() {
    return mock_rate_limit_mode;
}

__declspec(dllexport) uint8_t fw_get_limit_rate_mask() {
    return mock_limit_rate_mask;
}

__declspec(dllexport) uint32_t fw_get_set_phy_mode_calls() {
    return mock_set_phy_mode_calls;
}

__declspec(dllexport) int fw_get_adc_mode() {
    return __get_adc_mode();
}

__declspec(dllexport) void fw_set_mock_vcc_raw(uint16_t raw) {
    ESP.mock_vcc_mv = raw;
}

__declspec(dllexport) void fw_set_pll_freq_diag(int16_t pll_off, int16_t filt, int16_t sta_raw, int16_t ap_raw) {
    phy_freq_offset = pll_off;
    TestStaFreqCalValFilter = filt;
    avg_freqoffset_sta_freqcal = sta_raw;
    AvgFreqOffsetInOneChk = ap_raw;
}

__declspec(dllexport) void fw_set_rf_telemetry(int8_t ap_rssi, int16_t nf_qdb, uint32_t mac_ok, uint32_t mac_ackto, uint32_t mac_coll, uint32_t mac_err) {
    mock_softap_peer_rssi = ap_rssi;
    mock_noisefloor_qdb = nf_qdb;
    espMacTxSuccess = mac_ok;
    espMacAckTimeouts = mac_ackto;
    espMacCollisions = mac_coll;
    espMacTxErrors = mac_err;
}

__declspec(dllexport) uint8_t fw_get_data_udp_tos() { return mock_data_pcb.tos; }
__declspec(dllexport) uint8_t fw_get_sup_rate_min() { return mock_sup_rate_min; }
__declspec(dllexport) uint8_t fw_get_sup_rate_max() { return mock_sup_rate_max; }
__declspec(dllexport) int fw_get_force_ack6m() { return mock_force_ack6m ? 1 : 0; }
__declspec(dllexport) uint8_t fw_get_mac_retry_limit() { return mock_mac_retry_limit; }
__declspec(dllexport) uint32_t fw_get_ac_param_packed() {
    return ((uint32_t)mock_ac_id << 24) | ((uint32_t)mock_ac_aifs << 16) |
           ((uint32_t)mock_ac_cwmin << 8) | (uint32_t)mock_ac_cwmax;
}
__declspec(dllexport) int fw_get_softap_beacon_ms() { return WiFi.last_softap_beacon_ms; }
__declspec(dllexport) int fw_is_ota_mode() { return isOtaMode ? 1 : 0; }
__declspec(dllexport) void fw_disconnect_ctrl_client() { controlClient.is_connected = false; }
__declspec(dllexport) void fw_set_mock_heap(uint32_t free_heap, uint32_t max_block) {
    ESP.mock_free_heap = free_heap;
    ESP.mock_max_free_block = max_block;
}
__declspec(dllexport) uint32_t fw_get_uart_rx_buf_size() { return (uint32_t)Serial.rx_buf_size; }
__declspec(dllexport) void fw_trigger_uart_rx_overrun() { Serial.rx_overrun = true; }
__declspec(dllexport) int fw_is_strict_mode_active() { return strictModeActive ? 1 : 0; }
__declspec(dllexport) uint32_t fw_get_uart_rx_overruns() { return espUartRxOverruns; }
__declspec(dllexport) void fw_set_fallback_ap(int en) {
    isFallbackAP = (en != 0);
    if (en != 0) {
        WiFi.mode(WIFI_AP);
    }
}
__declspec(dllexport) int fw_is_fallback_ap() { return isFallbackAP ? 1 : 0; }
__declspec(dllexport) void fw_set_active_wifi_mode(uint8_t mode) { activeWifiMode = mode; }
__declspec(dllexport) void fw_set_mock_scan_ssid(const char* ssid) {
    WiFi.mock_scan_ssid = ssid ? std::string(ssid) : std::string("");
}
__declspec(dllexport) int fw_get_scan_start_count() { return WiFi.scan_start_count; }
__declspec(dllexport) int fw_get_esp_was_reset() { return ESP.was_reset ? 1 : 0; }
__declspec(dllexport) void fw_clear_esp_was_reset() { ESP.was_reset = false; }
__declspec(dllexport) int fw_get_restart_scheduled() { return restartScheduled ? 1 : 0; }
__declspec(dllexport) unsigned long fw_get_restart_delay_ms() { return restartDelayMs; }
__declspec(dllexport) int fw_get_hw_phy_mode() { return (int)wifi_get_phy_mode(); }

__declspec(dllexport) void fw_loop() {
    loop();
}

} // extern "C"
