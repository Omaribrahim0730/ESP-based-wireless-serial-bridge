#pragma once
#include "Arduino.h"

class EEPROMClass {
    uint8_t data_[512];
public:
    EEPROMClass() { memset(data_, 0xFF, sizeof(data_)); }
    void begin(size_t) {}
    void write(int idx, uint8_t val) {
        if (idx >= 0 && idx < 512) data_[idx] = val;
    }
    bool commit() { return true; }
    template<typename T>
    void get(int idx, T& t) {
        if (idx >= 0 && idx + sizeof(T) <= 512) {
            memcpy(&t, data_ + idx, sizeof(T));
        }
    }
    template<typename T>
    void put(int idx, const T& t) {
        if (idx >= 0 && idx + sizeof(T) <= 512) {
            memcpy(data_ + idx, &t, sizeof(T));
        }
    }
};

extern EEPROMClass EEPROM;

