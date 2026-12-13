#pragma once
#include <stdint.h>

struct udp_pcb {
    uint16_t local_port;
    uint8_t tos;
    struct udp_pcb* next;
};

extern struct udp_pcb* udp_pcbs;

