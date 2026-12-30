#include <Arduino.h>
#include <EEPROM.h>
#include <ESP8266WiFi.h>
#include <Updater.h>
#include <WiFiUdp.h>
#include <lwip/udp.h>
#include <user_interface.h>

// ESP8266 NONOSDK libphy/libpp frequency-offset globals (signed int16_t, units: kHz):
// - phy_freq_offset            : Applied RF PLL correction (160 MHz mode: -300..0 kHz in 40 kHz steps)
// - TestStaFreqCalValFilter    : Unclamped IIR-filtered measured RX baseband offset (+ or - kHz)
// - avg_freqoffset_sta_freqcal : Latest raw RX baseband window average in Station (STA) mode (kHz)
// - AvgFreqOffsetInOneChk      : Latest raw RX baseband window average in SoftAP mode (kHz)
extern "C" {
extern volatile int16_t phy_freq_offset;
extern volatile int16_t TestStaFreqCalValFilter;
extern volatile int16_t avg_freqoffset_sta_freqcal;
extern volatile int16_t AvgFreqOffsetInOneChk;
extern int8_t ic_get_rssi(uint8_t if_idx, const uint8_t *mac);
extern int16_t ram_get_noisefloor(void);
extern void wDevForceAck6M(bool enable);
extern void lmacSetRetryLimit(uint8_t limit);
extern void lmacSetAcParam(uint8_t ac, uint8_t aifs, uint8_t cwMin, uint8_t cwMax, uint16_t txop);
}

// ESP8266 802.11 hardware MAC TX telemetry counters (updated from IRAM FIQ/ISR
// wrappers around libpp.a's lmacProcess* entry points — zero heap/blocking).
volatile uint32_t espMacTxSuccess = 0;
volatile uint32_t espMacAckTimeouts = 0;
volatile uint32_t espMacTxErrors = 0;
volatile uint32_t espMacCollisions = 0;

#ifdef ESP8266
extern "C" {
extern void __real_lmacProcessTxSuccess(uint32_t a, uint32_t b);
extern void __real_lmacProcessAckTimeout(void);
extern void __real_lmacProcessTxError(uint32_t err);
extern void __real_wDev_ProcessCollision(uint32_t q_idx);

void IRAM_ATTR __wrap_lmacProcessTxSuccess(uint32_t a, uint32_t b) {
  espMacTxSuccess++;
  __real_lmacProcessTxSuccess(a, b);
}

void IRAM_ATTR __wrap_lmacProcessAckTimeout(void) {
  espMacAckTimeouts++;
  __real_lmacProcessAckTimeout();
}

void IRAM_ATTR __wrap_lmacProcessTxError(uint32_t err) {
  // Inside lmac.o, err == 1 or err == 3 dispatches intra-object to
  // lmacProcessAckTimeout (bypassing __wrap_lmacProcessAckTimeout), so count
  // them as ACK timeouts here with zero double-counting.
  if (err == 1u || err == 3u) {
    espMacAckTimeouts++;
  } else {
    espMacTxErrors++;
  }
  __real_lmacProcessTxError(err);
}

void IRAM_ATTR __wrap_wDev_ProcessCollision(uint32_t q_idx) {
  // Called cross-object from lmac.o only for each real hardware collision bit
  // (unlike lmacProcessCollisions which polls even when collision mask == 0).
  espMacCollisions++;
  __real_wDev_ProcessCollision(q_idx);
}
}
#endif

// Enable internal VDD3P3 (3.3V RF power rail) measurement via floating
// TOUT/A0 pin (ESP-01S / bare ESP-12F). Define DISABLE_ADC_VCC in
// platformio.ini for dev boards with an onboard A0 voltage divider (NodeMCU /
// Wemos D1 Mini) so the SDK keeps its default 3.3 V PA calibration and never
// reads TOUT.
#ifndef DISABLE_ADC_VCC
ADC_MODE(ADC_VCC);
#endif
// Enforce RF calibration across wake/reset transitions
RF_MODE(RF_CAL);
// Early-boot PHY hook invoked by core_esp8266_phy.cpp:user_rf_pre_init() before
// Wi-Fi/PHY init on EVERY cold power-up and EVERY ESP.restart() (note: these
// set volatile .bss flags in libphy/libmain, so calling them before
// ESP.restart() is a no-op; they MUST run here in RF_PRE_INIT).
RF_PRE_INIT() {
  // Force full ~200 ms RF calibration (VDD33, TX PA power control, TX/RX IQ
  // mismatch, DC offset, and baseband filters) at current silicon temperature
  // instead of reusing cached flash RF_CAL sector (0xFC000) via Arduino's
  // default phy_init_data[114] = 1.
  system_phy_set_powerup_option(3);
  // Enable automatic high-temperature 26 MHz crystal frequency-offset tracking
  // & carrier compensation.
  system_phy_freq_trace_enable(true);
}

/*
 ==============================================================================
  ESP-01S Wireless UART Bridge — ULL-RUDP (Ultra-Low-Latency UDP Edition)

  Architecture:
  - UDP Port 23 (ULL-RUDP Real-Time Stream):
      * 8-byte binary header: [Magic 0xA5][Type][Seq u16][Ack u16][PrevLen
 u8][Flags u8]
      * Tier-1 Loss Recovery: Piggybacked N-1 packet payload redundancy (0 ms
 delay)
      * Tier-2 Loss Recovery: Out-of-order 8-slot reorder cache + immediate
 FLAG_NACK
      * Tier-3 Loss Recovery: 12.0-80.0 ms graded Fast-ARQ retransmission timer
      * Tier-4 Loss Recovery: 250 ms sequence gap-skipper & gross-desync
 recovery
      * In-sequence atomic UART configuration & purge (PKT_UART_SET /
 PKT_UART_ACK)
      * 100 ms lightweight UDP keep-alive (PKT_PING / PKT_PONG) & PKT_RST
 recovery
      * Tuned 802.11e AC_BE EDCA (IP_TOS = 0x00, AIFS=2, cwMin=7, cwMax=63) + 6M OFDM ACKs
  - TCP Port 24 (Out-of-Band Admin, Diagnostics & OTA Firmware Channel):
      * QUERY / STATUS / VER / PING / FLUSH / SCAN_WIFI (non-blocking async)
      * SET_PHY / SET_WIFI_MODE / SET_AP_CFG / SET_STA_CFG / SAVE_CONFIG
      * FACTORY_RESET / ERASE_EEPROM / RESTART
      * OTA_START <size> [WIPE] / OTA_ABORT (300 KB wireless firmware update)
  - UDP Port 2424 (Device Discovery):
      * Broadcast responder for DISCOVER_ESP_BRIDGE
 ==============================================================================
*/

// ============================================================================
// 1. CONFIGURATION & EEPROM STRUCT
// ============================================================================
#define EEPROM_SIZE 512
#define CONFIG_MAGIC 0x45535035 // "ESP5"

#define MODE_AP 0
#define MODE_STA 1

#define PHY_11B 1
#define PHY_11G 2
#define PHY_11N 3

#define DATA_PORT 23        // ULL-RUDP Real-Time Serial Data Port (UDP)
#define CONTROL_PORT 24     // Admin / Configuration / OTA Port (TCP)
#define DISCOVERY_PORT 2424 // Broadcast Device Discovery Port (UDP)

#ifndef FIRMWARE_VERSION
#define FIRMWARE_VERSION "7.1.1"
#endif

// Default Serial Configuration on Boot
#define DEFAULT_BAUDRATE 9600
#define DEFAULT_DATABITS 8 // 5, 6, 7, 8
#define DEFAULT_PARITY 'N' // 'N', 'E', 'O'
#define DEFAULT_STOPBITS 1 // 1, 2

// ESP-01S onboard blue LED (GPIO2, active LOW)
#define USE_LED_INDICATOR true
#define LED_PIN 2

// Buffer & Protocol Constants
#define CTRL_LINE_BUF_SIZE 256
#define COALESCE_BURST_BYTES 64
#define MAX_UDP_PAYLOAD 256
#define MAX_REDUNDANT_LEN 128
#define TX_WINDOW_SIZE 16
#define RX_REORDER_SLOTS 8
#define UART_TX_RING_SIZE 2048
#define UART_RX_BUF_SIZE 4096

// ULL-RUDP Timing Constants
#define FAST_ARQ_RTO_US 11000 // 11.0 ms initial blind fast retransmission timeout
#define BLACKOUT_COALESCE_US                                                   \
  30000UL // 30.0 ms max coalescing per slot when >=3 unacked TX slots are in flight
#define ARQ_RTO_MAX_US                                                         \
  80000 // 80.0 ms max backoff (cumulative 224 ms < 250 ms gap timeout)
#define NACK_MIN_INTERVAL_US                                                   \
  1500 // 1.5 ms minimum gap between NACK-triggered resends
#define DELAYED_ACK_MAX_US                                                     \
  1800 // 1.8 ms max wait to piggyback ACK onto returning UART DATA
#define REORDER_GAP_TIMEOUT_MS                                                 \
  350 // 350 ms gap skip threshold (rides through 250-350 ms under-hood fades without SeqSkips)
#define TX_EXPIRE_TIMEOUT_MS                                                   \
  1000 // 1.0 s max unacked lifetime before session reset
#define UDP_SESSION_TIMEOUT_MS 1500 // 1.5 s inactivity marks UDP session idle

// ULL-RUDP Wire Constants
#define ULL_MAGIC 0xA5

#define PKT_SYN 0x01
#define PKT_SYN_ACK 0x02
#define PKT_DATA 0x03
#define PKT_ACK 0x04
#define PKT_PING 0x05
#define PKT_PONG 0x06
#define PKT_UART_SET 0x07
#define PKT_UART_ACK 0x08
#define PKT_RST 0x09

#define UART_CTL_PURGE_RX 0x01

#define FLAG_NONE 0x00
#define FLAG_NACK 0x01
#define FLAG_STRICT_MODE                                                       \
  0x02 // Bit 1: negotiated on PKT_SYN / PKT_SYN_ACK for strict lossless mode
#define FLAG_STRICT_ABORT                                                      \
  0x04 // Bit 2: set on PKT_RST when Strict Mode aborts on unrecoverable loss
#define FLAG_FAST_UART                                                         \
  0x08 // Bit 3: set on PKT_DATA when ESP read UART & queued UDP in <=3.5ms
#define FLAG_DUP_ACK                                                           \
  0x80 // Bit 7: set on PKT_ACK when ACKing an already-received duplicate seq

// Strict Mode abort reason codes (1-byte payload carried on PKT_RST | FLAG_STRICT_ABORT)
#define STRICT_ABORT_RX_GAP 1
#define STRICT_ABORT_GROSS_DESYNC 2
#define STRICT_ABORT_TX_EXPIRE 3
#define STRICT_ABORT_UART_OVERRUN 4

struct __attribute__((packed)) UllHeader {
  uint8_t magic;
  uint8_t pkt_type;
  uint16_t seq;
  uint16_t ack;
  uint8_t prev_len;
  uint8_t flags;
};

struct __attribute__((packed)) UartConfigPayload {
  uint32_t baud;
  uint8_t bits;
  uint8_t parity;
  uint8_t stops;
};

struct BridgeConfig {
  uint32_t magic;         // 0x45535035 validation marker
  uint8_t wifi_mode;      // 0 = SoftAP, 1 = STA
  uint8_t phy_mode;       // 1 = 11B, 2 = 11G, 3 = 11N
  uint8_t tx_power;       // 0 to 82 (82 = 20.5 dBm max)
  uint8_t ap_channel;     // 1 to 13 (default: 11)
  char ap_ssid[33];       // SoftAP SSID
  char ap_password[65];   // SoftAP Password
  char sta_ssid[33];      // Target Station SSID
  char sta_password[65];  // Target Station Password
  uint32_t sta_static_ip; // 0 = DHCP, or static IP
  uint32_t sta_gateway;   // Static Gateway
  uint32_t sta_subnet;    // Static Subnet (default 255.255.255.0)
  uint8_t data_rate; // 0 = AUTO, 1/2/5/11 (11B), 6..54 (11G OFDM), 100..108
                     // (11N MCS0..MCS7S)
};

// TX Window Slot (ESP -> PC reliable UDP delivery)
struct TxSlot {
  bool active;
  bool fastUart;
  uint16_t seq;
  uint16_t len;
  uint16_t prev_len;
  unsigned long sentTimeUs;
  unsigned long firstSentMs;
  uint32_t sentMacOk;
  uint32_t sentMacAckTo;
  uint32_t sentMacErr;
  uint8_t retries;
  uint8_t prev_data[MAX_REDUNDANT_LEN];
  uint8_t data[MAX_UDP_PAYLOAD];
};

// RX Reorder Slot (PC -> ESP out-of-order recovery)
struct RxReorderSlot {
  bool active;
  uint8_t pkt_type;
  uint16_t seq;
  uint16_t len;
  uint8_t data[MAX_UDP_PAYLOAD];
};

// ============================================================================
// 2. GLOBAL STATE
// ============================================================================
BridgeConfig bridgeCfg;
bool isFallbackAP = false;
uint8_t activeWifiMode = MODE_AP;

const IPAddress apIP(192, 168, 4, 1);
// Gateway 0.0.0.0 prevents Windows from routing internet/NCSI traffic to ESP
const IPAddress apGateway(0, 0, 0, 0);
const IPAddress apSubnet(255, 255, 255, 0);

WiFiUDP dataUDP;
WiFiServer controlServer(CONTROL_PORT);
WiFiUDP discoveryUDP;
WiFiClient controlClient;

// Active UDP Peer & Session State
IPAddress udpRemoteIP;
uint16_t udpRemotePort = 0;
bool udpSessionActive = false;
bool strictModeActive = false;
uint8_t lastStrictAbortReason = 0;
unsigned long lastUdpActivityMs = 0;
unsigned long lastFallbackActivityMs = 0;
uint32_t espUartRxOverruns = 0;

uint16_t txNextSeq = 1;
uint16_t rxExpectedSeq = 1;
bool ackPending = false;
unsigned long ackPendingSinceUs = 0;
unsigned long lastDataRxUs = 0;
static unsigned long rxReorderGapStartMs = 0;
static uint16_t rxReorderGapSeq = 0;
static bool uartSetApplied = false;
static bool hasSentRst = false;
static unsigned long lastRstMs = 0;
static bool hasSentBpAck = false;
static unsigned long lastBpAckMs = 0;
static bool hasSentWideNack = false;
static unsigned long lastWideNackMs = 0;

// Coalescing state variables (file scope for purgeUartRxPath access)
static unsigned long rxFirstByteUs = 0;
static unsigned long rxLastNewByteUs = 0;
static int prevAvail = 0;

// Previous transmitted packet cache for N-1 redundancy
uint16_t lastSentDataSeq = 0;
uint8_t lastSentDataLen = 0;
bool lastSentDataValid = false;
uint8_t lastSentDataBuf[MAX_REDUNDANT_LEN];

// Sliding Window & Reorder Buffers
static TxSlot txWindow[TX_WINDOW_SIZE];
static RxReorderSlot rxReorderBuf[RX_REORDER_SLOTS];

// Per-sequence first-arrival timestamp ring (32 slots) for forensic Δt_esp
// calculation on duplicate packets (FLAG_DUP_ACK). Proves whether a PC Fast-ARQ
// retry arrived bunched with the original (< 3 ms = outbound PC TX freeze/CCA)
// or ~12 ms later (original arrived on time, return ESP->PC ACK was delayed).
struct RxSeqTimeSlot {
  uint16_t seq;
  uint32_t rxUs;
  bool valid;
};
static RxSeqTimeSlot rxSeqTimeRing[32];

static inline void recordRxSeqTime(uint16_t seq, uint32_t nowUs) {
  RxSeqTimeSlot &slot = rxSeqTimeRing[seq & 31];
  slot.seq = seq;
  slot.rxUs = nowUs;
  slot.valid = true;
}

static inline bool lookupRxSeqDelta0p1Ms(uint16_t seq, uint32_t nowUs,
                                         uint16_t &outDelta0p1Ms) {
  const RxSeqTimeSlot &slot = rxSeqTimeRing[seq & 31];
  if (!slot.valid || slot.seq != seq) {
    return false;
  }
  uint32_t dtUs = (uint32_t)(nowUs - slot.rxUs);
  uint32_t dt0p1 = dtUs / 100UL;
  outDelta0p1Ms = (dt0p1 > 65535UL) ? 65535U : (uint16_t)dt0p1;
  return true;
}

// Non-blocking UART TX Ring Buffer (absorbs UDP bursts larger than 128B
// hardware FIFO)
static uint8_t uartTxRing[UART_TX_RING_SIZE];
static uint16_t uartTxHead = 0;
static uint16_t uartTxTail = 0;
static uint16_t uartTxCount = 0;

// Packet assembly buffers
static uint8_t udpRxBuf[768];
static uint8_t
    udpTxPacketBuf[sizeof(UllHeader) + MAX_REDUNDANT_LEN + MAX_UDP_PAYLOAD];
static uint8_t uartRxStageBuf[MAX_UDP_PAYLOAD];

// Current Serial Port Settings
uint32_t currentBaudRate = DEFAULT_BAUDRATE;
uint8_t currentDataBits = DEFAULT_DATABITS;
char currentParity = DEFAULT_PARITY;
uint8_t currentStopBits = DEFAULT_STOPBITS;

static SerialConfig currentSerialConfig = SERIAL_8N1;
static bool serialInitialized = false;

// Deferred non-blocking UART baud/framing switch state (used when dynamic TSR
// drain time exceeds 5 ms, i.e. < 2400 baud such as 1200 / 360 KWP2000 / 100,
// so loop() never blocks AND the final TX byte is never truncated mid-frame).
static bool baudSwitchPending = false;
static bool baudSwitchWaitingFifo = false;
static uint32_t baudSwitchTargetBaud = DEFAULT_BAUDRATE;
static uint8_t baudSwitchTargetBits = DEFAULT_DATABITS;
static char baudSwitchTargetParity = DEFAULT_PARITY;
static uint8_t baudSwitchTargetStops = DEFAULT_STOPBITS;
static uint32_t baudSwitchStartUs = 0;
static uint32_t baudSwitchDelayUs = 0;
static bool baudSwitchPurgeRxAfter = false;
static uint16_t baudSwitchSeq = 0;

// Idle-aware TX Shift Register (TSR) activity tracker: lets baud/framing
// switches complete in 0 us when TX is already idle, or wait only the exact
// remaining microseconds of the active outgoing frame (10 bits for 8N1,
// 11 bits for 8E1/8O1, 12 bits for 8E2/8O2).
static bool uartTxTsrActive = false;
static bool uartTxFifoWasNonEmpty = false;
static uint32_t uartTxFifoEmptyUs = 0;
static uint32_t uartTxTsrDurationUs = 0;

// Control line buffer & async Wi-Fi scan state
char ctrlBuffer[CTRL_LINE_BUF_SIZE];
size_t ctrlBufIndex = 0;
bool ctrlLineOverflow = false;
bool ctrlScanPending = false;
WiFiMode_t ctrlScanPrevMode = WIFI_AP;
unsigned long ctrlScanStartMs = 0;
bool fallbackScanActive = false;
unsigned long fallbackScanStartMs = 0;

// LED Blink state
unsigned long lastLedBlink = 0;
uint16_t ledPeriod = 500;
uint8_t ledStep = 0;
bool ledState = false;

// Scheduled restart flag
bool restartScheduled = false;
unsigned long restartTimer = 0;
unsigned long restartDelayMs = 100;

// OTA Update State
bool isOtaMode = false;
bool otaWipeEeprom = false;
uint32_t otaTotalBytes = 0;
uint32_t otaWrittenBytes = 0;
unsigned long otaLastDataTime = 0;
bool controlClientWasConnected = false;

void abortOtaIfActive() {
  if (isOtaMode) {
    Update.end(false);
    isOtaMode = false;
    otaWipeEeprom = false;
    otaTotalBytes = 0;
    otaWrittenBytes = 0;
  }
}

// Power-Rail (VDD3P3) & Real-Time Loop Health Telemetry
// Default OFF for zero SAR-ADC RF jitter during operation; boot-time
// sampleVccRail(true) in setup() still runs unconditionally to calibrate
// system_phy_set_tpw_via_vdd33() on every startup/restart.
bool vccMonitorEnabled = false;
uint16_t vccBootMv = 0;
uint16_t vccNowMv = 0;
uint16_t vccMinMv = 0xFFFF;
uint16_t vccMaxMv = 0;
uint16_t lastTpwCalMv = 0;
unsigned long lastVccSampleMs = 0;
unsigned long loopMaxUs = 0;
unsigned long espArqRetries = 0;

// Free-heap & fragmentation health tracking (zero-jitter O(1) RAM reads)
uint32_t heapMinBytes = 0xFFFFFFFFUL;
unsigned long lastHeapSampleMs = 0;

static inline uint16_t clampU16(uint32_t v) {
  return (v > 65535UL) ? 65535U : (uint16_t)v;
}

static inline uint32_t sampleEspFreeHeap() {
  uint32_t freeNow = ESP.getFreeHeap();
  if (freeNow < heapMinBytes) {
    heapMinBytes = freeNow;
  }
  return freeNow;
}

void sampleVccRail(bool isBoot = false) {
#ifdef DISABLE_ADC_VCC
  (void)isBoot;
  return;
#else
  // ESP.getVcc() returns 1/1024 V units; convert to exact millivolts (rounded).
  uint16_t raw = ESP.getVcc();
  uint16_t mv = (uint16_t)(((uint32_t)raw * 1000UL + 512UL) >> 10);
  // Reject bogus/loaded-A0 readings outside real ESP8266 supply limits
  // (2.70 V .. 3.65 V) so they can never corrupt PA TX-power calibration.
  if (mv < 2700 || mv > 3650)
    return;
  uint16_t diffMv =
      (mv >= lastTpwCalMv) ? (mv - lastTpwCalMv) : (lastTpwCalMv - mv);
  if (isBoot || lastTpwCalMv == 0 || diffMv >= 25) {
    // Dynamically compensate RF PA TX power table for actual VDD3P3 (1/1024 V
    // units) only on boot or >= 25 mV supply shift, then re-apply configured
    // max TX power cap.
    system_phy_set_tpw_via_vdd33(raw);
    uint8_t tpw = (bridgeCfg.tx_power > 82) ? 82 : bridgeCfg.tx_power;
    system_phy_set_max_tpw(tpw);
    lastTpwCalMv = mv;
  }
  vccNowMv = mv;
  if (isBoot || vccBootMv == 0) {
    vccBootMv = mv;
  }
  if (mv < vccMinMv)
    vccMinMv = mv;
  if (mv > vccMaxMv)
    vccMaxMv = mv;
#endif
}

// Signed 16-bit sequence comparison helper
static inline int16_t seqDiff(uint16_t a, uint16_t b) {
  return (int16_t)(a - b);
}

static inline uint16_t currentAckSeq() { return (uint16_t)(rxExpectedSeq - 1); }

static inline uint16_t uartTxSpace() {
  // writeToUartOrdered() only cuts through to Serial.write() when uartTxCount == 0
  // (to preserve strict byte order). When uartTxCount > 0, only remaining ring capacity
  // is usable without dropping bytes.
  if (uartTxCount == 0) {
    return (uint16_t)(UART_TX_RING_SIZE + Serial.availableForWrite());
  }
  return (uint16_t)(UART_TX_RING_SIZE - uartTxCount);
}

static const char *phyModeToStr(uint8_t phy) {
  switch (phy) {
  case PHY_11B:
    return "11B";
  case PHY_11G:
    return "11G";
  case PHY_11N:
    return "11N";
  default:
    return "11G";
  }
}

const char *getActualPhyModeStr() {
  phy_mode_t mode = wifi_get_phy_mode();
  switch (mode) {
  case PHY_MODE_11B:
    return "11B";
  case PHY_MODE_11G:
    return "11G";
  case PHY_MODE_11N:
    return "11N";
  default:
    return "11G";
  }
}

bool isValidDataRateCode(uint8_t r) {
  switch (r) {
  case 0:
  case 1:
  case 2:
  case 5:
  case 11:
  case 6:
  case 9:
  case 12:
  case 18:
  case 24:
  case 36:
  case 48:
  case 54:
  case 100:
  case 101:
  case 102:
  case 103:
  case 104:
  case 105:
  case 106:
  case 107:
  case 108:
    return true;
  default:
    return false;
  }
}

const char *getDataRateStr() {
  switch (bridgeCfg.data_rate) {
  case 0:
    return "AUTO";
  case 1:
    return "1M";
  case 2:
    return "2M";
  case 5:
    return "5.5M";
  case 11:
    return "11M";
  case 6:
    return "6M";
  case 9:
    return "9M";
  case 12:
    return "12M";
  case 18:
    return "18M";
  case 24:
    return "24M";
  case 36:
    return "36M";
  case 48:
    return "48M";
  case 54:
    return "54M";
  case 100:
    return "MCS0";
  case 101:
    return "MCS1";
  case 102:
    return "MCS2";
  case 103:
    return "MCS3";
  case 104:
    return "MCS4";
  case 105:
    return "MCS5";
  case 106:
    return "MCS6";
  case 107:
    return "MCS7";
  case 108:
    return "MCS7S";
  default:
    return "AUTO";
  }
}

bool parseDataRateStr(const char *s, uint8_t &outCode) {
  if (!s || s[0] == '\0')
    return false;
  if (strcasecmp(s, "AUTO") == 0 || strcmp(s, "0") == 0) {
    outCode = 0;
    return true;
  }
  if (strcasecmp(s, "1M") == 0 || strcmp(s, "1") == 0) {
    outCode = 1;
    return true;
  }
  if (strcasecmp(s, "2M") == 0 || strcmp(s, "2") == 0) {
    outCode = 2;
    return true;
  }
  if (strcasecmp(s, "5.5M") == 0 || strcasecmp(s, "5M") == 0 ||
      strcmp(s, "5") == 0) {
    outCode = 5;
    return true;
  }
  if (strcasecmp(s, "11M") == 0 || strcmp(s, "11") == 0) {
    outCode = 11;
    return true;
  }
  if (strcasecmp(s, "6M") == 0 || strcmp(s, "6") == 0) {
    outCode = 6;
    return true;
  }
  if (strcasecmp(s, "9M") == 0 || strcmp(s, "9") == 0) {
    outCode = 9;
    return true;
  }
  if (strcasecmp(s, "12M") == 0 || strcmp(s, "12") == 0) {
    outCode = 12;
    return true;
  }
  if (strcasecmp(s, "18M") == 0 || strcmp(s, "18") == 0) {
    outCode = 18;
    return true;
  }
  if (strcasecmp(s, "24M") == 0 || strcmp(s, "24") == 0) {
    outCode = 24;
    return true;
  }
  if (strcasecmp(s, "36M") == 0 || strcmp(s, "36") == 0) {
    outCode = 36;
    return true;
  }
  if (strcasecmp(s, "48M") == 0 || strcmp(s, "48") == 0) {
    outCode = 48;
    return true;
  }
  if (strcasecmp(s, "54M") == 0 || strcmp(s, "54") == 0) {
    outCode = 54;
    return true;
  }
  if (strcasecmp(s, "MCS0") == 0 || strcmp(s, "100") == 0) {
    outCode = 100;
    return true;
  }
  if (strcasecmp(s, "MCS1") == 0 || strcmp(s, "101") == 0) {
    outCode = 101;
    return true;
  }
  if (strcasecmp(s, "MCS2") == 0 || strcmp(s, "102") == 0) {
    outCode = 102;
    return true;
  }
  if (strcasecmp(s, "MCS3") == 0 || strcmp(s, "103") == 0) {
    outCode = 103;
    return true;
  }
  if (strcasecmp(s, "MCS4") == 0 || strcmp(s, "104") == 0) {
    outCode = 104;
    return true;
  }
  if (strcasecmp(s, "MCS5") == 0 || strcmp(s, "105") == 0) {
    outCode = 105;
    return true;
  }
  if (strcasecmp(s, "MCS6") == 0 || strcmp(s, "106") == 0) {
    outCode = 106;
    return true;
  }
  if (strcasecmp(s, "MCS7") == 0 || strcmp(s, "107") == 0) {
    outCode = 107;
    return true;
  }
  if (strcasecmp(s, "MCS7S") == 0 || strcasecmp(s, "MCS7_SGI") == 0 ||
      strcmp(s, "108") == 0) {
    outCode = 108;
    return true;
  }
  return false;
}

// ============================================================================
// 3. EEPROM CONFIGURATION HELPERS
// ============================================================================
void setDefaultConfig() {
  bridgeCfg.magic = CONFIG_MAGIC;
  bridgeCfg.wifi_mode = MODE_AP;
  bridgeCfg.phy_mode =
      PHY_11G;             // ESP8266 SoftAP supports 11B/11G (11G Recommended)
  bridgeCfg.tx_power = 82; // 20.5 dBm
  bridgeCfg.ap_channel = 11;
  strncpy(bridgeCfg.ap_ssid, "ESP-01S_Bridge", sizeof(bridgeCfg.ap_ssid) - 1);
  bridgeCfg.ap_ssid[sizeof(bridgeCfg.ap_ssid) - 1] = '\0';
  strncpy(bridgeCfg.ap_password, "12345678", sizeof(bridgeCfg.ap_password) - 1);
  bridgeCfg.ap_password[sizeof(bridgeCfg.ap_password) - 1] = '\0';
  bridgeCfg.sta_ssid[0] = '\0';
  bridgeCfg.sta_password[0] = '\0';
  bridgeCfg.sta_static_ip = 0;
  bridgeCfg.sta_gateway = 0;
  bridgeCfg.sta_subnet = 0;
  bridgeCfg.data_rate =
      12; // 12 Mbps Fixed (QPSK 1/2 - Recommended low-jitter OFDM)
}

void saveConfig() {
  bridgeCfg.magic = CONFIG_MAGIC;
  EEPROM.put(0, bridgeCfg);
  EEPROM.commit();
}

void eraseEEPROM() {
  EEPROM.begin(EEPROM_SIZE);
  for (int i = 0; i < EEPROM_SIZE; i++) {
    EEPROM.write(i, 0xFF);
  }
  EEPROM.commit();
  memset(&bridgeCfg, 0, sizeof(bridgeCfg));
}

void loadConfig() {
  EEPROM.begin(EEPROM_SIZE);
  EEPROM.get(0, bridgeCfg);

  bool corrupt = false;
  if (bridgeCfg.magic != CONFIG_MAGIC)
    corrupt = true;
  if (bridgeCfg.wifi_mode != MODE_AP && bridgeCfg.wifi_mode != MODE_STA)
    corrupt = true;
  if (bridgeCfg.phy_mode < PHY_11B || bridgeCfg.phy_mode > PHY_11N)
    corrupt = true;
  if (bridgeCfg.tx_power > 82)
    corrupt = true;
  if (bridgeCfg.ap_channel < 1 || bridgeCfg.ap_channel > 13)
    corrupt = true;
  if (bridgeCfg.ap_ssid[0] == '\0')
    corrupt = true;

  if (corrupt) {
    setDefaultConfig();
    saveConfig();
  } else if (!isValidDataRateCode(bridgeCfg.data_rate)) {
    bridgeCfg.data_rate = 12;
  }

  bridgeCfg.ap_ssid[sizeof(bridgeCfg.ap_ssid) - 1] = '\0';
  bridgeCfg.ap_password[sizeof(bridgeCfg.ap_password) - 1] = '\0';
  bridgeCfg.sta_ssid[sizeof(bridgeCfg.sta_ssid) - 1] = '\0';
  bridgeCfg.sta_password[sizeof(bridgeCfg.sta_password) - 1] = '\0';
}

IPAddress getCurrentIP() {
  if (WiFi.getMode() == WIFI_STA && !isFallbackAP &&
      WiFi.status() == WL_CONNECTED) {
    return WiFi.localIP();
  }
  return apIP;
}

// ============================================================================
// 4. HARDWARE SERIAL CONFIGURATION & NON-BLOCKING RING BUFFER
// ============================================================================
SerialConfig computeSerialConfig(uint8_t dataBits, char parity,
                                 uint8_t stopBits) {
  char p = toupper(parity);
  if (stopBits == 2) {
    if (p == 'O') {
      switch (dataBits) {
      case 5:
        return SERIAL_5O2;
      case 6:
        return SERIAL_6O2;
      case 7:
        return SERIAL_7O2;
      default:
        return SERIAL_8O2;
      }
    } else if (p == 'E') {
      switch (dataBits) {
      case 5:
        return SERIAL_5E2;
      case 6:
        return SERIAL_6E2;
      case 7:
        return SERIAL_7E2;
      default:
        return SERIAL_8E2;
      }
    } else {
      switch (dataBits) {
      case 5:
        return SERIAL_5N2;
      case 6:
        return SERIAL_6N2;
      case 7:
        return SERIAL_7N2;
      default:
        return SERIAL_8N2;
      }
    }
  } else {
    if (p == 'O') {
      switch (dataBits) {
      case 5:
        return SERIAL_5O1;
      case 6:
        return SERIAL_6O1;
      case 7:
        return SERIAL_7O1;
      default:
        return SERIAL_8O1;
      }
    } else if (p == 'E') {
      switch (dataBits) {
      case 5:
        return SERIAL_5E1;
      case 6:
        return SERIAL_6E1;
      case 7:
        return SERIAL_7E1;
      default:
        return SERIAL_8E1;
      }
    } else {
      switch (dataBits) {
      case 5:
        return SERIAL_5N1;
      case 6:
        return SERIAL_6N1;
      case 7:
        return SERIAL_7N1;
      default:
        return SERIAL_8N1;
      }
    }
  }
  return SERIAL_8N1;
}

inline void disableRxPullup() { GPF(3) &= ~(1 << GPFPU); }

void purgeUartRxPath();

static inline uint8_t hardwareTxFifoCount() {
#if defined(ESP8266)
  return (uint8_t)((USS(0) >> USTXC) & 0xFF);
#else
  return (uint8_t)std::min<size_t>(Serial.tx_fifo.size(), 255);
#endif
}

static inline bool isHardwareTxFifoEmpty() { return hardwareTxFifoCount() == 0; }

static inline uint8_t computeUartFrameBits(uint8_t dataBits, char parity,
                                           uint8_t stopBits) {
  uint8_t bits =
      (uint8_t)(1 + dataBits + ((toupper(parity) != 'N') ? 1 : 0) + stopBits);
  return (bits >= 7 && bits <= 12) ? bits : 10;
}

static inline uint32_t computeTsrDrainDelayUs(uint32_t baud,
                                              uint8_t dataBits = 8,
                                              char parity = 'N',
                                              uint8_t stopBits = 1) {
  uint32_t b = baud ? baud : 9600UL;
  uint8_t frameBits = computeUartFrameBits(dataBits, parity, stopBits);
  // Exact outgoing frame bit-times (e.g. 10 bits for 8N1, 11 for 8E1/8O1,
  // 12 for 8E2/8O2) + 50 us safety margin
  return (uint32_t)(((uint64_t)frameBits * 1000000ULL) / b) + 50UL;
}

static inline void markUartTxStarted() {
  uartTxTsrActive = true;
  uartTxTsrDurationUs = computeTsrDrainDelayUs(
      currentBaudRate, currentDataBits, currentParity, currentStopBits);
  uartTxFifoWasNonEmpty = !isHardwareTxFifoEmpty();
  uartTxFifoEmptyUs = micros();
}

static inline void updateUartTxTsrState() {
  if (!uartTxTsrActive)
    return;
  if (uartTxCount > 0 || !isHardwareTxFifoEmpty()) {
    uartTxFifoWasNonEmpty = true;
    return;
  }
  uint32_t nowUs = micros();
  if (uartTxFifoWasNonEmpty) {
    // First instant we observe HW TX FIFO empty after being non-empty:
    // conservatively anchor the TSR shift-out timer NOW so even loop() jitter
    // can never truncate the final byte.
    uartTxFifoWasNonEmpty = false;
    uartTxFifoEmptyUs = nowUs;
    return;
  }
  if ((uint32_t)(nowUs - uartTxFifoEmptyUs) >= uartTxTsrDurationUs) {
    uartTxTsrActive = false;
  }
}

void drainUartTxRingBlocking() {
  unsigned long startMs = millis();
  while (uartTxCount > 0 && (millis() - startMs < 250)) {
    int maxTx = Serial.availableForWrite();
    bool wrote = false;
    while (maxTx > 0 && uartTxCount > 0) {
      Serial.write(uartTxRing[uartTxTail]);
      uartTxTail = (uartTxTail + 1) % UART_TX_RING_SIZE;
      uartTxCount--;
      maxTx--;
      wrote = true;
    }
    if (wrote) {
      markUartTxStarted();
    }
    if (uartTxCount > 0) {
      yield();
    }
  }
}

void serviceUartTxRing() {
  if (uartTxCount == 0)
    return;
  int maxTx = Serial.availableForWrite();
  bool wrote = false;
  while (maxTx > 0 && uartTxCount > 0) {
    Serial.write(uartTxRing[uartTxTail]);
    uartTxTail = (uartTxTail + 1) % UART_TX_RING_SIZE;
    uartTxCount--;
    maxTx--;
    wrote = true;
  }
  if (wrote) {
    markUartTxStarted();
  }
}

void writeToUartOrdered(const uint8_t *data, size_t len) {
  if (len == 0)
    return;

  // Fast cut-through path: if software ring is empty, push directly to UART0
  // FIFO
  size_t written = 0;
  if (uartTxCount == 0) {
    int avail = Serial.availableForWrite();
    if (avail > 0) {
      size_t direct = (len < (size_t)avail) ? len : (size_t)avail;
      Serial.write(data, direct);
      markUartTxStarted();
      written = direct;
    }
  }

  // Queue any remaining bytes into the non-blocking software ring buffer
  while (written < len && uartTxCount < UART_TX_RING_SIZE) {
    uartTxRing[uartTxHead] = data[written++];
    uartTxHead = (uartTxHead + 1) % UART_TX_RING_SIZE;
    uartTxCount++;
  }
}

void finishPendingBaudSwitchNow() {
  SerialConfig cfg = computeSerialConfig(
      baudSwitchTargetBits, baudSwitchTargetParity, baudSwitchTargetStops);
  currentBaudRate = baudSwitchTargetBaud;
  currentDataBits = baudSwitchTargetBits;
  currentParity = baudSwitchTargetParity;
  currentStopBits = baudSwitchTargetStops;
  Serial.updateBaudRate(currentBaudRate);
  if (cfg != currentSerialConfig) {
    USC0(0) = (USC0(0) & ~0x3F) | (cfg & 0x3F);
    currentSerialConfig = cfg;
  }
  disableRxPullup();
  bool doPurge = baudSwitchPurgeRxAfter;
  uint16_t completedSeq = baudSwitchSeq;
  baudSwitchPending = false;
  baudSwitchWaitingFifo = false;
  baudSwitchPurgeRxAfter = false;
  uartTxTsrActive = false;
  uartTxFifoWasNonEmpty = false;
  if (doPurge) {
    purgeUartRxPath();
  }
  if (udpSessionActive) {
    if (rxExpectedSeq == completedSeq) {
      rxExpectedSeq++;
    }
    uartSetApplied = true;
  }
}

void servicePendingBaudSwitch() {
  if (!baudSwitchPending)
    return;
  if (uartTxCount > 0) {
    serviceUartTxRing();
    return;
  }
  if (baudSwitchWaitingFifo) {
    if (!isHardwareTxFifoEmpty()) {
      return;
    }
    baudSwitchWaitingFifo = false;
    baudSwitchStartUs = micros();
  }
  // Wraparound-safe 32-bit micros() elapsed check for full unclamped TSR drain
  if ((uint32_t)(micros() - baudSwitchStartUs) < baudSwitchDelayUs) {
    return;
  }
  finishPendingBaudSwitchNow();
}

void applySerialConfig(uint32_t drainBaud = 0, uint8_t drainBits = 0,
                       char drainParity = 0, uint8_t drainStops = 0) {
  SerialConfig cfg =
      computeSerialConfig(currentDataBits, currentParity, currentStopBits);
  if (!serialInitialized) {
    Serial.flush();
    Serial.begin(currentBaudRate, cfg);
    currentSerialConfig = cfg;
    serialInitialized = true;
    uartTxTsrActive = false;
    uartTxFifoWasNonEmpty = false;
    uartTxFifoEmptyUs = 0;
    uartTxTsrDurationUs = 0;
    disableRxPullup();
    return;
  }

  // Drain any queued software ring bytes and in-flight hardware FIFO bits
  // at the previous baud/framing before switching the hardware registers.
  // NOTE: Do NOT call Arduino's Serial.flush() on ESP8266 here — HardwareSerial::flush()
  // unconditionally executes delayMicroseconds(bit_length * 1e6 / baud + 1) even when
  // TX is completely idle, blocking loop() for 50-100 ms at 100-200 baud and doubling
  // the TSR wait on synchronous switches!
  updateUartTxTsrState();
  bool hadFifoData = (uartTxCount > 0) || !isHardwareTxFifoEmpty();

  if (hadFifoData) {
    if (uartTxCount > 0) {
      drainUartTxRingBlocking();
    }
#if defined(ESP8266)
    unsigned long fifoWaitStartMs = millis();
    while (!isHardwareTxFifoEmpty() && (millis() - fifoWaitStartMs < 250)) {
      yield();
    }
#else
    Serial.flush();
#endif
  }

  // Wait only the exact remaining Transmitter Shift Register (TSR) shift-out
  // time at the previous baud/framing (0 us when TX is already idle; exact
  // active frame bits + 50 us when a byte was shifting out).
  uint32_t activeDrainBaud = drainBaud ? drainBaud : currentBaudRate;
  uint8_t activeDrainBits = drainBits ? drainBits : currentDataBits;
  char activeDrainParity = drainParity ? drainParity : currentParity;
  uint8_t activeDrainStops = drainStops ? drainStops : currentStopBits;

  unsigned long tsrDrainDelayUs = 0;
  if (hadFifoData) {
    tsrDrainDelayUs = computeTsrDrainDelayUs(
        activeDrainBaud, activeDrainBits, activeDrainParity, activeDrainStops);
  } else if (uartTxTsrActive) {
    uint32_t fullTsrUs =
        uartTxTsrDurationUs
            ? uartTxTsrDurationUs
            : computeTsrDrainDelayUs(activeDrainBaud, activeDrainBits,
                                     activeDrainParity, activeDrainStops);
    uint32_t elapsedUs = (uint32_t)(micros() - uartTxFifoEmptyUs);
    tsrDrainDelayUs = (elapsedUs < fullTsrUs) ? (fullTsrUs - elapsedUs) : 0UL;
  }
  if (tsrDrainDelayUs > 5000UL) {
    tsrDrainDelayUs = 5000UL;
  }
  if (tsrDrainDelayUs > 0) {
    delayMicroseconds(tsrDrainDelayUs);
  }
  uartTxTsrActive = false;
  uartTxFifoWasNonEmpty = false;

  Serial.updateBaudRate(currentBaudRate);
  if (cfg != currentSerialConfig) {
    USC0(0) = (USC0(0) & ~0x3F) | (cfg & 0x3F);
    currentSerialConfig = cfg;
  }
  disableRxPullup();

  // NOTE: Received ECU bytes in the hardware/software RX buffer are strictly
  // preserved! Preserving ECU response bytes across rapid multi-baud handshakes
  // is essential.
}

bool validateAndApplyUartParams(uint32_t newBaud, uint8_t newBits,
                                char newParity, uint8_t newStops,
                                bool allowDeferred = false,
                                bool purgeRxAfter = false) {
  char p = toupper(newParity);
  bool validBaud = (newBaud >= 100 && newBaud <= 2000000);
  bool validBits = (newBits >= 5 && newBits <= 8);
  bool validParity = (p == 'N' || p == 'E' || p == 'O');
  bool validStops = (newStops == 1 || newStops == 2);
  if (!validBaud || !validBits || !validParity || !validStops) {
    return false;
  }

  uint32_t oldBaud = currentBaudRate;
  uint8_t oldBits = currentDataBits;
  char oldParity = currentParity;
  uint8_t oldStops = currentStopBits;
  bool changed = (newBaud != currentBaudRate) || (newBits != currentDataBits) ||
                 (p != currentParity) || (newStops != currentStopBits);

  if (changed && allowDeferred && serialInitialized) {
    updateUartTxTsrState();
    uint8_t hwFifoBytes = hardwareTxFifoCount();
    bool fifoBusy = (uartTxCount > 0) || (hwFifoBytes > 0);
    uint32_t fullTsrUs =
        computeTsrDrainDelayUs(oldBaud, oldBits, oldParity, oldStops);
    uint32_t remDrainUs = 0;
    if (fifoBusy) {
      // Account for all queued bytes (SW ring + HW TX FIFO + final TSR byte)
      // so multi-byte drains at 2400..115200 baud never block loop() > 5 ms.
      uint64_t frameBits = computeUartFrameBits(oldBits, oldParity, oldStops);
      uint64_t totalBytes = (uint64_t)uartTxCount + (uint64_t)hwFifoBytes + 1ULL;
      uint64_t estUs =
          (totalBytes * frameBits * 1000000ULL) / (oldBaud ? oldBaud : 9600UL) +
          50ULL;
      remDrainUs = (estUs > 0xFFFFFFFFULL) ? 0xFFFFFFFFUL : (uint32_t)estUs;
    } else if (uartTxTsrActive) {
      uint32_t durUs = uartTxTsrDurationUs ? uartTxTsrDurationUs : fullTsrUs;
      uint32_t elapsedUs = (uint32_t)(micros() - uartTxFifoEmptyUs);
      remDrainUs = (elapsedUs < durUs) ? (durUs - elapsedUs) : 0UL;
    }

    if (remDrainUs > 5000UL) {
      // Non-blocking dynamic FIFO + TSR drain whenever total remaining wait
      // exceeds 5 ms: never blocks loop() and never truncates the final byte.
      baudSwitchTargetBaud = newBaud;
      baudSwitchTargetBits = newBits;
      baudSwitchTargetParity = p;
      baudSwitchTargetStops = newStops;
      baudSwitchDelayUs =
          fifoBusy ? fullTsrUs
                   : (uartTxTsrDurationUs ? uartTxTsrDurationUs : fullTsrUs);
      baudSwitchPurgeRxAfter = purgeRxAfter;
      baudSwitchWaitingFifo = fifoBusy;
      baudSwitchStartUs = fifoBusy ? micros() : uartTxFifoEmptyUs;
      baudSwitchPending = true;
      return true;
    }
  }

  currentBaudRate = newBaud;
  currentDataBits = newBits;
  currentParity = p;
  currentStopBits = newStops;

  if (changed) {
    applySerialConfig(oldBaud, oldBits, oldParity, oldStops);
  }
  return true;
}

const char *extractToken(const char *str, char *dest, size_t destSize) {
  while (*str == ' ' || *str == '\t')
    str++;
  if (*str == '\0') {
    dest[0] = '\0';
    return str;
  }
  size_t idx = 0;
  if (*str == '"') {
    str++;
    while (*str != '\0' && *str != '"' && idx < destSize - 1) {
      dest[idx++] = *str++;
    }
    // Drain any truncated remainder past destSize-1 so subsequent tokens are never corrupted
    while (*str != '\0' && *str != '"')
      str++;
    if (*str == '"')
      str++;
  } else {
    while (*str != '\0' && *str != ' ' && *str != '\t' && *str != '\r' &&
           *str != '\n' && idx < destSize - 1) {
      dest[idx++] = *str++;
    }
    while (*str != '\0' && *str != ' ' && *str != '\t' && *str != '\r' &&
           *str != '\n')
      str++;
  }
  dest[idx] = '\0';
  return str;
}

// ============================================================================
// 5. WI-FI & PHY CONFIGURATION
// ============================================================================
// Default UDP IP_TOS = 0x00 (802.11e AC_BE) paired with tuned EDCA parameters
// (AIFS=1, cwMin=2^2-1=3, cwMax=2^6-1=63), 11 hardware MAC retries (spanning
// ~4ms across neighbor TXOP bursts without head-of-line stalls), and 6 Mbps BPSK
// hardware ACKs (11G/11N). Interleaved ABBA silicon benchmarks on both clean Ch 6
// and heavily congested Ch 11 proved AIFS=1/cwMin=3/cwMax=63 cuts 9600-baud Ch 11
// P99 by 36%, >=40ms spikes by 61%, and ESP-ARQ/ackTO by ~50%, while also improving
// clean Ch 6 P99 by 23% and cutting ESP-ARQ by 68%.
static uint8_t activeUdpTos = 0x00;
static bool activeForceAck6M = true;
static uint8_t activeMacRetryLimit = 15; // Exact 4-bit rcReachRetryLimit() ceiling (0..15)
static uint8_t activeAcAifs = 1;
static uint8_t activeAcCwMin = 2;       // cwMin = 2^2 - 1 = 3 slots
static uint8_t activeAcCwMax = 6;       // cwMax = 2^6 - 1 = 63 slots
static uint8_t activeCoalesceMode = 1;  // 1 = baud-aware 1-frame coalescer + smart ACK + MAC-aware ARQ
static uint16_t activeBeaconIntMs = 100; // Standard 100 TU beacon prevents client beacon-loss resets under congestion

void applyUdpVoiceQoS() {
  for (struct udp_pcb *pcb = udp_pcbs; pcb != nullptr; pcb = pcb->next) {
    if (pcb->local_port == DATA_PORT || pcb->local_port == DISCOVERY_PORT) {
      pcb->tos = activeUdpTos;
    }
  }
}

bool isRateCompatibleWithPhy(uint8_t effectivePhy, uint8_t r) {
  if (r == 0)
    return true; // AUTO is valid in all PHY modes
  if (effectivePhy == PHY_11B) {
    return (r == 1 || r == 2 || r == 5 || r == 11);
  }
  if (effectivePhy == PHY_11N) {
    return (r >= 100 && r <= 108);
  }
  return (r == 6 || r == 9 || r == 12 || r == 18 || r == 24 || r == 36 ||
          r == 48 || r == 54);
}

static inline bool isRunningSoftApLive() {
  return isFallbackAP || ((WiFi.getMode() & WIFI_AP) != 0);
}

uint8_t getEffectivePhyMode() {
  uint8_t effectivePhy = bridgeCfg.phy_mode;
  // ESP8266 SoftAP radio hardware only supports 802.11b and 802.11g (11n is STA-only).
  // Always clamp based on the currently running radio mode (not future saved wifi_mode),
  // so staging STA 11N/MCS while still connected over SoftAP/Fallback-AP never drops the link.
  if (isRunningSoftApLive() && effectivePhy == PHY_11N) {
    effectivePhy = PHY_11G;
  }
  return effectivePhy;
}

uint8_t getActiveLivePhyMode() {
  switch (wifi_get_phy_mode()) {
  case PHY_MODE_11B:
    return PHY_11B;
  case PHY_MODE_11G:
    return PHY_11G;
  case PHY_MODE_11N:
    return isRunningSoftApLive() ? PHY_11G : PHY_11N;
  default:
    return getEffectivePhyMode();
  }
}

void applyEspMacTuning() {
  uint8_t livePhy = getActiveLivePhyMode();
  lmacSetAcParam(2, activeAcAifs, activeAcCwMin, activeAcCwMax, 0);
  if (activeMacRetryLimit >= 5 && activeMacRetryLimit <= 20) {
    lmacSetRetryLimit(activeMacRetryLimit);
  }
  // 6 Mbps OFDM ACK is valid in 11G/11N; disable in pure 11B for strict 802.11b compatibility
  wDevForceAck6M(activeForceAck6M && (livePhy != PHY_11B));
}

// Apply fixed modulation rate & RF TX power instantaneously in RAM without
// resetting the Wi-Fi MAC, dropping association, or touching flash/EEPROM.
// Verified in NONOSDK22x rcGetRate(): wifi_set_user_fixed_rate() is read per
// TX packet (11B: 0x00..0x03, 11G: 0x08..0x0F, 11N: 0x10..0x17 & 0x1F SGI).
void applyRateAndPowerLive() {
  uint8_t livePhy = getActiveLivePhyMode();

  // Reset any previous fixed rate or rate limits first
  wifi_set_user_fixed_rate(FIXED_RATE_MASK_NONE, PHY_RATE_12);
  wifi_set_user_limit_rate_mask(LIMIT_RATE_MASK_NONE);

  uint8_t r = bridgeCfg.data_rate;
  // Never program wrong-PHY RC_LIMIT_* / fixed-rate registers onto the live radio
  // (e.g. `SET_LIVE_RF KEEP <pwr>` after a deferred `SET_PHY` staged a different PHY).
  if (r != 0 && !isRateCompatibleWithPhy(livePhy, r)) {
    r = 0;
  }
  if (r != 0) {
    if (livePhy == PHY_11B) {
      uint8_t fixedRate = 0x03; // 11 Mbps CCK (hardware index 0x00..0x03)
      uint8_t supRate = RATE_11B11M;
      uint8_t limitId = RATE_11B_B11M;
      switch (r) {
      case 1:
        fixedRate = 0x00;
        supRate = RATE_11B1M;
        limitId = RATE_11B_B1M;
        break;
      case 2:
        fixedRate = 0x01;
        supRate = RATE_11B2M;
        limitId = RATE_11B_B2M;
        break;
      case 5:
        fixedRate = 0x02;
        supRate = RATE_11B5M;
        limitId = RATE_11B_B5M;
        break;
      case 11:
      default:
        fixedRate = 0x03;
        supRate = RATE_11B11M;
        limitId = RATE_11B_B11M;
        break;
      }
      wifi_set_user_fixed_rate(FIXED_RATE_MASK_ALL, fixedRate);
      wifi_set_user_sup_rate(supRate, supRate);
      wifi_set_user_rate_limit(RC_LIMIT_11B, 0x00, limitId, limitId);
      wifi_set_user_rate_limit(RC_LIMIT_11B, 0x01, limitId, limitId);
      wifi_set_user_limit_rate_mask(LIMIT_RATE_MASK_ALL);
    } else if (livePhy == PHY_11N && r >= 100 && r <= 108) {
      uint8_t fixedRate = 0x11; // MCS1 HT20 (0x10..0x17 Long-GI, 0x1F MCS7 SGI)
      uint8_t limitId = RATE_11N_MCS1;
      switch (r) {
      case 100:
        fixedRate = 0x10;
        limitId = RATE_11N_MCS0;
        break;
      case 101:
        fixedRate = 0x11;
        limitId = RATE_11N_MCS1;
        break;
      case 102:
        fixedRate = 0x12;
        limitId = RATE_11N_MCS2;
        break;
      case 103:
        fixedRate = 0x13;
        limitId = RATE_11N_MCS3;
        break;
      case 104:
        fixedRate = 0x14;
        limitId = RATE_11N_MCS4;
        break;
      case 105:
        fixedRate = 0x15;
        limitId = RATE_11N_MCS5;
        break;
      case 106:
        fixedRate = 0x16;
        limitId = RATE_11N_MCS6;
        break;
      case 107:
        fixedRate = 0x17;
        limitId = RATE_11N_MCS7;
        break;
      case 108:
        fixedRate = 0x1F;
        limitId = RATE_11N_MCS7S;
        break;
      }
      wifi_set_user_fixed_rate(FIXED_RATE_MASK_ALL, fixedRate);
      wifi_set_user_rate_limit(RC_LIMIT_11N, 0x00, limitId, limitId);
      wifi_set_user_rate_limit(RC_LIMIT_11N, 0x01, limitId, limitId);
      wifi_set_user_limit_rate_mask(LIMIT_RATE_MASK_ALL);
    } else {
      // 11G OFDM fixed rate (6, 9, 12, 18, 24, 36, 48, 54 Mbps)
      // Note: NONOSDK enum support_rate table order is NON-MONOTONIC:
      // 4=6M, 5=12M, 6=24M, 7=48M, 8=54M, 9=9M, 10=18M, 11=36M!
      // Clamp supRateMax so selecting 9M/18M/36M never advertises 48M/54M.
      uint8_t fixedRate = PHY_RATE_12;
      uint8_t supRateMax = RATE_11G12M;
      uint8_t limitId = RATE_11G_G12M;
      switch (r) {
      case 6:
        fixedRate = PHY_RATE_6;
        supRateMax = RATE_11G6M;
        limitId = RATE_11G_G6M;
        break;
      case 9:
        fixedRate = PHY_RATE_9;
        supRateMax = RATE_11G12M;
        limitId = RATE_11G_G9M;
        break;
      case 12:
        fixedRate = PHY_RATE_12;
        supRateMax = RATE_11G12M;
        limitId = RATE_11G_G12M;
        break;
      case 18:
        fixedRate = PHY_RATE_18;
        supRateMax = RATE_11G24M;
        limitId = RATE_11G_G18M;
        break;
      case 24:
        fixedRate = PHY_RATE_24;
        supRateMax = RATE_11G24M;
        limitId = RATE_11G_G24M;
        break;
      case 36:
        fixedRate = PHY_RATE_36;
        supRateMax = RATE_11G48M;
        limitId = RATE_11G_G36M;
        break;
      case 48:
        fixedRate = PHY_RATE_48;
        supRateMax = RATE_11G48M;
        limitId = RATE_11G_G48M;
        break;
      case 54:
        fixedRate = PHY_RATE_54;
        supRateMax = RATE_11G54M;
        limitId = RATE_11G_G54M;
        break;
      default:
        fixedRate = PHY_RATE_12;
        supRateMax = RATE_11G12M;
        limitId = RATE_11G_G12M;
        break;
      }
      wifi_set_user_fixed_rate(FIXED_RATE_MASK_ALL, fixedRate);
      wifi_set_user_sup_rate(RATE_11G6M, supRateMax);
      wifi_set_user_rate_limit(RC_LIMIT_11G, 0x00, limitId, limitId);
      wifi_set_user_rate_limit(RC_LIMIT_11G, 0x01, limitId, limitId);
      wifi_set_user_limit_rate_mask(LIMIT_RATE_MASK_ALL);
    }
  } else {
    // AUTO: restore full supported rate range after any previous fixed-rate clamp.
    // Note: NONOSDK enum support_rate indices are 11B: 0..3 (5M,11M,1M,2M), 11G: 4..11.
    if (livePhy == PHY_11B) {
      wifi_set_user_sup_rate(RATE_11B5M, RATE_11B2M);
    } else {
      wifi_set_user_sup_rate(RATE_11B5M, RATE_11G36M);
    }
  }

  uint8_t tpw = bridgeCfg.tx_power;
  if (tpw > 82)
    tpw = 82;
  system_phy_set_max_tpw(tpw);
  applyEspMacTuning();
}

// Clear fixed-rate & rate-limit masks before STA association / scan so 802.11
// Probe/Auth/Assoc/EAPOL management frames never get forced onto HT MCS / high OFDM rates.
void clearFixedRateForAssoc() {
  uint8_t livePhy = getActiveLivePhyMode();
  wifi_set_user_fixed_rate(FIXED_RATE_MASK_NONE, PHY_RATE_12);
  wifi_set_user_limit_rate_mask(LIMIT_RATE_MASK_NONE);
  if (livePhy == PHY_11B) {
    wifi_set_user_sup_rate(RATE_11B5M, RATE_11B2M);
  } else {
    wifi_set_user_sup_rate(RATE_11B5M, RATE_11G36M);
  }
}

void applyPhyModeOnly() {
  uint8_t effectivePhy = getEffectivePhyMode();
  phy_mode_t targetSdkPhy = PHY_MODE_11N;
  switch (effectivePhy) {
  case PHY_11B:
    targetSdkPhy = PHY_MODE_11B;
    break;
  case PHY_11G:
    targetSdkPhy = PHY_MODE_11G;
    break;
  case PHY_11N:
  default:
    targetSdkPhy = PHY_MODE_11N;
    break;
  }
  if (wifi_get_phy_mode() != targetSdkPhy) {
    wifi_set_phy_mode(targetSdkPhy);
  }

  uint8_t tpw = bridgeCfg.tx_power;
  if (tpw > 82)
    tpw = 82;
  system_phy_set_max_tpw(tpw);

  // Disable Forced Power Management (FPM) and all Wi-Fi sleep modes permanently
  wifi_fpm_close();
  WiFi.setSleepMode(WIFI_NONE_SLEEP);
  wifi_set_sleep_type(NONE_SLEEP_T);
}

void applyPhySettings() {
  applyPhyModeOnly();
  applyRateAndPowerLive();
}

void enforceNoSleep() {
  if (wifi_get_sleep_type() != NONE_SLEEP_T) {
    WiFi.setSleepMode(WIFI_NONE_SLEEP);
    wifi_set_sleep_type(NONE_SLEEP_T);
  }
}

void invalidatePeerMacCache();

// Re-bind UDP sockets & QoS cleanly after runtime AP <-> STA netif transitions
void rebindNetworkServers() {
  abortOtaIfActive();
  udpSessionActive = false;
  strictModeActive = false;
  lastStrictAbortReason = 0;
  invalidatePeerMacCache();
  dataUDP.stop();
  dataUDP.begin(DATA_PORT);
  discoveryUDP.stop();
  discoveryUDP.begin(DISCOVERY_PORT);
  applyUdpVoiceQoS();
}

void startSoftAP(bool fallback = false) {
  isFallbackAP = fallback;
  if (fallback) {
    lastFallbackActivityMs = 0;
    fallbackScanActive = false;
  }
  activeWifiMode = fallback ? MODE_STA : MODE_AP;
  WiFi.persistent(false);

  WiFi.mode(WIFI_AP);
  unsigned long modeStart = millis();
  while (wifi_get_opmode() != WIFI_AP && (millis() - modeStart < 500)) {
    delay(20);
  }

  applyPhySettings();
  WiFi.softAPConfig(apIP, apGateway, apSubnet);

  const char *ssid =
      (bridgeCfg.ap_ssid[0] != '\0') ? bridgeCfg.ap_ssid : "ESP-01S_Bridge";
  const char *pass = bridgeCfg.ap_password;
  if (strlen(pass) > 0 && strlen(pass) < 8) {
    pass = "12345678";
  } else if (strlen(pass) == 0) {
    pass = "";
  }
  uint8_t ch = (bridgeCfg.ap_channel >= 1 && bridgeCfg.ap_channel <= 13)
                   ? bridgeCfg.ap_channel
                   : 11;

  bool apStarted = WiFi.softAP(ssid, pass, ch, 0, 4, activeBeaconIntMs);
  if (!apStarted) {
    delay(100);
    WiFi.softAP(ssid, pass, ch, 0, 4, activeBeaconIntMs);
  }

  // Loopback DNS (127.0.0.1) stops Windows from sending DNS queries over Wi-Fi
  ip4_addr_t loopbackDns;
  loopbackDns.addr = static_cast<uint32_t>(IPAddress(127, 0, 0, 1));
  WiFi.softAPDhcpServer().setDns(loopbackDns);
  applyEspMacTuning();
  enforceNoSleep();
}

bool initWiFi() {
  if (bridgeCfg.wifi_mode == MODE_STA && strlen(bridgeCfg.sta_ssid) > 0) {
    isFallbackAP = false;
    WiFi.persistent(false);
    WiFi.mode(WIFI_STA);
    unsigned long modeStart = millis();
    while (wifi_get_opmode() != WIFI_STA && (millis() - modeStart < 500)) {
      delay(20);
    }

    // Set PHY mode & power, but keep fixed-rate lock OFF until WL_CONNECTED so
    // Probe/Auth/Assoc/EAPOL handshakes never fail due to forced HT MCS/OFDM rate.
    applyPhyModeOnly();
    clearFixedRateForAssoc();

    if (bridgeCfg.sta_static_ip != 0) {
      IPAddress ip(bridgeCfg.sta_static_ip);
      IPAddress gw = (bridgeCfg.sta_gateway != 0)
                         ? IPAddress(bridgeCfg.sta_gateway)
                         : IPAddress(ip[0], ip[1], ip[2], 1);
      IPAddress sn(bridgeCfg.sta_subnet != 0
                       ? bridgeCfg.sta_subnet
                       : (uint32_t)IPAddress(255, 255, 255, 0));
      // Configure ESP's own STA client stack with 0.0.0.0 DNS (ESP never
      // queries DNS)
      WiFi.config(ip, gw, sn, IPAddress(0, 0, 0, 0), IPAddress(0, 0, 0, 0));
    } else {
      // Explicitly enable DHCP client (clears any stale static IP from prior sessions)
      WiFi.config(IPAddress(0, 0, 0, 0), IPAddress(0, 0, 0, 0),
                  IPAddress(0, 0, 0, 0));
    }

    WiFi.setAutoReconnect(true);
    WiFi.begin(bridgeCfg.sta_ssid, bridgeCfg.sta_password);

    unsigned long startMs = millis();
    unsigned long lastRetryMs = startMs;
    bool connected = false;
    while (millis() - startMs < 20000) {
      wl_status_t st = WiFi.status();
      if (st == WL_CONNECTED) {
        connected = true;
        break;
      }
      // If association fails mid-window (e.g. AP still finishing boot or changed channel),
      // issue a clean re-begin after 8 s instead of spinning silently until 20 s timeout.
      unsigned long nowLoop = millis();
      if ((nowLoop - lastRetryMs >= 8000) &&
          (st == WL_CONNECT_FAILED || st == WL_NO_SSID_AVAIL ||
           (nowLoop - startMs >= 10000))) {
        lastRetryMs = nowLoop;
        WiFi.disconnect(false);
        delay(50);
        WiFi.begin(bridgeCfg.sta_ssid, bridgeCfg.sta_password);
      }
      delay(100);
      if (USE_LED_INDICATOR) {
        digitalWrite(LED_PIN, ((millis() / 150) % 2 == 0) ? LOW : HIGH);
      }
    }

    if (!connected) {
      WiFi.setAutoReconnect(false);
      WiFi.disconnect(true);
      delay(100);

      startSoftAP(true);
      return false;
    }
    isFallbackAP = false;
    activeWifiMode = MODE_STA;
    applyRateAndPowerLive();
    enforceNoSleep();
    return true;
  } else {
    startSoftAP(false);
    applyEspMacTuning();
    enforceNoSleep();
    return true;
  }
}

// Cached SoftAP peer MAC for zero-heap-churn RSSI lookups via ic_get_rssi(1, mac)
static uint8_t cachedPeerMac[6] = {0};
static bool cachedPeerMacValid = false;
static unsigned long lastPeerMacRefreshMs = 0;

void invalidatePeerMacCache() {
  cachedPeerMacValid = false;
  lastPeerMacRefreshMs = 0;
}

int8_t readEspPeerRssiDbm(bool forceRefresh) {
  if ((WiFi.getMode() & WIFI_STA) && WiFi.status() == WL_CONNECTED &&
      !isFallbackAP) {
    int32_t r = WiFi.RSSI();
    if (r >= -120 && r <= -5) {
      return (int8_t)r;
    }
    return 0;
  }

  unsigned long nowMs = millis();
  if (forceRefresh || lastPeerMacRefreshMs == 0 ||
      (unsigned long)(nowMs - lastPeerMacRefreshMs) >= 2000UL) {
    lastPeerMacRefreshMs = nowMs;
    cachedPeerMacValid = false;
    struct station_info *head = wifi_softap_get_station_info();
    if (head != nullptr) {
      struct station_info *chosen = head;
      if (udpSessionActive) {
        uint32_t targetIp = (uint32_t)udpRemoteIP;
        for (struct station_info *cur = head; cur != nullptr;
             cur = cur->next.stqe_next) {
          if (cur->ip.addr == targetIp) {
            chosen = cur;
            break;
          }
        }
      }
      memcpy(cachedPeerMac, chosen->bssid, 6);
      cachedPeerMacValid = true;
      wifi_softap_free_station_info();
    }
  }

  if (!cachedPeerMacValid) {
    return 0;
  }

  int8_t rssi = ic_get_rssi(1, cachedPeerMac);
  if (rssi == 31) {
    cachedPeerMacValid = false;
    return 0;
  }
  if (rssi >= -120 && rssi <= -5) {
    return rssi;
  }
  return 0;
}

int8_t readEspNoiseFloorDbm() {
  int16_t qdb = ram_get_noisefloor();
  // Quarter-dBm hardware baseband reading (typical -400..-240 => -100..-60 dBm)
  if (qdb <= -480 || qdb >= -160) {
    return 0;
  }
  int16_t dbm = (qdb - 2) / 4;
  if (dbm < -115)
    dbm = -115;
  if (dbm > -40)
    dbm = -40;
  return (int8_t)dbm;
}

// ============================================================================
// 6. ULL-RUDP ENGINE (UDP PORT 23)
// ============================================================================
void resetUdpSessionState() {
  txNextSeq = 1;
  rxExpectedSeq = 1;
  ackPending = false;
  ackPendingSinceUs = 0;
  lastDataRxUs = 0;
  rxReorderGapStartMs = 0;
  rxReorderGapSeq = 0;
  lastSentDataSeq = 0;
  lastSentDataLen = 0;
  lastSentDataValid = false;
  uartTxHead = 0;
  uartTxTail = 0;
  uartTxCount = 0;
  uartSetApplied = false;
  baudSwitchPending = false;
  baudSwitchWaitingFifo = false;
  baudSwitchPurgeRxAfter = false;
  baudSwitchSeq = 0;
  prevAvail = 0;
  rxFirstByteUs = 0;
  rxLastNewByteUs = 0;
  hasSentRst = false;
  lastRstMs = 0;
  hasSentBpAck = false;
  lastBpAckMs = 0;
  hasSentWideNack = false;
  lastWideNackMs = 0;

  for (int i = 0; i < TX_WINDOW_SIZE; i++) {
    txWindow[i].active = false;
  }
  for (int i = 0; i < RX_REORDER_SLOTS; i++) {
    rxReorderBuf[i].active = false;
  }
  for (int i = 0; i < 32; i++) {
    rxSeqTimeRing[i].valid = false;
  }
  while (Serial.available()) {
    Serial.read();
  }
}

void purgeUartRxPath() {
  while (Serial.available()) {
    Serial.read();
  }
  prevAvail = 0;
  rxFirstByteUs = 0;
  rxLastNewByteUs = 0;
  // Convert active unacknowledged slots into 0-byte payload tombstones so
  // sequence numbers remain continuous and NACK/ARQ bridges any lost pre-purge
  // packet in 0 ms without delivering stale bytes (BUG-63-01).
  for (int i = 0; i < TX_WINDOW_SIZE; i++) {
    if (txWindow[i].active) {
      txWindow[i].len = 0;
      txWindow[i].prev_len = 0;
    }
  }
  lastSentDataValid = false;
}

void sendRstTo(IPAddress ip, uint16_t port) {
  unsigned long nowMs = millis();
  if (hasSentRst && (nowMs - lastRstMs < 20))
    return; // Rate-limit: 1 RST per 20 ms
  hasSentRst = true;
  lastRstMs = nowMs;

  UllHeader hdr;
  hdr.magic = ULL_MAGIC;
  hdr.pkt_type = PKT_RST;
  hdr.seq = 0;
  hdr.ack = 0;
  hdr.prev_len = 0;
  hdr.flags = (lastStrictAbortReason != 0) ? FLAG_STRICT_ABORT : FLAG_NONE;

  dataUDP.beginPacket(ip, port);
  dataUDP.write((const uint8_t *)&hdr, sizeof(UllHeader));
  if (lastStrictAbortReason != 0) {
    dataUDP.write(&lastStrictAbortReason, 1);
  }
  dataUDP.endPacket();
}

void sendUdpRawHeader(uint8_t pktType, uint16_t seq, uint16_t ack,
                      uint8_t flags, const uint8_t *payload = nullptr,
                      size_t payloadLen = 0) {
  if (!udpSessionActive || udpRemotePort == 0)
    return;

  if (sizeof(UllHeader) + payloadLen > sizeof(udpTxPacketBuf)) {
    payloadLen = sizeof(udpTxPacketBuf) - sizeof(UllHeader);
  }

  UllHeader hdr;
  hdr.magic = ULL_MAGIC;
  hdr.pkt_type = pktType;
  hdr.seq = seq;
  hdr.ack = ack;
  hdr.prev_len = 0;
  hdr.flags = flags;

  memcpy(udpTxPacketBuf, &hdr, sizeof(UllHeader));
  if (payload && payloadLen > 0) {
    memcpy(udpTxPacketBuf + sizeof(UllHeader), payload, payloadLen);
  }

  dataUDP.beginPacket(udpRemoteIP, udpRemotePort);
  dataUDP.write(udpTxPacketBuf, sizeof(UllHeader) + payloadLen);
  dataUDP.endPacket();
}

void abortStrictSession(uint8_t reason) {
  lastStrictAbortReason = reason;
  if (udpSessionActive && udpRemotePort != 0) {
    // Send two back-to-back PKT_RST | FLAG_STRICT_ABORT datagrams so a single
    // dropped UDP frame still notifies the PC immediately.
    sendUdpRawHeader(PKT_RST, 0, currentAckSeq(), FLAG_STRICT_ABORT, &reason,
                     1);
    sendUdpRawHeader(PKT_RST, 0, currentAckSeq(), FLAG_STRICT_ABORT, &reason,
                     1);
  }
  udpSessionActive = false;
  strictModeActive = false;
  resetUdpSessionState();
}

void pollUartRxOverrun() {
  if (Serial.hasOverrun()) {
    // Only count overruns during an active UDP session so idle pre-session
    // UART chatter never triggers a false alarm or false Strict Mode abort.
    if (udpSessionActive) {
      espUartRxOverruns++;
      if (strictModeActive) {
        abortStrictSession(STRICT_ABORT_UART_OVERRUN);
      }
    }
  }
}

static inline void readEspMacSnapshot(uint32_t &ok, uint32_t &ackTo,
                                      uint32_t &err) {
#ifdef ESP8266
  noInterrupts();
#endif
  ok = espMacTxSuccess;
  ackTo = espMacAckTimeouts;
  err = espMacTxErrors;
#ifdef ESP8266
  interrupts();
#endif
}

static inline unsigned long computeEspArqRtoUs(uint8_t retries) {
  // Tightened blind Fast-ARQ schedule (us): 11, 11, 16, 26, 42, 70 ms cap
  // (cumulative 11 -> 22 -> 38 ms stays under 50 ms even through 3 consecutive drops).
  static const unsigned long kArqRtoTableUs[6] = {
      FAST_ARQ_RTO_US, 11000UL, 16000UL, 26000UL, 42000UL, 70000UL};
  return kArqRtoTableUs[(retries < 5) ? retries : 5];
}

static inline int countActiveTxSlots() {
  int c = 0;
  for (int i = 0; i < TX_WINDOW_SIZE; i++) {
    if (txWindow[i].active)
      c++;
  }
  return c;
}

static inline bool hasActiveReorderSlots() {
  for (int i = 0; i < RX_REORDER_SLOTS; i++) {
    if (rxReorderBuf[i].active)
      return true;
  }
  return false;
}

static inline bool hasReorderSlot(uint16_t seq) {
  for (int i = 0; i < RX_REORDER_SLOTS; i++) {
    if (rxReorderBuf[i].active && rxReorderBuf[i].seq == seq)
      return true;
  }
  return false;
}

static inline bool hasMissingSequenceGap() {
  bool anyFuture = false;
  for (int i = 0; i < RX_REORDER_SLOTS; i++) {
    if (rxReorderBuf[i].active) {
      int16_t d = seqDiff(rxReorderBuf[i].seq, rxExpectedSeq);
      if (d == 0) {
        // rxExpectedSeq is already buffered in rxReorderBuf (deferred by UART
        // TX backpressure)
        return false;
      }
      if (d > 0) {
        anyFuture = true;
      }
    }
  }
  return anyFuture;
}

void transmitTxSlot(TxSlot &slot) {
  if (!udpSessionActive || udpRemotePort == 0)
    return;

  UllHeader hdr;
  hdr.magic = ULL_MAGIC;
  hdr.pkt_type = PKT_DATA;
  hdr.seq = slot.seq;
  hdr.ack = currentAckSeq();
  hdr.prev_len = (uint8_t)slot.prev_len;
  // Encode saturated ESP retry count (0..7) in bits 4..6 and FLAG_FAST_UART in
  // bit 3
  uint8_t retryBits = (slot.retries > 7) ? 7 : slot.retries;
  hdr.flags =
      (uint8_t)((retryBits << 4) | (slot.fastUart ? FLAG_FAST_UART : 0));

  size_t offset = 0;
  memcpy(udpTxPacketBuf, &hdr, sizeof(UllHeader));
  offset += sizeof(UllHeader);

  if (slot.prev_len > 0) {
    memcpy(udpTxPacketBuf + offset, slot.prev_data, slot.prev_len);
    offset += slot.prev_len;
  }

  memcpy(udpTxPacketBuf + offset, slot.data, slot.len);
  offset += slot.len;

  readEspMacSnapshot(slot.sentMacOk, slot.sentMacAckTo, slot.sentMacErr);

  dataUDP.beginPacket(udpRemoteIP, udpRemotePort);
  dataUDP.write(udpTxPacketBuf, offset);
  dataUDP.endPacket();

  slot.sentTimeUs = micros();
  // Piggybacked hdr.ack satisfies any pending ACK
  ackPending = false;
}

void processIncomingAck(uint16_t peerAck, uint8_t flags) {
  // 1. Mark all TX slots up to peerAck as acknowledged
  for (int i = 0; i < TX_WINDOW_SIZE; i++) {
    if (txWindow[i].active && seqDiff(txWindow[i].seq, peerAck) <= 0) {
      txWindow[i].active = false;
    }
  }
  if (lastSentDataValid && seqDiff(lastSentDataSeq, peerAck) <= 0) {
    lastSentDataValid = false;
  }

  // 2. If peer set FLAG_NACK, immediately retransmit (peerAck + 1)
  if (flags & FLAG_NACK) {
    uint16_t targetSeq = (uint16_t)(peerAck + 1);
    unsigned long nowUs = micros();
    for (int i = 0; i < TX_WINDOW_SIZE; i++) {
      if (txWindow[i].active && txWindow[i].seq == targetSeq) {
        if (nowUs - txWindow[i].sentTimeUs >= NACK_MIN_INTERVAL_US) {
          if (txWindow[i].retries < 255)
            txWindow[i].retries++;
          espArqRetries++;
          transmitTxSlot(txWindow[i]);
        }
        break;
      }
    }
  }
}

TxSlot *allocateTxSlot() {
  for (int i = 0; i < TX_WINDOW_SIZE; i++) {
    if (!txWindow[i].active) {
      return &txWindow[i];
    }
  }
  // If all slots are full, evict the oldest slot (lowest sequence number)
  int oldestIdx = 0;
  for (int i = 1; i < TX_WINDOW_SIZE; i++) {
    if (seqDiff(txWindow[i].seq, txWindow[oldestIdx].seq) < 0) {
      oldestIdx = i;
    }
  }
  return &txWindow[oldestIdx];
}

void sendSequencedUartData(const uint8_t *payload, uint16_t len) {
  if (!udpSessionActive || len == 0)
    return;

  uint16_t seq = txNextSeq++;
  TxSlot *slot = allocateTxSlot();
  slot->active = true;
  slot->fastUart = ((unsigned long)(micros() - lastDataRxUs) <= 3500UL);
  slot->seq = seq;
  slot->len = len;
  slot->retries = 0;
  slot->firstSentMs = millis();

  // Attach N-1 redundancy if the immediately preceding packet is still unacked
  // and small enough (<= 128 bytes)
  uint16_t prevSeq = (uint16_t)(seq - 1);
  if (lastSentDataValid && lastSentDataSeq == prevSeq && lastSentDataLen > 0 &&
      lastSentDataLen <= MAX_REDUNDANT_LEN) {
    slot->prev_len = lastSentDataLen;
    memcpy(slot->prev_data, lastSentDataBuf, lastSentDataLen);
  } else {
    slot->prev_len = 0;
  }

  memcpy(slot->data, payload, len);

  // Update N-1 cache if this packet is <= 128 bytes
  if (len <= MAX_REDUNDANT_LEN) {
    lastSentDataSeq = seq;
    lastSentDataLen = (uint8_t)len;
    memcpy(lastSentDataBuf, payload, len);
    lastSentDataValid = true;
  } else {
    lastSentDataValid = false;
  }

  transmitTxSlot(*slot);
}

bool canApplyInOrderPacket(uint8_t pktType, uint16_t len) {
  servicePendingBaudSwitch();
  if (baudSwitchPending) {
    return false;
  }
  serviceUartTxRing();
  if (pktType == PKT_DATA) {
    return uartTxSpace() >= len;
  } else if (pktType == PKT_UART_SET) {
    return uartTxCount == 0;
  }
  return true;
}

bool applyInOrderPacket(uint8_t pktType, const uint8_t *payload, uint16_t len) {
  servicePendingBaudSwitch();
  if (baudSwitchPending) {
    return false;
  }
  serviceUartTxRing();
  if (pktType == PKT_DATA) {
    if (len == 0) {
      return true;
    }
    if (uartTxSpace() < len) {
      return false;
    }
    writeToUartOrdered(payload, len);
    return true;
  } else if (pktType == PKT_UART_SET) {
    if (uartTxCount > 0) {
      return false;
    }
    if (len >= sizeof(UartConfigPayload)) {
      UartConfigPayload cfg;
      memcpy(&cfg, payload, sizeof(UartConfigPayload));
      uint8_t ctl = (len >= 8) ? payload[7] : 0;
      bool wantPurge = (ctl & UART_CTL_PURGE_RX) != 0;
      validateAndApplyUartParams(cfg.baud, cfg.bits, (char)cfg.parity,
                                 cfg.stops, true, wantPurge);
      if (baudSwitchPending) {
        // Hold rxExpectedSeq at baudSwitchSeq until finishPendingBaudSwitchNow()
        // completes so currentAckSeq() never ACKs PKT_UART_SET early.
        baudSwitchSeq = rxExpectedSeq;
        return false;
      }
      if (wantPurge) {
        purgeUartRxPath();
      }
      uartSetApplied = true;
      return true;
    }
  }
  return true;
}

void drainRxReorderBuffer() {
  bool progressed = true;
  while (progressed) {
    progressed = false;
    for (int i = 0; i < RX_REORDER_SLOTS; i++) {
      if (rxReorderBuf[i].active) {
        int16_t d = seqDiff(rxReorderBuf[i].seq, rxExpectedSeq);
        if (d < 0) {
          // Already delivered earlier
          rxReorderBuf[i].active = false;
        } else if (d == 0) {
          if (!applyInOrderPacket(rxReorderBuf[i].pkt_type,
                                  rxReorderBuf[i].data, rxReorderBuf[i].len)) {
            if (baudSwitchPending && rxReorderBuf[i].seq == baudSwitchSeq) {
              rxReorderBuf[i].active = false;
            }
            return;
          }
          rxReorderBuf[i].active = false;
          rxExpectedSeq++;
          progressed = true;
        }
      }
    }
  }
}

void storeInReorderBuffer(uint8_t pktType, uint16_t seq, const uint8_t *payload,
                          uint16_t len) {
  if (len > MAX_UDP_PAYLOAD)
    return;
  int16_t d = seqDiff(seq, rxExpectedSeq);
  if (d < 0 || d > 8)
    return;

  // Avoid duplicate storage if already cached
  for (int i = 0; i < RX_REORDER_SLOTS; i++) {
    if (rxReorderBuf[i].active && rxReorderBuf[i].seq == seq) {
      return;
    }
  }

  for (int i = 0; i < RX_REORDER_SLOTS; i++) {
    if (!rxReorderBuf[i].active) {
      rxReorderBuf[i].active = true;
      rxReorderBuf[i].pkt_type = pktType;
      rxReorderBuf[i].seq = seq;
      rxReorderBuf[i].len = len;
      if (len > 0) {
        memcpy(rxReorderBuf[i].data, payload, len);
      }
      return;
    }
  }

  // If all reorder slots are active, evict the highest sequence number if this
  // packet is closer to rxExpectedSeq (BUG-63-12).
  int maxIdx = 0;
  for (int i = 1; i < RX_REORDER_SLOTS; i++) {
    if (seqDiff(rxReorderBuf[i].seq, rxReorderBuf[maxIdx].seq) > 0) {
      maxIdx = i;
    }
  }
  if (seqDiff(seq, rxReorderBuf[maxIdx].seq) < 0) {
    rxReorderBuf[maxIdx].active = true;
    rxReorderBuf[maxIdx].pkt_type = pktType;
    rxReorderBuf[maxIdx].seq = seq;
    rxReorderBuf[maxIdx].len = len;
    if (len > 0) {
      memcpy(rxReorderBuf[maxIdx].data, payload, len);
    }
  }
}

void handleUdpData() {
  // 1a. Advance idle-aware TSR state and complete any deferred non-blocking
  // low-baud switch once HW TX FIFO & exact frame-bit TSR duration have elapsed.
  updateUartTxTsrState();
  servicePendingBaudSwitch();
  bool baudJustCompleted = false;
  if (udpSessionActive && uartSetApplied) {
    sendUdpRawHeader(PKT_UART_ACK, 0, currentAckSeq(), FLAG_NONE);
    uartSetApplied = false;
    ackPending = false;
    baudJustCompleted = true;
  }

  // 1. Drain any pending software UART TX ring bytes into hardware FIFO
  serviceUartTxRing();
  pollUartRxOverrun();

  // 1b. If out-of-order packets in rxReorderBuf were deferred waiting for
  // uartTxRing space or drain (e.g. PKT_UART_SET waiting for uartTxCount == 0),
  // drain them now (BUG-63-14)
  if (udpSessionActive && hasActiveReorderSlots()) {
    uint16_t prevExp = rxExpectedSeq;
    drainRxReorderBuffer();
    if (rxExpectedSeq != prevExp || baudJustCompleted) {
      if (uartSetApplied) {
        sendUdpRawHeader(PKT_UART_ACK, 0, currentAckSeq(), FLAG_NONE);
        uartSetApplied = false;
        ackPending = false;
      }
      if (hasMissingSequenceGap()) {
        sendUdpRawHeader(PKT_ACK, 0, currentAckSeq(), FLAG_NACK);
        ackPending = false;
      } else if (rxExpectedSeq != prevExp && !ackPending) {
        ackPending = true;
        ackPendingSinceUs = micros();
      }
    }
  }

  // 2. Process all incoming UDP packets on Port 23
  while (true) {
    int pktSize = dataUDP.parsePacket();
    if (pktSize <= 0)
      break;

    if (pktSize < (int)sizeof(UllHeader) || pktSize > (int)sizeof(udpRxBuf)) {
      // Discard malformed packet
      dataUDP.read(udpRxBuf, std::min(pktSize, (int)sizeof(udpRxBuf)));
      continue;
    }

    int bytesRead = dataUDP.read(udpRxBuf, pktSize);
    if (bytesRead < (int)sizeof(UllHeader))
      continue;

    UllHeader hdr;
    memcpy(&hdr, udpRxBuf, sizeof(UllHeader));
    if (hdr.magic != ULL_MAGIC)
      continue;

    const uint8_t *body = udpRxBuf + sizeof(UllHeader);
    int bodyLen = bytesRead - (int)sizeof(UllHeader);
    if (hdr.prev_len > bodyLen)
      continue; // Corrupt prev_len

    if (hdr.pkt_type != PKT_SYN) {
      if (!udpSessionActive) {
        sendRstTo(dataUDP.remoteIP(), dataUDP.remotePort());
        continue;
      }
      if (dataUDP.remoteIP() != udpRemoteIP ||
          dataUDP.remotePort() != udpRemotePort) {
        continue;
      }
    }

    udpRemoteIP = dataUDP.remoteIP();
    udpRemotePort = dataUDP.remotePort();
    lastUdpActivityMs = millis();
  if (isFallbackAP) {
    lastFallbackActivityMs = lastUdpActivityMs ? lastUdpActivityMs : 1UL;
  }

    const uint8_t *prevData = body;
    uint8_t prevLen = hdr.prev_len;
    const uint8_t *curData = body + prevLen;
    uint16_t curLen = (uint16_t)(bodyLen - prevLen);

    // Handle PKT_SYN (Session Handshake & Sequence Reset)
    if (hdr.pkt_type == PKT_SYN) {
      udpSessionActive = true;
      resetUdpSessionState();
      strictModeActive = (hdr.flags & FLAG_STRICT_MODE) != 0;
      lastStrictAbortReason = 0;
      // Clear any pre-session boot/idle overrun flag and reset session counter
      (void)Serial.hasOverrun();
      espUartRxOverruns = 0;
      invalidatePeerMacCache();
      if (curLen >= sizeof(UartConfigPayload)) {
        UartConfigPayload cfg;
        memcpy(&cfg, curData, sizeof(UartConfigPayload));
        validateAndApplyUartParams(cfg.baud, cfg.bits, (char)cfg.parity,
                                   cfg.stops);
      }
      UartConfigPayload replyCfg;
      replyCfg.baud = currentBaudRate;
      replyCfg.bits = currentDataBits;
      replyCfg.parity = (uint8_t)currentParity;
      replyCfg.stops = currentStopBits;
      sendUdpRawHeader(PKT_SYN_ACK, 0, currentAckSeq(),
                       strictModeActive ? FLAG_STRICT_MODE : FLAG_NONE,
                       (const uint8_t *)&replyCfg, sizeof(replyCfg));
      continue;
    }

    // Handle explicit PKT_RST from PC (e.g. PC-side Strict Mode abort)
    if (hdr.pkt_type == PKT_RST) {
      udpSessionActive = false;
      strictModeActive = false;
      resetUdpSessionState();
      return;
    }

    // Process cumulative ACK carried in this packet
    processIncomingAck(hdr.ack, hdr.flags);

    if (hdr.pkt_type == PKT_ACK) {
      continue;
    }

    if (hdr.pkt_type == PKT_PING) {
      // Echo payload back in PKT_PONG with our latest cumulative ACK (clamped
      // to max 16B for non-standard payloads). For standard 4B keep-alive
      // pings, append live VCC, RF/MAC, and heap health telemetry (22B total;
      // backwards-compatible prefix layout for older 8B/16B PC parsers).
      if (curLen == 4) {
        uint8_t pongBuf[24];
        uint16_t vNow = vccMonitorEnabled ? vccNowMv : 0;
        uint16_t vMin = vccMonitorEnabled
                            ? ((vccMinMv == 0xFFFF) ? vccNowMv : vccMinMv)
                            : 0;
        int8_t peerRssi = readEspPeerRssiDbm(false);
        int8_t noiseDbm = readEspNoiseFloorDbm();
        uint16_t ackTo16 = (uint16_t)(espMacAckTimeouts & 0xFFFFu);
        uint16_t coll16 = (uint16_t)(espMacCollisions & 0xFFFFu);
        uint16_t txOk16 = (uint16_t)(espMacTxSuccess & 0xFFFFu);
        uint32_t freeHeapNow = sampleEspFreeHeap();
        uint16_t heapNow16 = clampU16(freeHeapNow);
        uint16_t heapMin16 =
            clampU16((heapMinBytes == 0xFFFFFFFFUL) ? freeHeapNow : heapMinBytes);
        uint16_t heapMaxBlk16 = clampU16(ESP.getMaxFreeBlockSize());
        uint16_t rxOvr16 = (uint16_t)(espUartRxOverruns & 0xFFFFu);
        memcpy(pongBuf, curData, 4);
        memcpy(pongBuf + 4, &vNow, 2);
        memcpy(pongBuf + 6, &vMin, 2);
        pongBuf[8] = (uint8_t)peerRssi;
        pongBuf[9] = (uint8_t)noiseDbm;
        memcpy(pongBuf + 10, &ackTo16, 2);
        memcpy(pongBuf + 12, &coll16, 2);
        memcpy(pongBuf + 14, &txOk16, 2);
        memcpy(pongBuf + 16, &heapNow16, 2);
        memcpy(pongBuf + 18, &heapMin16, 2);
        memcpy(pongBuf + 20, &heapMaxBlk16, 2);
        memcpy(pongBuf + 22, &rxOvr16, 2);
        sendUdpRawHeader(PKT_PONG, 0, currentAckSeq(), FLAG_NONE, pongBuf, 24);
      } else {
        uint16_t echoLen = (curLen > 16) ? 16 : curLen;
        sendUdpRawHeader(PKT_PONG, 0, currentAckSeq(), FLAG_NONE, curData,
                         echoLen);
      }
      continue;
    }

    if (hdr.pkt_type == PKT_DATA || hdr.pkt_type == PKT_UART_SET) {
      int16_t diff = seqDiff(hdr.seq, rxExpectedSeq);

      if (diff < 0) {
        // Duplicate packet already processed -> re-send immediate ACK with
        // FLAG_DUP_ACK + 2-byte Δt_esp (0.1 ms units) so the PC forensic
        // logger proves outbound TX freeze (<3 ms) vs return ACK delay (~12 ms)
        uint8_t replyType =
            (hdr.pkt_type == PKT_UART_SET) ? PKT_UART_ACK : PKT_ACK;
        uint16_t dt0p1 = 0;
        if (replyType == PKT_ACK &&
            lookupRxSeqDelta0p1Ms(hdr.seq, micros(), dt0p1)) {
          uint8_t dupPayload[2];
          dupPayload[0] = (uint8_t)(dt0p1 & 0xFF);
          dupPayload[1] = (uint8_t)((dt0p1 >> 8) & 0xFF);
          sendUdpRawHeader(PKT_ACK, 0, currentAckSeq(), FLAG_DUP_ACK,
                           dupPayload, 2);
        } else {
          sendUdpRawHeader(replyType, 0, currentAckSeq(), FLAG_DUP_ACK);
        }
        ackPending = false;
      } else if (diff == 0) {
        // Exact expected sequence number!
        lastDataRxUs = micros();
        if (!applyInOrderPacket(hdr.pkt_type, curData, curLen)) {
          // Insufficient UART TX space, UART_SET waiting for TX ring drain, or
          // deferred low-baud TSR switch in progress: keep rxExpectedSeq fixed
          // and buffer non-pending-switch packets in rxReorderBuf so
          // drainRxReorderBuffer() applies them in order once ready.
          recordRxSeqTime(hdr.seq, lastDataRxUs);
          if (!(baudSwitchPending && hdr.seq == baudSwitchSeq)) {
            storeInReorderBuffer(hdr.pkt_type, hdr.seq, curData, curLen);
          }
          unsigned long nowMs = millis();
          if (!hasSentBpAck || (nowMs - lastBpAckMs >= 5)) {
            sendUdpRawHeader(PKT_ACK, 0, currentAckSeq(), FLAG_NONE);
            hasSentBpAck = true;
            lastBpAckMs = nowMs;
          }
          continue; // Do NOT increment rxExpectedSeq
        }
        recordRxSeqTime(hdr.seq, lastDataRxUs);
        rxExpectedSeq++;
        drainRxReorderBuffer();

        if (hasMissingSequenceGap()) {
          // A gap still exists in rxReorderBuf -> NACK the next missing seq
          // immediately
          sendUdpRawHeader(PKT_ACK, 0, currentAckSeq(), FLAG_NACK);
          ackPending = false;
        } else if (hdr.pkt_type != PKT_UART_SET) {
          // Arm delayed ACK so returning UART bytes piggyback hdr.ack in a
          // single UDP frame
          if (!ackPending) {
            ackPending = true;
            ackPendingSinceUs = lastDataRxUs;
          }
        }
      } else if (!baudSwitchPending && diff == 1 && prevLen > 0 &&
                 hdr.pkt_type == PKT_DATA && !hasReorderSlot(rxExpectedSeq)) {
        // Tier-1 Recovery: Packet (rxExpectedSeq) was lost on Wi-Fi, but its
        // payload is piggybacked in prevData of this packet!
        serviceUartTxRing();
        if (uartTxSpace() < (uint16_t)(prevLen + curLen)) {
          unsigned long nowMs = millis();
          if (!hasSentBpAck || (nowMs - lastBpAckMs >= 5)) {
            sendUdpRawHeader(PKT_ACK, 0, currentAckSeq(), FLAG_NONE);
            hasSentBpAck = true;
            lastBpAckMs = nowMs;
          }
          continue; // Do NOT increment rxExpectedSeq
        }

        lastDataRxUs = micros();
        recordRxSeqTime(rxExpectedSeq, lastDataRxUs);
        writeToUartOrdered(prevData, prevLen);
        rxExpectedSeq++; // Advances to hdr.seq
        recordRxSeqTime(hdr.seq, lastDataRxUs);
        if (applyInOrderPacket(PKT_DATA, curData, curLen)) {
          rxExpectedSeq++; // Advances past hdr.seq
        } else {
          storeInReorderBuffer(PKT_DATA, hdr.seq, curData, curLen);
        }
        drainRxReorderBuffer();

        if (hasMissingSequenceGap()) {
          sendUdpRawHeader(PKT_ACK, 0, currentAckSeq(), FLAG_NACK);
          ackPending = false;
        } else if (!ackPending) {
          ackPending = true;
          ackPendingSinceUs = lastDataRxUs;
        }
      } else {
        int16_t d = seqDiff(hdr.seq, rxExpectedSeq);
        if (baudSwitchPending && d > 0 && d <= 8) {
          // New-baud packet arrived while low-baud TSR switch is draining:
          // cache in rxReorderBuf (including Tier-1 prevData if baudSwitchSeq+1
          // was lost) without touching UART0 early or emitting FLAG_NACK.
          unsigned long nowUs = micros();
          if (d == 2 && prevLen > 0 && hdr.pkt_type == PKT_DATA &&
              !hasReorderSlot((uint16_t)(baudSwitchSeq + 1))) {
            recordRxSeqTime((uint16_t)(baudSwitchSeq + 1), nowUs);
            storeInReorderBuffer(PKT_DATA, (uint16_t)(baudSwitchSeq + 1),
                                 prevData, prevLen);
          }
          recordRxSeqTime(hdr.seq, nowUs);
          storeInReorderBuffer(hdr.pkt_type, hdr.seq, curData, curLen);
          unsigned long nowMs = millis();
          if (!hasSentBpAck || (nowMs - lastBpAckMs >= 5)) {
            sendUdpRawHeader(PKT_ACK, 0, currentAckSeq(), FLAG_NONE);
            hasSentBpAck = true;
            lastBpAckMs = nowMs;
          }
        } else if (d <= 8) {
          // Tier-2 Recovery: Out-of-order gap within window -> store in reorder
          // slot & NACK
          recordRxSeqTime(hdr.seq, micros());
          storeInReorderBuffer(hdr.pkt_type, hdr.seq, curData, curLen);
          sendUdpRawHeader(PKT_ACK, 0, currentAckSeq(), FLAG_NACK);
          ackPending = false;
        } else if (d <= 40) {
          // Rate-limit NACK when window is beyond 8 so PC knows rxExpectedSeq
          // is still needed (or non-NACK ACK if a low-baud switch is draining)
          unsigned long nowMs = millis();
          if (!hasSentWideNack || (nowMs - lastWideNackMs >= 2)) {
            sendUdpRawHeader(PKT_ACK, 0, currentAckSeq(),
                             baudSwitchPending ? FLAG_NONE : FLAG_NACK);
            ackPending = false;
            hasSentWideNack = true;
            lastWideNackMs = nowMs;
          }
        } else {
          // Gross desynchronization (d > 40): Strict Mode aborts immediately;
          // Normal mode only fast-forwards if packet can be applied (BUG-63-03)
          if (strictModeActive) {
            abortStrictSession(STRICT_ABORT_GROSS_DESYNC);
            return;
          }
          if (!canApplyInOrderPacket(hdr.pkt_type, curLen)) {
            unsigned long nowMs = millis();
            if (!hasSentBpAck || (nowMs - lastBpAckMs >= 5)) {
              sendUdpRawHeader(PKT_ACK, 0, currentAckSeq(), FLAG_NONE);
              hasSentBpAck = true;
              lastBpAckMs = nowMs;
            }
          } else {
            for (int i = 0; i < RX_REORDER_SLOTS; i++) {
              rxReorderBuf[i].active = false;
            }
            rxExpectedSeq = hdr.seq;
            if (applyInOrderPacket(hdr.pkt_type, curData, curLen)) {
              rxExpectedSeq++;
              drainRxReorderBuffer();
            }
            sendUdpRawHeader(PKT_ACK, 0, currentAckSeq(), FLAG_NONE);
            ackPending = false;
          }
        }
      }
    }

    if (uartSetApplied) {
      sendUdpRawHeader(PKT_UART_ACK, 0, currentAckSeq(), FLAG_NONE);
      uartSetApplied = false;
      ackPending = false;
    }
  }

  // 2b. Reorder buffer aging and sequence hole skipping (v6.1 Feature 16)
  // Pause gap aging while a non-blocking low-baud TSR switch is draining so
  // multi-byte low-baud FIFO drains never eat into the 250 ms recovery window.
  if (udpSessionActive) {
    bool hasMissingGap = !baudSwitchPending && hasMissingSequenceGap();
    if (hasMissingGap) {
      unsigned long nowMs = millis();
      if (rxReorderGapStartMs == 0 || rxReorderGapSeq != rxExpectedSeq) {
        rxReorderGapStartMs = nowMs ? nowMs : 1;
        rxReorderGapSeq = rxExpectedSeq;
      } else if ((unsigned long)(nowMs - rxReorderGapStartMs) >=
                 REORDER_GAP_TIMEOUT_MS) {
        if (strictModeActive) {
          abortStrictSession(STRICT_ABORT_RX_GAP);
          return;
        }
        int minIdx = -1;
        for (int i = 0; i < RX_REORDER_SLOTS; i++) {
          if (rxReorderBuf[i].active) {
            if (minIdx == -1 ||
                seqDiff(rxReorderBuf[i].seq, rxReorderBuf[minIdx].seq) < 0) {
              minIdx = i;
            }
          }
        }
        if (minIdx != -1 && canApplyInOrderPacket(rxReorderBuf[minIdx].pkt_type,
                                                  rxReorderBuf[minIdx].len)) {
          rxExpectedSeq = rxReorderBuf[minIdx].seq;
          drainRxReorderBuffer();
          if (uartSetApplied) {
            sendUdpRawHeader(PKT_UART_ACK, 0, currentAckSeq(), FLAG_NONE);
            uartSetApplied = false;
            ackPending = false;
          }
          bool stillMissingGap = hasMissingSequenceGap();
          sendUdpRawHeader(PKT_ACK, 0, currentAckSeq(),
                           stillMissingGap ? FLAG_NACK : FLAG_NONE);
          ackPending = false;
          nowMs = millis();
          rxReorderGapStartMs = stillMissingGap ? (nowMs ? nowMs : 1) : 0;
          rxReorderGapSeq = rxExpectedSeq;
        }
      }
    } else {
      rxReorderGapStartMs = 0;
      rxReorderGapSeq = rxExpectedSeq;
    }
  }

  // 3. Check session inactivity timeout
  if (udpSessionActive &&
      (millis() - lastUdpActivityMs > UDP_SESSION_TIMEOUT_MS)) {
    udpSessionActive = false;
    strictModeActive = false;
    ackPending = false;
  }

  // 4. Tier-3 Fast-ARQ Retransmission Timer (with exponential backoff &
  // ascending seq order)
  if (udpSessionActive) {
    unsigned long nowUs = micros();
    unsigned long nowMs = millis();
    // Only reclaim an expired TX slot (>1.0s unacked) if all 16 slots are full
    // and new UART RX bytes are waiting, otherwise convert to 0-byte tombstone
    // so sequence continuity is preserved without 250ms gap stalls.
    // In Strict Mode, never evict or tombstone — abort immediately instead.
    bool windowSaturated =
        (countActiveTxSlots() >= TX_WINDOW_SIZE) && (Serial.available() > 0);
    for (int i = 0; i < TX_WINDOW_SIZE; i++) {
      if (txWindow[i].active &&
          (nowMs - txWindow[i].firstSentMs >= TX_EXPIRE_TIMEOUT_MS)) {
        if (strictModeActive) {
          abortStrictSession(STRICT_ABORT_TX_EXPIRE);
          return;
        }
        if (windowSaturated) {
          txWindow[i].active = false;
          windowSaturated = false;
        } else {
          txWindow[i].len = 0;
          txWindow[i].prev_len = 0;
        }
      }
    }

    // Retransmit due slots in ascending sequence order (oldest unacked first)
    bool checked[TX_WINDOW_SIZE] = {false};
    for (int pass = 0; pass < TX_WINDOW_SIZE; pass++) {
      int oldestDueIdx = -1;
      for (int i = 0; i < TX_WINDOW_SIZE; i++) {
        if (txWindow[i].active && !checked[i]) {
          if (oldestDueIdx == -1 ||
              seqDiff(txWindow[i].seq, txWindow[oldestDueIdx].seq) < 0) {
            oldestDueIdx = i;
          }
        }
      }
      if (oldestDueIdx == -1)
        break;
      checked[oldestDueIdx] = true;
      TxSlot &slot = txWindow[oldestDueIdx];
      unsigned long rtoUs = computeEspArqRtoUs(slot.retries);
      if (activeCoalesceMode != 0) {
        uint32_t macRetryThresh =
            (activeMacRetryLimit >= 5) ? (uint32_t)activeMacRetryLimit : 15UL;
        uint32_t macOkNow, macAckToNow, macErrNow;
        readEspMacSnapshot(macOkNow, macAckToNow, macErrNow);
        uint32_t dOk = macOkNow - slot.sentMacOk;
        uint32_t dAckTo = macAckToNow - slot.sentMacAckTo;
        uint32_t dErr = macErrNow - slot.sentMacErr;
        // Detect HW MAC retry exhaustion even if a concurrent PKT_PONG / PKT_ACK /
        // next-slot frame incremented espMacTxSuccess by dOk.
        bool hwMacExhausted =
            (dAckTo >= macRetryThresh) &&
            (dOk == 0UL || dAckTo >= (macRetryThresh + dOk * 2UL));
        if (dErr != 0UL || hwMacExhausted) {
          // Hardware MAC dropped frame (error or exhausted all HW retries) ->
          // trigger fast MAC-aware recovery across retries 0..5 (4 -> 7 -> 11 -> 18 -> 30 -> 50 ms)
          static const unsigned long kMacDropRtoUs[6] = {
              4000UL, 7000UL, 11000UL, 18000UL, 30000UL, 50000UL};
          rtoUs = kMacDropRtoUs[(slot.retries < 5) ? slot.retries : 5];
        } else if (slot.retries == 0 && dOk > 0UL && dAckTo < 4UL) {
          // Clean hardware 802.11 ACK confirmed (low retry count) -> avoid spurious
          // duplicate at 11ms while peer's ULL-RUDP ACK is returning
          rtoUs = 16000UL;
        }
      }
      if (nowUs - slot.sentTimeUs >= rtoUs) {
        if (slot.retries < 255)
          slot.retries++;
        espArqRetries++;
        transmitTxSlot(slot);
      }
    }

    // 5. Baud-Aware Inter-Character UART Coalescing -> Single-Packet UDP TX
    // Never overwrite active unacknowledged txWindow slots (BUG-63-11); buffer
    // in Serial RX FIFO when all 16 slots are active, and coalesce larger
    // frames when multiple unacked packets are in flight during a Wi-Fi
    // blackout.
    pollUartRxOverrun();
    if (!udpSessionActive)
      return;
    int avail = Serial.available();
    int activeSlots = countActiveTxSlots();
    nowUs = micros();

    if (avail > 0 && activeSlots < TX_WINDOW_SIZE &&
        !(baudSwitchPending && baudSwitchPurgeRxAfter)) {
      if (prevAvail == 0) {
        rxFirstByteUs = nowUs;
        rxLastNewByteUs = nowUs;
      } else if (avail > prevAvail) {
        rxLastNewByteUs = nowUs;
      }
      prevAvail = avail;

      // Exact active character time = (1 start + data + parity + stop) / baud
      // (e.g. 1041us @ 9600 8N1, 1145us @ 9600 8E1, 260us @ 38400, 86us @ 115200)
      uint32_t safeBaud = (currentBaudRate >= 100) ? currentBaudRate : 9600;
      uint8_t bitsPerChar = (uint8_t)(1 + currentDataBits +
                                      (currentParity != 'N' ? 1 : 0) +
                                      currentStopBits);
      unsigned long charTimeUs =
          ((unsigned long)bitsPerChar * 1000000UL) / safeBaud;
      unsigned long idleGapUs;
      unsigned long maxWaitUs = 2400UL;
      if (activeCoalesceMode != 0) {
        // Baud-aware 1-frame coalescing (silicon-verified zero-split bounds):
        // - idleGapUs = 1.125 char + 50us (~1.22ms @ 9600 8N1, ~146us @ 115200 8N1) ->
        //   preserves >=15% inter-character jitter margin while shaving ~0.10-0.22ms off
        //   every returning ECU reply compared to the legacy 250us/1420us floor.
        // - maxWaitUs = 16 char times clamped [2.4ms..18ms] -> packs full 12-16B ECU replies
        //   into ONE single UDP/Wi-Fi packet (cutting 9600-baud airtime frames by ~60%!).
        idleGapUs = charTimeUs + (charTimeUs >> 3) + 50UL;
        if (idleGapUs < 140UL)
          idleGapUs = 140UL;
        if (idleGapUs > 2400UL)
          idleGapUs = 2400UL;
        maxWaitUs = charTimeUs * 16UL;
        if (maxWaitUs < 2400UL)
          maxWaitUs = 2400UL;
        if (maxWaitUs > 18000UL)
          maxWaitUs = 18000UL;
      } else {
        idleGapUs = charTimeUs + (charTimeUs >> 1);
        if (idleGapUs < 250UL)
          idleGapUs = 250UL;
        if (idleGapUs > 1200UL)
          idleGapUs = 1200UL;
      }

      bool shouldFlush = false;
      if (activeSlots < 3) {
        bool lineIdleAfterFrame =
            ((unsigned long)(nowUs - rxLastNewByteUs) >= idleGapUs);
        bool maxWaitReached =
            ((unsigned long)(nowUs - rxFirstByteUs) >= maxWaitUs);
        shouldFlush = (avail >= COALESCE_BURST_BYTES) || lineIdleAfterFrame ||
                      maxWaitReached;
      } else {
        // 3+ unacked packets already in flight (Wi-Fi stall/blackout):
        // Coalesce up to MAX_UDP_PAYLOAD (256B) or BLACKOUT_COALESCE_US (30ms)
        // per slot so remaining TX slots pack full 256B frames at 115200+ baud,
        // without delaying normal 2-3 packet bursts (e.g. 64B @ 115200 baud).
        // As soon as ACKs drain activeSlots back to <=2, the activeSlots < 3
        // branch immediately resumes low-latency flushing on the next loop().
        bool lineIdleLong =
            ((unsigned long)(nowUs - rxLastNewByteUs) >= BLACKOUT_COALESCE_US);
        bool maxBlackoutWait =
            ((unsigned long)(nowUs - rxFirstByteUs) >= BLACKOUT_COALESCE_US);
        shouldFlush =
            (avail >= (int)MAX_UDP_PAYLOAD) || lineIdleLong || maxBlackoutWait;
      }

      if (shouldFlush) {
        prevAvail = 0;
        int toRead = std::min(avail, (int)MAX_UDP_PAYLOAD);
        int bytesRead = Serial.readBytes((char *)uartRxStageBuf, toRead);
        if (bytesRead > 0) {
          sendSequencedUartData(uartRxStageBuf, (uint16_t)bytesRead);
        }
      }
    } else if (avail == 0) {
      prevAvail = 0;
    }

    // 5b. Flush standalone PKT_ACK if no returning UART bytes piggybacked it
    if (ackPending) {
      unsigned long waitLimitUs;
      if (activeCoalesceMode != 0) {
        if (currentBaudRate <= 19200 && prevAvail == 0) {
          // Low baud (e.g., 9600/10400): ECU replies take >5ms anyway, so ACK
          // immediately (saves 1.8ms off PC RTT/ARQ margin and avoids colliding with RX)
          waitLimitUs = 0UL;
        } else {
          // High baud (or RX already streaming): give returning reply up to 2.8ms to piggyback
          waitLimitUs = (prevAvail > 0) ? 2800UL : DELAYED_ACK_MAX_US;
        }
      } else {
        waitLimitUs = (prevAvail > 0) ? 2600UL : DELAYED_ACK_MAX_US;
      }
      if ((unsigned long)(micros() - ackPendingSinceUs) >= waitLimitUs) {
        sendUdpRawHeader(PKT_ACK, 0, currentAckSeq(), FLAG_NONE);
        ackPending = false;
      }
    }
  } else {
    prevAvail = 0;
    while (Serial.available()) {
      Serial.read();
    }
  }
}

// ============================================================================
// 7. CONTROL CHANNEL PROTOCOL HANDLER (TCP PORT 24 - ADMIN & OTA)
// ============================================================================
bool parseStrictIpv4(const char *str, IPAddress &outIp) {
  if (!str || *str == '\0')
    return false;
  unsigned int a = 0, b = 0, c = 0, d = 0;
  char tail = '\0';
  int matched = sscanf(str, "%u.%u.%u.%u%c", &a, &b, &c, &d, &tail);
  if (matched != 4 || a > 255 || b > 255 || c > 255 || d > 255)
    return false;
  outIp = IPAddress((uint8_t)a, (uint8_t)b, (uint8_t)c, (uint8_t)d);
  return true;
}

void finishCtrlWifiScan(int n) {
  if (controlClient && controlClient.connected()) {
    if (n < 0) {
      controlClient.print("ERR SCAN_FAILED\r\n");
    } else {
      controlClient.printf("+NETWORKS:COUNT=%d\r\n", n);
      for (int i = 0; i < n; ++i) {
        if (!controlClient || !controlClient.connected())
          break;
        String enc = "OPEN";
        uint8_t e = WiFi.encryptionType(i);
        if (e == ENC_TYPE_TKIP)
          enc = "WPA";
        else if (e == ENC_TYPE_CCMP)
          enc = "WPA2";
        else if (e == ENC_TYPE_AUTO)
          enc = "WPA/WPA2";
        else if (e == ENC_TYPE_WEP)
          enc = "WEP";

        controlClient.printf("+NET:RSSI=%d,AUTH=%s,CH=%d,SSID=%s\r\n",
                             WiFi.RSSI(i), enc.c_str(), WiFi.channel(i),
                             WiFi.SSID(i).c_str());
      }
      controlClient.print("OK SCAN\r\n");
    }
  }
  WiFi.scanDelete();
  if (ctrlScanPrevMode == WIFI_AP) {
    WiFi.enableSTA(false);
  }
  ctrlScanPending = false;
}

void sendStatus(WiFiClient &client) {
  if (!client || !client.connected())
    return;

  String resetReason = ESP.getResetReason();
  resetReason.replace('"', '\'');
  resetReason.replace(',', ';');

  int rssi = (int)readEspPeerRssiDbm(true);
  int noiseDbm = (int)readEspNoiseFloorDbm();
  uint32_t macTxOk = espMacTxSuccess;
  uint32_t macAckTo = espMacAckTimeouts;
  uint32_t macColl = espMacCollisions;
  uint32_t macTxErr = espMacTxErrors;
  uint8_t activeCh = WiFi.channel();
  if (activeCh == 0) {
    activeCh = (bridgeCfg.wifi_mode == MODE_AP || isFallbackAP)
                   ? bridgeCfg.ap_channel
                   : 11;
  }

  IPAddress staStaticIp(bridgeCfg.sta_static_ip);
  String staIpStr = "DHCP";
  if (bridgeCfg.sta_static_ip != 0) {
    IPAddress defGw(staStaticIp[0], staStaticIp[1], staStaticIp[2], 1);
    IPAddress curGw(bridgeCfg.sta_gateway);
    if (bridgeCfg.sta_gateway != 0 && curGw != defGw) {
      char ipGwBuf[40];
      snprintf(ipGwBuf, sizeof(ipGwBuf), "%s/%s",
               staStaticIp.toString().c_str(), curGw.toString().c_str());
      staIpStr = String(ipGwBuf);
    } else {
      staIpStr = staStaticIp.toString();
    }
  }

  uint16_t vccMinOut = (vccMinMv == 0xFFFF) ? vccNowMv : vccMinMv;
  uint16_t vccRipple = (vccMaxMv >= vccMinOut) ? (vccMaxMv - vccMinOut) : 0;
  int16_t pllOffKhz = phy_freq_offset;
  int16_t freqFiltKhz = TestStaFreqCalValFilter;
  int16_t freqRawKhz = (activeWifiMode == MODE_STA && !isFallbackAP)
                           ? avg_freqoffset_sta_freqcal
                           : AvgFreqOffsetInOneChk;

  uint32_t freeHeapNow = sampleEspFreeHeap();
  uint32_t minHeapOut =
      (heapMinBytes == 0xFFFFFFFFUL) ? freeHeapNow : heapMinBytes;
  uint32_t maxBlkNow = ESP.getMaxFreeBlockSize();

  client.printf(
      "+STATUS:VER=\"%s\",MAC=\"%s\",UPTIME=%lus,RESET=\"%s\",HEAP=%uB,"
      "HEAP_MIN=%uB,HEAP_BLK=%uB,DATA_"
      "CONN=%d,MODE=%s,PHY=%s,POWER=%u,RATE=%s,CH=%u,IP=\"%s\",RSSI=%d,"
      "FALLBACK=%d,"
      "BAUD=%u,CONFIG=%u%c%u,AP_SSID=\"%s\",AP_PASS=\"%s\",AP_CH=%u,STA_SSID="
      "\"%s\",STA_PASS=\"%s\",STA_IP=\"%s\",PROTO=\"UDP\",VCC=%u,VCC_BOOT=%u,"
      "VCC_MIN=%u,VCC_RIPPLE=%u,VCC_MON=%d,LOOP_MAX=%lu,ESP_ARQ=%lu,"
      "PLL_OFF=%d,FREQ_FILT=%d,FREQ_RAW=%d,NOISE=%d,"
      "MAC_OK=%lu,MAC_ACKTO=%lu,MAC_COLL=%lu,MAC_ERR=%lu,"
      "RX_OVR=%lu,STRICT=%d\r\n",
      FIRMWARE_VERSION, WiFi.macAddress().c_str(), millis() / 1000,
      resetReason.c_str(), freeHeapNow, minHeapOut, maxBlkNow,
      udpSessionActive ? 1 : 0,
      isFallbackAP ? "FALLBACK_AP"
                   : (bridgeCfg.wifi_mode == MODE_STA ? "STA" : "AP"),
      getActualPhyModeStr(), bridgeCfg.tx_power, getDataRateStr(), activeCh,
      getCurrentIP().toString().c_str(), rssi, isFallbackAP ? 1 : 0,
      currentBaudRate, currentDataBits, currentParity, currentStopBits,
      bridgeCfg.ap_ssid, bridgeCfg.ap_password, bridgeCfg.ap_channel,
      bridgeCfg.sta_ssid, bridgeCfg.sta_password, staIpStr.c_str(), vccNowMv,
      vccBootMv, vccMinOut, vccRipple, vccMonitorEnabled ? 1 : 0, loopMaxUs,
      espArqRetries, (int)pllOffKhz, (int)freqFiltKhz, (int)freqRawKhz,
      noiseDbm, (unsigned long)macTxOk, (unsigned long)macAckTo,
      (unsigned long)macColl, (unsigned long)macTxErr,
      (unsigned long)espUartRxOverruns, strictModeActive ? 1 : 0);
}

static bool parseStrictLong(const char *s, int base, long &out) {
  if (!s || s[0] == '\0')
    return false;
  char *endp = nullptr;
  long v = strtol(s, &endp, base);
  if (!endp || endp == s || *endp != '\0')
    return false;
  out = v;
  return true;
}

void processControlCommand(const char *line) {
  if (!controlClient || !controlClient.connected())
    return;

  while (*line == ' ' || *line == '\t')
    line++;
  if (*line == '\0')
    return;

  if (strcasecmp(line, "PING") == 0 || strcasecmp(line, "ACK") == 0) {
    controlClient.print("PONG\r\n");
    return;
  }

  if (strcasecmp(line, "VER") == 0 || strcasecmp(line, "VERSION") == 0) {
    controlClient.printf("OK VER %s\r\n", FIRMWARE_VERSION);
    return;
  }

  if (strcasecmp(line, "QUERY") == 0 || strcasecmp(line, "STATUS") == 0) {
    sendStatus(controlClient);
    return;
  }

  if (strncasecmp(line, "VCC_MON", 7) == 0 &&
      (line[7] == '\0' || isspace((unsigned char)line[7]))) {
    char arg[16] = {0};
    char extra[16] = {0};
    if (sscanf(line + 7, "%15s %15s", arg, extra) == 1) {
      if (strcmp(arg, "0") == 0 || strcasecmp(arg, "OFF") == 0) {
        vccMonitorEnabled = false;
        controlClient.print("OK VCC_MON 0\r\n");
        return;
      }
      if (strcmp(arg, "1") == 0 || strcasecmp(arg, "ON") == 0) {
        vccMonitorEnabled = true;
        lastVccSampleMs = 0;
        controlClient.print("OK VCC_MON 1\r\n");
        return;
      }
    }
    controlClient.print("ERR INVALID_VCC_MON\r\n");
    return;
  }

  if (strcasecmp(line, "SCAN_WIFI") == 0 || strcasecmp(line, "SCAN") == 0) {
    if (ctrlScanPending) {
      return;
    }
    if (fallbackScanActive) {
      fallbackScanActive = false;
      WiFi.scanDelete();
      if (isFallbackAP && (WiFi.getMode() & WIFI_STA) != 0) {
        WiFi.enableSTA(false);
      }
    }
    ctrlScanPrevMode = WiFi.getMode();
    if ((ctrlScanPrevMode & WIFI_STA) == 0) {
      WiFi.enableSTA(true);
    }
    WiFi.scanDelete();
    int res = WiFi.scanNetworks(true, true);
    if (res >= 0) {
      finishCtrlWifiScan(res);
    } else if (res == -1) {
      ctrlScanPending = true;
      ctrlScanStartMs = millis();
    } else {
      finishCtrlWifiScan(-1);
    }
    return;
  }

  if (strncasecmp(line, "SET_LIVE_RF", 11) == 0 ||
      strncasecmp(line, "SET_RATE", 8) == 0) {
    const char *args =
        (strncasecmp(line, "SET_LIVE_RF", 11) == 0) ? (line + 11) : (line + 8);
    char tok1[16] = {0};
    char tok2[16] = {0};
    char tok3[16] = {0};
    int parsed = sscanf(args, "%15s %15s %15s", tok1, tok2, tok3);
    if (parsed < 1 || tok1[0] == '\0') {
      controlClient.print("ERR INVALID_PARAMS\r\n");
      return;
    }

    uint8_t livePhy = getActiveLivePhyMode();
    uint8_t newRate = bridgeCfg.data_rate;
    if (strcasecmp(tok1, "KEEP") != 0 && strcmp(tok1, "-") != 0) {
      if (!parseDataRateStr(tok1, newRate)) {
        controlClient.print("ERR INVALID_RATE\r\n");
        return;
      }
      if (!isRateCompatibleWithPhy(livePhy, newRate)) {
        controlClient.printf("ERR RATE_MISMATCH_PHY ACTIVE_PHY=%s\r\n",
                             phyModeToStr(livePhy));
        return;
      }
    }

    uint8_t newPwr = bridgeCfg.tx_power;
    bool doSave = false;
    if (parsed >= 2 && tok2[0] != '\0') {
      if (strcasecmp(tok2, "SAVE") == 0) {
        doSave = true;
      } else if (strcasecmp(tok2, "KEEP") != 0 && strcmp(tok2, "-") != 0) {
        char *endp = nullptr;
        long pVal = strtol(tok2, &endp, 10);
        if (!endp || *endp != '\0' || pVal < 0 || pVal > 82) {
          controlClient.print("ERR INVALID_POWER\r\n");
          return;
        }
        newPwr = (uint8_t)pVal;
      }
    }
    if (parsed >= 3 && strcasecmp(tok3, "SAVE") == 0) {
      doSave = true;
    }

    bridgeCfg.data_rate = newRate;
    bridgeCfg.tx_power = newPwr;
    applyRateAndPowerLive();
    if (doSave) {
      saveConfig();
    }
    controlClient.printf("OK LIVE_RF PHY=%s,POWER=%u,RATE=%s,SAVED=%d\r\n",
                         getActualPhyModeStr(), bridgeCfg.tx_power,
                         getDataRateStr(), doSave ? 1 : 0);
    return;
  }

  if (strncasecmp(line, "SET_PHY", 7) == 0 &&
      (line[7] == '\0' || isspace((unsigned char)line[7]))) {
    char phyStr[16] = {0};
    char pwrStr[16] = {0};
    char rateStr[16] = {0};
    char extraStr[16] = {0};
    int parsed = sscanf(line + 7, "%15s %15s %15s %15s", phyStr, pwrStr,
                        rateStr, extraStr);
    if (parsed < 1 || parsed > 3) {
      controlClient.print("ERR INVALID_PARAMS\r\n");
      return;
    }
    uint8_t newPhy = bridgeCfg.phy_mode;
    if (strcasecmp(phyStr, "11B") == 0 || strcasecmp(phyStr, "B") == 0) {
      newPhy = PHY_11B;
    } else if (strcasecmp(phyStr, "11G") == 0 ||
               strcasecmp(phyStr, "G") == 0) {
      newPhy = PHY_11G;
    } else if (strcasecmp(phyStr, "11N") == 0 ||
               strcasecmp(phyStr, "N") == 0) {
      newPhy = PHY_11N;
    } else {
      controlClient.print("ERR INVALID_PHY\r\n");
      return;
    }
    uint8_t newPwr = bridgeCfg.tx_power;
    if (parsed >= 2) {
      long pwr = -1;
      if (!parseStrictLong(pwrStr, 10, pwr) || pwr < 0 || pwr > 82) {
        controlClient.print("ERR INVALID_POWER\r\n");
        return;
      }
      newPwr = (uint8_t)pwr;
    }
    // Validate rate compatibility against the configured target Wi-Fi mode (not
    // isFallbackAP), so configuring STA + 11N/MCS while in Fallback AP recovery
    // succeeds cleanly while live SoftAP radio remains clamped to 11G until reboot.
    uint8_t targetEffPhy =
        (bridgeCfg.wifi_mode == MODE_AP && newPhy == PHY_11N)
            ? PHY_11G
            : newPhy;
    uint8_t newRate = bridgeCfg.data_rate;
    if (parsed >= 3 && rateStr[0] != '\0') {
      uint8_t rateCode = 0;
      if (!parseDataRateStr(rateStr, rateCode)) {
        controlClient.print("ERR INVALID_RATE\r\n");
        return;
      }
      if (!isRateCompatibleWithPhy(targetEffPhy, rateCode)) {
        controlClient.print("ERR RATE_MISMATCH_PHY\r\n");
        return;
      }
      newRate = rateCode;
    } else if (!isRateCompatibleWithPhy(targetEffPhy, newRate)) {
      newRate = 0; // Reset incompatible legacy rate to AUTO
    }
    bridgeCfg.phy_mode = newPhy;
    bridgeCfg.tx_power = newPwr;
    bridgeCfg.data_rate = newRate;

    // Defer live radio PHY/rate reconfiguration when either:
    //  1) A Wi-Fi mode switch (STA <-> AP) is already staged pending reboot, OR
    //  2) ESP is actively associated in STA mode and the hardware PHY mode is changing
    //     (e.g. 11N -> 11G/11B). Calling wifi_set_phy_mode() on an active STA link
    //     immediately resets/drops the STA association before OK PHY=... / SAVE /
    //     RESTART can complete (BUG-R5-01).
    bool liveIsAp = isRunningSoftApLive();
    bool targetIsAp = (bridgeCfg.wifi_mode == MODE_AP);
    bool modeSwitchPending = (liveIsAp != targetIsAp);
    phy_mode_t targetSdkPhy = PHY_MODE_11N;
    switch (targetEffPhy) {
    case PHY_11B:
      targetSdkPhy = PHY_MODE_11B;
      break;
    case PHY_11G:
      targetSdkPhy = PHY_MODE_11G;
      break;
    case PHY_11N:
    default:
      targetSdkPhy = PHY_MODE_11N;
      break;
    }
    bool staPhyChangePending =
        (!liveIsAp && !targetIsAp && wifi_get_phy_mode() != targetSdkPhy);

    if (!modeSwitchPending && !staPhyChangePending) {
      applyPhySettings();
    }
    saveConfig();
    controlClient.printf("OK PHY=%s,POWER=%u,RATE=%s\r\n",
                         phyModeToStr(targetEffPhy), bridgeCfg.tx_power,
                         getDataRateStr());
    return;
  }

  if (strncasecmp(line, "ACK6M", 5) == 0 &&
      (line[5] == '\0' || isspace((unsigned char)line[5]))) {
    char tok[16] = {0};
    char extra[16] = {0};
    long en = -1;
    if (sscanf(line + 5, "%15s %15s", tok, extra) == 1 &&
        parseStrictLong(tok, 10, en) && (en == 0 || en == 1)) {
      activeForceAck6M = (en != 0);
      applyEspMacTuning();
      controlClient.printf("OK ACK6M %d\r\n", activeForceAck6M ? 1 : 0);
      return;
    }
    controlClient.print("ERR INVALID_ACK6M\r\n");
    return;
  }

  if (strncasecmp(line, "MAC_RETRY", 9) == 0 &&
      (line[9] == '\0' || isspace((unsigned char)line[9]))) {
    char tok[16] = {0};
    char extra[16] = {0};
    long lim = -1;
    if (sscanf(line + 9, "%15s %15s", tok, extra) == 1 &&
        parseStrictLong(tok, 10, lim) && lim >= 5 && lim <= 20) {
      activeMacRetryLimit = (uint8_t)lim;
      lmacSetRetryLimit(activeMacRetryLimit);
      controlClient.printf("OK MAC_RETRY %u\r\n", activeMacRetryLimit);
      return;
    }
    controlClient.print("ERR INVALID_MAC_RETRY\r\n");
    return;
  }

  if (strncasecmp(line, "ESP_TOS", 7) == 0 &&
      (line[7] == '\0' || isspace((unsigned char)line[7]))) {
    char tok[16] = {0};
    char extra[16] = {0};
    long tosVal = -1;
    if (sscanf(line + 7, "%15s %15s", tok, extra) == 1 &&
        parseStrictLong(tok, 0, tosVal) && tosVal >= 0 && tosVal <= 255) {
      activeUdpTos = (uint8_t)tosVal;
      applyUdpVoiceQoS();
      controlClient.printf("OK ESP_TOS 0x%02X\r\n", activeUdpTos);
      return;
    }
    controlClient.print("ERR INVALID_ESP_TOS\r\n");
    return;
  }

  if (strncasecmp(line, "COALESCE_MODE", 13) == 0 &&
      (line[13] == '\0' || isspace((unsigned char)line[13]))) {
    char tok[16] = {0};
    char extra[16] = {0};
    long m = -1;
    if (sscanf(line + 13, "%15s %15s", tok, extra) == 1 &&
        parseStrictLong(tok, 10, m) && (m == 0 || m == 1)) {
      activeCoalesceMode = (uint8_t)m;
      controlClient.printf("OK COALESCE_MODE %u\r\n", activeCoalesceMode);
      return;
    }
    controlClient.print("ERR INVALID_COALESCE_MODE\r\n");
    return;
  }

  if (strncasecmp(line, "AC_TUNE", 7) == 0) {
    int ac = 2, aifs = 3, cmin = 4, cmax = 10, txop = 0;
    if (sscanf(line + 7, "%d %d %d %d %d", &ac, &aifs, &cmin, &cmax, &txop) >= 4 &&
        ac >= 0 && ac <= 3 && aifs >= 1 && aifs <= 15 &&
        cmin >= 1 && cmin <= 10 && cmax >= cmin && cmax <= 10 &&
        txop >= 0 && txop <= 4096) {
      if (ac == 2) {
        activeAcAifs = (uint8_t)aifs;
        activeAcCwMin = (uint8_t)cmin;
        activeAcCwMax = (uint8_t)cmax;
      }
      lmacSetAcParam((uint8_t)ac, (uint8_t)aifs, (uint8_t)cmin, (uint8_t)cmax, (uint16_t)txop);
      controlClient.printf("OK AC_TUNE ac=%d aifs=%d cw=%d..%d txop=%d\r\n",
                           ac, aifs, cmin, cmax, txop);
      return;
    }
    controlClient.print("ERR INVALID_AC_TUNE\r\n");
    return;
  }

  if (strncasecmp(line, "SET_WIFI_MODE", 13) == 0) {
    char modeStr[16] = {0};
    if (sscanf(line + 13, "%15s", modeStr) == 1) {
      if (strcasecmp(modeStr, "STA") == 0) {
        bridgeCfg.wifi_mode = MODE_STA;
        saveConfig();
        controlClient.print("OK MODE=STA\r\n");
        return;
      } else if (strcasecmp(modeStr, "AP") == 0) {
        bridgeCfg.wifi_mode = MODE_AP;
        saveConfig();
        controlClient.print("OK MODE=AP\r\n");
        return;
      }
    }
    controlClient.print("ERR INVALID_MODE\r\n");
    return;
  }

  if (strncasecmp(line, "SET_AP_CFG", 10) == 0) {
    char newSsid[33] = {0};
    char newPass[65] = {0};
    char chStr[10] = {0};
    const char *p = line + 10;
    p = extractToken(p, newSsid, sizeof(newSsid));
    const char *afterSsid = p;
    while (*afterSsid == ' ' || *afterSsid == '\t')
      afterSsid++;
    bool hasPassToken = (*afterSsid != '\0');
    p = extractToken(p, newPass, sizeof(newPass));
    p = extractToken(p, chStr, sizeof(chStr));

    if (newSsid[0] != '\0') {
      size_t passLen = strlen(newPass);
      if (passLen > 63 || (passLen > 0 && strcmp(newPass, "NONE") != 0 &&
                           passLen < 8)) {
        controlClient.print(
            "ERR PASS_INVALID (WPA2 requires 8..63 chars or NONE)\r\n");
        return;
      }
      strncpy(bridgeCfg.ap_ssid, newSsid, sizeof(bridgeCfg.ap_ssid) - 1);
      bridgeCfg.ap_ssid[sizeof(bridgeCfg.ap_ssid) - 1] = '\0';
      if (hasPassToken) {
        if (newPass[0] == '\0' || strcmp(newPass, "NONE") == 0) {
          bridgeCfg.ap_password[0] = '\0';
        } else {
          strncpy(bridgeCfg.ap_password, newPass,
                  sizeof(bridgeCfg.ap_password) - 1);
          bridgeCfg.ap_password[sizeof(bridgeCfg.ap_password) - 1] = '\0';
        }
      }
      if (chStr[0] != '\0') {
        int ch = atoi(chStr);
        if (ch >= 1 && ch <= 13) {
          bridgeCfg.ap_channel = (uint8_t)ch;
        }
      }
      saveConfig();
      controlClient.printf("OK AP_CFG SSID=%s,CH=%u\r\n", bridgeCfg.ap_ssid,
                           bridgeCfg.ap_channel);
      return;
    }
    controlClient.print("ERR INVALID_PARAMS\r\n");
    return;
  }

  if (strncasecmp(line, "SET_STA_CFG", 11) == 0) {
    char newSsid[33] = {0};
    char newPass[65] = {0};
    char ipStr[40] = {0};
    const char *p = line + 11;
    p = extractToken(p, newSsid, sizeof(newSsid));
    p = extractToken(p, newPass, sizeof(newPass));
    p = extractToken(p, ipStr, sizeof(ipStr));

    if (newSsid[0] != '\0') {
      if (strlen(newPass) > 63) {
        controlClient.print(
            "ERR PASS_INVALID (WPA2 max passphrase length is 63 chars)\r\n");
        return;
      }
      uint32_t nextIp = 0;
      uint32_t nextGw = 0;
      uint32_t nextSn = 0;

      if (ipStr[0] != '\0' && strcasecmp(ipStr, "DHCP") != 0) {
        char ipPart[20] = {0};
        char gwPart[20] = {0};
        const char *slash = strchr(ipStr, '/');
        if (slash != nullptr) {
          size_t ipLen = (size_t)(slash - ipStr);
          if (ipLen == 0 || ipLen >= sizeof(ipPart)) {
            controlClient.print("ERR INVALID_IP\r\n");
            return;
          }
          memcpy(ipPart, ipStr, ipLen);
          ipPart[ipLen] = '\0';
          strncpy(gwPart, slash + 1, sizeof(gwPart) - 1);
          gwPart[sizeof(gwPart) - 1] = '\0';
        } else {
          strncpy(ipPart, ipStr, sizeof(ipPart) - 1);
          ipPart[sizeof(ipPart) - 1] = '\0';
        }

        IPAddress parsedIp;
        if (!parseStrictIpv4(ipPart, parsedIp) || (uint32_t)parsedIp == 0) {
          controlClient.print("ERR INVALID_IP\r\n");
          return;
        }
        IPAddress parsedGw(parsedIp[0], parsedIp[1], parsedIp[2], 1);
        if (slash != nullptr) {
          if (!parseStrictIpv4(gwPart, parsedGw)) {
            controlClient.print("ERR INVALID_GATEWAY\r\n");
            return;
          }
        }
        nextIp = static_cast<uint32_t>(parsedIp);
        nextGw = static_cast<uint32_t>(parsedGw);
        nextSn = static_cast<uint32_t>(IPAddress(255, 255, 255, 0));
      }

      strncpy(bridgeCfg.sta_ssid, newSsid, sizeof(bridgeCfg.sta_ssid) - 1);
      bridgeCfg.sta_ssid[sizeof(bridgeCfg.sta_ssid) - 1] = '\0';
      if (newPass[0] != '\0' && strcmp(newPass, "NONE") != 0) {
        strncpy(bridgeCfg.sta_password, newPass,
                sizeof(bridgeCfg.sta_password) - 1);
        bridgeCfg.sta_password[sizeof(bridgeCfg.sta_password) - 1] = '\0';
      } else {
        bridgeCfg.sta_password[0] = '\0';
      }
      bridgeCfg.sta_static_ip = nextIp;
      bridgeCfg.sta_gateway = nextGw;
      bridgeCfg.sta_subnet = nextSn;
      saveConfig();
      controlClient.printf("OK STA_CFG SSID=%s\r\n", bridgeCfg.sta_ssid);
      return;
    }
    controlClient.print("ERR INVALID_PARAMS\r\n");
    return;
  }

  if (strcasecmp(line, "SAVE_CONFIG") == 0) {
    saveConfig();
    controlClient.print("OK CONFIG_SAVED\r\n");
    return;
  }

  if (strcasecmp(line, "FACTORY_RESET") == 0) {
    setDefaultConfig();
    saveConfig();
    controlClient.print("OK FACTORY_RESET\r\n");
    controlClient.flush();
    restartScheduled = true;
    restartDelayMs = 100;
    restartTimer = millis();
    return;
  }

  if (strcasecmp(line, "ERASE_EEPROM") == 0 ||
      strcasecmp(line, "CLEAR_EEPROM") == 0) {
    eraseEEPROM();
    controlClient.print("OK EEPROM_ERASED\r\n");
    controlClient.flush();
    restartScheduled = true;
    restartDelayMs = 100;
    restartTimer = millis();
    return;
  }

  if (strcasecmp(line, "FLUSH") == 0) {
    // 1. Purge software UART TX ring buffer & finalize any pending baud switch
    uartTxHead = 0;
    uartTxTail = 0;
    uartTxCount = 0;
    if (baudSwitchPending) {
      baudSwitchPurgeRxAfter = false;
      finishPendingBaudSwitchNow();
      uartSetApplied = false;
    }

    // 2. Purge hardware UART RX FIFO, coalescing state, and active TX slots
    purgeUartRxPath();

    // 3. Purge RX reorder buffer & reset gap aging
    for (int i = 0; i < RX_REORDER_SLOTS; i++) {
      rxReorderBuf[i].active = false;
    }
    rxReorderGapStartMs = 0;
    rxReorderGapSeq = rxExpectedSeq;

    controlClient.print("OK FLUSHED\r\n");
    controlClient.flush();
    return;
  }

  if (strcasecmp(line, "CANCEL_RESTART") == 0) {
    if (restartScheduled) {
      restartScheduled = false;
      restartDelayMs = 100;
      controlClient.print("OK RESTART_CANCELLED\r\n");
    } else {
      controlClient.print("OK NO_RESTART_PENDING\r\n");
    }
    controlClient.flush();
    return;
  }

  if (strcasecmp(line, "RESTART") == 0 || strcasecmp(line, "RESET") == 0 ||
      strncasecmp(line, "RESTART ", 8) == 0 ||
      strncasecmp(line, "RESET ", 6) == 0) {
    unsigned long delaySec = 0;
    const char *p = nullptr;
    if (strncasecmp(line, "RESTART ", 8) == 0) {
      p = line + 8;
    } else if (strncasecmp(line, "RESET ", 6) == 0) {
      p = line + 6;
    }
    if (p) {
      while (*p == ' ' || *p == '\t')
        p++;
      if (*p != '\0') {
        if (*p < '0' || *p > '9') {
          controlClient.print("ERR RESTART_DELAY_INVALID\r\n");
          controlClient.flush();
          return;
        }
        char *endPtr = nullptr;
        unsigned long parsed = strtoul(p, &endPtr, 10);
        while (endPtr && (*endPtr == ' ' || *endPtr == '\t'))
          endPtr++;
        if (endPtr == p || (endPtr && *endPtr != '\0') || parsed > 30UL) {
          controlClient.print("ERR RESTART_DELAY_INVALID\r\n");
          controlClient.flush();
          return;
        }
        delaySec = parsed;
      }
    }
    if (delaySec > 0) {
      restartDelayMs = delaySec * 1000UL;
      controlClient.printf("OK RESTARTING IN %luS\r\n", delaySec);
    } else {
      restartDelayMs = 100;
      controlClient.print("OK RESTARTING\r\n");
    }
    controlClient.flush();
    Serial.flush();
    restartScheduled = true;
    restartTimer = millis();
    return;
  }

  if (strncasecmp(line, "OTA_START", 9) == 0 ||
      strncasecmp(line, "OTA ", 4) == 0) {
    const char *p =
        (strncasecmp(line, "OTA_START", 9) == 0) ? (line + 9) : (line + 4);
    while (*p == ' ' || *p == '\t')
      p++;
    if (*p < '0' || *p > '9') {
      controlClient.print("ERR OTA_SIZE_INVALID\r\n");
      return;
    }
    char *endPtr = nullptr;
    unsigned long parsedSize = strtoul(p, &endPtr, 10);
    // Reject trailing non-whitespace garbage immediately after digits (e.g. "OTA_START 2*)abc")
    if (endPtr == p ||
        (*endPtr != '\0' && *endPtr != ' ' && *endPtr != '\t')) {
      controlClient.print("ERR OTA_SIZE_INVALID\r\n");
      return;
    }
    uint32_t fsize = (uint32_t)parsedSize;
    bool wipeFlag = false;
    while (*endPtr == ' ' || *endPtr == '\t')
      endPtr++;
    if (*endPtr != '\0') {
      if (strncasecmp(endPtr, "WIPE", 4) == 0 &&
          (endPtr[4] == '\0' || endPtr[4] == ' ' || endPtr[4] == '\t')) {
        wipeFlag = true;
      } else {
        controlClient.print("ERR OTA_ARGS_INVALID\r\n");
        return;
      }
    }
    uint32_t maxSpace = (ESP.getFreeSketchSpace() > 0x1000)
                            ? (ESP.getFreeSketchSpace() - 0x1000)
                            : 0;
    if (fsize == 0 || fsize > maxSpace) {
      controlClient.printf("ERR OTA_SIZE_INVALID max=%u\r\n", maxSpace);
      return;
    }

    // Pause UDP session during OTA flash writes
    udpSessionActive = false;
    strictModeActive = false;
    lastStrictAbortReason = 0;
    resetUdpSessionState();

    if (!Update.begin(fsize, U_FLASH)) {
      controlClient.printf("ERR OTA_BEGIN_FAILED error=%d\r\n",
                           Update.getError());
      return;
    }

    restartScheduled = false;
    restartDelayMs = 100;
    isOtaMode = true;
    otaWipeEeprom = wipeFlag;
    otaTotalBytes = fsize;
    otaWrittenBytes = 0;
    otaLastDataTime = millis();
    controlClient.printf("OK OTA_READY max=%u\r\n", maxSpace);
    return;
  }

  if (strcasecmp(line, "OTA_ABORT") == 0) {
    abortOtaIfActive();
    controlClient.print("OK OTA_ABORTED\r\n");
    return;
  }

  controlClient.print("ERR UNKNOWN_COMMAND\r\n");
}

void handleControlClient() {
  // 1. Unconditional disconnect & orphan-OTA cleanup FIRST.
  // NOTE: In ESP8266 Arduino Core WiFiClient, `operator bool()` returns `connected()`,
  // so `if (controlClient && !controlClient.connected())` was dead code (always false)!
  // Running this BEFORE `controlServer.hasClient()` also ensures a newly reconnecting
  // client after an aborted OTA is accepted immediately instead of rejected forever.
  if (!controlClient || !controlClient.connected()) {
    if (isOtaMode || ctrlScanPending || controlClientWasConnected) {
      abortOtaIfActive();
      if (ctrlScanPending) {
        WiFi.scanDelete();
        if (ctrlScanPrevMode == WIFI_AP) {
          WiFi.enableSTA(false);
        }
        ctrlScanPending = false;
      }
      controlClient.stop();
      controlClientWasConnected = false;
      ctrlBufIndex = 0;
      ctrlLineOverflow = false;
    }
  }

  // 2. Unconditional 10-second OTA stall watchdog (recovers half-open sockets over dead Wi-Fi)
  if (isOtaMode && (millis() - otaLastDataTime > 10000)) {
    abortOtaIfActive();
    if (controlClient && controlClient.connected()) {
      controlClient.print("ERR OTA_TIMEOUT\r\n");
    }
    return;
  }

  if (controlServer.hasClient()) {
    if (isOtaMode) {
      WiFiClient rejectClient = controlServer.accept();
      rejectClient.stop();
    } else {
      WiFiClient newClient = controlServer.accept();
      if (controlClient && controlClient.connected()) {
        controlClient.stop();
      }
      if (ctrlScanPending) {
        WiFi.scanDelete();
        if (ctrlScanPrevMode == WIFI_AP) {
          WiFi.enableSTA(false);
        }
        ctrlScanPending = false;
      }
      controlClient = newClient;
      controlClient.setNoDelay(true);
      controlClientWasConnected = true;
      if (isFallbackAP) {
        unsigned long tNow = millis();
        lastFallbackActivityMs = tNow ? tNow : 1UL;
      }
      ctrlBufIndex = 0;
      ctrlLineOverflow = false;
      sendStatus(controlClient);
    }
  }

  if (ctrlScanPending) {
    int scanRes = WiFi.scanComplete();
    if (scanRes >= 0) {
      finishCtrlWifiScan(scanRes);
    } else if (scanRes < -1 || (millis() - ctrlScanStartMs > 10000)) {
      finishCtrlWifiScan(-1);
    }
  }

  if (isOtaMode && controlClient && controlClient.connected()) {
    while (isOtaMode && controlClient.available() > 0) {
      otaLastDataTime = millis();
      uint8_t otaBuf[512];
      size_t avail = controlClient.available();
      size_t toRead = (avail > sizeof(otaBuf)) ? sizeof(otaBuf) : avail;
      size_t remaining = otaTotalBytes - otaWrittenBytes;
      if (toRead > remaining) {
        toRead = remaining;
      }
      int bytesRead = controlClient.read(otaBuf, toRead);
      if (bytesRead > 0) {
        size_t written = Update.write(otaBuf, bytesRead);
        if (written != (size_t)bytesRead) {
          Update.end(false);
          isOtaMode = false;
          otaWipeEeprom = false;
          controlClient.printf("ERR OTA_WRITE_FAILED error=%d\r\n",
                               Update.getError());
          return;
        }
        otaWrittenBytes += bytesRead;
        ESP.wdtFeed();
        delay(0);

        if (otaWrittenBytes >= otaTotalBytes) {
          if (Update.end(true)) {
            if (otaWipeEeprom) {
              eraseEEPROM();
            }
            otaWipeEeprom = false;
            controlClient.print("OK OTA_COMPLETE\r\n");
            controlClient.flush();
            isOtaMode = false;
            restartScheduled = true;
            restartDelayMs = 100;
            restartTimer = millis();
            return;
          } else {
            controlClient.printf("ERR OTA_VERIFY_FAILED error=%d\r\n",
                                 Update.getError());
            isOtaMode = false;
            otaWipeEeprom = false;
            return;
          }
        }
      }
    }
    return;
  }

  if (controlClient && controlClient.connected()) {
    while (controlClient.available() > 0) {
      if (isFallbackAP) {
        unsigned long tNow = millis();
        lastFallbackActivityMs = tNow ? tNow : 1UL;
      }
      char c = (char)controlClient.read();
      if (c == '\r')
        continue;
      if (c == '\n') {
        if (ctrlLineOverflow) {
          ctrlLineOverflow = false;
          ctrlBufIndex = 0;
          controlClient.print("ERR LINE_TOO_LONG\r\n");
        } else {
          ctrlBuffer[ctrlBufIndex] = '\0';
          processControlCommand(ctrlBuffer);
          ctrlBufIndex = 0;
          if (isOtaMode || !controlClient || !controlClient.connected()) {
            break;
          }
        }
      } else {
        if (!ctrlLineOverflow) {
          if (ctrlBufIndex < CTRL_LINE_BUF_SIZE - 1) {
            ctrlBuffer[ctrlBufIndex++] = c;
          } else {
            ctrlLineOverflow = true;
            ctrlBufIndex = 0;
          }
        }
      }
    }
  }
}

// ============================================================================
// 8. UDP DEVICE DISCOVERY RESPONDER (PORT 2424)
// ============================================================================
void handleDiscoveryUDP() {
  int packetSize = discoveryUDP.parsePacket();
  if (packetSize > 0) {
    char packetBuffer[64];
    int len = discoveryUDP.read(packetBuffer, sizeof(packetBuffer) - 1);
    if (len > 0) {
      packetBuffer[len] = '\0';
      if (strstr(packetBuffer, "DISCOVER_ESP_BRIDGE")) {
        char reply[140];
        snprintf(reply, sizeof(reply),
                 "+ESP_BRIDGE:IP=%s,MAC=%s,VER=%s,MODE=%s,PHY=%s,POWER=%u,"
                 "PROTO=UDP\r\n",
                 getCurrentIP().toString().c_str(), WiFi.macAddress().c_str(),
                 FIRMWARE_VERSION,
                 isFallbackAP
                     ? "FALLBACK_AP"
                     : (bridgeCfg.wifi_mode == MODE_STA ? "STA" : "AP"),
                 getActualPhyModeStr(), bridgeCfg.tx_power);
        discoveryUDP.beginPacket(discoveryUDP.remoteIP(),
                                 discoveryUDP.remotePort());
        discoveryUDP.write(reply);
        discoveryUDP.endPacket();
      }
    }
  }
}

// ============================================================================
// 9. SETUP & MAIN LOOP
// ============================================================================
void setup() {
  Serial.setRxBufferSize(UART_RX_BUF_SIZE);
  applySerialConfig();

  if (USE_LED_INDICATOR) {
    pinMode(LED_PIN, OUTPUT);
    digitalWrite(LED_PIN, HIGH);
  }

  loadConfig();
  initWiFi();

  // Start ULL-RUDP Data Server on UDP Port 23
  dataUDP.begin(DATA_PORT);

  // Start Admin & OTA Server on TCP Port 24
  controlServer.begin();
  controlServer.setNoDelay(true);

  // Start Discovery UDP responder on UDP Port 2424
  discoveryUDP.begin(DISCOVERY_PORT);

  // Apply tuned UDP IP_TOS (default 0x00 / AC_BE with tuned EDCA)
  applyUdpVoiceQoS();

  // Sample baseline 3.3V power rail voltage and free heap watermark at boot
  sampleVccRail(true);
  lastVccSampleMs = millis();
  heapMinBytes = 0xFFFFFFFFUL;
  sampleEspFreeHeap();
  lastHeapSampleMs = lastVccSampleMs;
}

void loop() {
  unsigned long loopStartUs = micros();

  // 1. Process ULL-RUDP Real-Time Data & Fast Control Channel (UDP Port 23)
  if (!isOtaMode) {
    handleUdpData();
  }

  // 2. Process Admin & OTA Control Channel (TCP Port 24)
  handleControlClient();

  // 3. Process Device Discovery Beacon (UDP Port 2424)
  if (!isOtaMode) {
    handleDiscoveryUDP();
  }

  // 3b. Idle-gap 3.3V power rail health sampling (2 Hz while idle, never
  // mid-burst)
  if (vccMonitorEnabled && !isOtaMode && !ackPending && !baudSwitchPending &&
      uartTxCount == 0 && Serial.available() == 0) {
    unsigned long nowMs = millis();
    if (lastVccSampleMs == 0 || (nowMs - lastVccSampleMs >= 500)) {
      lastVccSampleMs = nowMs;
      sampleVccRail(false);
    }
  }

  // 3c. Periodic free-heap low-watermark sampling (10 Hz, O(1) RAM read,
  // zero RF/ADC pause — captures brief RAM dips between PKT_PING intervals)
  {
    unsigned long nowMs = millis();
    if (lastHeapSampleMs == 0 || (nowMs - lastHeapSampleMs >= 100)) {
      lastHeapSampleMs = nowMs;
      sampleEspFreeHeap();
    }
  }

  // 4. Handle clean teardown and delayed restart (RF_PRE_INIT() triggers full
  // RF/VDD33 calibration on reboot; never interrupt an active OTA flash write)
  if (restartScheduled && !isOtaMode &&
      (millis() - restartTimer >= restartDelayMs)) {
    dataUDP.stop();
    discoveryUDP.stop();
    if (controlClient && controlClient.connected()) {
      controlClient.flush();
      controlClient.stop();
    }
    controlServer.close();
    WiFi.disconnect(true);
    delay(10);
    ESP.restart();
  }

  // Guard against SDK re-enabling MODEM_SLEEP after association or scan events
  enforceNoSleep();

  // 5. Runtime Wi-Fi Disconnect Watchdog & Autonomous Station Recovery
  static unsigned long staDisconnectStart = 0;
  static unsigned long staLastRetryMs = 0;
  static unsigned long lastStaCheck = 0;
  static unsigned long lastFallbackProbe = 0;
  static bool fallbackProbeInited = false;
  static unsigned long fallbackProbeInterval = 10000;

  if (activeWifiMode == MODE_STA) {
    unsigned long now = millis();
    if (!isFallbackAP) {
      fallbackProbeInited = false;
      fallbackScanActive = false;
      if (now - lastStaCheck >= 500) {
        lastStaCheck = now;
        if (WiFi.status() == WL_CONNECTED) {
          if (staDisconnectStart != 0) {
            // Re-apply fixed data rate & MAC tuning after STA re-association succeeded
            applyRateAndPowerLive();
            enforceNoSleep();
          }
          staDisconnectStart = 0;
          staLastRetryMs = 0;
          fallbackProbeInterval = 10000;
        } else {
          if (staDisconnectStart == 0) {
            staDisconnectStart = now;
            staLastRetryMs = now;
            // Temporarily clear fixed-rate lock so STA re-association handshakes succeed cleanly
            clearFixedRateForAssoc();
          } else if (now - staDisconnectStart >= 25000) {
            // Enter Fallback SoftAP after 25 s so SoftAP stays quickly accessible;
            // periodic fallback scanning (every 10 s, capped at 20 s) catches the AP when it returns.
            abortOtaIfActive();
            if (controlClient)
              controlClient.stop();
            controlClientWasConnected = false;

            WiFi.setAutoReconnect(false);
            WiFi.disconnect(true);
            delay(50);
            startSoftAP(true);
            rebindNetworkServers();
            staDisconnectStart = 0;
            staLastRetryMs = 0;
            lastFallbackActivityMs = 0;
            lastFallbackProbe = millis();
            fallbackProbeInited = true;
            fallbackProbeInterval = 10000;
          } else if (now - staLastRetryMs >= 8000) {
            // Kick a fresh WiFi.begin() every 8 s in case the AP restarted on a new channel/BSSID
            staLastRetryMs = now;
            WiFi.disconnect(false);
            delay(40);
            WiFi.begin(bridgeCfg.sta_ssid, bridgeCfg.sta_password);
          }
        }
      }
    } else {
      if (!fallbackProbeInited) {
        // Avoid triggering an immediate scan on the very first loop() tick after boot timeout
        lastFallbackProbe = now;
        fallbackProbeInited = true;
      }
      if (lastFallbackActivityMs != 0 &&
          (now - lastFallbackActivityMs) >= 15000UL) {
        lastFallbackActivityMs = 0;
      }
      bool recentFallbackTraffic = (lastFallbackActivityMs != 0);
      bool apInUse = udpSessionActive || isOtaMode || restartScheduled ||
                     (controlClient && controlClient.connected()) ||
                     recentFallbackTraffic;
      unsigned long effectiveProbeInterval =
          (WiFi.softAPgetStationNum() > 0 && fallbackProbeInterval < 15000UL)
              ? 15000UL
              : fallbackProbeInterval;
      if (!ctrlScanPending && !fallbackScanActive && !apInUse &&
          (now - lastFallbackProbe >= effectiveProbeInterval)) {
        lastFallbackProbe = now;
        if ((WiFi.getMode() & WIFI_STA) == 0) {
          WiFi.enableSTA(true);
          delay(80); // Allow NONOSDK AP->AP_STA transition to settle before async scan
        }
        clearFixedRateForAssoc();
        WiFi.scanDelete();
        // Directed active probe specifically for bridgeCfg.sta_ssid (show_hidden=true)
        // reliably detects Windows PC Mobile Hotspot & hidden APs even in WIFI_AP_STA mode.
        uint8_t *targetSsidPtr =
            (bridgeCfg.sta_ssid[0] != '\0')
                ? reinterpret_cast<uint8_t *>(bridgeCfg.sta_ssid)
                : nullptr;
        int startRes = WiFi.scanNetworks(true, true, 0, targetSsidPtr);
        if (startRes == -1 || startRes >= 0) {
          fallbackScanActive = true;
          fallbackScanStartMs = millis();
        } else {
          applyRateAndPowerLive();
          if (WiFi.getMode() != WIFI_AP) {
            WiFi.enableSTA(false);
          }
        }
      } else if (!ctrlScanPending && fallbackScanActive) {
        int scanStatus = WiFi.scanComplete();
        // Read fresh millis() AFTER scan start so delay(80) never underflows (now - fallbackScanStartMs)!
        unsigned long scanNow = millis();
        if (scanStatus == -1 && (scanNow - fallbackScanStartMs > 10000UL)) {
          // 10-second scan stall watchdog: recover AP-only mode & fixed rate
          scanStatus = -2;
        }
        if (scanStatus >= 0) {
          fallbackScanActive = false;
          bool routerFound = false;
          for (int i = 0; i < scanStatus; ++i) {
            if (WiFi.SSID(i) == bridgeCfg.sta_ssid) {
              routerFound = true;
              break;
            }
          }
          WiFi.scanDelete();
          if (routerFound && !apInUse) {
            if (initWiFi()) {
              rebindNetworkServers();
              fallbackProbeInterval = 10000;
            } else {
              rebindNetworkServers();
              // Cap recovery backoff at 20 s (never 120 s lockout!)
              fallbackProbeInterval =
                  (fallbackProbeInterval < 20000) ? (fallbackProbeInterval + 5000)
                                                  : 20000;
              lastFallbackProbe = millis();
            }
          } else {
            if (isFallbackAP && (WiFi.getMode() & WIFI_STA) != 0) {
              WiFi.enableSTA(false);
            }
            applyRateAndPowerLive();
          }
        } else if (scanStatus < -1) {
          fallbackScanActive = false;
          WiFi.scanDelete();
          if (isFallbackAP && (WiFi.getMode() & WIFI_STA) != 0) {
            WiFi.enableSTA(false);
          }
          applyRateAndPowerLive();
        }
      }
    }
  }

  // 6. Ultra-Lean LED Manager
  if (USE_LED_INDICATOR) {
    unsigned long now = millis();
    if (now - lastLedBlink >= ledPeriod) {
      lastLedBlink = now;

      if (isOtaMode) {
        ledState = !ledState;
        digitalWrite(LED_PIN, ledState ? LOW : HIGH);
        ledPeriod = 50;
      } else if (udpSessionActive ||
                 (controlClient && controlClient.connected())) {
        digitalWrite(LED_PIN,
                     LOW); // Solid ON when UDP session or control is active
        ledPeriod = 250;
      } else if (isFallbackAP) {
        ledStep = (ledStep + 1) & 0x03;
        if (ledStep == 0 || ledStep == 2) {
          digitalWrite(LED_PIN, LOW);
          ledPeriod = 60;
        } else if (ledStep == 1) {
          digitalWrite(LED_PIN, HIGH);
          ledPeriod = 100;
        } else {
          digitalWrite(LED_PIN, HIGH);
          ledPeriod = 900;
        }
      } else {
        ledState = !ledState;
        digitalWrite(LED_PIN, ledState ? LOW : HIGH);
        ledPeriod = (bridgeCfg.wifi_mode == MODE_AP)
                        ? 1000
                        : (WiFi.status() == WL_CONNECTED ? 500 : 150);
      }
    }
  }

  unsigned long loopDurUs = micros() - loopStartUs;
  if (loopDurUs > loopMaxUs) {
    loopMaxUs = loopDurUs;
  }

  yield();
}
