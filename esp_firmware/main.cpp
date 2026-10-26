#include <Arduino.h>
#include <EEPROM.h>
#include <ESP8266WiFi.h>
#include <Updater.h>
#include <WiFiUdp.h>
#include <user_interface.h>

/*
 ==============================================================================
  ESP-01S Dual-Port High-Performance WiFi-to-Serial Bridge

  Architecture:
  - Port 23 (Raw Data Stream):
      Pure raw transparent socket directly connected to hardware UART0 (GPIO1 TX
      / GPIO3 RX). Zero byte parsing, zero Telnet overhead, zero byte escaping.
  - Port 24 (Control Channel):
      Ultra-lightweight text command interface for:
        1. Dynamic baud rate, data bits, parity, stop bits configuration
        2. Keep-alive ping/pong heartbeat (connection monitoring)
        3. Remote ESP restart/reboot
        4. Boot and readiness status reports
        5. Wi-Fi mode (SoftAP / STA) and PHY (802.11b/g/n / TX power)
 configuration
  - UDP Port 2424 (Device Discovery):
      Broadcast discovery responder for zero-config discovery in STA / AP modes.
 ==============================================================================
*/

// ============================================================================
// 1. CONFIGURATION & EEPROM STRUCT
// ============================================================================
#define EEPROM_SIZE 512
#define CONFIG_MAGIC                                                           \
  0x45535035 // "ESP5" - incremented to guarantee clean reset of corrupt EEPROM

#define MODE_AP 0
#define MODE_STA 1

#define PHY_11B 1
#define PHY_11G 2
#define PHY_11N 3

#define DATA_PORT 23        // Raw Serial Data Port
#define CONTROL_PORT 24     // Control / Command Port
#define DISCOVERY_PORT 2424 // UDP Device Discovery Port

#define FIRMWARE_VERSION "4.6"

// Query physical runtime 802.11 PHY mode directly from Espressif SDK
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

// Default Serial Configuration on Boot
#define DEFAULT_BAUDRATE 9600
#define DEFAULT_DATABITS 8 // 5, 6, 7, 8
#define DEFAULT_PARITY 'N' // 'N', 'E', 'O'
#define DEFAULT_STOPBITS 1 // 1, 2

// ESP-01S onboard blue LED (GPIO2, active LOW).
#define USE_LED_INDICATOR true
#define LED_PIN 2

// Buffer sizes
#define BUFFER_SIZE 1024
#define CTRL_LINE_BUF_SIZE 128

// UART-to-TCP micro-coalescing burst threshold (bytes)
#define COALESCE_BURST_BYTES 64

struct BridgeConfig {
  uint32_t magic;         // 0x45535035 validation marker
  uint8_t wifi_mode;      // 0 = SoftAP, 1 = STA
  uint8_t phy_mode;       // 1 = 11B, 2 = 11G, 3 = 11N (default: 3)
  uint8_t tx_power;       // 0 to 82 (82 = 20.5 dBm max)
  uint8_t ap_channel;     // 1 to 13 (default: 11)
  char ap_ssid[33];       // SoftAP SSID
  char ap_password[65];   // SoftAP Password
  char sta_ssid[33];      // Target Station SSID
  char sta_password[65];  // Target Station Password
  uint32_t sta_static_ip; // 0 = DHCP, or static IP
  uint32_t sta_gateway;   // Static Gateway
  uint32_t sta_subnet;    // Static Subnet (default 255.255.255.0)
};

// ============================================================================
// 2. GLOBAL STATE
// ============================================================================
BridgeConfig bridgeCfg;
bool isFallbackAP = false;

const IPAddress apIP(192, 168, 4, 1);
// Gateway 0.0.0.0 => the DHCP server does NOT offer a ROUTER option in SoftAP.
// Windows then treats this Wi-Fi as a local-only link and never routes
// internet traffic (updates, connectivity probes, app retries) to the ESP.
const IPAddress apGateway(0, 0, 0, 0);
const IPAddress apSubnet(255, 255, 255, 0);

WiFiServer dataServer(DATA_PORT);
WiFiServer controlServer(CONTROL_PORT);
WiFiUDP discoveryUDP;

WiFiClient dataClient;
WiFiClient controlClient;

// Current Serial Port Settings
uint32_t currentBaudRate = DEFAULT_BAUDRATE;
uint8_t currentDataBits = DEFAULT_DATABITS;
char currentParity = DEFAULT_PARITY;
uint8_t currentStopBits = DEFAULT_STOPBITS;

// Static transfer buffers to prevent stack overflow on ESP8266 (4KB stack
// limit)
static uint8_t tcpToUartBuf[BUFFER_SIZE];
static uint8_t uartToTcpBuf[BUFFER_SIZE];

// Control line buffer
char ctrlBuffer[CTRL_LINE_BUF_SIZE];
size_t ctrlBufIndex = 0;

// LED Blink state
unsigned long lastLedBlink = 0;
uint16_t ledPeriod = 500;
uint8_t ledStep = 0;
bool ledState = false;

// Scheduled restart flag
bool restartScheduled = false;
unsigned long restartTimer = 0;

// Track active serial configuration
static SerialConfig currentSerialConfig = SERIAL_8N1;
static bool serialInitialized = false;

// OTA Update State
bool isOtaMode = false;
uint32_t otaTotalBytes = 0;
uint32_t otaWrittenBytes = 0;
unsigned long otaLastDataTime = 0;

// ============================================================================
// 3. EEPROM CONFIGURATION HELPERS
// ============================================================================
void setDefaultConfig() {
  bridgeCfg.magic = CONFIG_MAGIC;
  bridgeCfg.wifi_mode = MODE_AP;
  bridgeCfg.phy_mode = PHY_11N;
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
  }

  // Guarantee all strings are strictly null-terminated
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
// 4. HARDWARE SERIAL CONFIGURATION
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
    } else { // 'N'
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
  } else { // 1 stop bit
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
    } else { // 'N'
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
  return SERIAL_8N1; // Safe fallback
}

inline void disableRxPullup() {
  // Explicitly disable internal pull-up on GPIO3 (UART0 RX).
  GPF(3) &= ~(1 << GPFPU);
}

void applySerialConfig() {
  SerialConfig cfg =
      computeSerialConfig(currentDataBits, currentParity, currentStopBits);
  if (!serialInitialized) {
    // Initial boot initialization only
    Serial.flush();
    Serial.begin(currentBaudRate, cfg);
    currentSerialConfig = cfg;
    serialInitialized = true;
    disableRxPullup();
    return;
  }

  // Wait for any in-flight TX FIFO/shift-register bits before changing divider
  // (returns in <1us when TX is already idle)
  Serial.flush();

  // Instantaneous hardware baud rate update (< 1 microsecond, preserves RX
  // buffers and interrupts)
  Serial.updateBaudRate(currentBaudRate);

  // Instantaneous hardware framing update (only modify framing bits 0..5 in
  // USC0(0), preserving all other UART0 control flags and RX FIFO)
  if (cfg != currentSerialConfig) {
    USC0(0) = (USC0(0) & ~0x3F) | (cfg & 0x3F);
    currentSerialConfig = cfg;
  }
  disableRxPullup();

  // NOTE: Incoming RX bytes are NEVER drained or discarded!
  // Preserving ECU response bytes across rapid multi-baud handshakes (e.g.,
  // KitTap) is essential.
}

// Helper to extract next token (handles "quoted string" or whitespace-delimited
// word)
const char *extractToken(const char *str, char *dest, size_t destSize) {
  while (*str == ' ' || *str == '\t')
    str++;
  if (*str == '\0') {
    dest[0] = '\0';
    return str;
  }
  size_t idx = 0;
  if (*str == '"') {
    str++; // skip opening quote
    while (*str != '\0' && *str != '"' && idx < destSize - 1) {
      dest[idx++] = *str++;
    }
    if (*str == '"')
      str++; // skip closing quote
  } else {
    while (*str != '\0' && *str != ' ' && *str != '\t' && *str != '\r' &&
           *str != '\n' && idx < destSize - 1) {
      dest[idx++] = *str++;
    }
  }
  dest[idx] = '\0';
  return str;
}

// ============================================================================
// 5. WI-FI & PHY CONFIGURATION
// ============================================================================
void applyPhySettings() {
  switch (bridgeCfg.phy_mode) {
  case PHY_11B:
    wifi_set_phy_mode(PHY_MODE_11B);
    break;
  case PHY_11G:
    wifi_set_phy_mode(PHY_MODE_11G);
    break;
  case PHY_11N:
  default:
    wifi_set_phy_mode(PHY_MODE_11N);
    break;
  }

  uint8_t tpw = bridgeCfg.tx_power;
  if (tpw > 82)
    tpw = 82;
  system_phy_set_max_tpw(tpw);

  // Disable WiFi sleep for lowest possible latency (radio stays active)
  WiFi.setSleepMode(WIFI_NONE_SLEEP);
  wifi_set_sleep_type(NONE_SLEEP_T);
}

void startSoftAP(bool fallback = false) {
  isFallbackAP = fallback;
  WiFi.persistent(false);

  // Set mode to AP and wait explicitly for hardware state to settle
  WiFi.mode(WIFI_AP);
  unsigned long modeStart = millis();
  while (wifi_get_opmode() != WIFI_AP && (millis() - modeStart < 500)) {
    delay(20);
  }

  applyPhySettings();

  // Static IP: 192.168.4.1 (Gateway 0.0.0.0 disables default router offer in
  // DHCP)
  WiFi.softAPConfig(apIP, apGateway, apSubnet);

  const char *ssid =
      (bridgeCfg.ap_ssid[0] != '\0') ? bridgeCfg.ap_ssid : "ESP-01S_Bridge";
  const char *pass = bridgeCfg.ap_password;
  if (strlen(pass) > 0 && strlen(pass) < 8) {
    pass = "12345678"; // WPA2 PSK strictly requires at least 8 characters
  } else if (strlen(pass) == 0) {
    pass = ""; // Open network
  }
  uint8_t ch = (bridgeCfg.ap_channel >= 1 && bridgeCfg.ap_channel <= 13)
                   ? bridgeCfg.ap_channel
                   : 11;

  // softAP natively sets max_connections (4) and standard beacon_interval
  // (100ms) in RAM
  bool apStarted = WiFi.softAP(ssid, pass, ch, 0, 4, 100);
  if (!apStarted) {
    delay(100);
    WiFi.softAP(ssid, pass, ch, 0, 4, 100);
  }

  // Set DHCP DNS to loopback (127.0.0.1) after softAP has initialized the DHCP
  // server
  ip4_addr_t loopbackDns;
  loopbackDns.addr = static_cast<uint32_t>(IPAddress(127, 0, 0, 1));
  WiFi.softAPDhcpServer().setDns(loopbackDns);
}

bool initWiFi() {
  if (bridgeCfg.wifi_mode == MODE_STA && strlen(bridgeCfg.sta_ssid) > 0) {
    WiFi.persistent(false);
    WiFi.mode(WIFI_STA);
    unsigned long modeStart = millis();
    while (wifi_get_opmode() != WIFI_STA && (millis() - modeStart < 500)) {
      delay(20);
    }

    applyPhySettings();

    if (bridgeCfg.sta_static_ip != 0) {
      IPAddress ip(bridgeCfg.sta_static_ip);
      IPAddress gw(bridgeCfg.sta_gateway);
      IPAddress sn(bridgeCfg.sta_subnet != 0
                       ? bridgeCfg.sta_subnet
                       : (uint32_t)IPAddress(255, 255, 255, 0));
      WiFi.config(ip, gw, sn);
    }

    WiFi.setAutoReconnect(true);
    WiFi.begin(bridgeCfg.sta_ssid, bridgeCfg.sta_password);

    // Wait up to 20 seconds with fast LED blinking while attempting connection
    unsigned long startMs = millis();
    bool connected = false;
    while (millis() - startMs < 20000) {
      if (WiFi.status() == WL_CONNECTED) {
        connected = true;
        break;
      }
      delay(100);
      if (USE_LED_INDICATOR) {
        digitalWrite(LED_PIN, ((millis() / 150) % 2 == 0) ? LOW : HIGH);
      }
    }

    if (!connected) {
      // 1. Station connection timed out: stop auto-reconnect and disconnect
      // station cleanly
      WiFi.setAutoReconnect(false);
      WiFi.disconnect(true);
      delay(100);

      // 2. Explicitly switch to SoftAP mode and wait for hardware to settle
      WiFi.mode(WIFI_AP);
      unsigned long apWait = millis();
      while (wifi_get_opmode() != WIFI_AP && (millis() - apWait < 1000)) {
        delay(50);
      }

      // 3. Start fallback SoftAP
      startSoftAP(true);
      return false;
    }
    isFallbackAP = false;
    return true;
  } else {
    startSoftAP(false);
    return true;
  }
}

// ============================================================================
// 6. CONTROL CHANNEL PROTOCOL HANDLER (PORT 24)
// ============================================================================
void sendStatus(WiFiClient &client) {
  if (!client || !client.connected())
    return;

  String resetReason = ESP.getResetReason();
  resetReason.replace('"', '\'');
  resetReason.replace(',', ';');

  int rssi = (WiFi.getMode() & WIFI_STA && WiFi.status() == WL_CONNECTED)
                 ? WiFi.RSSI()
                 : 0;
  uint8_t activeCh = WiFi.channel();
  if (activeCh == 0) {
    activeCh = (bridgeCfg.wifi_mode == MODE_AP || isFallbackAP)
                   ? bridgeCfg.ap_channel
                   : 11;
  }

  IPAddress staStaticIp(bridgeCfg.sta_static_ip);
  String staIpStr =
      (bridgeCfg.sta_static_ip == 0) ? "DHCP" : staStaticIp.toString();

  client.printf(
      "+STATUS:VER=\"%s\",MAC=\"%s\",UPTIME=%lus,RESET=\"%s\",HEAP=%uB,DATA_"
      "CONN=%d,MODE=%s,PHY=%s,POWER=%u,CH=%u,IP=\"%s\",RSSI=%d,FALLBACK=%d,"
      "BAUD=%u,CONFIG=%u%c%u,AP_SSID=\"%s\",AP_PASS=\"%s\",AP_CH=%u,STA_SSID="
      "\"%s\",STA_PASS=\"%s\",STA_IP=\"%s\"\r\n",
      FIRMWARE_VERSION, WiFi.macAddress().c_str(), millis() / 1000,
      resetReason.c_str(), ESP.getFreeHeap(),
      (dataClient && dataClient.connected()) ? 1 : 0,
      isFallbackAP ? "FALLBACK_AP"
                   : (bridgeCfg.wifi_mode == MODE_STA ? "STA" : "AP"),
      getActualPhyModeStr(), bridgeCfg.tx_power, activeCh,
      getCurrentIP().toString().c_str(), rssi, isFallbackAP ? 1 : 0,
      currentBaudRate, currentDataBits, currentParity, currentStopBits,
      bridgeCfg.ap_ssid, bridgeCfg.ap_password, bridgeCfg.ap_channel,
      bridgeCfg.sta_ssid, bridgeCfg.sta_password, staIpStr.c_str());
}

void processControlCommand(const char *line) {
  if (!controlClient || !controlClient.connected())
    return;

  // Skip leading whitespace
  while (*line == ' ' || *line == '\t')
    line++;
  if (*line == '\0')
    return;

  // Command: PING or ACK
  if (strcasecmp(line, "PING") == 0 || strcasecmp(line, "ACK") == 0) {
    controlClient.print("PONG\r\n");
    return;
  }

  // Command: VER or VERSION
  if (strcasecmp(line, "VER") == 0 || strcasecmp(line, "VERSION") == 0) {
    controlClient.printf("OK VER %s\r\n", FIRMWARE_VERSION);
    return;
  }

  // Unified Status / Query Command: QUERY
  if (strcasecmp(line, "QUERY") == 0 || strcasecmp(line, "STATUS") == 0) {
    sendStatus(controlClient);
    return;
  }

  // Command: SCAN_WIFI or SCAN
  if (strcasecmp(line, "SCAN_WIFI") == 0 || strcasecmp(line, "SCAN") == 0) {
    WiFiMode_t prevMode = WiFi.getMode();
    if ((prevMode & WIFI_STA) == 0) {
      WiFi.enableSTA(true);
      delay(50);
    }

    int n = WiFi.scanNetworks(false, true); // blocking scan, show hidden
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

        // SSID is printed last so SSIDs containing commas or spaces parse
        // without delimiter collisions
        controlClient.printf("+NET:RSSI=%d,AUTH=%s,CH=%d,SSID=%s\r\n",
                             WiFi.RSSI(i), enc.c_str(), WiFi.channel(i),
                             WiFi.SSID(i).c_str());
      }
      controlClient.print("OK SCAN\r\n");
      WiFi.scanDelete(); // Release heap allocated for scan results
    }

    if (prevMode == WIFI_AP) {
      WiFi.enableSTA(false);
    }
    return;
  }

  // Command: SET <baud>[,<databits>,<parity>,<stopbits>]
  if (strncasecmp(line, "SET ", 4) == 0 &&
      strncasecmp(line, "SET_PHY", 7) != 0 &&
      strncasecmp(line, "SET_WIFI_MODE", 13) != 0 &&
      strncasecmp(line, "SET_AP_CFG", 10) != 0 &&
      strncasecmp(line, "SET_STA_CFG", 11) != 0) {
    const char *args = line + 4;
    while (*args == ' ' || *args == '\t')
      args++;

    uint32_t newBaud = 0;
    uint32_t newBits = currentDataBits;
    char newParity = currentParity;
    uint32_t newStops = currentStopBits;

    int parsed = sscanf(args, "%u , %u , %c , %u", &newBaud, &newBits,
                        &newParity, &newStops);
    if (parsed != 4) {
      parsed = sscanf(args, "%u %u %c %u", &newBaud, &newBits, &newParity,
                      &newStops);
    }
    if (parsed != 4) {
      parsed = sscanf(args, "%u", &newBaud);
      if (parsed == 1) {
        newBits = currentDataBits;
        newParity = currentParity;
        newStops = currentStopBits;
        parsed = 4;
      }
    }

    if (parsed == 4) {
      newParity = toupper(newParity);
      bool validBaud = (newBaud >= 300 && newBaud <= 2000000);
      bool validBits = (newBits >= 5 && newBits <= 8);
      bool validParity =
          (newParity == 'N' || newParity == 'E' || newParity == 'O');
      bool validStops = (newStops == 1 || newStops == 2);

      if (validBaud && validBits && validParity && validStops) {
        bool baudChanged = (newBaud != currentBaudRate);
        bool lineChanged =
            (newBits != currentDataBits || newParity != currentParity ||
             newStops != currentStopBits);

        currentBaudRate = newBaud;
        currentDataBits = (uint8_t)newBits;
        currentParity = newParity;
        currentStopBits = (uint8_t)newStops;

        if (baudChanged || lineChanged) {
          applySerialConfig();
        }

        // NOTE: Do NOT call controlClient.flush() here!
        // setNoDelay(true) already transmits the TCP packet immediately;
        // WiFiClient::flush() blocks waiting for the remote PC's TCP ACK (40ms
        // Windows Delayed ACK)!
        controlClient.printf("OK SET %u,%u,%c,%u\r\n", currentBaudRate,
                             currentDataBits, currentParity, currentStopBits);
        return;
      }
    }

    controlClient.print("ERR INVALID_PARAMS\r\n");
    return;
  }

  // Command: SET_PHY <11B|11G|11N> [power_0_to_82]
  if (strncasecmp(line, "SET_PHY", 7) == 0) {
    char phyStr[16] = {0};
    int pwr = -1;
    int parsed = sscanf(line + 7, "%15s %d", phyStr, &pwr);
    if (parsed >= 1) {
      if (strcasecmp(phyStr, "11B") == 0 || strcasecmp(phyStr, "B") == 0) {
        bridgeCfg.phy_mode = PHY_11B;
      } else if (strcasecmp(phyStr, "11G") == 0 ||
                 strcasecmp(phyStr, "G") == 0) {
        bridgeCfg.phy_mode = PHY_11G;
      } else if (strcasecmp(phyStr, "11N") == 0 ||
                 strcasecmp(phyStr, "N") == 0) {
        bridgeCfg.phy_mode = PHY_11N;
      } else {
        controlClient.print("ERR INVALID_PHY\r\n");
        return;
      }
      if (pwr >= 0 && pwr <= 82) {
        bridgeCfg.tx_power = (uint8_t)pwr;
      }
      applyPhySettings();
      saveConfig();
      controlClient.printf("OK PHY=%s,POWER=%u\r\n", getActualPhyModeStr(),
                           bridgeCfg.tx_power);
      return;
    }
    controlClient.print("ERR INVALID_PARAMS\r\n");
    return;
  }

  // Command: SET_WIFI_MODE <AP|STA>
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

  // Command: SET_AP_CFG <ssid> [password] [channel]
  if (strncasecmp(line, "SET_AP_CFG", 10) == 0) {
    char newSsid[33] = {0};
    char newPass[65] = {0};
    char chStr[10] = {0};
    const char *p = line + 10;
    p = extractToken(p, newSsid, sizeof(newSsid));
    p = extractToken(p, newPass, sizeof(newPass));
    p = extractToken(p, chStr, sizeof(chStr));

    if (newSsid[0] != '\0') {
      if (newPass[0] != '\0' && strcmp(newPass, "NONE") != 0 &&
          strlen(newPass) < 8) {
        controlClient.print(
            "ERR PASS_TOO_SHORT (WPA2 requires 8..63 chars or NONE)\r\n");
        return;
      }
      strncpy(bridgeCfg.ap_ssid, newSsid, sizeof(bridgeCfg.ap_ssid) - 1);
      bridgeCfg.ap_ssid[sizeof(bridgeCfg.ap_ssid) - 1] = '\0';
      if (newPass[0] != '\0' && strcmp(newPass, "NONE") != 0) {
        strncpy(bridgeCfg.ap_password, newPass,
                sizeof(bridgeCfg.ap_password) - 1);
        bridgeCfg.ap_password[sizeof(bridgeCfg.ap_password) - 1] = '\0';
      } else if (newPass[0] != '\0' && strcmp(newPass, "NONE") == 0) {
        bridgeCfg.ap_password[0] = '\0';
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

  // Command: SET_STA_CFG <ssid> <password> [static_ip]
  if (strncasecmp(line, "SET_STA_CFG", 11) == 0) {
    char newSsid[33] = {0};
    char newPass[65] = {0};
    char ipStr[20] = {0};
    const char *p = line + 11;
    p = extractToken(p, newSsid, sizeof(newSsid));
    p = extractToken(p, newPass, sizeof(newPass));
    p = extractToken(p, ipStr, sizeof(ipStr));

    if (newSsid[0] != '\0') {
      strncpy(bridgeCfg.sta_ssid, newSsid, sizeof(bridgeCfg.sta_ssid) - 1);
      bridgeCfg.sta_ssid[sizeof(bridgeCfg.sta_ssid) - 1] = '\0';
      if (newPass[0] != '\0' && strcmp(newPass, "NONE") != 0) {
        strncpy(bridgeCfg.sta_password, newPass,
                sizeof(bridgeCfg.sta_password) - 1);
        bridgeCfg.sta_password[sizeof(bridgeCfg.sta_password) - 1] = '\0';
      } else {
        bridgeCfg.sta_password[0] = '\0';
      }
      if (ipStr[0] != '\0' && strcmp(ipStr, "DHCP") != 0) {
        IPAddress ip;
        if (ip.fromString(ipStr)) {
          bridgeCfg.sta_static_ip = static_cast<uint32_t>(ip);
        }
      } else {
        bridgeCfg.sta_static_ip = 0;
      }
      saveConfig();
      controlClient.printf("OK STA_CFG SSID=%s\r\n", bridgeCfg.sta_ssid);
      return;
    }
    controlClient.print("ERR INVALID_PARAMS\r\n");
    return;
  }

  // Command: SAVE_CONFIG
  if (strcasecmp(line, "SAVE_CONFIG") == 0) {
    saveConfig();
    controlClient.print("OK CONFIG_SAVED\r\n");
    return;
  }

  // Command: FACTORY_RESET
  if (strcasecmp(line, "FACTORY_RESET") == 0) {
    setDefaultConfig();
    saveConfig();
    controlClient.print("OK FACTORY_RESET\r\n");
    restartScheduled = true;
    restartTimer = millis();
    return;
  }

  // Command: ERASE_EEPROM or CLEAR_EEPROM
  if (strcasecmp(line, "ERASE_EEPROM") == 0 ||
      strcasecmp(line, "CLEAR_EEPROM") == 0) {
    eraseEEPROM();
    controlClient.print("OK EEPROM_ERASED\r\n");
    restartScheduled = true;
    restartTimer = millis();
    return;
  }

  // Command: RESTART or RESET
  if (strcasecmp(line, "RESTART") == 0 || strcasecmp(line, "RESET") == 0) {
    controlClient.print("OK RESTARTING\r\n");
    Serial.flush();
    restartScheduled = true;
    restartTimer = millis();
    return;
  }

  // Command: OTA_START <filesize>
  if (strncasecmp(line, "OTA_START", 9) == 0 ||
      strncasecmp(line, "OTA ", 4) == 0) {
    const char *p =
        (strncasecmp(line, "OTA_START", 9) == 0) ? (line + 9) : (line + 4);
    while (*p == ' ' || *p == '\t')
      p++;
    uint32_t fsize = atol(p);
    uint32_t maxSpace = (ESP.getFreeSketchSpace() > 0x1000)
                            ? (ESP.getFreeSketchSpace() - 0x1000)
                            : 0;
    if (fsize == 0 || fsize > maxSpace) {
      controlClient.printf("ERR OTA_SIZE_INVALID max=%u\r\n", maxSpace);
      return;
    }

    // Stop raw serial data connection to avoid UART interrupt / socket
    // conflicts during flash write
    if (dataClient && dataClient.connected()) {
      dataClient.stop();
    }

    if (!Update.begin(fsize, U_FLASH)) {
      controlClient.printf("ERR OTA_BEGIN_FAILED error=%d\r\n",
                           Update.getError());
      return;
    }

    isOtaMode = true;
    otaTotalBytes = fsize;
    otaWrittenBytes = 0;
    otaLastDataTime = millis();
    controlClient.printf("OK OTA_READY max=%u\r\n", maxSpace);
    return;
  }

  // Command: OTA_ABORT
  if (strcasecmp(line, "OTA_ABORT") == 0) {
    if (isOtaMode) {
      Update.end(false);
      isOtaMode = false;
    }
    controlClient.print("OK OTA_ABORTED\r\n");
    return;
  }

  // Unknown command
  controlClient.print("ERR UNKNOWN_COMMAND\r\n");
}

void handleControlClient() {
  // 1. Accept new control connection
  if (controlServer.hasClient()) {
    if (isOtaMode) {
      // Reject any incoming secondary connection while OTA is in progress!
      // This protects the active OTA stream from supervisor/heartbeat
      // interruptions.
      WiFiClient rejectClient = controlServer.accept();
      rejectClient.stop();
    } else {
      WiFiClient newClient = controlServer.accept();
      if (controlClient && controlClient.connected()) {
        controlClient.stop();
      }
      controlClient = newClient;
      controlClient.setNoDelay(true);
      ctrlBufIndex = 0;
      sendStatus(controlClient);
    }
  }

  // 2. Disconnection cleanup (ensures TCP PCB is freed immediately)
  if (controlClient && !controlClient.connected()) {
    if (isOtaMode) {
      Update.end(false);
      isOtaMode = false;
    }
    controlClient.stop();
    ctrlBufIndex = 0;
    return;
  }

  // 3. Process OTA binary stream reception if OTA is in progress
  if (isOtaMode && controlClient && controlClient.connected()) {
    // 10s inactivity watchdog during OTA
    if (millis() - otaLastDataTime > 10000) {
      Update.end(false);
      isOtaMode = false;
      controlClient.print("ERR OTA_TIMEOUT\r\n");
      return;
    }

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
          controlClient.printf("ERR OTA_WRITE_FAILED error=%d\r\n",
                               Update.getError());
          return;
        }
        otaWrittenBytes += bytesRead;
        ESP.wdtFeed();
        delay(0); // Yield to ESP8266 background tasks and software watchdog

        if (otaWrittenBytes >= otaTotalBytes) {
          if (Update.end(true)) {
            // Erase entire EEPROM to 0xFF to prevent struct layout corruption
            // across firmware updates. On reboot, the newly installed firmware
            // will initialize clean factory defaults.
            eraseEEPROM();
            controlClient.print("OK OTA_COMPLETE\r\n");
            controlClient.flush();
            isOtaMode = false;
            restartScheduled = true;
            restartTimer = millis();
            return;
          } else {
            controlClient.printf("ERR OTA_VERIFY_FAILED error=%d\r\n",
                                 Update.getError());
            isOtaMode = false;
            return;
          }
        }
      }
    }
    return; // When in OTA mode, do not parse as ASCII text lines
  }

  // 4. Process incoming text lines
  if (controlClient && controlClient.connected()) {
    while (controlClient.available() > 0) {
      char c = (char)controlClient.read();
      if (c == '\r')
        continue; // Ignore CR
      if (c == '\n') {
        ctrlBuffer[ctrlBufIndex] = '\0';
        processControlCommand(ctrlBuffer);
        ctrlBufIndex = 0;
      } else {
        if (ctrlBufIndex < CTRL_LINE_BUF_SIZE - 1) {
          ctrlBuffer[ctrlBufIndex++] = c;
        } else {
          // Line too long, reset buffer
          ctrlBufIndex = 0;
        }
      }
    }
  }
}

// ============================================================================
// 7. RAW SERIAL DATA FORWARDING (PORT 23)
// ============================================================================
void handleDataClient() {
  static uint8_t pendingBuf[BUFFER_SIZE];
  static int pendingLen = 0;
  static unsigned long rxFirstByteUs = 0;
  static int prevAvail = 0;

  // 1. Accept new data connection
  if (dataServer.hasClient()) {
    WiFiClient newClient = dataServer.accept();
    if (dataClient && dataClient.connected()) {
      dataClient.stop();
    }
    dataClient = newClient;
    dataClient.setNoDelay(true);
    pendingLen = 0;
    prevAvail = 0;
    // Flush any stale bytes received on UART before data client connected
    while (Serial.available()) {
      Serial.read();
    }
  }

  // 2. Disconnection cleanup (ensures TCP PCB is freed immediately)
  if (dataClient && !dataClient.connected()) {
    dataClient.stop();
    pendingLen = 0;
    prevAvail = 0;
  }

  // 3. TCP Socket -> UART TX (Paced by availableForWrite to avoid CPU busy-wait
  // & soft WDT)
  if (dataClient && dataClient.connected()) {
    int avail = dataClient.available();
    int maxTx = Serial.availableForWrite();
    if (avail > 0 && maxTx > 0) {
      int toRead = std::min((int)sizeof(tcpToUartBuf), std::min(avail, maxTx));
      int bytesRead = dataClient.read(tcpToUartBuf, toRead);
      if (bytesRead > 0) {
        Serial.write(tcpToUartBuf, bytesRead);
      }
    }
  }

  // 4. UART RX -> TCP Socket (Cut-through streaming: 0us wait at <=19200 baud,
  // <=600us bounded first-byte hold at >19200 baud)
  if (dataClient && dataClient.connected()) {
    // Deliver any backlog bytes from a previous partial write before taking new
    // serial data
    if (pendingLen > 0) {
      int pw = dataClient.write(pendingBuf, pendingLen);
      if (pw > 0) {
        if (pw < pendingLen) {
          memmove(pendingBuf, pendingBuf + pw, pendingLen - pw);
          pendingLen -= pw;
          return;
        } else {
          pendingLen = 0;
        }
      } else {
        return;
      }
    }

    int avail = Serial.available();
    if (avail > 0) {
      unsigned long nowUs = micros();
      if (prevAvail == 0) {
        rxFirstByteUs = nowUs; // Anchor timer to FIRST buffered byte
      }
      prevAvail = avail;

      bool shouldFlush = (currentBaudRate <= 19200) ||
                         (avail >= COALESCE_BURST_BYTES) ||
                         ((nowUs - rxFirstByteUs) >= 600);

      if (shouldFlush) {
        prevAvail = 0;
        int toRead = std::min(avail, (int)sizeof(uartToTcpBuf));
        int bytesRead = Serial.readBytes((char *)uartToTcpBuf, toRead);
        if (bytesRead > 0) {
          int written = dataClient.write(uartToTcpBuf, bytesRead);
          if (written < bytesRead) {
            unsigned long retryStart = millis();
            while (written < bytesRead && dataClient.connected() &&
                   (millis() - retryStart < 10)) {
              int rem = bytesRead - written;
              int w = dataClient.write(uartToTcpBuf + written, rem);
              if (w > 0) {
                written += w;
              } else {
                yield();
              }
            }
            if (written < bytesRead) {
              int unwritten = bytesRead - written;
              if (unwritten <= (int)sizeof(pendingBuf)) {
                memcpy(pendingBuf, uartToTcpBuf + written, unwritten);
                pendingLen = unwritten;
              }
            }
          }
        }
      }
    } else {
      prevAvail = 0;
    }
  } else {
    pendingLen = 0;
    prevAvail = 0;
    // Discard serial data if no data client is connected
    while (Serial.available()) {
      Serial.read();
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
        char reply[128];
        snprintf(reply, sizeof(reply),
                 "+ESP_BRIDGE:IP=%s,MAC=%s,VER=%s,MODE=%s,PHY=%s,POWER=%u\r\n",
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
  // Enlarge serial RX buffer before initial begin
  Serial.setRxBufferSize(1024);
  applySerialConfig();

  if (USE_LED_INDICATOR) {
    pinMode(LED_PIN, OUTPUT);
    digitalWrite(LED_PIN, HIGH); // LED OFF initially
  }

  // Load configuration from EEPROM
  loadConfig();

  // Initialize Wi-Fi and PHY modes
  initWiFi();

  // Start Raw Data Server (Port 23) and Control Server (Port 24)
  dataServer.begin();
  dataServer.setNoDelay(true);

  controlServer.begin();
  controlServer.setNoDelay(true);

  // Start Discovery UDP responder
  discoveryUDP.begin(DISCOVERY_PORT);
}

void loop() {
  // 1. Process Raw Data Channel (High Priority - paused during OTA to protect
  // flash writes)
  if (!isOtaMode) {
    handleDataClient();
  }

  // 2. Process Control Channel (Commands, Status & OTA Stream)
  handleControlClient();

  // 3. Process Device Discovery Beacon (non-blocking pointer check, drains UDP
  // pbufs)
  if (!isOtaMode) {
    handleDiscoveryUDP();
  }

  // 4. Handle delayed restart if requested
  if (restartScheduled && (millis() - restartTimer >= 100)) {
    ESP.restart();
  }

  // 5. Runtime Wi-Fi Disconnect Watchdog & Autonomous Station Recovery
  static unsigned long staDisconnectStart = 0;
  static unsigned long lastStaCheck = 0;
  static unsigned long lastFallbackProbe = 0;
  static unsigned long fallbackProbeInterval = 15000;

  if (bridgeCfg.wifi_mode == MODE_STA) {
    unsigned long now = millis();
    if (!isFallbackAP) {
      if (now - lastStaCheck >= 500) {
        lastStaCheck = now;
        if (WiFi.status() == WL_CONNECTED) {
          staDisconnectStart = 0; // Connected healthy
          fallbackProbeInterval = 15000;
        } else {
          if (staDisconnectStart == 0) {
            staDisconnectStart = now; // Mark timestamp when disconnect began
          } else if (now - staDisconnectStart >= 20000) {
            // Out of range or router down for continuous 20s -> Fallback to
            // emergency SoftAP
            if (dataClient)
              dataClient.stop();
            if (controlClient)
              controlClient.stop();

            WiFi.setAutoReconnect(false);
            WiFi.disconnect(true);
            delay(50);
            WiFi.mode(WIFI_AP);
            startSoftAP(true); // Boots "ESP-01S_Bridge" (192.168.4.1) & starts
                               // double-flash alert!
            lastFallbackProbe = millis();
          }
        }
      }
    } else {
      // In Fallback SoftAP mode: only probe for router recovery when NO
      // station/client is connected to the Fallback AP, so a user connected to
      // reconfigure credentials is never kicked off.
      bool apInUse = (dataClient && dataClient.connected()) ||
                     (controlClient && controlClient.connected()) ||
                     (WiFi.softAPgetStationNum() > 0);
      if (!apInUse && (now - lastFallbackProbe >= fallbackProbeInterval)) {
        lastFallbackProbe = now;
        if ((WiFi.getMode() & WIFI_STA) == 0) {
          WiFi.enableSTA(true);
        }
        WiFi.scanNetworks(true); // Non-blocking background scan
      }
      int scanStatus = WiFi.scanComplete();
      if (scanStatus >= 0) {
        bool routerFound = false;
        for (int i = 0; i < scanStatus; ++i) {
          if (WiFi.SSID(i) == bridgeCfg.sta_ssid) {
            routerFound = true;
            break;
          }
        }
        WiFi.scanDelete();
        if (routerFound && !apInUse) {
          // Router is visible and SoftAP is idle: attempt to restore STA mode
          // cleanly
          isFallbackAP = false;
          if (initWiFi()) {
            fallbackProbeInterval = 15000;
          } else {
            // Back off if router is visible but association/DHCP failed (e.g.,
            // wrong password)
            if (fallbackProbeInterval < 120000) {
              fallbackProbeInterval *= 2;
            }
            lastFallbackProbe = millis();
          }
        } else if (isFallbackAP && (WiFi.getMode() & WIFI_STA) != 0) {
          WiFi.enableSTA(false);
        }
      }
    }
  }

  // 6. Ultra-Lean LED Manager (~2 CPU cycles in hot loop)
  if (USE_LED_INDICATOR) {
    unsigned long now = millis();
    if (now - lastLedBlink >= ledPeriod) {
      lastLedBlink = now;

      if (isOtaMode) {
        // High-speed 50ms strobe during active OTA flashing
        ledState = !ledState;
        digitalWrite(LED_PIN, ledState ? LOW : HIGH);
        ledPeriod = 50;
      } else if ((dataClient && dataClient.connected()) ||
                 (controlClient && controlClient.connected())) {
        digitalWrite(LED_PIN, LOW); // Solid ON when bridge is connected
        ledPeriod = 250;
      } else if (isFallbackAP) {
        // Distinct Emergency Alert: Double-Flash Beacon (two 60ms pulses +
        // 900ms pause)
        ledStep = (ledStep + 1) & 0x03;
        if (ledStep == 0 || ledStep == 2) {
          digitalWrite(LED_PIN, LOW); // ON
          ledPeriod = 60;
        } else if (ledStep == 1) {
          digitalWrite(LED_PIN, HIGH); // short OFF
          ledPeriod = 100;
        } else {
          digitalWrite(LED_PIN, HIGH); // long OFF pause
          ledPeriod = 900;
        }
      } else {
        ledState = !ledState;
        digitalWrite(LED_PIN, ledState ? LOW : HIGH);

        // Next period calculated ONLY on toggle (never during high-speed data
        // loop): SoftAP: 1000ms square wave | STA Connected: 500ms square wave
        // | STA Searching: 150ms square wave
        ledPeriod = (bridgeCfg.wifi_mode == MODE_AP)
                        ? 1000
                        : (WiFi.status() == WL_CONNECTED ? 500 : 150);
      }
    }
  }

  yield(); // Background WiFi & lwIP service
}
