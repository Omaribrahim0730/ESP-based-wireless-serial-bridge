#pragma once
#include "ESP8266WiFi.h"

struct MockUdpPacket {
    IPAddress ip;
    uint16_t port;
    std::vector<uint8_t> data;
};

class WiFiUDP {
public:
    std::deque<MockUdpPacket> rx_queue;
    MockUdpPacket current_rx;
    size_t current_rx_pos = 0;

    std::deque<MockUdpPacket> tx_queue;
    MockUdpPacket pending_tx;

    uint8_t begin(uint16_t) { return 1; }
    void stop() {}

    int parsePacket() {
        if (rx_queue.empty()) return 0;
        current_rx = rx_queue.front();
        rx_queue.pop_front();
        current_rx_pos = 0;
        return (int)current_rx.data.size();
    }

    int read(uint8_t* buf, size_t max_len) {
        size_t avail = current_rx.data.size() - current_rx_pos;
        size_t to_copy = std::min(avail, max_len);
        if (to_copy > 0) {
            memcpy(buf, current_rx.data.data() + current_rx_pos, to_copy);
            current_rx_pos += to_copy;
        }
        return (int)to_copy;
    }

    int read(char* buf, size_t max_len) {
        return read((uint8_t*)buf, max_len);
    }

    IPAddress remoteIP() const { return current_rx.ip; }
    uint16_t remotePort() const { return current_rx.port; }

    int beginPacket(IPAddress ip, uint16_t port) {
        pending_tx.ip = ip;
        pending_tx.port = port;
        pending_tx.data.clear();
        return 1;
    }

    size_t write(const uint8_t* buf, size_t len) {
        pending_tx.data.insert(pending_tx.data.end(), buf, buf + len);
        return len;
    }

    size_t write(const char* str) {
        if (!str) return 0;
        return write((const uint8_t*)str, strlen(str));
    }

    int endPacket() {
        tx_queue.push_back(pending_tx);
        pending_tx.data.clear();
        return 1;
    }
};

