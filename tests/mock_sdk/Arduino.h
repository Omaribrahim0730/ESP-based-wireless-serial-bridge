#pragma once
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <stdio.h>
#include <stdarg.h>
#include <ctype.h>
#include <algorithm>
#include <string>
#include <vector>
#include <deque>

#define OUTPUT 1
#define INPUT 0
#define LOW 0
#define HIGH 1

enum SerialConfig {
    SERIAL_5N1 = 0x00, SERIAL_6N1 = 0x04, SERIAL_7N1 = 0x08, SERIAL_8N1 = 0x0C,
    SERIAL_5N2 = 0x20, SERIAL_6N2 = 0x24, SERIAL_7N2 = 0x28, SERIAL_8N2 = 0x2C,
    SERIAL_5E1 = 0x02, SERIAL_6E1 = 0x06, SERIAL_7E1 = 0x0A, SERIAL_8E1 = 0x0E,
    SERIAL_5E2 = 0x22, SERIAL_6E2 = 0x26, SERIAL_7E2 = 0x2A, SERIAL_8E2 = 0x2E,
    SERIAL_5O1 = 0x03, SERIAL_6O1 = 0x07, SERIAL_7O1 = 0x0B, SERIAL_8O1 = 0x0F,
    SERIAL_5O2 = 0x23, SERIAL_6O2 = 0x27, SERIAL_7O2 = 0x2B, SERIAL_8O2 = 0x2F
};

extern uint32_t mock_gpf_reg[16];
extern uint32_t mock_usc0_reg[4];
#define GPF(p) (mock_gpf_reg[(p) & 0x0F])
#define GPFPU 7
#define USC0(u) (mock_usc0_reg[(u) & 0x03])

extern unsigned long mock_millis_val;
extern unsigned long mock_micros_val;
extern unsigned long mock_last_delay_us;
extern unsigned long mock_total_delay_us;

inline unsigned long millis() { return mock_millis_val; }
inline unsigned long micros() { return mock_micros_val; }
inline void delay(unsigned long ms) {
    mock_millis_val += ms;
    mock_micros_val += ms * 1000UL;
}
inline void delayMicroseconds(unsigned int us) {
    mock_last_delay_us = us;
    mock_total_delay_us += us;
    mock_micros_val += us;
    mock_millis_val = mock_micros_val / 1000UL;
}
inline void yield() {}
inline void pinMode(uint8_t, uint8_t) {}
inline void digitalWrite(uint8_t, uint8_t) {}

class String {
    std::string s_;
public:
    String() {}
    String(const char* c) : s_(c ? c : "") {}
    String(const std::string& s) : s_(s) {}
    const char* c_str() const { return s_.c_str(); }
    void replace(char f, char t) {
        for (size_t i = 0; i < s_.size(); ++i) {
            if (s_[i] == f) s_[i] = t;
        }
    }
    bool operator==(const char* o) const { return s_ == (o ? o : ""); }
    bool operator==(const String& o) const { return s_ == o.s_; }
};

class IPAddress {
    uint32_t addr_;
public:
    IPAddress() : addr_(0) {}
    IPAddress(uint32_t a) : addr_(a) {}
    IPAddress(uint8_t a, uint8_t b, uint8_t c, uint8_t d) {
        addr_ = ((uint32_t)a) | (((uint32_t)b) << 8) | (((uint32_t)c) << 16) | (((uint32_t)d) << 24);
    }
    operator uint32_t() const { return addr_; }
    uint8_t operator[](int index) const { return (uint8_t)((addr_ >> (index * 8)) & 0xFF); }
    bool operator==(const IPAddress& o) const { return addr_ == o.addr_; }
    bool operator!=(const IPAddress& o) const { return addr_ != o.addr_; }
    bool fromString(const char* str) {
        if (!str) return false;
        unsigned int a, b, c, d;
        char tail = '\0';
        if (sscanf(str, "%u.%u.%u.%u%c", &a, &b, &c, &d, &tail) == 4 && a < 256 && b < 256 && c < 256 && d < 256) {
            addr_ = (a) | (b << 8) | (c << 16) | (d << 24);
            return true;
        }
        return false;
    }
    String toString() const {
        char buf[32];
        snprintf(buf, sizeof(buf), "%u.%u.%u.%u",
                 (unsigned)(addr_ & 0xFF),
                 (unsigned)((addr_ >> 8) & 0xFF),
                 (unsigned)((addr_ >> 16) & 0xFF),
                 (unsigned)((addr_ >> 24) & 0xFF));
        return String(buf);
    }
};

class HardwareSerialMock {
public:
    std::deque<uint8_t> rx_fifo;
    std::vector<uint8_t> tx_fifo;
    std::vector<uint8_t> wire_tx_history;
    size_t hw_tx_fifo_cap = 128;
    uint32_t baud_rate = 9600;
    SerialConfig config = SERIAL_8N1;
    size_t rx_buf_size = 1024;
    bool rx_overrun = false;
    int flush_calls = 0;

    void setRxBufferSize(size_t sz) { rx_buf_size = sz; }
    bool hasOverrun() {
        if (!rx_overrun) return false;
        rx_overrun = false;
        return true;
    }
    void begin(uint32_t baud, SerialConfig cfg = SERIAL_8N1) {
        baud_rate = baud;
        config = cfg;
    }
    void updateBaudRate(uint32_t baud) { baud_rate = baud; }
    void flush() {
        flush_calls++;
        // Drain hardware TX FIFO (bytes were already recorded in wire_tx_history on write)
        tx_fifo.clear();
    }
    int available() const { return (int)rx_fifo.size(); }
    int availableForWrite() const {
        if (tx_fifo.size() >= hw_tx_fifo_cap) return 0;
        return (int)(hw_tx_fifo_cap - tx_fifo.size());
    }
    int read() {
        if (rx_fifo.empty()) return -1;
        uint8_t b = rx_fifo.front();
        rx_fifo.pop_front();
        return (int)b;
    }
    size_t readBytes(char* buf, size_t len) {
        size_t n = 0;
        while (n < len && !rx_fifo.empty()) {
            buf[n++] = (char)rx_fifo.front();
            rx_fifo.pop_front();
        }
        return n;
    }
    size_t write(uint8_t b) {
        if (tx_fifo.size() < hw_tx_fifo_cap) {
            tx_fifo.push_back(b);
            wire_tx_history.push_back(b);
            return 1;
        }
        return 0;
    }
    size_t write(const uint8_t* data, size_t len) {
        size_t written = 0;
        while (written < len && tx_fifo.size() < hw_tx_fifo_cap) {
            tx_fifo.push_back(data[written]);
            wire_tx_history.push_back(data[written]);
            written++;
        }
        return written;
    }
};

extern HardwareSerialMock Serial;
