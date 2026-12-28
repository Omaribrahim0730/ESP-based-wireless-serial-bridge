#pragma once
#include "Arduino.h"

enum WiFiMode_t { WIFI_OFF = 0, WIFI_STA = 1, WIFI_AP = 2, WIFI_AP_STA = 3 };
enum wl_status_t {
    WL_IDLE_STATUS = 0,
    WL_NO_SSID_AVAIL = 1,
    WL_SCAN_COMPLETED = 2,
    WL_CONNECTED = 3,
    WL_CONNECT_FAILED = 4,
    WL_CONNECTION_LOST = 5,
    WL_DISCONNECTED = 6
};
enum WiFiSleepType_t { WIFI_NONE_SLEEP = 0, WIFI_LIGHT_SLEEP = 1, WIFI_MODEM_SLEEP = 2 };

#define ENC_TYPE_WEP  5
#define ENC_TYPE_TKIP 2
#define ENC_TYPE_CCMP 4
#define ENC_TYPE_NONE 7
#define ENC_TYPE_AUTO 8

struct ip4_addr_t { uint32_t addr; };

class DhcpServerMock {
public:
    void setDns(ip4_addr_t) {}
};

class WiFiClient {
public:
    bool is_connected = false;
    std::deque<uint8_t> rx_buf;
    std::string tx_buf;

    operator bool() const { return is_connected; }
    bool connected() const { return is_connected; }
    void stop() { is_connected = false; }
    void setNoDelay(bool) {}
    int available() const { return (int)rx_buf.size(); }
    int read() {
        if (rx_buf.empty()) return -1;
        uint8_t b = rx_buf.front();
        rx_buf.pop_front();
        return (int)b;
    }
    int read(uint8_t* buf, size_t len) {
        size_t n = 0;
        while (n < len && !rx_buf.empty()) {
            buf[n++] = rx_buf.front();
            rx_buf.pop_front();
        }
        return (int)n;
    }
    void print(const char* s) { if (s) tx_buf += s; }
    void printf(const char* fmt, ...) {
        char buf[1024];
        va_list args;
        va_start(args, fmt);
        vsnprintf(buf, sizeof(buf), fmt, args);
        va_end(args);
        tx_buf += buf;
    }
    void flush() {}
};

class WiFiServer {
public:
    bool has_pending_client = false;
    WiFiClient pending_client;
    WiFiServer(uint16_t) {}
    void begin() {}
    void close() {}
    void setNoDelay(bool) {}
    bool hasClient() const { return has_pending_client; }
    WiFiClient accept() {
        has_pending_client = false;
        return pending_client;
    }
};

class ESP8266WiFiClass {
    WiFiMode_t mode_ = WIFI_AP;
    wl_status_t status_ = WL_CONNECTED;
    DhcpServerMock dhcp_;
    bool scan_active_ = false;
public:
    IPAddress configured_ip;
    IPAddress configured_gw;
    IPAddress configured_sn;
    IPAddress configured_dns1;
    int pending_scan_ticks = 0;
    int mock_scan_count = 1;
    int last_softap_beacon_ms = 0;
    int scan_start_count = 0;
    std::string mock_scan_ssid = "TestAP";

    WiFiMode_t getMode() const { return mode_; }
    wl_status_t status() const { return status_; }
    IPAddress localIP() const { return IPAddress(192, 168, 4, 1); }
    void persistent(bool) {}
    void mode(WiFiMode_t m) { mode_ = m; }
    void softAPConfig(IPAddress, IPAddress, IPAddress) {}
    bool softAP(const char*, const char*, int = 1, int = 0, int = 4, int beacon_ms = 100) {
        last_softap_beacon_ms = beacon_ms;
        return true;
    }
    DhcpServerMock& softAPDhcpServer() { return dhcp_; }
    void config(IPAddress ip, IPAddress gw, IPAddress sn,
                IPAddress dns1 = IPAddress(0, 0, 0, 0),
                IPAddress = IPAddress(0, 0, 0, 0)) {
        configured_ip = ip;
        configured_gw = gw;
        configured_sn = sn;
        configured_dns1 = dns1;
    }
    void setAutoReconnect(bool) {}
    void begin(const char*, const char*) {}
    void disconnect(bool = false) {}
    void setSleepMode(WiFiSleepType_t) {}
    int RSSI(int = 0) const { return -50; }
    uint8_t channel(int = 0) const { return 11; }
    String macAddress() const { return String("AA:BB:CC:DD:EE:FF"); }
    void enableSTA(bool en) {
        if (en && mode_ == WIFI_AP) mode_ = WIFI_AP_STA;
        else if (!en && mode_ == WIFI_AP_STA) mode_ = WIFI_AP;
    }
    int scanNetworks(bool async = false, bool = false, uint8_t = 0, uint8_t* = nullptr) {
        scan_start_count++;
        if (async) {
            scan_active_ = true;
            return -1;
        }
        scan_active_ = false;
        return mock_scan_count;
    }
    uint8_t encryptionType(int) const { return ENC_TYPE_CCMP; }
    String SSID(int) const { return String(mock_scan_ssid.c_str()); }
    void scanDelete() {
        if (scan_active_) {
            pending_scan_ticks = 0;
        }
        scan_active_ = false;
    }
    int scanComplete() {
        if (!scan_active_) return -2;
        if (pending_scan_ticks > 0) {
            pending_scan_ticks--;
            if (pending_scan_ticks > 0) {
                return -1;
            }
        }
        scan_active_ = false;
        return mock_scan_count;
    }
    uint8_t softAPgetStationNum() const { return 1; }
};

enum RFMode {
    RF_DEFAULT = 0,
    RF_CAL = 1,
    RF_NO_CAL = 2,
    RF_DISABLED = 4
};

#ifndef RF_MODE
#define RF_MODE(mode) int __get_rf_mode(void) { return (int)(mode); }
#endif

#ifndef RF_PRE_INIT
#define RF_PRE_INIT() void __run_user_rf_pre_init(void)
#endif

#ifndef ADC_MODE
#define ADC_VCC 255
#define ADC_MODE(x) int __get_adc_mode(void) { return (int)(x); }
#endif

class EspClass {
public:
    bool was_reset = false;
    uint16_t mock_vcc_mv = 3384; // 1/1024 V raw (~3305 mV)
    uint32_t mock_free_heap = 40000;
    uint32_t mock_max_free_block = 36000;
    String getResetReason() const { return String("Power On"); }
    uint32_t getFreeHeap() const { return mock_free_heap; }
    uint32_t getMaxFreeBlockSize() const { return mock_max_free_block; }
    uint32_t getFreeSketchSpace() const { return 500000; }
    uint16_t getVcc() const { return mock_vcc_mv; }
    void wdtFeed() {}
    void reset() { was_reset = true; }
    void restart() { was_reset = true; }
};

extern ESP8266WiFiClass WiFi;
extern EspClass ESP;

