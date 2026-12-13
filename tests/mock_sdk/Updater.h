#pragma once
#include "Arduino.h"

#define U_FLASH 0

class UpdaterClass {
public:
    bool begin(size_t, int = U_FLASH) { return true; }
    size_t write(uint8_t*, size_t len) { return len; }
    bool end(bool = false) { return true; }
    int getError() const { return 0; }
};

extern UpdaterClass Update;

