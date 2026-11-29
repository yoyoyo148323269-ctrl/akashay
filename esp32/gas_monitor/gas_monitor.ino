/*
 * ESP32 Smart Gas Monitoring System - Upgraded Firmware
 * -------------------------------------------------------------------------
 * Preserves all original hardware pins, local safety LEDs, 16x2 I2C LCD
 * alternating screens, DHT11 handling, Wi-Fi Access Point configuration,
 * and local port 80 web server (/ and /data endpoints).
 *
 * Modifications from original Project_code.ino:
 *  1. Added HTTPClient support to POST sensor readings every 2 seconds to the
 *     Python FastAPI backend at http://192.168.4.2:8000/sensor-data.
 *  2. Configured explicit SoftAP IP (192.168.4.1 / 255.255.255.0) to match
 *     the laptop static IP (192.168.4.2) on the local AP subnet.
 *  3. Added station connection check (WiFi.softAPgetStationNum()) and short
 *     connect/read timeouts so failed or absent backend connections NEVER
 *     block sensor acquisition, LCD updates, or local safety LED alarms.
 *  4. Improved NAN handling for DHT11 (bounded consecutive-failure reset) and
 *     explicitly documented CH4/H2 values as raw 12-bit ADC counts (0-4095),
 *     not calibrated ppm.
 */

#include <WiFi.h>
#include <WebServer.h>
#include <HTTPClient.h>
#include <Wire.h>
#include <LiquidCrystal_I2C.h>
#include <DHT.h>

// ---------- LED PINS (PRESERVED) ----------
#define GREEN_LED_PIN 4
#define RED_LED_PIN   5

// ---------- THRESHOLDS (PRESERVED LOCAL SAFETY LOGIC) ----------
// Note: HYDROGEN_THRESHOLD is a raw 12-bit ADC threshold (0-4095), NOT ppm.
#define HYDROGEN_THRESHOLD 2200
#define TEMP_THRESHOLD     50.0

// ---------- SENSOR PINS (PRESERVED) ----------
#define METHANE_PIN  34
#define HYDROGEN_PIN 35
#define DHT_PIN      32
#define DHT_TYPE     DHT11

// ---------- LCD PINS (PRESERVED) ----------
#define SDA_PIN 21
#define SCL_PIN 22

LiquidCrystal_I2C lcd(0x27, 16, 2);

// ---------- WIFI ACCESS POINT (PRESERVED) ----------
const char* ap_ssid     = "ESP32_Gas_Monitor";
const char* ap_password = "12345678";

// Explicit SoftAP IP configuration matching laptop static IP 192.168.4.2
const IPAddress apIP(192, 168, 4, 1);
const IPAddress apGateway(192, 168, 4, 1);
const IPAddress apSubnet(255, 255, 255, 0);

// ---------- PYTHON BACKEND TELEMETRY CONFIG (NEW) ----------
const char* backendUrl = "http://192.168.4.2:8000/sensor-data";
const char* deviceId   = "esp32-gas-01";

// Keep HTTP timeouts short so local safety logic and LCD never stall
const uint16_t HTTP_CONNECT_TIMEOUT_MS = 400;
const uint16_t HTTP_READ_TIMEOUT_MS    = 600;
const uint8_t  MAX_DHT_FAILS_BEFORE_NAN = 3;

// ---------- OBJECTS ----------
WebServer server(80);
DHT dht(DHT_PIN, DHT_TYPE);

// ---------- SENSOR VALUES ----------
// Raw 12-bit ADC readings (0 - 4095), NOT calibrated ppm.
int methaneRaw  = 0;
int hydrogenRaw = 0;

float temperature = NAN;
float humidity    = NAN;

uint8_t tempFailCount = 0;
uint8_t humFailCount  = 0;

// ---------- TIMERS ----------
unsigned long lastRead = 0;
unsigned long lastLCD  = 0;

const unsigned long readInterval = 2000;
const unsigned long lcdInterval  = 2000;

bool lcdPage = false;

// Track telemetry status for serial diagnostics
int consecutivePostFailures = 0;


// ---------- BUILD JSON PAYLOAD ----------
// Builds JSON used by both local /data endpoint and backend HTTP POST.
String buildSensorJson(bool includeDeviceMetadata) {
  String json = "{";

  if (includeDeviceMetadata) {
    json += "\"device_id\":\"";
    json += deviceId;
    json += "\",\"reading_type\":\"raw_adc\",";
  }

  json += "\"methane\":";
  json += String(methaneRaw);

  json += ",\"hydrogen\":";
  json += String(hydrogenRaw);

  json += ",\"temperature\":";
  json += (isnan(temperature) || !isfinite(temperature))
            ? "null"
            : String(temperature, 1);

  json += ",\"humidity\":";
  json += (isnan(humidity) || !isfinite(humidity))
            ? "null"
            : String(humidity, 1);

  json += "}";
  return json;
}


// ---------- READ SENSORS (LOCAL SAFETY LOGIC PRESERVED) ----------
void readSensors() {
  // Raw 12-bit ADC readings (0-4095), not calibrated ppm
  methaneRaw  = analogRead(METHANE_PIN);
  hydrogenRaw = analogRead(HYDROGEN_PIN);

  float t = dht.readTemperature();
  float h = dht.readHumidity();

  // Handle NAN readings safely: tolerate brief single-cycle DHT11 glitches,
  // but reset to NAN after consecutive failures so stale values are not masked.
  if (!isnan(t) && isfinite(t)) {
    temperature   = t;
    tempFailCount = 0;
  } else {
    if (tempFailCount < MAX_DHT_FAILS_BEFORE_NAN) {
      tempFailCount++;
    }
    if (tempFailCount >= MAX_DHT_FAILS_BEFORE_NAN) {
      temperature = NAN;
    }
  }

  if (!isnan(h) && isfinite(h)) {
    humidity     = h;
    humFailCount = 0;
  } else {
    if (humFailCount < MAX_DHT_FAILS_BEFORE_NAN) {
      humFailCount++;
    }
    if (humFailCount >= MAX_DHT_FAILS_BEFORE_NAN) {
      humidity = NAN;
    }
  }

  // Green LED: Hydrogen raw ADC threshold (operates independently of Wi-Fi/API)
  digitalWrite(
    GREEN_LED_PIN,
    hydrogenRaw > HYDROGEN_THRESHOLD ? HIGH : LOW
  );

  // Red LED: Temperature threshold (operates independently of Wi-Fi/API)
  digitalWrite(
    RED_LED_PIN,
    (!isnan(temperature) && temperature > TEMP_THRESHOLD) ? HIGH : LOW
  );
}


// ---------- LCD DISPLAY (PRESERVED ALTERNATING SCREENS) ----------
void updateLCD() {
  lcd.clear();

  if (!lcdPage) {
    // SCREEN 1: RAW GAS ADC READINGS
    lcd.setCursor(0, 0);
    lcd.print("CH4: ");
    lcd.print(methaneRaw);

    lcd.setCursor(0, 1);
    lcd.print("H2 : ");
    lcd.print(hydrogenRaw);
  } else {
    // SCREEN 2: TEMPERATURE AND HUMIDITY
    lcd.setCursor(0, 0);
    lcd.print("Temp: ");

    if (isnan(temperature)) {
      lcd.print("Error");
    } else {
      lcd.print(temperature, 1);
      lcd.write((uint8_t)223);
      lcd.print("C");
    }

    lcd.setCursor(0, 1);
    lcd.print("Humidity: ");

    if (isnan(humidity)) {
      lcd.print("Error");
    } else {
      lcd.print(humidity, 1);
      lcd.print("%");
    }
  }

  lcdPage = !lcdPage;
}


// ---------- HTTP POST TELEMETRY TO FASTAPI BACKEND (NEW) ----------
void sendTelemetryToBackend() {
  // Skip network call immediately if no client (laptop) is connected to the AP.
  // This avoids ARP/TCP delays when running standalone.
  uint8_t connectedStations = WiFi.softAPgetStationNum();
  if (connectedStations == 0) {
    Serial.println("[Telemetry] No station connected to ESP32 AP; skipping POST.");
    return;
  }

  // Service any pending local HTTP requests before starting outbound POST
  server.handleClient();

  WiFiClient client;
  HTTPClient http;
  http.setConnectTimeout(HTTP_CONNECT_TIMEOUT_MS);
  http.setTimeout(HTTP_READ_TIMEOUT_MS);
  http.setReuse(false);

  if (!http.begin(client, backendUrl)) {
    consecutivePostFailures++;
    Serial.println("[Telemetry] HTTP begin() failed.");
    return;
  }

  http.addHeader("Content-Type", "application/json");
  String payload = buildSensorJson(true);

  int httpCode = http.POST(payload);

  if (httpCode > 0) {
    if (httpCode >= 200 && httpCode < 300) {
      consecutivePostFailures = 0;
      Serial.printf("[Telemetry] POST OK (%d)\n", httpCode);
    } else {
      consecutivePostFailures++;
      Serial.printf("[Telemetry] Backend returned HTTP %d\n", httpCode);
    }
  } else {
    consecutivePostFailures++;
    Serial.printf(
      "[Telemetry] POST failed (%s), consecutive failures: %d\n",
      http.errorToString(httpCode).c_str(),
      consecutivePostFailures
    );
  }

  http.end();

  // Service local port 80 requests again immediately after outbound POST
  server.handleClient();
}


// ---------- WEBPAGE (PRESERVED LOCAL DASHBOARD) ----------
void handleRoot() {
  String html = R"rawliteral(
<!DOCTYPE html>
<html>
<head>
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ESP32 Gas Monitoring</title>
<style>
body {
  margin:0;
  font-family:Arial,sans-serif;
  background:#101827;
  color:#f8fafc;
  text-align:center;
}
header {
  padding:24px 10px;
  background:#172554;
}
.grid {
  display:grid;
  grid-template-columns:repeat(auto-fit,minmax(210px,1fr));
  gap:15px;
  max-width:850px;
  margin:25px auto;
  padding:0 15px;
}
.card {
  background:#1e293b;
  padding:22px 12px;
  border-radius:14px;
  border:1px solid #334155;
}
.name { color:#cbd5e1; }
.value {
  font-size:30px;
  color:#38bdf8;
  margin:14px 0;
  font-weight:bold;
}
.unit {
  font-size:13px;
  color:#94a3b8;
}
footer {
  color:#94a3b8;
  padding:15px;
}
</style>
</head>
<body>
<header>
<h2>ESP32 Gas Monitoring</h2>
<p>Live Local Sensor Dashboard (AP Mode)</p>
</header>
<div class="grid">
<div class="card">
<div class="name">Methane (CH4)</div>
<div class="value" id="ch4">--</div>
<div class="unit">Raw ADC (0-4095) / GPIO 34</div>
</div>
<div class="card">
<div class="name">Hydrogen (H2)</div>
<div class="value" id="h2">--</div>
<div class="unit">Raw ADC (0-4095) / GPIO 35</div>
</div>
<div class="card">
<div class="name">Temperature</div>
<div class="value"><span id="temp">--</span> &deg;C</div>
<div class="unit">DHT11 / GPIO 32</div>
</div>
<div class="card">
<div class="name">Humidity</div>
<div class="value"><span id="hum">--</span> %</div>
<div class="unit">DHT11 / GPIO 32</div>
</div>
</div>
<footer>Auto refresh: 2 seconds</footer>
<script>
async function updateData() {
  try {
    const response = await fetch('/data');
    const d = await response.json();
    document.getElementById('ch4').textContent = d.methane;
    document.getElementById('h2').textContent = d.hydrogen;
    document.getElementById('temp').textContent =
      d.temperature === null ? '--' : d.temperature.toFixed(1);
    document.getElementById('hum').textContent =
      d.humidity === null ? '--' : d.humidity.toFixed(1);
  } catch (e) {
    console.log('Waiting for ESP32');
  }
}
updateData();
setInterval(updateData, 2000);
</script>
</body>
</html>
)rawliteral";

  server.send(200, "text/html", html);
}


// ---------- JSON SENSOR DATA (PRESERVED /data ENDPOINT) ----------
void handleData() {
  server.send(200, "application/json", buildSensorJson(false));
}


// ---------- SETUP ----------
void setup() {
  Serial.begin(115200);

  // LED SETUP
  pinMode(GREEN_LED_PIN, OUTPUT);
  pinMode(RED_LED_PIN, OUTPUT);
  digitalWrite(GREEN_LED_PIN, LOW);
  digitalWrite(RED_LED_PIN, LOW);

  // ADC SETUP (12-bit raw ADC: 0-4095)
  analogReadResolution(12);

  // LCD SETUP
  Wire.begin(SDA_PIN, SCL_PIN);
  lcd.init();
  lcd.backlight();
  lcd.setCursor(0, 0);
  lcd.print("Gas Monitoring");
  lcd.setCursor(0, 1);
  lcd.print("Starting...");

  // DHT SETUP
  dht.begin();
  delay(2000);

  // WIFI ACCESS POINT (PRESERVED SSID/PASS + EXPLICIT 192.168.4.1 SUBNET)
  WiFi.mode(WIFI_AP);
  WiFi.softAPConfig(apIP, apGateway, apSubnet);
  bool apStarted = WiFi.softAP(ap_ssid, ap_password);

  if (apStarted) {
    Serial.println("Access Point Started");
    Serial.print("SSID: ");
    Serial.println(ap_ssid);
    Serial.print("Password: ");
    Serial.println(ap_password);
    Serial.print("IP Address: ");
    Serial.println(WiFi.softAPIP());
    Serial.print("Telemetry Target: ");
    Serial.println(backendUrl);
  } else {
    Serial.println("Access Point Failed");
  }

  // WEB SERVER (PRESERVED)
  server.on("/", HTTP_GET, handleRoot);
  server.on("/data", HTTP_GET, handleData);
  server.begin();
  Serial.println("Web Server Started on port 80");

  // INITIAL SENSOR READING & LCD
  readSensors();
  updateLCD();
}


// ---------- MAIN LOOP ----------
void loop() {
  server.handleClient();

  unsigned long now = millis();

  // SENSOR READING + BACKEND TELEMETRY EVERY 2 SECONDS
  if (now - lastRead >= readInterval) {
    lastRead = now;

    readSensors();

    Serial.printf(
      "CH4(raw): %d | H2(raw): %d | Temp: %s | Humidity: %s\n",
      methaneRaw,
      hydrogenRaw,
      isnan(temperature) ? "NAN" : String(temperature, 1).c_str(),
      isnan(humidity) ? "NAN" : String(humidity, 1).c_str()
    );

    // Non-fatal telemetry upload to laptop FastAPI server
    sendTelemetryToBackend();
  }

  // LCD UPDATE EVERY 2 SECONDS
  if (now - lastLCD >= lcdInterval) {
    lastLCD = now;
    updateLCD();
  }
}
