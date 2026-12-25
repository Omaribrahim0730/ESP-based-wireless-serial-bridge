#pragma once
#include <stdint.h>

enum phy_mode_t {
    PHY_MODE_11B = 1,
    PHY_MODE_11G = 2,
    PHY_MODE_11N = 3
};

enum sleep_type_t {
    NONE_SLEEP_T = 0,
    LIGHT_SLEEP_T = 1,
    MODEM_SLEEP_T = 2
};

enum FIXED_RATE {
    PHY_RATE_48       = 0x8,
    PHY_RATE_24       = 0x9,
    PHY_RATE_12       = 0xA,
    PHY_RATE_6        = 0xB,
    PHY_RATE_54       = 0xC,
    PHY_RATE_36       = 0xD,
    PHY_RATE_18       = 0xE,
    PHY_RATE_9        = 0xF,
};

#define FIXED_RATE_MASK_NONE    0x00
#define FIXED_RATE_MASK_STA     0x01
#define FIXED_RATE_MASK_AP      0x02
#define FIXED_RATE_MASK_ALL     0x03

enum support_rate {
    RATE_11B5M  = 0,
    RATE_11B11M = 1,
    RATE_11B1M  = 2,
    RATE_11B2M  = 3,
    RATE_11G6M  = 4,
    RATE_11G12M = 5,
    RATE_11G24M = 6,
    RATE_11G48M = 7,
    RATE_11G54M = 8,
    RATE_11G9M  = 9,
    RATE_11G18M = 10,
    RATE_11G36M = 11,
};

enum RATE_11B_ID {
    RATE_11B_B11M   = 0,
    RATE_11B_B5M    = 1,
    RATE_11B_B2M    = 2,
    RATE_11B_B1M    = 3,
};

enum RATE_11G_ID {
    RATE_11G_G54M   = 0,
    RATE_11G_G48M   = 1,
    RATE_11G_G36M   = 2,
    RATE_11G_G24M   = 3,
    RATE_11G_G18M   = 4,
    RATE_11G_G12M   = 5,
    RATE_11G_G9M    = 6,
    RATE_11G_G6M    = 7,
    RATE_11G_B5M    = 8,
    RATE_11G_B2M    = 9,
    RATE_11G_B1M    = 10
};

enum RATE_11N_ID {
    RATE_11N_MCS7S  = 0,
    RATE_11N_MCS7   = 1,
    RATE_11N_MCS6   = 2,
    RATE_11N_MCS5   = 3,
    RATE_11N_MCS4   = 4,
    RATE_11N_MCS3   = 5,
    RATE_11N_MCS2   = 6,
    RATE_11N_MCS1   = 7,
    RATE_11N_MCS0   = 8,
    RATE_11N_B5M    = 9,
    RATE_11N_B2M    = 10,
    RATE_11N_B1M    = 11
};

#define RC_LIMIT_11B        0
#define RC_LIMIT_11G        1
#define RC_LIMIT_11N        2

#define LIMIT_RATE_MASK_NONE    0x00
#define LIMIT_RATE_MASK_STA     0x01
#define LIMIT_RATE_MASK_AP      0x02
#define LIMIT_RATE_MASK_ALL     0x03

extern phy_mode_t mock_phy_mode;
extern sleep_type_t mock_sleep_type;
extern uint8_t mock_phy_powerup_option;
extern uint8_t mock_phy_rfoption;
extern bool mock_phy_freq_trace_enabled;
extern uint16_t mock_phy_tpw_vdd33;
extern uint8_t mock_phy_max_tpw;
extern uint32_t mock_phy_tpw_vdd33_calls;
extern uint8_t mock_fixed_rate_mask;
extern uint8_t mock_fixed_rate_val;
extern uint8_t mock_rate_limit_mode;
extern uint8_t mock_limit_rate_mask;
extern uint32_t mock_set_phy_mode_calls;
extern uint8_t mock_sup_rate_min;
extern uint8_t mock_sup_rate_max;
extern bool mock_force_ack6m;
extern uint8_t mock_mac_retry_limit;
extern uint8_t mock_ac_id;
extern uint8_t mock_ac_aifs;
extern uint8_t mock_ac_cwmin;
extern uint8_t mock_ac_cwmax;
extern uint16_t mock_ac_txop;

inline phy_mode_t wifi_get_phy_mode() { return mock_phy_mode; }
inline void wifi_set_phy_mode(phy_mode_t m) { mock_phy_mode = m; mock_set_phy_mode_calls++; }
inline void system_phy_set_max_tpw(uint8_t tpw) { mock_phy_max_tpw = tpw; }
inline void system_phy_set_powerup_option(uint8_t opt) { mock_phy_powerup_option = opt; }
inline void system_phy_set_rfoption(uint8_t opt) { mock_phy_rfoption = opt; }
inline void system_phy_freq_trace_enable(bool en) { mock_phy_freq_trace_enabled = en; }
inline void system_phy_set_tpw_via_vdd33(uint16_t vdd) { mock_phy_tpw_vdd33 = vdd; mock_phy_tpw_vdd33_calls++; }
inline void wifi_fpm_close() {}
inline void wifi_set_sleep_type(sleep_type_t s) { mock_sleep_type = s; }
inline sleep_type_t wifi_get_sleep_type() { return mock_sleep_type; }
inline uint8_t wifi_get_opmode() { return 2; }
struct ipv4_addr {
    uint32_t addr;
};

struct station_info {
    struct { struct station_info *stqe_next; } next;
    uint8_t bssid[6];
    struct ipv4_addr ip;
};

extern station_info *mock_softap_station_list;
extern int8_t mock_softap_peer_rssi;
extern int16_t mock_noisefloor_qdb;

inline struct station_info *wifi_softap_get_station_info(void) { return mock_softap_station_list; }
inline void wifi_softap_free_station_info(void) {}

extern "C" {
inline int8_t ic_get_rssi(uint8_t if_idx, const uint8_t *mac) {
    (void)if_idx;
    return (mac != nullptr) ? mock_softap_peer_rssi : (int8_t)31;
}
inline int16_t ram_get_noisefloor(void) { return mock_noisefloor_qdb; }
inline void wDevForceAck6M(bool en) { mock_force_ack6m = en; }
inline void lmacSetRetryLimit(uint8_t lim) { mock_mac_retry_limit = lim; }
inline void lmacSetAcParam(uint8_t ac, uint8_t aifs, uint8_t cmin, uint8_t cmax, uint16_t txop) {
    mock_ac_id = ac;
    mock_ac_aifs = aifs;
    mock_ac_cwmin = cmin;
    mock_ac_cwmax = cmax;
    mock_ac_txop = txop;
}
}

inline int wifi_set_user_fixed_rate(uint8_t mask, uint8_t rate) { mock_fixed_rate_mask = mask; mock_fixed_rate_val = rate; return 0; }
inline int wifi_set_user_sup_rate(uint8_t min_r, uint8_t max_r) {
    if (max_r < min_r) return -1;
    mock_sup_rate_min = min_r;
    mock_sup_rate_max = max_r;
    return 0;
}
inline bool wifi_set_user_rate_limit(uint8_t mode, uint8_t, uint8_t, uint8_t) { mock_rate_limit_mode = mode; return true; }
inline bool wifi_set_user_limit_rate_mask(uint8_t mask) { mock_limit_rate_mask = mask; return true; }

