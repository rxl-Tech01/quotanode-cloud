#include <Arduino.h>
#include <esp_system.h>
#include <esp_timer.h>
#include <ctype.h>
#include <ArduinoJson.h>
#include <WebServer.h>
#include <WiFi.h>
#include <cmath>

// NODE-001 demo sensor destination; independent from QuotaNode telemetry API.
constexpr char NODE001_DEMO_SENSOR_URL[] = "https://node001-demo-server.vercel.app/sensor";

#if __has_include("secrets.local.h")
#include "secrets.local.h"
#else
constexpr char NODE_API_TOKEN[] = "";
#endif
static_assert(sizeof(NODE_API_TOKEN) > 1, "Isi NODE_API_TOKEN di secrets.local.h sebelum upload.");

// ============================================================================
// 1. KONFIGURASI HARDWARE & MODE FIRMWARE
// ============================================================================
#define MODEM_RX 25
#define MODEM_TX 26
HardwareSerial modem(1);

// Ubah ke 0 untuk NORMAL MODE (sinyal 5 menit, operator saat init/ubah, USSD 1 jam)
// Catatan: konfigurasi NORMAL di bawah memakai interval USSD 2 jam.
#define FIRMWARE_MODE_DEV 1

const char* DEVICE_ID = "NODE-001";

// Local sensor-node access point; keep credentials aligned with NODE-001 sketch.
constexpr char GATEWAY_WIFI_SSID[] = "QuotaNode-Gateway";
constexpr char GATEWAY_WIFI_PASSWORD[] = "QN-Uji-Lokal-10";
WebServer gatewayServer(80);
String pendingSensorPayload;
bool pendingSensorPacket = false;
bool gatewayReady = false;
SemaphoreHandle_t sensorPacketMutex = nullptr;

void gatewayServerTask(void*) {
  for (;;) {
    gatewayServer.handleClient();
    vTaskDelay(pdMS_TO_TICKS(2));
  }
}

// Urutan menu USSD by.U sementara (ubah jika hasil uji menu kuota berbeda)
const char* USSD_STEPS[] = {"*888#", "12", "1"};
const size_t USSD_STEP_COUNT = sizeof(USSD_STEPS) / sizeof(USSD_STEPS[0]);

// Interval pembacaan (millis, non-blocking)
const unsigned long HEARTBEAT_INTERVAL_MS = 30000UL;
#if FIRMWARE_MODE_DEV
const unsigned long SIGNAL_INTERVAL_MS = 30000UL;
const unsigned long OPERATOR_INTERVAL_MS = 30000UL;
const unsigned long USSD_INTERVAL_MS = 1800000UL;    // 30 menit
#else
const unsigned long SIGNAL_INTERVAL_MS = 300000UL;   // 5 menit
const unsigned long OPERATOR_INTERVAL_MS = 0UL;      // Saat init / perubahan jaringan
const unsigned long USSD_INTERVAL_MS = 7200000UL;    // 2 jam
#endif

// Timeout AT Command & batas sesi USSD
const unsigned long AT_TIMEOUT_MS = 2000UL;
const unsigned long HTTP_INIT_TIMEOUT_MS = 5000UL;
const unsigned long HTTP_ACTION_TIMEOUT_MS = 35000UL;
const unsigned long USSD_AT_OK_TIMEOUT_MS = 5000UL;
const unsigned long USSD_STEP_TIMEOUT_MS = 20000UL;
const unsigned long USSD_SESSION_MAX_MS = 60000UL;
const unsigned long USSD_RETRY_MS = 60000UL;
const unsigned long HEARTBEAT_RETRY_MS = 5000UL;
const unsigned long HEARTBEAT_MIN_GAP_MS = 5000UL;

const unsigned long USSD_CANCEL_SETTLE_MS = 400UL;
const size_t MAX_MODEM_RESP_LEN = 1536;

// ============================================================================
// 2. STATE GLOBAL TELEMETRI, JADWAL & USSD STATE MACHINE
// ============================================================================
enum UssdState {
  USSD_IDLE,
  USSD_WAIT_CANCEL_SETTLE,
  USSD_WAIT_AT_OK,
  USSD_WAIT_URC
};

bool modemReady = false;
bool firstCyclePending = true;
bool firstSignalPending = true;
bool firstOperatorPending = true;
bool firstUssdPending = true;
bool lastNetRegistered = false;
bool modemRestarted = false;
bool heartbeatRetry = false;
bool ussdRetry = false;
bool ussdTriedAgain = false;
unsigned long lastHeartbeatEndMs = 0;
unsigned long lastHealthMs = 0;

unsigned long lastHeartbeatMs = 0;
unsigned long lastSignalMs = 0;
unsigned long lastOperatorMs = 0;
unsigned long lastUssdMs = 0;

String currentOperator = "";
bool simVerifiedByU = false;
String verifiedByUSimId = "";
String lastKnownSimId = "";
int currentSignal = -1;       // 0..31 valid, -1 tidak diketahui (termasuk CSQ 99)
bool hasValidSignal = false;

// Status USSD untuk dikirim pada heartbeat berikutnya
String pendingQuotaStatus = "unknown";  // "unknown", "success", "failed"
float pendingQuotaGb = 0.0f;
bool hasPendingQuotaValue = false;
String pendingExpiredDate = "";
uint32_t quotaGeneration = 0;

// State machine USSD non-blocking
UssdState ussdState = USSD_IDLE;
bool ussdSessionDirty = false;
size_t ussdStepIndex = 0;
unsigned long ussdSessionStartMs = 0;
unsigned long ussdStepStartMs = 0;
unsigned long ussdCancelStartMs = 0;
int ussdOkEndPos = -1;
String ussdResp;
String ussdFinalMessage;

int ussdLastStatus = -1;

// ============================================================================
// 3. UTILITAS UART, STRING & AT COMMAND
// ============================================================================
// Waktu sejak boot, tetap berjalan ketika millis() kembali ke nol.
void logTime() {
  Serial.printf("[%llums] ", (unsigned long long)(esp_timer_get_time() / 1000));
}

void logHealth() {
  logTime();
  Serial.printf("[SYS] uptime=%llus heap=%lu minHeap=%lu bytes\n",
                (unsigned long long)(esp_timer_get_time() / 1000000),
                (unsigned long)ESP.getFreeHeap(), (unsigned long)ESP.getMinFreeHeap());
  lastHealthMs = millis();
}

const char* resetLabel(esp_reset_reason_t reason) {
  switch (reason) {
    case ESP_RST_POWERON: return "POWERON";
    case ESP_RST_EXT: return "EXTERNAL";
    case ESP_RST_SW: return "SOFTWARE";
    case ESP_RST_PANIC: return "PANIC";
    case ESP_RST_INT_WDT: return "INT_WDT";
    case ESP_RST_TASK_WDT: return "TASK_WDT";
    case ESP_RST_WDT: return "WDT";
    case ESP_RST_BROWNOUT: return "BROWNOUT";
    case ESP_RST_DEEPSLEEP: return "DEEPSLEEP";
    default: return "OTHER";
  }
}

// Deteksi notifikasi boot meski terpotong di beberapa pembacaan UART.
// Jangan cetak isi UART mentah, nomor SIM, atau balasan USSD.
char readModemByte() {
  static const char ready[] = "*ATREADY:";
  static size_t matched = 0;
  char c = static_cast<char>(modem.read());
  if (c == ready[matched]) {
    if (++matched == sizeof(ready) - 1) {
      modemRestarted = true;
      matched = 0;
    }
  } else {
    matched = (c == '*') ? 1 : 0;
  }
  return c;
}

void drainModemInput() {
  while (modem.available()) readModemByte();
}

bool isDigitsOnly(const String& s) {
  if (s.length() == 0) return false;
  for (size_t i = 0; i < s.length(); ++i) {
    if (!isdigit(static_cast<unsigned char>(s[i]))) return false;
  }
  return true;
}

bool hasCompleteLineAfter(const String& buf, int pos) {
  return pos >= 0 && buf.indexOf('\n', pos) >= 0;
}

int findExactLineEnd(const String& buf, const char* target, int fromPos = 0) {
  size_t targetLen = strlen(target);
  int pos = fromPos;
  while (pos <= static_cast<int>(buf.length())) {
    int nl = buf.indexOf('\n', pos);
    int end = (nl >= 0) ? nl : buf.length();
    int trimmedEnd = end;
    while (trimmedEnd > pos && (buf[trimmedEnd - 1] == '\r' || buf[trimmedEnd - 1] == ' ')) {
      --trimmedEnd;
    }
    int trimmedStart = pos;
    while (trimmedStart < trimmedEnd && buf[trimmedStart] == ' ') {
      ++trimmedStart;
    }
    if (static_cast<size_t>(trimmedEnd - trimmedStart) == targetLen &&
        strncmp(buf.c_str() + trimmedStart, target, targetLen) == 0) {
      return (nl >= 0) ? (nl + 1) : end;
    }
    if (nl < 0) break;
    pos = nl + 1;
  }
  return -1;
}

bool hasModemError(const String& buf) {
  return buf.indexOf("\nERROR") >= 0 ||
         buf.indexOf("\rERROR") >= 0 ||
         buf.startsWith("ERROR") ||
         buf.indexOf("+CME ERROR:") >= 0 ||
         buf.indexOf("+CMS ERROR:") >= 0;
}

bool waitModemToken(const char* token, String& response, unsigned long timeoutMs,
                    bool stopOnError = true, bool waitLineEnd = false) {
  unsigned long start = millis();
  bool matchExactOk = (strcmp(token, "OK") == 0);
  while (millis() - start < timeoutMs) {
    while (modem.available()) {
      char c = readModemByte();
      if (response.length() < MAX_MODEM_RESP_LEN) {
        response += c;
      }
    }
    if (modemRestarted) return false;
    if (matchExactOk) {
      if (findExactLineEnd(response, "OK") >= 0) {
        return true;
      }
    } else {
      int tokenPos = response.indexOf(token);
      if (tokenPos >= 0) {
        if (!waitLineEnd || hasCompleteLineAfter(response, tokenPos)) {
          return true;
        }
      }
    }

    if (stopOnError && hasModemError(response)) {
      return false;
    }
    delay(1);
  }
  return false;
}

bool sendATCommand(const char* cmd, const char* expected, unsigned long timeoutMs,
                   String& response, bool stopOnError = true) {
  response = "";
  response.reserve(256);
  drainModemInput();
  if (modemRestarted) return false;
  modem.println(cmd);
  return waitModemToken(expected, response, timeoutMs, stopOnError, false);
}

// ============================================================================
// 4. INISIALISASI MODEM & CEK JARINGAN
// ============================================================================
bool ensureModemReady(int maxAttempts = 2) {
  logTime();
  Serial.println("[MODEM] Initializing...");
  String resp;
  resp.reserve(256);
  for (int attempt = 1; attempt <= maxAttempts; ++attempt) {
    if (modemRestarted) return false;
    if (sendATCommand("AT", "OK", 1500UL, resp) &&
        sendATCommand("ATE0", "OK", 1500UL, resp)) {

      sendATCommand("AT+COPS=3,0", "OK", 1500UL, resp, false);
      logTime();
      Serial.println("[MODEM] Ready");
      return true;
    }
    if (attempt < maxAttempts) {
      delay(500);

    }
  }
  logTime();
  Serial.println("[MODEM] Not responding");
  return false;
}

int parseNetworkRegStat(const String& resp, const char* prefix) {
  int idx = resp.indexOf(prefix);
  if (idx < 0) return -1;

  int lineEnd = resp.indexOf('\n', idx);
  String line = (lineEnd >= 0) ? resp.substring(idx, lineEnd) : resp.substring(idx);
  int colon = line.indexOf(':');
  if (colon < 0) return -1;

  String fields = line.substring(colon + 1);
  int comma1 = fields.indexOf(',');
  String statStr;
  if (comma1 >= 0) {
    int comma2 = fields.indexOf(',', comma1 + 1);
    statStr = (comma2 >= 0) ? fields.substring(comma1 + 1, comma2) : fields.substring(comma1 + 1);
  } else {
    statStr = fields;
  }
  statStr.trim();
  if (!isDigitsOnly(statStr)) return -1;
  return statStr.toInt();
}

// Cek apakah modem sudah terdaftar di jaringan seluler (CS / EPS)
bool checkNetworkRegistered() {
  String resp;
  resp.reserve(256);
  bool gotCereg = sendATCommand("AT+CEREG?", "OK", AT_TIMEOUT_MS, resp);
  if (gotCereg) {
    int stat = parseNetworkRegStat(resp, "+CEREG:");
    if (stat == 1 || stat == 5) {
      return true;
    }
    if (stat >= 0) return false;
  } else if (!hasModemError(resp) && resp.length() == 0) {

    // Modem tidak merespons UART; hindari blocking berantai ke perintah berikutnya
    return false;
  }

  if (sendATCommand("AT+CREG?", "OK", AT_TIMEOUT_MS, resp)) {
    int stat = parseNetworkRegStat(resp, "+CREG:");
    if (stat == 1 || stat == 5) {
      return true;
    }
  }
  return false;
}

bool packetAttached() {
  String resp;
  if (!sendATCommand("AT+CGATT?", "OK", AT_TIMEOUT_MS, resp)) return false;
  return findExactLineEnd(resp, "+CGATT: 1") >= 0 ||
         findExactLineEnd(resp, "+CGATT:1") >= 0;
}

// ============================================================================
// 5. PEMBACAAN OPERATOR & SINYAL (AT+COPS?, AT+CSPN?, AT+CIMI, AT+CSQ)
// ============================================================================
String extractQuotedText(const String& line) {
  int q1 = line.indexOf('"');
  int q2 = (q1 >= 0) ? line.indexOf('"', q1 + 1) : -1;
  if (q1 >= 0 && q2 > q1) {
    String out = line.substring(q1 + 1, q2);
    out.trim();
    return out;
  }
  return "";
}

bool containsIgnoreCase(const String& text, const char* needle) {
  String lower = text;
  lower.toLowerCase();
  String target = needle;
  target.toLowerCase();
  return lower.indexOf(target) >= 0;
}

bool isByuBrandText(const String& text) {
  if (containsIgnoreCase(text, "by.u")) return true;
  String lower = text;
  lower.toLowerCase();
  int pos = 0;
  while ((pos = lower.indexOf("byu", pos)) >= 0) {
    bool leftOk = (pos == 0) || !isalnum(static_cast<unsigned char>(lower[pos - 1]));
    int endPos = pos + 3;
    bool rightOk = (endPos >= static_cast<int>(lower.length())) ||
                   !isalnum(static_cast<unsigned char>(lower[endPos]));
    if (leftOk && rightOk) return true;
    pos += 3;
  }
  return false;
}

String readSimImsi() {
  String resp;
  resp.reserve(128);
  if (!sendATCommand("AT+CIMI", "OK", AT_TIMEOUT_MS, resp)) {
    return "";
  }
  int pos = 0;
  while (pos < static_cast<int>(resp.length())) {
    int nl = resp.indexOf('\n', pos);
    String line = (nl >= 0) ? resp.substring(pos, nl) : resp.substring(pos);
    line.trim();
    if (isDigitsOnly(line) && line.length() >= 10 && line.length() <= 16) {
      return line;
    }
    if (nl < 0) break;
    pos = nl + 1;
  }
  return "";
}

void resetByuVerification() {
  simVerifiedByU = false;
  verifiedByUSimId = "";
}

void readOperatorInfo() {
  String resp;
  resp.reserve(256);
  String copsOper = "";
  String simSpn = "";

  String simId = readSimImsi();
  if (simId.length() > 0) {
    if (lastKnownSimId.length() > 0 && simId != lastKnownSimId) {
      logTime();
      Serial.println("[OPERATOR] SIM changed detected, clearing cached SIM identity");
      resetByuVerification();
      currentOperator = "";
    } else if (verifiedByUSimId.length() > 0 && simId != verifiedByUSimId) {
      logTime();
      Serial.println("[OPERATOR] SIM IMSI mismatch, clearing cached by.U verification");
      resetByuVerification();
      currentOperator = "";
    }
    lastKnownSimId = simId;
  }

  // Pastikan format nama operator panjang (alphanumeric), bukan numerik 51010 bila tersedia
  sendATCommand("AT+COPS=3,0", "OK", AT_TIMEOUT_MS, resp, false);

  bool copsOk = sendATCommand("AT+COPS?", "OK", AT_TIMEOUT_MS, resp);
  if (copsOk) {
    int idx = resp.indexOf("+COPS:");
    if (idx >= 0) {
      int end = resp.indexOf('\n', idx);
      String line = (end >= 0) ? resp.substring(idx, end) : resp.substring(idx);
      copsOper = extractQuotedText(line);
    }
  } else if (!hasModemError(resp) && resp.length() == 0) {
    logTime();
    Serial.println("[OPERATOR] AT+COPS? timeout, skipping further operator queries");
    return;
  }

  // AT+CSPN? membaca Service Provider Name dari kartu SIM (untuk konfirmasi by.U)
  if (sendATCommand("AT+CSPN?", "OK", AT_TIMEOUT_MS, resp)) {
    int idx = resp.indexOf("+CSPN:");
    if (idx >= 0) {
      int end = resp.indexOf('\n', idx);
      String line = (end >= 0) ? resp.substring(idx, end) : resp.substring(idx);
      simSpn = extractQuotedText(line);
    }
  }

  bool isTelkomselHost = (copsOper == "51010") || containsIgnoreCase(copsOper, "telkomsel");
  bool spnConfirmsNonByU = (simSpn.length() > 0) && !isByuBrandText(simSpn);
  bool copsConfirmsOtherNet = (copsOper.length() > 0) && !isTelkomselHost && !isByuBrandText(copsOper);

  if (isByuBrandText(simSpn) || isByuBrandText(copsOper)) {
    simVerifiedByU = true;
    if (lastKnownSimId.length() > 0) {
      verifiedByUSimId = lastKnownSimId;
    }
    currentOperator = "by.U";
  } else if (spnConfirmsNonByU || copsConfirmsOtherNet) {
    // Bukti SIM/jaringan bukan by.U: jangan pertahankan identitas by.U lama
    resetByuVerification();
    currentOperator = (copsOper.length() > 0) ? copsOper : simSpn;
  } else if (simVerifiedByU && (verifiedByUSimId.length() == 0 || verifiedByUSimId == lastKnownSimId) &&
             (isTelkomselHost || copsOper.length() == 0)) {
    // Pertahankan identitas by.U hanya bila SIM yang sama sudah terverifikasi dari CSPN/USSD
    currentOperator = "by.U";
  } else if (copsOper.length() > 0) {
    currentOperator = copsOper;
  } else if (simSpn.length() > 0) {
    currentOperator = simSpn;
  } else {
    currentOperator = "";
  }

  logTime();
  Serial.print("[OPERATOR] COPS=");
  Serial.print(copsOper.length() ? copsOper : "unknown");
  Serial.print(" | CSPN=");
  Serial.print(simSpn.length() ? simSpn : "unknown");
  Serial.print(" | VerifiedByU=");
  Serial.print(simVerifiedByU ? "yes" : "no");
  Serial.print(" -> ");
  Serial.println(currentOperator.length() ? currentOperator : "unknown");
}

void readSignalQuality() {
  String resp;
  resp.reserve(256);
  if (!sendATCommand("AT+CSQ", "OK", AT_TIMEOUT_MS, resp)) {
    currentSignal = -1;
    hasValidSignal = false;
    logTime();
    Serial.println("[SIGNAL] AT+CSQ failed -> unknown");
    return;
  }

  int idx = resp.indexOf("+CSQ:");
  if (idx < 0) {
    currentSignal = -1;
    hasValidSignal = false;
    logTime();
    Serial.println("[SIGNAL] Parse failed -> unknown");
    return;
  }

  int comma = resp.indexOf(',', idx);
  if (comma < 0) {
    currentSignal = -1;
    hasValidSignal = false;
    logTime();
    Serial.println("[SIGNAL] Invalid format -> unknown");
    return;
  }

  String rssiStr = resp.substring(idx + 5, comma);
  rssiStr.trim();
  if (!isDigitsOnly(rssiStr)) {
    currentSignal = -1;
    hasValidSignal = false;
    logTime();
    Serial.println("[SIGNAL] Non-numeric CSQ -> unknown");
    return;
  }

  int rssi = rssiStr.toInt();
  if (rssi >= 0 && rssi <= 31) {
    currentSignal = rssi;
    hasValidSignal = true;
    int dbm = -113 + (2 * rssi);
    logTime();
    Serial.print("[SIGNAL] CSQ=");
    Serial.print(rssi);
    Serial.print(" (");
    Serial.print(dbm);
    Serial.println(" dBm)");
  } else {
    // Nilai 99 atau di luar rentang 0..31 dianggap tidak diketahui
    currentSignal = -1;
    hasValidSignal = false;
    logTime();
    Serial.print("[SIGNAL] CSQ=");
    Serial.print(rssi);
    Serial.println(" (unknown)");
  }
}

// ============================================================================
// 6. PARSING USSD KUOTA & TANGGAL INDONESIA (BY.U)
// ============================================================================
bool isHexString(const String& s) {
  if (s.length() < 4 || (s.length() % 4) != 0) return false;
  for (size_t i = 0; i < s.length(); ++i) {
    if (!isxdigit(static_cast<unsigned char>(s[i]))) return false;
  }
  return true;
}

int hexVal(char c) {
  if (c >= '0' && c <= '9') return c - '0';
  if (c >= 'a' && c <= 'f') return 10 + (c - 'a');
  if (c >= 'A' && c <= 'F') return 10 + (c - 'A');
  return 0;
}

String decodeUcs2Hex(const String& hex) {
  String out;
  out.reserve(hex.length() / 4);
  for (size_t i = 0; i + 3 < hex.length(); i += 4) {
    uint16_t code = (hexVal(hex[i]) << 12) |
                    (hexVal(hex[i + 1]) << 8) |
                    (hexVal(hex[i + 2]) << 4) |
                    hexVal(hex[i + 3]);
    if (code >= 0x20 && code <= 0x7E) {
      out += static_cast<char>(code);
    } else if (code == '\n' || code == '\r') {
      out += ' ';
    }
  }
  return out;
}

// Cari kutip penutup URC +CUSD: <m>,"<pesan>",<dcs>\r\n (tidak terjebak kutip dari URC lain)
int findCusdClosingQuote(const String& buf, int q1) {
  for (int i = q1 + 1; i < buf.length(); ++i) {
    if (buf[i] != '"') continue;

    int j = i + 1;
    while (j < buf.length() && buf[j] == ' ') ++j;
    if (j >= buf.length()) return -1;

    if (buf[j] == '\r' || buf[j] == '\n') {
      return i;
    }
    if (buf[j] == ',') {
      int k = j + 1;
      while (k < buf.length() && (buf[k] == ' ' || isdigit(static_cast<unsigned char>(buf[k])))) {
        ++k;
      }
      if (k >= buf.length()) return -1;
      if (buf[k] == '\r' || buf[k] == '\n') {
        return i;
      }
    }
  }
  return -1;
}

bool hasCompleteCusdAt(const String& buf, int idx) {
  if (idx < 0) return false;
  int lineEnd = buf.indexOf('\n', idx);
  int q1 = buf.indexOf('"', idx);
  if (q1 < 0 || (lineEnd >= 0 && q1 > lineEnd)) {
    return lineEnd >= 0;
  }
  int q2 = findCusdClosingQuote(buf, q1);
  if (q2 < 0) return false;
  return buf.indexOf('\n', q2) >= 0;
}

int findLatestCompleteCusdStart(const String& buf, int startPos = 0) {
  int latest = -1;
  int pos = startPos;
  while (pos >= 0 && pos < static_cast<int>(buf.length())) {
    int idx = buf.indexOf("+CUSD:", pos);
    if (idx < 0) break;
    if (!hasCompleteCusdAt(buf, idx)) break;
    latest = idx;

    int lineEnd = buf.indexOf('\n', idx);
    int q1 = buf.indexOf('"', idx);
    if (q1 >= 0 && (lineEnd < 0 || q1 < lineEnd)) {
      int q2 = findCusdClosingQuote(buf, q1);
      int afterQ2 = (q2 >= 0) ? buf.indexOf('\n', q2) : -1;
      pos = (afterQ2 >= 0) ? (afterQ2 + 1) : static_cast<int>(buf.length());
    } else {
      pos = (lineEnd >= 0) ? (lineEnd + 1) : static_cast<int>(buf.length());
    }
  }
  return latest;
}

bool hasCompleteCusdResponse(const String& buf, int startPos = 0) {
  return findLatestCompleteCusdStart(buf, startPos) >= 0;
}

bool isValidDcs(int dcs) {
  // 3GPP TS 23.038: 0..15 = GSM 7-bit (1 = English, 15 = unspecified),
  // 16..17 = GSM/UCS2 + language, 64..79 = General Data Coding (72 = UCS2),
  // 240..247 = Data coding / message class.
  return (dcs >= 0 && dcs <= 17) ||
         (dcs >= 64 && dcs <= 79) ||
         (dcs >= 240 && dcs <= 247);
}

bool parseCusdUrcAt(const String& buf, int idx, int& status, String& message, int& dcs) {
  if (idx < 0) return false;

  int lineEnd = buf.indexOf('\n', idx);
  int firstComma = buf.indexOf(',', idx);
  int statusEnd = (firstComma >= 0 && (lineEnd < 0 || firstComma < lineEnd)) ? firstComma : lineEnd;
  String statusStr = (statusEnd >= 0) ? buf.substring(idx + 6, statusEnd) : buf.substring(idx + 6);
  statusStr.trim();
  if (!isDigitsOnly(statusStr)) return false;

  status = statusStr.toInt();
  if (status < 0 || status > 4) return false;

  dcs = 15;
  message = "";

  int q1 = buf.indexOf('"', idx);
  if (q1 < 0 || (lineEnd >= 0 && q1 > lineEnd)) {
    return true;
  }

  int q2 = findCusdClosingQuote(buf, q1);
  if (q2 <= q1) return false;

  String rawMsg = buf.substring(q1 + 1, q2);
  int commaAfter = buf.indexOf(',', q2);
  int endAfterQ2 = buf.indexOf('\n', q2);
  if (commaAfter >= 0 && (endAfterQ2 < 0 || commaAfter < endAfterQ2)) {
    String dcsStr = (endAfterQ2 >= 0) ? buf.substring(commaAfter + 1, endAfterQ2) : buf.substring(commaAfter + 1);
    dcsStr.trim();
    if (!isDigitsOnly(dcsStr)) return false;
    dcs = dcsStr.toInt();
  }
  if (!isValidDcs(dcs)) return false;

  bool isUcs2Dcs = (dcs == 17 || (dcs >= 72 && dcs <= 75));
  bool looksLikeUcs2Hex = isHexString(rawMsg) && rawMsg.length() >= 8 && rawMsg.startsWith("00");
  if ((isUcs2Dcs && isHexString(rawMsg)) || looksLikeUcs2Hex) {
    message = decodeUcs2Hex(rawMsg);
  } else {
    message = rawMsg;
  }
  message.replace("\r", " ");
  message.replace("\n", " ");
  message.trim();
  return true;
}

bool parseCusdUrc(const String& buf, int& status, String& message, int& dcs, int startPos = 0) {
  int idx = findLatestCompleteCusdStart(buf, startPos);
  if (idx < 0) {
    idx = buf.indexOf("+CUSD:", startPos);
  }
  return parseCusdUrcAt(buf, idx, status, message, dcs);
}

bool isValidCalendarDate(int year, int month, int day) {
  if (year < 2020 || year > 2100 || month < 1 || month > 12 || day < 1) {
    return false;
  }
  int daysInMonth[] = {31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31};
  bool leap = (year % 4 == 0 && year % 100 != 0) || (year % 400 == 0);
  if (leap && month == 2) {
    return day <= 29;
  }
  return day <= daysInMonth[month - 1];
}

String formatIsoDate(int year, int month, int day) {
  char buf[16];
  snprintf(buf, sizeof(buf), "%04d-%02d-%02d", year, month, day);
  return String(buf);
}

int parseIndonesianMonth(const String& token) {
  if (token == "jan" || token == "januari") return 1;
  if (token == "feb" || token == "februari") return 2;
  if (token == "mar" || token == "maret") return 3;
  if (token == "apr" || token == "april") return 4;
  if (token == "mei" || token == "may") return 5;
  if (token == "jun" || token == "juni") return 6;
  if (token == "jul" || token == "juli") return 7;
  if (token == "agu" || token == "agt" || token == "agustus" || token == "aug") return 8;
  if (token == "sep" || token == "sept" || token == "september") return 9;
  if (token == "okt" || token == "oktober" || token == "oct") return 10;
  if (token == "nov" || token == "november") return 11;
  if (token == "des" || token == "desember" || token == "dec") return 12;
  return 0;
}

bool parseExpiryAt(const String& text, int start, String& iso, int& endPos) {
  int pos = start;
  while (isdigit((unsigned char)text[pos])) ++pos;
  int firstLength = pos - start;
  if (firstLength < 1 || (firstLength > 2 && firstLength != 4)) return false;
  int first = text.substring(start, pos).toInt();
  char sep = text[pos];
  if (sep != '/' && sep != '-' && sep != ' ') return false;
  ++pos;
  int middle = pos;
  while (isalnum((unsigned char)text[pos])) ++pos;
  if (pos == middle || text[pos] != sep) return false;
  String token = text.substring(middle, pos);
  int month = parseIndonesianMonth(token);
  if (!month) {
    if (token.length() != 2 || !isdigit((unsigned char)token[0]) ||
        !isdigit((unsigned char)token[1])) return false;
    month = token.toInt();
  }
  int last = ++pos;
  while (isdigit((unsigned char)text[pos])) ++pos;
  bool isoOrder = firstLength == 4;
  if (pos - last != (isoOrder ? 2 : 4) || isalpha((unsigned char)text[pos])) return false;
  int tail = text.substring(last, pos).toInt();
  int year = isoOrder ? first : tail;
  int day = isoOrder ? tail : first;
  if (!isValidCalendarDate(year, month, day)) return false;
  endPos = pos;
  iso = formatIsoDate(year, month, day);
  return true;
}

// Gunakan hanya tanggal yang mengikuti keterangan masa aktif.
// Tanggal pembelian, promo, atau tanggal tanpa konteks tidak boleh dipilih.
bool extractValidExpiryDate(const String& lower, String& outIsoDate) {
  const char* labels[] = {
    "aktif sampai dengan", "aktif sampai", "aktif hingga", "berlaku sampai dengan",
    "berlaku sampai", "berlaku hingga", "berakhir pada", "berakhir", "masa aktif",
    "kedaluwarsa", "kadaluarsa"
  };
  String result;
  for (int i = 0; i < lower.length(); ++i) {
    if (i && isalnum((unsigned char)lower[i - 1])) continue;
    // Setelah masa aktif ditemukan, tanggal lain bisa muncul tanpa label kedua.
    if (result.length() && isdigit((unsigned char)lower[i])) {
      String other;
      int endPos;
      if (parseExpiryAt(lower, i, other, endPos)) {
        if (other != result) return false;
        i = endPos - 1;
      }
      continue;
    }
    for (const char* label : labels) {
      if (lower[i] != label[0] || !lower.startsWith(label, i)) continue;
      int pos = i + strlen(label);
      if (isalnum((unsigned char)lower[pos])) continue;
      while (lower[pos] == ' ' || lower[pos] == ':') ++pos;
      if (lower.startsWith("tanggal ", pos)) pos += 8;
      // "Masa aktif sampai ..." juga memuat label yang lebih spesifik.
      if (!isdigit((unsigned char)lower[pos])) continue;
      String candidate;
      int endPos;
      if (!parseExpiryAt(lower, pos, candidate, endPos)) return false;
      pos = endPos;
      while (lower[pos] == ' ' || lower[pos] == ',') ++pos;
      if (lower.startsWith("atau ", pos) || lower.startsWith("s/d ", pos) ||
          lower[pos] == '-' || lower[pos] == '/') return false;
      if (isdigit((unsigned char)lower[pos])) {
        while (isdigit((unsigned char)lower[pos])) ++pos;
        if (lower[pos] != ':') return false;  // Izinkan jam, jangan memilih satu dari dua tanggal.
      }
      if (result.length() && result != candidate) return false;
      result = candidate;
      i = endPos - 1;
      break;
    }
  }
  outIsoDate = result;
  return result.length() != 0;
}

// Hanya untuk log serial. Jangan ubah teks yang dipakai parser atau kirim teks ini ke API.
String maskedUssdMessage(const String& message) {
  String safe = message;
  for (int i = 0; i < message.length();) {
    if (!isdigit((unsigned char)message[i])) {
      ++i;
      continue;
    }
    int start = i;
    int digits = 0;
    while (i < message.length()) {
      char c = message[i];
      if (isdigit((unsigned char)c)) ++digits;
      else if (c != ' ' && c != '-' && c != '(' && c != ')' && c != '.') break;
      ++i;
    }
    // Pertahankan tanggal dengan tanda hubung, termasuk jika diikuti jam.
    bool date = digits >= 8 && (message[start + 2] == '-' || message[start + 4] == '-') &&
                (message[start + 5] == '-' || message[start + 7] == '-') &&
                (digits == 8 || (digits == 10 && message[i] == ':'));
    if (digits >= 7 && !date) {
      for (int j = start; j < i; ++j) {
        if (isdigit((unsigned char)message[j])) safe.setCharAt(j, '*');
      }
    }
  }
  return safe;
}

bool hasAnyKeyword(const String& text, const char* const* words, size_t count) {
  for (size_t i = 0; i < count; ++i) {
    if (text.indexOf(words[i]) >= 0) return true;
  }
  return false;
}

// Abaikan angka yang berada di konteks penawaran pembelian/harga paket
// Batasi konteks pada kalimat nilai kuota agar "Dibeli ... . Sisa ..." tetap terbaca.
// Saring juga tanggal di kalimat yang sama sebelum mencari masa aktif.
bool filterUssdOffers(String& lower) {
  const char* offerWords[] = {
    "beli", "aktifkan", "daftar", "promo", "diskon", "penawaran",
    "rp.", "rp ", "mulai ", "hanya ", "cuma ", "pilih paket"
  };
  int start = 0;
  for (int i = 0; i <= lower.length(); ++i) {
    char c = lower[i];
    if (c == '.') {
      // Jangan memotong angka desimal, nama by.U, atau harga Rp. 10.000.
      if (i > 0 && isalnum((unsigned char)lower[i - 1]) &&
          isalnum((unsigned char)lower[i + 1])) continue;
      if (i >= 2 && lower.startsWith("rp.", i - 2)) continue;
    } else if (i < lower.length() && c != ';' && c != '!' && c != '?') {
      continue;
    }
    if (i > start) {
      String sentence = lower.substring(start, i);
      if (sentence.length() != i - start) return false;
      if (hasAnyKeyword(sentence, offerWords, sizeof(offerWords) / sizeof(offerWords[0]))) {
        for (int j = start; j < i; ++j) lower.setCharAt(j, ' ');
      }
    }
    start = i + 1;
  }
  return true;
}

// Parsing ketat: hanya menerima jika kuota & masa aktif valid (bukan promo/error/menu).
bool parseByuUssdQuota(const String& text, float& outQuotaGb, String& outExpiredDate) {
  outQuotaGb = 0.0f;
  outExpiredDate = "";

  String lower = text;
  lower.toLowerCase();

  const char* errorWords[] = {
    "gagal", "error", "maaf", "tidak dapat", "coba lagi",
    "gangguan", "tidak tersedia", "tidak terdaftar", "invalid"
  };
  const char* positiveWords[] = {"sisa", "kuota utama", "kuota internet"};
  if (hasAnyKeyword(lower, errorWords, sizeof(errorWords) / sizeof(errorWords[0])) ||
      !filterUssdOffers(lower) ||
      !hasAnyKeyword(lower, positiveWords, sizeof(positiveWords) / sizeof(positiveWords[0]))) {
    return false;
  }

  // Masa aktif wajib terbaca valid; jika tidak, seluruh pemeriksaan ditandai failed
  if (!extractValidExpiryDate(lower, outExpiredDate)) {
    return false;
  }

  bool foundQuota = false;

  for (int i = 0; i < lower.length(); ++i) {
    if (!isdigit(static_cast<unsigned char>(lower[i]))) continue;
    if (i > 0 && (isalnum((unsigned char)lower[i - 1]) || lower[i - 1] == '-' ||
                  lower[i - 1] == '.' || lower[i - 1] == ',')) continue;

    int numStart = i;
    bool seenSep = false;
    while (i < lower.length()) {
      char c = lower[i];
      if (isdigit(static_cast<unsigned char>(c))) {
        ++i;
      } else if ((c == '.' || c == ',') && !seenSep &&
                 i + 1 < lower.length() && isdigit(static_cast<unsigned char>(lower[i + 1]))) {
        seenSep = true;
        ++i;
      } else {
        break;
      }
    }

    String numStr = lower.substring(numStart, i);
    numStr.replace(',', '.');

    int unitPos = i;
    while (unitPos < lower.length() && lower[unitPos] == ' ') ++unitPos;
    if (unitPos + 1 >= lower.length()) continue;

    String unit = lower.substring(unitPos, unitPos + 2);
    if (unit != "gb" && unit != "mb" && unit != "kb") continue;
    if (unitPos + 2 < lower.length() && isalpha(static_cast<unsigned char>(lower[unitPos + 2]))) continue;

    float val = numStr.toFloat();
    float gb = (unit == "gb") ? val : (unit == "mb" ? val / 1024.0f : val / (1024.0f * 1024.0f));
    if (gb < 0.0f || gb > 10000.0f || foundQuota) return false;
    if (gb == 0.0f && lower.indexOf("sisa") < 0) return false;
    outQuotaGb = gb;
    foundQuota = true;
  }

  if (foundQuota) return true;

  outExpiredDate = "";
  return false;
}

// ============================================================================
// 7. STATE MACHINE USSD NON-BLOCKING
// ============================================================================
bool hasUndeliveredSuccessQuota() {
  return (pendingQuotaStatus == "success" &&
          hasPendingQuotaValue &&
          pendingExpiredDate.length() > 0);
}

void cancelUssdSession() {
  String resp;
  resp.reserve(128);
  sendATCommand("AT+CUSD=2", "OK", 1000UL, resp, false);
}

void failUssdSession(const char* reason, bool markDirty = true) {
  logTime();
  Serial.println(reason);

  ussdSessionDirty = markDirty;
  ussdOkEndPos = -1;
  if (hasUndeliveredSuccessQuota()) {
    logTime();
    Serial.println("[USSD] Preserving pending valid quota until delivered");
  } else {
    pendingQuotaStatus = "failed";
    hasPendingQuotaValue = false;
    pendingExpiredDate = "";
    ++quotaGeneration;
  }
  ussdState = USSD_IDLE;
}

bool sendUssdStep(size_t stepIdx) {
  char cmd[48];
  snprintf(cmd, sizeof(cmd), "AT+CUSD=1,\"%s\",15", USSD_STEPS[stepIdx]);

  logTime();
  Serial.print("[USSD] Step ");
  Serial.println(stepIdx + 1);

  ussdResp = "";
  ussdResp.reserve(256);
  ussdOkEndPos = -1;
  drainModemInput();
  if (modemRestarted) {
    failUssdSession("[USSD] Modem restart");
    return false;
  }
  ussdSessionDirty = true;
  modem.println(cmd);
  ussdStepStartMs = millis();
  ussdState = USSD_WAIT_AT_OK;
  return true;
}

void beginUssdFirstStep() {
  String resp;
  resp.reserve(128);
  drainModemInput();
  if (!sendATCommand("AT+CSCS=\"IRA\"", "OK", AT_TIMEOUT_MS, resp)) {
    failUssdSession("[USSD] CSCS failed");
    return;
  }

  ussdSessionStartMs = millis();
  ussdStepIndex = 0;
  ussdFinalMessage = "";
  ussdLastStatus = -1;
  sendUssdStep(0);
}

void startUssdQuotaCheck() {
  if (ussdState != USSD_IDLE) return;

  logTime();
  Serial.println("[USSD] Starting quota check...");
  if (!checkNetworkRegistered()) {
    failUssdSession("[USSD] Network not registered, aborting", ussdSessionDirty);
    return;
  }

  if (ussdSessionDirty) {
    logTime();
    Serial.println("[USSD] Cleaning previous dirty session (AT+CUSD=2 + settle)...");
    cancelUssdSession();
    ussdCancelStartMs = millis();
    ussdState = USSD_WAIT_CANCEL_SETTLE;
    return;
  }

  beginUssdFirstStep();
}

void stepUssdStateMachine() {
  if (ussdState == USSD_IDLE) return;

  unsigned long now = millis();

  if (ussdState == USSD_WAIT_CANCEL_SETTLE) {
    drainModemInput();
    if (modemRestarted) {
      failUssdSession("[USSD] Modem restart");
      return;
    }
    if (now - ussdCancelStartMs >= USSD_CANCEL_SETTLE_MS) {
      drainModemInput();
      ussdSessionDirty = false;
      beginUssdFirstStep();
    }
    return;
  }

  while (modem.available()) {
    char c = readModemByte();
    if (ussdResp.length() < MAX_MODEM_RESP_LEN) {
      ussdResp += c;
    }
  }
  if (modemRestarted) {
    failUssdSession("[USSD] Modem restart");
    return;
  }
  if (now - ussdSessionStartMs >= USSD_SESSION_MAX_MS) {
    failUssdSession("[USSD] Session total timeout", true);
    return;
  }

  if (hasModemError(ussdResp)) {
    failUssdSession("[USSD] Modem returned error", true);
    return;
  }

  if (ussdState == USSD_WAIT_AT_OK) {
    int okEnd = findExactLineEnd(ussdResp, "OK");
    if (okEnd >= 0) {
      logTime();
      Serial.println("[USSD] AT+CUSD -> OK");
      ussdOkEndPos = okEnd;
      ussdState = USSD_WAIT_URC;
    } else if (now - ussdStepStartMs >= USSD_AT_OK_TIMEOUT_MS) {
      if (hasCompleteCusdResponse(ussdResp, 0)) {
        // Jangan buang respons +CUSD yang valid jika tiba tanpa/mendahului OK
        logTime();
        Serial.println("[USSD] +CUSD received before/without OK, proceeding");
        ussdOkEndPos = -1;
        ussdState = USSD_WAIT_URC;
      } else if (ussdStepIndex != 0 || now - ussdStepStartMs >= USSD_STEP_TIMEOUT_MS) {
        // Tunggu balasan awal *888# sampai batas waktu langkah pertama.
        failUssdSession("[USSD] AT+CUSD OK timeout", true);
        return;
      }
    }
  }

  if (ussdState == USSD_WAIT_URC) {
    int parseIdx = -1;
    if (ussdOkEndPos >= 0) {
      parseIdx = findLatestCompleteCusdStart(ussdResp, ussdOkEndPos);
      if (parseIdx < 0) {
        int preOkIdx = findLatestCompleteCusdStart(ussdResp, 0);
        if (preOkIdx >= 0 && preOkIdx < ussdOkEndPos) {
          int preStatus = -1;
          int preDcs = 15;
          String preMsg;
          if (parseCusdUrcAt(ussdResp, preOkIdx, preStatus, preMsg, preDcs) &&
              preStatus == 2 && preMsg.length() == 0) {
            // URC +CUSD: 2 kosong sebelum OK berasal dari pembatalan sesi sebelumnya
            logTime();
            Serial.println("[USSD] Ignored stale pre-OK +CUSD: 2");
            ussdResp = ussdResp.substring(ussdOkEndPos);
            ussdOkEndPos = 0;
          } else {
            // Respons valid datang mendahului OK: pertahankan
            parseIdx = preOkIdx;
          }
        }
      }
    } else {
      parseIdx = findLatestCompleteCusdStart(ussdResp, 0);
    }

    if (parseIdx < 0) {
      if (now - ussdStepStartMs >= USSD_STEP_TIMEOUT_MS) {
        failUssdSession("[USSD] +CUSD response timeout", true);
      }
      return;
    }

    int dcs = 15;
    String msg;
    if (!parseCusdUrcAt(ussdResp, parseIdx, ussdLastStatus, msg, dcs)) {
      failUssdSession("[USSD] Invalid +CUSD URC", true);
      return;
    }

    if (ussdLastStatus == 2 && msg.length() == 0) {
      failUssdSession("[USSD] Terminated (m=2, no message)", false);
      return;
    }

    if (ussdLastStatus == 4) {
      failUssdSession("[USSD] Operation not supported (m=4)", false);
      return;
    }

    logTime();
    Serial.print("[USSD] Response (m=");
    Serial.print(ussdLastStatus);
    Serial.print(", dcs=");
    Serial.print(dcs);
    Serial.println(")");

    if (isByuBrandText(msg)) {
      simVerifiedByU = true;
      if (lastKnownSimId.length() > 0) {
        verifiedByUSimId = lastKnownSimId;
      }
      currentOperator = "by.U";
    }

    ussdFinalMessage = msg;

    if (ussdLastStatus == 1 && (ussdStepIndex + 1 < USSD_STEP_COUNT)) {
      ++ussdStepIndex;
      sendUssdStep(ussdStepIndex);
      return;
    }

    // Sesi selesai: m=0 atau m=2 (dengan pesan akhir) sudah ditutup jaringan; m=1 di langkah akhir ditandai dirty
    ussdSessionDirty = (ussdLastStatus == 1);

    logTime();
    Serial.print("[USSD] Pesan akhir (nomor disamarkan): ");
    Serial.println(maskedUssdMessage(ussdFinalMessage));

    float parsedQuotaGb = 0.0f;
    String parsedExpiry = "";
    if ((ussdLastStatus == 0 || ussdLastStatus == 2) &&
        parseByuUssdQuota(ussdFinalMessage, parsedQuotaGb, parsedExpiry)) {
      pendingQuotaStatus = "success";
      pendingQuotaGb = parsedQuotaGb;
      hasPendingQuotaValue = true;
      pendingExpiredDate = parsedExpiry;
      ++quotaGeneration;

      logTime();
      Serial.print("[USSD] Parsed quota: ");
      Serial.print(parsedQuotaGb, 3);
      Serial.println(" GB");
      logTime();
      Serial.print("[USSD] Tanggal masa aktif (tanpa jam): ");
      Serial.println(parsedExpiry);
    } else if (hasUndeliveredSuccessQuota()) {
      logTime();
      Serial.println("[USSD] Quota/expiry unreadable, preserving pending valid quota");
    } else {
      pendingQuotaStatus = "failed";
      hasPendingQuotaValue = false;
      pendingExpiredDate = "";
      ++quotaGeneration;
      logTime();
      Serial.println("[USSD] Quota/expiry unreadable (marked failed, no fake zero)");
    }

    ussdOkEndPos = -1;
    ussdState = USSD_IDLE;
  }
}

// ============================================================================
// 8. HTTP POST HEARTBEAT & TELEMETRI (A7670E -> FLASK)
// ============================================================================
String jsonEscape(const String& s) {
  String out;
  out.reserve(s.length());
  for (size_t i = 0; i < s.length(); ++i) {
    char c = s[i];
    if (c == '"' || c == '\\') out += '\\';
    if (static_cast<unsigned char>(c) >= 0x20) out += c;
  }
  return out;
}

String buildTelemetryPayload() {
  String json;
  json.reserve(256);
  json = "{";
  json += "\"device_id\":\"";
  json += DEVICE_ID;
  json += "\",\"source\":\"hardware\"";

  json += ",\"operator\":";
  if (currentOperator.length() > 0) {
    json += "\"";
    json += jsonEscape(currentOperator);
    json += "\"";
  } else {
    json += "null";
  }

  json += ",\"signal\":";
  if (hasValidSignal) {
    json += String(currentSignal);
  } else {
    json += "null";
  }

  json += ",\"quota_status\":\"";
  json += pendingQuotaStatus;
  json += "\"";

  json += ",\"quota\":";
  if (pendingQuotaStatus == "success" && hasPendingQuotaValue) {
    json += String(pendingQuotaGb, 3);
  } else {
    json += "null";
  }

  json += ",\"expired_date\":";
  if (pendingQuotaStatus == "success" && pendingExpiredDate.length() > 0) {
    json += "\"";
    json += jsonEscape(pendingExpiredDate);
    json += "\"";
  } else {
    json += "null";
  }

  json += "}";
  return json;
}

void rejectSensorPacket(const char* reason) {
  gatewayServer.send(400, "application/json", String("{\"error\":\"") + reason + "\"}");
}

void receiveSensorPacket() {
  String contentType = gatewayServer.header("Content-Type");
  int separator = contentType.indexOf(';');
  if (separator >= 0) contentType.remove(separator);
  contentType.trim();
  if (!contentType.equalsIgnoreCase("application/json")) return rejectSensorPacket("content_type");
  String body = gatewayServer.arg("plain");
  if (!body.length() || body.length() > 384 || body.length() != gatewayServer.clientContentLength()) {
    return rejectSensorPacket("body_length");
  }
  JsonDocument packet;
  if (deserializeJson(packet, body, DeserializationOption::NestingLimit(2)) || !packet.is<JsonObject>()) {
    return rejectSensorPacket("json");
  }
  if (packet["device_id"] != DEVICE_ID || !packet["sequence"].is<int>() ||
      packet["sequence"].as<int>() < 1 || packet["sequence"].as<int>() > 1000000) {
    return rejectSensorPacket("device_or_sequence");
  }
  if (!packet["temperature"].is<double>() || !packet["humidity"].is<double>()) {
    return rejectSensorPacket("measurement_type");
  }
  double temperature = packet["temperature"].as<double>();
  double humidity = packet["humidity"].as<double>();
  if (!std::isfinite(temperature) || temperature < -50 || temperature > 100 ||
      !std::isfinite(humidity) || humidity < 0 || humidity > 100) {
    return rejectSensorPacket("measurement_value");
  }
  xSemaphoreTake(sensorPacketMutex, portMAX_DELAY);
  if (pendingSensorPacket) {
    xSemaphoreGive(sensorPacketMutex);
    gatewayServer.send(503, "application/json", "{\"error\":\"gateway_busy\"}");
    return;
  }
  pendingSensorPayload = body;
  pendingSensorPacket = true;
  xSemaphoreGive(sensorPacketMutex);
  JsonDocument ack;
  ack["scope"] = "local";
  ack["device_id"] = DEVICE_ID;
  ack["sequence"] = packet["sequence"];
  String response;
  serializeJson(ack, response);
  gatewayServer.send(200, "application/json", response);
  logTime();
  Serial.printf("[GATEWAY] queued NODE-001 sequence=%d\n", packet["sequence"].as<int>());
}

void closeHttpSession() {
  String resp;
  resp.reserve(128);
  sendATCommand("AT+HTTPTERM", "OK", 1500UL, resp);
}

// Return HTTP status from POST URC; modem may report response size as "chunk".
int postStatus(const String& buf, String* actionLine = nullptr) {
  int pos = buf.indexOf("+HTTPACTION:");
  if (pos < 0) return 0;
  int nl = buf.indexOf('\n', pos);
  if (nl < 0) return 0;
  String line = buf.substring(pos, nl);
  line.trim();
  if (actionLine) *actionLine = line;
  const char* fields = line.c_str() + strlen("+HTTPACTION:");
  int method = -1;
  int status = 0;
  char responseSize[24] = {};
  char trailing = '\0';
  if (sscanf(fields, " %d , %d , %23s %c", &method, &status, responseSize, &trailing) != 3 ||
      method != 1 || status < 100 || status > 599 ||
      (strcmp(responseSize, "chunk") != 0 && !isDigitsOnly(String(responseSize)))) return 0;
  return status;
}

bool sendHeartbeat(bool& submitted) {

  String resp;
  resp.reserve(256);

  // Snapshot status & generasi kuota sebelum transaksi HTTP dimulai
  uint32_t sentGeneration = quotaGeneration;
  String sentQuotaStatus = pendingQuotaStatus;
  xSemaphoreTake(sensorPacketMutex, portMAX_DELAY);
  bool sendingSensorPacket = pendingSensorPacket;
  String payload;
  if (sendingSensorPacket) {
    payload = pendingSensorPayload;
  } else {
    payload = buildTelemetryPayload();
  }
  xSemaphoreGive(sensorPacketMutex);

  closeHttpSession();

  // Kirim nama domain Vercel saat negosiasi TLS pada konteks 0.
  if (!sendATCommand("AT+CSSLCFG=\"enableSNI\",0,1", "OK", AT_TIMEOUT_MS, resp)) {
    logTime();
    Serial.println("[HTTP] Gagal mengaktifkan TLS SNI");
    return false;
  }

  logTime();
  Serial.println("[HTTP] Initializing...");
  if (!sendATCommand("AT+HTTPINIT", "OK", HTTP_INIT_TIMEOUT_MS, resp)) {
    logTime();
    Serial.println(hasModemError(resp) ? "[HTTP] HTTPINIT rejected" : "[HTTP] HTTPINIT timeout");
    closeHttpSession();
    return false;
  }

  if (!sendATCommand("AT+HTTPPARA=\"SSLCFG\",0", "OK", AT_TIMEOUT_MS, resp)) {
    logTime();
    Serial.println("[HTTP] SSLCFG failed");
    closeHttpSession();
    return false;
  }

  const char* targetUrl = sendingSensorPacket ? NODE001_DEMO_SENSOR_URL : "https://quotanode-cloud.vercel.app/api/data";
  String urlCmd = String("AT+HTTPPARA=\"URL\",\"") + targetUrl + "\"";
  if (!sendATCommand(urlCmd.c_str(), "OK", AT_TIMEOUT_MS, resp)) {
    logTime();
    Serial.println("[HTTP] URL setup failed");
    closeHttpSession();
    return false;
  }

  if (!sendATCommand("AT+HTTPPARA=\"CONTENT\",\"application/json\"", "OK", AT_TIMEOUT_MS, resp)) {
    logTime();
    Serial.println("[HTTP] CONTENT setup failed");
    closeHttpSession();
    return false;
  }

  if (!sendingSensorPacket) {
    String authCmd = String("AT+HTTPPARA=\"USERDATA\",\"X-API-Key: ") + NODE_API_TOKEN + "\"";
    if (!sendATCommand(authCmd.c_str(), "OK", AT_TIMEOUT_MS, resp)) {
      logTime();
      Serial.println("[HTTP] Gagal memasang header autentikasi");
      closeHttpSession();
      return false;
    }
  }

  char dataCmd[40];
  snprintf(dataCmd, sizeof(dataCmd), "AT+HTTPDATA=%u,5000", static_cast<unsigned>(payload.length()));

  if (!sendATCommand(dataCmd, "DOWNLOAD", 5000UL, resp)) {
    logTime();
    Serial.println("[HTTP] HTTPDATA DOWNLOAD prompt failed");
    closeHttpSession();
    return false;
  }

  resp = "";
  modem.print(payload);
  if (!waitModemToken("OK", resp, 5000UL)) {
    logTime();
    Serial.println("[HTTP] Payload upload failed");
    closeHttpSession();
    return false;
  }

  logTime();
  Serial.println("[HTTP] Sending heartbeat...");
  // Setelah POST dimulai, timeout tidak membuktikan server gagal menerima data.
  submitted = true;
  if (!sendATCommand("AT+HTTPACTION=1", "OK", 5000UL, resp)) {
    logTime();
    Serial.println("[HTTP] AT+HTTPACTION failed");
    closeHttpSession();
    return false;
  }

  if (!hasCompleteLineAfter(resp, resp.indexOf("+HTTPACTION:"))) {
    if (!waitModemToken("+HTTPACTION:", resp, HTTP_ACTION_TIMEOUT_MS, true, true)) {
      logTime();
      Serial.println("[HTTP] +HTTPACTION timeout");
      closeHttpSession();
      return false;
    }
  }

  String actionLine;
  int statusCode = postStatus(resp, &actionLine);
  if (statusCode == 0) {
    logTime();
    Serial.print("[HTTP] Invalid +HTTPACTION response: ");
    if (actionLine.length()) Serial.println(actionLine);
    else Serial.println("URC missing or incomplete");
    logTime();
    Serial.print("[HTTP] AT response bytes=");
    Serial.println(resp.length());

    closeHttpSession();
    return false;
  }

  logTime();
  Serial.print("[HTTP] Response: ");
  Serial.println(statusCode);

  closeHttpSession();

  if (statusCode == 201 || statusCode == 200) {
    logTime();
    Serial.println("[HTTP] Heartbeat successful");
    // Reset status "success" maupun "failed" hanya jika payload generasi yang sama sudah terkirim
    if (!sendingSensorPacket && quotaGeneration == sentGeneration &&
        (sentQuotaStatus == "success" || sentQuotaStatus == "failed")) {
      pendingQuotaStatus = "unknown";
      hasPendingQuotaValue = false;
      pendingExpiredDate = "";
    }
    if (sendingSensorPacket) {
      xSemaphoreTake(sensorPacketMutex, portMAX_DELAY);
      pendingSensorPacket = false;
      pendingSensorPayload = "";
      xSemaphoreGive(sensorPacketMutex);
      logTime();
      Serial.println("[GATEWAY] Sensor packet accepted by server");
    }
    return true;
  }

  return false;
}

// ============================================================================
// 9. SETUP & MAIN LOOP (NON-BLOCKING & ANTI-KONFLIK UART)
// Jadwal memakai millis(). Transaksi HTTP masih menunggu respons dengan batas waktu.
// ============================================================================
void setup() {
  Serial.begin(115200);
  esp_reset_reason_t reason = esp_reset_reason();
  logTime();
  Serial.printf("[BOOT] ESP32 reset=%s (%d)\n", resetLabel(reason), (int)reason);
  logHealth();
  modem.setRxBufferSize(2048);
  modem.begin(115200, SERIAL_8N1, MODEM_RX, MODEM_TX);
  ussdResp.reserve(MAX_MODEM_RESP_LEN);

  Serial.println();
  logTime();
  Serial.println("=== QUOTANODE TELEMETRY & USSD MONITORING ===");
  logTime();
  Serial.println(FIRMWARE_MODE_DEV ? "[MODE] DEVELOPMENT" : "[MODE] NORMAL");
  WiFi.persistent(false);
  sensorPacketMutex = xSemaphoreCreateMutex();
  if (WiFi.mode(WIFI_AP) && WiFi.softAP(GATEWAY_WIFI_SSID, GATEWAY_WIFI_PASSWORD)) {
    const char* headers[] = {"Content-Type"};
    gatewayServer.collectHeaders(headers, 1);
    gatewayServer.on("/sensor", HTTP_POST, receiveSensorPacket);
    gatewayServer.begin();
    if (sensorPacketMutex && xTaskCreatePinnedToCore(gatewayServerTask, "gateway_http", 4096,
                                                     nullptr, 1, nullptr, 0) == pdPASS) {
      gatewayReady = true;
      Serial.printf("[GATEWAY] SSID=%s POST http://%s/sensor\n", GATEWAY_WIFI_SSID,
                    WiFi.softAPIP().toString().c_str());
    } else {
      Serial.println("[GATEWAY] HTTP task unavailable; local forwarding disabled");
    }
  } else {
    Serial.println("[GATEWAY] Wi-Fi AP start failed; modem monitoring remains enabled");
  }
  // Percobaan inisialisasi pertama berjalan di siklus heartbeat.
}

// Setelah restart modem, ulangi inisialisasi tanpa reset ESP32.
void recoverModem() {
  modemRestarted = false;
  modemReady = false;
  lastNetRegistered = false;
  firstSignalPending = firstOperatorPending = true;
  currentSignal = -1;
  hasValidSignal = false;
  currentOperator = "";
  resetByuVerification();
  ussdSessionDirty = false;
  logTime();
  Serial.println("[MODEM] *ATREADY detected, reinitializing on next cycle");
}

bool heartbeatCycle(bool& submitted) {
  if (!modemReady) modemReady = ensureModemReady(2);
  if (!modemReady || modemRestarted) return false;

  bool registered = checkNetworkRegistered();
  bool netChanged = registered != lastNetRegistered;
  lastNetRegistered = registered;
  if (!registered) {
    logTime();
    Serial.println("[NET] Registration unconfirmed, skipping HTTP");
    return false;
  }
  if (!packetAttached()) {
    logTime();
    Serial.println("[NET] Packet attach unconfirmed, skipping HTTP");
    return false;
  }

  unsigned long now = millis();
  if (firstSignalPending || now - lastSignalMs >= SIGNAL_INTERVAL_MS) {
    firstSignalPending = false;
    lastSignalMs = now;
    readSignalQuality();
  }
  if (firstOperatorPending || netChanged || currentOperator.length() == 0 ||
      (OPERATOR_INTERVAL_MS > 0 && now - lastOperatorMs >= OPERATOR_INTERVAL_MS)) {
    firstOperatorPending = false;
    lastOperatorMs = now;
    readOperatorInfo();
  }
  return !modemRestarted && sendHeartbeat(submitted);
}

void finishUssdAttempt() {
  lastUssdMs = millis();
  ussdRetry = pendingQuotaStatus == "failed" && !ussdTriedAgain;
  if (ussdRetry) {
    logTime();
    Serial.println("[USSD] One retry scheduled in 60s");
  }
}

void loop() {
  delay(1);
  if (millis() - lastHealthMs >= 60000UL) logHealth();

  // 1) Proses state machine USSD (non-blocking) sebelum cek jadwal heartbeat
  if (ussdState != USSD_IDLE) {
    stepUssdStateMachine();
    if (ussdState == USSD_IDLE) finishUssdAttempt();
    return;
  }
  drainModemInput();
  if (modemRestarted) recoverModem();

  // Jadwal lama untuk referensi
  // 2) Siklus Heartbeat 30 detik (prioritas utama; paksa tutup USSD jika masih menggantung)
  // Batas sesi ditangani state machine. Heartbeat menunggu UART bebas.
  unsigned long now = millis();
  unsigned long sinceEnd = now - lastHeartbeatEndMs;
  bool due = heartbeatRetry ? sinceEnd >= HEARTBEAT_RETRY_MS
                            : now - lastHeartbeatMs >= HEARTBEAT_INTERVAL_MS;
  bool sensorPacketDue = false;
  if (sensorPacketMutex) {
    xSemaphoreTake(sensorPacketMutex, portMAX_DELAY);
    sensorPacketDue = pendingSensorPacket;
    xSemaphoreGive(sensorPacketMutex);
  }
  if (firstCyclePending || (sensorPacketDue && sinceEnd >= HEARTBEAT_MIN_GAP_MS) ||
      (due && sinceEnd >= HEARTBEAT_MIN_GAP_MS)) {
    firstCyclePending = false;
    lastHeartbeatMs = now;
    bool submitted = false;
    bool sent = heartbeatCycle(submitted);
    if (!sent && !modemRestarted) {
      String ping;
      if (!sendATCommand("AT", "OK", 1500UL, ping)) {
        modemReady = false;
        lastNetRegistered = false;
        logTime();
        Serial.println("[MODEM] AT failed, will reinitialize");
      }
    }
    heartbeatRetry = !sent && !submitted && !heartbeatRetry;
    if (heartbeatRetry) {
      logTime();
      Serial.println("[HTTP] POST not submitted, one retry in 5s");
    } else if (!sent) {
      logTime();
      Serial.println("[HTTP] No confirmation, next regular cycle");
    }
    lastHeartbeatEndMs = millis();
    return;
  }

  // Jadwal lama untuk referensi
  // 3) Mulai sesi USSD hanya jika idle dan sisa waktu ke heartbeat cukup untuk 1 sesi penuh + margin
  // Sesi kini boleh melewati jadwal heartbeat. Hindari menunggu jendela 60s dalam interval 30s.
  bool quotaDue = firstUssdPending ||
                  now - lastUssdMs >= (ussdRetry ? USSD_RETRY_MS : USSD_INTERVAL_MS);
  if (sensorPacketMutex) {
    xSemaphoreTake(sensorPacketMutex, portMAX_DELAY);
    sensorPacketDue = pendingSensorPacket;
    xSemaphoreGive(sensorPacketMutex);
  }
  if (modemReady && lastNetRegistered && !heartbeatRetry && !sensorPacketDue && quotaDue &&
      !hasUndeliveredSuccessQuota()) {
    firstUssdPending = false;
    ussdTriedAgain = ussdRetry;
    ussdRetry = false;
    startUssdQuotaCheck();
    if (ussdState == USSD_IDLE) finishUssdAttempt();
  }
}
